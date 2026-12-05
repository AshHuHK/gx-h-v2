"""Physical and ledger effects of failed supplement writes and report validation."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from gx_core.p0 import intent, report_view, research_report, v6_goal
from gx_core.persistence import store
from tests import test_publication_custody as custody
from tests.test_report_export_publication import close_notice, files_at


class SupplementAtomicity(custody.ProductionStudy):
    def snapshot(self):
        tables = ("sources", "source_segments", "artifacts", "events", "p0_human_inputs", "p0_intent_main")
        ledger = {table: list(self.conn.execute(f"SELECT * FROM {table} ORDER BY rowid")) for table in tables}
        return ledger, files_at(self.assets.root)

    def test_direct_supplement_failure_restores_ledger_and_original_files(self):
        before = self.snapshot()
        with patch.object(v6_goal, "record_observation", side_effect=ValueError("measurement interrupted")):
            with self.assertRaisesRegex(ValueError, "measurement interrupted"):
                v6_goal.supplement(self.conn, self.rid, self.sid)
        self.assertEqual(before, self.snapshot())

    def test_outer_intent_rollback_removes_generated_source_file(self):
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "outer rollback"):
            with store.transaction(self.conn):
                receipt = intent._apply_local(self.conn, self.rid, "review-supplement",
                    {"kind": "supplement", "text": "An updated timetable."})
                generated = self.assets.describe(receipt["artifact_ref"])
                self.assertTrue(self.assets.resolve_path(generated["namespace"], generated["rel_path"]).is_file())
                raise ValueError("outer rollback")
        self.assertEqual(before, self.snapshot())


class VerifiedReportPublication(unittest.TestCase):
    def test_custom_report_name_and_failed_revision_leaves_directory_tree_intact(self):
        study, work = close_notice(self, "Transit schedule reviewed.", "Weekend services start in June.")
        files = research_report.export(study.conn, study.run_id, work, {})
        result, markdown = Path(files["result"]), Path(files["report"])
        custom = work / "renamed"
        custom.mkdir()
        document, page = custom / "data.json", custom / "custom.md"
        document.write_bytes(result.read_bytes())
        page.write_bytes(markdown.read_bytes())
        report_view.verify_export(report_view.ReportView.from_document(json.loads(document.read_bytes())), document, page)

        old_files = files_at(markdown.parent)
        old_dirs = {p.relative_to(markdown.parent) for p in markdown.parent.rglob("*") if p.is_dir()}
        with patch.object(report_view, "verify_export", side_effect=ValueError("revision rejected")):
            with self.assertRaisesRegex(ValueError, "revision rejected"):
                research_report.export(study.conn, study.run_id, work, {"revision": 2})
        self.assertEqual(old_files, files_at(markdown.parent))
        self.assertEqual(old_dirs, {p.relative_to(markdown.parent) for p in markdown.parent.rglob("*") if p.is_dir()})
