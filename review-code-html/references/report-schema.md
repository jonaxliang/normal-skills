# Review Report JSON Schema

Pass a UTF-8 JSON object matching this schema to `scripts/build_review_report.py render --stdin -o <output.html>`.

## Top-level structure

```json
{
  "title": "PR #42: Harden XHS short-link resolution",
  "verdict": "approve_with_comments",
  "summary": "One concise paragraph summarizing intent, blast radius, and overall quality.",
  "metadata": {
    "repo": "normal-skills",
    "branch": "feat/xhs-short-links",
    "base": "origin/master",
    "head": "a1b2c3d",
    "files_changed": 3,
    "insertions": 142,
    "deletions": 12
  },
  "risk_focus": [
    {
      "title": "Redirect allowlist must reject non-XHS hosts",
      "detail": "Short links can redirect across hosts; verify ValidatingRedirectHandler covers every hop.",
      "severity": "P1",
      "finding_id": "F-1"
    }
  ],
  "flowchart": {
    "title": "Input Parsing & Download Flow",
    "subtitle": "Click any node to inspect files, change summary, and linked findings.",
    "nodes": [
      {
        "id": "input",
        "label": "CLI / Stdin Input",
        "subtitle": "extract_urls()",
        "status": "modified",
        "stage": 0,
        "summary": "Now accepts full share text via positional args or --stdin and strips CJK punctuation.",
        "files": ["download-xhs-images/scripts/download_xhs_images.py"],
        "finding_ids": []
      },
      {
        "id": "redirect",
        "label": "Short-link Resolver",
        "subtitle": "resolve_post_url()",
        "status": "risk",
        "stage": 1,
        "summary": "Upgrades http://xhslink.com to HTTPS and resolves redirects within host allowlist.",
        "files": ["download-xhs-images/scripts/download_xhs_images.py"],
        "finding_ids": ["F-1"]
      }
    ],
    "edges": [
      {
        "from": "input",
        "to": "redirect",
        "label": "xhslink URL",
        "kind": "changed"
      }
    ]
  },
  "change_groups": [
    {
      "title": "Short-link and share-text ingestion",
      "summary": "Extracts URLs from pasted mobile share messages and resolves xhslink redirects safely.",
      "files": [
        "download-xhs-images/scripts/download_xhs_images.py",
        "download-xhs-images/tests/test_downloader.py"
      ],
      "node_ids": ["input", "redirect"]
    }
  ],
  "findings": [
    {
      "id": "F-1",
      "severity": "P1",
      "category": "Security",
      "title": "Example finding title",
      "file": "download-xhs-images/scripts/download_xhs_images.py",
      "line": 250,
      "detail": "Clear explanation of what is wrong and why it matters.",
      "evidence": "Concrete input/call trace showing how the issue triggers.",
      "code_snippet": "with open_url(normalized, allowed_hosts=...) as response:",
      "suggestion": "Specific minimal fix.",
      "critic_note": "Verified against callers and redirect handler; not mitigated upstream.",
      "node_ids": ["redirect"]
    }
  ],
  "verified_safe": [
    "Atomic JPEG replacement still fsyncs temp files before os.replace."
  ],
  "limitations": [
    "Live network requests to external hosts were not executed during static review."
  ]
}
```

## Field rules & graph integrity

- `verdict`: one of `approve`, `approve_with_comments`, `request_changes`, `needs_discussion`.
- `findings[].severity` and `risk_focus[].severity`: one of `P0`, `P1`, `P2`, `P3`.
- `flowchart.nodes`: non-empty list; unique `id`s.
  - `status`: `unchanged`, `modified`, `added`, `removed`, `risk`, `external`.
  - `stage` (optional non-negative integer): controls left-to-right column placement; omit to let the renderer compute topological layers automatically.
- `flowchart.edges`: every `from` and `to` must match an existing node `id`.
  - `kind`: `normal`, `changed`, `risk`, `async`.
- Cross-links (`node.finding_ids`, `finding.node_ids`, `risk_focus.finding_id`, `change_groups.node_ids`) are validated strictly by the renderer; broken references fail validation.

## Flowchart modeling guidelines

- Aim for **5–12 meaningful nodes** representing execution stages or architectural components (not one node per file).
- Always include at least one unchanged upstream entry or downstream consumer when helpful so reviewers see the blast radius in context.
- Mark nodes with confirmed P0/P1 findings as `status: "risk"` and attach `finding_ids` so clicking the node jumps straight to the relevant findings.
