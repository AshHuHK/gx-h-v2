"""A subscription and a later request must agree about the same physical result."""
from contextlib import closing
import sqlite3
import unittest
from unittest.mock import patch

from gx_core.domain import ids
from gx_core.jobs.service import JobService
from gx_core.p0 import consumption_gate, v6_goal, v6_jobs
from tests import test_phase17_equivalence as angles


class SharedResult(unittest.TestCase):
    def setUp(self):
        self.case = case = angles.Observable()
        self.addCleanup(case.doCleanups)
        case.start(solo=True)
        self.advance()
        self.job = case.state("B")["job_id"]
        # The worker cannot publish until both subscriptions have been accepted.
        case.reconsider()
        case.decide(self.repeat("B2"), self.repeat("B3"))
        self.advance()
        for name in ("B2", "B3"):
            row = case.state(name)
            self.assertEqual((row["status"], row["job_id"]), ("RUNNING", self.job))

    def complete(self):
        case = self.case
        case.gate.touch()
        self.assertEqual(JobService(case.db).wait(self.job, 15)["status"], "SUCCEEDED")

    def advance(self):
        v6_jobs.advance(self.case.db, self.case.run)

    def repeat(self, name):
        op = self.case.add(name, "sample@1", None)
        op["inputs"][0]["role"] = "signal"
        return op

    def contradict(self):
        case = self.case
        self.assertFalse(case.db.in_transaction)
        receipt = {"overall_scientific_verdict": "CONTRADICTED"}
        with closing(sqlite3.connect(case.tmp / "gx.db")) as writer:
            writer.execute("BEGIN IMMEDIATE")
            consumption_gate.record_receipt_and_eligibility(
                writer, run_id=case.run, job_id=self.job, capability="sample@1",
                receipt_artifact_ref=None, receipt_sha256=ids.sha256_of_obj(receipt),
                receipt_doc=receipt, published_by_name={})
            writer.commit()

    def assert_outcomes(self, statuses):
        case = self.case
        owner = case.state("B")
        self.assertEqual((owner["status"], owner["job_id"]), ("SUCCEEDED", self.job))
        self.assertIsNotNone(owner["result_ref"])
        self.assertEqual(case.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)
        self.assertEqual(JobService(case.db).status(self.job)["status"], "SUCCEEDED")
        self.assertEqual({name: case.state(name)["status"] for name in statuses}, statuses)
        for name, status in statuses.items():
            receipt = case.settlement(name)  # exactly one terminal event
            if name in ("B2", "B3"):
                self.assertEqual((receipt["job_id"], receipt["reused_from"]), (self.job, case.ids["B"]))
                self.assertEqual(receipt["observed_job_status"], "SUCCEEDED")
            if status == "REUSED":
                self.assertEqual(receipt["result_ref"], owner["result_ref"])
            elif status == "BLOCKED":
                self.assertIsNone(case.state(name)["result_ref"])
                dependency = receipt["dependency"]
                self.assertEqual(dependency["source_job_id"], self.job)
                self.assertEqual(dependency["eligibility_status"], "INELIGIBLE_CONTRADICTED")

    def decide_again(self, op):
        case = self.case
        observation = case.assets.put(run_id=case.run, content='{"repeat":true}', kind="observation",
                                      media_type="application/json", put_by="test", origin="INGEST")
        v6_goal.record_observation(case.db, case.run, observation.artifact_ref, source="repeat")
        self.assertIsNotNone(v6_goal.ensure_task(case.db, case.run))
        case.bind()
        case.decide(op)

    def compare_later_request(self, expected):
        self.advance()
        self.decide_again(self.repeat("B4"))
        self.advance()
        self.assert_outcomes(dict.fromkeys(("B2", "B3", "B4"), expected))

    def test_subscribers_and_later_request_share_one_success(self):
        self.complete()
        self.compare_later_request("REUSED")

    def test_subscribers_and_later_request_reject_one_contradicted_job(self):
        self.complete()
        self.contradict()
        self.compare_later_request("BLOCKED")

    def test_contradiction_while_second_subscriber_is_committing(self):
        self.complete()
        case = self.case
        finish = v6_jobs._finish
        injected = False

        def interrupt(conn, node, status, **kwargs):
            nonlocal injected
            if node["node_id"] == case.ids["B3"] and status == "REUSED" and not injected:
                self.contradict()
                injected = True
            return finish(conn, node, status, **kwargs)

        with patch.object(v6_jobs, "_finish", interrupt):
            self.advance()
        self.assertTrue(injected)
        self.advance()
        self.assert_outcomes({"B2": "REUSED", "B3": "BLOCKED"})

    def test_one_subscriber_cancelled_before_contradiction_settles(self):
        case = self.case
        self.decide_again(dict(op="cancel_node", node=case.ids["B2"], reason="Withdraw duplicate analysis"))
        self.assertEqual(case.state("B2")["status"], "CANCEL_REQUESTED")
        self.complete()
        self.contradict()
        self.advance()
        self.assert_outcomes({"B2": "CANCELLED", "B3": "BLOCKED"})

    def test_empty_input_of_one_subscriber_does_not_park_it_or_stop_the_other(self):
        self.complete()
        check = consumption_gate.check_cache_reuse_consumable

        def empty_once(*args, **kwargs):
            nonlocal empty
            if empty:
                empty = False
                raise consumption_gate.UpstreamEmptySkip("No eligible input", details={"reason": "upstream_zero_eligible"})
            return check(*args, **kwargs)

        empty = True
        with patch.object(consumption_gate, "check_cache_reuse_consumable", empty_once):
            self.advance()
        self.assert_outcomes({"B2": "SKIPPED_UPSTREAM_EMPTY", "B3": "REUSED"})
