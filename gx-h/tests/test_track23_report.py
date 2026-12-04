import json
import tempfile
import unittest
from pathlib import Path

from acceptance.v622.test_close import CloseStudy
from gx_core.artifacts import ArtifactService
from gx_core.p0 import evidence_audit_closeout as audit, research_page


class ReportEvidence(unittest.TestCase):
    def test_archived_structure_is_inventory_without_promotion_or_evaluation(self):
        with tempfile.TemporaryDirectory() as tmp, CloseStudy(Path(tmp)) as study:
            receipt = ArtifactService(study.conn).publish_bytes(
                namespace=study.run_id, rel_path="inventory.json", kind="json_report",
                data=json.dumps({"candidates": [{"candidate_id": "S1", "structure": {"path": "archive/s1.cif"}}]}),
                run_id=study.run_id, actor="test", provenance={})
            table = audit.build_evidence_table(study.conn, study.run_id)
            self.assertFalse(table["summary_facts"]["has_molecular_promotion_criteria"])
            self.assertEqual(table["evaluation_records"], [])
            self.assertEqual(table["molecule_adjudications"], [])
            page = audit.render_evidence_table_markdown(table)
            self.assertIn("S1", page)
            self.assertIn("archive/s1.cif", page)
            self.assertIn(receipt.artifact_ref, page)
            for wrong in ("可晋级", "EC4", "Kd"):
                self.assertNotIn(wrong, page)

    def test_zero_measurements_drive_first_paragraph_without_editing_lead_analysis(self):
        claim = "该变体已通过实验证实。"
        result = dict(goal="酵母酶研究", materials=[], jobs=[], claims=[], predictions=[], decisions=[], reports=[],
                      post_read_actions=[], rejected_decisions=[], revisions=[],
                      closure={"decision_ref": "d", "committed_event": 1, "closed_event": 2, "operation": {"unresolved": []}},
                      final_decision={"rendered": {"reason": claim, "rationale": "待补测", "unresolved": []}, "evidence_refs": []},
                      enzyme_formal_summary={"grounded_summary": "目标工况实测 0/3（UNASSESSED）。",
                                            "reviews": [], "epistasis_reviews": [], "literature_attributions": []})
        page = research_page.page(result)
        first = page.split("## ", 1)[0]
        self.assertIn("实测 0/3", first)
        self.assertNotIn(claim, first)
        self.assertIn(claim, page)
