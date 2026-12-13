"""A withdrawn baseline can still produce evidence through its physical Job."""
import time
import unittest

from gx_core.jobs.service import JobService
from gx_core.p0 import manifest, observation_equivalence, research_window, v6_goal, v6_jobs
from tests import test_phase17_equivalence as angles


class CancelledBaseline(unittest.TestCase):
    def exercise(self, *, shared):
        case = angles.Observable()
        self.addCleanup(case.doCleanups)
        case.start(old=angles.angle(), window=86400, solo=True)
        db, rid = case.db, case.run
        jobs = JobService(db)
        v6_jobs.advance(db, rid)
        deadline = time.monotonic() + 8
        while not case.gate.with_suffix(".started").exists():
            if time.monotonic() >= deadline:
                self.fail("The original worker did not reach its publication barrier")
            time.sleep(.025)
        job = case.state("B")["job_id"]
        self.assertEqual(jobs.status(job)["status"], "RUNNING")

        if shared:
            source = case.assets.put(run_id=rid, content='{"repeat":true}', kind="observation",
                                     media_type="application/json", put_by="test", origin="INGEST")
            v6_goal.record_observation(db, rid, source.artifact_ref, source="second-analysis")
            self.assertIsNotNone(v6_goal.ensure_task(db, rid))
            case.bind()
            second = case.add("B2", "sample@1", None)
            second["inputs"][0]["role"] = "signal"
            second["parameters"] = {"win": 86400}
            case.decide(second)
            v6_jobs.advance(db, rid)
            subscriber = case.state("B2")
            self.assertEqual((subscriber["status"], subscriber["job_id"]), ("RUNNING", job))

        case.reconsider()
        candidate, _ = case.replacement(withdraw=False)
        case.decide(dict(op="cancel_node", node=case.ids["B"], reason="Replace the estimator"), candidate)
        self.assertEqual(case.state("B")["status"], "CANCEL_REQUESTED")
        if shared:
            # Release only B. Its surviving subscriber keeps the worker running.
            case.settle("B", "C")
            self.assertEqual(case.state("B")["status"], "CANCELLED")
            self.assertEqual(case.settlement("B")["observed_job_status"], "RUNNING")
            self.assertEqual(case.state("B2")["status"], "RUNNING")
        else:
            # Schedule C before the cancellation poll. The real worker wins the
            # race with B's next poll, without simulating a terminal Job receipt.
            def run_candidate():
                node = v6_jobs._node(db, rid, case.ids["C"])
                return v6_jobs._run_node(db, node, jobs, research_window.for_run(db, rid))
            self.assertEqual(run_candidate(), "dispatched")
            self.assertEqual(jobs.wait(case.state("C")["job_id"], 10)["status"], "SUCCEEDED")
            self.assertEqual(run_candidate(), "settled")
            self.assertEqual(case.state("B")["status"], "CANCEL_REQUESTED")

        self.assertEqual(jobs.status(job)["status"], "RUNNING")
        prior = case.settlement("C")
        self.assertEqual(prior["observation_equivalence"]["status"], "confirmed")
        self.assertEqual(case.assets.read_json(prior["result_ref"])["window_s"], 3600)
        cursor = db.execute("SELECT max(event_id) FROM events WHERE run_id=?", (rid,)).fetchone()[0]
        then = observation_equivalence.current_equivalence(db, rid, case.ids["C"])
        self.assertEqual(then["current_status"], "confirmed")
        case.gate.touch()
        self.assertEqual(jobs.wait(job, 10)["status"], "SUCCEEDED")
        transition, = db.execute("SELECT event_id FROM events WHERE run_id=? AND kind='job.transition' "
                                 "AND subject_id=? AND new_state='SUCCEEDED'", (rid, job)).fetchone()
        self.assertGreater(transition, cursor)
        # Neither B's final cancellation poll nor B2's node settlement has happened yet.
        now = observation_equivalence.current_equivalence(db, rid, case.ids["C"])
        self.assertEqual(now["current_status"], "baseline_refuted")
        case.settle("B2" if shared else "B")
        withdrawn = case.state("B")
        self.assertEqual((withdrawn["status"], withdrawn["job_id"]), ("CANCELLED", job))
        self.assertEqual(case.settlement("B")["observed_job_status"], "RUNNING" if shared else "SUCCEEDED")
        if shared:
            self.assertEqual(case.state("B2")["status"], "REUSED")
            self.assertEqual(case.state("B2")["job_id"], job)
        completion = manifest.read_manifest(db, job)["completion"]
        self.assertEqual(completion["status"], "SUCCEEDED")
        output, = completion["outputs"]
        self.assertEqual(case.assets.read_json(output["artifact_ref"])["window_s"], 86400)
        self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 2)

        for at, expected in ((cursor, then), (transition - 1, then), (transition, now), (None, now)):
            self.assertEqual(observation_equivalence.current_equivalence(db, rid, case.ids["C"], cursor=at), expected)
        for relation in (then, now):
            self.assertEqual((relation["node_id"], relation["equivalent_to"]), (case.ids["C"], case.ids["B"]))
            self.assertEqual(relation["settled_status"], "confirmed")
            self.assertIs(relation["candidate_self_valid"], True)
        self.assertIsNone(then["reason"])
        self.assertEqual(now["reason"], "observation_scope_conflict")
        self.assertEqual(case.settlement("C"), prior)
        self.assertEqual(case.state("C")["status"], "SUCCEEDED")

    def test_physical_success_before_cancellation_poll(self):
        self.exercise(shared=False)

    def test_early_withdrawal_while_subscriber_still_runs(self):
        self.exercise(shared=True)
