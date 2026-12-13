"""A late job verdict must settle both forms of reuse in the ordinary Driver."""
from contextlib import closing
import os
import sqlite3
import time
import unittest
from unittest.mock import patch

from gx_core.domain import ids
from gx_core.jobs.service import JobService
from gx_core.p0 import consumption_gate, driver, v6_jobs
from tests import test_phase17_equivalence as angles


class ReuseDriver(unittest.TestCase):
    def exercise(self, *, subscribe):
        case = angles.Observable()
        self.addCleanup(case.doCleanups)
        case.start(solo=True)
        db, rid = case.db, case.run
        if subscribe:
            v6_jobs.advance(db, rid)  # The instrument waits at its publication barrier.
        else:
            case.gate.touch()
            case.settle("B")
        job = case.state("B")["job_id"]
        self.assertIsNotNone(job)
        case.reconsider()
        repeat = case.add("B2", "sample@1", None)
        repeat["inputs"][0]["role"] = "signal"
        case.decide(repeat)
        if subscribe:
            v6_jobs.advance(db, rid)
            self.assertEqual(case.state("B2")["job_id"], job)
            case.gate.touch()
            self.assertEqual(JobService(db).wait(job, 15)["status"], "SUCCEEDED")

        finish = v6_jobs._finish
        arrivals = []

        def late_receipt(conn, node, status, **kwargs):
            if status == "REUSED" and not arrivals:
                self.assertEqual(node["node_id"], case.ids["B2"])
                self.assertFalse(conn.in_transaction)
                receipt = {"overall_scientific_verdict": "CONTRADICTED"}
                with closing(sqlite3.connect(case.tmp / "gx.db")) as writer, writer:
                    writer.execute("BEGIN IMMEDIATE")
                    consumption_gate.record_receipt_and_eligibility(
                        writer, run_id=rid, job_id=job, capability="sample@1",
                        receipt_artifact_ref=None, receipt_sha256=ids.sha256_of_obj(receipt),
                        receipt_doc=receipt, published_by_name={})
                arrivals.append(node["status"])
            return finish(conn, node, status, **kwargs)

        # No direct calls to advance or wake once the conflicting receipt lands.
        with (patch.dict(os.environ, {driver.OFFLINE: "1"}),
              patch.object(v6_jobs, "_finish", late_receipt),
              closing(driver.Driver(db, case.tmp, rid)) as worker,
              closing(worker.passes(time.monotonic() + 15)) as passes):
            next(passes)
            for _ in range(3):
                next(passes)
                if case.state("B2")["status"] in v6_jobs.NODE_TERMINAL:
                    break

        self.assertEqual(arrivals, ["RUNNING" if subscribe else "PENDING"])
        self.assertEqual(case.state("B2")["status"], "BLOCKED")
        self.assertIsNone(case.state("B2")["result_ref"])
        self.assertEqual(case.settlement("B2")["dependency"]["source_job_id"], job)
        self.assertEqual(case.state("B")["status"], "SUCCEEDED")
        self.assertEqual(list(map(tuple, db.execute("SELECT job_id,status FROM jobs"))), [(job, "SUCCEEDED")])

    def test_completed_result_rechecked_by_driver(self):
        self.exercise(subscribe=False)

    def test_subscribed_result_rechecked_by_driver(self):
        self.exercise(subscribe=True)
