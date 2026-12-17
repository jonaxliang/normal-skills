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
SCRIPT = ROOT / "scripts" / "build_trip_plan.py"
SPEC = importlib.util.spec_from_file_location("build_trip_plan", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


def sample_plan() -> dict:
    return {
        "title": "Autumn Coastal Loop (3D2N)",
        "destination": "Izu Peninsula, Japan",
        "summary": "A relaxed clockwise coastal loop avoiding backtracking.",
        "currency": "JPY",
        "travelers": "2 adults",
        "pace": "relaxed",
        "transport_mode": "self-drive",
        "updated_at": "2026-10-01",
        "days": [
            {
                "day": 1,
                "date": "2026-10-10",
                "title": "Arrival & East Coast",
                "base_city": "Atami",
                "lodging": "Seaside Ryokan",
                "drive_hours": 2.0,
                "drive_km": 95,
                "plan_b": "Visit MOA Museum of Art indoors if raining.",
                "notes": ["Confirm ETC card at pickup."],
                "activities": [
                    {
                        "time": "10:00",
                        "slot": "morning",
                        "name": "Rental car pickup",
                        "location": "Odawara Station",
                        "status": "reserved",
                        "verification": "official",
                        "detail": "Check tires and zero-deductible coverage.",
                        "pitfall": "Allow 40 minutes for Saturday counter queue.",
                        "source_ids": ["SRC-01"],
                    }
                ],
            },
            {
                "day": 2,
                "date": "2026-10-11",
                "title": "Cape & Hot Springs",
                "base_city": "Shimoda",
                "lodging": "Harbor Inn",
                "drive_hours": 3.0,
                "drive_km": 130,
                "plan_b": "Explore Shimoda local shops and aquarium.",
                "notes": [],
                "activities": [
                    {
                        "time": "09:30",
                        "slot": "morning",
                        "name": "Coastal headland walk",
                        "location": "Cape Irozaki",
                        "status": "planned",
                        "verification": "community",
                        "detail": "Bring windproof shell.",
                        "pitfall": "Strong coastal gusts.",
                        "source_ids": ["SRC-02"],
                    }
                ],
            },
        ],
        "bookings": [
            {
                "category": "Transport",
                "title": "Compact AWD Rental (3 days)",
                "status": "reserved",
                "verification": "official",
                "paid_amount": 0,
                "due_later_amount": 30000,
                "estimated_amount": 0,
                "deadline": "Free cancel until 2026-10-08",
                "cancellation_policy": "Free 48h prior",
                "note": "Pay at pickup",
            },
            {
                "category": "Lodging",
                "title": "Seaside Ryokan (1 night)",
                "status": "confirmed",
                "verification": "official",
                "paid_amount": 42000,
                "due_later_amount": 0,
                "estimated_amount": 0,
                "deadline": "",
                "cancellation_policy": "Non-refundable",
                "note": "Half-board",
            },
            {
                "category": "Activities",
                "title": "Harbor Ferry Tickets",
                "status": "planned",
                "verification": "official",
                "paid_amount": 0,
                "due_later_amount": 0,
                "estimated_amount": 6000,
                "deadline": "Book 1 week prior",
                "cancellation_policy": "Weather refund",
                "note": "",
            },
            {
                "category": "Activities",
                "title": "Optional Sunset Ropeway",
                "status": "optional",
                "verification": "official",
                "paid_amount": 0,
                "due_later_amount": 0,
                "estimated_amount": 5000,
                "deadline": "",
                "cancellation_policy": "Walk-in",
                "note": "Clear weather only",
            },
        ],
        "checklists": {
            "Documents": ["Passport & IDP", "Offline maps"],
            "Packing": ["Windproof shell"],
        },
        "pitfalls": ["Avoid mountain driving after dark."],
        "shopping_and_gear": ["Pick up dried tea snacks at Odawara."],
        "open_questions": ["Confirm Day 2 dinner reservation window."],
        "sources": [
            {
                "id": "SRC-01",
                "kind": "official",
                "title": "Rental Branch Terms",
                "url": "https://example.com/rental",
                "checked_at": "2026-10-01",
                "note": "Zero deductible",
            },
            {
                "id": "SRC-02",
                "kind": "community",
                "title": "Coastal Wind Notes",
                "url": "https://example.com/tips",
                "checked_at": "2026-10-01",
                "note": "October gusts",
            },
        ],
    }


class ValidationAndAuditTests(unittest.TestCase):
    def test_validates_plan_and_computes_locked_vs_projected_budget(self):
        plan = MODULE.validate_plan(sample_plan())
        budget = MODULE.summarize_budget(plan)
        self.assertEqual(budget["paid_total"], 42000.0)
        self.assertEqual(budget["due_later_total"], 30000.0)
        self.assertEqual(budget["locked_total"], 72000.0)
        self.assertEqual(budget["planned_estimate_total"], 6000.0)
        self.assertEqual(budget["projected_core_total"], 78000.0)
        self.assertEqual(budget["optional_estimate_total"], 5000.0)
        self.assertEqual(MODULE.audit_plan(plan), [])

    def test_rejects_invalid_date_and_unknown_source_ref(self):
        bad_date = sample_plan()
        bad_date["days"][0]["date"] = "2026/10/10"
        with self.assertRaisesRegex(MODULE.PlanValidationError, "YYYY-MM-DD"):
            MODULE.validate_plan(bad_date)

        bad_src = sample_plan()
        bad_src["days"][0]["activities"][0]["source_ids"] = ["SRC-99"]
        with self.assertRaisesRegex(MODULE.PlanValidationError, "unknown source"):
            MODULE.validate_plan(bad_src)

    def test_audit_flags_date_gaps_driving_fatigue_and_unverified_items(self):
        plan = sample_plan()
        plan["days"][0]["drive_hours"] = 4.0  # Day 1 >= 3.5h
        plan["days"][1]["date"] = "2026-10-13"  # 3-day gap
        plan["days"][1]["drive_hours"] = 6.0  # >= 5.5h
        plan["bookings"][2]["verification"] = "unverified"
        normalized = MODULE.validate_plan(plan)
        warnings = MODULE.audit_plan(normalized)
        categories = {w["category"] for w in warnings}
        self.assertEqual(categories, {"dates", "fatigue", "verification"})


class RenderingAndSecurityTests(unittest.TestCase):
    def test_renders_markdown_with_budget_itinerary_and_checklists(self):
        md = MODULE.render_markdown(sample_plan())
        for marker in (
            "# Autumn Coastal Loop (3D2N)",
            "JPY 72,000",
            "JPY 78,000",
            "### Day 1 (2026-10-10): Arrival & East Coast",
            "**Weather / Crowds Plan B:**",
            "- [ ] Passport & IDP",
            "## Verification Sources",
        ):
            self.assertIn(marker, md)

    def test_renders_offline_html_without_cdn_and_escapes_xss(self):
        plan = sample_plan()
        xss = '</script><img src=x onerror="alert(1)">'
        plan["title"] = f"Trip {xss}"
        plan["days"][0]["plan_b"] = f"Fallback {xss}"

        html_out = MODULE.render_html(plan)
        self.assertNotIn("https://cdn", html_out.lower())
        self.assertNotIn("unpkg.com", html_out.lower())
        self.assertNotIn('<img src=x onerror="alert(1)">', html_out)
        self.assertIn("&lt;/script&gt;&lt;img src=x onerror=&quot;alert(1)&quot;&gt;", html_out)
        json_block = html_out.split('<script type="application/json" id="trip-data">', 1)[1].split(
            "</script>", 1
        )[0]
        self.assertNotIn("</script>", json_block.lower())
        self.assertIn("planKey", json.loads(json_block))


class WorkspaceAndCliTests(unittest.TestCase):
    def test_init_workspace_creates_expected_scaffold_and_rejects_bad_slug(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            trip_dir = MODULE.init_trip_workspace(base, "2026-10-kyoto")
            self.assertTrue((base / "preferences.md").is_file())
            for sub in ("plan", "research", "raw", "reference"):
                self.assertTrue((trip_dir / sub).is_dir())
            self.assertTrue((trip_dir / "README.md").is_file())
            self.assertTrue((trip_dir / "raw" / "README.md").is_file())

            with self.assertRaises(ValueError):
                MODULE.init_trip_workspace(base, "../escape")

    def test_cli_render_both_and_validate_only(self):
        raw_json = json.dumps(sample_plan(), ensure_ascii=False)
        with tempfile.TemporaryDirectory() as tmp:
            html_out = Path(tmp) / "trip.html"
            md_out = Path(tmp) / "itinerary.md"

            with mock.patch.object(MODULE.sys, "stdin", io.StringIO(raw_json)):
                code_val = MODULE.main(["render", "--stdin", "--validate-only"])
            self.assertEqual(code_val, 0)
            self.assertFalse(html_out.exists())

            with mock.patch.object(MODULE.sys, "stdin", io.StringIO(raw_json)):
                code_both = MODULE.main(
                    [
                        "render",
                        "--stdin",
                        "--format",
                        "both",
                        "-o",
                        str(html_out),
                        "--markdown-output",
                        str(md_out),
                    ]
                )
            self.assertEqual(code_both, 0)
            self.assertTrue(html_out.is_file())
            self.assertTrue(md_out.is_file())
            self.assertIn("Autumn Coastal Loop", html_out.read_text(encoding="utf-8"))
            self.assertIn("Autumn Coastal Loop", md_out.read_text(encoding="utf-8"))

    def test_cli_help_and_missing_input_exit_codes(self):
        help_res = subprocess.run(
            [sys.executable, str(SCRIPT), "--help"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        self.assertEqual(help_res.returncode, 0, msg=help_res.stderr)
        self.assertIn("init", help_res.stdout)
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
        self.assertIn("name: plan-trip", skill_text)
        self.assertIn("(references/planning-playbook.md)", skill_text)
        self.assertIn("(references/itinerary-schema.md)", skill_text)
        self.assertTrue((ROOT / "references" / "planning-playbook.md").is_file())
        self.assertTrue((ROOT / "references" / "itinerary-schema.md").is_file())


if __name__ == "__main__":
    unittest.main()
