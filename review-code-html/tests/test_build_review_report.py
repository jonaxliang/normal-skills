import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "scripts" / "build_review_report.py"
SPEC = importlib.util.spec_from_file_location("build_review_report", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


def sample_payload() -> dict:
    return {
        "title": "PR #12: Harden redirect allowlist",
        "verdict": "approve_with_comments",
        "summary": "Adds short-link resolution and SSR fallback with strict host allowlists.",
        "metadata": {
            "repo": "normal-skills",
            "branch": "feat/short-links",
            "base": "master",
            "head": "abc1234",
            "files_changed": 2,
            "insertions": 90,
            "deletions": 10,
        },
        "risk_focus": [
            {
                "title": "Validate redirect hops against host allowlist",
                "detail": "Ensure short links cannot bounce to external hosts.",
                "severity": "P1",
                "finding_id": "F-1",
            }
        ],
        "flowchart": {
            "title": "Request Resolution Pipeline",
            "nodes": [
                {
                    "id": "entry",
                    "label": "CLI Entry",
                    "subtitle": "main()",
                    "status": "modified",
                    "stage": 0,
                    "summary": "Parses positional inputs and --stdin.",
                    "files": ["scripts/app.py"],
                    "finding_ids": [],
                },
                {
                    "id": "resolver",
                    "label": "Short-link Resolver",
                    "subtitle": "resolve_post_url()",
                    "status": "risk",
                    "stage": 1,
                    "summary": "Upgrades http short links and follows redirects.",
                    "files": ["scripts/app.py"],
                    "finding_ids": ["F-1"],
                },
                {
                    "id": "storage",
                    "label": "Atomic Writer",
                    "subtitle": "os.replace()",
                    "status": "unchanged",
                    "stage": 2,
                    "summary": "Persists verified files atomically.",
                    "files": ["scripts/app.py"],
                    "finding_ids": [],
                },
            ],
            "edges": [
                {"from": "entry", "to": "resolver", "label": "short url", "kind": "changed"},
                {"from": "resolver", "to": "storage", "label": "verified", "kind": "normal"},
            ],
        },
        "change_groups": [
            {
                "title": "Short-link handling",
                "summary": "Extracts URLs from share text and resolves redirects.",
                "files": ["scripts/app.py", "tests/test_app.py"],
                "node_ids": ["entry", "resolver"],
            }
        ],
        "findings": [
            {
                "id": "F-1",
                "severity": "P1",
                "category": "Security",
                "title": "Limit redirect depth on short-link resolution",
                "file": "scripts/app.py",
                "line": 84,
                "detail": "Bound redirect hops explicitly when resolving untrusted short links.",
                "evidence": "A chained short link could trigger multiple upstream hops.",
                "code_snippet": "open_url(normalized, allowed_hosts=ALLOWED_HOSTS)",
                "suggestion": "Cap redirect count in the redirect handler.",
                "critic_note": "Confirmed ValidatingRedirectHandler checks hostnames but inherits default hop count.",
                "node_ids": ["resolver"],
            }
        ],
        "verified_safe": ["Atomic writes use mkstemp + fsync + os.replace."],
        "limitations": ["No live network calls were run against third-party hosts."],
    }


class ValidationTests(unittest.TestCase):
    def test_validates_complete_payload_and_syncs_bidirectional_links(self):
        payload = sample_payload()
        payload["findings"][0]["node_ids"] = []  # only linked from node.finding_ids
        normalized = MODULE.validate_payload(payload)
        self.assertEqual(normalized["findings"][0]["node_ids"], ["resolver"])
        self.assertEqual(normalized["flowchart"]["nodes"][1]["finding_ids"], ["F-1"])

    def test_rejects_dangling_edge_reference(self):
        payload = sample_payload()
        payload["flowchart"]["edges"].append({"from": "resolver", "to": "missing", "kind": "normal"})
        with self.assertRaisesRegex(MODULE.ReportValidationError, "unknown node"):
            MODULE.validate_payload(payload)

    def test_rejects_unknown_finding_reference_in_node_and_risk_focus(self):
        payload = sample_payload()
        payload["flowchart"]["nodes"][0]["finding_ids"] = ["F-999"]
        with self.assertRaisesRegex(MODULE.ReportValidationError, "unknown finding"):
            MODULE.validate_payload(payload)

        payload2 = sample_payload()
        payload2["risk_focus"][0]["finding_id"] = "F-999"
        with self.assertRaisesRegex(MODULE.ReportValidationError, "unknown finding"):
            MODULE.validate_payload(payload2)

    def test_rejects_invalid_verdict_and_severity(self):
        payload = sample_payload()
        payload["verdict"] = "ship_it"
        with self.assertRaisesRegex(MODULE.ReportValidationError, "verdict"):
            MODULE.validate_payload(payload)

        payload2 = sample_payload()
        payload2["findings"][0]["severity"] = "CRITICAL"
        with self.assertRaisesRegex(MODULE.ReportValidationError, "severity"):
            MODULE.validate_payload(payload2)

    def test_allows_clean_approve_with_empty_findings(self):
        payload = sample_payload()
        payload["verdict"] = "approve"
        payload["findings"] = []
        payload["risk_focus"] = []
        for node in payload["flowchart"]["nodes"]:
            node["finding_ids"] = []
            if node["status"] == "risk":
                node["status"] = "modified"
        html_out = MODULE.render_html(payload)
        self.assertIn("Approve", html_out)
        self.assertIn("No confirmed issues found", html_out)


class LayoutAndRenderingTests(unittest.TestCase):
    def test_auto_layout_handles_cycles_and_back_edges_deterministically(self):
        nodes = [
            {"id": "a", "label": "Start", "subtitle": "", "status": "unchanged", "stage": None, "summary": "", "files": [], "finding_ids": []},
            {"id": "b", "label": "Worker", "subtitle": "", "status": "modified", "stage": None, "summary": "", "files": [], "finding_ids": []},
            {"id": "c", "label": "Retry", "subtitle": "", "status": "risk", "stage": None, "summary": "", "files": [], "finding_ids": []},
        ]
        edges = [
            {"from": "a", "to": "b", "label": "dispatch", "kind": "changed"},
            {"from": "b", "to": "c", "label": "fail", "kind": "risk"},
            {"from": "c", "to": "b", "label": "retry", "kind": "async"},
        ]
        layout = MODULE.compute_flowchart_layout(nodes, edges)
        self.assertEqual(set(layout["positions"]), {"a", "b", "c"})
        self.assertEqual(len(layout["edges"]), 3)
        self.assertGreater(layout["positions"]["b"]["x"], layout["positions"]["a"]["x"])
        self.assertGreater(layout["positions"]["c"]["x"], layout["positions"]["b"]["x"])

    def test_skip_column_same_row_edge_arcs_above_intermediate_node(self):
        nodes = [
            {"id": "a", "label": "A", "subtitle": "", "status": "modified", "stage": 0, "summary": "", "files": [], "finding_ids": []},
            {"id": "b", "label": "B", "subtitle": "", "status": "risk", "stage": 1, "summary": "", "files": [], "finding_ids": []},
            {"id": "c", "label": "C", "subtitle": "", "status": "unchanged", "stage": 2, "summary": "", "files": [], "finding_ids": []},
        ]
        edges = [
            {"from": "a", "to": "b", "label": "step1", "kind": "changed"},
            {"from": "b", "to": "c", "label": "step2", "kind": "normal"},
            {"from": "a", "to": "c", "label": "bypass", "kind": "normal"},
        ]
        layout = MODULE.compute_flowchart_layout(nodes, edges)
        bypass_edge = layout["edges"][2]
        self.assertLess(bypass_edge["ly"], layout["positions"]["b"]["y"])

    def test_renders_self_contained_html_without_external_cdn_and_escapes_xss(self):
        payload = sample_payload()
        xss = '</script><img src=x onerror="alert(1)">'
        payload["title"] = f"Review {xss}"
        payload["findings"][0]["code_snippet"] = f"const x = '{xss}';"
        payload["flowchart"]["nodes"][0]["label"] = f"Entry {xss}"

        html_out = MODULE.render_html(payload)
        self.assertNotIn("https://cdn", html_out.lower())
        self.assertNotIn("unpkg.com", html_out.lower())
        self.assertNotIn('<img src=x onerror="alert(1)">', html_out)
        self.assertIn("&lt;/script&gt;&lt;img src=x onerror=&quot;alert(1)&quot;&gt;", html_out)
        # Embedded JSON must escape angle brackets so </script> cannot break out
        json_block = html_out.split('<script type="application/json" id="review-data">', 1)[1].split(
            "</script>", 1
        )[0]
        self.assertNotIn("</script>", json_block.lower())
        parsed = json.loads(json_block)
        self.assertEqual(parsed["nodes"][0]["label"], f"Entry {xss}")

    def test_rendered_html_includes_key_interactive_sections(self):
        html_out = MODULE.render_html(sample_payload())
        for marker in (
            'class="risk-focus"',
            'id="flowchart-svg"',
            'id="flow-inspector"',
            'id="trace-toggle"',
            'id="finding-F-1"',
            'id="theme-toggle"',
            "Critic Verification:",
            "Verified Safe / Dismissed False Positives",
        ):
            self.assertIn(marker, html_out)


class GitCollectAndCliTests(unittest.TestCase):
    def test_collect_git_summary_on_real_temp_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            env = {
                "GIT_AUTHOR_NAME": "Test User",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test User",
                "GIT_COMMITTER_EMAIL": "test@example.com",
                "PATH": subprocess.os.environ.get("PATH", ""),
            }
            subprocess.run(["git", "init", "-q"], cwd=repo, env=env, check=True)
            (repo / "app.py").write_text("print('v1')\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=repo, env=env, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, env=env, check=True)

            # Modify working tree and stage a new file
            (repo / "app.py").write_text("print('v1')\nprint('v2')\n", encoding="utf-8")
            (repo / "helper.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "helper.py"], cwd=repo, env=env, check=True)

            staged_summary = MODULE.collect_git_summary(repo, staged=True)
            self.assertEqual(staged_summary["files_changed"], 1)
            self.assertEqual(staged_summary["files"][0]["path"], "helper.py")
            self.assertEqual(staged_summary["insertions"], 1)

            wt_summary = MODULE.collect_git_summary(repo, working_tree=True)
            self.assertEqual(wt_summary["files_changed"], 2)
            self.assertEqual(wt_summary["insertions"], 2)

    def test_cli_render_from_stdin_and_validate_only(self):
        raw_json = json.dumps(sample_payload(), ensure_ascii=False)
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "nested" / "report.html"
            with mock.patch.object(MODULE.sys, "stdin", io.StringIO(raw_json)):
                code_val = MODULE.main(["render", "--stdin", "--validate-only"])
            self.assertEqual(code_val, 0)
            self.assertFalse(out_file.exists())

            with mock.patch.object(MODULE.sys, "stdin", io.StringIO(raw_json)):
                code_ren = MODULE.main(["render", "--stdin", "-o", str(out_file)])
            self.assertEqual(code_ren, 0)
            self.assertTrue(out_file.is_file())
            self.assertIn("PR #12: Harden redirect allowlist", out_file.read_text(encoding="utf-8"))

    def test_cli_help_and_missing_input_exit_codes(self):
        help_res = subprocess.run(
            [sys.executable, str(SCRIPT), "--help"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        self.assertEqual(help_res.returncode, 0, msg=help_res.stderr)
        self.assertIn("collect", help_res.stdout)
        self.assertIn("render", help_res.stdout)

        missing_res = subprocess.run(
            [sys.executable, str(SCRIPT), "render"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        self.assertEqual(missing_res.returncode, 2)


class PackageContractTests(unittest.TestCase):
    def test_skill_contract_and_references(self):
        skill_text = (ROOT / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("name: review-code-html", skill_text)
        self.assertIn("(references/review-rubric.md)", skill_text)
        self.assertIn("(references/report-schema.md)", skill_text)
        self.assertTrue((ROOT / "references" / "review-rubric.md").is_file())
        self.assertTrue((ROOT / "references" / "report-schema.md").is_file())

    def test_openai_metadata_mentions_explicit_skill_name(self):
        meta = (ROOT / "agents" / "openai.yaml").read_text(encoding="utf-8")
        self.assertIn("$review-code-html", meta)


if __name__ == "__main__":
    unittest.main()
