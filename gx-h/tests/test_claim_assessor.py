"""Claim rows state the version of the evaluator that assessed them.

A row assessed when its job settles, or assessed again in memory for a settlement that recorded none, carries the
present evaluator's version. A row recorded before claim rows stated one is read as recorded: no version is
invented for it.
"""
import unittest
from unittest.mock import patch

from gx_core.p0 import design_charter, v62_outputs
from tests import test_recorded_claim_assessments as recorded


class ClaimAssessor(unittest.TestCase):
    fixture = recorded.RecordedClaimAssessments
    setUp, start, measure, sealed = fixture.setUp, fixture.start, fixture.measure, fixture.sealed

    def rows(self, job):
        """The job's claim rows as every reader of a run's settlements gets them."""
        cursor, = self.db.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (self.run,)).fetchone()
        return [row for settlement in design_charter.settlement_view(self.db, self.run, cursor, job_ids=[job])
                for row in settlement.get("required_claim_assessments", ())]

    def test_rows_assessed_when_the_job_settles_state_the_evaluator_version(self):
        self.start()
        job = self.measure()["job_id"]
        self.assertEqual(v62_outputs.CLAIM_ASSESSOR, "gx.required_claim_assessment/1")
        sealed = self.sealed(job)["required_claim_assessments"]
        self.assertEqual([(r["status"], r["assessor"]) for r in sealed], [("MET", v62_outputs.CLAIM_ASSESSOR)])
        self.assertEqual(self.rows(job), sealed)

    def test_rows_assessed_where_they_are_read_state_the_present_evaluator(self):
        self.start()
        with patch.object(v62_outputs, "assess_required_claims", side_effect=RuntimeError("cannot be assessed")):
            job = self.measure()["job_id"]
        self.assertNotIn("required_claim_assessments", self.sealed(job) or {})
        self.assertEqual([(r["status"], r["assessor"]) for r in self.rows(job)], [("MET", v62_outputs.CLAIM_ASSESSOR)])

    def test_rows_recorded_before_rows_stated_their_evaluator_are_read_as_recorded(self):
        self.start()
        assess = v62_outputs.assess_required_claims

        def unversioned(*args, **named):
            """The evaluator as it recorded rows before they stated its version."""
            return [{key: value for key, value in row.items() if key != "assessor"} for row in assess(*args, **named)]
        with patch.object(v62_outputs, "assess_required_claims", side_effect=unversioned):
            job = self.measure()["job_id"]
        sealed = self.sealed(job)["required_claim_assessments"]
        self.assertEqual([r["status"] for r in sealed], ["MET"])
        self.assertTrue(all("assessor" not in r and r["claim_binding_id"] for r in sealed))
        self.assertEqual(self.rows(job), sealed)


if __name__ == "__main__":
    unittest.main()
