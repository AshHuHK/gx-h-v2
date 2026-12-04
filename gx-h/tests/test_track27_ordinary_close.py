"""A source-backed archive task closes independently of unselected conformer criteria."""
import json
from pathlib import Path
import tempfile
import unittest

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from gx_core.artifacts import ArtifactService
from gx_core.p0 import research_report, sci_verification, upgrade_flags
from tests.test_track25_consensus_families import criteria


class OrdinaryClose(unittest.TestCase):
    def test_archive_measurement_with_an_unselected_structural_rule(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        note = work / "gauge.txt"
        observation = "The north gauge measured 18.6 cm at noon."
        note.write_text(observation + "\n", encoding="utf-8")
        flags = {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True}
        study = self.enterContext(ResearchStudy(work / "study", spec_updates={
            "input_files": [{"path": str(note), "role": "material"}], "feature_flags": flags}))
        original, = study.materials
        # This archived rule is present in the Run, but was never selected for the gauge reading.
        rule = dict(criteria(2, True), divergence_adjudication_policy="conformer_scoped_unanimous")
        self.assertTrue(sci_verification.validate_science_io_document(rule)["valid"])
        aside = ArtifactService(study.conn).publish_bytes(namespace=study.run_id, run_id=study.run_id,
            rel_path="archive/other-project-rule.json", kind="gx_evaluation_criteria",
            data=json.dumps(rule), actor="test", provenance={})
        read = study.call(study.lead, "gx_read_source", {"source_ref": original, "segment_id": "p1"}, "read")
        self.assertEqual(read["text"], observation)
        extracted = study.call(study.lead, "gx_extract_evidence", {"source_ref": original, "segment_id": "p1",
            "receipt_id": read["receipt_id"], "quote": observation, "claim": observation,
            "direction": "supports", "applicability": "North gauge at noon only.",
            "confidence_basis": "The located entry gives the reading and unit."}, "extract")
        self.assertTrue(extracted["accepted"])
        refs = [original, extracted["evidence_ref"]]
        close = study.call(study.lead, "gx_close_run", {"conclusion": observation, "evidence_refs": refs,
            "stop_reason": "SCIENTIFIC_COMPLETION", "unresolved": []}, "close")
        self.assertEqual(close["outcome"], "adopted")
        study.advance()
        paths = research_report.export(study.conn, study.run_id, work, {"command": "gx-p0 research"})
        result = json.loads(Path(paths["result"]).read_text())
        page = Path(paths["report"]).read_text()
        self.assertEqual(result["goal_status"], "CLOSED")
        self.assertEqual(result["final_decision"]["rendered"]["reason"], observation)
        self.assertTrue(set(refs).issubset(result["final_decision"]["evidence_refs"]))
        self.assertNotIn(aside.artifact_ref, result["final_decision"]["evidence_refs"])
        table = result["evidence_table"]
        facts = table["summary_facts"]
        self.assertFalse(facts["has_molecular_promotion_criteria"])
        self.assertEqual(facts["unassessed_dimensions"], [])
        self.assertEqual(facts["overall_gate_status"], "NON_MOLECULAR_TASK")
        self.assertEqual(table["ec4_independence"]["status"], "NOT_APPLICABLE")
        self.assertEqual(result["molecule_adjudications"], [])
        self.assertTrue(result["grounded_presentation"]["non_molecular_native_preserved"])
        self.assertIn(observation, page)
        for unrelated in ("EC4", "SPR/ITC", "promotable", "conformer_scoped_unanimous"):
            self.assertNotIn(unrelated, page)
