import json
import unittest
from pathlib import Path
import sys
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "docs"))
from validate_documentation import validate  # noqa: E402
from tools.docs.build_documentation_indexes import build_reports
from tools.docs.documentation_v2 import link_findings, portable_link_audit  # noqa: E402


class DocumentationLinksTests(unittest.TestCase):
    def test_internal_links_are_valid(self):
        self.assertEqual(validate(ROOT), [])

    def test_external_report_stages_are_indexed_without_local_links(self):
        inventory = ROOT / "docs/research/historical-corpus-inventory.json"
        files = json.loads(inventory.read_bytes())["files"]
        stages = {row["path"].split("/")[2] for row in files if row["path"].startswith("ml/reports/")}
        self.assertIn("v0_3_9", stages)
        for ml in (True, False):
            index = build_reports(ROOT, ml)
            self.assertIn("historical-corpus-inventory.json", index)
            for stage in stages:
                self.assertIn(f"`{stage.replace('_', '.')}`", index)
            self.assertNotIn("v0_3_9/attack_class_metrics.json", index)

    def test_missing_link_is_rejected(self):
        with TemporaryDirectory(prefix="filin-doc-link-") as directory:
            root = Path(directory)
            fixture = root / "fixture.md"
            fixture.write_text("[тест](definitely_missing_documentation_target.md)\n", encoding="utf-8")
            broken, anchors, escapes = link_findings(fixture, root)
            self.assertIn("definitely_missing_documentation_target.md", broken)
            self.assertEqual(anchors, [])
            self.assertEqual(escapes, [])

    def test_existing_but_untracked_local_target_is_rejected(self):
        with TemporaryDirectory(prefix="filin-doc-portable-link-") as directory:
            root = Path(directory)
            fixture = root / "fixture.md"
            local = root / "ignored-report.md"
            fixture.write_text("[локальный отчёт](ignored-report.md)\n", encoding="utf-8")
            local.write_text("# Локальный отчёт\n", encoding="utf-8")
            rows = portable_link_audit(fixture, root, tracked_targets={"fixture.md"})
            self.assertEqual(rows[0]["kind"], "local_only")
