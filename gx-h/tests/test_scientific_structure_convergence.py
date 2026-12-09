"""The whole-structure reading, its measured subset and its scientific scope agree."""
import os
from pathlib import Path
from dataclasses import replace
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import gx_struct_math as sm
from tests.test_property_deposited_placements import COLUMNS


def residue(sidechain, comp="SER"):
    atoms = {"N": [("", (1, 5, 1))], "CA": [("", (2, 4, 1))], "C": [("", (3, 5, 1))],
             "O": [("", (3, 6, 1))], **sidechain}
    lines = ["data_residue", "loop_", *("_atom_site." + c for c in COLUMNS)]
    for name, placements in atoms.items():
        for alt, (x, y, z) in placements:
            lines.append(f"ATOM {len(lines)} {name[0]} {name} {alt or '.'} {comp} P 1 P 1 {x} {y} {z}")
    return "\n".join(lines) + "\n"


def complex_model(*, missing=(), omit_position=(), omit_oxygen=False):
    seq = ("ALA", "GLY", "SER", "GLY", "LEU", "VAL")
    lines = ["data_complex", "loop_", "_struct_asym.id", "_struct_asym.entity_id", "P 2",
             "loop_", "_entity_poly_seq.entity_id", "_entity_poly_seq.num", "_entity_poly_seq.mon_id"]
    lines += [f"2 {i} {comp}" for i, comp in enumerate(seq, 1)]
    lines += ["loop_", *("_atom_site." + name for name in COLUMNS)]
    for chain, sequence in (("A", seq[:4]), ("B", seq[:2]), ("P", seq)):
        for index, comp in enumerate(sequence, 1):
            if chain == "P" and index in omit_position:
                continue
            for number, name in enumerate(("N", "CA", "C", "O", "CB")):
                if chain == "P" and ((index in missing and name == "CA") or
                                     (omit_oxygen and index == 1 and name == "O")):
                    continue
                x = index * 4 + number % 2
                y = index % 3 + number
                lines.append(f"ATOM {len(lines)} {name[0]} {name} . {comp} {chain} {index} "
                             f"{chain} {index} {x} {y} {index % 2}")
    return sm.parse_mmcif_text("\n".join(lines) + "\n")


