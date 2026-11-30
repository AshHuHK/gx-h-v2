"""Verify parent selection across the retained S288C mining and assay reports."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

LIVE = Path(__file__).resolve().parent / "trehalase_design/live"
HARNESS = LIVE.parents[3] / "gx-h"
PACKAGE = HARNESS / "plugins/installed/org.gx.food-trehalase-design/1.0.0"


class TrehalaseParentSelection(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.output = self.work / "selected"
        spec = json.loads((PACKAGE / "methods/parent.json").read_bytes())
        self.entry = PACKAGE / spec["entry_script"]
        literature, parents, structure, contract = (
            Path(p.replace("{harness}", str(HARNESS))) for p in spec["manifest"]["required_data"]
        )
        self.inputs = {
            "shortlist": LIVE / "glycosidase-yeast-shortlist-report.json",
            "rerank": LIVE / "enzyme-ezhit-report.json",
            "thermal": LIVE / "enzyme-thermal-evidence-report.json",
            "conditions": LIVE / "conditions.json",
            "literature": literature, "parents": parents, "structure": structure, "contract": contract,
        }

    def run_selector(self):
        args = [sys.executable, "-I", "-B", self.entry, "--out", self.output]
        for role, path in self.inputs.items():
            args.extend(["--" + role, path])
        return subprocess.run(args, capture_output=True, text=True, timeout=30)

    def replace_input(self, role, document):
        path = self.work / (role + ".json")
        path.write_text(json.dumps(document))
        self.inputs[role] = path

    def test_selects_actual_neutral_parent_and_emits_its_coordinates(self):
        result = self.run_selector()
        self.assertEqual(result.returncode, 0, result.stderr)
        parent = json.loads((self.output / "parent.json").read_bytes())
        self.assertEqual((parent["accession"], parent["n_candidates_examined"]), ("P32356", 3))
        self.assertEqual((self.output / "structure.pdb").read_bytes(), self.inputs["structure"].read_bytes())

    def test_rejects_thermal_evidence_for_another_reranking(self):
        # The accessions still agree after the reranking artifact changes.
        rerank = json.loads(self.inputs["rerank"].read_bytes())
        rerank["ranking"][0]["EZHit_probability"] *= 0.999
        self.replace_input("rerank", rerank)
        result = self.run_selector()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("this exact reranking", result.stderr)
        self.assertFalse((self.output / "parent.json").exists())

    def test_preferred_unmapped_candidate_does_not_fall_back_to_nth1(self):
        # Counterfactual: an isoform-specific purified Nth2 assay satisfies both criteria.
        literature = json.loads(self.inputs["literature"].read_bytes())
        literature["entries"]["P35172"]["preparation"] = "purified_protein"
        self.replace_input("literature", literature)
        thermal = json.loads(self.inputs["thermal"].read_bytes())
        nth2 = next(r for r in thermal["candidates"] if r["accession"] == "P35172")
        nth2["activity_support"] = "assayed_sequence"
        nth2["n_observations"] += 1
        nth2["n_at_target_rate_observations"] = 1
        nth2["activity_evidence"] = [{"source": "counterfactual test", "activity_support": "assayed_sequence",
                                      "temperature_c": 60, "ph": 7, "value": 1, "unit": "s^-1"}]
        self.replace_input("thermal", thermal)
        result = self.run_selector()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Selected P35172 has no registered structure", result.stderr)
        self.assertFalse((self.output / "structure.pdb").exists())
