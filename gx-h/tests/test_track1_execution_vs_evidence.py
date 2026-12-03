"""Track 1 Item 5 regression tests: separate execution from evidence support; protect literature reports."""

import json
import tempfile
import unittest
from pathlib import Path

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from acceptance.v622.test_close import CloseStudy
from gx_core.artifacts import ArtifactService
from gx_core.p0 import (
    evidence_audit_closeout,
    research_report,
    upgrade_flags,
    v6_goal,
)
from gx_core.persistence import store


class Track1ExecutionVsEvidenceTests(unittest.TestCase):
    def test_01_literature_report_with_candidates_preserves_conclusion_and_blocks_ec4_kd_injection(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "lit_candidates"
            lit_note = Path(tmp) / "review_notes.md"
            lit_note.write_text(
                "# Literature Synthesis\n\n"
                "Smith et al. (2024) and Chen et al. (2025) report two candidate regulatory pathways "
                "governing thermostable trehalase folding.\n",
                encoding="utf-8",
            )
            with ResearchStudy(
                work,
                spec_updates={
                    "input_files": [{"path": str(lit_note), "role": "material"}],
                    "feature_flags": {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True},
                },
            ) as s:
                # Publish an ordinary literature json_report that happens to contain a "candidates" list
                assets = ArtifactService(s.conn)
                lit_json = assets.publish_bytes(
                    namespace=s.run_id,
                    rel_path="reports/literature_candidates.json",
                    kind="json_report",
                    data=json.dumps(
                        {
                            "title": "Thermostable trehalase pathway literature summary",
                            "summary": "Two literature-supported regulatory pathways were identified.",
                            "candidates": [
                                {
                                    "candidate_id": "Pathway-Alpha",
                                    "paper": "Smith et al., 2024",
                                    "finding": "Salt-bridge loop stabilizes catalytic pocket.",
                                },
                                {
                                    "candidate_id": "Pathway-Beta",
                                    "paper": "Chen et al., 2025",
                                    "finding": "C-terminal helix packing reduces thermal unfolding.",
                                },
                            ],
                        },
                        ensure_ascii=False,
                    ),
                    run_id=s.run_id,
                    actor="test",
                    provenance={"source": "literature_synthesis"},
                )

                ev_table = evidence_audit_closeout.build_evidence_table(s.conn, s.run_id)
                self.assertFalse(ev_table["summary_facts"]["has_molecular_promotion_criteria"], ev_table)
                self.assertEqual(ev_table["rows"], [])
                self.assertEqual(ev_table["ec4_independence"]["status"], "NOT_APPLICABLE")
                for row in ev_table["rows"]:
                    self.assertNotEqual(row.get("dimension"), "interface_developability_ec4")
                    self.assertNotEqual(row.get("dimension"), "experimental_binding_kd")

                conclusion = (
                    "文献综述确认了两条耐热海藻糖酶稳定调控通路（Pathway-Alpha 与 Pathway-Beta），"
                    "原结论由 Smith 2024 与 Chen 2025 两篇文献支持。"
                )
                gp = evidence_audit_closeout.enforce_evidence_grounded_presentation(
                    draft_title=None,
                    draft_summary=conclusion,
                    draft_rationale="所有结论均基于公开文献整理，不涉及分子湿实验晋级门槛。",
                    evidence_table=ev_table,
                    zh=True,
                )
                self.assertTrue(gp.get("non_molecular_native_preserved"))
                self.assertIn("Pathway-Alpha", gp["summary"])
                self.assertIn("Pathway-Beta", gp["summary"])
                self.assertNotIn("EC4", gp["summary"])
                self.assertNotIn("湿实验", gp["summary"])
                self.assertNotIn("可晋级候选数：0", gp["summary"])

                # Also verify full closeout + research_report.export()
                s.call(s.lead, "gx_read_source", {"source_ref": s.materials[0], "segment_id": "p1"}, "read-lit")
                receipt = s.call(
                    s.lead,
                    "gx_close_run",
                    {
                        "conclusion": conclusion,
                        "evidence_refs": [s.materials[0]],
                        "stop_reason": "SCIENTIFIC_COMPLETION",
                        "unresolved": ["Biochemical mutagenesis validation remains outside this literature survey."],
                    },
                    "close-lit",
                )
                self.assertEqual(receipt["outcome"], "adopted")
                cer = receipt["closeout_evidence_record"]
                self.assertEqual(cer["execution_summary"]["executed_jobs_count"], 0)
                self.assertEqual(cer["execution_summary"]["execution_status"], "no_jobs_executed")
                self.assertEqual(cer["evidence_support"]["support_class"], "literature_or_qualitative_supported")
                self.assertEqual(cer["terminal_evidence_class"], "literature_or_qualitative_supported")

                s.advance()
                exported = research_report.export(s.conn, s.run_id, s.state, {"action": "test_lit_close"})
                result_doc = json.loads(Path(exported["result"]).read_text(encoding="utf-8"))
                report_md = Path(exported["report"]).read_text(encoding="utf-8")
                self.assertFalse(result_doc["evidence_table"]["summary_facts"]["has_molecular_promotion_criteria"])
                self.assertEqual(result_doc["evidence_table"]["rows"], [])
                self.assertIn("Pathway-Alpha", report_md)
                self.assertNotIn("eval-macrocycle-interface-developability", report_md)
                self.assertNotIn("wet_lab_spr_or_itc", report_md)
                self.assertEqual(result_doc["execution_summary"]["executed_jobs_count"], 0)
                self.assertEqual(result_doc["evidence_support"]["support_class"], "literature_or_qualitative_supported")
                self.assertTrue(lit_json.artifact_ref.startswith("gxa_"))

    def test_02_zero_job_qualitative_evidence_closeout_not_forced_to_insufficient_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "zero_job_lit"
            with CloseStudy(work) as s:
                s.call(s.lead, "gx_read_artifact", {"ref": s.materials[-1]}, "read-mat")
                receipt = s.call(
                    s.lead,
                    "gx_decide_revision",
                    {
                        "decision": {
                            "mode": "amend",
                            "rationale": "Qualitative inspection of the deposited record answers the scoping question.",
                            "evidence_refs": [s.materials[-1]],
                            "stop_reason": "SCIENTIFIC_COMPLETION",
                            "ops": [
                                {
                                    "op": "close_run",
                                    "reason": "Qualitative source evidence establishes chain inventory without compute jobs.",
                                    "claim_refs": [],
                                    "unresolved": ["Quantitative coordinate RMSD was not computed."],
                                }
                            ],
                        }
                    },
                    "close-zero-job",
                )
                cer = receipt["closeout_evidence_record"]
                self.assertEqual(cer["executed_jobs_count"], 0)
                self.assertEqual(cer["execution_summary"]["execution_status"], "no_jobs_executed")
                self.assertTrue(cer["evidence_support"]["has_qualitative_or_literature_evidence"])
                self.assertEqual(cer["evidence_support"]["support_class"], "literature_or_qualitative_supported")
                self.assertEqual(cer["terminal_evidence_class"], "literature_or_qualitative_supported")
                self.assertNotEqual(cer["terminal_evidence_class"], "insufficient_evidence")

    def test_03_all_technical_failure_jobs_never_classified_as_scientific_negative(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "all_tech_fail"
            mat = Path(tmp) / "input.json"
            mat.write_text(
                json.dumps(
                    {
                        "fixture_version": "1",
                        "synthetic": True,
                        "method_id": "fixture-grid",
                        "method_version": "1",
                        "candidates": [{"candidate_id": "sample_A", "x": 2}],
                    }
                ),
                encoding="utf-8",
            )
            with ResearchStudy(
                work,
                spec_updates={
                    "capabilities": ["fixture-grid@1"],
                    "input_files": [{"path": str(mat), "role": "material"}],
                },
            ) as s:
                submitted = s.call(
                    s.lead,
                    "gx_decide_revision",
                    {
                        "decision": {
                            "rationale": "Run fixture-grid to measure sample_A.",
                            "evidence_refs": [s.materials[0]],
                            "ops": [
                                {
                                    "op": "open_branch",
                                    "branch": "local:eval",
                                    "hypothesis": "Evaluate sample_A on fixture-grid.",
                                    "alternative": "Retry or close if unavailable.",
                                    "method_family": "fixture-grid",
                                    "discriminating_observation": "Measured score.",
                                    "stop_condition": "Job settles.",
                                    "budget_limits": {"job_submissions": 2, "cpu_seconds": 120},
                                },
                                {
                                    "op": "add_node",
                                    "node": "local:run_a",
                                    "branch": "local:eval",
                                    "capability": "fixture-grid@1",
                                    "inputs": [s.materials[0]],
                                    "parameters": {"operation": "measure"},
                                    "question": "Measure sample_A.",
                                },
                            ],
                        }
                    },
                    "dispatch-a",
                )
                from gx_core.p0 import v6_jobs
                node_id = submitted["aliases"]["local:run_a"]
                # Advance through the real job admission layer so a genuine jobs row is created,
                # then settle it as a technical runtime failure (missing compiler binary / env_not_ready).
                v6_jobs.advance(s.conn, s.run_id)
                job_id = s.conn.execute("SELECT job_id FROM v6_nodes WHERE node_id=?", (node_id,)).fetchone()[0]
                self.assertIsNotNone(job_id)
                with store.transaction(s.conn):
                    s.conn.execute(
                        "UPDATE jobs SET status='FAILED', outcome_json=? WHERE job_id=?",
                        (
                            json.dumps(
                                {
                                    "failure": {
                                        "observed": "nonzero_exit",
                                        "reason_code": "env_not_ready",
                                        "message": "cc1 binary missing in runtime environment",
                                    }
                                }
                            ),
                            job_id,
                        ),
                    )
                    s.conn.execute(
                        "UPDATE v6_nodes SET status='FAILED', result_ref=NULL WHERE node_id=?",
                        (node_id,),
                    )
                    store.append_event(
                        s.conn,
                        run_id=s.run_id,
                        kind="v6.node.settled",
                        actor="runner",
                        subject_kind="node",
                        subject_id=node_id,
                        new_state="FAILED",
                        payload={
                            "node_id": node_id,
                            "job_id": job_id,
                            "status": "FAILED",
                            "failure": {
                                "reason_code": "env_not_ready",
                                "summary": "cc1 binary missing in runtime environment",
                            },
                        },
                    )
                actor = s.next_actor("run")
                close_rec = s.call(
                    actor,
                    "gx_close_run",
                    {
                        "conclusion": "The sole execution attempt failed due to a runtime environment fault; hypothesis remains unassessed.",
                        "evidence_refs": [s.materials[0]],
                        "stop_reason": "OPERATOR",
                        "unresolved": ["Fix runtime environment and re-run fixture-grid."],
                    },
                    "close-tech-fail",
                )
                cer = close_rec["closeout_evidence_record"]
                self.assertEqual(cer["executed_jobs_count"], 1)
                self.assertEqual(cer["succeeded_jobs_count"], 0)
                self.assertEqual(cer["failed_jobs_count"], 1)
                self.assertEqual(cer["technical_failure_jobs_count"], 1)
                self.assertEqual(cer["scientific_negative_jobs_count"], 0)
                self.assertEqual(cer["execution_summary"]["execution_status"], "all_jobs_failed_technically")
                self.assertFalse(cer["evidence_support"]["scientific_negative_established"])
                self.assertEqual(cer["terminal_evidence_class"], "technical_failure_unassessed")
                self.assertNotEqual(cer["terminal_evidence_class"], "executed_negative")

                s.advance()
                exported = research_report.export(s.conn, s.run_id, s.state, {"action": "test_tech_fail"})
                result_doc = json.loads(Path(exported["result"]).read_text(encoding="utf-8"))
                report_md = Path(exported["report"]).read_text(encoding="utf-8")
                self.assertEqual(result_doc["execution_summary"]["execution_status"], "all_jobs_failed_technically")
                self.assertFalse(result_doc["evidence_support"]["scientific_negative_established"])
                self.assertIn("UNASSESSED", report_md)

    def test_04_non_molecular_transit_survey_with_target_id_and_candidates_zero_molecular_pollution_track11_item5(self):
        """Track 1.1 Item 5: A non-molecular transit survey JSON carrying generic `target_id` and `candidates`
        MUST NOT trigger molecular evidence table, EC4, wet-lab Kd, or '0 candidates promotable' rewrite."""
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "transit_survey"
            note = Path(tmp) / "transit_notes.md"
            note.write_text(
                "# Urban Bus Transit Survey\n\n"
                "Corridor BRT-West ridership increased 18% after dedicated signal priority.\n",
                encoding="utf-8",
            )
            with ResearchStudy(
                work,
                spec_updates={
                    "input_files": [{"path": str(note), "role": "material"}],
                    "feature_flags": {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True},
                },
            ) as s:
                assets = ArtifactService(s.conn)
                assets.publish_bytes(
                    namespace=s.run_id,
                    rel_path="reports/transit_candidates.json",
                    kind="json_report",
                    data=json.dumps(
                        {
                            "target_id": "urban_bus_corridor_2026",
                            "summary": "Survey screening of candidate bus priority policies.",
                            "candidates": [
                                {
                                    "candidate_id": "Policy-BRT-West",
                                    "paper": "Transit Survey 2026",
                                    "verdicts": {"included_in_review": "YES"},
                                    "structure": {"section": "Table 2", "path": "/survey/brt_west.md"},
                                },
                                {
                                    "candidate_id": "Policy-Signal-Priority",
                                    "paper": "Metro Ops 2025",
                                    "verdicts": {"included_in_review": "YES"},
                                },
                            ],
                        },
                        ensure_ascii=False,
                    ),
                    run_id=s.run_id,
                    actor="test",
                    provenance={},
                )
                ev_table = evidence_audit_closeout.build_evidence_table(s.conn, s.run_id)
                self.assertFalse(ev_table["summary_facts"]["has_molecular_promotion_criteria"], ev_table)
                self.assertEqual(ev_table["rows"], [])
                self.assertEqual(ev_table["summary_facts"]["overall_gate_status"], "NON_MOLECULAR_TASK")
                self.assertEqual(ev_table["ec4_independence"]["status"], "NOT_APPLICABLE")

                conclusion = "公交调查综述表明 BRT 专用道与信号优先两项候选方案具有明确客流提升依据。"
                gp = evidence_audit_closeout.enforce_evidence_grounded_presentation(
                    draft_title=None,
                    draft_summary=conclusion,
                    draft_rationale="基于城市公交调查报告，不涉及分子结构设计。",
                    evidence_table=ev_table,
                    zh=True,
                )
                self.assertTrue(gp.get("non_molecular_native_preserved"))
                self.assertIn("BRT 专用道", gp["summary"])
                self.assertNotIn("EC4", gp["summary"])
                self.assertNotIn("Kd", gp["summary"])
                self.assertNotIn("湿实验", gp["summary"])
                self.assertNotIn("0 个候选", gp["summary"])
                self.assertNotIn("可晋级候选数：0", gp["summary"])

                s.call(s.lead, "gx_read_source", {"source_ref": s.materials[0], "segment_id": "p1"}, "read-transit")
                rec = s.call(
                    s.lead,
                    "gx_close_run",
                    {
                        "conclusion": conclusion,
                        "evidence_refs": [s.materials[0]],
                        "stop_reason": "SCIENTIFIC_COMPLETION",
                        "unresolved": [],
                    },
                    "close-transit",
                )
                self.assertEqual(rec["outcome"], "adopted")
                s.advance()
                exported = research_report.export(s.conn, s.run_id, s.state, {"action": "test_transit_close"})
                report_md = Path(exported["report"]).read_text(encoding="utf-8")
                self.assertIn("BRT 专用道", report_md)
                self.assertNotIn("EC4", report_md)
                self.assertNotIn("wet_lab_spr_or_itc", report_md)
                self.assertNotIn("可晋级候选数：0", report_md)

    def test_05_prestart_withdrawn_cancelled_job_never_scientific_negative_track11_item5(self):
        """Track 1.1 Item 5: A job withdrawn/cancelled before completion MUST NOT set
        `scientific_negative_established = True` while `scientific_negative_jobs_count == 0`."""
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "cancelled_job"
            mat = Path(tmp) / "input.json"
            mat.write_text(
                json.dumps(
                    {
                        "fixture_version": "1",
                        "synthetic": True,
                        "method_id": "fixture-grid",
                        "method_version": "1",
                        "candidates": [{"candidate_id": "sample_A", "x": 2}],
                    }
                ),
                encoding="utf-8",
            )
            with ResearchStudy(
                work,
                spec_updates={
                    "capabilities": ["fixture-grid@1"],
                    "input_files": [{"path": str(mat), "role": "material"}],
                },
            ) as s:
                submitted = s.call(
                    s.lead,
                    "gx_decide_revision",
                    {
                        "decision": {
                            "rationale": "Schedule fixture-grid job.",
                            "evidence_refs": [s.materials[0]],
                            "ops": [
                                {
                                    "op": "open_branch",
                                    "branch": "local:eval",
                                    "hypothesis": "Evaluate sample_A.",
                                    "alternative": "Withdraw if cancelled.",
                                    "method_family": "fixture-grid",
                                    "discriminating_observation": "Score.",
                                    "stop_condition": "Job settles.",
                                    "budget_limits": {"job_submissions": 2, "cpu_seconds": 120},
                                },
                                {
                                    "op": "add_node",
                                    "node": "local:run_cancel",
                                    "branch": "local:eval",
                                    "capability": "fixture-grid@1",
                                    "inputs": [s.materials[0]],
                                    "parameters": {"operation": "measure"},
                                    "question": "Measure sample_A.",
                                },
                            ],
                        }
                    },
                    "dispatch-cancel",
                )
                from gx_core.p0 import v6_jobs
                node_id = submitted["aliases"]["local:run_cancel"]
                v6_jobs.advance(s.conn, s.run_id)
                job_id = s.conn.execute("SELECT job_id FROM v6_nodes WHERE node_id=?", (node_id,)).fetchone()[0]
                self.assertIsNotNone(job_id)
                # Withdraw/cancel the job BEFORE start!
                with store.transaction(s.conn):
                    s.conn.execute("UPDATE jobs SET status='CANCELLED' WHERE job_id=?", (job_id,))
                    s.conn.execute("UPDATE v6_nodes SET status='CANCELLED', result_ref=NULL WHERE node_id=?", (node_id,))
                    store.append_event(
                        s.conn,
                        run_id=s.run_id,
                        kind="v6.node.settled",
                        actor="operator",
                        subject_kind="node",
                        subject_id=node_id,
                        new_state="CANCELLED",
                        payload={"node_id": node_id, "job_id": job_id, "status": "CANCELLED", "reason": "withdrawn_before_start"},
                    )
                actor = s.next_actor("run")
                close_rec = s.call(
                    actor,
                    "gx_close_run",
                    {
                        "conclusion": "The scheduled job was withdrawn before start; hypothesis remains unassessed.",
                        "evidence_refs": [s.materials[0]],
                        "stop_reason": "OPERATOR",
                        "unresolved": ["Re-submit job when ready."],
                    },
                    "close-after-cancel",
                )
                cer = close_rec["closeout_evidence_record"]
                self.assertEqual(cer["execution_summary"]["scientific_negative_jobs_count"], 0)
                self.assertEqual(cer["execution_summary"]["cancelled_or_withdrawn_jobs_count"], 1)
                self.assertEqual(cer["execution_summary"]["executed_jobs_count"], 0)
                self.assertFalse(cer["evidence_support"]["scientific_negative_established"])
                self.assertNotEqual(cer["terminal_evidence_class"], "executed_negative")
                self.assertEqual(cer["terminal_evidence_class"], "scheduled_compute_unexecuted")


if __name__ == "__main__":
    unittest.main()
