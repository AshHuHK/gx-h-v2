"""A delivered extract may be cited and watched without becoming a graph material."""
import tempfile
import unittest
from pathlib import Path

from acceptance.v62a.interleavings_fixture import QUALITY, branch
from gx_core.errors import ScopeDenied
from tests.test_v62_modules_publication import Scenario, draft


class DecisionCitationUses(unittest.TestCase):
    def test_watch_and_citation_do_not_grant_a_node_input(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        note = work / "record.txt"
        note.write_text("The station recorded a rise in water level.")
        study = self.enterContext(Scenario(work / "study", spec_updates={
            "research_effort": "deep", "research_modules": ["scholarly_investigation@1"],
            "plugins": ["org.gx.scholarly-sources@1.0.0", "org.gx.protein@0.2.0"],
            "capabilities": [QUALITY], "evidence_policy": "gx.evidence/6.2.4",
            "input_files": [{"path": str(note), "role": "literature"}]}))
        lead = study.lead
        segment = {"source_ref": study.materials[0], "segment_id": "p1"}
        read = study.call(lead, "gx_read_source", segment, "read")
        extraction = study.call(lead, "gx_extract_evidence", dict(
            segment, receipt_id=read["receipt_id"], claim=read["text"], quote=read["text"],
            direction="supports", applicability="This station.", confidence_basis="The record names the change."),
            "extract")
        ref = extraction["evidence_ref"]
        watches = [{"event": "evidence_added", "subject_ref": ref}]
        node = study.node(lead, "count", input_ref=ref, branch_id="local:counting")
        request = draft(branch("counting"), node, watches=watches, evidence=[ref])
        with self.assertRaises(ScopeDenied) as denied:
            study.call(lead, "gx_decide_revision", {"decision": request}, "as-input")
        self.assertEqual(denied.exception.details["input_index"], 0)
        self.assertFalse(study.rows("SELECT 1 FROM jobs WHERE run_id=?", study.run_id))
        accepted = study.call(lead, "gx_decide_revision", {"decision": draft(watches=watches, evidence=[ref])},
                              "as-watch")
        self.assertTrue(accepted["decision_ref"])
