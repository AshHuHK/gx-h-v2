"""Exercise the released Boltz consumer on archived coordinates without running a model."""
import contextlib
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml


GX = Path(__file__).resolve().parents[1]
SCRIPT = GX / "plugins/installed/org.gx.macrocycle-cofold-eval/1.3.1/job-scripts/boltz2_cofold_eval.py"
ARCHIVE = GX / "tests/fixtures/phase1_portable/6eqe"


@unittest.skipUnless(importlib.util.find_spec("gemmi"), "The Boltz plugin uses Gemmi from its scientific environment")
class BoltzRequestIdentity(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("boltz_request_plugin", SCRIPT)
        self.plugin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.plugin)
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.parent_file = ARCHIVE / "rfd4/candidate-cohort.json"
        self.parent = json.loads(self.parent_file.read_bytes())
        self.by_length = {len(c["sequence"]): c for c in self.parent["candidates"]}

    def original(self, candidate):
        return ARCHIVE / "rfd4" / candidate["structure"]["artifact_ref"]

    def test_serialized_requests_match_independent_declarations_in_either_order(self):
        candidates = self.parent["candidates"]
        for ordered in (candidates, list(reversed(candidates))):
            for cand in ordered:
                path = self.original(cand)
                chains, _ = self.plugin.parse_structure(path)
                seq = "".join(r["aa1"] for r in chains["P"])
                key = "head_tail:" + self.plugin.duval_least_rotation(seq)
                parent = self.plugin.match_upstream_candidate(
                    {**self.parent, "candidates": ordered}, self.plugin.sha256_file(path), key)
                _, text, _, _ = self.plugin.plan_boltz2_request_and_modifications(
                    fold_mode="complex", target_chains=["A"], input_chains=chains, binder_chain="P",
                    chemistry="head_to_tail_amide", explicit_bonds=[], mols_dir=self.temp)
                observed = self.plugin.audit_serialized_binder(text, "P", parent, chains["P"])
                self.assertEqual((observed["parent_member_id"], observed["serialized_sequence"], observed["status"]),
                                 (cand["candidate_id"], cand["sequence"], "MATCH"))
                self.assertEqual(observed["input_ca_count"], len(cand["sequence"]))
                standalone = self.plugin.audit_serialized_binder(text, "P", None, chains["P"])
                self.assertEqual(standalone["status"], "UNASSESSED")
                changed_parent = {**parent, "declared_sequence": "A" * len(seq)}
                self.assertEqual(self.plugin.audit_serialized_binder(text, "P", changed_parent, chains["P"])["status"],
                                 "MISMATCH")
                member = cand["conformer_members"][0]
                conflicting = {**cand, "conformer_members": [{**member, "sequence": "A" * len(seq)}]}
                bound = self.plugin.match_upstream_candidate(
                    {"candidates": [conflicting]}, self.plugin.sha256_file(path), key, member["member_id"])
                self.assertEqual(self.plugin.audit_serialized_binder(text, "P", bound, chains["P"])["status"],
                                 "MISMATCH")

    def test_twelve_residues_remain_in_request_with_zero_paired_ca_and_no_pose_measurement(self):
        import gemmi
        cand = self.by_length[12]
        unmodified = self.original(cand)
        doc = gemmi.cif.read(str(unmodified))
        table = doc.sole_block().find_mmcif_category("_atom_site.")
        tags = list(table.tags)
        chain = tags.index("_atom_site.auth_asym_id")
        atom = tags.index("_atom_site.label_atom_id")
        for i in reversed(range(len(table))):
            if table[i][chain] == "P" and table[i][atom] == "CA":
                table.remove_row(i)
        path = self.temp / "missing-ca.cif"
        doc.write_file(str(path))
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        # This test conformer has the archived residue declaration and fresh coordinate bytes.
        parent_file = self.temp / "cohort.json"
        member = cand["conformer_members"][0]
        member["evaluation_lineage"]["raw_structure_sha256"] = digest
        member["structure"]["sha256"] = member["conformer_structure_sha256"] = digest
        parent_file.write_text(json.dumps(self.parent))
        cache = self.temp / "cache"
        (cache / "mols").mkdir(parents=True)
        for name in ("mols.tar", "boltz2_conf.ckpt", "boltz2_aff.ckpt"):
            (cache / name).touch()
        out = self.temp / "out"
        argv = list(map(str, [SCRIPT, "--structure", path, "--parent-cohort", parent_file,
                      "--target-spec", ARCHIVE / "target-spec.json", "--boltz-cache", cache, "--boltz-bin", SCRIPT,
                      "--mode", "complex", "--binder-chain", "P", "--seed", 0, "--recycling-steps", 1,
                      "--sampling-steps", 1, "--diffusion-samples", 1, "--out", out]))

        def substitute_coordinates_for_model(args, **kwargs):
            yaml_path = Path(args[args.index("predict") + 1])
            proteins = [x["protein"] for x in yaml.safe_load(yaml_path.read_bytes())["sequences"]]
            self.assertEqual(next(x["sequence"] for x in proteins if x["id"] == "P"), cand["sequence"])
            shutil.copyfile(unmodified, yaml_path.parent / "cofold_input_model_0.cif")
            return 0

        with patch.object(sys, "argv", argv), patch.object(self.plugin.subprocess, "call",
                side_effect=substitute_coordinates_for_model) as prediction, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.plugin.main(), 0)
        self.assertEqual(prediction.call_count, 1)
        metrics = json.loads((out / "interface-metrics.json").read_bytes())
        self.assertEqual(metrics["parent_request_identity"]["status"], "MATCH")
        self.assertEqual(metrics["binder_coordinate_coverage"], {
            "same_sequence": True, "residue_count": 12, "input_ca_count": 0, "refolded_ca_count": 12,
            "paired_ca_count": 0})
        self.assertIsNone(metrics["raw_measurements"]["complex_binder_pose_rmsd_angstrom"])
        self.assertEqual(metrics["verdicts"]["pose_preservation_verdict"], "UNKNOWN")
