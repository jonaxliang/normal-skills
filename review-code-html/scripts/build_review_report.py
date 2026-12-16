#!/usr/bin/env python3
"""Collect read-only Git diff metadata and render interactive Code Review HTML reports."""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import defaultdict, deque
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence


VALID_VERDICTS = {
    "approve": ("Approve", "verdict-approve"),
    "approve_with_comments": ("Approve with Comments", "verdict-warn"),
    "request_changes": ("Request Changes", "verdict-block"),
    "needs_discussion": ("Needs Discussion", "verdict-discuss"),
}

VALID_SEVERITIES = ("P0", "P1", "P2", "P3")
SEVERITY_META = {
    "P0": ("P0 Blocker", "sev-p0"),
    "P1": ("P1 High", "sev-p1"),
    "P2": ("P2 Medium", "sev-p2"),
    "P3": ("P3 Note", "sev-p3"),
}

VALID_NODE_STATUSES = {
    "unchanged": ("Unchanged", "node-unchanged"),
    "modified": ("Modified", "node-modified"),
    "added": ("Added", "node-added"),
    "removed": ("Removed", "node-removed"),
    "risk": ("Risk", "node-risk"),
    "external": ("External", "node-external"),
}

VALID_EDGE_KINDS = {"normal", "changed", "risk", "async"}
DEFAULT_OUTPUT_PATH = Path("review-reports/code-review-report.html")


class ReportValidationError(ValueError):
    """Raised when the review report JSON payload violates the schema."""


def _safe_json_for_script(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False)
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def _as_string_list(value: Any, field: str, errors: list[str]) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        errors.append(f"{field} must be a list of strings")
        return []
    return [item.strip() for item in value if item.strip()]


def validate_payload(payload: Any) -> dict[str, Any]:
    """Validate and normalize a review report JSON payload."""
    errors: list[str] = []
    if not isinstance(payload, dict):
        raise ReportValidationError("report payload must be a JSON object")

    title = payload.get("title")
    if not isinstance(title, str) or not title.strip():
        errors.append("title must be a non-empty string")

    verdict = payload.get("verdict")
    if not isinstance(verdict, str) or verdict not in VALID_VERDICTS:
        errors.append(f"verdict must be one of: {', '.join(sorted(VALID_VERDICTS))}")

    summary = payload.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        errors.append("summary must be a non-empty string")

    metadata = payload.get("metadata", {})
    if metadata is None:
        metadata = {}
    if not isinstance(metadata, dict):
        errors.append("metadata must be an object")
        metadata = {}

    # Validate findings
    raw_findings = payload.get("findings", [])
    if not isinstance(raw_findings, list):
        errors.append("findings must be a list")
        raw_findings = []

    findings: list[dict[str, Any]] = []
    finding_ids: set[str] = set()
    for index, item in enumerate(raw_findings, start=1):
        prefix = f"findings[{index - 1}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix} must be an object")
            continue
        fid = str(item.get("id") or f"F-{index}").strip()
        if not fid:
            errors.append(f"{prefix}.id must be non-empty")
        elif fid in finding_ids:
            errors.append(f"duplicate finding id: {fid!r}")
        else:
            finding_ids.add(fid)

        severity = item.get("severity")
        if severity not in VALID_SEVERITIES:
            errors.append(f"{prefix}.severity must be one of {', '.join(VALID_SEVERITIES)}")

        ftitle = item.get("title")
        if not isinstance(ftitle, str) or not ftitle.strip():
            errors.append(f"{prefix}.title must be a non-empty string")

        detail = item.get("detail")
        if not isinstance(detail, str) or not detail.strip():
            errors.append(f"{prefix}.detail must be a non-empty string")

        node_ids = _as_string_list(item.get("node_ids"), f"{prefix}.node_ids", errors)
        findings.append(
            {
                "id": fid,
                "severity": severity if severity in VALID_SEVERITIES else "P2",
                "title": str(ftitle or "").strip(),
                "category": str(item.get("category") or "Correctness").strip(),
                "file": str(item.get("file") or "").strip(),
                "line": item.get("line"),
                "detail": str(detail or "").strip(),
                "evidence": str(item.get("evidence") or "").strip(),
                "suggestion": str(item.get("suggestion") or "").strip(),
                "code_snippet": str(item.get("code_snippet") or ""),
                "critic_note": str(item.get("critic_note") or "").strip(),
                "node_ids": node_ids,
            }
        )

    # Validate flowchart
    raw_flowchart = payload.get("flowchart", {})
    if raw_flowchart is None:
        raw_flowchart = {}
    if not isinstance(raw_flowchart, dict):
        errors.append("flowchart must be an object")
        raw_flowchart = {}

    raw_nodes = raw_flowchart.get("nodes", [])
    raw_edges = raw_flowchart.get("edges", [])
    if not isinstance(raw_nodes, list) or not raw_nodes:
        errors.append("flowchart.nodes must be a non-empty list")
        raw_nodes = []
    if not isinstance(raw_edges, list):
        errors.append("flowchart.edges must be a list")
        raw_edges = []

    nodes: list[dict[str, Any]] = []
    node_ids_seen: set[str] = set()
    for index, item in enumerate(raw_nodes):
        prefix = f"flowchart.nodes[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix} must be an object")
            continue
        nid = item.get("id")
        if not isinstance(nid, str) or not nid.strip():
            errors.append(f"{prefix}.id must be a non-empty string")
            continue
        nid = nid.strip()
        if nid in node_ids_seen:
            errors.append(f"duplicate flowchart node id: {nid!r}")
            continue
        node_ids_seen.add(nid)

        label = item.get("label")
        if not isinstance(label, str) or not label.strip():
            errors.append(f"{prefix}.label must be a non-empty string")

        status = str(item.get("status") or "unchanged").strip()
        if status not in VALID_NODE_STATUSES:
            errors.append(
                f"{prefix}.status must be one of: {', '.join(sorted(VALID_NODE_STATUSES))}"
            )
            status = "unchanged"

        stage = item.get("stage")
        if stage is not None and (not isinstance(stage, int) or isinstance(stage, bool) or stage < 0):
            errors.append(f"{prefix}.stage must be a non-negative integer")
            stage = None

        linked_findings = _as_string_list(item.get("finding_ids"), f"{prefix}.finding_ids", errors)
        files = _as_string_list(item.get("files"), f"{prefix}.files", errors)
        nodes.append(
            {
                "id": nid,
                "label": str(label or nid).strip(),
                "subtitle": str(item.get("subtitle") or "").strip(),
                "status": status,
                "stage": stage,
                "summary": str(item.get("summary") or "").strip(),
                "files": files,
                "finding_ids": linked_findings,
            }
        )

    edges: list[dict[str, Any]] = []
    for index, item in enumerate(raw_edges):
        prefix = f"flowchart.edges[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix} must be an object")
            continue
        source = item.get("from")
        target = item.get("to")
        if not isinstance(source, str) or source.strip() not in node_ids_seen:
            errors.append(f"{prefix}.from references unknown node {source!r}")
            continue
        if not isinstance(target, str) or target.strip() not in node_ids_seen:
            errors.append(f"{prefix}.to references unknown node {target!r}")
            continue
        kind = str(item.get("kind") or "normal").strip()
        if kind not in VALID_EDGE_KINDS:
            errors.append(f"{prefix}.kind must be one of: {', '.join(sorted(VALID_EDGE_KINDS))}")
            kind = "normal"
        edges.append(
            {
                "from": source.strip(),
                "to": target.strip(),
                "label": str(item.get("label") or "").strip(),
                "kind": kind,
            }
        )

    # Cross-validate node <-> finding references and synchronize bidirectional links
    node_map = {node["id"]: node for node in nodes}
    finding_map = {finding["id"]: finding for finding in findings}

    for node in nodes:
        for fid in node["finding_ids"]:
            if fid not in finding_map:
                errors.append(f"flowchart node {node['id']!r} references unknown finding {fid!r}")
            elif node["id"] not in finding_map[fid]["node_ids"]:
                finding_map[fid]["node_ids"].append(node["id"])

    for finding in findings:
        for nid in finding["node_ids"]:
            if nid not in node_map:
                errors.append(f"finding {finding['id']!r} references unknown flowchart node {nid!r}")
            elif finding["id"] not in node_map[nid]["finding_ids"]:
                node_map[nid]["finding_ids"].append(finding["id"])

    # Validate risk_focus
    raw_focus = payload.get("risk_focus", [])
    if not isinstance(raw_focus, list):
        errors.append("risk_focus must be a list")
        raw_focus = []
    risk_focus: list[dict[str, Any]] = []
    for index, item in enumerate(raw_focus):
        prefix = f"risk_focus[{index}]"
        if isinstance(item, str) and item.strip():
            risk_focus.append({"title": item.strip(), "detail": "", "severity": "P1", "finding_id": ""})
        elif isinstance(item, dict):
            rf_title = str(item.get("title") or "").strip()
            if not rf_title:
                errors.append(f"{prefix}.title must be a non-empty string")
            rf_sev = str(item.get("severity") or "P1").strip()
            if rf_sev not in VALID_SEVERITIES:
                errors.append(f"{prefix}.severity must be one of {', '.join(VALID_SEVERITIES)}")
                rf_sev = "P1"
            rf_fid = str(item.get("finding_id") or "").strip()
            if rf_fid and rf_fid not in finding_map:
                errors.append(f"{prefix}.finding_id references unknown finding {rf_fid!r}")
            risk_focus.append(
                {
                    "title": rf_title,
                    "detail": str(item.get("detail") or "").strip(),
                    "severity": rf_sev,
                    "finding_id": rf_fid,
                }
            )
        else:
            errors.append(f"{prefix} must be a string or object")

    # Validate change_groups
    raw_groups = payload.get("change_groups", [])
    if raw_groups is None:
        raw_groups = []
    if not isinstance(raw_groups, list):
        errors.append("change_groups must be a list")
        raw_groups = []
    change_groups: list[dict[str, Any]] = []
    for index, item in enumerate(raw_groups):
        prefix = f"change_groups[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix} must be an object")
            continue
        gtitle = str(item.get("title") or "").strip()
        if not gtitle:
            errors.append(f"{prefix}.title must be a non-empty string")
        gnode_ids = _as_string_list(item.get("node_ids"), f"{prefix}.node_ids", errors)
        for nid in gnode_ids:
            if nid not in node_map:
                errors.append(f"{prefix}.node_ids references unknown node {nid!r}")
        change_groups.append(
            {
                "title": gtitle,
                "summary": str(item.get("summary") or "").strip(),
                "files": _as_string_list(item.get("files"), f"{prefix}.files", errors),
                "node_ids": gnode_ids,
            }
        )

    verified_safe = _as_string_list(payload.get("verified_safe"), "verified_safe", errors)
    limitations = _as_string_list(payload.get("limitations"), "limitations", errors)

    if errors:
        raise ReportValidationError("; ".join(errors))

    return {
        "title": str(title).strip(),
        "verdict": verdict,
        "summary": str(summary).strip(),
        "metadata": {
            "repo": str(metadata.get("repo") or "").strip(),
            "branch": str(metadata.get("branch") or "").strip(),
            "base": str(metadata.get("base") or "").strip(),
            "head": str(metadata.get("head") or "").strip(),
            "generated_at": str(
                metadata.get("generated_at") or datetime.now().astimezone().isoformat(timespec="seconds")
            ).strip(),
            "files_changed": metadata.get("files_changed"),
            "insertions": metadata.get("insertions"),
            "deletions": metadata.get("deletions"),
        },
        "risk_focus": risk_focus,
        "flowchart": {
            "title": str(raw_flowchart.get("title") or "Change Impact & Execution Flow").strip(),
            "subtitle": str(
                raw_flowchart.get("subtitle")
                or "Click any node to highlight upstream/downstream dependencies and inspect findings."
            ).strip(),
            "nodes": nodes,
            "edges": edges,
        },
        "change_groups": change_groups,
        "findings": findings,
        "verified_safe": verified_safe,
        "limitations": limitations,
    }


