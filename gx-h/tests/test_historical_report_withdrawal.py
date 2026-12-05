"""A pinned historical research report only receives a source review when its source is withdrawn."""
import json
from pathlib import Path
import tempfile
import unittest

from acceptance.v622 import test_close as fixture
from gx_core.p0 import research_report, v621_policy
from tests.scripted_read_transport import ConfirmedCloseStudy


class HistoricalReportWithdrawal(unittest.TestCase):
    statement = "The bus now stops at Bay Street."

    def open_notice(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = directory / "notice.txt"
        path.write_text(self.statement)
        study = self.enterContext(ConfirmedCloseStudy(directory / "run", spec_updates={
            "historical_replay": True, "evidence_policy": "gx.evidence/6.2.2",
            "research_effort": "deep", "research_modules": ["scholarly_investigation@1"],
            "plugins": ["org.gx.scholarly-sources@1.0.0"], "capabilities": [],
            "input_files": [{"path": str(path), "role": "source"}]}))
        self.assertEqual(v621_policy.pinned(study.conn, study.run_id), "gx.evidence/6.2.2")
        ref, = study.materials
        read = study.call(study.lead, "gx_read_source", {"source_ref": ref, "segment_id": "p1"}, "read")
        self.assertEqual(read["text"], self.statement)
        return study, ref, directory

    def close(self, study, ref):
        decision = fixture.close_decision([ref])
        decision["ops"][0]["reason"] = self.statement
        closed = study.call(study.lead, "gx_decide_revision", {"decision": decision}, "close")
        self.assertEqual(closed["outcome"], "adopted")
        study.advance()

    def export(self, study, directory):
        paths = research_report.export(study.conn, study.run_id, directory, {})
        base = Path(paths["result"]).parent
        result = json.loads((base / "result.json").read_bytes())
        self.assertEqual(result["goal_status"], "CLOSED")
        return base, result["final_decision"], (base / "REPORT.md").read_text()

    def test_pinned_622_retains_native_export_until_source_status_changes(self):
        for historical_snapshot in (True, False):
            with self.subTest(historical_snapshot=historical_snapshot):
                study, ref, directory = self.open_notice()
                self.close(study, ref)
                if not historical_snapshot:
                    study.conn.execute("""UPDATE events SET payload_json=json_remove(payload_json,'$.retracted_source_refs')
                        WHERE kind='v6.run.closed' AND run_id=?""", (study.run_id,))
                base, native, page = self.export(study, directory)
                self.assertIn(self.statement, page.split("## ", 1)[0])
                self.assertNotIn("source_retraction_review", native)
                self.assertEqual(native["rendered"]["reason"], self.statement)
                typed = json.loads((base / "result.json").read_bytes())["report_view"]
                self.assertEqual(typed["rule_version"], "gx.evidence/6.2.2")
                self.assertEqual(typed["claims"], [])
                archived = {p: p.read_bytes() for p in base.iterdir() if p.is_file()}
                study.conn.execute("UPDATE sources SET retraction_status='RETRACTED' WHERE blob_artifact_ref=?", (ref,))
                review_path, decision, page = self.export(study, directory)
                review, = decision["source_retraction_review"]
                self.assertEqual((review["at_close"], review["current"]),
                                 ("NOT_RETRACTED" if historical_snapshot else "UNKNOWN", "RETRACTED"))
                self.assertNotEqual(review_path, base)
                self.assertEqual(archived, {p: p.read_bytes() for p in archived})
                front = page.split("## ", 1)[0]
                self.assertIn(ref, front)
                self.assertNotIn(self.statement, front)
                if not historical_snapshot:
                    self.assertIn("status at close cannot be determined", front.lower())

    def test_pinned_622_preclose_withdrawal_excludes_the_cited_claim(self):
        study, ref, directory = self.open_notice()
        study.conn.execute("UPDATE sources SET retraction_status='RETRACTED' WHERE blob_artifact_ref=?", (ref,))
        self.close(study, ref)
        _, decision, page = self.export(study, directory)
        review, = decision["source_retraction_review"]
        self.assertEqual((review["at_close"], review["current"], review["eligible"]),
                         ("RETRACTED", "RETRACTED", False))
        self.assertNotIn("qualitative_findings", decision)
        front, _, analysis = page.partition("## Analysis")
        self.assertNotIn(self.statement, front)
        self.assertIn(self.statement, analysis)
