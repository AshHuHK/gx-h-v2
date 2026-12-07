"""Exercise review-context and panel withdrawal through the signed enzyme workers."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.p0 import v62_sources
from gx_core.persistence import store
from tests import test_epistasis_bound_dependencies as epistasis
from tests import test_review_claim_dependencies as activity


def context_run():
    case = activity.ReviewClaimDependencies()
    context = activity._nth1_context_doc()
    method = "catapro-activity@2"
    context["training_overlap_evidence"] = {method: {
        "status": "verified_disjoint", "evidence_sources": ["archived split audit, record 12"]}}
    try:
        with patch.object(activity, "_nth1_context_doc", return_value=context):
            case.study()
        ref = case.refs["review_context"]
        assets = ArtifactService(case.db)
        blob = assets.read_bytes(ref)
        sid = v62_sources.persist_index(case.db, case.run, ref, assets.describe(ref)["sha256"],
            "context.json", "json", len(blob), {}, v62_sources.document_index(blob, "json"))
        before, _ = case.close()
        with store.transaction(case.db):
            store.transition(case.db, machine="source", subject_id=sid, to_state="RETRACTED", actor="auditor")
        after, md = case.export()
        return before, after, md.read_text()
    finally:
        case.doCleanups()


class EnzymeEndpointSources(unittest.TestCase):
    def test_review_context_withdrawal_only_invalidates_the_supported_overlap(self):
        before, after, md = context_run()
        old, = before["enzyme_formal_summary"]["reviews"]
        new, = after["enzyme_formal_summary"]["reviews"]
        before_audits = old["training_overlap_by_method"]
        after_audits = new["training_overlap_by_method"]
        affected = "catapro-activity@2"
        self.assertEqual(before_audits[affected]["status"], "verified_disjoint")
        self.assertEqual(after_audits[affected], {"status": "UNASSESSED", "reason_code": "SOURCE_RETRACTED"})
        self.assertEqual({k:v for k,v in after_audits.items() if k != affected},
                         {k:v for k,v in before_audits.items() if k != affected})
        self.assertNotIn("training overlap verified_disjoint", md)
        self.assertIn(affected + " · training overlap UNASSESSED", md)

    def test_panel_withdrawal_removes_pair_distance(self):
        with tempfile.TemporaryDirectory() as tmp:
            before, before_md, packet, after, md, _ = epistasis.exercise(Path(tmp), 4, "panel")
        old, = before["enzyme_formal_summary"]["epistasis_reviews"][0]["quads"]
        new, = after["enzyme_formal_summary"]["epistasis_reviews"][0]["quads"]
        self.assertEqual(old["min_pair_distance_angstrom"], 4.2)
        self.assertIsNone(new["min_pair_distance_angstrom"])
        self.assertEqual(new["panel_reason_code"], "SOURCE_RETRACTED")
        self.assertEqual(packet["brief"][0]["quads"][0], new)
        self.assertIn("min_pair_distance_angstrom | 4.2 Å", before_md)
        self.assertIn("min_pair_distance_angstrom | UNASSESSED (SOURCE_RETRACTED)", md)


if __name__ == "__main__":
    unittest.main()
