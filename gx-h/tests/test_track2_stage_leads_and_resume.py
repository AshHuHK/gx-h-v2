"""Track 2 Commit 1 tests: deliverable-scoped Stage Leads (L1), thread continuity on resume, fallback preservation, and L0 direct dispatch."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from gx_core.hostobs.app_server_client import AppServerResponseError, ReceivedMessage
from gx_core.p0 import module_hierarchy, v62_modules, v62_native, v6_native
from gx_core.persistence import store
from gx_core.teams.service import TeamService


def _complete_turn(roots, thread_id, turn_id, tokens=80):
    roots.delivery.observe(
        "thread/tokenUsage/updated",
        {
            "threadId": thread_id,
            "turnId": turn_id,
            "tokenUsage": {"total": {"totalTokens": tokens}},
        },
    )
    with store.transaction(roots.conn, transaction_owner="Track2Test", operation="settle_turn", run_id=roots.run_id):
        roots.delivery._terminal(thread_id, {"id": turn_id, "status": "completed"}, measured=tokens, children_known=1)
    roots.active_turns.pop(thread_id, None)


class Track2StageLeadsAndResumeTests(unittest.TestCase):
    def test_01_three_deliverable_stage_leads_and_simple_direct_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "stage_leads"
            note = Path(tmp) / "target_notes.md"
            note.write_text(
                "# Target Notes\n\nTarget receptor pocket includes K46, K48, E49.\n",
                encoding="utf-8",
            )
            grid = Path(tmp) / "grid.json"
            grid.write_text(
                json.dumps({
                    "fixture_version": "1",
                    "synthetic": True,
                    "method_id": "fixture-grid",
                    "method_version": "1",
                    "candidates": [
                        {"candidate_id": "cand_a", "x": 1},
                        {"candidate_id": "cand_b", "x": 2},
                    ],
                }),
                encoding="utf-8",
            )
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": ["fixture-grid@1"],
                    "input_files": [
                        {"path": str(note), "role": "material"},
                        {"path": str(grid), "role": "material"},
                    ],
                },
            ) as s:
                note_ref, grid_ref = s.materials[0], s.materials[1]
                stages = [
                    ("macrocycle_design", "Generate diverse macrocycle candidates for target pocket.", "Ranked macrocycle candidate pool"),
                    ("refolding", "Refold top candidates and compare conformational agreement.", "Refolded structures and confidence summary"),
                    ("evaluation", "Evaluate contacts, controls, and scoring criteria.", "Scored evaluation table with controls"),
                ]
                opened = []
                for idx, (stage, question, expected) in enumerate(stages, start=1):
                    res = s.call(
                        s.lead,
                        "gx_open_module",
                        {
                            "question": question,
                            "expected_output": expected,
                            "input_refs": [note_ref, grid_ref],
                            "deliverable_stage": stage,
                            "researcher": f"{stage}_sub_lead",
                            "capabilities": ["fixture-grid@1"],
                            "sub_budget": {"api_calls": 4, "worker_tasks": 3, "job_submissions": 2, "cpu_seconds": 120},
                            "operation_key": f"stage-{idx}-{stage}",
                        },
                        f"open-stage-{idx}",
                    )
                    opened.append((stage, res))
                    h = module_hierarchy.get_hierarchy(s.conn, res["module_instance_id"])
                    self.assertIsNotNone(h)
                    self.assertEqual(h["depth"], 1)
                    self.assertEqual(h["parent_scope"], "run")
                    self.assertIsNone(h["parent_module_instance_id"])
                    self.assertEqual(h["module_role"], module_hierarchy.ROLE_STAGE_LEAD)
                    self.assertEqual(h["deliverable_stage"], stage)

                    worker = s.bind(res["task_id"])
                    brief = s.brief(worker)
                    self.assertEqual(brief["module"]["depth"], 1)
                    self.assertEqual(brief["module"]["module_role"], "stage_lead")
                    self.assertEqual(brief["module"]["deliverable_stage"], stage)
                    instr = v62_native.module_instructions(brief)
                    self.assertIn("stage sub-Lead (L1", instr)
                    self.assertIn(stage, instr)

                # Simple single-step direct dispatch on L0 still works alongside stage modules
                direct = s.call(
                    s.lead,
                    "gx_decide_revision",
                    {
                        "decision": {
                            "rationale": "Single-step baseline calculation dispatched directly on Run Lead.",
                            "evidence_refs": [grid_ref],
                            "ops": [
                                {
                                    "op": "open_branch",
                                    "branch": "local:l0-direct",
                                    "hypothesis": "Baseline grid check on L0.",
                                    "alternative": "Delegate if multi-step.",
                                    "method_family": "fixture-grid",
                                    "discriminating_observation": "Grid score.",
                                    "stop_condition": "Baseline finishes.",
                                    "budget_limits": {"job_submissions": 2, "cpu_seconds": 120},
                                },
                                {
                                    "op": "add_node",
                                    "node": "local:baseline",
                                    "branch": "local:l0-direct",
                                    "capability": "fixture-grid@1",
                                    "inputs": [grid_ref],
                                    "parameters": {"operation": "baseline"},
                                    "question": "Compute baseline grid directly.",
                                },
                            ],
                        }
                    },
                    "l0-direct-add-node",
                )
                settled = s.settle(direct["aliases"]["local:baseline"])
                self.assertEqual(settled["status"], "SUCCEEDED")

    def test_02_interrupted_module_resumes_same_thread_preserving_identity_and_citations(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "resume_same"
            note = Path(tmp) / "study_note.md"
            note.write_text(
                "# Study Note\n\nObserved Kd = 14 nM for candidate C1.\n",
                encoding="utf-8",
            )
            with ResearchStudy(
                work,
                spec_updates={
                    "capabilities": ["fixture-grid@1"],
                    "input_files": [{"path": str(note), "role": "material"}],
                },
            ) as s:
                note_ref = s.materials[0]
                opened = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "question": "Extract observed Kd from study note.",
                        "expected_output": "Cited Kd finding.",
                        "input_refs": [note_ref],
                        "deliverable_stage": "evaluation",
                        "sub_budget": {"api_calls": 6, "worker_tasks": 3},
                        "operation_key": "mod-resume-same",
                    },
                    "open-resume-same",
                )
                mid = opened["module_instance_id"]
                task_id = opened["task_id"]
                worker1 = s.bind(task_id)
                orig_thread = worker1.thread
                # Record binding explicitly in hierarchy (mirrors real Roots._bind)
                module_hierarchy.record_thread_binding(
                    s.conn,
                    run_id=s.run_id,
                    scope=opened["scope"],
                    thread_id=orig_thread,
                    pool_id=s.roots._pool_for_row(s.roots._binding(orig_thread)),
                    root_key=s.roots._binding(orig_thread)["root_key"],
                )
                # Perform a read before interruption!
                read_ans = s.call(worker1, "gx_read_source", {"source_ref": note_ref, "segment_id": "p1"}, "read-before-crash")
                self.assertTrue(read_ans.get("receipt_id"))

                # Simulate thread interruption mid-turn (no terminal product submitted!)
                _complete_turn(s.roots, orig_thread, worker1.turn, tokens=50)
                TeamService(s.conn).recover_failed_attempt(
                    task_id=task_id, lease_ref=worker1.lease_id, reason="simulated thread interruption"
                )
                s.roots.loaded.discard(orig_thread)

                resumed_threads = []
                turn_counter = [0]

                def fake_resume(tid, *, meter_only=False):
                    if tid not in s.roots.loaded:
                        resumed_threads.append(tid)
                        s.roots.loaded.add(tid)

                def fake_request(method, params, **_kw):
                    tid = params["threadId"]
                    if method == "thread/read":
                        return {"thread": {"id": tid, "status": {"type": "idle"}}}
                    if method == "turn/start":
                        turn_counter[0] += 1
                        turn_id = f"turn_resumed_{turn_counter[0]}"
                        s.roots.active_turns[tid] = turn_id
                        return {"turn": {"id": turn_id}}
                    raise AssertionError(f"unexpected rpc {method}")

                with patch.object(s.roots, "_resume", side_effect=fake_resume), \
                     patch.object(s.roots, "_request", side_effect=fake_request):
                    disp = s.roots.dispatch(task_id)

                # Must reuse the exact original thread_id!
                self.assertEqual(disp["thread_id"], orig_thread)
                self.assertEqual(resumed_threads, [orig_thread])

                ev = s.conn.execute(
                    "SELECT payload_json FROM events WHERE run_id=? AND kind=? AND subject_id=? ORDER BY event_id DESC LIMIT 1",
                    (s.run_id, module_hierarchy.EVENT_THREAD_RESUMED, mid),
                ).fetchone()
                self.assertIsNotNone(ev)
                ev_payload = json.loads(ev["payload_json"])
                self.assertEqual(ev_payload["continuation_mode"], "resumed_same_thread")
                self.assertEqual(ev_payload["thread_id"], orig_thread)

                # Verify brief preserves module_instance_id, prior read operation, and evidence_refs
                resumed_brief = v6_native.brief(s.roots._binding(orig_thread))
                self.assertEqual(resumed_brief["module"]["module_instance_id"], mid)
                self.assertIn(note_ref, resumed_brief["evidence_refs"])
                self.assertTrue(any(op.get("tool") == "gx_read_source" for op in resumed_brief["operations"]))

                # Submit report directly on the resumed thread using the preserved pre-interruption read!
                worker2 = SimpleNamespace(
                    task_id=task_id,
                    lease_id=disp["lease_id"],
                    thread=orig_thread,
                    turn=disp["turn_id"],
                    scope=opened["scope"],
                )
                rep = s.report(worker2, note_ref, key="rep-after-same-resume")
                self.assertEqual(rep["status"], "COMPLETE")
                self.assertEqual(rep["module_instance_id"], mid)
                self.assertIn(note_ref, rep["source_refs"])

    def test_03_interrupted_module_falls_back_cleanly_when_original_thread_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "resume_fallback"
            note = Path(tmp) / "study_note.md"
            note.write_text(
                "# Study Note\n\nObserved IC50 = 42 nM for candidate C2.\n",
                encoding="utf-8",
            )
            with ResearchStudy(
                work,
                spec_updates={
                    "capabilities": ["fixture-grid@1"],
                    "input_files": [{"path": str(note), "role": "material"}],
                },
            ) as s:
                note_ref = s.materials[0]
                opened = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "question": "Extract observed IC50 from study note.",
                        "expected_output": "Cited IC50 finding.",
                        "input_refs": [note_ref],
                        "deliverable_stage": "evaluation",
                        "sub_budget": {"api_calls": 6, "worker_tasks": 3},
                        "operation_key": "mod-resume-fallback",
                    },
                    "open-resume-fallback",
                )
                mid = opened["module_instance_id"]
                task_id = opened["task_id"]
                worker1 = s.bind(task_id)
                orig_thread = worker1.thread
                orig_root = s.roots._binding(orig_thread)
                module_hierarchy.record_thread_binding(
                    s.conn,
                    run_id=s.run_id,
                    scope=opened["scope"],
                    thread_id=orig_thread,
                    pool_id=s.roots._pool_for_row(orig_root),
                    root_key=orig_root["root_key"],
                )
                s.call(worker1, "gx_read_source", {"source_ref": note_ref, "segment_id": "p1"}, "read-before-loss")
                _complete_turn(s.roots, orig_thread, worker1.turn, tokens=40)
                TeamService(s.conn).recover_failed_attempt(
                    task_id=task_id, lease_ref=worker1.lease_id, reason="simulated host restart"
                )
                s.roots.loaded.discard(orig_thread)

                def missing_resume(tid, *, meter_only=False):
                    if tid == orig_thread:
                        raise AppServerResponseError(
                            ReceivedMessage(receive_seq=1, message={"id": 1, "error": {"code": -32600, "message": f"thread not found: {tid}"}})
                        )
                    s.roots.loaded.add(tid)

                new_tid = "thr_fallback_recovered_1"

                def fake_request_pool(pool_id, method, params, **_kw):
                    if method == "thread/start":
                        return {
                            "thread": {"id": new_tid, "cwd": params["cwd"], "environments": []},
                            "modelProvider": params["modelProvider"],
                            "model": params["model"],
                            "reasoningEffort": params["config"]["model_reasoning_effort"],
                            "approvalPolicy": "never",
                            "sandbox": {"type": "readOnly", "networkAccess": False},
                        }
                    raise AssertionError(f"unexpected pool rpc {method}")

                def fake_request(method, params, **_kw):
                    tid = params["threadId"]
                    if method == "thread/read":
                        return {"thread": {"id": tid, "status": {"type": "idle"}}}
                    if method == "turn/start":
                        s.roots.active_turns[tid] = "turn_fallback_1"
                        return {"turn": {"id": "turn_fallback_1"}}
                    raise AssertionError(f"unexpected rpc {method}")

                with patch.object(s.roots, "_resume", side_effect=missing_resume), \
                     patch.object(s.roots, "_request_pool", side_effect=fake_request_pool), \
                     patch.object(s.roots, "_request", side_effect=fake_request), \
                     patch.object(s.roots, "_admit_creation", return_value=1):
                    disp = s.roots.dispatch(task_id)

                self.assertEqual(disp["thread_id"], new_tid)
                ev = s.conn.execute(
                    "SELECT payload_json FROM events WHERE run_id=? AND kind=? AND subject_id=? ORDER BY event_id DESC LIMIT 1",
                    (s.run_id, module_hierarchy.EVENT_THREAD_RESUMED, mid),
                ).fetchone()
                self.assertIsNotNone(ev)
                ev_payload = json.loads(ev["payload_json"])
                self.assertEqual(ev_payload["continuation_mode"], "fallback_new_thread")
                self.assertEqual(ev_payload["original_thread_id"], orig_thread)
                self.assertEqual(ev_payload["thread_id"], new_tid)
                self.assertIn("thread not found", ev_payload["fallback_reason"])

                # Module identity, prior read receipts, and evidence_refs all remain valid after fallback!
                fb_brief = v6_native.brief(s.roots._binding(new_tid))
                self.assertEqual(fb_brief["module"]["module_instance_id"], mid)
                self.assertIn(note_ref, fb_brief["evidence_refs"])
                self.assertTrue(any(op.get("tool") == "gx_read_source" for op in fb_brief["operations"]))

                worker2 = SimpleNamespace(
                    task_id=task_id,
                    lease_id=disp["lease_id"],
                    thread=new_tid,
                    turn=disp["turn_id"],
                    scope=opened["scope"],
                )
                rep = s.report(worker2, note_ref, key="rep-after-fallback")
                self.assertEqual(rep["status"], "COMPLETE")
                self.assertEqual(rep["module_instance_id"], mid)
                self.assertIn(note_ref, rep["source_refs"])


if __name__ == "__main__":
    unittest.main()
