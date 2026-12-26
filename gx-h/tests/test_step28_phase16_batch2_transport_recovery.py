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

    def test_partial_retracted_transform_recovers_valid_calls_without_wedging_dispatch(self):
        """Architect R06 P1: a single retracted transform in a disconnected turn must NOT wedge
        Roots.dispatch(task_id) in CLAIMED; valid receipts deliver unchanged without re-running valid
        work, the retracted transform is omitted from receipts (zero body/stdout/old values) with a
        redacted status='retracted' notice, repeat dispatch does not double-deliver, and direct
        _send_saved_turn on the mixed batch still fails closed with ScopeDenied and zero delivery."""
        from gx_core.artifacts import ArtifactService
        from gx_core.errors import ScopeDenied
        from gx_core.p0 import v62_sources

        cg, f, r = self._make_decision_root()
        assets = ArtifactService(f.db)
        retracted_art = assets.publish_bytes(
            namespace=f"{r.run_id}/derived",
            rel_path="retracted_sum.json",
            kind="derived_transform",
            media_type="application/json",
            data=b'{"sum": 9999}',
            run_id=r.run_id,
            actor=f.thread,
            origin="BACKEND",
        )
        raw_bytes = assets.read_bytes(retracted_art.artifact_ref)
        with store.transaction(f.db):
            sid = v62_sources.persist_index(
                f.db, r.run_id, retracted_art.artifact_ref, retracted_art.sha256,
                "retracted_sum.json", "text", len(raw_bytes), {}, v62_sources.document_index(raw_bytes, "text"),
            )
            store.transition(f.db, machine="source", subject_id=sid, to_state="RETRACTED", actor="observer")

        turn_id = cg.turn["id"]
        ordinary_res = {"ok": True, "summary": "still-valid-reading-17"}
        retracted_res = {
            "transform_id": "xform_retracted_1",
            "artifact_ref": retracted_art.artifact_ref,
            "sha256": retracted_art.sha256,
            "kind": "derived_transform",
            "artifact_class": "derived_transform",
            "parent_artifact_refs": [],
            "stdout_excerpt": "secret-old-value-9999",
        }
        with store.transaction(f.db):
            f.db.execute(
                "INSERT INTO p0_root_calls(thread_id,turn_id,call_id,request_sha,result_json) VALUES(?,?,?,?,?)",
                (f.thread, turn_id, "ordinary", "a" * 64, json.dumps(ordinary_res)),
            )
            f.db.execute(
                "INSERT INTO p0_root_calls(thread_id,turn_id,call_id,request_sha,result_json) VALUES(?,?,?,?,?)",
                (f.thread, turn_id, "sum", "b" * 64, json.dumps(retracted_res)),
            )
            f.db.execute(
                "INSERT INTO p0_v6_native_calls(thread_id,turn_id,call_id,request_json) VALUES(?,?,?,?)",
                (f.thread, turn_id, "ordinary", json.dumps({"tool": "gx_read_artifact", "arguments": {}})),
            )
            f.db.execute(
                "INSERT INTO p0_v6_native_calls(thread_id,turn_id,call_id,request_json) VALUES(?,?,?,?)",
                (f.thread, turn_id, "sum", json.dumps({"tool": "gx_python_transform", "arguments": {}})),
            )

        # Direct _send_saved_turn on mixed batch MUST keep failing closed (Codex R06 invariant)!
        row_before = r._binding(f.thread)
        with self.assertRaises(ScopeDenied) as direct_err:
            r._send_saved_turn(row_before, turn_id, ["ordinary", "sum"], terminal=True)
        self.assertEqual(
            direct_err.exception.details,
            {"reason": "derived_origin_retracted", "artifact_ref": retracted_art.artifact_ref},
        )

        # Disconnect & recover via Roots.dispatch(task_id): valid call delivers, retracted call redacted,
        # task recovers cleanly on 1 new turn, and repeat dispatch does NOT double-deliver!
        cg.disconnect()
        r._ended_turn(f.thread, cg.turn)
        f.peer.turns[0].update(cg.turn)
        cg.settle_first_turn()
        cg.thread["status"]["type"] = "idle"
        r.loaded.add(f.thread)
        r.active_turns.pop(f.thread, None)
        turns_before = len(f.peer.turns)
        with patch.object(
            v6_branch_budget, "available_tokens", side_effect=lambda _c, _r, _b, avail: avail
        ):
            resumed1 = r.dispatch(f.task)
            turns_after_first = len(f.peer.turns)
            resumed2 = r.dispatch(f.task)
            turns_after_second = len(f.peer.turns)
        self.assertIsNotNone(resumed1)
        self.assertEqual(turns_after_first, turns_before + 1)
        self.assertEqual(turns_after_second, turns_after_first)  # No duplicate delivery on repeat dispatch!
        self.assertEqual(resumed2["turn_id"], resumed1["turn_id"])
        sent_starts = [params for method, params in f.peer.sent if method == "turn/start"]
        sent_text = sent_starts[-1]["input"][0]["text"]
        self.assertIn("still-valid-reading-17", sent_text)
        self.assertNotIn("secret-old-value-9999", sent_text)
        self.assertNotIn("xform_retracted_1", sent_text)
        self.assertIn('"status":"retracted"', sent_text)
        self.assertIn(retracted_art.artifact_ref, sent_text)


if __name__ == "__main__":
    unittest.main()