class ScientificStructureConvergence(unittest.TestCase):
    def test_pdb_hetatm_identity_follows_the_polymer_entity(self):
        rows = []
        for chain, declarations in (("A", [("ATOM", "ALA"), ("HETATM", "ALY"), ("ATOM", "GLY")]),
                                    ("L", [("HETATM", "ZZZ")])):
            for index, (group, comp) in enumerate(declarations, 1):
                names = ("C", "O") if chain == "L" else ("N", "CA", "C", "O")
                for name in names:
                    serial = len(rows) + 1
                    rows.append(f"{group:<6}{serial:5d} {name:>4s} {comp:>3s} {chain}{index:4d}    "
                                f"{float(serial):8.3f}{2.:8.3f}{3.:8.3f}{1.:6.2f}{20.:6.2f}          {name[0]:>2}")
        model = sm.parse_pdb_text("\n".join(rows) + "\nEND\n")
        self.assertEqual(model.chain("A").comp_ids, ["ALA", "ALY", "GLY"])
        self.assertIsNone(model.chain("L"))
        self.assertEqual([(a.comp_id, a.atom_name) for a in model.raw_atoms if a.auth_asym_id == "L"],
                         [("ZZZ", "C"), ("ZZZ", "O")])

    def test_receptors_are_excluded_as_a_set_and_explicit_binder_wins(self):
        model = complex_model()
        roles = sm.target_chain_roles({"entities": [{"role": "target", "chain": "B"},
                                                   {"role": "scaffold", "chain": "A"},
                                                   {"role": "design", "chain": "P"}]})
        self.assertEqual(sm.resolve_chain_roles(model, receptor_chains=roles["target_chains"],
                                               binder_chains=roles["binder_chains"]), (("B", "A"), "P", ()))
        self.assertEqual(sm.resolve_chain_roles(model, receptor_chains=["A"], binder_chains=["X"]),
                         (("A",), None, ("X",)))
        self.assertIsNone(sm.resolve_chain_roles(model, receptor_chains=["A"])[1])

    def test_renamed_binder_requires_the_bound_sequence_and_a_unique_role(self):
        model = complex_model()
        only = replace(model, chains={"P": model.chain("P")})
        for candidate, cyclic, expected in (("AGSGLV", False, "P"), ("SGLVAG", True, "P"),
                                             ("SGLVAG", False, None), ("AGSGLY", True, None)):
            self.assertEqual(sm.resolve_chain_roles(only, binder_chains=["X"], expected_ligand_sequence=candidate,
                                                    cyclic=cyclic)[1], expected)
        self.assertIsNone(sm.resolve_chain_roles(model, binder_chains=["X"], expected_ligand_sequence="AGSGLV")[1])
        self.assertIsNone(sm.resolve_chain_roles(only, binder_chains=["X"], requested_binder="X",
                                                 expected_ligand_sequence="AGSGLV")[1])

    def test_rmsd_partial_subset_never_becomes_a_whole_ligand_reading(self):
        complete = complex_model()
        for left, right, paired in [
                (complete, complete, 6),
                (complete, complex_model(missing=(2, 3, 4, 5, 6)), 1),
                (complex_model(omit_position=(3,)), complex_model(omit_position=(3,)), 5),
                (complete, complex_model(missing=(1, 2, 3, 4, 5, 6)), 0)]:
            for a, b in ((left, right), (right, left)):
                measure = sm.receptor_aligned_ligand_rmsd(a, b, receptor_chain_a=("A", "B"),
                                                         receptor_chain_b=("A", "B"), ligand_chain_a="P",
                                                         ligand_chain_b="P", expected_ligand_sequence="AGSGLV")
                self.assertEqual((measure["paired_ligand_atom_count"], measure["expected_ligand_atom_count"]),
                                 (paired, 6))
                self.assertEqual(measure["ligand_rmsd_angstrom"] is not None, paired == 6)
                self.assertEqual(measure["observed_ligand_rmsd_angstrom"] is not None, paired > 0)

    def test_interface_includes_each_declared_receptor_once(self):
        model = complex_model()
        def interface(ids):
            return sm.check_clashes_and_hotspots(model, ligand_chain_id="P", receptor_chain_ids=ids)
        counts = [interface([name])["cross_interface_severe_clash_count"] for name in ("A", "B")]
        combined = interface(["A", "B", "B"])
        self.assertTrue(all(counts))
        self.assertEqual(combined["receptor_chains"], ["A", "B"])
        self.assertEqual(combined["cross_interface_severe_clash_count"], sum(counts))

    def test_chirality_uses_only_simultaneously_deposited_sites(self):
        positive, negative = (2, 4, 0), (2, 4, 2)
        for a, b in ((positive, negative), (negative, positive)):
            sample = residue({"CB": [("A", a), ("B", b)]})
            chain = sm.parse_mmcif_text(sample).chain("P")
            audit = sm.check_chirality(chain)
            self.assertEqual((audit["verdict"], audit["inverted_centers"]), ("UNASSESSED", 0))
            self.assertEqual({site["status"] for site in audit["per_residue"][0]["conformer_volumes"]},
                             {"MATCH", "INVERTED"})
            self.assertEqual(sm.check_chirality(chain, altloc="A")["verdict"],
                             "PASS" if a == positive else "CONTRADICTED")
        disjoint = residue({"CB": [("B", positive)]}).replace(" N N . SER ", " N N A SER ")
        partial = sm.parse_mmcif_text(disjoint)
        self.assertEqual(sm.check_chirality(partial.chain("P"))["verdict"], "UNASSESSED")
        self.assertEqual(sm.check_clashes_and_hotspots(partial, ligand_chain_id="P")["backbone_clash_status"],
                         "UNASSESSED")
        both_inverted = residue({"CB": [("A", negative), ("B", (2, 4, 3))]})
        self.assertEqual(sm.check_chirality(sm.parse_mmcif_text(both_inverted).chain("P"))["verdict"], "CONTRADICTED")

    def test_modified_residue_template_and_its_absence(self):
        side_atoms = {"CB": "C", "CG": "C", "CD": "C", "CE": "C", "NZ": "N", "CH": "C", "OH": "O", "CH3": "C"}
        with TemporaryDirectory() as temp, patch.dict(os.environ, CCD_MIRROR_PATH=temp):
            text = residue({"CB": [("", (6, 7, 8))]}, "ALY")
            model = sm.parse_mmcif_text(text)
            chain = model.chain("P")
            self.assertIsNone(chain.expected_sidechain_heavy_atoms)
            self.assertEqual(chain.sidechain_completeness, "UNASSESSED")
            self.assertEqual(sm.check_clashes_and_hotspots(model, ligand_chain_id="P")["all_atom_clash_status"],
                             "UNASSESSED")
            path = Path(temp) / "A/ALY/ALY.cif"
            path.parent.mkdir(parents=True)
            path.write_text("data_ALY\n_chem_comp.id ALY\n_chem_comp.type 'L-PEPTIDE LINKING'\nloop_\n"
                            "_chem_comp_atom.atom_id\n_chem_comp_atom.type_symbol\n" +
                            "\n".join(f"{name} {el}" for name, el in side_atoms.items()))
            partial = sm.parse_mmcif_text(text).chain("P")
            self.assertEqual((partial.expected_sidechain_heavy_atoms, partial.valid_sidechain_atom_fraction,
                              partial.sidechain_completeness), (8, 1/8, "PARTIAL"))
            with_all = {name: [("", (10+i, 7, 8))] for i, name in enumerate(side_atoms)}
            self.assertTrue(sm.parse_mmcif_text(residue(with_all, "ALY")).chain("P").all_atom_assessable)
            with_all["QX"] = with_all.pop("CG")
            self.assertFalse(sm.parse_mmcif_text(residue(with_all, "ALY")).chain("P").all_atom_assessable)

    def test_missing_backbone_does_not_change_sidechain_completeness(self):
        missing = residue({"CB": [("", (6, 7, 8))], "OG": [("", (8, 9, 10))]})
        missing = "\n".join(line for line in missing.splitlines() if " O O . SER " not in line) + "\n"
        model = sm.parse_mmcif_text(missing)
        self.assertEqual(model.chain("P").sidechain_completeness, "COMPLETE")
        self.assertEqual(sm.check_clashes_and_hotspots(model, ligand_chain_id="P")["all_atom_clash_status"],
                         "UNASSESSED")

    def test_virtual_atom_cannot_complete_or_invalidate_proline(self):
        groups = {name: [("", (i+5, 8, 9))] for i, name in enumerate(("CB", "CG", "CD"))}
        for remove, expected in ((False, "COMPLETE"), (True, "PARTIAL")):
            sidechain = dict(groups)
            if remove:
                del sidechain["CD"]
            sidechain["NV"] = groups["CB"]
            text = residue(sidechain, "PRO").replace(" N NV ", " X NV ")
            model = sm.parse_mmcif_text(text)
            p = model.chain("P")
            self.assertEqual(p.expected_sidechain_heavy_atoms, 3)
            self.assertEqual(p.valid_sidechain_heavy_atoms, 2 if remove else 3)
            self.assertEqual(p.sidechain_completeness, expected)
            self.assertIn(("NV", "X"), [(a.atom_name, a.element) for a in model.raw_atoms])

    def test_unknown_denominator_preserves_a_measured_clash(self):
        with TemporaryDirectory() as empty, patch.dict(os.environ, CCD_MIRROR_PATH=empty):
            unit = residue({"CB": [("", (6, 7, 8))]}, "ALY")
            atoms = [line for line in unit.splitlines() if line.startswith("ATOM")]
            text = unit + "\n".join(line.replace("P 1 P 1", f"P {i} P {i}") for i in (2, 3) for line in atoms)
            model = sm.parse_mmcif_text(text)
            self.assertIsNone(model.chain("P").expected_sidechain_heavy_atoms)
            self.assertEqual(sm.check_clashes_and_hotspots(model, ligand_chain_id="P")["all_atom_clash_status"],
                             "FAIL")
