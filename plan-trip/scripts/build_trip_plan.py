#!/usr/bin/env python3
"""Validate structured trip plans, audit pacing/budget, and render Markdown or offline HTML handbooks."""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path
from typing import Any, Sequence


VALID_BOOKING_STATUSES = {
    "confirmed": ("Confirmed", "st-confirmed"),
    "reserved": ("Reserved (Pay Later)", "st-reserved"),
    "planned": ("Planned", "st-planned"),
    "optional": ("Optional / Plan B", "st-optional"),
}

VALID_VERIFICATION_LEVELS = {"official", "community", "unverified"}
VALID_TIME_SLOTS = ("morning", "afternoon", "evening", "all_day", "transit")
DEFAULT_HTML_OUTPUT = Path("trip-plans/trip-handbook.html")
DEFAULT_MD_OUTPUT = Path("trip-plans/itinerary.md")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


class PlanValidationError(ValueError):
    """Raised when a trip plan JSON payload fails schema validation."""


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def _safe_json_for_script(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False)
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _as_str_list(value: Any, field: str, errors: list[str]) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        errors.append(f"{field} must be a list of strings")
        return []
    return [item.strip() for item in value if item.strip()]


def _as_non_negative_number(value: Any, field: str, errors: list[str], *, allow_none: bool = True) -> float | None:
    if value is None:
        if not allow_none:
            errors.append(f"{field} is required")
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        errors.append(f"{field} must be a non-negative number")
        return None
    return float(value)


def _parse_iso_date(value: Any, field: str, errors: list[str]) -> str:
    if not isinstance(value, str) or not value.strip():
        errors.append(f"{field} must be an ISO date string (YYYY-MM-DD)")
        return ""
    text = value.strip()
    try:
        date.fromisoformat(text)
    except ValueError:
        errors.append(f"{field} must be a valid YYYY-MM-DD date, got {text!r}")
    return text


