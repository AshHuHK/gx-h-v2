"""Phase 16 Batch 2 regression tests: decision-root cold transport recovery and dead-turn release."""
import json
import unittest
from unittest.mock import patch

from gx_core.errors import HoldActive
from gx_core.orchestration import run_mode
from gx_core.p0 import v6_branch_budget, v6_native
from gx_core.persistence import store
from tests import test_phase15_cold_goal


class DecisionRootColdTransportRecovery(unittest.TestCase):
    def _make_decision_root(self):
        cg = test_phase15_cold_goal.ColdGoal("test_orphan_pause_without_request_does_not_authorize_retry")
        self.addCleanup(cg.doCleanups)
        cg.setUp()
        f, r = cg.fixture, cg.roots
        r.mode = run_mode.GOAL
        f.db.execute(
            "UPDATE p0_roots SET tool_names_json=? WHERE thread_id=?",
            (json.dumps([v6_native.DECIDE]), f.thread),
        )
        f.db.commit()
        self.assertTrue(r.mode.decision_root(r._binding(f.thread)))
        return cg, f, r

    def test_decision_root_cold_interruption_recovers_without_goal_pause_receipt(self):
        """A decision root runs with features.goals=False and has no Codex Goal to pause;
        cold interruption must still be recognized as transport-protected and recover immediately."""
        cg, f, r = self._make_decision_root()
        cg.disconnect()

        row = r._binding(f.thread)
        self.assertTrue(r._paused_for_transport(row, cg.turn["id"]))

        # _ended_turn must NOT stamp goal_desired='paused' or record an infrastructure_failure.
        r._ended_turn(f.thread, cg.turn)
        self.assertIsNone(r._binding(f.thread)["goal_desired"])
        self.assertEqual(
            f.db.execute("SELECT count(*) FROM science_settlements").fetchone()[0], 0
        )

        # _restore_transport_turn must reissue the lease and continue on the same thread immediately.
        f.peer.turns[0].update(cg.turn)
        cg.settle_first_turn()
        cg.thread["status"]["type"] = "idle"
        r.loaded.add(f.thread)
        r.active_turns.pop(f.thread, None)
        with patch.object(
            v6_branch_budget, "available_tokens", side_effect=lambda _c, _r, _b, avail: avail
        ):
            resumed = r._restore_transport_turn(r._binding(f.thread))
        self.assertIsNotNone(resumed)
        self.assertNotEqual(resumed["lease_id"], row["lease_id"])
        self.assertNotEqual(resumed["turn_id"], cg.turn["id"])
        events = [
            e[0]
            for e in f.db.execute(
                "SELECT kind FROM events WHERE kind='p0.transport.lease_reissued'"
            )
        ]
        self.assertEqual(events, ["p0.transport.lease_reissued"])

    def test_decision_root_explicit_pause_blocks_transport_adoption(self):
        """An explicitly paused decision root (e.g. gx_request_guidance) must remain blocked."""
        cg, f, r = self._make_decision_root()
        cg.disconnect()
        with store.transaction(f.db):
            r.queue_turn_pause(f.thread, cg.turn["id"])
        self.assertFalse(r._paused_for_transport(r._binding(f.thread), cg.turn["id"]))
        r.loaded.add(f.thread)
        r.active_turns.pop(f.thread, None)
        with self.assertRaises(HoldActive):
            r._restore_transport_turn(r._binding(f.thread))

    def test_decision_root_unprotected_interrupted_turn_releases_lease_immediately(self):
        """If a decision root reaches _ended_turn on a non-recoverable interrupted/failed turn,
        it must immediately release its lease and requeue rather than stranding for 60 minutes."""
        cg, f, r = self._make_decision_root()
        row = r._binding(f.thread)
        self.assertFalse(r._paused_for_transport(row, cg.turn["id"]))
        old_lease = row["lease_id"]
        r._ended_turn(f.thread, cg.turn)

        task = f.db.execute(
            "SELECT status, lease_id, attempt FROM tasks WHERE task_id=?", (f.task,)
        ).fetchone()
        self.assertEqual(task["status"], "READY")
        self.assertIsNone(task["lease_id"])
        lease = f.db.execute(
            "SELECT released_at FROM leases WHERE lease_id=?", (old_lease,)
        ).fetchone()
        self.assertIsNotNone(lease["released_at"])
        receipts = [
            row[0]
            for row in f.db.execute("SELECT kind FROM science_settlements").fetchall()
        ]
        self.assertEqual(receipts, ["infrastructure_failure"])


if __name__ == "__main__":
    unittest.main()
