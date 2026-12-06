"""A candidate claim can be unaudited even when its diagnostic file is readable."""
import json
from pathlib import Path
import unittest

from gx_core.p0 import evidence_audit_closeout as audit, research_report, upgrade_flags, v6_jobs
from tests.test_wave3_integrated_upgrade import _attach_run_flags, _insert_published_json_artifact, _open_fresh_study


class DiagnosticPresentation(unittest.TestCase):
    def test_unattributed_candidate_remains_diagnostic_after_claim_and_export(self):
        study, work = _open_fresh_study(self, run_key="unattributed-cohort", goal="复核候选结构的计算证据。")
        _attach_run_flags(study.conn, study.run_id, {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True})
        ref = _insert_published_json_artifact(study.conn, study.run_id, filename="candidate.json",
            kind="gx_candidate_cohort", payload={"schema": "gx.candidate_cohort/1", "candidates": [{
                "candidate_id": "S1", "raw_measurements": {"complex_binder_pose_rmsd_angstrom": 1.7},
                "scores": [{"metric": "complex_binder_pose_rmsd_angstrom", "value": 1.7, "unit": "angstrom"}],
            }]})
        claim = "该候选已证实高亲和力。"
        before = audit.build_evidence_table(study.conn, study.run_id)
        cautious = audit.enforce_evidence_grounded_presentation(draft_title=None, draft_summary="建议补测。",
            draft_rationale="", evidence_table=before)
        self.assertFalse(cautious["overclaim_detected"])
        refs = [m["artifact_ref"] for m in study.brief(study.lead)["materials"]]
        receipt = study.call(study.lead, "gx_close_run", {"conclusion": claim, "evidence_refs": refs,
            "unresolved": [], "stop_reason": "SCIENTIFIC_COMPLETION"}, "close")
        self.assertEqual(receipt["closeout_audit"]["wait_ms"], 0)
        v6_jobs.advance(study.conn, study.run_id)
        paths = research_report.export(study.conn, study.run_id, work, {})
        result = json.loads(Path(paths["result"]).read_bytes())
        self.assertEqual(result["molecule_adjudications"], [])
        self.assertEqual(result["promotable_candidates"], [])
        measurements = result["report_view"]["measurements"]
        self.assertTrue(measurements)
        self.assertEqual([r["source_artifact_ref"] for r in measurements], [ref] * len(measurements))
        for row in measurements:
            self.assertIn("ORIGIN_UNPROVEN", row["adjudication_exclusion"])
            self.assertFalse(row["affects_promotion"])
        self.assertEqual(result["report_view"]["metrics"], [])
        self.assertEqual(result["report_view"]["interpretation"]["conclusion"], claim)
        self.assertEqual(result["grounded_presentation"]["overclaim_findings"], [])
        self.assertEqual(result["grounded_presentation"]["summary"], cautious["summary"])
        formal, interpretation = Path(paths["report"]).read_text().split("## 分析与依据 · Lead 解读", 1)
        self.assertNotIn(claim, formal)
        self.assertIn("UNASSESSED", formal)
        self.assertIn(claim, interpretation)

    def test_quality_check_without_candidate_measurements_keeps_its_native_presentation(self):
        table = {"summary_facts": {"has_molecular_promotion_criteria": False},
                 "rows": [{"eval_role": "candidate_eval", "dimension": "file_integrity", "status": "MET"}]}
        presentation = audit.enforce_evidence_grounded_presentation(draft_title=None,
            draft_summary="文件完整性全面验证通过。", draft_rationale="", evidence_table=table)
        self.assertFalse(presentation["overclaim_detected"])
        self.assertNotIn("UNASSESSED", presentation["summary"])