def validate_plan(payload: Any) -> dict[str, Any]:
    """Validate and normalize a structured trip plan JSON payload."""
    errors: list[str] = []
    if not isinstance(payload, dict):
        raise PlanValidationError("trip plan payload must be a JSON object")

    title = payload.get("title")
    if not isinstance(title, str) or not title.strip():
        errors.append("title must be a non-empty string")

    destination = payload.get("destination")
    if not isinstance(destination, str) or not destination.strip():
        errors.append("destination must be a non-empty string")

    summary = payload.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        errors.append("summary must be a non-empty string")

    currency = str(payload.get("currency") or "CNY").strip()
    travelers = str(payload.get("travelers") or "2 adults").strip()
    pace = str(payload.get("pace") or "balanced").strip()
    transport_mode = str(payload.get("transport_mode") or "mixed").strip()
    updated_at = str(
        payload.get("updated_at") or datetime.now().astimezone().strftime("%Y-%m-%d")
    ).strip()

    # Validate sources
    raw_sources = payload.get("sources", [])
    if raw_sources is None:
        raw_sources = []
    if not isinstance(raw_sources, list):
        errors.append("sources must be a list")
        raw_sources = []
    sources: list[dict[str, str]] = []
    source_ids: set[str] = set()
    for index, item in enumerate(raw_sources, start=1):
        prefix = f"sources[{index - 1}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix} must be an object")
            continue
        sid = str(item.get("id") or f"SRC-{index:02d}").strip()
        if not sid or sid in source_ids:
            errors.append(f"{prefix}.id must be a unique non-empty string")
        else:
            source_ids.add(sid)
        stitle = str(item.get("title") or "").strip()
        if not stitle:
            errors.append(f"{prefix}.title must be a non-empty string")
        kind = str(item.get("kind") or "official").strip()
        if kind not in VALID_VERIFICATION_LEVELS:
            errors.append(f"{prefix}.kind must be one of: {', '.join(sorted(VALID_VERIFICATION_LEVELS))}")
        sources.append(
            {
                "id": sid,
                "kind": kind,
                "title": stitle,
                "url": str(item.get("url") or "").strip(),
                "checked_at": str(item.get("checked_at") or "").strip(),
                "note": str(item.get("note") or "").strip(),
            }
        )

    # Validate bookings / budget ledger
    raw_bookings = payload.get("bookings", [])
    if raw_bookings is None:
        raw_bookings = []
    if not isinstance(raw_bookings, list):
        errors.append("bookings must be a list")
        raw_bookings = []
    bookings: list[dict[str, Any]] = []
    for index, item in enumerate(raw_bookings):
        prefix = f"bookings[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix} must be an object")
            continue
        btitle = str(item.get("title") or "").strip()
        if not btitle:
            errors.append(f"{prefix}.title must be a non-empty string")
        status = str(item.get("status") or "planned").strip()
        if status not in VALID_BOOKING_STATUSES:
            errors.append(f"{prefix}.status must be one of: {', '.join(sorted(VALID_BOOKING_STATUSES))}")
            status = "planned"
        verification = str(item.get("verification") or "unverified").strip()
        if verification not in VALID_VERIFICATION_LEVELS:
            errors.append(
                f"{prefix}.verification must be one of: {', '.join(sorted(VALID_VERIFICATION_LEVELS))}"
            )
            verification = "unverified"
        paid = _as_non_negative_number(item.get("paid_amount"), f"{prefix}.paid_amount", errors) or 0.0
        due_later = _as_non_negative_number(item.get("due_later_amount"), f"{prefix}.due_later_amount", errors) or 0.0
        estimated = _as_non_negative_number(item.get("estimated_amount"), f"{prefix}.estimated_amount", errors) or 0.0
        bookings.append(
            {
                "category": str(item.get("category") or "Other").strip(),
                "title": btitle,
                "status": status,
                "verification": verification,
                "paid_amount": paid,
                "due_later_amount": due_later,
                "estimated_amount": estimated,
                "deadline": str(item.get("deadline") or "").strip(),
                "cancellation_policy": str(item.get("cancellation_policy") or "").strip(),
                "note": str(item.get("note") or "").strip(),
            }
        )

    # Validate days
    raw_days = payload.get("days", [])
    if not isinstance(raw_days, list) or not raw_days:
        errors.append("days must be a non-empty list")
        raw_days = []

    days: list[dict[str, Any]] = []
    seen_day_nums: set[int] = set()
    for index, item in enumerate(raw_days, start=1):
        prefix = f"days[{index - 1}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix} must be an object")
            continue
        day_num = item.get("day", index)
        if not isinstance(day_num, int) or isinstance(day_num, bool) or day_num <= 0:
            errors.append(f"{prefix}.day must be a positive integer")
            day_num = index
        elif day_num in seen_day_nums:
            errors.append(f"duplicate day number: {day_num}")
        else:
            seen_day_nums.add(day_num)

        iso_date = _parse_iso_date(item.get("date"), f"{prefix}.date", errors) if item.get("date") else ""
        day_title = str(item.get("title") or "").strip()
        if not day_title:
            errors.append(f"{prefix}.title must be a non-empty string")
        drive_hours = _as_non_negative_number(item.get("drive_hours"), f"{prefix}.drive_hours", errors) or 0.0
        drive_km = _as_non_negative_number(item.get("drive_km"), f"{prefix}.drive_km", errors) or 0.0

        raw_acts = item.get("activities", [])
        if not isinstance(raw_acts, list) or not raw_acts:
            errors.append(f"{prefix}.activities must be a non-empty list")
            raw_acts = []
        activities: list[dict[str, Any]] = []
        for a_idx, act in enumerate(raw_acts):
            aprefix = f"{prefix}.activities[{a_idx}]"
            if not isinstance(act, dict):
                errors.append(f"{aprefix} must be an object")
                continue
            aname = str(act.get("name") or "").strip()
            if not aname:
                errors.append(f"{aprefix}.name must be a non-empty string")
            slot = str(act.get("slot") or "morning").strip()
            if slot not in VALID_TIME_SLOTS:
                errors.append(f"{aprefix}.slot must be one of: {', '.join(VALID_TIME_SLOTS)}")
                slot = "morning"
            verification = str(act.get("verification") or "official").strip()
            if verification not in VALID_VERIFICATION_LEVELS:
                errors.append(
                    f"{aprefix}.verification must be one of: {', '.join(sorted(VALID_VERIFICATION_LEVELS))}"
                )
                verification = "unverified"
            status = str(act.get("status") or "planned").strip()
            if status not in VALID_BOOKING_STATUSES:
                errors.append(f"{aprefix}.status must be one of: {', '.join(sorted(VALID_BOOKING_STATUSES))}")
                status = "planned"
            src_refs = _as_str_list(act.get("source_ids"), f"{aprefix}.source_ids", errors)
            for sid in src_refs:
                if source_ids and sid not in source_ids:
                    errors.append(f"{aprefix}.source_ids references unknown source {sid!r}")
            activities.append(
                {
                    "time": str(act.get("time") or "").strip(),
                    "slot": slot,
                    "name": aname,
                    "location": str(act.get("location") or "").strip(),
                    "status": status,
                    "verification": verification,
                    "detail": str(act.get("detail") or "").strip(),
                    "pitfall": str(act.get("pitfall") or "").strip(),
                    "source_ids": src_refs,
                }
            )

        days.append(
            {
                "day": day_num,
                "date": iso_date,
                "title": day_title,
                "base_city": str(item.get("base_city") or "").strip(),
                "lodging": str(item.get("lodging") or "").strip(),
                "drive_hours": drive_hours,
                "drive_km": drive_km,
                "plan_b": str(item.get("plan_b") or "").strip(),
                "notes": _as_str_list(item.get("notes"), f"{prefix}.notes", errors),
                "activities": activities,
            }
        )

    days.sort(key=lambda d: d["day"])

    # Validate checklists
    raw_checklists = payload.get("checklists", {})
    if raw_checklists is None:
        raw_checklists = {}
    if not isinstance(raw_checklists, dict):
        errors.append("checklists must be an object mapping section names to string lists")
        raw_checklists = {}
    checklists: dict[str, list[str]] = {}
    for section, items in raw_checklists.items():
        if not isinstance(section, str) or not section.strip():
            errors.append("checklists keys must be non-empty strings")
            continue
        checklists[section.strip()] = _as_str_list(items, f"checklists.{section}", errors)

    # Optional pitfalls & shopping/dining notes
    pitfalls = _as_str_list(payload.get("pitfalls"), "pitfalls", errors)
    packing_or_shopping = _as_str_list(payload.get("shopping_and_gear"), "shopping_and_gear", errors)
    open_questions = _as_str_list(payload.get("open_questions"), "open_questions", errors)

    if errors:
        raise PlanValidationError("; ".join(errors))

    return {
        "title": str(title).strip(),
        "destination": str(destination).strip(),
        "summary": str(summary).strip(),
        "currency": currency,
        "travelers": travelers,
        "pace": pace,
        "transport_mode": transport_mode,
        "updated_at": updated_at,
        "days": days,
        "bookings": bookings,
        "checklists": checklists,
        "pitfalls": pitfalls,
        "shopping_and_gear": packing_or_shopping,
        "open_questions": open_questions,
        "sources": sources,
    }


