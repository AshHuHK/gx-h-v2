"""Provider backoff, parked GPU work and terminal lifecycle through Roots.dispatch."""
from contextlib import closing, suppress
import json
import time
import unittest
from unittest.mock import patch

from gx_core.capabilities import storage
from gx_core.domain import clock
from gx_core.errors import HoldActive
from gx_core.jobs import executor
from gx_core.jobs.service import JobService
from gx_core.p0 import waits
from gx_core.p0.driver import Driver
from tests import test_v21_activity, test_v6_jobs


class ContinuationTransport(unittest.TestCase):
    def owner(self, kind):
        events = test_v21_activity.ActiveRoot()
        self.addCleanup(events.doCleanups)
        events.setUp()
        owner = events.f
        owner.roots.token_budget = 5
        if kind:
            value = {"resume_thread_id": owner.thread, "resume_pool_id": "oauth",
                     "module_instance_id": "module-fixture", "guidance_id": "guidance-fixture"}
            owner.db.execute("UPDATE tasks SET input_json=json_set(input_json,?,json(?)) WHERE task_id=?",
                             ("$." + kind, json.dumps(value), owner.task))
        return events, owner

    def end(self, events, turn, message):
        owner = events.f
        observed = next(item for item in owner.peer.turns if item["id"] == turn)
        events.emit("rawResponse/completed", threadId=owner.thread, turnId=turn,
                    responseId=f"response-{turn}", usage={"totalTokens": 2})
        tokens = 2 * len(owner.peer.turns)
        events.emit("thread/tokenUsage/updated", threadId=owner.thread, turnId=turn,
                    tokenUsage={"total": {"totalTokens": tokens}, "last": {"totalTokens": 2}})
        observed.update(status="failed", error={"message": message})
        events.emit("turn/completed", threadId=owner.thread, turn=observed)

    def disconnect(self, events, turn):
        self.end(events, turn, "stream disconnected before completion: Transport error: network error")

    def test_retry_after_provider_backoff_resumes_current_attempt_once(self):
        for kind in ("lead_continuation", "module_continuation", "guidance_continuation", None):
            with self.subTest(kind=kind):
                events, owner = self.owner(kind)
                turn = events.start()
                self.disconnect(events, turn)
                self.assertEqual(waits.worker_turn(owner.db, owner.binding["root_key"]), (turn, True))
                self.assertEqual(owner.db.execute("SELECT count(*) FROM science_settlements").fetchone()[0], 0)
                blocked_until, = owner.db.execute("SELECT blocked_until FROM p0_provider_limits").fetchone()
                backoff = blocked_until - clock.now().timestamp()
                self.assertTrue(0 < backoff < events.duration)
                owner.reopen()
                owner.roots.token_budget = 5
                with suppress(HoldActive):
                    owner.roots.dispatch(owner.task)
                self.assertEqual(len(owner.peer.sent), 1)
                clock.advance(backoff + 1)
                with closing(Driver(owner.db, owner.directory, owner.run)) as driver:
                    driver.offline = False
                    driver._native = owner.roots
                    with patch.object(owner.roots, "poll", return_value=False), closing(
                        driver.passes(time.monotonic() + 10, shared=True)
                    ) as cycle:
                        next(cycle)
                        next(cycle)
                self.assertEqual(len(owner.peer.sent), 2)
                resumed = owner.roots.dispatch(owner.task)
                self.assertNotEqual(resumed["turn_id"], turn)
                self.assertEqual(resumed["lease_id"], owner.binding["lease_id"])
                self.assertEqual(owner.roots.dispatch(owner.task)["turn_id"], resumed["turn_id"])
                self.assertEqual(len(owner.peer.sent), 2)
                owner.assert_owned()
                # An unrelated genuine failure after the retry still reaches the existing lifecycle.
                self.end(events, resumed["turn_id"], "invalid model configuration")
                receipt, = owner.db.execute("SELECT kind FROM science_settlements").fetchall()
                self.assertEqual(receipt[0], "infrastructure_failure")

    def test_parked_gpu_job_survives_provider_disconnect_and_wakes_once(self):
        events, owner = self.owner("module_continuation")
        turn = events.start()
        owner.job()
        owner.db.execute("UPDATE jobs SET resources_json=? WHERE job_id=?",
                         (json.dumps({"gpu": {"memory_mib": 1024}}), "external-1"))
        self.disconnect(events, turn)
        owner.reopen()
        owner.roots.token_budget = 5
        clock.advance(61)
        with patch.object(executor, "launch", side_effect=AssertionError("duplicate execution")) as launch:
            for _ in range(2):
                self.assertIsNone(owner.roots.dispatch(owner.task)["turn_id"])
            self.assertEqual(tuple(owner.db.execute(
                "SELECT job_id,status,json_extract(resources_json,'$.gpu.memory_mib') FROM jobs").fetchone()),
                ("external-1", "RUNNING", 1024))
            owner.finish_job()
            owner.roots.dispatch(owner.task)
            owner.assert_wake_once()
            self.assertEqual(launch.call_count, 0)
            self.assertEqual(JobService(owner.db).status("external-1")["status"], "SUCCEEDED")

    def test_real_failing_runner_settles_once_after_reconnect(self):
        flow = test_v6_jobs.DynamicJobs()
        self.addCleanup(flow.doCleanups)
        flow.setUp()
        assets = storage.artifact_service(flow.conn)
        invalid = assets.read_json(flow.art)
        invalid["candidates"][0]["x"] = "unusable numeric input"
        flow.art = assets.publish_bytes(namespace=f"{flow.run_id}/test", rel_path="invalid.json",
                                        kind="job_input", run_id=flow.run_id, data=json.dumps(invalid),
                                        media_type="application/json").artifact_ref
        flow.new("failed-computation")
        with patch.object(executor, "launch", wraps=executor.launch) as launch:
            failed = flow.settle("failed-computation")
            self.assertEqual(failed["status"], "FAILED")
            job_id = failed["job_id"]
            jobs = JobService(flow.conn)
            self.assertEqual(jobs.status(job_id)["status"], "FAILED")
            flow.conn.close()
            flow.connect()
            self.assertEqual(flow.settle("failed-computation")["job_id"], job_id)
            self.assertEqual(launch.call_count, 1)
            self.assertEqual(flow.conn.execute("SELECT count(*) FROM outbox WHERE idempotency_key=?",
                                               (f"job.terminal:{job_id}",)).fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
