"""Release CPU controls for the serialized model request and chain-scoped closure worker."""
from contextlib import redirect_stdout
from copy import deepcopy
import hashlib
import importlib.util
import io
import json
import math
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from gx_core.p0.handoff_adapters import adapt_output_document_for_validation
from gx_core.p0.sci_verification import validate_science_io_document


GX = Path(__file__).resolve().parents[1]
FIXTURES = GX / "tests/fixtures/phase1_portable"
BOLTZ = GX / "plugins/installed/org.gx.macrocycle-cofold-eval/1.3.2/job-scripts/boltz2_cofold_eval.py"
CLOSURE = GX / "plugins/installed/org.gx.macrocycle-closure/1.0.2/job-scripts/closure_check.py"


def module_at(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Identical author number ranges in A and P, independently positioned closing atoms.
TWO_CHAINS = """data_pair
loop_
_atom_site.group_PDB
_atom_site.id
_atom_site.type_symbol
_atom_site.label_atom_id
_atom_site.label_comp_id
_atom_site.label_asym_id
_atom_site.label_seq_id
_atom_site.auth_asym_id
_atom_site.auth_seq_id
_atom_site.Cartn_x
_atom_site.Cartn_y
_atom_site.Cartn_z
ATOM 1 N N ALA A 1 A 1 3.000 5 1
ATOM 2 C CA ALA A 1 A 1 4.000 5 1
ATOM 3 C CA GLY A 2 A 2 1.200 5 1
ATOM 4 C C GLY A 2 A 2 0.000 5 1
ATOM 5 N N ALA P 1 P 1 1.346 3 1
ATOM 6 C CA ALA P 1 P 1 2.200 3 1
ATOM 7 C CA GLY P 2 P 2 1.800 4 1
ATOM 8 C C GLY P 2 P 2 0.000 3 1
#
loop_
_struct_conn.id
_struct_conn.conn_type_id
_struct_conn.ptnr1_auth_asym_id
_struct_conn.ptnr1_auth_seq_id
_struct_conn.ptnr1_label_comp_id
_struct_conn.ptnr1_label_atom_id
_struct_conn.ptnr2_auth_asym_id
_struct_conn.ptnr2_auth_seq_id
_struct_conn.ptnr2_label_comp_id
_struct_conn.ptnr2_label_atom_id
edge_p covale P 2 GLY C P 1 ALA N
"""
EDGE_A = "edge_a covale A 2 GLY C A 1 ALA N\n"


class DeclaredConsumerPreflight(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_boltz_request_conflict_stops_before_model_and_cites_both_inputs(self):
        worker = module_at(BOLTZ)
        fixture = FIXTURES / "6eqe"
        original = json.loads((fixture / "rfd4/candidate-cohort.json").read_bytes())
        cohort, _ = adapt_output_document_for_validation("rfd4-macrocycle-design@1", "candidate-cohort.json", original)
        candidate = cohort["candidates"][0]
        from Bio.PDB import MMCIFParser, PDBIO
        source = fixture / "rfd4" / candidate["structure"]["artifact_ref"]
        structure = self.tmp / "conformer.pdb"
        writer = PDBIO()
        writer.set_structure(MMCIFParser(QUIET=True).get_structure("archived", source))
        for atom in writer.structure.get_atoms():
            if not math.isfinite(atom.get_bfactor()):
                atom.set_bfactor(0.0)
        writer.save(str(structure))
        digest = hashlib.sha256(structure.read_bytes()).hexdigest()
        member = candidate["conformer_members"][0]
        candidate["structure"].update(artifact_ref=structure.name, sha256=digest)
        member["structure"].update(artifact_ref=structure.name, sha256=digest)
        member["conformer_structure_sha256"] = digest
        member["evaluation_lineage"]["raw_structure_sha256"] = digest
        cache = self.tmp / "cache"
        (cache / "mols").mkdir(parents=True)
        for name in ("mols.tar", "boltz2_conf.ckpt", "boltz2_aff.ckpt"):
            (cache / name).touch()
        derived = self.tmp / "different-molecule.pdb"
        first = next(writer.structure[0]["P"].get_residues())
        first.resname = "ALA" if first.resname != "ALA" else "GLY"
        writer.save(str(derived))
        for mode in ("mismatch", "match", "cyclic_rotation", "standalone", "derived"):
            with self.subTest(mode=mode):
                case = deepcopy(cohort)
                if mode == "mismatch":
                    seq = candidate["sequence"]
                    case["candidates"][0]["sequence"] = ("A" if seq[0] != "A" else "G") + seq[1:]
                if mode == "cyclic_rotation":
                    seq = candidate["sequence"]
                    case["candidates"][0]["sequence"] = seq[1:] + seq[:1]
                self.assertTrue(validate_science_io_document(case)["valid"])
                parent = self.tmp / (mode + ".json")
                parent.write_text(json.dumps(case))
                out = self.tmp / mode
                argv = [BOLTZ, "--structure", (derived if mode == "derived" else structure), "--target-spec", fixture / "target-spec.json",
                        "--boltz-cache", cache, "--boltz-bin", BOLTZ, "--mode", "complex", "--binder-chain", "P",
                        "--seed", 0, "--recycling-steps", 1, "--sampling-steps", 10, "--diffusion-samples", 1, "--out", out]
                if mode not in ("standalone", "derived"):
                    argv.extend(["--parent-cohort", parent])
                # The dependency parser and prediction are external boundaries. The worker uses its
                # own real structure reader, parent binding, serialized YAML and identity comparison.
                with patch.object(sys, "argv", list(map(str, argv))), patch.object(
                        worker, "verify_boltz_input_parse_graph", return_value={}), patch.object(
                        worker.subprocess, "call", return_value=41) as prediction:
                    with self.assertRaises(worker.Refused) as exc:
                        worker.main()
                self.assertEqual(prediction.call_count, 0 if mode == "mismatch" else 1)
                receipt = json.loads((out / "boltz-parse-verification.json").read_bytes())["parent_identity"]
                if mode == "derived":
                    self.assertIsNone(receipt["parent_member_id"])
                    self.assertNotEqual(receipt["serialized_sequence"], candidate["sequence"])
                if mode == "cyclic_rotation":
                    self.assertEqual(receipt["status"], "MATCH_CYCLIC_ROTATION")
                if mode == "mismatch":
                    error = str(exc.exception)
                    self.assertIn("MISMATCH", error)
                    self.assertIn(hashlib.sha256(parent.read_bytes()).hexdigest(), error)
                    request = out / "boltz2_work/cofold_input.yaml"
                    self.assertIn(hashlib.sha256(request.read_bytes()).hexdigest(), error)
                    self.assertEqual(receipt["status"], "MISMATCH")
                    self.assertEqual(receipt["declared_sequence"], case["candidates"][0]["sequence"])
                    self.assertEqual(receipt["serialized_sequence"], candidate["sequence"])

    def closure(self, spec, both_connections, atoms=TWO_CHAINS):
        spec_path = self.tmp / "spec.json"
        spec_path.write_text(json.dumps(spec))
        structure = self.tmp / "pair.cif"
        structure.write_text(atoms + (EDGE_A if both_connections else "") + "#\n")
        out = self.tmp / "out"
        worker = module_at(CLOSURE)
        argv = [CLOSURE, "--structure", structure, "--target-spec", spec_path,
                "--controls", FIXTURES / "cyclic_closure_controls", "--out", out]
        with patch.object(sys, "argv", list(map(str, argv))), redirect_stdout(io.StringIO()):
            self.assertEqual(worker.main(), 0)
        cohort = json.loads((out / "candidate-cohort.json").read_bytes())
        self.assertTrue(validate_science_io_document(cohort)["valid"])
        self.assertEqual(cohort["denominators"]["controls_passed"], 3)
        return cohort

    def test_swapping_roles_selects_declared_chain_for_bond_and_coordinates(self):
        for binder, other, distance, closed in (("P", "A", 1.346, True), ("A", "P", 3.0, False)):
            spec = {"schema": "gx.target_spec/1", "target_id": "two-chains",
                    "design_constraints": {"chemistry": "head_to_tail_amide"},
                    "entities": [{"chain": other, "role": "target"}, {"chain": binder, "role": "binder"}]}
            self.assertTrue(validate_science_io_document(spec)["valid"])
            for explicit in (False, True):
                with self.subTest(binder=binder, historical_endpoints=explicit):
                    if explicit:
                        spec["design_constraints"]["closure"] = {"chemistry": "head_tail", "endpoints": [
                            {"residue_name": "GLY", "residue_number": 2}, {"residue_name": "ALA", "residue_number": 1}]}
                    candidate = self.closure(spec, True)["candidates"][0]
                    result = candidate["closure"]
                    self.assertEqual((result["source_chain"], result["measured"], result["closed"]),
                                     (binder, distance, closed))
                    self.assertEqual(candidate["length"], 2)

    def test_connection_on_other_chain_cannot_fill_missing_declared_endpoint(self):
        spec = {"schema": "gx.target_spec/1", "target_id": "one-connection",
                "design_constraints": {"chemistry": "head_to_tail_amide"},
                "entities": [{"chain": "P", "role": "target"}, {"chain": "A", "role": "binder"}]}
        result = self.closure(spec, False)
        candidate = result["candidates"][0]
        self.assertEqual(candidate["closure"]["source_chain"], "A")
        self.assertIsNone(candidate["closure"]["measured"])
        self.assertEqual(candidate["scores"], [])
        self.assertEqual(result["denominators"]["evaluated"], 0)

    def test_receptor_only_design_spec_preserves_the_distinct_candidate(self):
        spec = {"schema": "gx.target_spec/1", "target_id": "receptor-only",
                "design_constraints": {"chemistry": "head_to_tail_amide"},
                "entities": [{"chain": "A", "role": "target"}]}
        self.assertTrue(validate_science_io_document(spec)["valid"])
        result = self.closure(spec, True)["candidates"][0]["closure"]
        self.assertEqual((result["source_chain"], result["measured"]), ("P", 1.346))

    def test_explicit_endpoints_remain_qualified_and_missing_role_is_not_guessed(self):
        endpoints = [{"residue_name": "GLY", "residue_number": 2}, {"residue_name": "ALA", "residue_number": 1}]

        def source(entities, parts=endpoints):
            return {"schema": "gx.target_spec/1", "target_id": "qualified-endpoints", "entities": entities,
                    "design_constraints": {"closure": {"chemistry": "head_tail", "endpoints": parts}}}

        fixture = source([{"role": "binder", "chain": "P"}, {"role": "target", "chain": "A"}],
                         [dict(endpoints[0], chain="A"), endpoints[1]])
        conflict = self.closure(fixture, True)["candidates"][0]["closure"]
        self.assertEqual((conflict["source_chain"], conflict["measured"]), ("P", None))
        qualified = source([], [dict(endpoints[0], chain="A"), endpoints[1]])
        concrete = self.closure(qualified, True)["candidates"][0]["closure"]
        self.assertEqual((concrete["source_chain"], concrete["measured"]), ("A", 3.0))
        missing = self.closure(source([{"role": "binder", "chain": "X"}]), True)["candidates"][0]["closure"]
        self.assertEqual((missing["source_chain"], missing["measured"]), ("X", None))
        # Both named sites uniquely exist, but one on each molecule.
        split = TWO_CHAINS.replace("GLY A 2", "SER A 2").replace("ALA P 1", "THR P 1")
        unrelated = self.closure(source([]), False, atoms=split)["candidates"][0]["closure"]
        self.assertIsNone(unrelated["measured"])
        self.assertIn("different chains", unrelated["why"])