def summarize_budget(plan: dict[str, Any]) -> dict[str, Any]:
    """Compute locked vs estimated budget breakdown cleanly."""
    paid_total = 0.0
    due_later_total = 0.0
    planned_estimate_total = 0.0
    optional_estimate_total = 0.0
    by_category: dict[str, float] = {}

    for item in plan["bookings"]:
        status = item["status"]
        paid = float(item["paid_amount"])
        due = float(item["due_later_amount"])
        est = float(item["estimated_amount"])
        paid_total += paid
        due_later_total += due
        if status == "optional":
            optional_estimate_total += est
        else:
            planned_estimate_total += est
        item_total = paid + due + (0.0 if status == "optional" else est)
        cat = item["category"]
        by_category[cat] = by_category.get(cat, 0.0) + item_total

    locked_total = paid_total + due_later_total
    projected_core_total = locked_total + planned_estimate_total
    return {
        "currency": plan["currency"],
        "paid_total": round(paid_total, 2),
        "due_later_total": round(due_later_total, 2),
        "locked_total": round(locked_total, 2),
        "planned_estimate_total": round(planned_estimate_total, 2),
        "projected_core_total": round(projected_core_total, 2),
        "optional_estimate_total": round(optional_estimate_total, 2),
        "by_category": {k: round(v, 2) for k, v in sorted(by_category.items())},
    }


def audit_plan(plan: dict[str, Any]) -> list[dict[str, str]]:
    """Run deterministic feasibility, pacing, date-continuity, and verification checks."""
    warnings: list[dict[str, str]] = []

    # 1. Date continuity check
    dated_days = [(d["day"], date.fromisoformat(d["date"])) for d in plan["days"] if d["date"]]
    for prev, curr in zip(dated_days, dated_days[1:]):
        delta = (curr[1] - prev[1]).days
        if delta != 1:
            warnings.append(
                {
                    "severity": "warning",
                    "category": "dates",
                    "message": f"Day {prev[0]} ({prev[1]}) to Day {curr[0]} ({curr[1]}) has a {delta}-day gap.",
                }
            )

    # 2. Driving fatigue & pacing checks
    for day in plan["days"]:
        hours = float(day["drive_hours"])
        if day["day"] == 1 and hours >= 3.5:
            warnings.append(
                {
                    "severity": "warning",
                    "category": "fatigue",
                    "message": f"Day 1 has {hours:.1f}h driving; arrival/handover days work best under 3.0h.",
                }
            )
        elif hours >= 5.5:
            warnings.append(
                {
                    "severity": "warning",
                    "category": "fatigue",
                    "message": f"Day {day['day']} ({day['title']}) has {hours:.1f}h driving; consider splitting or trimming stops.",
                }
            )
        elif hours >= 4.5:
            warnings.append(
                {
                    "severity": "info",
                    "category": "fatigue",
                    "message": f"Day {day['day']} has {hours:.1f}h driving; schedule an explicit rest/fuel buffer.",
                }
            )
        core_acts = [a for a in day["activities"] if a["status"] != "optional"]
        if len(core_acts) >= 6:
            warnings.append(
                {
                    "severity": "info",
                    "category": "pacing",
                    "message": f"Day {day['day']} schedules {len(core_acts)} core stops; verify transit buffers to avoid rushing.",
                }
            )

    # 3. Unverified items audit
    unverified_acts = [
        f"Day {d['day']}: {a['name']}"
        for d in plan["days"]
        for a in d["activities"]
        if a["verification"] == "unverified"
    ]
    unverified_bookings = [
        b["title"] for b in plan["bookings"] if b["verification"] == "unverified"
    ]
    if unverified_acts or unverified_bookings:
        sample = (unverified_bookings + unverified_acts)[:4]
        total = len(unverified_acts) + len(unverified_bookings)
        warnings.append(
            {
                "severity": "warning",
                "category": "verification",
                "message": f"{total} item(s) still marked unverified (e.g. {', '.join(sample)}); confirm hours/prices officially before locking.",
            }
        )

    return warnings


def _fmt_money(amount: float, currency: str) -> str:
    if amount == int(amount):
        return f"{currency} {int(amount):,}"
    return f"{currency} {amount:,.2f}"


