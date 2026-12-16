#!/usr/bin/env python3
"""Collect read-only macOS health, performance, and optimization evidence."""

from __future__ import annotations

import argparse
import ctypes
import json
import math
import os
import platform
import re
import shutil
import statistics
import struct
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable


_BINARY_UNITS = {
    "": 1,
    "B": 1,
    "K": 1024,
    "KB": 1024,
    "M": 1024**2,
    "MB": 1024**2,
    "G": 1024**3,
    "GB": 1024**3,
    "T": 1024**4,
    "TB": 1024**4,
}


def _size_to_bytes(value: str) -> int:
    match = re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([KMGT]?B?)?[+.-]*\s*", value, re.IGNORECASE)
    if not match:
        raise ValueError(f"unsupported size: {value}")
    number = float(match.group(1))
    unit = (match.group(2) or "").upper()
    return int(number * _BINARY_UNITS[unit])


def parse_load_average(text: str) -> tuple[float, float, float] | None:
    matches = re.findall(
        r"(?:Load Avg:|load averages?:)\s*([0-9.]+)\s*,?\s+([0-9.]+)\s*,?\s+([0-9.]+)",
        text,
        re.IGNORECASE,
    )
    if not matches:
        return None
    return tuple(float(value) for value in matches[-1])


def parse_uptime(text: str) -> str | None:
    match = re.search(
        r"\bup\s+(.+?),\s+\d+\s+users?,\s+load averages?:",
        text,
        re.IGNORECASE,
    )
    return match.group(1).strip() if match else None


def parse_cpu_samples(text: str, *, skip_first: bool = False) -> dict[str, float | int]:
    samples = [
        tuple(float(value) for value in match)
        for match in re.findall(
            r"CPU usage:\s*([0-9.]+)% user,\s*([0-9.]+)% sys,\s*([0-9.]+)% idle",
            text,
            re.IGNORECASE,
        )
    ]
    if skip_first:
        samples = samples[1:]
    if not samples:
        return {"sample_count": 0}
    return {
        "sample_count": len(samples),
        "user_avg_pct": statistics.fmean(sample[0] for sample in samples),
        "system_avg_pct": statistics.fmean(sample[1] for sample in samples),
        "idle_avg_pct": statistics.fmean(sample[2] for sample in samples),
    }


def parse_top_summary(text: str) -> dict[str, int]:
    matches = re.findall(
        r"Processes:\s*(\d+) total,\s*(\d+) running,\s*(\d+) stuck,\s*(\d+) sleeping,\s*(\d+) threads",
        text,
        re.IGNORECASE,
    )
    if not matches:
        return {}
    total, running, stuck, _sleeping, threads = (int(value) for value in matches[-1])
    return {
        "process_count": total,
        "running_count": running,
        "stuck_count": stuck,
        "thread_count": threads,
    }


def parse_physmem(text: str) -> dict[str, int]:
    patterns = {
        "used_bytes": r"PhysMem:\s*([0-9.]+\s*[KMGT]?B?[+.-]*)\s+used",
        "wired_bytes": r"\(([0-9.]+\s*[KMGT]?B?[+.-]*)\s+wired",
        "compressor_bytes": r",\s*([0-9.]+\s*[KMGT]?B?[+.-]*)\s+compressor",
        "unused_bytes": r"\),\s*([0-9.]+\s*[KMGT]?B?[+.-]*)\s+unused",
    }
    result: dict[str, int] = {}
    for key, pattern in patterns.items():
        matches = re.findall(pattern, text, re.IGNORECASE)
        if matches:
            result[key] = _size_to_bytes(matches[-1])
    return result


def parse_swapusage(text: str) -> dict[str, int]:
    result: dict[str, int] = {}
    for label, key in (("total", "total_bytes"), ("used", "used_bytes"), ("free", "free_bytes")):
        match = re.search(rf"\b{label}\s*=\s*([0-9.]+\s*[KMGT]?B?)", text, re.IGNORECASE)
        if match:
            result[key] = _size_to_bytes(match.group(1))
    return result


def parse_memory_pressure(text: str) -> int | None:
    match = re.search(r"System-wide memory free percentage:\s*(\d+)%", text, re.IGNORECASE)
    return int(match.group(1)) if match else None


def _counter_value(value: str) -> int:
    cleaned = value.strip().rstrip(".").replace(",", "")
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)([KMG]?)", cleaned, re.IGNORECASE)
    if not match:
        raise ValueError(value)
    multiplier = {"": 1, "K": 1000, "M": 1000**2, "G": 1000**3}[match.group(2).upper()]
    return int(float(match.group(1)) * multiplier)


def parse_vm_stat(text: str) -> dict[str, int]:
    result: dict[str, int] = {}
    page_size = re.search(r"page size of\s+(\d+) bytes", text, re.IGNORECASE)
    if page_size:
        result["page_size_bytes"] = int(page_size.group(1))
    for raw_key, raw_value in re.findall(r'^\s*"?([^"\n:]+)"?:\s*([0-9.,]+[KMG]?)[.]?\s*$', text, re.MULTILINE):
        key = re.sub(r"[^a-z0-9]+", "_", raw_key.strip().lower()).strip("_")
        try:
            result[key] = _counter_value(raw_value)
        except ValueError:
            continue
    return result


def parse_iostat(text: str) -> dict[str, float | int | list[dict[str, float]]]:
    rows: list[dict[str, float]] = []
    for line in text.splitlines():
        tokens = line.split()
        if len(tokens) < 3 or len(tokens) % 3:
            continue
        try:
            values = [float(token) for token in tokens]
        except ValueError:
            continue
        devices = [values[index : index + 3] for index in range(0, len(values), 3)]
        total_tps = sum(device[1] for device in devices)
        total_mib_per_second = sum(device[2] for device in devices)
        weighted_kb_per_transfer = (
            sum(device[0] * device[1] for device in devices) / total_tps if total_tps else 0.0
        )
        rows.append(
            {
                "kb_per_transfer": weighted_kb_per_transfer,
                "tps": total_tps,
                "mib_per_second": total_mib_per_second,
            }
        )
    live = rows[1:] if rows else []
    if not live:
        return {"sample_count": 0, "samples": []}
    return {
        "sample_count": len(live),
        "samples": live,
        "avg_kb_per_transfer": statistics.fmean(row["kb_per_transfer"] for row in live),
        "avg_tps": statistics.fmean(row["tps"] for row in live),
        "avg_mib_per_second": statistics.fmean(row["mib_per_second"] for row in live),
    }


def parse_df(text: str) -> dict[str, int | float]:
    lines = [line for line in text.splitlines() if line.strip()]
    for line in reversed(lines):
        fields = line.split()
        if len(fields) < 5 or not fields[4].endswith("%"):
            continue
        try:
            total_kib, used_kib, free_kib = (int(fields[index]) for index in (1, 2, 3))
            used_pct = float(fields[4].rstrip("%"))
        except ValueError:
            continue
        return {
            "total_bytes": total_kib * 1024,
            "used_bytes": used_kib * 1024,
            "free_bytes": free_kib * 1024,
            "used_pct": used_pct,
            "mount_point": fields[-1],
        }
    return {}


def parse_diskutil_info(text: str) -> dict[str, object]:
    result: dict[str, object] = {}
    for label, key in (("SMART Status", "smart_status"), ("TRIM Support", "trim_status")):
        match = re.search(rf"^\s*{re.escape(label)}:\s*(.+?)\s*$", text, re.MULTILINE | re.IGNORECASE)
        if match:
            result[key] = match.group(1).strip()
    for label, key in (
        ("Container Total Space", "container_total_bytes"),
        ("Container Free Space", "container_free_bytes"),
    ):
        match = re.search(
            rf"^\s*{re.escape(label)}:.*\((\d+) Bytes\)",
            text,
            re.MULTILINE | re.IGNORECASE,
        )
        if match:
            result[key] = int(match.group(1))
    total = int(result.get("container_total_bytes") or 0)
    free = int(result.get("container_free_bytes") or 0)
    if total and free <= total:
        result["container_used_pct"] = (total - free) / total * 100
    return result


def parse_thermal(text: str) -> dict[str, bool | None]:
    stripped = text.strip()
    if not stripped:
        return {"available": False, "warning": None}
    lower = stripped.lower()
    fields = {
        name.lower(): int(value)
        for name, value in re.findall(
            r"\b(CPU_Speed_Limit|Scheduler_Limit|Thermal_Level)\s*=\s*(\d+)",
            stripped,
            re.IGNORECASE,
        )
    }
    if fields:
        warning = (
            fields.get("cpu_speed_limit", 100) < 100
            or fields.get("scheduler_limit", 100) < 100
            or fields.get("thermal_level", 0) > 0
        )
        return {"available": True, "warning": warning}
    if "no thermal warning" in lower or "no performance warning" in lower:
        return {"available": True, "warning": False}
    if "thermal warning" in lower or "performance warning" in lower:
        return {"available": True, "warning": True}
    return {"available": False, "warning": None}


def redact_path(value: str, home: str) -> str:
    normalized_home = home.rstrip("/")
    if not normalized_home:
        return value
    if value == normalized_home:
        return "~"
    if value.startswith(normalized_home + "/"):
        return "~" + value[len(normalized_home) :]
    other_user = re.match(r"^/Users/[^/]+(?:/(.*))?$", value)
    if other_user:
        tail = other_user.group(1)
        if not tail:
            return "/Users/<redacted>"
        return f"/Users/<redacted>/…/{os.path.basename(value)}"
    return value


def parse_ps(text: str, home: str) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for line in text.splitlines():
        fields = line.strip().split(maxsplit=6)
        if len(fields) != 7:
            continue
        try:
            pid, ppid, uid = (int(fields[index]) for index in range(3))
            cpu_pct = float(fields[3])
            rss_bytes = int(fields[4]) * 1024
        except ValueError:
            continue
        rows.append(
            {
                "pid": pid,
                "ppid": ppid,
                "uid": uid,
                "cpu_pct": cpu_pct,
                "rss_bytes": rss_bytes,
                "state": fields[5],
                "executable": redact_path(fields[6], home),
            }
        )
    return rows


def io_rate(before: int, after: int, seconds: float) -> float:
    if seconds <= 0:
        raise ValueError("seconds must be positive")
    return max(0, after - before) / seconds


class UnsupportedPlatformError(RuntimeError):
    """Raised when the collector is invoked outside macOS."""


@dataclass(frozen=True)
class CommandResult:
    args: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    elapsed_seconds: float
    error: str | None = None


