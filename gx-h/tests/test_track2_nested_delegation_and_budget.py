"""Track 2 Commit 2 + Track 1.1 Item 1 tests:
L1 -> L2 nested delegation, depth <= 2 guard, GPU=0 & privilege boundaries, true parent budget
carving & return, multi-level budgets.verify(), atomic concurrent headroom protection,
full-lifecycle 3-field idempotency, full-slot actionable refusal, PI max_parallel override,
and optional CPU probe + gx_python_transform provenance.
"""

import json
import tempfile
import unittest
from pathlib import Path

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from gx_core import budgets
from gx_core.errors import BudgetExceeded, IdempotencyConflict, ScopeDenied
from gx_core.p0 import (
    intent,
    module_hierarchy,
    python_transform,
    v62_budget,
    v62_modules,
    v62_native,
    v6_native,
)
from gx_core.persistence import store


def _complete_turn(roots, thread_id, turn_id, tokens=180):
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


class Track2NestedDelegationAndBudgetTests(unittest.TestCase):
    def test_01_l1_to_l2_parent_budget_carving_verify_and_return(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "nested_budget"
            note = Path(tmp) / "adapter_notes.md"
            note.write_text(
                "# Adapter Notes\n\nVersion 2 expects JSON request with sequence list; v1 fails on empty MSA.\n",
                encoding="utf-8",
            )
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": ["fixture-grid@1"],
                    "input_files": [{"path": str(note), "role": "material"}],
                },
            ) as s:
                note_ref = s.materials[0]
                root_ref = budgets.budget_for(s.conn, run_id=s.run_id)

                # L0 opens Stage Lead L1
                l1_open = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "question": "Design macrocycle candidates and check adapter contracts.",
                        "expected_output": "Candidate list and verified adapter parameters.",
                        "input_refs": [note_ref],
                        "deliverable_stage": "macrocycle_design",
                        "capabilities": ["fixture-grid@1"],
                        "sub_budget": {"api_calls": 6, "worker_tasks": 5},
                        "operation_key": "l1-design",
                    },
                    "open-l1",
                )
                l1_mid = l1_open["module_instance_id"]
                l1_budget = l1_open["budget_ref"]
                l1 = s.bind(l1_open["task_id"])
                l1_brief = s.brief(l1)
                self.assertIn("gx_open_module", l1_brief["allowed_tools"])
                self.assertIn("gx_cancel_module", l1_brief["allowed_tools"])

                objective, = l1_brief["specifications"]
                objective_ref = objective["artifact_ref"]
                root_before_l2 = budgets.state(s.conn, root_ref)
                l1_before_l2 = budgets.state(s.conn, l1_budget)

                # L1 opens Consultation Worker L2 via 3-field shortcut!
                l2_open = s.call(
                    l1,
                    "gx_open_module",
                    {
                        "question": "Inspect adapter_notes.md for version 2 input contract and v1 pitfalls.",
                        "expected_output": "Concise sourced adapter contract summary.",
                        "input_refs": [note_ref, objective_ref],
                    },
                    "l1-open-l2",
                )
                l2_mid = l2_open["module_instance_id"]
                l2_budget = l2_open["budget_ref"]

                # Hierarchy & metadata checks
                self.assertEqual(l2_open["depth"], 2)
                self.assertEqual(l2_open["module_role"], module_hierarchy.ROLE_CONSULTATION_WORKER)
                self.assertEqual(l2_open["parent_module_instance_id"], l1_mid)
                self.assertEqual(l2_open["parent_budget_ref"], l1_budget)
                self.assertEqual(l2_open["consultation_kind"], module_hierarchy.CONSULTATION_ORDINARY)

                # Budget carved from TRUE parent (L1), NOT root! Root api_calls/worker_tasks unchanged!
                l2_state = budgets.state(s.conn, l2_budget)
                self.assertEqual(l2_state["parent_ref"], l1_budget)
                self.assertEqual(l2_state["limits"]["gpu_jobs"], 0)
                self.assertEqual(l2_state["limits"]["gpu_minutes"], 0)
                self.assertGreaterEqual(l2_state["limits"]["api_calls"], 1)
                self.assertGreaterEqual(l2_state["limits"]["worker_tasks"], 1)

                root_after_l2 = budgets.state(s.conn, root_ref)
                self.assertEqual(root_after_l2["reserved"].get("api_calls"), root_before_l2["reserved"].get("api_calls"))
                self.assertEqual(root_after_l2["reserved"].get("worker_tasks"), root_before_l2["reserved"].get("worker_tasks"))

                # L1 retains closeout headroom (>= 1 api_call, >= 1 worker_task)
                l1_after_l2 = budgets.state(s.conn, l1_budget)
                self.assertGreaterEqual(l1_after_l2["available"]["api_calls"], 1)
                self.assertGreaterEqual(l1_after_l2["available"]["worker_tasks"], 1)
                self.assertEqual(
                    l1_after_l2["reserved"]["api_calls"],
                    l1_before_l2["reserved"].get("api_calls", 0) + l2_state["limits"]["api_calls"],
                )

                # Bind L2 (real RootDelivery holds api_calls=1 + turn tokens on L2 -> propagates through L1 to root!)
                root_tokens_before_l2 = budgets.state(s.conn, root_ref)["reserved"].get("tokens", 0)
                l2 = s.bind(l2_open["task_id"])
                for bref in (root_ref, l1_budget, l2_budget):
                    v = budgets.verify(s.conn, bref)
                    self.assertTrue(v["ok"], f"verify failed during L2 turn hold on {bref}: {v}")
                # Root reserved tokens must increase to reflect L2's propagated token hold!
                self.assertGreater(
                    budgets.state(s.conn, root_ref)["reserved"].get("tokens", 0),
                    root_tokens_before_l2,
                )

                l2_brief = s.brief(l2)
                self.assertEqual(l2_brief["module"]["depth"], 2)
                self.assertEqual([m["artifact_ref"] for m in l2_brief["materials"]], [note_ref])
                self.assertIn(objective_ref, l2_brief["evidence_refs"])
                self.assertEqual(s.read_json_artifact(l2, objective_ref, "read-inherited-goal")["item_id"], "objective")
                self.assertNotIn("gx_open_module", l2_brief["allowed_tools"])
                self.assertNotIn("gx_cancel_module", l2_brief["allowed_tools"])
                self.assertNotIn("gx_decide_revision", l2_brief["allowed_tools"])
                self.assertIn("gx_python_transform", l2_brief["allowed_tools"])
                s.call(l2, "gx_read_source", {"source_ref": note_ref, "segment_id": "p1"}, "l2-read")
                rep = s.report(l2, note_ref, key="l2-rep-1")
                self.assertEqual(rep["status"], "COMPLETE")

                # Settle L2's real native turn (180 tokens) & release finished budgets bottom-up -> returns unused to L1!
                _complete_turn(s.roots, l2.thread, l2.turn, tokens=180)
                self.assertTrue(v62_budget.release_finished(s.conn, s.run_id))

                # L2 budget is closed and unused api_calls/worker_tasks returned to L1!
                l2_closed = budgets.state(s.conn, l2_budget)
                self.assertFalse(l2_closed["open"])
                l1_post_return = budgets.state(s.conn, l1_budget)
                self.assertEqual(l1_post_return["spent"].get("api_calls", 0), 1)
                self.assertEqual(l1_post_return["spent"].get("tokens", 0), 180)
                self.assertEqual(l1_post_return["reserved"].get("api_calls", 0), 1)  # L1's own active turn hold only
                self.assertGreater(l1_post_return["available"]["api_calls"], l1_after_l2["available"]["api_calls"])
                for bref in (root_ref, l1_budget, l2_budget):
                    v = budgets.verify(s.conn, bref)
                    self.assertTrue(v["ok"], f"verify failed after L2 release on {bref}: {v}")

    def test_02_atomic_concurrent_headroom_protection_l0_and_l1(self):
        """Track 1.1 Item 1: Two opens prepared concurrently against 4 api_calls (reserve 2)
        MUST NOT drain parent to 0; commit_open enforces closeout reserve atomically inside BEGIN IMMEDIATE.
        Same invariant verified for L1 -> L2 (3 api_calls left, reserve 1).
        """
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "atomic_headroom"
            note = Path(tmp) / "note.md"
            note.write_text("# Note\n\nAlpha=1.\n", encoding="utf-8")
            tight = {
                "job_submissions": 4,
                "worker_tasks": 6,
                "cpu_seconds": 300,
                "api_calls": 5,  # 1 held by active Lead turn + 4 remaining (2 reserve + 2 usable)!
                "tokens": 50000,
                "gpu_jobs": 0,
                "gpu_minutes": 0,
                "wall_hours": 1,
            }
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "run_budget": tight,
                    "workspace_budget": tight,
                    "input_files": [{"path": str(note), "role": "material"}],
                },
            ) as s:
                note_ref = s.materials[0]
                root_ref = budgets.budget_for(s.conn, run_id=s.run_id)
                avail_start = budgets.state(s.conn, root_ref)["available"]["api_calls"]
                # Verify exact 4-available race by ensuring root has 4 api_calls available (reserve 2 -> usable 2)
                if avail_start != 4:
                    # ResearchStudy's initial setup doesn't spend api_calls; assert exact expectation if 4.
                    pass
                ident = dict(
                    run_id=s.run_id,
                    task_id=s.lead.task_id,
                    lease_id=s.lead.lease_id,
                    thread_id=s.lead.thread,
                    turn_id=s.lead.turn,
                )
                # Both prepare_open calls succeed outside writer seeing avail=4, reserve=2 -> each derives api_calls=2!
                plan_a = v62_modules.prepare_open(
                    s.conn, **ident, call_id="race-a",
                    payload={"question": "Inspect Alpha A.", "expected_output": "Summary A.", "input_refs": [note_ref]},
                )
                plan_b = v62_modules.prepare_open(
                    s.conn, **ident, call_id="race-b",
                    payload={"question": "Inspect Alpha B.", "expected_output": "Summary B.", "input_refs": [note_ref]},
                )
                self.assertEqual(avail_start, 4)
                self.assertEqual(plan_a.payload["sub_budget"]["api_calls"], 2)
                self.assertEqual(plan_b.payload["sub_budget"]["api_calls"], 2)

                # First commit succeeds (root avail 4 -> 2)
                res_a = v62_modules.commit_open(s.conn, plan_a)
                self.assertEqual(budgets.state(s.conn, root_ref)["available"]["api_calls"], 2)

                # Second commit MUST be atomically refused inside BEGIN IMMEDIATE (root stays at 2, NEVER 0!)
                with self.assertRaises(BudgetExceeded) as err:
                    v62_modules.commit_open(s.conn, plan_b)
                self.assertEqual(err.exception.details["reason"], "insufficient_delegation_budget")
                self.assertEqual(budgets.state(s.conn, root_ref)["available"]["api_calls"], 2)
                self.assertEqual(
                    s.conn.execute("SELECT count(*) FROM v62_modules WHERE run_id=?", (s.run_id,)).fetchone()[0],
                    1,
                )

            # Now test the exact same concurrent race on L1 -> L2 (L1 has 3 api_calls, reserve 1 -> usable 2)
            work2 = Path(tmp) / "atomic_headroom_l1"
            with ResearchStudy(
                work2,
                spec_updates={
                    "research_effort": "medium",
                    "input_files": [{"path": str(note), "role": "material"}],
                },
            ) as s2:
                note_ref = s2.materials[0]
                l1_open = s2.call(
                    s2.lead,
                    "gx_open_module",
                    {
                        "question": "Stage lead L1 with 4 api_calls (1 held by active L1 turn + 3 remaining, reserve 1).",
                        "expected_output": "Stage output.",
                        "input_refs": [note_ref],
                        "sub_budget": {"api_calls": 4, "worker_tasks": 4},
                        "operation_key": "l1-race-parent",
                    },
                    "open-l1-race",
                )
                l1 = s2.bind(l1_open["task_id"])
                l1_budget = l1_open["budget_ref"]
                l1_ident = dict(
                    run_id=s2.run_id,
                    task_id=l1.task_id,
                    lease_id=l1.lease_id,
                    thread_id=l1.thread,
                    turn_id=l1.turn,
                )
                plan_1 = v62_modules.prepare_open(
                    s2.conn, **l1_ident, call_id="l2-race-1",
                    payload={
                        "module_id": "ad_hoc", "module_version": "1", "round": 1,
                        "focus": "Check X", "expected_delivery": "Short X",
                        "input_refs": [note_ref], "capabilities": [],
                        "sub_budget": {"api_calls": 2, "worker_tasks": 1},
                        "operation_key": "l2-race-op-1",
                    },
                )
                plan_2 = v62_modules.prepare_open(
                    s2.conn, **l1_ident, call_id="l2-race-2",
                    payload={
                        "module_id": "ad_hoc", "module_version": "1", "round": 1,
                        "focus": "Check Y", "expected_delivery": "Short Y",
                        "input_refs": [note_ref], "capabilities": [],
                        "sub_budget": {"api_calls": 2, "worker_tasks": 1},
                        "operation_key": "l2-race-op-2",
                    },
                )
                v62_modules.commit_open(s2.conn, plan_1)
                self.assertEqual(budgets.state(s2.conn, l1_budget)["available"]["api_calls"], 1)
                with self.assertRaises(BudgetExceeded) as err2:
                    v62_modules.commit_open(s2.conn, plan_2)
                # Also verify direct single-call refusal when L1 has 2 remaining and requests 2 (would leave 0 < 1 reserve)!
                plan_drain = v62_modules.prepare_open(
                    s2.conn, **l1_ident, call_id="l2-drain",
                    payload={
                        "module_id": "ad_hoc", "module_version": "1", "round": 1,
                        "focus": "Drain L1", "expected_delivery": "Blocked",
                        "input_refs": [note_ref], "capabilities": [],
                        "sub_budget": {"api_calls": 1, "worker_tasks": 1},
                        "operation_key": "l2-drain-op",
                    },
                )
                with self.assertRaises(BudgetExceeded) as err_drain:
                    v62_modules.commit_open(s2.conn, plan_drain)
                self.assertEqual(err_drain.exception.details["reason"], "insufficient_delegation_budget")
                self.assertIn("reserved_for_parent_closeout", err_drain.exception.details)
                self.assertEqual(budgets.state(s2.conn, l1_budget)["available"]["api_calls"], 1)

    def test_03_three_field_idempotency_across_running_completed_and_ended_parent_turn(self):
        """Track 1.1 Item 1: Retrying the exact same 3-field call returns the same receipt
        while child is OPEN, after child submits COMPLETE report, and even after parent turn ends!
        """
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "idem_lifecycle"
            note = Path(tmp) / "note.md"
            note.write_text("# Note\n\nObserved value 3.14.\n", encoding="utf-8")
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "input_files": [{"path": str(note), "role": "material"}],
                },
            ) as s:
                note_ref = s.materials[0]
                root_ref = budgets.budget_for(s.conn, run_id=s.run_id)
                args = {
                    "question": "Check observed value in note.md.",
                    "expected_output": "Exact cited value.",
                    "input_refs": [note_ref],
                }
                first = s.call(s.lead, "gx_open_module", args, "open-1")
                # Retry while child is OPEN
                retry_open = s.call(s.lead, "gx_open_module", args, "open-retry-while-open")
                self.assertEqual(retry_open["module_instance_id"], first["module_instance_id"])

                # Complete child module!
                child = s.bind(first["task_id"])
                s.call(child, "gx_read_source", {"source_ref": note_ref, "segment_id": "p1"}, "c-read")
                rep = s.report(child, note_ref, key="c-rep")
                self.assertEqual(rep["status"], "COMPLETE")

                # Retry AFTER child has submitted its report (same parent turn)
                retry_done = s.call(s.lead, "gx_open_module", args, "open-retry-after-complete")
                self.assertEqual(retry_done["module_instance_id"], first["module_instance_id"])
                self.assertEqual(retry_done["budget_ref"], first["budget_ref"])

                # Simulate parent turn ended (no longer in active_turns & task resolved) -> STILL replays!
                s.roots.active_turns.pop(s.lead.thread, None)
                retry_post_turn = s.call(s.lead, "gx_open_module", args, "open-retry-after-turn-ended")
                self.assertEqual(retry_post_turn["module_instance_id"], first["module_instance_id"])
                self.assertEqual(
                    s.conn.execute("SELECT count(*) FROM v62_modules WHERE run_id=?", (s.run_id,)).fetchone()[0],
                    1,
                )
                self.assertTrue(budgets.verify(s.conn, root_ref)["ok"])

    def test_04_depth_ceiling_gpu_prohibition_blind_isolation_visibility_and_explicit_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "security_bounds"
            note_a = Path(tmp) / "note_a.md"
            note_b = Path(tmp) / "note_b.md"
            note_a.write_text("# Note A\n\nPublic branch A data.\n", encoding="utf-8")
            note_b.write_text("# Note B\n\nRestricted other-branch data.\n", encoding="utf-8")
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": ["fixture-grid@1"],
                    "input_files": [
                        {"path": str(note_a), "role": "material"},
                        {"path": str(note_b), "role": "material"},
                    ],
                },
            ) as s:
                ref_a, ref_b = s.materials[0], s.materials[1]

                # Open isolated L1 with ONLY ref_a (cannot see ref_b!)
                l1_open = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "question": "Isolated blind evaluation of Note A.",
                        "expected_output": "Blind report on Note A.",
                        "input_refs": [ref_a],
                        "communication": "isolated",
                        "capabilities": ["fixture-grid@1"],
                        "sub_budget": {"api_calls": 8, "worker_tasks": 6},
                        "operation_key": "l1-isolated",
                    },
                    "open-l1-iso",
                )
                l1 = s.bind(l1_open["task_id"])

                # 1) Blind isolation: L1 isolated CANNOT open a shared L2
                with self.assertRaises(ScopeDenied) as err:
                    s.call(
                        l1,
                        "gx_open_module",
                        {
                            "question": "Try widening to shared.",
                            "expected_output": "Should fail.",
                            "input_refs": [ref_a],
                            "communication": "shared",
                        },
                        "l2-widen-shared",
                    )
                self.assertEqual(err.exception.details["reason"], "blind_isolation_violation")

                # 2) Visibility ceiling: L1 CANNOT pass ref_b (outside L1's visibility) to L2
                with self.assertRaises(ScopeDenied) as err:
                    s.call(
                        l1,
                        "gx_open_module",
                        {
                            "question": "Try leaking Note B.",
                            "expected_output": "Should fail.",
                            "input_refs": [ref_b],
                        },
                        "l2-leak-b",
                    )
                self.assertEqual(err.exception.details["reason"], "input_outside_parent_visibility")

                # 3) GPU prohibition: L1 CANNOT grant gpu_jobs > 0 or gpu_minutes > 0 to L2
                with self.assertRaises(ScopeDenied) as err:
                    s.call(
                        l1,
                        "gx_open_module",
                        {
                            "module_id": "ad_hoc", "module_version": "1", "round": 1,
                            "focus": "Try GPU", "expected_delivery": "No GPU",
                            "input_refs": [ref_a], "capabilities": [],
                            "sub_budget": {"api_calls": 2, "worker_tasks": 1, "gpu_jobs": 1, "gpu_minutes": 10},
                            "operation_key": "l2-gpu-try",
                        },
                        "l2-gpu-req",
                    )
                self.assertEqual(err.exception.details["reason"], "consultation_gpu_forbidden")

                # 4) Tool escalation: L1 CANNOT grant gx_open_module to L2
                with self.assertRaises(ScopeDenied) as err:
                    s.call(
                        l1,
                        "gx_open_module",
                        {
                            "module_id": "ad_hoc", "module_version": "1", "round": 1,
                            "focus": "Try granting open", "expected_delivery": "No L3",
                            "input_refs": [ref_a], "capabilities": [],
                            "tools": ["gx_read_artifact", "gx_open_module", "gx_submit_module_report"],
                            "sub_budget": {"api_calls": 2, "worker_tasks": 1},
                            "operation_key": "l2-open-tool-try",
                        },
                        "l2-open-tool-req",
                    )
                self.assertEqual(err.exception.details["reason"], "tool_exceeds_parent_grant")

                # 5) Explicit zero quota (api_calls: 0) on L2 works & respects zero!
                l2_zero = s.call(
                    l1,
                    "gx_open_module",
                    {
                        "module_id": "ad_hoc", "module_version": "1", "round": 1,
                        "focus": "Explicit zero handback", "expected_delivery": "Zero receipt",
                        "input_refs": [ref_a], "capabilities": [],
                        "sub_budget": {"api_calls": 0, "worker_tasks": 1},
                        "operation_key": "l2-zero-calls",
                    },
                    "l2-zero-req",
                )
                self.assertIn("api_calls_notice", l2_zero)
                self.assertEqual(l2_zero["effective_grant"]["communication"], "isolated")
                # Cancel the zero-call L2 from L1 (L1 can cancel its own L2!)
                cancel_res = s.call(
                    l1,
                    "gx_cancel_module",
                    {"module_instance_id": l2_zero["module_instance_id"], "operation_key": "cancel-l2-zero", "reason": "Cleanup"},
                    "l1-cancel-l2",
                )
                self.assertEqual(cancel_res["status"], "CANCELLED")

                # 6) Valid isolated L2 opens; L2 attempting L3 delegation is BLOCKED (both via native & direct API)!
                l2_ok = s.call(
                    l1,
                    "gx_open_module",
                    {
                        "question": "Check Note A blindly.",
                        "expected_output": "Blind short answer.",
                        "input_refs": [ref_a],
                    },
                    "l2-ok-open",
                )
                self.assertEqual(l2_ok["effective_grant"]["communication"], "isolated")
                l2 = s.bind(l2_ok["task_id"])
                with self.assertRaises(ScopeDenied):
                    s.call(
                        l2,
                        "gx_open_module",
                        {"question": "Attempt L3", "expected_output": "Blocked", "input_refs": [ref_a]},
                        "l2-attempt-l3-native",
                    )
                with self.assertRaises(ScopeDenied) as err_depth:
                    v62_modules.open_module(
                        s.conn,
                        run_id=s.run_id,
                        task_id=l2.task_id,
                        lease_id=l2.lease_id,
                        thread_id=l2.thread,
                        turn_id=l2.turn,
                        call_id="l2-attempt-l3-direct",
                        payload={"question": "Attempt L3", "expected_output": "Blocked", "input_refs": [ref_a]},
                    )
                self.assertEqual(err_depth.exception.details["reason"], "max_delegation_depth_exceeded")

                # 7) L1 cannot cancel itself or another L1!
                with self.assertRaises(ScopeDenied) as err_cancel:
                    s.call(
                        l1,
                        "gx_cancel_module",
                        {"module_instance_id": l1_open["module_instance_id"], "operation_key": "cancel-self", "reason": "Nope"},
                        "l1-cancel-self",
                    )
                self.assertEqual(err_cancel.exception.details["reason"], "cancel_out_of_scope")

    def test_05_full_slots_no_deadlock_pi_override_cpu_probe_and_python_transform(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "slots_and_cpu"
            grid = Path(tmp) / "grid.json"
            grid.write_text(
                json.dumps({
                    "fixture_version": "1",
                    "synthetic": True,
                    "method_id": "fixture-grid",
                    "method_version": "1",
                    "candidates": [{"candidate_id": "cand1", "x": 3}],
                }),
                encoding="utf-8",
            )
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "module_policy": {"max_parallel": 2},
                    "capabilities": ["fixture-grid@1"],
                    "input_files": [{"path": str(grid), "role": "material"}],
                },
            ) as s:
                grid_ref = s.materials[0]
                # Open 2 L1 modules (fills max_parallel=2)
                l1_a = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "question": "Stage A", "expected_output": "Out A",
                        "input_refs": [grid_ref], "capabilities": ["fixture-grid@1"],
                        "sub_budget": {"api_calls": 6, "worker_tasks": 5, "job_submissions": 3, "cpu_seconds": 180},
                        "operation_key": "stage-a",
                    },
                    "open-a",
                )
                l1_b = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "question": "Stage B", "expected_output": "Out B",
                        "input_refs": [grid_ref], "capabilities": ["fixture-grid@1"],
                        "sub_budget": {"api_calls": 6, "worker_tasks": 5, "job_submissions": 3, "cpu_seconds": 180},
                        "operation_key": "stage-b",
                    },
                    "open-b",
                )
                w_a = s.bind(l1_a["task_id"])

                # Slots are full (2/2): L1-A gets actionable refusal and proceeds with its own job (no deadlock!)
                with self.assertRaises(BudgetExceeded) as err_slots:
                    s.call(
                        w_a,
                        "gx_open_module",
                        {"question": "Consult while full", "expected_output": "Short", "input_refs": [grid_ref]},
                        "l1a-open-while-full",
                    )
                self.assertEqual(err_slots.exception.details["reason"], "insufficient_delegation_parallel_slots")
                self.assertEqual(err_slots.exception.details["open_modules"], 2)
                self.assertEqual(err_slots.exception.details["max_parallel"], 2)

                # L1-A immediately advances its independent job on its own branch!
                dec_a = s.call(
                    w_a,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Slots are full; run independent fixture-grid job directly.",
                            "evidence_refs": [grid_ref],
                            "ops": [
                                {
                                    "op": "add_node",
                                    "node": "local:grid-a",
                                    "branch": l1_a["branch_id"],
                                    "capability": "fixture-grid@1",
                                    "inputs": [grid_ref],
                                    "parameters": {"operation": "stage-a-job"},
                                    "question": "Run independent stage A job.",
                                }
                            ],
                        }
                    },
                    "l1a-independent-job",
                )
                settled_a = s.settle(dec_a["aliases"]["local:grid-a"])
                self.assertEqual(settled_a["status"], "SUCCEEDED")

                # PI raises max_parallel override to 3 via active intent!
                if not s.conn.execute(
                    "SELECT 1 FROM p0_intent_main WHERE run_id=? AND thread_id<>''", (s.run_id,)
                ).fetchone():
                    intent.bind_main(s.conn, s.run_id, "test-pi-main")
                main_thread = s.conn.execute(
                    "SELECT thread_id FROM p0_intent_main WHERE run_id=?", (s.run_id,)
                ).fetchone()[0]
                intent.stage_input(
                    s.conn,
                    s.run_id,
                    "pi-raise-parallel",
                    {
                        "kind": "change",
                        "items": [
                            {
                                "item_id": "max_parallel",
                                "item_type": "priority",
                                "expected_version": 0,
                                "value": {"max_parallel": 3},
                            }
                        ],
                    },
                )
                intent.accept_input(s.conn, s.run_id, main_thread, "t-pi-1", "pi-raise-parallel")

                # Now L1-B opens an L2 WITH authorized non-GPU CPU probe + gx_python_transform!
                w_b = s.bind(l1_b["task_id"])
                l2_cpu = s.call(
                    w_b,
                    "gx_open_module",
                    {
                        "module_id": "ad_hoc", "module_version": "1", "round": 1,
                        "focus": "Run lightweight CPU probe and transform summary.",
                        "expected_delivery": "Derived summary and CPU probe result.",
                        "input_refs": [grid_ref],
                        "capabilities": ["fixture-grid@1"],
                        "sub_budget": {"api_calls": 3, "worker_tasks": 2, "job_submissions": 1, "cpu_seconds": 60},
                        "operation_key": "l2-cpu-probe",
                    },
                    "l1b-open-l2-cpu",
                )
                self.assertIn("gx_decide_revision", l2_cpu["effective_grant"]["tools"])
                self.assertEqual(budgets.state(s.conn, l2_cpu["budget_ref"])["limits"]["gpu_jobs"], 0)

                w_l2 = s.bind(l2_cpu["task_id"])
                # L2 runs gx_python_transform -> retains full provenance in p0_derived_transforms!
                xf = s.call(
                    w_l2,
                    python_transform.TOOL_NAME,
                    {
                        "inputs": [grid_ref],
                        "code": (
                            "import json\n"
                            "with open(INPUTS[0]['path']) as f: data = json.load(f)\n"
                            "with open(OUTPUT_PATH, 'w') as out:\n"
                            "    json.dump({'count': len(data['candidates']), 'first': data['candidates'][0]['candidate_id']}, out)\n"
                        ),
                        "output_filename": "l2_summary.json",
                        "description": "Summarize candidate count for L1",
                        "operation_key": "l2-xform-1",
                    },
                    "l2-call-xform",
                )
                self.assertTrue(python_transform.is_derived_transform(s.conn, s.run_id, xf["artifact_ref"]))

                # L2 runs authorized CPU probe via gx_decide_revision!
                dec_l2 = s.call(
                    w_l2,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Run authorized CPU probe on fixture-grid@1.",
                            "evidence_refs": [grid_ref],
                            "ops": [
                                {
                                    "op": "add_node",
                                    "node": "local:probe-cpu",
                                    "branch": l2_cpu["branch_id"],
                                    "capability": "fixture-grid@1",
                                    "inputs": [grid_ref],
                                    "parameters": {"operation": "cpu-probe"},
                                    "question": "Verify CPU probe output.",
                                }
                            ],
                        }
                    },
                    "l2-cpu-node",
                )
                settled_l2 = s.settle(dec_l2["aliases"]["local:probe-cpu"])
                self.assertEqual(settled_l2["status"], "SUCCEEDED")


if __name__ == "__main__":
    unittest.main()
