"""Frozen-spec connectivity and observed PyRosetta input identity, without model execution."""
from copy import deepcopy
import importlib.util
import json
from pathlib import Path
import unittest

from gx_core.p0.sci_verification import validate_science_io_document
from gx_struct_math.rosetta_input import chain_reading, structure_chains


GX = Path(__file__).resolve().parents[1]
ARCHIVE = GX / "tests/fixtures/phase1_portable"
PLUGINS = GX / "plugins/installed/org.gx.macrocycle-closure"


def closure_version(version):
    path = PLUGINS / version / "job-scripts/closure_check.py"
    spec = importlib.util.spec_from_file_location("archive_closure", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PoseSnapshot:
    """PyRosetta's read interface with explicit author numbers and CA visibility."""
    def __init__(self, residues):
        self.rows = list(residues)

    def total_residue(self):
        return len(self.rows)

    def pdb_info(self):
        return self

    def chain(self, index):
        return "P"

    def number(self, index):
        return self.rows[index - 1].auth_seq_id

    def icode(self, index):
        return self.rows[index - 1].ins_code or " "

    def residue(self, index):
        row = self.rows[index - 1]

        class Residue:
            def name1(self):
                return row.one_letter

            def has(self, name):
                return name in row.atoms

        return Residue()


class CoordinateConsumerInputs(unittest.TestCase):
    def test_explicit_deposited_bond_and_historical_endpoints_agree(self):
        new = closure_version("1.0.1")
        old = closure_version("1.0.0")
        path = ARCHIVE / "6ben/6BEN.cif"
        spec = {"schema": "gx.target_spec/1", "target_id": "6BEN",
                "entities": [{"chain": "A", "role": "binder", "molecule": "protein"}],
                "design_constraints": {"chemistry": "head_to_tail_amide"}}
        self.assertTrue(validate_science_io_document(spec)["valid"])
        named = {"chemistry": "head_tail", "endpoints": [
            {"residue_name": "GLN", "residue_number": 8}, {"residue_name": "DAR", "residue_number": 1}]}
        self.assertEqual(new.declared_closure(spec, path), (named, "A"))
        legacy = {"design_constraints": {"closure": named}}
        self.assertEqual(new.declared_closure(legacy, path), (named, None))
        for module in (old, new):
            reading = module.measure(module.atoms_by_residue(path), ("GLN", 8), ("DAR", 1), ("C", "N"))
            self.assertTrue(module.judge(reading["measured"], module.CHEMISTRIES["head_tail"]["reference_angstrom"])["closed"])

    def test_pose_residue_identity_and_observed_ca_coverage_are_independent(self):
        parent = json.loads((ARCHIVE / "6eqe/rfd4/candidate-cohort.json").read_bytes())
        for c in parent["candidates"]:
            with self.subTest(length=len(c["sequence"])):
                source = structure_chains(ARCHIVE / "6eqe/rfd4" / c["structure"]["artifact_ref"])
                pose = PoseSnapshot(source["P"].residues)
                full = chain_reading(source, pose, "P")
                self.assertEqual(full["source_sequence"], c["sequence"])
                self.assertEqual((full["received_sequence"], full["paired_ca_count"]), (c["sequence"], len(c["sequence"])))
                absent = chain_reading(source, PoseSnapshot([]), "P")
                self.assertTrue(absent["identity_lost"])
                self.assertEqual(absent["paired_ca_count"], 0)
                if len(c["sequence"]) == 12:
                    # A modeller may rebuild atoms that are absent in the source; they cannot become pairs.
                    observed = deepcopy(source)
                    for residue in observed["P"].residues:
                        del residue.atoms["CA"]
                    missing = chain_reading(observed, pose, "P")
                    self.assertFalse(missing["identity_lost"])
                    self.assertEqual(missing["received_sequence"], c["sequence"])
                    self.assertEqual((missing["source_ca_count"], missing["received_ca_count"], missing["paired_ca_count"]),
                                     (0, 12, 0))