def _text_units(text: str) -> int:
    return sum(2 if ord(ch) > 127 else 1 for ch in text)


def _wrap_svg_text(text: str, max_units: int = 20, max_lines: int = 2) -> list[str]:
    """Wrap ASCII/CJK labels at word boundaries when possible so text fits inside SVG cards."""
    cleaned = " ".join(text.split())
    if not cleaned:
        return [""]
    tokens = re.findall(r"[A-Za-z0-9_./-]+|[^\sA-Za-z0-9_./-]+", cleaned)
    lines: list[str] = []
    current = ""
    overflowed = False

    for token in tokens:
        sep = " " if current and current[-1].isascii() and token[0].isascii() else ""
        candidate = f"{current}{sep}{token}"
        if _text_units(candidate) <= max_units:
            current = candidate
            continue
        if current:
            lines.append(current.strip())
            if len(lines) == max_lines:
                overflowed = True
                break
            current = ""
        # Token itself fits on a fresh line
        if _text_units(token) <= max_units:
            current = token
        else:
            # Break long single token/CJK run cleanly
            chunk = ""
            for ch in token:
                if _text_units(chunk + ch) > max_units and chunk:
                    lines.append(chunk)
                    if len(lines) == max_lines:
                        overflowed = True
                        chunk = ""
                        break
                    chunk = ch
                else:
                    chunk += ch
            if overflowed:
                break
            current = chunk

    if not overflowed and current.strip() and len(lines) < max_lines:
        lines.append(current.strip())
    elif overflowed and lines:
        last = lines[-1]
        lines[-1] = (last[:-1] + "…") if len(last) > 1 else "…"
    return lines[:max_lines] or [""]


