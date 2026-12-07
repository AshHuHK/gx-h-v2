"""Replay a real closing decision before and after the host sealed its Run."""
import json
import tempfile
import unittest
from pathlib import Path

from hypothesis import given, settings, strategies as st

from gx_core.p0 import conversation_science, research_report
from gx_core.persistence import store
from gx_core.web import research
from tests import test_unified_assessment_receipts as scoped
from tests.record_metric_render_archive import record
from tests.test_metric_render_receipts import read_only


class DecisionCursorBoundary(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.archive = record(cls.root / "study")
        cls.state = Path(cls.archive["state"])
        cls.rid = cls.archive["run_id"]

    def test_only_adopted_decision_is_available_before_seal(self):
        with read_only(self.state / "gx.db") as db:
            close = research_report.completed_close(db, self.rid)
            self.assertEqual((close["committed_event"], close["closed_event"]), (103, 104))
            for cursor, status in ((103, "CLOSING"), (104, "CLOSED")):
                destination = self.root / str(cursor)
                destination.mkdir()
                (destination / "artifacts").symlink_to(self.state / "artifacts", target_is_directory=True)
                query = {"decision_ref": [self.archive["decision"]], "before_event": [str(cursor)]}
                project, = db.execute("SELECT project_ref FROM runs WHERE run_id=?", (self.rid,)).fetchone()
                basis = research.basis(self.state, project, self.rid, query)
                files = research_report.export(db, self.rid, destination, {}, as_of_seq=cursor)
                doc = json.loads(Path(files["result"]).read_bytes())
                self.assertEqual((doc["goal_status"], basis["goal_status"]), (status, status))
                final = doc["final_decision"]
                enacted, = basis["lead_decisions"]
                self.assertEqual(final["rendered"], enacted["rendered"])
                self.assertEqual(final["used_endpoints"], enacted["used_readings"])
                self.assertEqual([e["reading"]["metric_id"] for e in enacted["used_readings"]], ["coverage"])
                if cursor == 103:
                    self.assertIsNone(research_report.completed_close(db, self.rid, as_of_seq=cursor))
                    self.assertIsNone(doc["formal_report"])
                    self.assertNotIn("closure", doc)
                    self.assertFalse((destination / "research").exists())
                    self.assertIn("CLOSING", Path(files["decision"]).read_text())
                    self.assertEqual(list(destination.rglob("REPORT.md")), [])
                else:
                    self.assertEqual(doc["closure"]["closed_event"], cursor)
                    self.assertEqual(Path(files["report"]).name, "REPORT.md")

    @settings(max_examples=24, deadline=None, derandomize=True)
    @given(st.integers(min_value=88, max_value=111))
    def test_cutoff_matches_observed_goal_transitions(self, cursor):
        with read_only(self.state / "gx.db") as db:
            row = db.execute("""SELECT new_state FROM events WHERE run_id=? AND subject_kind='run'
                AND new_state IN ('CLOSING','CLOSED') AND event_id<=? ORDER BY event_id DESC LIMIT 1""",
                             (self.rid, cursor)).fetchone()
            status = row[0] if row else "OPEN"
            result = conversation_science.project(db, self.rid, before_event=cursor)
            self.assertEqual(result["goal_status"], status)
            sealed = research_report.completed_close(db, self.rid, as_of_seq=cursor)
            self.assertEqual(bool(sealed), status == "CLOSED")
            self.assertTrue(all(d["event_id"] <= cursor for d in result["lead_decisions"]))

    def test_unused_formal_rows_do_not_enter_decision_basis(self):
        case = scoped.UnifiedAssessmentReceipts()
        self.addCleanup(case.doCleanups)
        claims = {"frozen_closure_geometry": scoped.claimed_range([0.128, 0.138])}
        _, doc, _ = case.study(claims, [("AG", "AG", 1.33)], {})
        self.assertIn("MET", {row["status"] for row in doc["evidence_table"]["rows"]})
        db, _, _, _ = case.artifacts
        decision = doc["final_decision"]["decision_ref"]
        receipt = json.loads(db.execute("SELECT receipt_json FROM v6_decisions WHERE decision_ref=?",
                                        (decision,)).fetchone()[0])
        used = receipt.get("endpoint_use", {}).get("used_metric_refs", [])
        self.assertEqual(used, [])
        project, = db.execute("SELECT project_ref FROM runs WHERE run_id=?", (case.run,)).fetchone()
        basis = research.basis(store.data_root(db), project, case.run, {"decision_ref": [decision]})
        enacted, = basis["lead_decisions"]
        self.assertEqual(enacted["used_readings"], used)
        self.assertEqual(enacted["rendered"], doc["final_decision"]["rendered"])


if __name__ == "__main__":
    unittest.main()