def render_markdown(payload: dict[str, Any]) -> str:
    """Validate payload and render a crisp, single-source-of-truth Markdown itinerary."""
    plan = validate_plan(payload)
    budget = summarize_budget(plan)
    warnings = audit_plan(plan)
    cur = plan["currency"]

    total_drive_h = sum(float(d["drive_hours"]) for d in plan["days"])
    total_drive_km = sum(float(d["drive_km"]) for d in plan["days"])

    lines: list[str] = [
        f"# {plan['title']}",
        "",
        f"> **Destination:** {plan['destination']} | **Travelers:** {plan['travelers']} | "
        f"**Transport:** {plan['transport_mode']} | **Pace:** {plan['pace']} | **Updated:** {plan['updated_at']}",
        "",
        plan["summary"],
        "",
        "## Overview & Budget Ledger",
        "",
        f"- **Duration:** {len(plan['days'])} days",
    ]
    if total_drive_h > 0 or total_drive_km > 0:
        lines.append(f"- **Total Driving:** {total_drive_h:.1f}h ({total_drive_km:.0f} km)")
    lines.extend(
        [
            f"- **Locked Total:** {_fmt_money(budget['locked_total'], cur)} "
            f"(Paid {_fmt_money(budget['paid_total'], cur)} + Pay Later {_fmt_money(budget['due_later_total'], cur)})",
            f"- **Projected Core Total:** {_fmt_money(budget['projected_core_total'], cur)} "
            f"(Pending estimates: {_fmt_money(budget['planned_estimate_total'], cur)})",
        ]
    )
    if budget["optional_estimate_total"] > 0:
        lines.append(f"- **Optional / Plan B Buffer:** {_fmt_money(budget['optional_estimate_total'], cur)}")

    if warnings:
        lines.extend(["", "## Planning Guardrails & Alerts", ""])
        for w in warnings:
            lines.append(f"- [{w['severity'].upper()}][{w['category']}] {w['message']}")

    if plan["bookings"]:
        lines.extend(
            [
                "",
                "## Bookings & Cost Ledger",
                "",
                "| Category | Item | Status | Verification | Paid | Pay Later | Estimate | Deadline / Policy |",
                "|---|---|---|---|---:|---:|---:|---|",
            ]
        )
        for b in plan["bookings"]:
            meta = " / ".join(p for p in (b["deadline"], b["cancellation_policy"], b["note"]) if p) or "-"
            lines.append(
                f"| {b['category']} | {b['title']} | {VALID_BOOKING_STATUSES[b['status']][0]} | "
                f"{b['verification']} | {_fmt_money(b['paid_amount'], cur)} | "
                f"{_fmt_money(b['due_later_amount'], cur)} | {_fmt_money(b['estimated_amount'], cur)} | {meta} |"
            )

    lines.extend(["", "## Day-by-Day Itinerary", ""])
    for day in plan["days"]:
        date_part = f" ({day['date']})" if day["date"] else ""
        lines.append(f"### Day {day['day']}{date_part}: {day['title']}")
        meta_bits: list[str] = []
        if day["base_city"]:
            meta_bits.append(f"Base: {day['base_city']}")
        if day["lodging"]:
            meta_bits.append(f"Stay: {day['lodging']}")
        if day["drive_hours"] > 0 or day["drive_km"] > 0:
            meta_bits.append(f"Drive: {day['drive_hours']:.1f}h / {day['drive_km']:.0f} km")
        if meta_bits:
            lines.append(f"- {' | '.join(meta_bits)}")
        for act in day["activities"]:
            when = f"{act['time']} " if act["time"] else f"[{act['slot']}] "
            loc = f" @ {act['location']}" if act["location"] else ""
            tags = f"[{act['status']} | {act['verification']}]"
            lines.append(f"- **{when}{act['name']}**{loc} `{tags}`")
            if act["detail"]:
                lines.append(f"  - {act['detail']}")
            if act["pitfall"]:
                lines.append(f"  - Caution: {act['pitfall']}")
        if day["plan_b"]:
            lines.append(f"- **Weather / Crowds Plan B:** {day['plan_b']}")
        for note in day["notes"]:
            lines.append(f"- Note: {note}")
        lines.append("")

    if plan["pitfalls"]:
        lines.extend(["## Key Pitfalls & Reminders", ""])
        lines.extend(f"- {item}" for item in plan["pitfalls"])
        lines.append("")

    if plan["shopping_and_gear"]:
        lines.extend(["## Shopping & Gear Notes", ""])
        lines.extend(f"- {item}" for item in plan["shopping_and_gear"])
        lines.append("")

    if plan["checklists"]:
        lines.extend(["## Pre-Trip & Packing Checklists", ""])
        for section, items in plan["checklists"].items():
            lines.append(f"### {section}")
            lines.extend(f"- [ ] {item}" for item in items)
            lines.append("")

    if plan["open_questions"]:
        lines.extend(["## Open Decisions", ""])
        lines.extend(f"- {q}" for q in plan["open_questions"])
        lines.append("")

    if plan["sources"]:
        lines.extend(
            [
                "## Verification Sources",
                "",
                "| ID | Type | Title | Checked | Link / Note |",
                "|---|---|---|---|---|",
            ]
        )
        for src in plan["sources"]:
            ref = src["url"] or src["note"] or "-"
            lines.append(f"| {src['id']} | {src['kind']} | {src['title']} | {src['checked_at'] or '-'} | {ref} |")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def render_html(payload: dict[str, Any]) -> str:
    """Validate payload and render a self-contained offline interactive HTML trip handbook."""
    plan = validate_plan(payload)
    budget = summarize_budget(plan)
    warnings = audit_plan(plan)
    cur = plan["currency"]
    total_drive_h = sum(float(d["drive_hours"]) for d in plan["days"])
    total_drive_km = sum(float(d["drive_km"]) for d in plan["days"])
    plan_key = hashlib.sha256(
        f"{plan['title']}|{plan['destination']}|{len(plan['days'])}".encode("utf-8")
    ).hexdigest()[:12]

    warning_html = ""
    if warnings:
        w_items = "".join(
            f'<li class="alert-item alert-{_esc(w["severity"])}">'
            f'<span class="badge sev-{_esc(w["severity"])}">{_esc(w["severity"].upper())}</span>'
            f'<strong>[{_esc(w["category"])}]</strong> {_esc(w["message"])}</li>'
            for w in warnings
        )
        warning_html = f'<aside class="alerts"><h2>Planning Guardrails</h2><ul>{w_items}</ul></aside>'

    # Day filter tabs + Day cards
    day_tabs = ['<button type="button" class="btn day-tab active" data-day="ALL">All Days</button>']
    day_cards: list[str] = []
    for day in plan["days"]:
        dnum = day["day"]
        day_tabs.append(
            f'<button type="button" class="btn day-tab" data-day="{dnum}">Day {dnum}</button>'
        )
        date_badge = f'<span class="chip">{_esc(day["date"])}</span>' if day["date"] else ""
        city_badge = f'<span class="chip">Base: {_esc(day["base_city"])}</span>' if day["base_city"] else ""
        stay_badge = f'<span class="chip">Stay: {_esc(day["lodging"])}</span>' if day["lodging"] else ""
        drive_badge = (
            f'<span class="chip">Drive: {day["drive_hours"]:.1f}h / {day["drive_km"]:.0f} km</span>'
            if day["drive_hours"] > 0 or day["drive_km"] > 0
            else ""
        )

        act_rows: list[str] = []
        for act in day["activities"]:
            st_label, st_cls = VALID_BOOKING_STATUSES[act["status"]]
            ver_cls = f"ver-{act['verification']}"
            time_label = act["time"] or act["slot"].replace("_", " ").title()
            loc_html = f'<span class="muted"> · {_esc(act["location"])}</span>' if act["location"] else ""
            detail_html = f'<p class="act-detail">{_esc(act["detail"])}</p>' if act["detail"] else ""
            pitfall_html = (
                f'<div class="pitfall-box"><strong>Tip / Caution:</strong> {_esc(act["pitfall"])}</div>'
                if act["pitfall"]
                else ""
            )
            act_rows.append(
                f'<li class="act-item">'
                f'<div class="act-time">{_esc(time_label)}</div>'
                f'<div class="act-body">'
                f'<div class="act-head"><strong>{_esc(act["name"])}</strong>{loc_html}'
                f'<span class="badge {st_cls}">{_esc(st_label)}</span>'
                f'<span class="badge {ver_cls}">{_esc(act["verification"])}</span></div>'
                f"{detail_html}{pitfall_html}</div></li>"
            )

        plan_b_html = (
            f'<div class="plan-b"><strong>Weather / Crowds Plan B:</strong> {_esc(day["plan_b"])}</div>'
            if day["plan_b"]
            else ""
        )
        notes_html = (
            '<ul class="day-notes">' + "".join(f"<li>{_esc(n)}</li>" for n in day["notes"]) + "</ul>"
            if day["notes"]
            else ""
        )
        day_cards.append(
            f'<article class="day-card" data-day="{dnum}">'
            f'<div class="day-head"><h3>Day {dnum}: {_esc(day["title"])}</h3>'
            f'<div class="chip-row">{date_badge}{city_badge}{stay_badge}{drive_badge}</div></div>'
            f'<ul class="act-list">{"".join(act_rows)}</ul>'
            f"{plan_b_html}{notes_html}</article>"
        )

    # Bookings table
    bookings_section = ""
    if plan["bookings"]:
        b_rows: list[str] = []
        for b in plan["bookings"]:
            st_label, st_cls = VALID_BOOKING_STATUSES[b["status"]]
            note_bits = " · ".join(p for p in (b["deadline"], b["cancellation_policy"], b["note"]) if p) or "—"
            b_rows.append(
                f"<tr>"
                f"<td>{_esc(b['category'])}</td>"
                f"<td><strong>{_esc(b['title'])}</strong></td>"
                f'<td><span class="badge {st_cls}">{_esc(st_label)}</span></td>'
                f'<td><span class="badge ver-{_esc(b["verification"])}">{_esc(b["verification"])}</span></td>'
                f'<td class="num">{_esc(_fmt_money(b["paid_amount"], cur))}</td>'
                f'<td class="num">{_esc(_fmt_money(b["due_later_amount"], cur))}</td>'
                f'<td class="num">{_esc(_fmt_money(b["estimated_amount"], cur))}</td>'
                f"<td class=\"muted\">{_esc(note_bits)}</td></tr>"
            )
        bookings_section = (
            '<section class="panel"><h2>Bookings &amp; Budget Ledger</h2>'
            '<div class="table-wrap"><table><thead><tr>'
            '<th>Category</th><th>Item</th><th>Status</th><th>Verified</th>'
            '<th class="num">Paid</th><th class="num">Pay Later</th><th class="num">Estimate</th><th>Deadline / Notes</th>'
            f'</tr></thead><tbody>{"".join(b_rows)}</tbody></table></div></section>'
        )

    # Checklists
    checklist_section = ""
    if plan["checklists"]:
        sec_blocks: list[str] = []
        check_idx = 0
        for sec_name, items in plan["checklists"].items():
            lis: list[str] = []
            for item in items:
                cid = f"chk-{check_idx}"
                check_idx += 1
                lis.append(
                    f'<li><label class="chk-label"><input type="checkbox" class="trip-check" data-check-id="{cid}" />'
                    f"<span>{_esc(item)}</span></label></li>"
                )
            sec_blocks.append(f'<div class="chk-card"><h3>{_esc(sec_name)}</h3><ul>{"".join(lis)}</ul></div>')
        checklist_section = (
            '<section class="panel"><div class="panel-head"><h2>Pre-Trip &amp; Packing Checklists</h2>'
            f'<span class="muted" id="chk-progress">0 / {check_idx} done</span></div>'
            f'<div class="chk-grid">{"".join(sec_blocks)}</div></section>'
        )

    # Pitfalls, gear, open decisions
    extras_blocks: list[str] = []
    if plan["pitfalls"]:
        extras_blocks.append(
            '<div class="extra-card"><h3>Key Pitfalls &amp; Reminders</h3><ul>'
            + "".join(f"<li>{_esc(i)}</li>" for i in plan["pitfalls"])
            + "</ul></div>"
        )
    if plan["shopping_and_gear"]:
        extras_blocks.append(
            '<div class="extra-card"><h3>Shopping &amp; Gear</h3><ul>'
            + "".join(f"<li>{_esc(i)}</li>" for i in plan["shopping_and_gear"])
            + "</ul></div>"
        )
    if plan["open_questions"]:
        extras_blocks.append(
            '<div class="extra-card"><h3>Open Decisions</h3><ul>'
            + "".join(f"<li>{_esc(i)}</li>" for i in plan["open_questions"])
            + "</ul></div>"
        )
    extras_section = (
        f'<section class="panel"><div class="chk-grid">{"".join(extras_blocks)}</div></section>'
        if extras_blocks
        else ""
    )

    # Sources
    sources_section = ""
    if plan["sources"]:
        s_rows = "".join(
            f"<tr><td><code>{_esc(s['id'])}</code></td>"
            f'<td><span class="badge ver-{_esc(s["kind"])}">{_esc(s["kind"])}</span></td>'
            f"<td>{_esc(s['title'])}</td>"
            f"<td>{_esc(s['checked_at'] or '—')}</td>"
            f'<td class="muted">{_esc(s["url"] or s["note"] or "—")}</td></tr>'
            for s in plan["sources"]
        )
        sources_section = (
            '<section class="panel"><h2>Verification Sources</h2>'
            '<div class="table-wrap"><table><thead><tr>'
            '<th>ID</th><th>Type</th><th>Title</th><th>Checked</th><th>Reference</th>'
            f'</tr></thead><tbody>{s_rows}</tbody></table></div></section>'
        )

    embedded = _safe_json_for_script({"planKey": plan_key})

    return f"""<!DOCTYPE html>
<html lang="en" data-theme="light">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{_esc(plan["title"])} — Trip Handbook</title>
<style>
:root {{
  --bg: #f6f8fb;
  --surface: #ffffff;
  --surface-alt: #f1f5f9;
  --border: #dbe3ee;
  --text: #0f172a;
  --muted: #475569;
  --accent: #0f766e;
  --accent-soft: #ccfbf1;
  --ok: #059669;
  --ok-bg: #d1fae5;
  --warn: #d97706;
  --warn-bg: #fef3c7;
  --info: #2563eb;
  --info-bg: #dbeafe;
  --danger: #dc2626;
  --danger-bg: #fee2e2;
  --shadow: 0 8px 24px rgba(15, 23, 42, 0.06);
  --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Hiragino Sans GB", sans-serif;
  --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
}}
html[data-theme="dark"] {{
  --bg: #0b1120;
  --surface: #111827;
  --surface-alt: #1e293b;
  --border: #2b384d;
  --text: #e2e8f0;
  --muted: #94a3b8;
  --accent: #2dd4bf;
  --accent-soft: #134e4a;
  --ok: #34d399;
  --ok-bg: #064e3b;
  --warn: #fbbf24;
  --warn-bg: #451a03;
  --info: #60a5fa;
  --info-bg: #172554;
  --danger: #f87171;
  --danger-bg: #450a0a;
  --shadow: 0 8px 24px rgba(0, 0, 0, 0.35);
}}
* {{ box-sizing: border-box; }}
body {{ margin: 0; font-family: var(--sans); background: var(--bg); color: var(--text); line-height: 1.55; }}
.page {{ max-width: 1120px; margin: 0 auto; padding: 24px 20px 56px; display: flex; flex-direction: column; gap: 18px; }}
.hero, .panel, .alerts {{ background: var(--surface); border: 1px solid var(--border); border-radius: 16px; padding: 20px 24px; box-shadow: var(--shadow); }}
.hero-top, .panel-head, .day-head {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-start; gap: 10px; }}
.hero h1 {{ margin: 0 0 6px; font-size: 1.55rem; }}
.panel h2, .alerts h2 {{ margin: 0 0 12px; font-size: 1.1rem; }}
.summary {{ margin: 8px 0 14px; font-size: 0.97rem; }}
.muted {{ color: var(--muted); font-size: 0.86rem; }}
.chip-row {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }}
.chip {{ font-size: 0.8rem; color: var(--muted); background: var(--surface-alt); border: 1px solid var(--border); padding: 4px 10px; border-radius: 999px; }}
.kpi-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(185px, 1fr)); gap: 12px; margin-top: 14px; }}
.kpi {{ background: var(--surface-alt); border: 1px solid var(--border); border-radius: 12px; padding: 12px 14px; }}
.kpi-label {{ font-size: 0.76rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }}
.kpi-val {{ font-size: 1.18rem; font-weight: 700; margin-top: 2px; }}
.alerts {{ border-left: 5px solid var(--warn); }}
.alerts ul {{ list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 8px; }}
.alert-item {{ font-size: 0.9rem; display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }}
.btn {{ cursor: pointer; font-family: inherit; font-size: 0.82rem; border: 1px solid var(--border); background: var(--surface-alt); color: var(--text); border-radius: 8px; padding: 6px 11px; }}
.btn:hover {{ border-color: var(--accent); color: var(--accent); }}
.btn.active {{ background: var(--accent); border-color: var(--accent); color: #fff; }}
.badge {{ display: inline-block; font-size: 0.74rem; font-weight: 700; padding: 2px 8px; border-radius: 999px; }}
.st-confirmed {{ background: var(--ok-bg); color: var(--ok); }}
.st-reserved {{ background: var(--info-bg); color: var(--info); }}
.st-planned {{ background: var(--warn-bg); color: var(--warn); }}
.st-optional {{ background: var(--surface-alt); color: var(--muted); border: 1px solid var(--border); }}
.ver-official {{ background: var(--ok-bg); color: var(--ok); }}
.ver-community {{ background: var(--info-bg); color: var(--info); }}
.ver-unverified {{ background: var(--danger-bg); color: var(--danger); }}
.sev-warning {{ background: var(--warn-bg); color: var(--warn); }}
.sev-info {{ background: var(--info-bg); color: var(--info); }}
.day-list {{ display: flex; flex-direction: column; gap: 14px; margin-top: 14px; }}
.day-card {{ border: 1px solid var(--border); border-radius: 14px; padding: 16px 18px; background: var(--surface-alt); }}
.day-card h3 {{ margin: 0; font-size: 1.04rem; }}
.act-list {{ list-style: none; padding: 0; margin: 12px 0 0; display: flex; flex-direction: column; gap: 10px; }}
.act-item {{ display: grid; grid-template-columns: 96px minmax(0, 1fr); gap: 12px; padding: 10px 12px; background: var(--surface); border: 1px solid var(--border); border-radius: 10px; }}
@media (max-width: 640px) {{ .act-item {{ grid-template-columns: 1fr; gap: 4px; }} }}
.act-time {{ font-family: var(--mono); font-size: 0.8rem; color: var(--accent); font-weight: 700; }}
.act-head {{ display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }}
.act-detail {{ margin: 6px 0 0; font-size: 0.88rem; color: var(--muted); }}
.pitfall-box {{ margin-top: 6px; padding: 6px 10px; border-radius: 8px; background: var(--warn-bg); color: var(--text); font-size: 0.83rem; }}
.plan-b {{ margin-top: 10px; padding: 9px 12px; border-radius: 10px; background: var(--surface); border-left: 4px solid var(--info); font-size: 0.87rem; }}
.day-notes {{ margin: 8px 0 0; padding-left: 18px; font-size: 0.86rem; color: var(--muted); }}
.table-wrap {{ overflow-x: auto; }}
table {{ width: 100%; border-collapse: collapse; font-size: 0.86rem; }}
th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); }}
th {{ font-size: 0.78rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.03em; }}
.num {{ text-align: right; font-family: var(--mono); white-space: nowrap; }}
.chk-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 14px; }}
.chk-card, .extra-card {{ border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px; background: var(--surface-alt); }}
.chk-card h3, .extra-card h3 {{ margin: 0 0 8px; font-size: 0.96rem; }}
.chk-card ul {{ list-style: none; padding: 0; margin: 0; display: flex; flex-direction: column; gap: 7px; }}
.extra-card ul {{ margin: 0; padding-left: 18px; font-size: 0.88rem; display: flex; flex-direction: column; gap: 6px; }}
.chk-label {{ display: flex; gap: 8px; align-items: flex-start; cursor: pointer; font-size: 0.88rem; }}
.chk-label.done span {{ text-decoration: line-through; color: var(--muted); }}
code {{ font-family: var(--mono); font-size: 0.8rem; background: var(--surface); border: 1px solid var(--border); border-radius: 5px; padding: 1px 5px; }}
@media print {{
  .hero-actions, .day-tabs {{ display: none !important; }}
  .page {{ max-width: 100%; padding: 0; }}
  .hero, .panel, .alerts, .day-card {{ box-shadow: none; break-inside: avoid; }}
}}
</style>
</head>
<body>
<main class="page">
  <header class="hero">
    <div class="hero-top">
      <div>
        <h1>{_esc(plan["title"])}</h1>
        <div class="chip-row">
          <span class="chip"><strong>Destination:</strong> {_esc(plan["destination"])}</span>
          <span class="chip"><strong>Travelers:</strong> {_esc(plan["travelers"])}</span>
          <span class="chip"><strong>Transport:</strong> {_esc(plan["transport_mode"])}</span>
          <span class="chip"><strong>Pace:</strong> {_esc(plan["pace"])}</span>
          <span class="chip"><strong>Updated:</strong> {_esc(plan["updated_at"])}</span>
        </div>
      </div>
      <div class="hero-actions">
        <button type="button" class="btn" id="theme-toggle">Dark Mode</button>
      </div>
    </div>
    <p class="summary">{_esc(plan["summary"])}</p>
    <div class="kpi-grid">
      <div class="kpi"><div class="kpi-label">Duration</div><div class="kpi-val">{len(plan["days"])} Days</div></div>
      <div class="kpi"><div class="kpi-label">Locked (Paid + Pay Later)</div><div class="kpi-val">{_esc(_fmt_money(budget["locked_total"], cur))}</div></div>
      <div class="kpi"><div class="kpi-label">Projected Core Total</div><div class="kpi-val">{_esc(_fmt_money(budget["projected_core_total"], cur))}</div></div>
      <div class="kpi"><div class="kpi-label">Total Driving</div><div class="kpi-val">{total_drive_h:.1f}h / {total_drive_km:.0f} km</div></div>
    </div>
  </header>

  {warning_html}

  <section class="panel">
    <div class="panel-head">
      <h2>Day-by-Day Itinerary</h2>
      <div class="chip-row day-tabs">{"".join(day_tabs)}</div>
    </div>
    <div class="day-list">{"".join(day_cards)}</div>
  </section>

  {bookings_section}
  {checklist_section}
  {extras_section}
  {sources_section}
</main>

<script type="application/json" id="trip-data">{embedded}</script>
<script>
(() => {{
  const data = JSON.parse(document.getElementById("trip-data").textContent);
  const storageKey = "plan-trip:" + data.planKey;
  const htmlEl = document.documentElement;
  const themeBtn = document.getElementById("theme-toggle");
  const savedTheme = localStorage.getItem("plan-trip:theme");
  if (savedTheme === "dark" || savedTheme === "light") htmlEl.setAttribute("data-theme", savedTheme);
  const syncTheme = () => {{ themeBtn.textContent = htmlEl.getAttribute("data-theme") === "dark" ? "Light Mode" : "Dark Mode"; }};
  syncTheme();
  themeBtn.addEventListener("click", () => {{
    const next = htmlEl.getAttribute("data-theme") === "dark" ? "light" : "dark";
    htmlEl.setAttribute("data-theme", next);
    localStorage.setItem("plan-trip:theme", next);
    syncTheme();
  }});

  // Day filter
  const tabs = Array.from(document.querySelectorAll(".day-tab"));
  const cards = Array.from(document.querySelectorAll(".day-card"));
  tabs.forEach((btn) => {{
    btn.addEventListener("click", () => {{
      const target = btn.dataset.day;
      tabs.forEach((b) => b.classList.toggle("active", b === btn));
      cards.forEach((card) => {{
        card.style.display = (target === "ALL" || card.dataset.day === target) ? "" : "none";
      }});
    }});
  }});

  // Checklist persistence
  const checks = Array.from(document.querySelectorAll(".trip-check"));
  const progressEl = document.getElementById("chk-progress");
  const loadDone = () => {{
    try {{ return new Set(JSON.parse(localStorage.getItem(storageKey) || "[]")); }}
    catch {{ return new Set(); }}
  }};
  const done = loadDone();
  const updateProgress = () => {{
    if (progressEl) progressEl.textContent = `${{done.size}} / ${{checks.length}} done`;
  }};
  checks.forEach((cb) => {{
    const id = cb.dataset.checkId;
    const label = cb.closest(".chk-label");
    if (done.has(id)) {{ cb.checked = true; label.classList.add("done"); }}
    cb.addEventListener("change", () => {{
      if (cb.checked) {{ done.add(id); label.classList.add("done"); }}
      else {{ done.delete(id); label.classList.remove("done"); }}
      localStorage.setItem(storageKey, JSON.stringify(Array.from(done)));
      updateProgress();
    }});
  }});
  updateProgress();
}})();
</script>
</body>
</html>
"""


