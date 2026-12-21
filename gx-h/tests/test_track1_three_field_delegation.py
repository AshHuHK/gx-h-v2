"""Track 1 Item 6 regression tests: three-field minimalist gx_open_module, headroom reservation, idempotency, and warning archival."""

import json
import tempfile
import unittest
from pathlib import Path

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from gx_core import budgets
from gx_core.capabilities import shipped
from gx_core.errors import BudgetExceeded, SchemaInvalid, ScopeDenied
from gx_core.p0 import fault_triage, intent, v62_modules, v6_jobs


class Track1ThreeFieldDelegationTests(unittest.TestCase):
    def test_01_three_field_open_creates_working_seat_and_retry_is_idempotent_zero_double_charge(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "three_field"
            note = Path(tmp) / "sample_notes.md"
            note.write_text(
                "# Sample Notes\n\n"
                "Sample Alpha yielded 1.36 mM conversion under standard buffer.\n",
                encoding="utf-8",
            )
            with ResearchStudy(
                work,
                spec_updates={
                    "capabilities": ["fixture-grid@1"],
                    "input_files": [{"path": str(note), "role": "material"}],
                },
            ) as s:
                root_budget_ref = budgets.budget_for(s.conn, run_id=s.run_id)
                minimal_args = {
                    "question": "Verify the reported conversion value for Sample Alpha from the attached note.",
                    "expected_output": "A concise cited finding quoting the verified reading and limits.",
                    "input_refs": [s.materials[0]],
                }
                first = s.call(s.lead, "gx_open_module", minimal_args, "open-minimal-1")
                self.assertEqual(first["module_id"], "ad_hoc")
                self.assertEqual(first["module_version"], "1")
                self.assertTrue(first["operation_key"].startswith("auto-mod-"))
                alloc = first["allocated_sub_budget"]
                self.assertGreaterEqual(alloc["api_calls"], 1)
                self.assertGreaterEqual(alloc["worker_tasks"], 1)

                # Lead closeout headroom is preserved on root budget
                root_after_first = budgets.state(s.conn, root_budget_ref)
                self.assertGreaterEqual(root_after_first["available"]["api_calls"], 2)
                self.assertGreaterEqual(root_after_first["available"]["worker_tasks"], 1)

                # Retry with exact same 3-field payload and DIFFERENT call_id:
                # must NOT double-open or double-charge!
                retry = s.call(s.lead, "gx_open_module", minimal_args, "open-minimal-retry-2")
                self.assertEqual(retry["module_instance_id"], first["module_instance_id"])
                self.assertEqual(retry["budget_ref"], first["budget_ref"])
                self.assertEqual(
                    s.conn.execute("SELECT count(*) FROM v62_modules WHERE run_id=?", (s.run_id,)).fetchone()[0],
                    1,
                )
                root_after_retry = budgets.state(s.conn, root_budget_ref)
                self.assertEqual(root_after_retry["reserved"], root_after_first["reserved"])
                self.assertEqual(root_after_retry["spent"], root_after_first["spent"])

                # Verify the opened seat ACTUALLY WORKS: bind, read source, submit COMPLETE report!
                worker = s.bind(first["task_id"])
                s.call(worker, "gx_read_source", {"source_ref": s.materials[0], "segment_id": "p1"}, "read-note")
                report = s.report(worker, s.materials[0], key="rep-minimal-1")
                self.assertEqual(report["status"], "COMPLETE")
                self.assertEqual(report["module_instance_id"], first["module_instance_id"])

    def test_02_insufficient_budget_gives_actionable_feedback_and_preserves_lead_closeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "tight_budget"
            tight = {
                "job_submissions": 2,
                "worker_tasks": 2,
                "cpu_seconds": 120,
                "api_calls": 2,
                "tokens": 20000,
                "gpu_jobs": 0,
                "gpu_minutes": 0,
                "wall_hours": 1,
            }
            with ResearchStudy(
                work,
                spec_updates={"run_budget": tight, "workspace_budget": tight},
            ) as s:
                with self.assertRaises(BudgetExceeded) as err:
                    s.call(
                        s.lead,
                        "gx_open_module",
                        {
                            "question": "Check the material.",
                            "expected_output": "Short note.",
                            "input_refs": [s.materials[0]],
                        },
                        "open-tight",
                    )
                details = err.exception.details
                self.assertEqual(details["reason"], "insufficient_delegation_budget")
                self.assertIn("reserved_for_lead_closeout", details)
                self.assertTrue(details.get("suggested_actions"))
                self.assertEqual(
                    s.conn.execute("SELECT count(*) FROM v62_modules WHERE run_id=?", (s.run_id,)).fetchone()[0],
                    0,
                )

    def test_03_legacy_calls_explicit_zero_quota_pi_bans_and_direct_add_node_remain_intact(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "compat_and_direct"
            mat = Path(tmp) / "grid.json"
            mat.write_text(
                json.dumps(
                    {
                        "fixture_version": "1",
                        "synthetic": True,
                        "method_id": "fixture-grid",
                        "method_version": "1",
                        "candidates": [{"candidate_id": "two", "x": 2}],
                    }
                ),
                encoding="utf-8",
            )
            with ResearchStudy(
                work,
                spec_updates={
                    "capabilities": ["fixture-grid@1"],
                    "capability_options": [{"method": shipped.GRID, "digest": shipped.pin(shipped.GRID)}],
                    "input_files": [{"path": str(mat), "role": "material"}],
                },
            ) as s:
                # 1) Legacy full 9-field call with explicit api_calls=0 still works and emits api_calls_notice
                zero_mod = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "module_id": "ad_hoc",
                        "module_version": "1",
                        "focus": "Zero-turn handback test",
                        "expected_delivery": "Handback receipt",
                        "round": 1,
                        "input_refs": [s.materials[0]],
                        "capabilities": [],
                        "sub_budget": {"api_calls": 0, "worker_tasks": 1},
                        "operation_key": "legacy-zero-quota",
                    },
                    "open-zero-legacy",
                )
                self.assertIn("api_calls_notice", zero_mod)

                # 2) Simple task can still directly dispatch add_node on Run Lead without opening a module!
                direct = s.call(
                    s.lead,
                    "gx_decide_revision",
                    {
                        "decision": {
                            "rationale": "Simple grid check does not require a delegated module; run add_node directly.",
                            "evidence_refs": [s.materials[0]],
                            "ops": [
                                {
                                    "op": "open_branch",
                                    "branch": "local:direct",
                                    "hypothesis": "Direct measurement suffices.",
                                    "alternative": "Delegate if complex.",
                                    "method_family": "fixture-grid",
                                    "discriminating_observation": "Grid score.",
                                    "stop_condition": "Job finishes.",
                                    "budget_limits": {"job_submissions": 2, "cpu_seconds": 120},
                                },
                                {
                                    "op": "add_node",
                                    "node": "local:g1",
                                    "branch": "local:direct",
                                    "capability": "fixture-grid@1",
                                    "inputs": [s.materials[0]],
                                    "parameters": {"operation": "direct"},
                                    "question": "Measure grid directly.",
                                },
                            ],
                        }
                    },
                    "direct-node",
                )
                settled = s.settle(direct["aliases"]["local:g1"])
                self.assertEqual(settled["status"], "SUCCEEDED")

                # 3) PI method ban restricts delegated module's eligible methods even with 3-field open!
                s.advance()
                lead_pre = s.next_actor("run")
                mod_before_ban = s.call(
                    lead_pre,
                    "gx_open_module",
                    {
                        "question": "Check grid option eligibility before PI ban.",
                        "expected_output": "Option eligibility check",
                        "input_refs": [s.materials[0]],
                    },
                    "open-before-ban",
                )
                self.assertNotIn("method_options", mod_before_ban["effective_grant"])
                self.assertGreaterEqual(mod_before_ban["effective_grant"]["method_option_count"], 1)
                before_grant = json.loads(
                    s.conn.execute(
                        "SELECT grant_json FROM v62_modules WHERE run_id=? AND module_instance_id=?",
                        (s.run_id, mod_before_ban["module_instance_id"]),
                    ).fetchone()[0]
                )
                self.assertIn("fixture-grid@1", before_grant.get("method_options") or {})
                before_actor = s.next_actor(mod_before_ban["scope"])
                pre_sel = s.call(
                    before_actor,
                    "gx_select_capability",
                    {"action": "enable", "method": "fixture-grid@1", "revision": 0},
                    "select-before-ban",
                )
                self.assertIn("fixture-grid@1", pre_sel["active"])
                s.call(
                    lead_pre,
                    "gx_cancel_module",
                    {
                        "module_instance_id": mod_before_ban["module_instance_id"],
                        "reason": "Finished pre-ban option check.",
                        "operation_key": "cancel-before-ban",
                    },
                    "cancel-before-ban",
                )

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
                    "pi-ban-grid",
                    {
                        "kind": "change",
                        "items": [
                            {
                                "item_id": "ban-grid",
                                "item_type": "method_ban",
                                "expected_version": 0,
                                "value": {"forbidden_capabilities": ["fixture-grid@1"]},
                            }
                        ],
                    },
                )
                intent.accept_input(s.conn, s.run_id, main_thread, "turn-ban-grid", "pi-ban-grid")
                lead2 = s.next_actor("run")
                mod_after_ban = s.call(
                    lead2,
                    "gx_open_module",
                    {
                        "question": "Review grid results without invoking banned capability.",
                        "expected_output": "Qualitative audit",
                        "input_refs": [s.materials[0]],
                    },
                    "open-after-ban",
                )
                self.assertNotIn("method_options", mod_after_ban["effective_grant"])
                after_grant = json.loads(
                    s.conn.execute(
                        "SELECT grant_json FROM v62_modules WHERE run_id=? AND module_instance_id=?",
                        (s.run_id, mod_after_ban["module_instance_id"]),
                    ).fetchone()[0]
                )
                self.assertNotIn("fixture-grid@1", after_grant.get("method_options") or {})
                self.assertEqual(
                    mod_after_ban["effective_grant"]["method_option_count"],
                    len(after_grant.get("method_options") or {}),
                )
                after_actor = s.next_actor(mod_after_ban["scope"])
                with self.assertRaises(ScopeDenied):
                    s.call(
                        after_actor,
                        "gx_select_capability",
                        {"action": "enable", "method": "fixture-grid@1", "revision": 0},
                        "select-after-ban",
                    )

    def test_04_resolved_format_warnings_archive_into_history_after_successful_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "warn_archive"
            with ResearchStudy(work) as s:
                # 1) Trigger a format warning on gx_open_module (empty question)
                with self.assertRaises(SchemaInvalid):
                    s.call(
                        s.lead,
                        "gx_open_module",
                        {"question": "   ", "expected_output": "Summary", "input_refs": [s.materials[0]]},
                        "bad-open-1",
                    )
                active_before = fault_triage.brief_incidents(s.conn, s.run_id)
                self.assertTrue(any(i.get("action_key") == "gx_open_module" for i in active_before), active_before)

                # 2) Fix and deliver valid 3-field gx_open_module -> warning leaves active & moves to history!
                opened = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "question": "Check archive entry A17.",
                        "expected_output": "Verified summary",
                        "input_refs": [s.materials[0]],
                    },
                    "good-open-1",
                )
                active_after_open = fault_triage.brief_incidents(s.conn, s.run_id)
                hist_after_open = fault_triage.brief_incident_history(s.conn, s.run_id)
                self.assertFalse(any(i.get("action_key") == "gx_open_module" for i in active_after_open))
                self.assertTrue(any(i.get("action_key") == "gx_open_module" and i.get("status") == "RESOLVED" for i in hist_after_open))

                # 3) Trigger a format warning on gx_submit_module_report, then deliver valid report -> archived!
                worker = s.bind(opened["task_id"])
                s.call(worker, "gx_read_source", {"source_ref": s.materials[0], "segment_id": "p1"}, "w-read")
                with self.assertRaises(SchemaInvalid):
                    s.call(
                        worker,
                        "gx_submit_module_report",
                        {"status": "INVALID_STATUS", "summary": "bad", "findings": [], "gaps": [], "next_steps": [], "operation_key": "bad-rep"},
                        "bad-rep-1",
                    )
                rep_action_key = f"gx_submit_module_report:{opened['scope']}"
                self.assertTrue(
                    any(i.get("action_key") == rep_action_key for i in fault_triage.brief_incidents(s.conn, s.run_id))
                )
                s.report(worker, s.materials[0], key="good-rep-1")
                self.assertFalse(
                    any(i.get("action_key") == rep_action_key for i in fault_triage.brief_incidents(s.conn, s.run_id))
                )
                self.assertTrue(
                    any(
                        i.get("action_key") == rep_action_key and i.get("status") == "RESOLVED"
                        for i in fault_triage.brief_incident_history(s.conn, s.run_id)
                    )
                )


if __name__ == "__main__":
    unittest.main()
