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

    def test_retracted_artifact_read_receipt_omitted_while_valid_and_same_sha_copy_recover(self):
        """Codex R07 P1-1: a cached gx_read_artifact receipt targeting a retracted artifact must be
        omitted (redacted notice only, zero old body/values) on both direct _send_saved_turn and
        Roots.dispatch recovery, while unrelated valid reads and independent same-SHA copies recover."""
        from gx_core.artifacts import ArtifactService
        from gx_core.errors import ScopeDenied
        from gx_core.p0 import v62_sources

        cg, f, r = self._make_decision_root()
        assets = ArtifactService(f.db)
        payload_bytes = b'{"sum": 91746285}'
        retracted_art = assets.publish_bytes(
            namespace=f"{r.run_id}/derived",
            rel_path="retracted_read.json",
            kind="derived_transform",
            media_type="application/json",
            data=payload_bytes,
            run_id=r.run_id,
            actor=f.thread,
            origin="BACKEND",
        )
        same_sha_copy = assets.publish_bytes(
            namespace=f"{r.run_id}/independent",
            rel_path="same_sha_copy.json",
            kind="derived_transform",
            media_type="application/json",
            data=payload_bytes,
            run_id=r.run_id,
            actor=f.thread,
            origin="BACKEND",
        )
        self.assertEqual(retracted_art.sha256, same_sha_copy.sha256)
        self.assertNotEqual(retracted_art.artifact_ref, same_sha_copy.artifact_ref)
        valid_art = assets.publish_bytes(
            namespace=f"{r.run_id}/valid",
            rel_path="valid_read.json",
            kind="json_report",
            media_type="application/json",
            data=b'{"valid_ok": 17}',
            run_id=r.run_id,
            actor=f.thread,
            origin="BACKEND",
        )
        with store.transaction(f.db):
            sid = v62_sources.persist_index(
                f.db, r.run_id, retracted_art.artifact_ref, retracted_art.sha256,
                "retracted_read.json", "text", len(payload_bytes), {},
                v62_sources.document_index(payload_bytes, "text"),
            )
            store.transition(f.db, machine="source", subject_id=sid, to_state="RETRACTED", actor="observer")

        turn_id = cg.turn["id"]
        xf_res = {
            "transform_id": "xform_retracted_read_1",
            "artifact_ref": retracted_art.artifact_ref,
            "sha256": retracted_art.sha256,
            "kind": "derived_transform",
            "artifact_class": "derived_transform",
            "parent_artifact_refs": [],
            "stdout_excerpt": "secret-transform-91746285",
        }
        body_res = {"ref": retracted_art.artifact_ref, "retracted_body_secret": 91746285}
        copy_res = {"ref": same_sha_copy.artifact_ref, "copy_preserved_marker": "same-sha-independent-ok"}
        valid_res = {"ref": valid_art.artifact_ref, "valid_marker": "still-valid-17"}
        with store.transaction(f.db):
            for cid, rsha, res_obj, tool_name, tool_args in (
                ("xf", "1" * 64, xf_res, "gx_python_transform", {}),
                ("body", "2" * 64, body_res, "gx_read_artifact", {"ref": retracted_art.artifact_ref}),
                ("copy_read", "3" * 64, copy_res, "gx_read_artifact", {"ref": same_sha_copy.artifact_ref}),
                ("valid", "4" * 64, valid_res, "gx_read_artifact", {"ref": valid_art.artifact_ref}),
            ):
                f.db.execute(
                    "INSERT INTO p0_root_calls(thread_id,turn_id,call_id,request_sha,result_json) VALUES(?,?,?,?,?)",
                    (f.thread, turn_id, cid, rsha, json.dumps(res_obj)),
                )
                f.db.execute(
                    "INSERT INTO p0_v6_native_calls(thread_id,turn_id,call_id,request_json) VALUES(?,?,?,?)",
                    (f.thread, turn_id, cid, json.dumps({"tool": tool_name, "arguments": tool_args})),
                )

        # Direct _send_saved_turn on ONLY the retracted read receipt must fail closed with 0 deliveries.
        starts_before = len([m for m, _ in f.peer.sent if m == "turn/start"])
        with self.assertRaises(ScopeDenied) as direct_read_err:
            r._send_saved_turn(r._binding(f.thread), turn_id, ["body"], terminal=True)
        self.assertEqual(
            direct_read_err.exception.details,
            {"reason": "derived_origin_retracted", "artifact_ref": retracted_art.artifact_ref},
        )
        self.assertEqual(len([m for m, _ in f.peer.sent if m == "turn/start"]), starts_before)

        # Disconnect & recover via Roots.dispatch(task_id): xf and body are redacted; valid and same-SHA copy recover.
        cg.disconnect()
        r._ended_turn(f.thread, cg.turn)
        f.peer.turns[0].update(cg.turn)
        cg.settle_first_turn()
        cg.thread["status"]["type"] = "idle"
        r.loaded.add(f.thread)
        r.active_turns.pop(f.thread, None)
        from gx_core.p0 import v623_exposure
        recovered_call_batches = []
        orig_recovered = v623_exposure.recovered_reads

        def _spy_recovered(conn, row_arg, rec_arg, turn_arg, calls_arg, text_arg):
            recovered_call_batches.append(list(calls_arg))
            return orig_recovered(conn, row_arg, rec_arg, turn_arg, calls_arg, text_arg)

        with (
            patch.object(v6_branch_budget, "available_tokens", side_effect=lambda _c, _r, _b, avail: avail),
            patch.object(v623_exposure, "recovered_reads", side_effect=_spy_recovered),
        ):
            resumed1 = r.dispatch(f.task)
            resumed2 = r.dispatch(f.task)
        self.assertIsNotNone(resumed1)
        self.assertEqual(resumed2["turn_id"], resumed1["turn_id"])
        self.assertEqual(recovered_call_batches, [["copy_read", "valid"]])
        sent_starts = [params for method, params in f.peer.sent if method == "turn/start"]
        self.assertEqual(len(sent_starts), starts_before + 1)
        sent_text = sent_starts[-1]["input"][0]["text"]
        self.assertNotIn("91746285", sent_text)
        self.assertNotIn("retracted_body_secret", sent_text)
        self.assertNotIn("xform_retracted_read_1", sent_text)
        self.assertIn("still-valid-17", sent_text)
        self.assertIn("same-sha-independent-ok", sent_text)
        self.assertIn('"call_id":"xf"', sent_text)
        self.assertIn('"call_id":"body"', sent_text)

    def test_dual_draft_revocation_and_retraction_blocks_both_fresh_and_post_reissue_recovery(self):
        """Codex R07 P1-2: when a transform suffers BOTH project_draft_revoked AND retraction,
        project_draft_revoked must propagate unchanged with zero deliveries on both the fresh
        disconnect branch and the post-lease-reissue handoff retry branch."""
        from gx_core.artifacts import ArtifactService
        from gx_core.domain import ids
        from gx_core.errors import ScopeDenied
        from gx_core.p0 import project_drafts, v62_sources

        def _setup_dual_case():
            cg, f, r = self._make_decision_root()
            assets = ArtifactService(f.db)
            retracted_art = assets.publish_bytes(
                namespace=f"{r.run_id}/derived",
                rel_path="draft_out.json",
                kind="derived_transform",
                media_type="application/json",
                data=b'{"draft_val": 4242}',
                run_id=r.run_id,
                actor=f.thread,
                origin="BACKEND",
            )
            raw_bytes = assets.read_bytes(retracted_art.artifact_ref)
            run_row = f.db.execute("SELECT project_ref, inputs_json FROM runs WHERE run_id=?", (r.run_id,)).fetchone()
            draft_body = {
                "schema": project_drafts.SCHEMA,
                "draft_id": "draft_dual_role",
                "source_project": run_row["project_ref"],
                "source_run_id": "run_prior_sealed",
                "source_goal_version": 1,
                "source_closed_event": 1,
                "source_transform_id": "xform_prior_1",
                "source_artifact_ref": "gxa_prior_source_1",
                "script_sha256": "c" * 64,
                "declared_input_slots": [{"roles": ["primary"], "object_type": None}],
                "output_filename": "draft_out.json",
                "media_type": "application/json",
            }
            draft_body["source_identity_sha256"] = project_drafts.source_identity(draft_body)
            draft_doc = project_drafts.validate_draft({**draft_body, "draft_sha256": ids.sha256_of_obj(draft_body)})
            inputs_doc = json.loads(run_row["inputs_json"])
            inputs_doc.setdefault("inputs", {})["project_drafts"] = [draft_doc]
            turn_id = cg.turn["id"]
            xf_res = {
                "transform_id": "xform_draft_dual_1",
                "artifact_ref": retracted_art.artifact_ref,
                "sha256": retracted_art.sha256,
                "kind": "derived_transform",
                "artifact_class": "derived_transform",
                "parent_artifact_refs": [],
                "draft_ref": draft_doc["draft_id"],
                "draft_sha256": draft_doc["draft_sha256"],
            }
            valid_res = {"ok": True, "summary": "valid-alongside-draft"}
            with store.transaction(f.db):
                f.db.execute("UPDATE runs SET inputs_json=? WHERE run_id=?", (json.dumps(inputs_doc), r.run_id))
                sid = v62_sources.persist_index(
                    f.db, r.run_id, retracted_art.artifact_ref, retracted_art.sha256,
                    "draft_out.json", "text", len(raw_bytes), {},
                    v62_sources.document_index(raw_bytes, "text"),
                )
                store.transition(f.db, machine="source", subject_id=sid, to_state="RETRACTED", actor="observer")
                for cid, rsha, res_obj, tool_name in (
                    ("xf_draft", "5" * 64, xf_res, "gx_python_transform"),
                    ("valid", "6" * 64, valid_res, "gx_read_artifact"),
                ):
                    f.db.execute(
                        "INSERT INTO p0_root_calls(thread_id,turn_id,call_id,request_sha,result_json) VALUES(?,?,?,?,?)",
                        (f.thread, turn_id, cid, rsha, json.dumps(res_obj)),
                    )
                    f.db.execute(
                        "INSERT INTO p0_v6_native_calls(thread_id,turn_id,call_id,request_json) VALUES(?,?,?,?)",
                        (f.thread, turn_id, cid, json.dumps({"tool": tool_name, "arguments": {}})),
                    )
            return cg, f, r, draft_doc, retracted_art

        # Branch 1: Fresh disconnect when BOTH draft revocation and output retraction are active.
        cg1, f1, r1, draft1, _ = _setup_dual_case()
        project_drafts.revoke(f1.db, draft1["source_identity_sha256"], target_run_id=r1.run_id, reason="dual-fresh")
        cg1.disconnect()
        r1._ended_turn(f1.thread, cg1.turn)
        f1.peer.turns[0].update(cg1.turn)
        cg1.settle_first_turn()
        cg1.thread["status"]["type"] = "idle"
        r1.loaded.add(f1.thread)
        r1.active_turns.pop(f1.thread, None)
        starts_before_1 = len([m for m, _ in f1.peer.sent if m == "turn/start"])
        with patch.object(
            v6_branch_budget, "available_tokens", side_effect=lambda _c, _r, _b, avail: avail
        ):
            with self.assertRaises(ScopeDenied) as err1:
                r1.dispatch(f1.task)
        self.assertEqual((err1.exception.details or {}).get("reason"), "project_draft_revoked")
        self.assertEqual(len([m for m, _ in f1.peer.sent if m == "turn/start"]), starts_before_1)

        # Branch 2: Post-reissue retry where lease handoff committed while only retracted,
        # then draft was revoked before retry delivery.
        cg2, f2, r2, draft2, art2 = _setup_dual_case()
        row2 = r2._binding(f2.thread)
        with store.transaction(f2.db):
            store.append_event(
                f2.db, run_id=r2.run_id, kind="p0.transport.lease_reissued",
                actor="gx", subject_kind="lease", subject_id=row2["lease_id"],
                payload={
                    "turn_id": cg2.turn["id"], "prior_lease": "lease_old", "task_id": f2.task,
                    "thread_id": f2.thread, "calls": ["valid"],
                    "unconfirmed_calls": [{
                        "call_id": "xf_draft", "status": "retracted",
                        "reason": "derived_origin_retracted", "artifact_ref": art2.artifact_ref,
                    }],
                },
            )
        project_drafts.revoke(f2.db, draft2["source_identity_sha256"], target_run_id=r2.run_id, reason="dual-reissue")
        starts_before_2 = len([m for m, _ in f2.peer.sent if m == "turn/start"])
        with patch.object(
            v6_branch_budget, "available_tokens", side_effect=lambda _c, _r, _b, avail: avail
        ):
            with self.assertRaises(ScopeDenied) as err2:
                r2.dispatch(f2.task)
        self.assertEqual((err2.exception.details or {}).get("reason"), "project_draft_revoked")
        self.assertEqual(len([m for m, _ in f2.peer.sent if m == "turn/start"]), starts_before_2)

        # Branch 3 (Codex R08 TOCTOU): draft revoked AFTER initial partition while delivery.active()
        # RPC is in flight, before the lease-reissue transaction commits — must raise project_draft_revoked,
        # commit ZERO lease_reissued events, and send ZERO turn/start.
        cg3, f3, r3, draft3, _ = _setup_dual_case()
        cg3.disconnect()
        r3._ended_turn(f3.thread, cg3.turn)
        f3.peer.turns[0].update(cg3.turn)
        cg3.settle_first_turn()
        cg3.thread["status"]["type"] = "idle"
        r3.loaded.add(f3.thread)
        r3.active_turns.pop(f3.thread, None)
        starts_before_3 = len([m for m, _ in f3.peer.sent if m == "turn/start"])
        orig_active = r3.delivery.active
        revoked_mid_rpc = {"done": False}

        def _active_with_concurrent_revoke(th):
            res = orig_active(th)
            if not revoked_mid_rpc["done"]:
                revoked_mid_rpc["done"] = True
                project_drafts.revoke(
                    f3.db, draft3["source_identity_sha256"], target_run_id=r3.run_id, reason="mid-active-rpc"
                )
            return res

        def _real_revoke_check_grant(conn, doc, *, target_project, target_run_id=None, as_of=None):
            if project_drafts.is_revoked(conn, doc["source_identity_sha256"], target_run_id, as_of=as_of):
                raise ScopeDenied(
                    "Project draft has been revoked",
                    details={"reason": "project_draft_revoked", "source_identity_sha256": doc["source_identity_sha256"]},
                )
            return doc, "pass"

        with (
            patch.object(v6_branch_budget, "available_tokens", side_effect=lambda _c, _r, _b, avail: avail),
            patch.object(project_drafts, "verify_grant", side_effect=_real_revoke_check_grant),
            patch.object(r3.delivery, "active", side_effect=_active_with_concurrent_revoke),
        ):
            with self.assertRaises(ScopeDenied) as err3:
                r3.dispatch(f3.task)
        self.assertTrue(revoked_mid_rpc["done"])
        self.assertEqual((err3.exception.details or {}).get("reason"), "project_draft_revoked")
        self.assertEqual(len([m for m, _ in f3.peer.sent if m == "turn/start"]), starts_before_3)
        reissued_cnt = f3.db.execute(
            "SELECT count(*) FROM events WHERE run_id=? AND kind='p0.transport.lease_reissued'",
            (r3.run_id,),
        ).fetchone()[0]
        self.assertEqual(reissued_cnt, 0)


if __name__ == "__main__":
    unittest.main()
