"""Track 2 Commit 3 + Track 1.1 Items 2 & 3 tests:
- L2 consultation delivery to parent L1 (child_module_reports, visible_refs, concurrent L1 job without deadlock)
- Ordinary L2 completion/open requires NO L0 countersignature and auto-settles on close_run
- Substantive L2 counterevidence MUST reach responsible Lead and L0 before formal closeout
- Track 1.1 Item 2: strictly forbid cross-branch fault dismissal ("禁止跨分支代销案")
- Track 1.1 Item 3: strict blind-review `isolated` PI hint/priority isolation across branches
- Optional ToolPrior consultation candidate recording into `site_rsi.db` (`shadow` observe-only -> promoted hint)
"""

import json
import tempfile
import unittest
from pathlib import Path

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from acceptance.v622.test_close import close_decision
from gx_core import budgets
from gx_core.errors import ScopeDenied, StaleRevision
from gx_core.p0 import (
    cross_run_rsi,
    fault_triage,
    intent,
    module_hierarchy,
    v62_modules,
    v62_native,
    v6_goal,
    v6_native,
)
from gx_core.persistence import store


def _complete_turn(roots, thread_id, turn_id, tokens=120):
    roots.delivery.observe(
        "thread/tokenUsage/updated",
        {
            "threadId": thread_id,
            "turnId": turn_id,
            "tokenUsage": {"total": {"totalTokens": tokens}},
        },
    )
    with store.transaction(roots.conn, transaction_owner="Track2Test3", operation="settle_turn", run_id=roots.run_id):
        roots.delivery._terminal(thread_id, {"id": turn_id, "status": "completed"}, measured=tokens, children_known=1)
    roots.active_turns.pop(thread_id, None)


