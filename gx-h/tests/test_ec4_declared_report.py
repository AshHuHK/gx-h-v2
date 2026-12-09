"""EC4 coverage is recognised by the report an artifact declares, not by the name of the job that published it."""
import json
import tempfile
import unittest
from pathlib import Path

from gx_core.p0 import evidence_audit_closeout as audit
from gx_core.persistence import store
from tests.test_phase1_commit1c import _open_temp_db, _publish_file, _seed_job_for_settle, _seed_run


class DeclaredDevelopabilityReport(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.conn, self.assets = _open_temp_db(self.work)
        self.addCleanup(self.conn.close)
        self.run_id = "gxr_ec4_declared"
        _seed_run(self.conn, self.run_id)

    def settle(self, job, capability, report):
        """A job that publishes `report` as its json_report and then succeeds, in that order, as a settlement does."""
        _seed_job_for_settle(self.conn, self.assets, run_id=self.run_id, job_id=job, capability_id=capability,
                             capability_version="1", admission_inputs=[], outputs_contract=[],
                             staging_dir=self.work / job / "out", status="RUNNING")
        before = self.conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (self.run_id,)).fetchone()[0]
        published = None
        if report is not None:
            path = self.work / job / "developability-report.json"
            path.write_text(json.dumps(report), encoding="utf-8")
            published = _publish_file(self.conn, self.assets, run_id=self.run_id, namespace=f"{self.run_id}/jobs/{job}",
                                       rel_path="developability-report.json", src=path, kind="json_report", job_id=job)
        with store.transaction(self.conn, transaction_owner="TestEC4", operation="settle", run_id=self.run_id) as tx:
            tx.execute("UPDATE jobs SET status='SUCCEEDED' WHERE job_id=?", (job,))
            after = store.append_event(tx, run_id=self.run_id, kind="job.transition", actor="gx", subject_kind="job",
                                       subject_id=job, prev_state="RUNNING", new_state="SUCCEEDED", payload={})
        return before, after, published

    def coverage(self, cursor):
        return audit.build_evidence_table(self.conn, self.run_id, through_event=cursor)["ec4_independence"]

    def test_a_report_declaring_the_developability_schema_counts_whoever_published_it(self):
        before, after, report = self.settle("gxj_scoring", "interface-scoring-next", {
            "schema": "gx.eval_card_developability/2", "eval_card": "EC4", "passed": 1})
        self.assertEqual((self.coverage(before)["executed"], self.coverage(before)["artifact_refs"]), (False, []))
        self.assertEqual((self.coverage(after)["executed"], self.coverage(after)["artifact_refs"]),
                         (True, [report["artifact_ref"]]))
        self.assertEqual(self.coverage(after)["status"], "ASSESSED")

    def test_a_job_under_the_ec4_name_without_that_report_does_not_count(self):
        for job, report in (("gxj_named_only", None), ("gxj_named_other", {"schema": "gx.other_report/1", "passed": 1})):
            _, after, _ = self.settle(job, "eval-macrocycle-interface-developability", report)
            self.assertEqual((self.coverage(after)["executed"], self.coverage(after)["artifact_refs"]), (False, []), job)
            self.assertFalse(audit.build_evidence_table(self.conn, self.run_id)["ec4_independence"]["executed"], job)


if __name__ == "__main__":
    unittest.main()