def _as_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def run_command(args: list[str], timeout: float) -> CommandResult:
    """Run one read-only probe without leaking an exception to the report."""
    started = time.monotonic()
    try:
        completed = subprocess.run(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        return CommandResult(
            tuple(args),
            124,
            _as_text(exc.stdout),
            _as_text(exc.stderr),
            time.monotonic() - started,
            "timeout",
        )
    except FileNotFoundError:
        return CommandResult(tuple(args), 127, "", "", time.monotonic() - started, "not found")
    except OSError as exc:
        return CommandResult(
            tuple(args),
            126,
            "",
            "",
            time.monotonic() - started,
            f"{type(exc).__name__}",
        )
    error = None
    if completed.returncode != 0:
        stderr_lower = completed.stderr.lower()
        if "permission denied" in stderr_lower or "operation not permitted" in stderr_lower:
            error = "permission denied"
        elif "not found" in stderr_lower or "no such file" in stderr_lower:
            error = "not found"
        else:
            error = f"exit {completed.returncode}"
    return CommandResult(
        tuple(args),
        completed.returncode,
        completed.stdout,
        completed.stderr,
        time.monotonic() - started,
        error,
    )


def run_suppressed_command(args: list[str], timeout: float) -> CommandResult:
    """Run a probe without retaining any child output in memory."""
    started = time.monotonic()
    try:
        completed = subprocess.run(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return CommandResult(tuple(args), 124, "", "", time.monotonic() - started, "timeout")
    except FileNotFoundError:
        return CommandResult(tuple(args), 127, "", "", time.monotonic() - started, "not found")
    except OSError as exc:
        return CommandResult(
            tuple(args),
            126,
            "",
            "",
            time.monotonic() - started,
            type(exc).__name__,
        )
    error = None if completed.returncode == 0 else f"exit {completed.returncode}"
    return CommandResult(
        tuple(args),
        completed.returncode,
        "",
        "",
        time.monotonic() - started,
        error,
    )


def _safe_runner(
    runner: Callable[[list[str], float], CommandResult],
    args: list[str],
    timeout: float,
) -> CommandResult:
    try:
        return runner(args, timeout)
    except Exception as exc:  # a custom runner must not abort the remaining probes
        return CommandResult(tuple(args), 126, "", "", 0.0, type(exc).__name__)


def _command_name(result: CommandResult) -> str:
    return Path(result.args[0]).name if result.args else "probe"


def _limitation_for(result: CommandResult) -> str | None:
    if result.returncode == 0 and result.error is None:
        return None
    return f"{_command_name(result)}: {result.error or f'exit {result.returncode}'}"


def _parse_sw_vers(text: str) -> dict[str, str]:
    mapping = {
        "ProductName": "product_name",
        "ProductVersion": "product_version",
        "BuildVersion": "build_version",
    }
    result: dict[str, str] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        if key in mapping:
            result[mapping[key]] = value.strip()
    return result


def _parse_hardware(text: str) -> dict[str, int | str]:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    result: dict[str, int | str] = {}
    if lines:
        result["model"] = lines[0]
    if len(lines) > 1:
        try:
            result["logical_cpus"] = int(lines[1])
        except ValueError:
            pass
    if len(lines) > 2:
        try:
            result["physical_memory_bytes"] = int(lines[2])
        except ValueError:
            pass
    return result


def parse_power(text: str) -> dict[str, int | str | None]:
    source = re.search(r"Now drawing from '([^']+)'", text)
    percent = re.search(r"\b(\d{1,3})%;", text)
    return {
        "source": source.group(1) if source else None,
        "battery_pct": int(percent.group(1)) if percent else None,
    }


def parse_battery_health(text: str) -> dict[str, object]:
    """Parse AppleSmartBattery ioreg output without exposing serial numbers."""
    if not text.strip():
        return {"available": False}
    installed_match = re.search(r'^\s*"BatteryInstalled"\s*=\s*(Yes|No)\s*$', text, re.MULTILINE)
    if installed_match and installed_match.group(1) == "No":
        return {"available": True, "installed": False}

    def _top_int(key: str) -> int | None:
        match = re.search(rf'^\s*"{re.escape(key)}"\s*=\s*(\d+)\s*$', text, re.MULTILINE)
        return int(match.group(1)) if match else None

    cycle_count = _top_int("CycleCount")
    design_cycles = _top_int("DesignCycleCount9C")
    design_capacity = _top_int("DesignCapacity")
    nominal_capacity = _top_int("NominalChargeCapacity")
    raw_max_capacity = _top_int("AppleRawMaxCapacity")
    permanent_failure = _top_int("PermanentFailureStatus")

    if (
        installed_match is None
        and cycle_count is None
        and design_capacity is None
        and nominal_capacity is None
        and raw_max_capacity is None
    ):
        return {"available": False}

    effective_max = nominal_capacity or raw_max_capacity
    health_pct: float | None = None
    if design_capacity and effective_max and design_capacity > 0:
        health_pct = round(min(100.0, effective_max / design_capacity * 100.0), 1)

    return {
        "available": True,
        "installed": True,
        "cycle_count": cycle_count,
        "design_cycle_count": design_cycles,
        "design_capacity_mah": design_capacity,
        "nominal_capacity_mah": effective_max,
        "health_pct": health_pct,
        "permanent_failure": bool(permanent_failure) if permanent_failure is not None else False,
    }


_SYSTEM_ASSERTION_PROCS = {
    "powerd",
    "windowserver",
    "kernel_task",
    "bluetoothd",
    "coreaudiod",
    "hidd",
    "loginwindow",
    "apsd",
}


def parse_power_assertions(text: str) -> dict[str, object]:
    """Parse pmset -g assertions for sleep blockers without leaking window/HID details."""
    if not text.strip():
        return {"available": False}
    flags: dict[str, int] = {}
    for key in (
        "PreventSystemSleep",
        "PreventUserIdleSystemSleep",
        "PreventUserIdleDisplaySleep",
        "BackgroundTask",
    ):
        match = re.search(rf"^\s*{key}\s+(\d+)\s*$", text, re.MULTILINE)
        if match:
            flags[key] = int(match.group(1))

    sleep_blockers: list[dict[str, object]] = []
    assertion_re = re.compile(
        r"^\s*pid\s+(\d+)\(([^)]+)\):\s+\[[^\]]+\]\s+(\d+):(\d{2}):(\d{2})\s+(\S+)",
        re.MULTILINE,
    )
    sleep_types = {
        "PreventSystemSleep",
        "PreventUserIdleSystemSleep",
        "PreventUserIdleDisplaySleep",
        "NoIdleSleepAssertion",
        "NoDisplaySleepAssertion",
    }
    for pid_s, proc, hrs_s, mins_s, secs_s, kind in assertion_re.findall(text):
        if kind not in sleep_types:
            continue
        duration_seconds = int(hrs_s) * 3600 + int(mins_s) * 60 + int(secs_s)
        if proc.strip().lower() in _SYSTEM_ASSERTION_PROCS:
            continue
        sleep_blockers.append(
            {
                "pid": int(pid_s),
                "process": proc.strip(),
                "assertion": kind,
                "duration_seconds": duration_seconds,
            }
        )
    sleep_blockers.sort(key=lambda item: int(item["duration_seconds"]), reverse=True)
    if not flags and not sleep_blockers:
        return {"available": False}
    return {
        "available": True,
        "flags": flags,
        "user_sleep_blockers": sleep_blockers[:10],
    }


def parse_proxy_status(text: str) -> dict[str, object]:
    """Parse scutil --proxy booleans only (never retaining hostnames, ports, or credentials)."""
    if not text.strip():
        return {"available": False}
    keys = (
        ("HTTPEnable", "http_enabled"),
        ("HTTPSEnable", "https_enabled"),
        ("SOCKSEnable", "socks_enabled"),
        ("ProxyAutoConfigEnable", "pac_enabled"),
    )
    result: dict[str, object] = {}
    for raw_key, out_key in keys:
        match = re.search(rf"^\s*{raw_key}\s*:\s*(\d+)\s*$", text, re.MULTILINE)
        if match:
            result[out_key] = match.group(1) == "1"
    if not result:
        return {"available": False}
    manual_enabled = bool(
        result.get("http_enabled") or result.get("https_enabled") or result.get("socks_enabled")
    )
    pac_enabled = bool(result.get("pac_enabled"))
    return {
        "available": True,
        **result,
        "any_enabled": manual_enabled or pac_enabled,
        "mixed_pac_and_manual": manual_enabled and pac_enabled,
    }


def parse_network_interfaces(text: str) -> dict[str, object]:
    tokens = text.split()
    if not tokens:
        return {"available": False}
    utuns = [name for name in tokens if name.startswith("utun")]
    return {
        "available": True,
        "interface_count": len(tokens),
        "utun_count": len(utuns),
    }


def parse_local_snapshots(text: str) -> dict[str, object]:
    if not text.strip():
        return {"available": False}
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    snapshots = [line for line in lines if line.startswith("com.apple.")]
    if not snapshots and not any("snapshot" in line.lower() for line in lines):
        return {"available": False}
    tm_count = sum(1 for item in snapshots if item.startswith("com.apple.TimeMachine."))
    os_update_count = sum(1 for item in snapshots if item.startswith("com.apple.os.update"))
    return {
        "available": True,
        "total_count": len(snapshots),
        "time_machine_count": tm_count,
        "os_update_count": os_update_count,
    }


def scan_startup_items(home: str) -> dict[str, object]:
    """Count LaunchAgents and LaunchDaemons plist files without reading plist contents."""
    locations = (
        ("user_launch_agents", Path(home) / "Library" / "LaunchAgents"),
        ("system_launch_agents", Path("/Library/LaunchAgents")),
        ("system_launch_daemons", Path("/Library/LaunchDaemons")),
    )
    counts: dict[str, int] = {}
    third_party_labels: list[str] = []
    limitations: list[str] = []
    for key, directory in locations:
        if not directory.exists():
            counts[key] = 0
            continue
        try:
            plists = [p.stem for p in directory.iterdir() if p.suffix == ".plist"]
        except OSError:
            counts[key] = 0
            limitations.append(f"launch items: {redact_path(str(directory), home)} inaccessible")
            continue
        counts[key] = len(plists)
        for label in plists:
            if not label.lower().startswith("com.apple."):
                parts = label.split(".")
                vendor = ".".join(parts[:2]) if len(parts) >= 2 else label
                third_party_labels.append(vendor)
    vendor_counts = Counter(third_party_labels)
    return {
        "available": True,
        **counts,
        "third_party_total": len(third_party_labels),
        "top_vendors": [
            {"vendor": vendor, "count": count} for vendor, count in vendor_counts.most_common(8)
        ],
        "limitations": limitations,
    }


_STORAGE_HOTSPOT_TARGETS: tuple[tuple[str, str, str], ...] = (
    ("Xcode DerivedData", "Library/Developer/Xcode/DerivedData", "safe_cache"),
    ("Xcode CoreSimulator", "Library/Developer/CoreSimulator", "dev_cache"),
    ("Homebrew Cache", "Library/Caches/Homebrew", "safe_cache"),
    ("User Caches", "Library/Caches", "safe_cache"),
    ("npm Cache", ".npm", "safe_cache"),
    ("pnpm Store", "Library/pnpm/store", "safe_cache"),
    ("Generic ~/.cache", ".cache", "safe_cache"),
    ("Cargo Cache", ".cargo/registry", "safe_cache"),
    ("Downloads", "Downloads", "user_data"),
    ("Trash", ".Trash", "user_data"),
)


def parse_du_sk(text: str) -> int | None:
    for line in text.splitlines():
        parts = line.split(maxsplit=1)
        if not parts:
            continue
        try:
            return int(parts[0]) * 1024
        except ValueError:
            continue
    return None


def scan_storage_hotspots(
    home: str,
    runner: Callable[[list[str], float], CommandResult],
) -> dict[str, object]:
    """Measure well-known cache and user directories in parallel with strict per-path timeouts."""
    home_path = Path(home)
    targets = [
        (label, rel, kind, home_path / rel)
        for label, rel, kind in _STORAGE_HOTSPOT_TARGETS
        if (home_path / rel).exists()
    ]
    entries: list[dict[str, object]] = []
    limitations: list[str] = []

    def _measure(item: tuple[str, str, str, Path]) -> tuple[dict[str, object] | None, str | None]:
        label, rel, kind, target = item
        result = _safe_runner(runner, ["/usr/bin/du", "-sk", str(target)], 4)
        size_bytes = parse_du_sk(result.stdout)
        if size_bytes is None:
            return None, (f"du {label}: {result.error}" if result.error else None)
        return (
            {
                "label": label,
                "path": f"~/{rel}",
                "kind": kind,
                "size_bytes": size_bytes,
            },
            None,
        )

    if targets:
        with ThreadPoolExecutor(max_workers=min(5, len(targets))) as executor:
            for entry, limitation in executor.map(_measure, targets):
                if entry is not None:
                    entries.append(entry)
                if limitation is not None:
                    limitations.append(limitation)

    entries.sort(key=lambda item: int(item["size_bytes"]), reverse=True)
    # Avoid double-counting Homebrew Cache when User Caches is also present
    seen_user_caches = any(item["path"] == "~/Library/Caches" for item in entries)
    reclaimable_bytes = 0
    for item in entries:
        if item["kind"] != "safe_cache":
            continue
        if seen_user_caches and item["path"] == "~/Library/Caches/Homebrew":
            continue
        reclaimable_bytes += int(item["size_bytes"])
    return {
        "available": bool(entries),
        "hotspots": entries[:10],
        "estimated_reclaimable_cache_bytes": reclaimable_bytes,
        "limitations": limitations,
    }


def snapshot_process_io(
    processes: list[dict[str, object]],
    *,
    reader: Callable[[int], tuple[int, int]],
    current_uid: int,
) -> dict[str, object]:
    snapshot: dict[int, dict[str, int | str]] = {}
    inaccessible = 0
    skipped_other_user = 0
    for process in processes:
        if process.get("uid") != current_uid:
            skipped_other_user += 1
            continue
        pid = int(process["pid"])
        try:
            read_bytes, write_bytes = reader(pid)
        except (OSError, PermissionError, ProcessLookupError):
            inaccessible += 1
            continue
        snapshot[pid] = {
            "executable": str(process["executable"]),
            "read_bytes": max(0, int(read_bytes)),
            "write_bytes": max(0, int(write_bytes)),
        }
    return {
        "processes": snapshot,
        "accessible_processes": len(snapshot),
        "inaccessible_processes": inaccessible,
        "skipped_other_user_processes": skipped_other_user,
    }


def build_process_io_rates(
    before: dict[int, dict[str, int | str]],
    after: dict[int, dict[str, int | str]],
    *,
    seconds: float,
    limit: int | None = None,
) -> list[dict[str, int | float | str]]:
    rows: list[dict[str, int | float | str]] = []
    for pid, first in before.items():
        second = after.get(pid)
        if not second or first.get("executable") != second.get("executable"):
            continue
        if (
            int(second["read_bytes"]) < int(first["read_bytes"])
            or int(second["write_bytes"]) < int(first["write_bytes"])
        ):
            continue
        read_rate = io_rate(int(first["read_bytes"]), int(second["read_bytes"]), seconds)
        write_rate = io_rate(int(first["write_bytes"]), int(second["write_bytes"]), seconds)
        if read_rate <= 0 and write_rate <= 0:
            continue
        rows.append(
            {
                "pid": pid,
                "executable": str(first["executable"]),
                "read_mib_per_second": read_rate / 1024**2,
                "write_mib_per_second": write_rate / 1024**2,
            }
        )
    rows.sort(
        key=lambda row: float(row["read_mib_per_second"]) + float(row["write_mib_per_second"]),
        reverse=True,
    )
    return rows[:limit] if limit is not None else rows


def aggregate_process_io_rates(
    rows: list[dict[str, object]],
    *,
    limit: int = 10,
) -> list[dict[str, object]]:
    grouped: dict[str, dict[str, object]] = {}
    for row in rows:
        executable = str(row.get("executable") or "unknown")
        group = grouped.setdefault(
            executable,
            {
                "executable": executable,
                "pids": [],
                "read_mib_per_second": 0.0,
                "write_mib_per_second": 0.0,
            },
        )
        pid = row.get("pid")
        if pid is not None:
            group["pids"].append(int(pid))
        group["read_mib_per_second"] = float(group["read_mib_per_second"]) + float(
            row.get("read_mib_per_second") or 0
        )
        group["write_mib_per_second"] = float(group["write_mib_per_second"]) + float(
            row.get("write_mib_per_second") or 0
        )
    aggregated = list(grouped.values())
    for group in aggregated:
        pids = sorted(set(group["pids"]))
        group["pids"] = pids
        group["pid_count"] = len(pids)
        group["pid"] = pids[0] if len(pids) == 1 else None
    aggregated.sort(
        key=lambda row: float(row["read_mib_per_second"]) + float(row["write_mib_per_second"]),
        reverse=True,
    )
    return aggregated[:limit]


_LIBPROC = None


def read_process_rusage(pid: int) -> tuple[int, int]:
    """Read cumulative disk bytes for one process via proc_pid_rusage."""
    global _LIBPROC
    if _LIBPROC is None:
        _LIBPROC = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        _LIBPROC.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        _LIBPROC.proc_pid_rusage.restype = ctypes.c_int
    buffer = ctypes.create_string_buffer(256)
    if _LIBPROC.proc_pid_rusage(pid, 2, buffer) != 0:
        error_number = ctypes.get_errno()
        raise OSError(error_number, os.strerror(error_number))
    values = struct.unpack_from("18Q", buffer.raw, 16)
    return values[16], values[17]


def _vm_rates(before: dict[str, int], after: dict[str, int], seconds: float) -> dict[str, float]:
    page_size = after.get("page_size_bytes") or before.get("page_size_bytes") or 0
    if not page_size or seconds <= 0:
        return {}
    result: dict[str, float] = {}
    for counter in ("swapins", "swapouts", "pageins", "pageouts", "compressions", "decompressions"):
        if counter not in before or counter not in after:
            continue
        pages_per_second = io_rate(before[counter], after[counter], seconds)
        result[f"{counter}_mib_per_second"] = pages_per_second * page_size / 1024**2
    return result


def measure_rates(
    duration: int,
    processes: list[dict[str, object]],
    runner: Callable[[list[str], float], CommandResult],
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
    rusage_reader: Callable[[int], tuple[int, int]] = read_process_rusage,
    process_refresher: Callable[[], list[dict[str, object]]] | None = None,
    home: str | None = None,
) -> dict[str, object]:
    vm_before_result = _safe_runner(runner, ["/usr/bin/vm_stat"], 5)
    vm_started = time.monotonic()
    io_before = snapshot_process_io(processes, reader=rusage_reader, current_uid=os.getuid())
    io_started = time.monotonic()
    sleep_fn(duration)
    process_result: CommandResult | None = None
    if process_refresher is None:
        process_result = _safe_runner(
            runner,
            ["/bin/ps", "-Ao", "pid=,ppid=,uid=,%cpu=,rss=,state=,comm="],
            10,
        )
        refreshed_processes = parse_ps(process_result.stdout, home or str(Path.home()))
    else:
        refreshed_processes = process_refresher()
    io_after = snapshot_process_io(refreshed_processes, reader=rusage_reader, current_uid=os.getuid())
    io_elapsed = max(time.monotonic() - io_started, 0.001)
    vm_after_result = _safe_runner(runner, ["/usr/bin/vm_stat"], 5)
    vm_elapsed = max(time.monotonic() - vm_started, 0.001)

    before_processes = io_before["processes"]
    after_processes = io_after["processes"]
    assert isinstance(before_processes, dict) and isinstance(after_processes, dict)
    limitations = [
        limitation
        for result in (vm_before_result, vm_after_result)
        if (limitation := _limitation_for(result)) is not None
    ]
    vm_before = parse_vm_stat(vm_before_result.stdout)
    vm_after = parse_vm_stat(vm_after_result.stdout)
    required_vm_fields = {"page_size_bytes", "swapins", "swapouts"}
    vm_snapshots_valid = required_vm_fields.issubset(vm_before) and required_vm_fields.issubset(
        vm_after
    )
    if not limitations and not vm_snapshots_valid:
        limitations.append("vm_stat: counter snapshots could not be parsed")
    if process_result is not None:
        if (limitation := _limitation_for(process_result)) is not None:
            limitations.append(limitation)
        elif not refreshed_processes:
            limitations.append("ps: refreshed process identities could not be parsed")
    return {
        "vm_rates": _vm_rates(vm_before, vm_after, vm_elapsed) if vm_snapshots_valid else {},
        "process_io": build_process_io_rates(before_processes, after_processes, seconds=io_elapsed),
        "io_attribution": {
            "accessible_processes": min(
                int(io_before["accessible_processes"]), int(io_after["accessible_processes"])
            ),
            "inaccessible_processes": max(
                int(io_before["inaccessible_processes"]), int(io_after["inaccessible_processes"])
            ),
            "skipped_other_user_processes": max(
                int(io_before["skipped_other_user_processes"]),
                int(io_after["skipped_other_user_processes"]),
            ),
        },
        "limitations": limitations,
    }


def _shell_probe_commands(shell: str) -> tuple[list[str], list[str]]:
    if shell == "zsh":
        return ["/bin/zsh", "-dflic", "exit"], ["/bin/zsh", "-lic", "exit"]
    if shell == "bash":
        return ["/bin/bash", "--noprofile", "--norc", "-ic", "exit"], ["/bin/bash", "-lic", "exit"]
    if shell == "fish":
        fish_path = shutil.which("fish") or "fish"
        return [fish_path, "--no-config", "-l", "-c", "exit"], [fish_path, "-l", "-c", "exit"]
    raise ValueError(f"unsupported shell: {shell}")


def measure_shell_startup(
    *,
    shell: str = "zsh",
    runner: Callable[[list[str], float], CommandResult] = run_suppressed_command,
) -> dict[str, object]:
    clean_args, login_args = _shell_probe_commands(shell)
    clean = _safe_runner(runner, clean_args, 5)
    trials = [_safe_runner(runner, login_args, 5) for _ in range(5)]
    successful = [trial.elapsed_seconds for trial in trials if trial.returncode == 0]
    limitations = [
        limitation
        for result in [clean, *trials]
        if (limitation := _limitation_for(result)) is not None
    ]
    result: dict[str, object] = {
        "shell_name": shell,
        "clean_seconds": clean.elapsed_seconds if clean.returncode == 0 else None,
        "trial_count": len(successful),
        "limitations": sorted(set(limitations)),
    }
    if successful:
        ordered = sorted(successful)
        p90_index = max(0, math.ceil(0.9 * len(ordered)) - 1)
        result.update(
            {
                "median_seconds": statistics.median(ordered),
                "p90_seconds": ordered[p90_index],
                "min_seconds": ordered[0],
                "max_seconds": ordered[-1],
            }
        )
    return result


def _redact_io_rows(rows: list[dict[str, object]], home: str) -> list[dict[str, object]]:
    redacted: list[dict[str, object]] = []
    for row in rows:
        item = dict(row)
        if "executable" in item:
            item["executable"] = redact_path(str(item["executable"]), home)
        redacted.append(item)
    return redacted


def collect_report(
    duration: int = 10,
    include_shell: bool = False,
    *,
    shell: str = "zsh",
    include_storage_scan: bool = True,
    runner: Callable[[list[str], float], CommandResult] = run_command,
    platform_name: str | None = None,
    rate_sampler: Callable[[int, list[dict[str, object]], Callable[[list[str], float], CommandResult]], dict[str, object]] = measure_rates,
    shell_runner: Callable[[list[str], float], CommandResult] | None = None,
    startup_scanner: Callable[[str], dict[str, object]] | None = None,
    storage_scanner: Callable[[str, Callable[[list[str], float], CommandResult]], dict[str, object]] | None = None,
    home: str | None = None,
) -> dict[str, object]:
    system_name = platform_name or platform.system()
    if system_name != "Darwin":
        raise UnsupportedPlatformError(f"unsupported platform: {system_name}")
    if duration < 3 or duration > 30:
        raise ValueError("duration must be between 3 and 30 seconds")
    home = home or str(Path.home())

    static_commands = {
        "sw_vers": (["/usr/bin/sw_vers"], 5),
        "hardware": (["/usr/sbin/sysctl", "-n", "hw.model", "hw.logicalcpu", "hw.memsize"], 5),
        "uptime": (["/usr/bin/uptime"], 5),
        "df": (["/bin/df", "-k", "/", "/System/Volumes/Data"], 5),
        "diskutil": (["/usr/sbin/diskutil", "info", "/"], 10),
        "memory_pressure": (["/usr/bin/memory_pressure", "-Q"], 5),
        "swap": (["/usr/sbin/sysctl", "vm.swapusage"], 5),
        "thermal": (["/usr/bin/pmset", "-g", "therm"], 5),
        "power": (["/usr/bin/pmset", "-g", "batt"], 5),
        "assertions": (["/usr/bin/pmset", "-g", "assertions"], 5),
        "battery_ioreg": (["/usr/sbin/ioreg", "-r", "-c", "AppleSmartBattery"], 5),
        "proxy": (["/usr/sbin/scutil", "--proxy"], 5),
        "ifconfig": (["/sbin/ifconfig", "-l"], 5),
        "snapshots": (["/usr/bin/tmutil", "listlocalsnapshots", "/"], 5),
        "ps": (["/bin/ps", "-Ao", "pid=,ppid=,uid=,%cpu=,rss=,state=,comm="], 10),
    }
    static_results = {
        name: _safe_runner(runner, args, timeout)
        for name, (args, timeout) in static_commands.items()
    }
    processes = parse_ps(static_results["ps"].stdout, home)

    sample_count = duration + 1
    top_args = ["/usr/bin/top", "-l", str(sample_count), "-s", "1", "-n", "0"]
    iostat_args = ["/usr/sbin/iostat", "-d", "-c", str(sample_count), "-w", "1"]
    with ThreadPoolExecutor(max_workers=3) as executor:
        top_future = executor.submit(_safe_runner, runner, top_args, duration + 8)
        iostat_future = executor.submit(_safe_runner, runner, iostat_args, duration + 8)
        rate_future = executor.submit(rate_sampler, duration, processes, runner)
        top_result = top_future.result()
        iostat_result = iostat_future.result()
        try:
            rate_data = rate_future.result()
        except Exception as exc:
            rate_data = {
                "vm_rates": {},
                "process_io": [],
                "io_attribution": {"accessible_processes": 0, "inaccessible_processes": 0},
                "limitations": [f"rate sampler: {type(exc).__name__}"],
            }

    hardware = _parse_hardware(static_results["hardware"].stdout)
    logical_cpus = int(hardware.get("logical_cpus", os.cpu_count() or 1))
    load_values = parse_load_average(top_result.stdout) or parse_load_average(static_results["uptime"].stdout)
    load: dict[str, float] = {}
    if load_values:
        load = {
            "one_minute": load_values[0],
            "five_minutes": load_values[1],
            "fifteen_minutes": load_values[2],
            "one_minute_per_cpu": load_values[0] / max(logical_cpus, 1),
        }

    cpu = parse_cpu_samples(top_result.stdout, skip_first=True)
    physmem = parse_physmem(top_result.stdout)
    swap = parse_swapusage(static_results["swap"].stdout)
    pressure_free_pct = parse_memory_pressure(static_results["memory_pressure"].stdout)
    memory: dict[str, object] = {
        "physical_bytes": hardware.get("physical_memory_bytes"),
        **physmem,
        "memory_pressure_free_pct": pressure_free_pct,
        "swap_total_bytes": swap.get("total_bytes"),
        "swap_used_bytes": swap.get("used_bytes"),
        "swap_free_bytes": swap.get("free_bytes"),
        **dict(rate_data.get("vm_rates", {})),
    }

    disk: dict[str, object] = {}
    data_capacity = parse_df(static_results["df"].stdout)
    disk.update(data_capacity)
    diskutil_info = parse_diskutil_info(static_results["diskutil"].stdout)
    disk.update(diskutil_info)
    container_total = int(diskutil_info.get("container_total_bytes") or 0)
    container_free = int(diskutil_info.get("container_free_bytes") or 0)
    if container_total and container_free <= container_total:
        for key, value in data_capacity.items():
            disk[f"data_volume_{key}"] = value
        disk.update(
            {
                "total_bytes": container_total,
                "used_bytes": container_total - container_free,
                "free_bytes": container_free,
                "used_pct": float(diskutil_info["container_used_pct"]),
                "capacity_source": "apfs_container",
            }
        )
    elif data_capacity:
        disk["capacity_source"] = "data_volume"
    disk.update(parse_iostat(iostat_result.stdout))

    top_summary = parse_top_summary(top_result.stdout)
    command_counts = Counter(os.path.basename(str(process["executable"])) for process in processes)
    io_attribution = dict(rate_data.get("io_attribution", {}))
    top_io = aggregate_process_io_rates(
        _redact_io_rows(list(rate_data.get("process_io", [])), home)
    )
    process_report: dict[str, object] = {
        **top_summary,
        "top_cpu": sorted(processes, key=lambda item: float(item["cpu_pct"]), reverse=True)[:10],
        "top_memory": sorted(processes, key=lambda item: int(item["rss_bytes"]), reverse=True)[:10],
        "top_io": top_io,
        "io_attribution": io_attribution,
        "executable_counts": [
            {"executable": executable, "count": count}
            for executable, count in command_counts.most_common(20)
        ],
    }

    limitations = [
        limitation
        for result in [*static_results.values(), top_result, iostat_result]
        if (limitation := _limitation_for(result)) is not None
    ]
    limitations.extend(str(item) for item in rate_data.get("limitations", []))
    inaccessible_io = int(io_attribution.get("inaccessible_processes") or 0)
    skipped_io = int(io_attribution.get("skipped_other_user_processes") or 0)
    if inaccessible_io:
        limitations.append(f"I/O attribution: {inaccessible_io} current-user processes were inaccessible")
    if skipped_io:
        limitations.append(f"I/O attribution: {skipped_io} system/other-user processes were excluded")

    uptime_value = parse_uptime(static_results["uptime"].stdout)
    thermal_status = parse_thermal(static_results["thermal"].stdout)
    power_status = parse_power(static_results["power"].stdout)
    battery_health = parse_battery_health(static_results["battery_ioreg"].stdout)
    power_assertions = parse_power_assertions(static_results["assertions"].stdout)
    proxy_status = parse_proxy_status(static_results["proxy"].stdout)
    network_ifaces = parse_network_interfaces(static_results["ifconfig"].stdout)
    local_snapshots = parse_local_snapshots(static_results["snapshots"].stdout)
    os_version = _parse_sw_vers(static_results["sw_vers"].stdout)

    effective_startup_scanner = startup_scanner
    if effective_startup_scanner is None and runner is run_command:
        effective_startup_scanner = scan_startup_items
    if effective_startup_scanner is not None:
        startup_items = effective_startup_scanner(home)
        limitations.extend(str(item) for item in startup_items.get("limitations", []))
    else:
        startup_items = {"available": False}

    effective_storage_scanner = storage_scanner
    if effective_storage_scanner is None and include_storage_scan and runner is run_command:
        effective_storage_scanner = scan_storage_hotspots
    if include_storage_scan and effective_storage_scanner is not None:
        storage_hotspots = effective_storage_scanner(home, runner)
        limitations.extend(str(item) for item in storage_hotspots.get("limitations", []))
    else:
        storage_hotspots = {"available": False}

    if local_snapshots.get("available"):
        disk["local_snapshots"] = local_snapshots

    network_status: dict[str, object] = {
        "proxy": proxy_status,
        "interfaces": network_ifaces,
    }
    battery_section: dict[str, object] = {
        **battery_health,
        "assertions": power_assertions,
    }

    if not load:
        limitations.append("top/uptime: load averages could not be parsed")
    if int(cpu.get("sample_count") or 0) == 0:
        limitations.append("top: CPU samples could not be parsed")
    if not top_summary:
        limitations.append("top: process summary could not be parsed")
    if not physmem:
        limitations.append("top: physical memory summary could not be parsed")
    if "logical_cpus" not in hardware or "physical_memory_bytes" not in hardware:
        limitations.append("sysctl: hardware facts could not be parsed")
    if not swap:
        limitations.append("swap: usage could not be parsed")
    if pressure_free_pct is None:
        limitations.append("memory_pressure: free percentage could not be parsed")
    if "total_bytes" not in disk or "used_pct" not in disk:
        limitations.append("df: capacity could not be parsed")
    if "smart_status" not in disk:
        limitations.append("diskutil: SMART status could not be parsed")
    elif str(disk["smart_status"]).strip().lower() == "not supported":
        limitations.append("diskutil: SMART status is not supported for this device")
    if int(disk.get("sample_count") or 0) == 0:
        limitations.append("iostat: live samples could not be parsed")
    if not processes:
        limitations.append("ps: process rows could not be parsed")
    if thermal_status.get("available") is not True:
        limitations.append("thermal: status could not be parsed")
    if uptime_value is None:
        limitations.append("uptime: duration could not be parsed")
    if "product_version" not in os_version or "build_version" not in os_version:
        limitations.append("sw_vers: OS version/build could not be parsed")
    if power_status.get("source") is None and power_status.get("battery_pct") is None:
        limitations.append("pmset batt: power status could not be parsed")

    report: dict[str, object] = {
        "schema_version": 1,
        "metadata": {
            "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
            "sampling_duration_seconds": duration,
            "sampler_overhead": "Probes can add transient CPU and I/O load during collection.",
            "architecture": platform.machine(),
            "uptime": uptime_value,
            **os_version,
            **hardware,
        },
        "load": load,
        "cpu": cpu,
        "memory": memory,
        "disk": disk,
        "processes": process_report,
        "thermal": thermal_status,
        "power": power_status,
        "battery": battery_section,
        "startup_items": startup_items,
        "storage_hotspots": storage_hotspots,
        "network": network_status,
        "limitations": sorted(set(limitations)),
    }
    if include_shell:
        effective_shell_runner = shell_runner
        if effective_shell_runner is None:
            effective_shell_runner = run_suppressed_command if runner is run_command else runner
        shell_report = measure_shell_startup(shell=shell, runner=effective_shell_runner)
        report["shell"] = shell_report
        report["limitations"] = sorted(
            set([*report["limitations"], *shell_report.get("limitations", [])])
        )
    return report


_SEVERITY_ORDER = {"critical": 0, "warning": 1, "info": 2}


def _pid_label(row: dict[str, object]) -> str:
    pids = [int(pid) for pid in row.get("pids", [])]
    if pids:
        prefix = "PID" if len(pids) == 1 else "PIDs"
        return f"{prefix} {','.join(str(pid) for pid in pids)}"
    return f"PID {row.get('pid', 'unknown')}"


def _finding(
    severity: str,
    category: str,
    summary: str,
    evidence: str,
    *,
    confidence: str = "measured",
) -> dict[str, str]:
    return {
        "severity": severity,
        "category": category,
        "summary": summary,
        "evidence": evidence,
        "confidence": confidence,
    }


def derive_findings(report: dict[str, object]) -> list[dict[str, str]]:
    """Derive conservative triage flags without declaring a concrete cause."""
    findings: list[dict[str, str]] = []
    load = dict(report.get("load", {}))
    cpu = dict(report.get("cpu", {}))
    memory = dict(report.get("memory", {}))
    disk = dict(report.get("disk", {}))
    processes = dict(report.get("processes", {}))
    thermal = dict(report.get("thermal", {}))

    load_per_cpu = float(load.get("one_minute_per_cpu") or 0)
    if load_per_cpu >= 2:
        findings.append(
            _finding(
                "critical",
                "load",
                "运行队列远高于 CPU 数量",
                f"1 分钟 load/逻辑核 = {load_per_cpu:.2f}",
            )
        )
    elif load_per_cpu >= 1:
        findings.append(
            _finding(
                "warning",
                "load",
                "运行队列已达到 CPU 数量",
                f"1 分钟 load/逻辑核 = {load_per_cpu:.2f}",
            )
        )

    if int(cpu.get("sample_count") or 0) > 0:
        idle = float(cpu.get("idle_avg_pct") or 0)
        system = float(cpu.get("system_avg_pct") or 0)
        if idle < 10:
            findings.append(_finding("critical", "cpu", "CPU 几乎没有空闲", f"平均 idle = {idle:.1f}%"))
        elif idle < 25:
            findings.append(_finding("warning", "cpu", "CPU 空闲余量偏低", f"平均 idle = {idle:.1f}%"))
        if system >= 40:
            findings.append(
                _finding("warning", "cpu_system", "系统态 CPU 偏高", f"平均 system = {system:.1f}%")
            )

    physical = int(memory.get("physical_bytes") or 0)
    compressor = int(memory.get("compressor_bytes") or 0)
    if physical and compressor / physical >= 0.35:
        findings.append(
            _finding(
                "warning",
                "memory",
                "压缩内存占比较高",
                f"compressor/physical = {compressor / physical:.1%}",
            )
        )
    swap_total = int(memory.get("swap_total_bytes") or 0)
    swap_used = int(memory.get("swap_used_bytes") or 0)
    if swap_total and swap_used / swap_total >= 0.8:
        findings.append(
            _finding(
                "warning",
                "memory",
                "Swap 占用很高（macOS 会动态扩展 Swap 容量）",
                f"swap used = {swap_used / swap_total:.1%}",
            )
        )
    pressure_free = memory.get("memory_pressure_free_pct")
    if pressure_free is not None and float(pressure_free) <= 10:
        findings.append(
            _finding("critical", "memory", "当前内存压力很高", f"memory_pressure free = {pressure_free}%")
        )
    elif pressure_free is not None and float(pressure_free) <= 25:
        findings.append(
            _finding("warning", "memory", "当前内存余量偏低", f"memory_pressure free = {pressure_free}%")
        )
    swapout_rate = float(memory.get("swapouts_mib_per_second") or 0)
    if swapout_rate >= 10:
        findings.append(
            _finding("critical", "memory_activity", "正在发生大量换出", f"swapout = {swapout_rate:.1f} MiB/s")
        )
    elif swapout_rate >= 1:
        findings.append(
            _finding("warning", "memory_activity", "检测到持续换出", f"swapout = {swapout_rate:.1f} MiB/s")
        )

    disk_used = disk.get("used_pct")
    if disk_used is not None and float(disk_used) >= 90:
        findings.append(_finding("critical", "disk_capacity", "磁盘可用空间不足", f"used = {float(disk_used):.1f}%"))
    elif disk_used is not None and float(disk_used) >= 80:
        findings.append(_finding("warning", "disk_capacity", "磁盘使用率偏高", f"used = {float(disk_used):.1f}%"))
    smart = str(disk.get("smart_status") or "")
    smart_normalized = smart.strip().lower()
    if smart_normalized and smart_normalized not in {"verified", "not supported"}:
        severity = "critical" if "fail" in smart_normalized or "not verified" in smart_normalized else "warning"
        findings.append(_finding(severity, "disk_health", "磁盘健康状态异常或未知", f"SMART = {smart}"))
    tps = float(disk.get("avg_tps") or 0)
    kb_per_transfer = float(disk.get("avg_kb_per_transfer") or 0)
    if tps >= 5000 and 0 < kb_per_transfer < 16:
        findings.append(
            _finding(
                "warning",
                "disk_activity",
                "磁盘存在持续大量小块 I/O",
                f"{tps:.0f} tps, {kb_per_transfer:.1f} KiB/transfer",
            )
        )

    for row in list(processes.get("top_io", [])):
        read_rate = float(row.get("read_mib_per_second") or 0)
        write_rate = float(row.get("write_mib_per_second") or 0)
        peak = max(read_rate, write_rate)
        if peak < 25:
            continue
        severity = "critical" if peak >= 50 else "warning"
        findings.append(
            _finding(
                severity,
                "process_io",
                f"进程 {row.get('executable', 'unknown')} 持续高 I/O",
                f"{_pid_label(row)}: read {read_rate:.1f} MiB/s, write {write_rate:.1f} MiB/s",
            )
        )

    process_count = int(processes.get("process_count") or 0)
    thread_count = int(processes.get("thread_count") or 0)
    if process_count >= 800 or thread_count >= 10000:
        findings.append(
            _finding(
                "warning",
                "process_scale",
                "进程或线程数量偏高",
                f"processes = {process_count}, threads = {thread_count}",
            )
        )
    if thermal.get("warning") is True:
        findings.append(_finding("critical", "thermal", "检测到温控或性能限制", "pmset therm reported a warning"))

    shell = report.get("shell")
    if isinstance(shell, dict) and shell.get("median_seconds") is not None:
        median = float(shell["median_seconds"])
        if median >= 1:
            findings.append(_finding("critical", "shell", "登录 shell 启动明显偏慢", f"median = {median:.2f}s"))
        elif median >= 0.5:
            findings.append(_finding("warning", "shell", "登录 shell 启动略慢", f"median = {median:.2f}s"))

    startup = report.get("startup_items")
    if isinstance(startup, dict) and startup.get("available"):
        third_party = int(startup.get("third_party_total") or 0)
        if third_party >= 35:
            findings.append(
                _finding("warning", "startup", "第三方后台常驻/启动项数量较多", f"third-party launch items = {third_party}")
            )
        elif third_party >= 20:
            findings.append(
                _finding("info", "startup", "第三方后台启动项略多", f"third-party launch items = {third_party}")
            )

    hotspots = report.get("storage_hotspots")
    if isinstance(hotspots, dict) and hotspots.get("available"):
        reclaimable = int(hotspots.get("estimated_reclaimable_cache_bytes") or 0)
        if reclaimable >= 20 * 1024**3:
            findings.append(
                _finding("warning", "storage_cache", "常见缓存目录占用较大", f"reclaimable caches ≈ {_format_bytes(reclaimable)}")
            )
        elif reclaimable >= 10 * 1024**3:
            findings.append(
                _finding("info", "storage_cache", "常见缓存目录存在可观可回收空间", f"reclaimable caches ≈ {_format_bytes(reclaimable)}")
            )

    snapshots = disk.get("local_snapshots")
    if isinstance(snapshots, dict) and snapshots.get("available"):
        snap_count = int(snapshots.get("total_count") or 0)
        if snap_count >= 10:
            findings.append(
                _finding("warning", "disk_snapshots", "本地 APFS 快照数量较多", f"local snapshots = {snap_count}")
            )

    battery = report.get("battery")
    if isinstance(battery, dict):
        if battery.get("permanent_failure") is True:
            findings.append(_finding("critical", "battery", "电池报告永久故障状态", "PermanentFailureStatus = 1"))
        else:
            health_pct = battery.get("health_pct")
            if health_pct is not None and float(health_pct) < 80:
                findings.append(
                    _finding("warning", "battery", "电池最大容量已低于 80%", f"health = {float(health_pct):.1f}%")
                )
            cycles = battery.get("cycle_count")
            if cycles is not None and int(cycles) >= 1000:
                findings.append(
                    _finding("warning", "battery", "电池循环次数已达到 1000 次以上", f"cycles = {int(cycles)}")
                )
        assertions = battery.get("assertions")
        if isinstance(assertions, dict) and assertions.get("available"):
            long_blockers = [
                row
                for row in list(assertions.get("user_sleep_blockers", []))
                if int(row.get("duration_seconds") or 0) >= 3600
            ]
            if long_blockers:
                top_blocker = long_blockers[0]
                hours = int(top_blocker["duration_seconds"]) / 3600
                findings.append(
                    _finding(
                        "warning",
                        "power_assertions",
                        f"进程 {top_blocker['process']} 长时间阻止系统休眠",
                        f"PID {top_blocker['pid']} ({top_blocker['assertion']}) held for {hours:.1f}h",
                    )
                )

    network = report.get("network")
    if isinstance(network, dict):
        proxy = network.get("proxy")
        if isinstance(proxy, dict) and proxy.get("mixed_pac_and_manual"):
            findings.append(
                _finding("warning", "network_proxy", "系统同时启用了 PAC 与手动代理", "scutil --proxy reported both PAC and manual proxy enabled")
            )
        ifaces = network.get("interfaces")
        if isinstance(ifaces, dict) and int(ifaces.get("utun_count") or 0) >= 12:
            findings.append(
                _finding("info", "network_proxy", "虚拟隧道网卡 (utun) 数量偏多", f"utun interfaces = {int(ifaces['utun_count'])}")
            )

    return sorted(findings, key=lambda item: _SEVERITY_ORDER[item["severity"]])


def _dimension_status(score: int, max_score: int) -> str:
    ratio = score / max_score if max_score else 1.0
    if ratio >= 0.85:
        return "healthy"
    if ratio >= 0.65:
        return "attention"
    return "degraded"


def compute_health_score(report: dict[str, object]) -> dict[str, object]:
    """Compute a transparent, deterministic 0-100 macOS health score across 6 dimensions."""
    load = dict(report.get("load", {}))
    cpu = dict(report.get("cpu", {}))
    memory = dict(report.get("memory", {}))
    disk = dict(report.get("disk", {}))
    processes = dict(report.get("processes", {}))
    thermal = dict(report.get("thermal", {}))
    shell = report.get("shell") if isinstance(report.get("shell"), dict) else {}
    startup = report.get("startup_items") if isinstance(report.get("startup_items"), dict) else {}
    hotspots = report.get("storage_hotspots") if isinstance(report.get("storage_hotspots"), dict) else {}
    battery = report.get("battery") if isinstance(report.get("battery"), dict) else {}
    network = report.get("network") if isinstance(report.get("network"), dict) else {}

    dimensions: dict[str, dict[str, object]] = {}

    def _finish(key: str, label: str, max_score: int, deductions: list[dict[str, object]], available: bool) -> None:
        total_deduct = sum(int(item["points"]) for item in deductions)
        value = max(0, max_score - total_deduct)
        dimensions[key] = {
            "label": label,
            "score": value,
            "max_score": max_score,
            "status": _dimension_status(value, max_score) if available else "unavailable",
            "available": available,
            "deductions": deductions,
        }

    # 1. CPU & Thermal (25)
    cpu_deduct: list[dict[str, object]] = []
    cpu_available = bool(load or int(cpu.get("sample_count") or 0) > 0 or thermal.get("available"))
    load_per_cpu = float(load.get("one_minute_per_cpu") or 0)
    if load_per_cpu >= 2:
        cpu_deduct.append({"points": 10, "reason": f"1m load/CPU = {load_per_cpu:.2f}"})
    elif load_per_cpu >= 1:
        cpu_deduct.append({"points": 5, "reason": f"1m load/CPU = {load_per_cpu:.2f}"})
    if int(cpu.get("sample_count") or 0) > 0:
        idle = float(cpu.get("idle_avg_pct") or 0)
        system = float(cpu.get("system_avg_pct") or 0)
        if idle < 10:
            cpu_deduct.append({"points": 10, "reason": f"CPU idle = {idle:.1f}%"})
        elif idle < 25:
            cpu_deduct.append({"points": 5, "reason": f"CPU idle = {idle:.1f}%"})
        if system >= 40:
            cpu_deduct.append({"points": 5, "reason": f"CPU system = {system:.1f}%"})
    if thermal.get("warning") is True:
        cpu_deduct.append({"points": 10, "reason": "thermal throttling warning"})
    _finish("cpu_thermal", "CPU & Thermal", 25, cpu_deduct, cpu_available)

    # 2. Memory & Paging (25)
    mem_deduct: list[dict[str, object]] = []
    mem_available = bool(memory.get("physical_bytes") or memory.get("memory_pressure_free_pct") is not None)
    pressure_free = memory.get("memory_pressure_free_pct")
    if pressure_free is not None:
        if float(pressure_free) <= 10:
            mem_deduct.append({"points": 12, "reason": f"memory pressure free = {pressure_free}%"})
        elif float(pressure_free) <= 25:
            mem_deduct.append({"points": 6, "reason": f"memory pressure free = {pressure_free}%"})
    swapout_rate = float(memory.get("swapouts_mib_per_second") or 0)
    if swapout_rate >= 10:
        mem_deduct.append({"points": 10, "reason": f"swapout = {swapout_rate:.1f} MiB/s"})
    elif swapout_rate >= 1:
        mem_deduct.append({"points": 5, "reason": f"swapout = {swapout_rate:.1f} MiB/s"})
    physical = int(memory.get("physical_bytes") or 0)
    compressor = int(memory.get("compressor_bytes") or 0)
    if physical and compressor / physical >= 0.35:
        mem_deduct.append({"points": 5, "reason": f"compressor = {compressor / physical:.1%} of RAM"})
    _finish("memory", "Memory & Paging", 25, mem_deduct, mem_available)

    # 3. Storage Capacity, Health & I/O (20)
    disk_deduct: list[dict[str, object]] = []
    disk_available = bool("used_pct" in disk or int(disk.get("sample_count") or 0) > 0)
    disk_used = disk.get("used_pct")
    if disk_used is not None:
        if float(disk_used) >= 90:
            disk_deduct.append({"points": 10, "reason": f"disk used = {float(disk_used):.1f}%"})
        elif float(disk_used) >= 80:
            disk_deduct.append({"points": 5, "reason": f"disk used = {float(disk_used):.1f}%"})
    smart = str(disk.get("smart_status") or "").strip().lower()
    if smart and smart not in {"verified", "not supported"}:
        disk_deduct.append({"points": 10 if "fail" in smart or "not verified" in smart else 4, "reason": f"SMART = {disk.get('smart_status')}"})
    tps = float(disk.get("avg_tps") or 0)
    kb_per_transfer = float(disk.get("avg_kb_per_transfer") or 0)
    if tps >= 5000 and 0 < kb_per_transfer < 16:
        disk_deduct.append({"points": 4, "reason": f"small-block I/O = {tps:.0f} tps"})
    peak_proc_io = max(
        (
            max(float(row.get("read_mib_per_second") or 0), float(row.get("write_mib_per_second") or 0))
            for row in list(processes.get("top_io", []))
        ),
        default=0.0,
    )
    if peak_proc_io >= 50:
        disk_deduct.append({"points": 6, "reason": f"top process I/O = {peak_proc_io:.1f} MiB/s"})
    elif peak_proc_io >= 25:
        disk_deduct.append({"points": 3, "reason": f"top process I/O = {peak_proc_io:.1f} MiB/s"})
    reclaimable = int(hotspots.get("estimated_reclaimable_cache_bytes") or 0)
    if hotspots.get("available"):
        if reclaimable >= 20 * 1024**3:
            disk_deduct.append({"points": 3, "reason": f"reclaimable caches ≈ {_format_bytes(reclaimable)}"})
        elif reclaimable >= 10 * 1024**3:
            disk_deduct.append({"points": 1, "reason": f"reclaimable caches ≈ {_format_bytes(reclaimable)}"})
    snapshots = disk.get("local_snapshots") if isinstance(disk.get("local_snapshots"), dict) else {}
    if snapshots.get("available") and int(snapshots.get("total_count") or 0) >= 10:
        disk_deduct.append({"points": 2, "reason": f"local snapshots = {int(snapshots['total_count'])}"})
    _finish("storage", "Storage & Disk I/O", 20, disk_deduct, disk_available)

    # 4. Background Load & Startup (15)
    bg_deduct: list[dict[str, object]] = []
    bg_available = bool(processes.get("process_count") or startup.get("available") or shell.get("median_seconds") is not None)
    if int(processes.get("process_count") or 0) >= 800 or int(processes.get("thread_count") or 0) >= 10000:
        bg_deduct.append(
            {
                "points": 5,
                "reason": f"processes = {processes.get('process_count')}, threads = {processes.get('thread_count')}",
            }
        )
    if startup.get("available"):
        third_party = int(startup.get("third_party_total") or 0)
        if third_party >= 35:
            bg_deduct.append({"points": 6, "reason": f"third-party launch items = {third_party}"})
        elif third_party >= 20:
            bg_deduct.append({"points": 3, "reason": f"third-party launch items = {third_party}"})
    if shell.get("median_seconds") is not None:
        median = float(shell["median_seconds"])
        if median >= 1.0:
            bg_deduct.append({"points": 6, "reason": f"login shell median = {median:.2f}s"})
        elif median >= 0.5:
            bg_deduct.append({"points": 3, "reason": f"login shell median = {median:.2f}s"})
    _finish("background_startup", "Background & Startup", 15, bg_deduct, bg_available)

    # 5. Battery & Power Assertions (10)
    bat_deduct: list[dict[str, object]] = []
    assertions = battery.get("assertions") if isinstance(battery.get("assertions"), dict) else {}
    bat_available = bool(battery.get("available") or assertions.get("available"))
    if battery.get("permanent_failure") is True:
        bat_deduct.append({"points": 10, "reason": "permanent battery failure"})
    else:
        health_pct = battery.get("health_pct")
        if health_pct is not None:
            if float(health_pct) < 80:
                bat_deduct.append({"points": 6, "reason": f"battery health = {float(health_pct):.1f}%"})
            elif float(health_pct) < 85:
                bat_deduct.append({"points": 3, "reason": f"battery health = {float(health_pct):.1f}%"})
        cycles = battery.get("cycle_count")
        if cycles is not None:
            if int(cycles) >= 1000:
                bat_deduct.append({"points": 4, "reason": f"cycle count = {int(cycles)}"})
            elif int(cycles) >= 700:
                bat_deduct.append({"points": 2, "reason": f"cycle count = {int(cycles)}"})
    if assertions.get("available"):
        long_blockers = [
            row
            for row in list(assertions.get("user_sleep_blockers", []))
            if int(row.get("duration_seconds") or 0) >= 3600
        ]
        if long_blockers:
            bat_deduct.append({"points": 3, "reason": f"sleep blocker: {long_blockers[0]['process']}"})
    _finish("battery_power", "Battery & Power", 10, bat_deduct, bat_available)

    # 6. Network & Proxy Hygiene (5)
    net_deduct: list[dict[str, object]] = []
    proxy = network.get("proxy") if isinstance(network.get("proxy"), dict) else {}
    ifaces = network.get("interfaces") if isinstance(network.get("interfaces"), dict) else {}
    net_available = bool(proxy.get("available") or ifaces.get("available"))
    if proxy.get("mixed_pac_and_manual"):
        net_deduct.append({"points": 3, "reason": "PAC and manual proxy both enabled"})
    if int(ifaces.get("utun_count") or 0) >= 12:
        net_deduct.append({"points": 2, "reason": f"utun interfaces = {int(ifaces['utun_count'])}"})
    _finish("network_proxy", "Network & Proxy", 5, net_deduct, net_available)

    total_score = sum(int(dim["score"]) for dim in dimensions.values())
    if total_score >= 90:
        grade, grade_label = "A", "健康"
    elif total_score >= 75:
        grade, grade_label = "B", "良好"
    elif total_score >= 60:
        grade, grade_label = "C", "亚健康"
    else:
        grade, grade_label = "D", "明显瓶颈"

    covered = sum(1 for dim in dimensions.values() if dim["available"])
    return {
        "total": total_score,
        "max_total": 100,
        "grade": grade,
        "grade_label": grade_label,
        "dimensions_covered": covered,
        "dimensions_total": len(dimensions),
        "dimensions": dimensions,
    }


_PRIORITY_ORDER = {"P0": 0, "P1": 1, "P2": 2}


def build_optimization_plan(
    report: dict[str, object],
    findings: list[dict[str, str]],
) -> list[dict[str, str]]:
    """Build a prioritized, evidence-backed, read-only-first optimization plan."""
    plan: list[dict[str, str]] = []
    by_category: dict[str, list[dict[str, str]]] = {}
    for item in findings:
        by_category.setdefault(item["category"], []).append(item)

    processes = dict(report.get("processes", {}))
    hotspots = report.get("storage_hotspots") if isinstance(report.get("storage_hotspots"), dict) else {}
    startup = report.get("startup_items") if isinstance(report.get("startup_items"), dict) else {}

    def _add(
        priority: str,
        category: str,
        title: str,
        impact: str,
        risk: str,
        evidence: str,
        safe_next_step: str,
    ) -> None:
        plan.append(
            {
                "priority": priority,
                "category": category,
                "title": title,
                "impact": impact,
                "risk": risk,
                "evidence": evidence,
                "safe_next_step": safe_next_step,
            }
        )

    if "process_io" in by_category:
        top_io_rows = list(processes.get("top_io", []))
        sample_pid = top_io_rows[0].get("pid") if top_io_rows else None
        pid_hint = str(sample_pid) if sample_pid is not None else "<pid>"
        _add(
            "P0",
            "process_io",
            "定位持续高磁盘 I/O 进程的实际读写文件与调用栈",
            "消除由单一异常进程或反复校验导致的系统卡顿与 SSD 写入放大",
            "low",
            by_category["process_io"][0]["evidence"],
            f"先运行只读命令确认文件和调用栈：lsof -n -P -p {pid_hint} && sample {pid_hint} 3 5 -file /dev/stdout",
        )

    if "thermal" in by_category or "cpu" in by_category or "load" in by_category:
        top_cpu = list(processes.get("top_cpu", []))
        suspect = str(top_cpu[0].get("executable")) if top_cpu else "Top CPU 进程"
        ev = (
            by_category.get("thermal")
            or by_category.get("cpu")
            or by_category.get("load")
            or [{}]
        )[0].get("evidence", "")
        _add(
            "P0",
            "cpu_thermal",
            f"核查持续高 CPU / 温控降频来源（当前首位：{suspect}）",
            "恢复 CPU 频率与交互响应速度，降低风扇噪音与机身温度",
            "low",
            str(ev),
            "先用活动监视器或复测 10 秒采样确认是否为持续占用（排除瞬时编译/索引），确认无用后再由用户手动退出对应应用。",
        )

    active_mem_findings = [
        item
        for item in by_category.get("memory", [])
        if "Swap 占用很高" not in item.get("summary", "")
    ]
    if active_mem_findings or "memory_activity" in by_category:
        ev = (by_category.get("memory_activity") or active_mem_findings or [{}])[0].get("evidence", "")
        top_mem = list(processes.get("top_memory", []))
        top_mem_names = ", ".join(os.path.basename(str(r.get("executable", ""))) for r in top_mem[:3])
        _add(
            "P0",
            "memory",
            f"收紧常驻内存占用（当前居前：{top_mem_names or '见 Top Memory'}）",
            "降低内存压缩与 Swap 换出，缓解切应用卡顿与掉帧",
            "low",
            str(ev),
            "优先关闭闲置浏览器标签/未使用的 Electron 或虚拟机，再重跑 10 秒采样观察 memory_pressure 与 swapout 是否下降。",
        )

    if "power_assertions" in by_category:
        _add(
            "P0",
            "power_assertions",
            "核查长时间阻止系统休眠的用户进程",
            "防止合盖不休眠导致的待机掉电与背包发热",
            "low",
            by_category["power_assertions"][0]["evidence"],
            "运行 pmset -g assertions 确认该进程是否仍在执行有效任务；若为闲置应用，可手动退出或调整其后台设置。",
        )

    if "disk_capacity" in by_category or "storage_cache" in by_category:
        safe_caches = [
            f"{item['path']} ({_format_bytes(item['size_bytes'])})"
            for item in list(hotspots.get("hotspots", []))
            if item.get("kind") == "safe_cache" and int(item.get("size_bytes") or 0) >= 1024**3
        ]
        ev = (by_category.get("disk_capacity") or by_category.get("storage_cache") or [{}])[0].get("evidence", "")
        cache_hint = "；".join(safe_caches[:3]) if safe_caches else "常见开发缓存目录"
        _add(
            "P1",
            "storage",
            f"按白名单复核并清理可安全重建的缓存（{cache_hint}）",
            "释放 APFS 可用空间，为虚拟内存 Swap 与系统更新留出至少 15%-20% 余量",
            "medium",
            str(ev),
            "先做只读预览（例如 brew cleanup -n、du -sh ~/Library/Developer/Xcode/DerivedData），经用户确认后再逐项清理。",
        )

    if "disk_snapshots" in by_category:
        _add(
            "P1",
            "disk_snapshots",
            "复核本地 APFS / Time Machine 快照堆积情况",
            "避免过期快照长期占用可清除空间",
            "medium",
            by_category["disk_snapshots"][0]["evidence"],
            "运行 tmutil listlocalsnapshots / 核对快照日期；仅在磁盘空间紧张且取得明确授权后考虑清理旧快照。",
        )

    if "startup" in by_category or "process_scale" in by_category:
        vendors = ", ".join(str(v.get("vendor")) for v in list(startup.get("top_vendors", []))[:4])
        ev = (by_category.get("startup") or by_category.get("process_scale") or [{}])[0].get("evidence", "")
        _add(
            "P1",
            "startup",
            f"精简不需要的第三方开机启动与后台常驻项（主要前缀：{vendors or '见 LaunchAgents'}）",
            "降低常驻进程/线程基数、开机耗时与后台唤醒频率",
            "medium",
            str(ev),
            "先在「系统设置 → 通用 → 登录项与扩展」中检查并关闭非必需后台项，再列出 ~/Library/LaunchAgents 核对残留 plist。",
        )

    if "shell" in by_category:
        _add(
            "P1",
            "shell",
            "排查登录 Shell 启动慢的初始化插件或版本管理器",
            "将 Terminal/iTerm/Ghostty 首次打开耗时压到 0.3s 以内",
            "low",
            by_category["shell"][0]["evidence"],
            "只读检查 ~/.zshrc 与 ~/.zprofile 中的同步初始化器（如 nvm、conda、pyenv、compinit），改为懒加载或缓存补全脚本。",
        )

    if "network_proxy" in by_category:
        _add(
            "P1",
            "network_proxy",
            "梳理系统网络代理配置，避免 PAC 与手动代理叠加冲突",
            "减少部分域名访问异常、超时或重复分流开销",
            "low",
            by_category["network_proxy"][0]["evidence"],
            "运行 scutil --proxy 核对当前代理开关，在「系统设置 → 网络 → 代理」中只保留一种主分流方式。",
        )

    if "disk_health" in by_category:
        _add(
            "P0",
            "disk_health",
            "立即备份关键数据并复核 SSD SMART 健康状态",
            "降低潜在存储介质故障导致的数据丢失风险",
            "low",
            by_category["disk_health"][0]["evidence"],
            "优先完成重要资料异地备份，并用磁盘工具「急救」或 Apple 诊断做进一步硬件检查。",
        )

    if "battery" in by_category:
        _add(
            "P2",
            "battery",
            "关注电池老化状态，开启优化电池充电并评估维保时机",
            "避免电池峰值供电能力下降引发的意外降频或续航骤降",
            "low",
            by_category["battery"][0]["evidence"],
            "在「系统设置 → 电池 → 电池健康」确认官方建议，并保持「优化电池充电」处于开启状态。",
        )

    return sorted(plan, key=lambda item: _PRIORITY_ORDER.get(item["priority"], 9))


def _with_findings(report: dict[str, object]) -> dict[str, object]:
    payload = dict(report)
    findings = derive_findings(report)
    payload["findings"] = findings
    payload["score"] = compute_health_score(report)
    payload["optimization_plan"] = build_optimization_plan(report, findings)
    return payload


def render_json(report: dict[str, object]) -> str:
    return json.dumps(_with_findings(report), ensure_ascii=False, indent=2)


def _format_bytes(value: object) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "n/a"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(number) < 1024 or unit == "TiB":
            return f"{number:.1f} {unit}"
        number /= 1024
    return "n/a"


def _format_number(value: object, digits: int = 1) -> str:
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return "n/a"


def render_markdown(report: dict[str, object]) -> str:
    payload = _with_findings(report)
    metadata = dict(payload.get("metadata", {}))
    load = dict(payload.get("load", {}))
    cpu = dict(payload.get("cpu", {}))
    memory = dict(payload.get("memory", {}))
    disk = dict(payload.get("disk", {}))
    processes = dict(payload.get("processes", {}))
    thermal = dict(payload.get("thermal", {}))
    power = dict(payload.get("power", {}))
    attribution = dict(processes.get("io_attribution", {}))
    score = dict(payload.get("score", {}))
    lines = [
        "# macOS Health & Performance Snapshot",
        "",
        f"- Time: {metadata.get('timestamp', 'n/a')}",
        f"- macOS: {metadata.get('product_version', 'n/a')} (build {metadata.get('build_version', 'n/a')})",
        f"- Model: {metadata.get('model', 'n/a')} / {metadata.get('logical_cpus', 'n/a')} logical CPUs",
        f"- Sampling window: {metadata.get('sampling_duration_seconds', 'n/a')}s",
        f"- Uptime: {metadata.get('uptime', 'n/a')}",
        f"- Sampler overhead: {metadata.get('sampler_overhead', 'Probes can add transient CPU and I/O load during collection.')}",
        "",
        "## Health Score",
        "",
        f"- Overall: **{score.get('total', 'n/a')} / {score.get('max_total', 100)}** "
        f"(Grade {score.get('grade', 'n/a')} — {score.get('grade_label', 'n/a')}; "
        f"{score.get('dimensions_covered', 0)}/{score.get('dimensions_total', 6)} dimensions measured)",
        "",
        "| Dimension | Score | Status | Deductions |",
        "|---|---:|---|---|",
    ]
    for dim in dict(score.get("dimensions", {})).values():
        deductions = list(dim.get("deductions", []))
        deduct_text = (
            "; ".join(f"-{d['points']} ({d['reason']})" for d in deductions)
            if deductions
            else ("none" if dim.get("available") else "probe unavailable (no penalty)")
        )
        lines.append(
            f"| {dim.get('label')} | {dim.get('score')}/{dim.get('max_score')} | {dim.get('status')} | {deduct_text} |"
        )

    lines.extend(["", "## Findings", ""])
    findings = list(payload.get("findings", []))
    if findings:
        for item in findings:
            lines.append(
                f"- [{str(item['severity']).upper()}][{item['confidence']}] "
                f"{item['summary']} — {item['evidence']}"
            )
    else:
        lines.append("- No advisory threshold was crossed in this sampling window.")

    lines.extend(
        [
            "",
            "## Metrics",
            "",
            f"- Load (1/5/15m): {_format_number(load.get('one_minute'))} / {_format_number(load.get('five_minutes'))} / {_format_number(load.get('fifteen_minutes'))}",
            f"- CPU avg user/system/idle: {_format_number(cpu.get('user_avg_pct'))}% / {_format_number(cpu.get('system_avg_pct'))}% / {_format_number(cpu.get('idle_avg_pct'))}%",
            f"- Physical memory: {_format_bytes(memory.get('physical_bytes'))}",
            f"- Memory used/compressor/free: {_format_bytes(memory.get('used_bytes'))} / {_format_bytes(memory.get('compressor_bytes'))} / {_format_bytes(memory.get('unused_bytes'))}",
            f"- Memory pressure free: {_format_number(memory.get('memory_pressure_free_pct'), 0)}%",
            f"- Swap used/total: {_format_bytes(memory.get('swap_used_bytes'))} / {_format_bytes(memory.get('swap_total_bytes'))}",
            f"- Swap activity in/out: {_format_number(memory.get('swapins_mib_per_second'), 3)} / {_format_number(memory.get('swapouts_mib_per_second'), 3)} MiB/s",
            f"- Disk used: {_format_number(disk.get('used_pct'))}%; SMART: {disk.get('smart_status', 'unavailable')}",
            f"- Disk avg: {_format_number(disk.get('avg_mib_per_second'))} MiB/s, {_format_number(disk.get('avg_tps'), 0)} tps, {_format_number(disk.get('avg_kb_per_transfer'))} KiB/transfer",
            f"- Processes/running/stuck/threads: {processes.get('process_count', 'n/a')} / {processes.get('running_count', 'n/a')} / {processes.get('stuck_count', 'n/a')} / {processes.get('thread_count', 'n/a')}",
            f"- Thermal warning: {thermal.get('warning', 'unavailable')}",
            f"- Power: {power.get('source', 'unavailable')}; battery {power.get('battery_pct', 'n/a')}%",
            f"- Attribution accessible/inaccessible/excluded: {attribution.get('accessible_processes', 0)} / {attribution.get('inaccessible_processes', 0)} / {attribution.get('skipped_other_user_processes', 0)}",
        ]
    )

    top_cpu = list(processes.get("top_cpu", []))[:5]
    if top_cpu:
        lines.extend(["", "## Top CPU Processes", "", "| PID | Executable | CPU | RSS |", "|---:|---|---:|---:|"])
        for row in top_cpu:
            lines.append(
                f"| {row.get('pid')} | {row.get('executable')} | {float(row.get('cpu_pct') or 0):.1f}% | {_format_bytes(row.get('rss_bytes'))} |"
            )
    top_memory = list(processes.get("top_memory", []))[:5]
    if top_memory:
        lines.extend(["", "## Top Memory Processes", "", "| PID | Executable | RSS | CPU |", "|---:|---|---:|---:|"])
        for row in top_memory:
            lines.append(
                f"| {row.get('pid')} | {row.get('executable')} | {_format_bytes(row.get('rss_bytes'))} | {float(row.get('cpu_pct') or 0):.1f}% |"
            )
    top_io = list(processes.get("top_io", []))[:10]
    if top_io:
        lines.extend(["", "## Per-executable I/O", ""])
        for row in top_io:
            lines.append(
                f"- {_pid_label(row)} {row.get('executable')}: read {float(row.get('read_mib_per_second') or 0):.1f} MiB/s, write {float(row.get('write_mib_per_second') or 0):.1f} MiB/s"
            )

    shell = payload.get("shell")
    if isinstance(shell, dict):
        shell_name = str(shell.get("shell_name") or "zsh")
        lines.extend(
            [
                "",
                "## Shell startup",
                "",
                f"- Clean {shell_name}: {shell.get('clean_seconds', 'n/a')}s",
                f"- Login {shell_name} median/P90: {shell.get('median_seconds', 'n/a')}s / {shell.get('p90_seconds', 'n/a')}s",
            ]
        )

    battery = payload.get("battery")
    if isinstance(battery, dict) and (battery.get("available") or (isinstance(battery.get("assertions"), dict) and battery["assertions"].get("available"))):
        lines.extend(["", "## Battery & Power Assertions", ""])
        if battery.get("installed") is False:
            lines.append("- Battery: not installed (desktop Mac)")
        elif battery.get("available"):
            lines.append(
                f"- Battery health: {_format_number(battery.get('health_pct'))}%; "
                f"cycles: {battery.get('cycle_count', 'n/a')} / {battery.get('design_cycle_count', 'n/a')}; "
                f"permanent failure: {battery.get('permanent_failure', False)}"
            )
        assertions = battery.get("assertions") if isinstance(battery.get("assertions"), dict) else {}
        blockers = list(assertions.get("user_sleep_blockers", []))
        if blockers:
            for item in blockers[:5]:
                hrs = int(item.get("duration_seconds") or 0) / 3600
                lines.append(
                    f"- Sleep blocker: PID {item.get('pid')} {item.get('process')} ({item.get('assertion')}, {hrs:.1f}h)"
                )
        elif assertions.get("available"):
            lines.append("- User sleep blockers: none detected.")

    startup = payload.get("startup_items")
    if isinstance(startup, dict) and startup.get("available"):
        lines.extend(
            [
                "",
                "## Startup & Background Items",
                "",
                f"- LaunchAgents (user/system) & LaunchDaemons: "
                f"{startup.get('user_launch_agents', 0)} / {startup.get('system_launch_agents', 0)} / {startup.get('system_launch_daemons', 0)} "
                f"(third-party total: {startup.get('third_party_total', 0)})",
            ]
        )
        top_vendors = list(startup.get("top_vendors", []))
        if top_vendors:
            summary = ", ".join(f"{v['vendor']} ({v['count']})" for v in top_vendors[:6])
            lines.append(f"- Top third-party prefixes: {summary}")

    hotspots = payload.get("storage_hotspots")
    if isinstance(hotspots, dict) and hotspots.get("available"):
        lines.extend(
            [
                "",
                "## Storage Hotspots",
                "",
                f"- Estimated reclaimable safe caches: {_format_bytes(hotspots.get('estimated_reclaimable_cache_bytes'))}",
                "",
                "| Path | Category | Size |",
                "|---|---|---:|",
            ]
        )
        for item in list(hotspots.get("hotspots", []))[:8]:
            lines.append(
                f"| `{item.get('path')}` | {item.get('kind')} | {_format_bytes(item.get('size_bytes'))} |"
            )

    network = payload.get("network")
    if isinstance(network, dict):
        proxy = network.get("proxy") if isinstance(network.get("proxy"), dict) else {}
        ifaces = network.get("interfaces") if isinstance(network.get("interfaces"), dict) else {}
        if proxy.get("available") or ifaces.get("available"):
            lines.extend(["", "## Network & Proxy", ""])
            if proxy.get("available"):
                lines.append(
                    f"- Proxy enabled (HTTP/HTTPS/SOCKS/PAC): "
                    f"{proxy.get('http_enabled', False)} / {proxy.get('https_enabled', False)} / "
                    f"{proxy.get('socks_enabled', False)} / {proxy.get('pac_enabled', False)}"
                )
            if ifaces.get("available"):
                lines.append(
                    f"- Network interfaces: {ifaces.get('interface_count', 'n/a')} total, {ifaces.get('utun_count', 0)} utun"
                )

    opt_plan = list(payload.get("optimization_plan", []))
    lines.extend(["", "## Optimization Plan (Read-Only Advisory)", ""])
    if opt_plan:
        for item in opt_plan:
            lines.append(
                f"- **[{item['priority']}][risk:{item['risk']}] {item['title']}**\n"
                f"  - Evidence: {item['evidence']}\n"
                f"  - Expected impact: {item['impact']}\n"
                f"  - Safe next step: {item['safe_next_step']}"
            )
    else:
        lines.append("- No optimization actions triggered from measured signals in this window.")

    lines.extend(["", "## Limitations", ""])
    limitations = list(payload.get("limitations", []))
    if limitations:
        lines.extend(f"- {item}" for item in limitations)
    else:
        lines.append("- None reported.")
    return "\n".join(lines)


def parse_duration(value: str) -> int:
    try:
        duration = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("duration must be an integer") from exc
    if duration < 3 or duration > 30:
        raise argparse.ArgumentTypeError("duration must be between 3 and 30 seconds")
    return duration


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Collect read-only macOS health and performance diagnostics")
    parser.add_argument("--duration", type=parse_duration, default=10, help="sampling seconds, from 3 to 30")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown", help="output format")
    parser.add_argument(
        "--include-shell",
        action="store_true",
        help="time one clean and five real login shell startups; real startup files may have side effects",
    )
    parser.add_argument(
        "--shell",
        choices=("zsh", "bash", "fish"),
        default="zsh",
        help="shell to probe when --include-shell is set (default: zsh)",
    )
    parser.add_argument(
        "--no-storage-scan",
        action="store_true",
        help="skip bounded size checks on well-known cache and user storage directories",
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    collector: Callable[..., dict[str, object]] = collect_report,
    platform_name: str | None = None,
    stdout=None,
    stderr=None,
) -> int:
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr
    system_name = platform_name or platform.system()
    if system_name != "Darwin":
        stderr.write("This collector supports macOS only.\n")
        return 2
    args = build_parser().parse_args(argv)
    try:
        report = collector(
            duration=args.duration,
            include_shell=args.include_shell,
            shell=args.shell,
            include_storage_scan=not args.no_storage_scan,
            platform_name=system_name,
        )
        rendered = render_json(report) if args.format == "json" else render_markdown(report)
        stdout.write(rendered + "\n")
    except BrokenPipeError:
        return 0
    except UnsupportedPlatformError as exc:
        stderr.write(f"{exc}\n")
        return 2
    except (OSError, RuntimeError, ValueError) as exc:
        stderr.write(f"collection failed: {exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
