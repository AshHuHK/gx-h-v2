import hashlib
import json
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

import gemmi
import gx_struct_math as sm
from gx_core.p0 import consumption_gate as gate
from gx_core.p0 import sci_verification as verify


FIXTURES = Path(__file__).parent / "fixtures" / "phase1_portable"


class ScopedStructureTests(unittest.TestCase):
    def test_backbone_projection_preserves_only_the_expected_absence(self):
        for purpose, missing, expected in (
            (gate.PURPOSE_BACKBONE, ["all_atom_sidechains"], "BACKBONE_ONLY_ELIGIBLE"),
            (gate.PURPOSE_GENERAL, ["all_atom_sidechains"], "INELIGIBLE_UNASSESSED"),
            (gate.PURPOSE_BACKBONE, ["all_atom_sidechains", "schema_validation"], "INELIGIBLE_UNASSESSED"),
        ):
            row = {"eligibility_status": "BACKBONE_ONLY_ELIGIBLE", "downstream_purpose": purpose,
                   "missing_dimensions_json": json.dumps(missing)}
            with self.subTest(purpose=purpose, missing=missing):
                self.assertEqual(gate._merge_eligibility_group([row])["eligibility_status"], expected)

    def test_closure_on_other_preflight_chain_does_not_propagate(self):
        report = {"expected_chains": {"A": {"cyclic": False}, "P": {"cyclic": True, "cyclic_period": 8}}}
        for chain, expected in (("A", False), ("P", True)):
            self.assertEqual(verify._resolve_closure_requirement(
                "read-geometry@1", {}, {}, None, report, chain_id=chain)[1], expected)

    def test_preparation_preserves_linear_and_cyclic_target_identity(self):
        for source, ring in [(FIXTURES / "1qys/1qys.cif", False), (FIXTURES / "6ben/6BEN.cif", True)]:
            with self.subTest(source=source.name), tempfile.TemporaryDirectory() as tmp:
                parsed = sm.parse_structure_file(source)
                chain, = parsed.chains.values()
                name = "prepared-target.cif"
                sha = hashlib.sha256(source.read_bytes()).hexdigest()
                spec = json.loads((FIXTURES / "6eqe/target-spec.json").read_bytes())
                spec["structure"].update(artifact_ref=name, sha256=sha)
                spec["entities"] = [{"chain": chain.chain_id, "role": "target"}]
                if ring:
                    spec["entities"][0]["sequence"] = chain.sequence
                spec_path = Path(tmp) / "target-spec.json"
                spec_path.write_text(json.dumps(spec))
                receipt = verify.verify_staged_job_outputs(
                    conn=None, run_id="run", job_id="job", capability="macrocycle-target-prep@5", admission=None,
                    staged_files={name: (source, sha), "target-spec.json": (
                        spec_path, hashlib.sha256(spec_path.read_bytes()).hexdigest())},
                    staged_docs={"target-spec.json": spec},
                )
                struct, = receipt["layer3_coordinate_recomputation"]["structures"]
                self.assertTrue(receipt["schema_validation"]["valid"])
                self.assertEqual((struct["receptor_chain"], struct["ligand_chain"]), (chain.chain_id, None))
                self.assertEqual(struct["cyclic_required"], ring)
                if ring:
                    self.assertGreater(struct["closure"]["matching_struct_conn_count"], 0)

    def test_original_connection_requires_an_original_record_at_the_measured_endpoints(self):
        source = sm.parse_structure_file(FIXTURES / "6ben/6BEN.cif")
        chain, = source.chains
        annotated = replace(source, struct_conns=[
            replace(row, details="GX_DERIVED_CLOSURE_ANNOTATION") for row in source.struct_conns
        ])
        original = sm.check_specified_closure(source, chain)
        derived = sm.check_specified_closure(annotated, chain)
        self.assertEqual(original["bond_length_angstrom"], derived["bond_length_angstrom"])
        self.assertGreater(original["matching_original_struct_conn_count"], 0)
        self.assertEqual(derived["matching_original_struct_conn_count"], 0)
        # Remove the deposited coordinate while keeping the identity in the original bond record.
        doc = gemmi.cif.read_file(str(FIXTURES / "6ben/6BEN.cif"))
        last = source.chain(chain).residues[-1]
        sites = doc.sole_block().find("_atom_site.", ["auth_asym_id", "auth_seq_id", "label_atom_id", "Cartn_x"])
        for site in sites:
            if (site[0], site[1], site[2]) == (last.auth_asym_id, str(last.auth_seq_id), "C"):
                site[3] = "?"
        missing_coordinate = sm.check_specified_closure(sm.parse_structure_text(doc.as_string()), chain)
        self.assertEqual(missing_coordinate["verdict"], "UNASSESSED")
        self.assertGreater(missing_coordinate["matching_original_struct_conn_count"], 0)

    def test_independent_refutation_survives_an_applicability_correction_and_later_grant(self):
        row = {"job_id": "j", "receipt_artifact_ref": "original", "receipt_sha256": "old",
               "eligibility_status": "INELIGIBLE_REJECTED", "reason": "old role"}
        physical = dict(row, reason="locked_receptor_mutated(1)")
        reviewed = dict(row, receipt_artifact_ref="review", receipt_sha256="new", eligibility_status="ELIGIBLE",
                        scope_correction_json=json.dumps({"prior_receipt_ref": "original", "prior_receipt_sha256": "old",
                                                         "prior_reason": "old role"}))
        self.assertEqual(gate._merge_eligibility_group([row, reviewed])["eligibility_status"], "ELIGIBLE")
        self.assertEqual(gate._merge_eligibility_group([row, physical, reviewed])["reason"], physical["reason"])

    def test_candidate_and_conformer_measurements_follow_declared_outputs_in_either_order(self):
        cohort = json.loads((FIXTURES / "6eqe/rfd4/candidate-cohort.json").read_bytes())
        candidates = cohort["candidates"][:2]
        # Two evaluated outputs share one upstream backbone. Only the evaluated
        # coordinates identify a member and its local experimental settings.
        shared_parent = candidates[0]["evaluation_lineage"]["input_structure_sha256"]
        staged = {}
        expected = {}
        for candidate in candidates:
            member, = candidate["conformer_members"]
            for record in (candidate, member):
                self.assertEqual(record["evaluation_lineage"]["input_structure_sha256"], shared_parent)
            ref = member["structure"]["artifact_ref"]
            path = FIXTURES / "6eqe/rfd4" / ref
            sha = hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertEqual(sha, member["conformer_structure_sha256"])
            staged[ref] = (path, sha)
            expected[sha] = (member["member_id"], candidate["raw_measurements"]["closure_bond_length_angstrom"])
        for order in (candidates, list(reversed(candidates))):
            with tempfile.TemporaryDirectory() as tmp:
                doc = {**cohort, "candidates": order}
                bundle = Path(tmp) / "candidate-cohort.json"
                bundle.write_text(json.dumps(doc))
                files = {**staged, bundle.name: (bundle, hashlib.sha256(bundle.read_bytes()).hexdigest())}
                receipt = verify.verify_staged_job_outputs(
                    conn=None, run_id="run", job_id="job", capability="rfd4-macrocycle-design@1", admission=None,
                    staged_files=files, staged_docs={bundle.name: doc},
                )
                self.assertTrue(receipt["schema_validation"]["valid"])
                structures = receipt["layer3_coordinate_recomputation"]["structures"]
                self.assertEqual({s["sha256"] for s in structures}, set(expected))
                for item in structures:
                    sha = item["sha256"]
                    self.assertTrue(item["parse_ok"])
                    self.assertEqual(item["topology_evidence"]["raw_model_connectivity"]["annotated_structure_sha256"], sha)
                    self.assertAlmostEqual(item["closure"]["bond_length_angstrom"], expected[sha][1], places=4)
                rows = [r for r in receipt["consumption_eligibility"] if r["structure_sha256"] in expected]
                self.assertEqual({(r["structure_sha256"], r["member_id"], r["downstream_purpose"]) for r in rows},
                                 {(sha, member, purpose) for sha, (member, _) in expected.items()
                                  for purpose in (gate.PURPOSE_BACKBONE, gate.PURPOSE_GENERAL)})