def compute_flowchart_layout(
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compute a deterministic left-to-right layered layout for the SVG flowchart."""
    node_order = {node["id"]: index for index, node in enumerate(nodes)}
    outgoing: dict[str, list[str]] = defaultdict(list)
    incoming: dict[str, list[str]] = defaultdict(list)
    indegree: dict[str, int] = {node["id"]: 0 for node in nodes}

    for edge in edges:
        src, dst = edge["from"], edge["to"]
        if src == dst:
            continue
        outgoing[src].append(dst)
        incoming[dst].append(src)
        indegree[dst] += 1

    # Compute automatic topological layers via Kahn's algorithm; break cycles deterministically.
    auto_stage: dict[str, int] = {}
    queue: deque[str] = deque(
        sorted((nid for nid, deg in indegree.items() if deg == 0), key=lambda x: node_order[x])
    )
    remaining = dict(indegree)

    while len(auto_stage) < len(nodes):
        if not queue:
            unresolved = [nid for nid in node_order if nid not in auto_stage]
            pick = min(unresolved, key=lambda x: (remaining[x], node_order[x]))
            queue.append(pick)
        nid = queue.popleft()
        if nid in auto_stage:
            continue
        parent_stages = [auto_stage[p] for p in incoming[nid] if p in auto_stage]
        auto_stage[nid] = (max(parent_stages) + 1) if parent_stages else 0
        for nxt in outgoing[nid]:
            if nxt in auto_stage:
                continue
            remaining[nxt] = max(0, remaining[nxt] - 1)
            if remaining[nxt] == 0:
                queue.append(nxt)

    columns: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for node in nodes:
        col = node["stage"] if node.get("stage") is not None else auto_stage[node["id"]]
        columns[col].append(node)

    sorted_cols = sorted(columns)
    node_w = 196
    node_h = 84
    col_gap = 82
    row_gap = 34
    pad_x = 40
    pad_y = 44

    max_rows = max(len(columns[c]) for c in sorted_cols)
    content_height = max_rows * node_h + max(0, max_rows - 1) * row_gap
    canvas_width = pad_x * 2 + len(sorted_cols) * node_w + max(0, len(sorted_cols) - 1) * col_gap
    canvas_height = pad_y * 2 + content_height + 24

    positions: dict[str, dict[str, Any]] = {}
    for col_idx, col_key in enumerate(sorted_cols):
        col_nodes = columns[col_key]
        col_height = len(col_nodes) * node_h + max(0, len(col_nodes) - 1) * row_gap
        start_y = pad_y + (content_height - col_height) / 2
        x = pad_x + col_idx * (node_w + col_gap)
        for row_idx, node in enumerate(col_nodes):
            y = start_y + row_idx * (node_h + row_gap)
            positions[node["id"]] = {
                "x": round(x, 1),
                "y": round(y, 1),
                "w": node_w,
                "h": node_h,
                "cx": round(x + node_w / 2, 1),
                "cy": round(y + node_h / 2, 1),
                "col": col_idx,
            }

    routed_edges: list[dict[str, Any]] = []
    for index, edge in enumerate(edges):
        src = positions[edge["from"]]
        dst = positions[edge["to"]]
        if edge["from"] == edge["to"]:
            x1 = src["x"] + src["w"] * 0.72
            y1 = src["y"]
            x2 = src["x"] + src["w"] * 0.28
            y2 = src["y"]
            path = f"M {x1:.1f} {y1:.1f} C {x1:.1f} {y1 - 44:.1f}, {x2:.1f} {y2 - 44:.1f}, {x2:.1f} {y2:.1f}"
            lx, ly = src["cx"], y1 - 36
        elif dst["col"] > src["col"]:
            col_span = dst["col"] - src["col"]
            if col_span > 1 and abs(dst["cy"] - src["cy"]) < node_h * 0.7:
                # Arc skip-column same-row edges cleanly above intermediate nodes
                x1 = src["cx"]
                y1 = src["y"]
                x2 = dst["cx"]
                y2 = dst["y"]
                arch_y = min(y1, y2) - 42
                path = f"M {x1:.1f} {y1:.1f} C {x1:.1f} {arch_y:.1f}, {x2:.1f} {arch_y:.1f}, {x2:.1f} {y2:.1f}"
                lx, ly = (x1 + x2) / 2, arch_y + 8
            else:
                x1 = src["x"] + src["w"]
                y1 = src["cy"]
                x2 = dst["x"]
                y2 = dst["cy"]
                dx = max(36.0, (x2 - x1) * 0.48)
                path = f"M {x1:.1f} {y1:.1f} C {x1 + dx:.1f} {y1:.1f}, {x2 - dx:.1f} {y2:.1f}, {x2:.1f} {y2:.1f}"
                lx, ly = (x1 + x2) / 2, (y1 + y2) / 2 - 8
        elif dst["col"] == src["col"]:
            going_down = dst["cy"] >= src["cy"]
            x1 = src["cx"]
            y1 = src["y"] + src["h"] if going_down else src["y"]
            x2 = dst["cx"]
            y2 = dst["y"] if going_down else dst["y"] + dst["h"]
            curve_x = src["x"] + src["w"] + 26 if going_down else src["x"] - 26
            path = f"M {x1:.1f} {y1:.1f} Q {curve_x:.1f} {(y1 + y2) / 2:.1f}, {x2:.1f} {y2:.1f}"
            lx, ly = (x1 + curve_x) / 2, (y1 + y2) / 2
        else:
            # Back-edge routed cleanly along an overhead arc
            x1 = src["cx"]
            y1 = src["y"]
            x2 = dst["cx"]
            y2 = dst["y"]
            arch_y = min(y1, y2) - 34
            path = f"M {x1:.1f} {y1:.1f} C {x1:.1f} {arch_y:.1f}, {x2:.1f} {arch_y:.1f}, {x2:.1f} {y2:.1f}"
            lx, ly = (x1 + x2) / 2, arch_y + 6

        routed_edges.append(
            {
                "index": index,
                "from": edge["from"],
                "to": edge["to"],
                "label": edge["label"],
                "kind": edge["kind"],
                "path": path,
                "lx": round(lx, 1),
                "ly": round(ly, 1),
            }
        )

    return {
        "width": max(canvas_width, 640),
        "height": max(canvas_height, 260),
        "positions": positions,
        "edges": routed_edges,
    }


def _render_svg_flowchart(report: dict[str, Any]) -> str:
    flowchart = report["flowchart"]
    nodes = flowchart["nodes"]
    edges = flowchart["edges"]
    layout = compute_flowchart_layout(nodes, edges)
    positions = layout["positions"]
    finding_sev = {f["id"]: f["severity"] for f in report["findings"]}

    edge_parts: list[str] = []
    for edge in layout["edges"]:
        kind = edge["kind"]
        marker = f"url(#arrow-{kind})"
        edge_parts.append(
            f'<g class="fc-edge edge-{kind}" data-from="{_esc(edge["from"])}" data-to="{_esc(edge["to"])}">'
            f'<path class="fc-edge-path" d="{edge["path"]}" marker-end="{marker}" />'
            + (
                f'<g class="fc-edge-label" transform="translate({edge["lx"]}, {edge["ly"]})">'
                f'<text text-anchor="middle" dy="-2">{_esc(edge["label"])}</text></g>'
                if edge["label"]
                else ""
            )
            + "</g>"
        )

    node_parts: list[str] = []
    for node in nodes:
        pos = positions[node["id"]]
        status = node["status"]
        status_label, status_cls = VALID_NODE_STATUSES[status]
        fids = node["finding_ids"]
        highest = ""
        for sev in VALID_SEVERITIES:
            if any(finding_sev.get(fid) == sev for fid in fids):
                highest = sev
                break
        title_lines = _wrap_svg_text(node["label"], max_units=19, max_lines=2)
        subtitle_lines = _wrap_svg_text(node["subtitle"], max_units=22, max_lines=1) if node["subtitle"] else []

        text_svg: list[str] = []
        base_y = pos["y"] + (38 if len(title_lines) == 1 else 31)
        for idx, line in enumerate(title_lines):
            text_svg.append(
                f'<text class="fc-node-title" x="{pos["x"] + 14:.1f}" y="{base_y + idx * 17:.1f}">{_esc(line)}</text>'
            )
        if subtitle_lines:
            text_svg.append(
                f'<text class="fc-node-sub" x="{pos["x"] + 14:.1f}" y="{pos["y"] + pos["h"] - 12:.1f}">{_esc(subtitle_lines[0])}</text>'
            )

        badge_svg = ""
        if fids:
            badge_cls = f"fc-badge-{highest.lower()}" if highest else "fc-badge-p2"
            badge_text = f"{highest} · {len(fids)}" if highest else str(len(fids))
            bx = pos["x"] + pos["w"] - 56
            by = pos["y"] + 8
            badge_svg = (
                f'<g class="fc-node-badge {badge_cls}">'
                f'<rect x="{bx:.1f}" y="{by:.1f}" width="48" height="18" rx="9" />'
                f'<text x="{bx + 24:.1f}" y="{by + 12.5:.1f}" text-anchor="middle">{_esc(badge_text)}</text>'
                f"</g>"
            )

        status_pill = (
            f'<text class="fc-node-status" x="{pos["x"] + 14:.1f}" y="{pos["y"] + 18:.1f}">{_esc(status_label.upper())}</text>'
        )

        node_parts.append(
            f'<g class="fc-node {status_cls}" data-node-id="{_esc(node["id"])}" '
            f'role="button" tabindex="0" aria-label="{_esc(node["label"])} ({_esc(status_label)})">'
            f'<rect class="fc-node-rect" x="{pos["x"]:.1f}" y="{pos["y"]:.1f}" '
            f'width="{pos["w"]}" height="{pos["h"]}" rx="12" />'
            f"{status_pill}{badge_svg}{''.join(text_svg)}</g>"
        )

    return (
        f'<svg id="flowchart-svg" viewBox="0 0 {layout["width"]} {layout["height"]}" '
        f'width="100%" height="100%" role="img" aria-label="{_esc(flowchart["title"])}">'
        "<defs>"
        '<marker id="arrow-normal" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">'
        '<path d="M 0 1.5 L 10 5 L 0 8.5 z" class="arrow-fill-normal" /></marker>'
        '<marker id="arrow-changed" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">'
        '<path d="M 0 1.5 L 10 5 L 0 8.5 z" class="arrow-fill-changed" /></marker>'
        '<marker id="arrow-risk" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">'
        '<path d="M 0 1.5 L 10 5 L 0 8.5 z" class="arrow-fill-risk" /></marker>'
        '<marker id="arrow-async" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">'
        '<path d="M 0 1.5 L 10 5 L 0 8.5 z" class="arrow-fill-async" /></marker>'
        "</defs>"
        f'<g id="fc-viewport">{"".join(edge_parts)}{"".join(node_parts)}</g>'
        "</svg>"
    )


def render_html(payload: dict[str, Any]) -> str:
    """Validate payload and render a self-contained interactive HTML report."""
    report = validate_payload(payload)
    verdict_label, verdict_cls = VALID_VERDICTS[report["verdict"]]
    meta = report["metadata"]
    findings = report["findings"]
    counts = {sev: sum(1 for item in findings if item["severity"] == sev) for sev in VALID_SEVERITIES}
    report_key = hashlib.sha256(
        f"{report['title']}|{meta['branch']}|{meta['head']}|{len(findings)}".encode("utf-8")
    ).hexdigest()[:12]

    # Header meta chips
    meta_chips: list[str] = []
    if meta["repo"]:
        meta_chips.append(f'<span class="chip"><strong>Repo:</strong> {_esc(meta["repo"])}</span>')
    if meta["branch"]:
        meta_chips.append(f'<span class="chip"><strong>Branch:</strong> {_esc(meta["branch"])}</span>')
    if meta["base"] or meta["head"]:
        span = f"{meta['base']} → {meta['head']}" if meta["base"] and meta["head"] else (meta["base"] or meta["head"])
        meta_chips.append(f'<span class="chip"><strong>Range:</strong> {_esc(span)}</span>')
    if meta["files_changed"] is not None:
        diff_stat = f"{meta['files_changed']} files"
        if meta["insertions"] is not None or meta["deletions"] is not None:
            diff_stat += f" (+{meta['insertions'] or 0} / -{meta['deletions'] or 0})"
        meta_chips.append(f'<span class="chip"><strong>Diff:</strong> {_esc(diff_stat)}</span>')
    meta_chips.append(f'<span class="chip"><strong>Generated:</strong> {_esc(meta["generated_at"])}</span>')

    # Risk focus cards
    risk_focus_items: list[str] = []
    for item in report["risk_focus"]:
        sev_label, sev_cls = SEVERITY_META[item["severity"]]
        jump_btn = (
            f'<button type="button" class="link-btn jump-finding" data-finding-id="{_esc(item["finding_id"])}">'
            f'Jump to {_esc(item["finding_id"])} →</button>'
            if item["finding_id"]
            else ""
        )
        detail_html = f'<p class="rf-detail">{_esc(item["detail"])}</p>' if item["detail"] else ""
        risk_focus_items.append(
            f'<li class="rf-item">'
            f'<div class="rf-head"><span class="badge {sev_cls}">{_esc(sev_label)}</span>'
            f'<strong>{_esc(item["title"])}</strong>{jump_btn}</div>'
            f"{detail_html}</li>"
        )
    if not risk_focus_items:
        risk_focus_items.append(
            '<li class="rf-item rf-clear">No high-priority blockers flagged; verify change groups and test coverage below.</li>'
        )

    # Change groups
    group_cards: list[str] = []
    for group in report["change_groups"]:
        files_html = "".join(f'<code>{_esc(f)}</code>' for f in group["files"])
        nodes_html = "".join(
            f'<button type="button" class="node-pill jump-node" data-node-id="{_esc(nid)}">Node: {_esc(nid)}</button>'
            for nid in group["node_ids"]
        )
        group_cards.append(
            f'<article class="group-card">'
            f'<h3>{_esc(group["title"])}</h3>'
            f'<p>{_esc(group["summary"])}</p>'
            f'<div class="pill-row">{files_html}{nodes_html}</div>'
            f"</article>"
        )

    # Findings HTML
    finding_cards: list[str] = []
    for finding in findings:
        sev_label, sev_cls = SEVERITY_META[finding["severity"]]
        loc = finding["file"]
        if loc and finding["line"] is not None:
            loc = f"{loc}:{finding['line']}"
        loc_html = f'<code class="loc-pill">{_esc(loc)}</code>' if loc else ""
        node_links = "".join(
            f'<button type="button" class="node-pill jump-node" data-node-id="{_esc(nid)}">Flow: {_esc(nid)}</button>'
            for nid in finding["node_ids"]
        )
        snippet_html = (
            f'<div class="sub-block"><div class="sub-label">Code Context</div>'
            f'<pre><code>{_esc(finding["code_snippet"])}</code></pre></div>'
            if finding["code_snippet"]
            else ""
        )
        evidence_html = (
            f'<div class="sub-block"><div class="sub-label">Evidence &amp; Failure Path</div>'
            f'<p>{_esc(finding["evidence"])}</p></div>'
            if finding["evidence"]
            else ""
        )
        suggestion_html = (
            f'<div class="sub-block"><div class="sub-label">Suggested Fix</div>'
            f'<p>{_esc(finding["suggestion"])}</p></div>'
            if finding["suggestion"]
            else ""
        )
        critic_html = (
            f'<div class="critic-note"><strong>Critic Verification:</strong> {_esc(finding["critic_note"])}</div>'
            if finding["critic_note"]
            else ""
        )
        search_blob = " ".join(
            [
                finding["id"],
                finding["severity"],
                finding["category"],
                finding["title"],
                finding["file"],
                finding["detail"],
                finding["evidence"],
                finding["suggestion"],
            ]
        ).lower()

        finding_cards.append(
            f'<article class="finding-card" id="finding-{_esc(finding["id"])}" '
            f'data-finding-id="{_esc(finding["id"])}" data-severity="{_esc(finding["severity"])}" '
            f'data-search="{_esc(search_blob)}">'
            f'<div class="finding-head">'
            f'<label class="check-wrap" title="Mark reviewed">'
            f'<input type="checkbox" class="finding-check" data-finding-id="{_esc(finding["id"])}" />'
            f'<span class="badge {sev_cls}">{_esc(sev_label)}</span></label>'
            f'<span class="finding-id">{_esc(finding["id"])}</span>'
            f'<h3 class="finding-title">{_esc(finding["title"])}</h3>'
            f'<span class="cat-pill">{_esc(finding["category"])}</span>'
            f"</div>"
            f'<div class="finding-meta">{loc_html}{node_links}</div>'
            f'<p class="finding-detail">{_esc(finding["detail"])}</p>'
            f"{evidence_html}{snippet_html}{suggestion_html}{critic_html}"
            f"</article>"
        )

    if not finding_cards:
        finding_cards.append(
            '<div class="empty-state">No confirmed issues found after adversarial verification.</div>'
        )

    verified_html = "".join(f"<li>{_esc(item)}</li>" for item in report["verified_safe"])
    limitations_html = "".join(f"<li>{_esc(item)}</li>" for item in report["limitations"])

    svg_markup = _render_svg_flowchart(report)
    embedded_data = _safe_json_for_script(
        {
            "reportKey": report_key,
            "nodes": report["flowchart"]["nodes"],
            "edges": report["flowchart"]["edges"],
            "findings": [
                {
                    "id": f["id"],
                    "severity": f["severity"],
                    "title": f["title"],
                    "file": f["file"],
                    "line": f["line"],
                    "node_ids": f["node_ids"],
                }
                for f in findings
            ],
        }
    )

    change_groups_section = (
        f'<section class="panel"><div class="panel-head"><h2>Change Themes</h2>'
        f'<span class="muted">{len(group_cards)} logical groups</span></div>'
        f'<div class="group-grid">{"".join(group_cards)}</div></section>'
        if group_cards
        else ""
    )

    verification_section = ""
    if verified_html or limitations_html:
        verification_section = (
            '<section class="panel two-col">'
            + (
                f'<div><h2>Verified Safe / Dismissed False Positives</h2><ul class="bullet-list">{verified_html}</ul></div>'
                if verified_html
                else "<div></div>"
            )
            + (
                f'<div><h2>Review Scope &amp; Limitations</h2><ul class="bullet-list">{limitations_html}</ul></div>'
                if limitations_html
                else "<div></div>"
            )
            + "</section>"
        )

    return f"""<!DOCTYPE html>
<html lang="en" data-theme="light">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{_esc(report["title"])} — Code Review Report</title>
<style>
:root {{
  --bg: #f6f8fb;
  --surface: #ffffff;
  --surface-alt: #f1f5f9;
  --border: #dbe3ee;
  --text: #0f172a;
  --muted: #475569;
  --accent: #2563eb;
  --accent-soft: #dbeafe;
  --p0: #dc2626;
  --p0-bg: #fee2e2;
  --p1: #d97706;
  --p1-bg: #fef3c7;
  --p2: #2563eb;
  --p2-bg: #dbeafe;
  --p3: #475569;
  --p3-bg: #e2e8f0;
  --ok: #059669;
  --ok-bg: #d1fae5;
  --shadow: 0 8px 24px rgba(15, 23, 42, 0.06);
  --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Hiragino Sans GB", sans-serif;
}}
html[data-theme="dark"] {{
  --bg: #0b1120;
  --surface: #111827;
  --surface-alt: #1e293b;
  --border: #2b384d;
  --text: #e2e8f0;
  --muted: #94a3b8;
  --accent: #60a5fa;
  --accent-soft: #1e3a5f;
  --p0: #f87171;
  --p0-bg: #450a0a;
  --p1: #fbbf24;
  --p1-bg: #451a03;
  --p2: #60a5fa;
  --p2-bg: #172554;
  --p3: #cbd5e1;
  --p3-bg: #334155;
  --ok: #34d399;
  --ok-bg: #064e3b;
  --shadow: 0 8px 24px rgba(0, 0, 0, 0.35);
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  font-family: var(--sans);
  background: var(--bg);
  color: var(--text);
  line-height: 1.55;
}}
.page {{
  max-width: 1240px;
  margin: 0 auto;
  padding: 24px 20px 56px;
  display: flex;
  flex-direction: column;
  gap: 20px;
}}
.hero, .panel, .risk-focus {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 16px;
  padding: 20px 24px;
  box-shadow: var(--shadow);
}}
.hero-top {{
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: flex-start;
  gap: 12px;
}}
.hero h1 {{ margin: 0 0 8px; font-size: 1.55rem; letter-spacing: -0.02em; }}
.hero-actions {{ display: flex; gap: 8px; align-items: center; }}
.summary {{ margin: 10px 0 14px; font-size: 0.98rem; color: var(--text); }}
.chip-row, .pill-row {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }}
.chip {{
  font-size: 0.82rem;
  color: var(--muted);
  background: var(--surface-alt);
  border: 1px solid var(--border);
  padding: 4px 10px;
  border-radius: 999px;
}}
.verdict {{
  display: inline-flex;
  align-items: center;
  font-weight: 700;
  font-size: 0.86rem;
  padding: 6px 12px;
  border-radius: 999px;
}}
.verdict-approve {{ background: var(--ok-bg); color: var(--ok); }}
.verdict-warn {{ background: var(--p1-bg); color: var(--p1); }}
.verdict-block {{ background: var(--p0-bg); color: var(--p0); }}
.verdict-discuss {{ background: var(--p2-bg); color: var(--p2); }}
.btn, .link-btn, .node-pill {{
  font-family: inherit;
  cursor: pointer;
  border: 1px solid var(--border);
  background: var(--surface-alt);
  color: var(--text);
  border-radius: 8px;
  padding: 6px 11px;
  font-size: 0.82rem;
  transition: background 0.15s, border-color 0.15s, transform 0.12s;
}}
.btn:hover, .link-btn:hover, .node-pill:hover {{ border-color: var(--accent); color: var(--accent); }}
.btn.active {{ background: var(--accent); border-color: var(--accent); color: #fff; }}
.node-pill {{ padding: 3px 9px; border-radius: 999px; font-size: 0.78rem; }}
.risk-focus {{
  border-left: 5px solid var(--p0);
  background: linear-gradient(90deg, rgba(220, 38, 38, 0.05), var(--surface) 28%);
}}
.risk-focus h2 {{ margin: 0 0 10px; font-size: 1.08rem; }}
.rf-list {{ list-style: none; padding: 0; margin: 0; display: flex; flex-direction: column; gap: 10px; }}
.rf-item {{ padding: 10px 12px; border-radius: 10px; background: var(--surface-alt); border: 1px solid var(--border); }}
.rf-head {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }}
.rf-head .link-btn {{ margin-left: auto; }}
.rf-detail {{ margin: 6px 0 0; font-size: 0.9rem; color: var(--muted); }}
.panel-head {{
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  margin-bottom: 14px;
}}
.panel-head h2 {{ margin: 0; font-size: 1.12rem; }}
.muted {{ color: var(--muted); font-size: 0.86rem; }}
.flow-layout {{
  display: grid;
  grid-template-columns: minmax(0, 1fr) 310px;
  gap: 16px;
  align-items: stretch;
}}
@media (max-width: 960px) {{
  .flow-layout {{ grid-template-columns: 1fr; }}
}}
.flow-stage {{
  border: 1px solid var(--border);
  border-radius: 12px;
  background: var(--surface-alt);
  overflow: hidden;
  min-height: 300px;
  position: relative;
  cursor: grab;
}}
.flow-stage:active {{ cursor: grabbing; }}
.flow-inspector {{
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 14px 16px;
  background: var(--surface-alt);
  display: flex;
  flex-direction: column;
  gap: 10px;
  font-size: 0.88rem;
}}
.flow-inspector h3 {{ margin: 0; font-size: 0.98rem; }}
.legend {{
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  margin-top: 10px;
  font-size: 0.78rem;
  color: var(--muted);
}}
.legend-item {{ display: inline-flex; align-items: center; gap: 6px; }}
.swatch {{ width: 12px; height: 12px; border-radius: 3px; border: 1.5px solid; }}
.sw-unchanged {{ background: var(--surface); border-color: #94a3b8; }}
.sw-modified {{ background: #eff6ff; border-color: #2563eb; }}
.sw-added {{ background: #ecfdf5; border-color: #059669; }}
.sw-removed {{ background: #fff1f2; border-color: #e11d48; border-style: dashed; }}
.sw-risk {{ background: #fef2f2; border-color: #dc2626; }}
.sw-external {{ background: #f8fafc; border-color: #6366f1; border-style: dashed; }}
/* Flowchart SVG styling */
.fc-node {{ cursor: pointer; transition: opacity 0.2s; }}
.fc-node:focus {{ outline: none; }}
.fc-node-rect {{ stroke-width: 1.8; transition: stroke-width 0.15s, filter 0.15s; }}
.fc-node:hover .fc-node-rect, .fc-node:focus .fc-node-rect {{ stroke-width: 2.8; filter: drop-shadow(0 4px 10px rgba(37,99,235,0.22)); }}
.fc-node.selected .fc-node-rect {{ stroke-width: 3.2; filter: drop-shadow(0 0 0 3px var(--accent)); }}
.fc-node.dimmed, .fc-edge.dimmed {{ opacity: 0.2; }}
.node-unchanged .fc-node-rect {{ fill: var(--surface); stroke: #94a3b8; }}
.node-modified .fc-node-rect {{ fill: #eff6ff; stroke: #2563eb; }}
.node-added .fc-node-rect {{ fill: #ecfdf5; stroke: #059669; }}
.node-removed .fc-node-rect {{ fill: #fff1f2; stroke: #e11d48; stroke-dasharray: 6 4; }}
.node-risk .fc-node-rect {{ fill: #fef2f2; stroke: #dc2626; stroke-width: 2.4; }}
.node-external .fc-node-rect {{ fill: #f8fafc; stroke: #6366f1; stroke-dasharray: 5 4; }}
html[data-theme="dark"] .node-modified .fc-node-rect {{ fill: #172554; stroke: #60a5fa; }}
html[data-theme="dark"] .node-added .fc-node-rect {{ fill: #064e3b; stroke: #34d399; }}
html[data-theme="dark"] .node-removed .fc-node-rect {{ fill: #4c0519; stroke: #fb7185; }}
html[data-theme="dark"] .node-risk .fc-node-rect {{ fill: #450a0a; stroke: #f87171; }}
html[data-theme="dark"] .node-external .fc-node-rect {{ fill: #1e1b4b; stroke: #818cf8; }}
.fc-node-status {{ font-size: 9.5px; font-weight: 700; letter-spacing: 0.06em; fill: var(--muted); }}
.fc-node-title {{ font-size: 13px; font-weight: 700; fill: var(--text); }}
.fc-node-sub {{ font-size: 10.5px; fill: var(--muted); }}
.fc-node-badge text {{ font-size: 10px; font-weight: 700; fill: #fff; }}
.fc-badge-p0 rect {{ fill: #dc2626; }}
.fc-badge-p1 rect {{ fill: #d97706; }}
.fc-badge-p2 rect {{ fill: #2563eb; }}
.fc-badge-p3 rect {{ fill: #475569; }}
.fc-edge {{ transition: opacity 0.2s; }}
.fc-edge-path {{ fill: none; stroke-width: 2; }}
.edge-normal .fc-edge-path {{ stroke: #94a3b8; }}
.edge-changed .fc-edge-path {{ stroke: #2563eb; stroke-width: 2.4; }}
.edge-risk .fc-edge-path {{ stroke: #dc2626; stroke-width: 2.6; }}
.edge-async .fc-edge-path {{ stroke: #6366f1; stroke-dasharray: 6 4; }}
.arrow-fill-normal {{ fill: #94a3b8; }}
.arrow-fill-changed {{ fill: #2563eb; }}
.arrow-fill-risk {{ fill: #dc2626; }}
.arrow-fill-async {{ fill: #6366f1; }}
.fc-edge-label text {{ font-size: 10.5px; font-weight: 600; fill: var(--muted); paint-order: stroke; stroke: var(--surface-alt); stroke-width: 4px; }}
.trace-active .edge-changed .fc-edge-path,
.trace-active .edge-risk .fc-edge-path,
.trace-active .edge-async .fc-edge-path {{
  stroke-dasharray: 8 5;
  animation: flowDash 0.9s linear infinite;
}}
@keyframes flowDash {{
  to {{ stroke-dashoffset: -26; }}
}}
/* Change groups */
.group-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 12px; }}
.group-card {{
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 14px 16px;
  background: var(--surface-alt);
}}
.group-card h3 {{ margin: 0 0 6px; font-size: 0.96rem; }}
.group-card p {{ margin: 0 0 10px; font-size: 0.88rem; color: var(--muted); }}
code {{
  font-family: var(--mono);
  font-size: 0.8rem;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 2px 6px;
}}
/* Findings */
.filter-bar {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 14px; }}
.search-input {{
  margin-left: auto;
  min-width: 220px;
  padding: 6px 10px;
  border-radius: 8px;
  border: 1px solid var(--border);
  background: var(--surface-alt);
  color: var(--text);
  font-size: 0.85rem;
}}
.finding-list {{ display: flex; flex-direction: column; gap: 14px; }}
.finding-card {{
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 16px 18px;
  background: var(--surface-alt);
  transition: border-color 0.2s, opacity 0.2s;
}}
.finding-card.flash {{ border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-soft); }}
.finding-card.reviewed {{ opacity: 0.62; }}
.finding-head {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }}
.check-wrap {{ display: inline-flex; align-items: center; gap: 8px; cursor: pointer; }}
.finding-id {{ font-family: var(--mono); font-size: 0.8rem; color: var(--muted); }}
.finding-title {{ margin: 0; font-size: 1rem; }}
.cat-pill {{
  margin-left: auto;
  font-size: 0.76rem;
  padding: 2px 8px;
  border-radius: 999px;
  border: 1px solid var(--border);
  color: var(--muted);
  background: var(--surface);
}}
.finding-meta {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin: 8px 0; }}
.finding-detail {{ margin: 8px 0; font-size: 0.92rem; }}
.sub-block {{ margin-top: 10px; }}
.sub-label {{ font-size: 0.76rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.04em; color: var(--muted); margin-bottom: 4px; }}
.sub-block p {{ margin: 0; font-size: 0.88rem; }}
pre {{
  margin: 0;
  padding: 10px 12px;
  border-radius: 8px;
  background: var(--surface);
  border: 1px solid var(--border);
  overflow-x: auto;
}}
pre code {{ border: none; padding: 0; background: transparent; display: block; }}
.critic-note {{
  margin-top: 10px;
  padding: 8px 10px;
  border-radius: 8px;
  background: var(--surface);
  border-left: 3px solid var(--ok);
  font-size: 0.84rem;
  color: var(--muted);
}}
.badge {{
  display: inline-block;
  font-size: 0.75rem;
  font-weight: 700;
  padding: 2px 8px;
  border-radius: 999px;
}}
.sev-p0 {{ background: var(--p0-bg); color: var(--p0); }}
.sev-p1 {{ background: var(--p1-bg); color: var(--p1); }}
.sev-p2 {{ background: var(--p2-bg); color: var(--p2); }}
.sev-p3 {{ background: var(--p3-bg); color: var(--p3); }}
.empty-state {{ text-align: center; padding: 28px; color: var(--muted); border: 1px dashed var(--border); border-radius: 12px; }}
.two-col {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 18px; }}
.bullet-list {{ margin: 8px 0 0; padding-left: 18px; font-size: 0.88rem; color: var(--muted); }}
.bullet-list li {{ margin-bottom: 6px; }}
@media print {{
  .hero-actions, .flow-tools, .filter-bar {{ display: none !important; }}
  .page {{ max-width: 100%; padding: 0; }}
  .hero, .panel, .risk-focus {{ box-shadow: none; break-inside: avoid; }}
}}
</style>
</head>
<body>
<main class="page">
  <header class="hero">
    <div class="hero-top">
      <div>
        <h1>{_esc(report["title"])}</h1>
        <span class="verdict {verdict_cls}">{_esc(verdict_label)}</span>
      </div>
      <div class="hero-actions">
        <button type="button" class="btn" id="theme-toggle">Dark Mode</button>
      </div>
    </div>
    <p class="summary">{_esc(report["summary"])}</p>
    <div class="chip-row">{"".join(meta_chips)}</div>
  </header>

  <aside class="risk-focus" aria-label="Risk Focus">
    <h2>Risk Focus</h2>
    <ul class="rf-list">{"".join(risk_focus_items)}</ul>
  </aside>

  <section class="panel" id="flowchart-section">
    <div class="panel-head">
      <div>
        <h2>{_esc(report["flowchart"]["title"])}</h2>
        <div class="muted">{_esc(report["flowchart"]["subtitle"])}</div>
      </div>
      <div class="chip-row flow-tools">
        <button type="button" class="btn" id="zoom-in">Zoom +</button>
        <button type="button" class="btn" id="zoom-out">Zoom -</button>
        <button type="button" class="btn" id="zoom-fit">Reset View</button>
        <button type="button" class="btn" id="trace-toggle">Trace Flow</button>
        <button type="button" class="btn" id="clear-selection">Clear Focus</button>
      </div>
    </div>
    <div class="flow-layout">
      <div class="flow-stage" id="flow-stage">{svg_markup}</div>
      <div class="flow-inspector" id="flow-inspector">
        <h3>Node Inspector</h3>
        <p class="muted">Click a node in the diagram to highlight its upstream/downstream path and view its change summary, files, and related findings.</p>
      </div>
    </div>
    <div class="legend">
      <span class="legend-item"><span class="swatch sw-unchanged"></span>Unchanged</span>
      <span class="legend-item"><span class="swatch sw-modified"></span>Modified</span>
      <span class="legend-item"><span class="swatch sw-added"></span>Added</span>
      <span class="legend-item"><span class="swatch sw-removed"></span>Removed</span>
      <span class="legend-item"><span class="swatch sw-risk"></span>Risk Hotspot</span>
      <span class="legend-item"><span class="swatch sw-external"></span>External</span>
    </div>
  </section>

  {change_groups_section}

  <section class="panel" id="findings-section">
    <div class="panel-head">
      <h2>Findings ({len(findings)})</h2>
      <span class="muted" id="progress-label">0 / {len(findings)} reviewed</span>
    </div>
    <div class="filter-bar">
      <button type="button" class="btn sev-filter active" data-sev="ALL">All ({len(findings)})</button>
      <button type="button" class="btn sev-filter" data-sev="P0">P0 ({counts["P0"]})</button>
      <button type="button" class="btn sev-filter" data-sev="P1">P1 ({counts["P1"]})</button>
      <button type="button" class="btn sev-filter" data-sev="P2">P2 ({counts["P2"]})</button>
      <button type="button" class="btn sev-filter" data-sev="P3">P3 ({counts["P3"]})</button>
      <label class="muted" style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;">
        <input type="checkbox" id="hide-reviewed" /> Hide reviewed
      </label>
      <input type="search" id="finding-search" class="search-input" placeholder="Filter by file, title, keyword…" />
    </div>
    <div class="finding-list" id="finding-list">{"".join(finding_cards)}</div>
  </section>

  {verification_section}
</main>

<script type="application/json" id="review-data">{embedded_data}</script>
<script>
(() => {{
  const data = JSON.parse(document.getElementById("review-data").textContent);
  const nodeById = new Map(data.nodes.map((n) => [n.id, n]));
  const findingById = new Map(data.findings.map((f) => [f.id, f]));
  const storageKey = "review-code-html:" + data.reportKey;

  // Theme toggle
  const htmlEl = document.documentElement;
  const themeBtn = document.getElementById("theme-toggle");
  const savedTheme = localStorage.getItem("review-code-html:theme");
  if (savedTheme === "dark" || savedTheme === "light") {{
    htmlEl.setAttribute("data-theme", savedTheme);
  }}
  const syncThemeLabel = () => {{
    themeBtn.textContent = htmlEl.getAttribute("data-theme") === "dark" ? "Light Mode" : "Dark Mode";
  }};
  syncThemeLabel();
  themeBtn.addEventListener("click", () => {{
    const next = htmlEl.getAttribute("data-theme") === "dark" ? "light" : "dark";
    htmlEl.setAttribute("data-theme", next);
    localStorage.setItem("review-code-html:theme", next);
    syncThemeLabel();
  }});

  // Pan & zoom for SVG flowchart
  const svg = document.getElementById("flowchart-svg");
  const viewport = document.getElementById("fc-viewport");
  const stage = document.getElementById("flow-stage");
  let scale = 1, tx = 0, ty = 0, dragging = false, startX = 0, startY = 0;
  const applyTransform = () => {{
    viewport.setAttribute("transform", `translate(${{tx}} ${{ty}}) scale(${{scale}})`);
  }};
  document.getElementById("zoom-in").addEventListener("click", () => {{ scale = Math.min(2.4, +(scale * 1.18).toFixed(2)); applyTransform(); }});
  document.getElementById("zoom-out").addEventListener("click", () => {{ scale = Math.max(0.55, +(scale / 1.18).toFixed(2)); applyTransform(); }});
  document.getElementById("zoom-fit").addEventListener("click", () => {{ scale = 1; tx = 0; ty = 0; applyTransform(); }});
  stage.addEventListener("mousedown", (e) => {{
    if (e.target.closest(".fc-node")) return;
    dragging = true; startX = e.clientX - tx; startY = e.clientY - ty;
  }});
  window.addEventListener("mousemove", (e) => {{
    if (!dragging) return;
    tx = e.clientX - startX; ty = e.clientY - startY; applyTransform();
  }});
  window.addEventListener("mouseup", () => {{ dragging = false; }});

  // Trace toggle
  const traceBtn = document.getElementById("trace-toggle");
  traceBtn.addEventListener("click", () => {{
    const on = svg.classList.toggle("trace-active");
    traceBtn.classList.toggle("active", on);
  }});

  // Graph adjacency for upstream/downstream highlight
  const outAdj = new Map();
  const inAdj = new Map();
  data.nodes.forEach((n) => {{ outAdj.set(n.id, []); inAdj.set(n.id, []); }});
  data.edges.forEach((e) => {{
    if (outAdj.has(e.from)) outAdj.get(e.from).push(e.to);
    if (inAdj.has(e.to)) inAdj.get(e.to).push(e.from);
  }});
  const collectReachable = (start, adj) => {{
    const seen = new Set([start]);
    const queue = [start];
    while (queue.length) {{
      const cur = queue.shift();
      for (const nxt of adj.get(cur) || []) {{
        if (!seen.has(nxt)) {{ seen.add(nxt); queue.push(nxt); }}
      }}
    }}
    return seen;
  }};

  const inspector = document.getElementById("flow-inspector");
  const allNodeEls = Array.from(svg.querySelectorAll(".fc-node"));
  const allEdgeEls = Array.from(svg.querySelectorAll(".fc-edge"));
  let selectedNodeId = null;

  const escDom = (s) => {{
    const el = document.createElement("span");
    el.textContent = s == null ? "" : String(s);
    return el.innerHTML;
  }};

  const clearSelection = () => {{
    selectedNodeId = null;
    allNodeEls.forEach((el) => {{ el.classList.remove("selected", "dimmed"); }});
    allEdgeEls.forEach((el) => {{ el.classList.remove("dimmed"); }});
    inspector.innerHTML = '<h3>Node Inspector</h3><p class="muted">Click a node in the diagram to highlight its upstream/downstream path and view its change summary, files, and related findings.</p>';
  }};

  const selectNode = (nodeId) => {{
    const node = nodeById.get(nodeId);
    if (!node) return;
    selectedNodeId = nodeId;
    const up = collectReachable(nodeId, inAdj);
    const down = collectReachable(nodeId, outAdj);
    const activeSet = new Set([...up, ...down]);
    allNodeEls.forEach((el) => {{
      const id = el.getAttribute("data-node-id");
      el.classList.toggle("selected", id === nodeId);
      el.classList.toggle("dimmed", !activeSet.has(id));
    }});
    allEdgeEls.forEach((el) => {{
      const a = el.getAttribute("data-from");
      const b = el.getAttribute("data-to");
      const onPath = (up.has(a) && up.has(b)) || (down.has(a) && down.has(b));
      el.classList.toggle("dimmed", !onPath);
    }});

    const filesHtml = node.files.length
      ? `<div class="pill-row">${{node.files.map((f) => `<code>${{escDom(f)}}</code>`).join("")}}</div>`
      : '<span class="muted">No specific files attached.</span>';
    const findingsHtml = node.finding_ids.length
      ? node.finding_ids.map((fid) => {{
          const f = findingById.get(fid);
          const label = f ? `${{f.severity}} · ${{f.id}}: ${{f.title}}` : fid;
          return `<button type="button" class="link-btn jump-finding" data-finding-id="${{escDom(fid)}}" style="text-align:left;width:100%;">${{escDom(label)}}</button>`;
        }}).join("")
      : '<span class="muted">No findings linked to this node.</span>';

    inspector.innerHTML = `
      <div>
        <h3>${{escDom(node.label)}}</h3>
        <div class="muted">${{escDom(node.status.toUpperCase())}}${{node.subtitle ? " · " + escDom(node.subtitle) : ""}}</div>
      </div>
      <div>${{escDom(node.summary || "No additional change summary.")}}</div>
      <div><div class="sub-label">Files</div>${{filesHtml}}</div>
      <div style="display:flex;flex-direction:column;gap:6px;"><div class="sub-label">Related Findings</div>${{findingsHtml}}</div>
    `;
  }};

  allNodeEls.forEach((el) => {{
    const id = el.getAttribute("data-node-id");
    el.addEventListener("click", () => selectNode(id));
    el.addEventListener("keydown", (e) => {{
      if (e.key === "Enter" || e.key === " ") {{ e.preventDefault(); selectNode(id); }}
    }});
  }});
  document.getElementById("clear-selection").addEventListener("click", clearSelection);

  // Jump handlers (delegated so inspector buttons also work)
  const flashFinding = (fid) => {{
    const card = document.getElementById("finding-" + fid);
    if (!card) return;
    // Reset filters if hidden
    if (card.style.display === "none") {{
      activeSev = "ALL";
      document.querySelectorAll(".sev-filter").forEach((b) => b.classList.toggle("active", b.dataset.sev === "ALL"));
      searchInput.value = "";
      hideReviewed.checked = false;
      applyFilters();
    }}
    card.scrollIntoView({{ behavior: "smooth", block: "center" }});
    card.classList.remove("flash");
    void card.offsetWidth;
    card.classList.add("flash");
    setTimeout(() => card.classList.remove("flash"), 1800);
  }};

  document.addEventListener("click", (e) => {{
    const jf = e.target.closest(".jump-finding");
    if (jf) {{ flashFinding(jf.getAttribute("data-finding-id")); return; }}
    const jn = e.target.closest(".jump-node");
    if (jn) {{
      const nid = jn.getAttribute("data-node-id");
      selectNode(nid);
      document.getElementById("flowchart-section").scrollIntoView({{ behavior: "smooth", block: "start" }});
    }}
  }});

  // Findings filtering & checklist persistence
  let activeSev = "ALL";
  const cards = Array.from(document.querySelectorAll(".finding-card"));
  const searchInput = document.getElementById("finding-search");
  const hideReviewed = document.getElementById("hide-reviewed");
  const progressLabel = document.getElementById("progress-label");

  const loadReviewed = () => {{
    try {{ return new Set(JSON.parse(localStorage.getItem(storageKey) || "[]")); }}
    catch {{ return new Set(); }}
  }};
  const reviewed = loadReviewed();

  const updateProgress = () => {{
    progressLabel.textContent = `${{reviewed.size}} / ${{cards.length}} reviewed`;
  }};
  const applyFilters = () => {{
    const q = searchInput.value.trim().toLowerCase();
    cards.forEach((card) => {{
      const fid = card.dataset.findingId;
      const sevMatch = activeSev === "ALL" || card.dataset.severity === activeSev;
      const qMatch = !q || (card.dataset.search || "").includes(q);
      const revMatch = !hideReviewed.checked || !reviewed.has(fid);
      card.style.display = (sevMatch && qMatch && revMatch) ? "" : "none";
    }});
  }};

  document.querySelectorAll(".finding-check").forEach((cb) => {{
    const fid = cb.dataset.findingId;
    const card = cb.closest(".finding-card");
    if (reviewed.has(fid)) {{
      cb.checked = true;
      card.classList.add("reviewed");
    }}
    cb.addEventListener("change", () => {{
      if (cb.checked) {{ reviewed.add(fid); card.classList.add("reviewed"); }}
      else {{ reviewed.delete(fid); card.classList.remove("reviewed"); }}
      localStorage.setItem(storageKey, JSON.stringify(Array.from(reviewed)));
      updateProgress();
      applyFilters();
    }});
  }});
  document.querySelectorAll(".sev-filter").forEach((btn) => {{
    btn.addEventListener("click", () => {{
      activeSev = btn.dataset.sev;
      document.querySelectorAll(".sev-filter").forEach((b) => b.classList.toggle("active", b === btn));
      applyFilters();
    }});
  }});
  searchInput.addEventListener("input", applyFilters);
  hideReviewed.addEventListener("change", applyFilters);
  updateProgress();
}})();
</script>
</body>
</html>
"""


def write_atomic_text(destination: Path, content: str) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp_fd, temp_name = tempfile.mkstemp(
        prefix=".review-report-", suffix=".html.tmp", dir=destination.parent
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


def _run_git(repo: Path, args: list[str], *, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def parse_numstat(output: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in output.splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        added_raw, deleted_raw, path = parts
        binary = added_raw == "-" or deleted_raw == "-"
        rows.append(
            {
                "path": path,
                "insertions": None if binary else int(added_raw),
                "deletions": None if binary else int(deleted_raw),
                "binary": binary,
            }
        )
    return rows


def collect_git_summary(
    repo: Path,
    *,
    base: str | None = None,
    head: str = "HEAD",
    staged: bool = False,
    working_tree: bool = False,
) -> dict[str, Any]:
    """Collect read-only Git diff metadata for review scoping."""
    top = _run_git(repo, ["rev-parse", "--show-toplevel"])
    if top.returncode != 0:
        raise RuntimeError(f"not a git repository: {repo}")
    repo_root = Path(top.stdout.strip())

    branch = _run_git(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
    head_sha = _run_git(repo_root, ["rev-parse", "--short", head]).stdout.strip()

    if staged:
        diff_target = ["--cached"]
        range_label = "staged"
    elif working_tree:
        diff_target = [head]
        range_label = f"{head}..working-tree"
    elif base:
        diff_target = [f"{base}...{head}"]
        range_label = f"{base}...{head}"
    else:
        diff_target = [head]
        range_label = f"{head}..working-tree"

    numstat = _run_git(repo_root, ["diff", "--numstat", *diff_target])
    if numstat.returncode != 0:
        raise RuntimeError(numstat.stderr.strip() or "git diff --numstat failed")
    name_status = _run_git(repo_root, ["diff", "--name-status", *diff_target])
    status_by_path: dict[str, str] = {}
    for line in name_status.stdout.splitlines():
        fields = line.split("\t")
        if len(fields) >= 2:
            status_by_path[fields[-1]] = fields[0]

    files = parse_numstat(numstat.stdout)
    for item in files:
        item["status"] = status_by_path.get(item["path"], "M")

    insertions = sum(item["insertions"] or 0 for item in files)
    deletions = sum(item["deletions"] or 0 for item in files)

    return {
        "repo": repo_root.name,
        "branch": branch,
        "base": base or head,
        "head": head_sha or head,
        "range": range_label,
        "files_changed": len(files),
        "insertions": insertions,
        "deletions": deletions,
        "files": files,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only Git diff metadata collector and interactive Code Review HTML renderer."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    collect_cmd = sub.add_parser("collect", help="collect read-only Git diff metadata as JSON")
    collect_cmd.add_argument("--repo", type=Path, default=Path("."), help="path to Git repository")
    collect_cmd.add_argument("--base", help="base ref for range diff (e.g. origin/main)")
    collect_cmd.add_argument("--head", default="HEAD", help="head ref (default: HEAD)")
    collect_cmd.add_argument("--staged", action="store_true", help="inspect staged changes only")
    collect_cmd.add_argument(
        "--working-tree", action="store_true", help="inspect working tree diff against HEAD"
    )

    render_cmd = sub.add_parser("render", help="validate review JSON and render interactive HTML")
    render_cmd.add_argument("input_file", nargs="?", type=Path, help="path to review JSON payload")
    render_cmd.add_argument("--stdin", action="store_true", help="read review JSON payload from stdin")
    render_cmd.add_argument(
        "-o",
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_PATH,
        help=f"output HTML file path (default: {DEFAULT_OUTPUT_PATH})",
    )
    render_cmd.add_argument(
        "--validate-only",
        action="store_true",
        help="validate JSON payload and graph integrity without writing HTML",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "collect":
        if args.staged and args.working_tree:
            parser.error("--staged and --working-tree are mutually exclusive")
        try:
            summary = collect_git_summary(
                args.repo.expanduser().resolve(),
                base=args.base,
                head=args.head,
                staged=args.staged,
                working_tree=args.working_tree,
            )
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1
        print(json.dumps(summary, ensure_ascii=False, indent=2))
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
            if args.validate_only:
                report = validate_payload(payload)
                print(
                    f"[OK] Validated review payload: {len(report['flowchart']['nodes'])} nodes, "
                    f"{len(report['flowchart']['edges'])} edges, {len(report['findings'])} findings"
                )
                return 0
            html_output = render_html(payload)
            output_path = args.output.expanduser().resolve()
            write_atomic_text(output_path, html_output)
        except (OSError, UnicodeError, json.JSONDecodeError, ReportValidationError) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1
        print(f"[OK] Rendered HTML review report: {output_path}")
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