class Track2ConsultationWrapupAndIsolationTests(unittest.TestCase):
    def test_01_l2_delivers_to_l1_while_concurrent_job_runs_and_needs_no_l0_countersignature(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "l2_wrapup"
            note = Path(tmp) / "method_doc.md"
            note.write_text(
                "# Method Notes\n\nfixture-grid@1 requires parameter n>=1 and returns deterministic grid metrics.\n",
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

                # L0 opens Stage Lead L1 and waits
                l1_open = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "question": "Run design grid and consult method_doc.md via L2.",
                        "expected_output": "Design result citing L2 method summary.",
                        "input_refs": [note_ref],
                        "deliverable_stage": "macrocycle_design",
                        "capabilities": ["fixture-grid@1"],
                        "sub_budget": {"api_calls": 6, "worker_tasks": 6},
                        "operation_key": "l1-stage-design",
                    },
                    "open-l1",
                )
                l1_mid = l1_open["module_instance_id"]
                l1_scope = l1_open["scope"]
                s.call(
                    s.lead,
                    v6_native.DECIDE,
                    {"decision": {"rationale": "Delegate design stage to L1.", "evidence_refs": [note_ref], "ops": []}},
                    "l0-wait",
                )
                _complete_turn(s.roots, s.lead.thread, s.lead.turn)

                # L1 opens L2 consultation worker AND simultaneously submits an independent Job on L1's branch!
                l1_turn1 = s.bind(l1_open["task_id"])
                l2_open = s.call(
                    l1_turn1,
                    "gx_open_module",
                    {
                        "question": "Summarize parameter requirements in method_doc.md for fixture-grid@1.",
                        "expected_output": "Short sourced method note.",
                        "input_refs": [note_ref],
                    },
                    "l1-open-l2",
                )
                l2_mid = l2_open["module_instance_id"]
                dec_job = s.call(
                    l1_turn1,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Submit independent fixture-grid@1 job while L2 checks docs.",
                            "evidence_refs": [note_ref],
                            "ops": [
                                {
                                    "op": "add_node",
                                    "node": "local:grid_1",
                                    "branch": l1_open["branch_id"],
                                    "capability": "fixture-grid@1",
                                    "inputs": [note_ref],
                                    "parameters": {"operation": "stage-grid-1"},
                                    "question": "Run independent grid computation.",
                                }
                            ],
                        }
                    },
                    "l1-submit-job",
                )
                self.assertEqual(dec_job["task_status"], "ACCEPTED")
                _complete_turn(s.roots, l1_turn1.thread, l1_turn1.turn)

                # While both L1's job and L2 are in-flight, advancing does NOT spin-loop L1!
                l1_tasks_before = s.conn.execute(
                    "SELECT count(*) FROM v6_decision_tasks WHERE run_id=? AND scope=?",
                    (s.run_id, l1_scope),
                ).fetchone()[0]
                v62_modules.advance(s.conn, s.run_id)
                l1_tasks_mid = s.conn.execute(
                    "SELECT count(*) FROM v6_decision_tasks WHERE run_id=? AND scope=?",
                    (s.run_id, l1_scope),
                ).fetchone()[0]
                self.assertEqual(l1_tasks_mid, l1_tasks_before)

                # L2 reads note and submits ordinary consultation report (no counterevidence)
                l2 = s.bind(l2_open["task_id"])
                s.call(l2, "gx_read_artifact", {"ref": note_ref}, "l2-read-note")
                l2_rep = s.call(
                    l2,
                    v62_native.REPORT,
                    {
                        "operation_key": "l2-rep-1",
                        "status": "COMPLETE",
                        "findings": [
                            {
                                "text": "fixture-grid@1 requires an explicit operation label per method_doc.md.",
                                "source_refs": [note_ref],
                            }
                        ],
                        "artifact_refs": [note_ref],
                        "gaps": [],
                        "next_steps": ["Proceed with explicit operation label."],
                    },
                    "l2-submit",
                )
                _complete_turn(s.roots, l2.thread, l2.turn)

                # Ordinary L2 report MUST NOT wake L0!
                self.assertIsNone(l2_rep["wake_event_id"])
                self.assertEqual(l2_rep["parent_module_instance_id"], l1_mid)
                self.assertEqual(
                    s.conn.execute(
                        "SELECT count(*) FROM v62_module_wakes WHERE run_id=? AND wake_key=?",
                        (s.run_id, "module:" + l2_mid),
                    ).fetchone()[0],
                    0,
                )

                # L1 wakes immediately with child_module_reports & L2 report_ref in visible_refs (even while job runs!)
                s.advance()
                l1_turn2 = s.next_actor(l1_scope)
                l1_brief2 = s.brief(l1_turn2)
                self.assertIn("child_module_reports", l1_brief2)
                self.assertEqual(l1_brief2["child_module_reports"][0]["module_instance_id"], l2_mid)
                self.assertEqual(l1_brief2["child_module_reports"][0]["report_ref"], l2_rep["report_ref"])
                self.assertIn(l2_rep["report_ref"], l1_brief2["evidence_refs"])

                # L1 cites L2 report_ref cleanly in L1's own stage report!
                l1_rep = s.call(
                    l1_turn2,
                    v62_native.REPORT,
                    {
                        "operation_key": "l1-rep-1",
                        "status": "COMPLETE",
                        "findings": [
                            {
                                "text": "Completed stage design incorporating L2 consultation summary.",
                                "source_refs": [l2_rep["report_ref"], note_ref],
                            }
                        ],
                        "artifact_refs": [l2_rep["report_ref"]],
                        "gaps": [],
                        "next_steps": ["Ready for Run Lead synthesis."],
                    },
                    "l1-submit",
                )
                _complete_turn(s.roots, l1_turn2.thread, l1_turn2.turn)
                self.assertIsNotNone(l1_rep["wake_event_id"])

                # L0 wakes for L1's report and closes cleanly WITHOUT any L0 countersignature on L2!
                s.advance()
                lead_close = s.next_actor("run")
                c_dec = close_decision([l1_rep["report_ref"], note_ref])
                c_dec["stop_reason"] = "INSUFFICIENT_DATA"
                closed = s.call(lead_close, v6_native.DECIDE, {"decision": c_dec}, "l0-close")
                self.assertEqual(closed["task_status"], "ACCEPTED")
                _complete_turn(s.roots, lead_close.thread, lead_close.turn)
                s.advance()
                self.assertEqual(s.rows("SELECT status FROM v6_goals"), [{"status": "CLOSED"}])
                self.assertTrue(budgets.verify(s.conn, root_ref)["ok"])

    def test_02_substantive_l2_counterevidence_blocks_unrefreshed_l0_closeout_until_delivered(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "l2_counterevidence"
            note = Path(tmp) / "assay.md"
            note.write_text("# Assay\n\nControl peptide failed selectivity check due to off-target binding.\n", encoding="utf-8")
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": ["fixture-grid@1"],
                    "input_files": [{"path": str(note), "role": "material"}],
                },
            ) as s:
                note_ref = s.materials[0]
                l1_open = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "question": "Evaluate assay selectivity.",
                        "expected_output": "Selectivity assessment.",
                        "input_refs": [note_ref],
                        "sub_budget": {"api_calls": 6, "worker_tasks": 6},
                        "operation_key": "l1-eval",
                    },
                    "open-l1",
                )
                l1 = s.bind(l1_open["task_id"])
                l2_open = s.call(
                    l1,
                    "gx_open_module",
                    {
                        "question": "Check assay.md for any selectivity counterevidence.",
                        "expected_output": "Counterevidence check.",
                        "input_refs": [note_ref],
                    },
                    "open-l2-ce",
                )
                l2 = s.bind(l2_open["task_id"])
                s.call(l2, "gx_read_artifact", {"ref": note_ref}, "l2-read")
                l2_rep = s.call(
                    l2,
                    v62_native.REPORT,
                    {
                        "operation_key": "l2-ce-rep",
                        "status": "COMPLETE",
                        "findings": [
                            {
                                "text": "Selectivity claim is contradicted: control peptide shows strong off-target binding.",
                                "source_refs": [note_ref],
                                "kind": "counterevidence",
                            }
                        ],
                        "artifact_refs": [note_ref],
                        "gaps": [],
                        "next_steps": ["Re-evaluate lead selection."],
                    },
                    "l2-submit-ce",
                )
                self.assertTrue(l2_rep["has_counterevidence"])

                # L1 submits report OMITTING L2's counterevidence ref!
                s.call(l1, "gx_read_artifact", {"ref": note_ref}, "l1-read")
                l1_rep = s.call(
                    l1,
                    v62_native.REPORT,
                    {
                        "operation_key": "l1-omit-ce",
                        "status": "COMPLETE",
                        "findings": [{"text": "Initial assay note reviewed.", "source_refs": [note_ref]}],
                        "artifact_refs": [note_ref],
                        "gaps": [],
                        "next_steps": ["Done."],
                    },
                    "l1-submit-omit",
                )
                # Because L1 omitted L2's substantive counterevidence, GX MUST escalate L2's counterevidence to L0!
                wakes = s.conn.execute(
                    "SELECT wake_key FROM v62_module_wakes WHERE run_id=?", (s.run_id,)
                ).fetchall()
                wake_keys = {w["wake_key"] for w in wakes}
                self.assertIn("module:" + l2_open["module_instance_id"], wake_keys)

                # Unrefreshed L0 attempting close_run MUST be blocked with StaleRevision (unseen_module_report)!
                c_dec = close_decision([note_ref])
                c_dec["stop_reason"] = "INSUFFICIENT_DATA"
                with self.assertRaises(StaleRevision) as exc_ce:
                    s.call(s.lead, v6_native.DECIDE, {"decision": c_dec}, "l0-stale-close")
                self.assertEqual(exc_ce.exception.details.get("reason"), "unseen_module_report")

                # After refreshing, L0 receives BOTH L1 report AND escalated L2 counterevidence report, then closes!
                lead2 = s.next_actor("run")
                b2 = s.brief(lead2)
                rep_ids = {r["module_instance_id"] for r in b2.get("module_report_index") or b2.get("module_reports") or ()}
                self.assertIn(l2_open["module_instance_id"], rep_ids)
                self.assertIn(l2_rep["report_ref"], b2["evidence_refs"])
                c_dec2 = close_decision([l1_rep["report_ref"], l2_rep["report_ref"], note_ref])
                c_dec2["stop_reason"] = "INSUFFICIENT_DATA"
                closed = s.call(lead2, v6_native.DECIDE, {"decision": c_dec2}, "l0-close-after-ce")
                self.assertEqual(closed["task_status"], "ACCEPTED")

    def test_03_cross_branch_fault_dismissal_blocked_track11_item2(self):
        """Track 1.1 Item 2: Branch A & B fail on cap X; unrelated Branch C succeeding on cap X
        MUST NOT clear Branch A or Branch B faults; only Branch A succeeding clears Branch A."""
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "cross_branch_fault"
            note = Path(tmp) / "in.md"
            note.write_text("# Input\n\nCross-branch fault isolation test.\n", encoding="utf-8")
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": ["fixture-grid@1"],
                    "input_files": [{"path": str(note), "role": "material"}],
                },
            ) as s:
                conn, rid = s.conn, s.run_id
                cap = "fixture-grid@1"
                # Insert synthetic nodes on 3 distinct branches A, B, C
                with store.transaction(conn, transaction_owner="Test", operation="seed_branches", run_id=rid) as tx:
                    for bid, nid in (("branch_A", "node_A1"), ("branch_B", "node_B1"), ("branch_C", "node_C1")):
                        tx.execute(
                            "INSERT OR IGNORE INTO v6_branches(branch_id,run_id,spec_json,status) VALUES(?,?,?,'OPEN')",
                            (bid, rid, json.dumps({"hypothesis": f"Hyp {bid}"})),
                        )
                        tx.execute(
                            "INSERT OR IGNORE INTO v6_nodes(node_id,run_id,branch_id,version,status,operation_key,spec_json) "
                            "VALUES(?,?,?,1,'FAILED',?,?)",
                            (nid, rid, bid, f"op-{nid}", json.dumps({"capability": cap, "inputs": [s.materials[0]]})),
                        )
                    # Branch A fails with error A; Branch B fails with error B (distinct incidents)
                    inc_a = fault_triage.record_node_failure(
                        tx, rid, {"node_id": "node_A1", "branch_id": "branch_A", "job_id": "job_A1"},
                        capability=cap, reason="RuntimeError: Branch A receptor mismatch alpha", event_id=10,
                    )
                    inc_b = fault_triage.record_node_failure(
                        tx, rid, {"node_id": "node_B1", "branch_id": "branch_B", "job_id": "job_B1"},
                        capability=cap, reason="ValueError: Branch B linker topology beta", event_id=11,
                    )
                    # Also seed a coalesced failure affecting BOTH A and B with identical error
                    tx.execute(
                        "INSERT OR IGNORE INTO v6_nodes(node_id,run_id,branch_id,version,status,operation_key,spec_json) "
                        "VALUES('node_A2',?,'branch_A',1,'FAILED','op-A2',?)",
                        (rid, json.dumps({"capability": cap, "inputs": [s.materials[0]]})),
                    )
                    tx.execute(
                        "INSERT OR IGNORE INTO v6_nodes(node_id,run_id,branch_id,version,status,operation_key,spec_json) "
                        "VALUES('node_B2',?,'branch_B',1,'FAILED','op-B2',?)",
                        (rid, json.dumps({"capability": cap, "inputs": [s.materials[0]]})),
                    )
                    inc_ab1 = fault_triage.record_node_failure(
                        tx, rid, {"node_id": "node_A2", "branch_id": "branch_A", "job_id": "job_A2"},
                        capability=cap, reason="TimeoutError: shared solver stall", event_id=12,
                    )
                    inc_ab2 = fault_triage.record_node_failure(
                        tx, rid, {"node_id": "node_B2", "branch_id": "branch_B", "job_id": "job_B2"},
                        capability=cap, reason="TimeoutError: shared solver stall", event_id=13,
                    )
                    self.assertEqual(inc_ab1["incident_id"], inc_ab2["incident_id"])
                    inc_shared_id = inc_ab1["incident_id"]

                # 1) Unrelated Branch C succeeds on the EXACT SAME capability!
                res_c = fault_triage.resolve_incidents_on_success(
                    conn, rid, capability=cap, node_id="node_C1", job_id="job_C1", branch_id="branch_C",
                )
                self.assertEqual(res_c["resolved_incidents"], [])
                # A, B, and shared AB incidents MUST ALL still be unresolved!
                for iid in (inc_a["incident_id"], inc_b["incident_id"], inc_shared_id):
                    st = conn.execute("SELECT status FROM p0_fault_incidents WHERE incident_id=?", (iid,)).fetchone()[0]
                    self.assertNotIn(st, ("RESOLVED", "RECOVERED"))

                # 2) Branch A succeeds -> clears Branch A's own incident, removes A from shared AB, keeps B active!
                res_a = fault_triage.resolve_incidents_on_success(
                    conn, rid, capability=cap, node_id="node_A1", job_id="job_A_ok", branch_id="branch_A",
                )
                self.assertIn(inc_a["incident_id"], res_a["resolved_incidents"])
                self.assertNotIn(inc_b["incident_id"], res_a["resolved_incidents"])
                self.assertNotIn(inc_shared_id, res_a["resolved_incidents"])
                self.assertEqual(
                    conn.execute("SELECT status FROM p0_fault_incidents WHERE incident_id=?", (inc_a["incident_id"],)).fetchone()[0],
                    "RESOLVED",
                )
                self.assertNotEqual(
                    conn.execute("SELECT status FROM p0_fault_incidents WHERE incident_id=?", (inc_b["incident_id"],)).fetchone()[0],
                    "RESOLVED",
                )
                shared_row = conn.execute(
                    "SELECT status, affected_node_ids_json FROM p0_fault_incidents WHERE incident_id=?", (inc_shared_id,)
                ).fetchone()
                self.assertNotEqual(shared_row["status"], "RESOLVED")
                self.assertEqual(json.loads(shared_row["affected_node_ids_json"]), ["node_B2"])

                # 3) Branch B succeeds -> now clears Branch B's own incident AND the remaining shared incident!
                res_b = fault_triage.resolve_incidents_on_success(
                    conn, rid, capability=cap, node_id="node_B1", job_id="job_B_ok", branch_id="branch_B",
                )
                self.assertIn(inc_b["incident_id"], res_b["resolved_incidents"])
                self.assertIn(inc_shared_id, res_b["resolved_incidents"])

    def test_04_isolated_blind_seat_blocks_cross_branch_pi_priority_hints_track11_item3(self):
        """Track 1.1 Item 3: PI priority/ranking hints scoped to Branch A (and unscoped ranking hints)
        MUST NOT leak into Branch B's `isolated` blind-review seat brief."""
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "blind_isolation"
            note = Path(tmp) / "candidates.md"
            note.write_text("# Candidates\n\nCand-1 and Cand-2 blind comparison.\n", encoding="utf-8")
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": ["fixture-grid@1"],
                    "input_files": [{"path": str(note), "role": "material"}],
                },
            ) as s:
                note_ref = s.materials[0]
                mod_a = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "question": "Rank candidates on Branch A.",
                        "expected_output": "Ranking A.",
                        "input_refs": [note_ref],
                        "communication": "shared",
                        "sub_budget": {"api_calls": 4, "worker_tasks": 4},
                        "operation_key": "mod-branch-a",
                    },
                    "open-a",
                )
                mod_b = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "question": "Blind independent ranking on Branch B.",
                        "expected_output": "Blind ranking B.",
                        "input_refs": [note_ref],
                        "communication": "isolated",
                        "sub_budget": {"api_calls": 4, "worker_tasks": 4},
                        "operation_key": "mod-branch-b",
                    },
                    "open-b",
                )
                branch_a = mod_a["branch_id"]

                # PI posts:
                # 1) A priority ranking hint explicitly scoped to Branch A
                # 2) An unscoped soft_preference ranking hint
                # 3) A global hard_constraint that applies to every seat
                if not s.conn.execute(
                    "SELECT 1 FROM p0_intent_main WHERE run_id=? AND thread_id<>''", (s.run_id,)
                ).fetchone():
                    intent.bind_main(s.conn, s.run_id, "test-pi-main-iso")
                main_thread = s.conn.execute(
                    "SELECT thread_id FROM p0_intent_main WHERE run_id=?", (s.run_id,)
                ).fetchone()[0]
                intent.stage_input(
                    s.conn,
                    s.run_id,
                    "pi-msg-1",
                    {
                        "kind": "change",
                        "items": [
                            {
                                "item_id": "rank_hint_a",
                                "item_type": "priority",
                                "expected_version": 0,
                                "value": {
                                    "branch_id": branch_a,
                                    "note": "SECRET_BRANCH_A_PI_RANKING: put Cand-1 first on branch A.",
                                },
                            },
                            {
                                "item_id": "global_soft_rank",
                                "item_type": "soft_preference",
                                "expected_version": 0,
                                "value": "UNSCOPED_RANK_BIAS: prefer Cand-1 over Cand-2.",
                            },
                            {
                                "item_id": "global_safety",
                                "item_type": "hard_constraint",
                                "expected_version": 0,
                                "value": {"forbidden_capabilities": ["forbidden-demo-cap@1"]},
                            },
                        ],
                    },
                )
                intent.accept_input(s.conn, s.run_id, main_thread, "t-pi-iso-1", "pi-msg-1")

                # Inspect freshly rendered briefs for Branch A (shared) vs Branch B (isolated blind)
                row_a = s.conn.execute(
                    "SELECT * FROM v62_modules WHERE module_instance_id=?", (mod_a["module_instance_id"],)
                ).fetchone()
                row_b = s.conn.execute(
                    "SELECT * FROM v62_modules WHERE module_instance_id=?", (mod_b["module_instance_id"],)
                ).fetchone()
                brief_a = v62_modules._brief(s.conn, row_a, [], [])
                brief_b = v62_modules._brief(s.conn, row_b, [], [])

                # Branch A (shared, target of rank_hint_a) sees its own Branch A PI hint + global constraint
                self.assertIn("rank_hint_a", brief_a["intent"])
                self.assertIn("global_safety", brief_a["intent"])

                # Branch B (isolated blind review) MUST have ZERO leakage of Branch A PI hint or unscoped ranking bias!
                self.assertNotIn("rank_hint_a", brief_b["intent"])
                self.assertNotIn("global_soft_rank", brief_b["intent"])
                self.assertIn("global_safety", brief_b["intent"])
                serialized_b = json.dumps(brief_b, ensure_ascii=False)
                self.assertNotIn("SECRET_BRANCH_A_PI_RANKING", serialized_b)
                self.assertNotIn("UNSCOPED_RANK_BIAS", serialized_b)

    def test_05_l2_consultation_tool_prior_shadow_observe_only_then_promoted_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "tool_prior"
            site_db = Path(tmp) / "site_rsi.db"
            note = Path(tmp) / "grid_manual.md"
            note.write_text("# Manual\n\nFor fixture-grid@1, pass n>=2 to avoid degenerate grid.\n", encoding="utf-8")
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": ["fixture-grid@1"],
                    "input_files": [{"path": str(note), "role": "material"}],
                    "feature_flags": {
                        "enable_cross_run_rsi": True,
                        "rsi_mode": "shadow",
                        "site_rsi_db_path": str(site_db),
                    },
                },
            ) as s:
                note_ref = s.materials[0]
                l1_open = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "question": "Check grid manual via L2.",
                        "expected_output": "Parameter guidance.",
                        "input_refs": [note_ref],
                        "capabilities": ["fixture-grid@1"],
                        "sub_budget": {"api_calls": 6, "worker_tasks": 5},
                        "operation_key": "l1-tp",
                    },
                    "open-l1-tp",
                )
                l1 = s.bind(l1_open["task_id"])
                l2_open = s.call(
                    l1,
                    "gx_open_module",
                    {
                        "question": "Check fixture-grid@1 parameter guidance in grid_manual.md.",
                        "expected_output": "Verified prior.",
                        "input_refs": [note_ref],
                    },
                    "open-l2-tp",
                )
                l2 = s.bind(l2_open["task_id"])
                s.call(l2, "gx_read_artifact", {"ref": note_ref}, "l2-read-man")
                l2_rep = s.call(
                    l2,
                    v62_native.REPORT,
                    {
                        "operation_key": "l2-tp-rep",
                        "status": "COMPLETE",
                        "findings": [
                            {
                                "text": "Supply an explicit operation parameter with fixture-grid@1 to avoid default fallback.",
                                "source_refs": [note_ref],
                            }
                        ],
                        "artifact_refs": [note_ref],
                        "gaps": [],
                        "next_steps": ["Pass explicit operation parameter."],
                    },
                    "l2-submit-tp",
                )
                self.assertTrue(site_db.is_file())

                # Verify recorded in `site_rsi.db` in `shadow` mode (observe-only!)
                rsi_store = cross_run_rsi.SiteRsiStore(site_db)
                sconn = cross_run_rsi._connect_site_db(site_db, create=False)
                exps = sconn.execute("SELECT * FROM rsi_experiences WHERE kind='ToolPrior'").fetchall()
                sconn.close()
                self.assertEqual(len(exps), 1)
                exp_id = exps[0]["experience_id"]
                self.assertEqual(exps[0]["status"], "shadow")
                self.assertEqual(exps[0]["capability_version"], "fixture-grid@1")
                self.assertEqual(exps[0]["source_recovery_job_id"], l2_rep["report_ref"])

                # In `shadow` mode, querying catalog logs exposure (displayed_to_seat=0) and injects ZERO hints!
                q_shadow = s.call(s.lead, v62_native.QUERY, {"reference": "fixture-grid@1"}, "q-shadow")
                self.assertNotIn("rsi_hints", q_shadow)
                trace_shadow = rsi_store.trace_chain(exp_id, 1)
                self.assertGreaterEqual(len(trace_shadow["exposures"]), 1)
                self.assertTrue(all(e["displayed_to_seat"] == 0 for e in trace_shadow["exposures"]))

                # After promoting to `active` with verified controls and rollout_mode='on', hint surfaces!
                promoted = rsi_store.promote_experience(
                    experience_id=exp_id,
                    experience_version=1,
                    target_status="active",
                    controls_verified={"positive": True, "boundary": True, "legitimate_heterogeneous": True},
                )
                self.assertEqual(promoted["status"], "active")
                match_on = rsi_store.match_hints_for_seat(
                    run_id=s.run_id,
                    task_ref="t_next",
                    seat_scope="run",
                    capability_version="fixture-grid@1",
                    input_conditions={},
                    rollout_policy={"enabled": True, "mode": "on", "site_db_path": str(site_db)},
                )
                self.assertEqual(len(match_on["hints"]), 1)
                self.assertIn("explicit operation parameter", match_on["hints"][0]["hint"])
                self.assertEqual(match_on["exposures"][0]["displayed_to_seat"], True)


if __name__ == "__main__":
    unittest.main()