def write_atomic_text(destination: Path, content: str) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp_fd, temp_name = tempfile.mkstemp(
        prefix=".trip-plan-", suffix=".tmp", dir=destination.parent
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(temp_fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, destination)
    finally:
        temp_path.unlink(missing_ok=True)


def init_trip_workspace(base_dir: Path, slug: str) -> Path:
    """Create a clean, single-source-of-truth trip planning directory scaffold."""
    if not SLUG_RE.fullmatch(slug):
        raise ValueError("slug must be lowercase alphanumeric with hyphens (e.g. 2026-10-kyoto)")
    trip_dir = base_dir / slug
    for sub in ("plan", "research", "raw", "reference"):
        (trip_dir / sub).mkdir(parents=True, exist_ok=True)

    files = {
        base_dir / "preferences.md": (
            "# Travel Preferences\n\n"
            "Record reusable personal travel preferences and when they apply.\n\n"
            "| Dimension | Preference | Applies When | Notes |\n"
            "| --- | --- | --- | --- |\n"
            "| Pacing | | | |\n"
            "| Transport | | | |\n"
            "| Lodging | | | |\n"
            "| Food | | | |\n"
            "| Budget Trade-offs | | | |\n"
        ),
        trip_dir / "README.md": (
            f"# Trip Workspace: {slug}\n\n"
            "- Single source of truth: `plan/itinerary.md` (and optional `plan/trip-handbook.html`)\n"
            "- Decision comparisons: `research/README.md`\n"
            "- Source index & receipts: `raw/README.md`\n"
            "- Archived alternatives: `reference/README.md`\n"
        ),
        trip_dir / "research" / "README.md": (
            "# Decision Research Notes\n\n"
            "| Topic | Question | Current Decision & Conditions | Source IDs |\n"
            "| --- | --- | --- | --- |\n"
        ),
        trip_dir / "raw" / "README.md": (
            "# Raw Sources Index\n\n"
            "| ID | Kind (`official`/`community`) | Source | Checked Date | Notes |\n"
            "| --- | --- | --- | --- | --- |\n"
        ),
        trip_dir / "reference" / "README.md": (
            "# Archived Alternatives\n\n"
            "Store superseded drafts or backup options here so `plan/` stays uncluttered.\n"
        ),
    }
    for path, content in files.items():
        if not path.exists():
            write_atomic_text(path, content)
    return trip_dir


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Validate trip plans, audit pacing/budget, and render Markdown or offline HTML handbooks."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    init_cmd = sub.add_parser("init", help="initialize a clean multi-folder trip planning workspace")
    init_cmd.add_argument("slug", help="lowercase trip slug, e.g. 2026-10-kyoto")
    init_cmd.add_argument(
        "--base-dir",
        type=Path,
        default=Path("trip-plans"),
        help="parent directory for trip workspaces (default: ./trip-plans)",
    )

    render_cmd = sub.add_parser("render", help="validate trip JSON and render Markdown and/or offline HTML")
    render_cmd.add_argument("input_file", nargs="?", type=Path, help="path to trip plan JSON")
    render_cmd.add_argument("--stdin", action="store_true", help="read trip plan JSON from stdin")
    render_cmd.add_argument(
        "--format",
        choices=("html", "markdown", "both"),
        default="html",
        help="output format (default: html)",
    )
    render_cmd.add_argument(
        "-o",
        "--output",
        type=Path,
        help="output file path (HTML path for html/both, Markdown path for markdown)",
    )
    render_cmd.add_argument(
        "--markdown-output",
        type=Path,
        help="explicit Markdown output path when --format both is used",
    )
    render_cmd.add_argument(
        "--validate-only",
        action="store_true",
        help="validate JSON and print budget/pacing audit without writing files",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "init":
        try:
            trip_dir = init_trip_workspace(args.base_dir.expanduser().resolve(), args.slug)
        except (OSError, ValueError) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 2 if isinstance(exc, ValueError) else 1
        print(f"[OK] Initialized trip workspace: {trip_dir}")
        return 0

    if args.command == "render":
        if args.stdin and args.input_file is not None:
            parser.error("input_file and --stdin are mutually exclusive")
        if not args.stdin and args.input_file is None:
            parser.error("provide input_file or --stdin")
        try:
            raw_text = (
                sys.stdin.read()
                if args.stdin
                else args.input_file.read_text(encoding="utf-8")
            )
            payload = json.loads(raw_text)
            plan = validate_plan(payload)
            budget = summarize_budget(plan)
            warnings = audit_plan(plan)

            if args.validate_only:
                print(
                    f"[OK] Validated trip plan: {len(plan['days'])} days, "
                    f"locked={_fmt_money(budget['locked_total'], plan['currency'])}, "
                    f"projected={_fmt_money(budget['projected_core_total'], plan['currency'])}, "
                    f"warnings={len(warnings)}"
                )
                for w in warnings:
                    print(f"  - [{w['severity'].upper()}][{w['category']}] {w['message']}")
                return 0

            if args.format in ("html", "both"):
                html_out = (args.output or DEFAULT_HTML_OUTPUT).expanduser().resolve()
                write_atomic_text(html_out, render_html(plan))
                print(f"[OK] Rendered HTML trip handbook: {html_out}")

            if args.format in ("markdown", "both"):
                if args.format == "both":
                    md_out = (
                        args.markdown_output
                        or (args.output.with_suffix(".md") if args.output else DEFAULT_MD_OUTPUT)
                    ).expanduser().resolve()
                else:
                    md_out = (args.output or DEFAULT_MD_OUTPUT).expanduser().resolve()
                write_atomic_text(md_out, render_markdown(plan))
                print(f"[OK] Rendered Markdown itinerary: {md_out}")

            if warnings:
                print(f"[WARN] {len(warnings)} planning guardrail alert(s) included in output.")
            return 0
        except (OSError, UnicodeError, json.JSONDecodeError, PlanValidationError) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
