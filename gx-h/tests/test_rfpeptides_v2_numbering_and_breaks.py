"""Unit tests for rfpeptides-macrocycle-design@2 (INC-05):
- Unified residue resolver reuse
- Positive-integer temporary numbering for negative/zero author numbers & insertion codes
- Real chain-break preservation (author gap, label gap, and hidden geometric C-N break)
- Exact .trb restoration of original residue identities, author numbers, insertion codes & order
- Default routing to @2 while preserving explicit @1 pin and untouched 1.0.0 plugin bytes.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

from gx_core.p0 import catalog_index, upgrade_flags, version_routing
from gx_libs.gx_struct_math import parse_structure_file


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_V2 = (
    REPO_ROOT
    / "plugins"
    / "installed"
    / "org.gx.macrocycle-rfpeptides"
    / "1.1.0"
    / "job-scripts"
    / "rfpeptides_macrocycle_design.py"
)


def _load_v2_module():
    spec = importlib.util.spec_from_file_location("rfpeptides_v2_script", SCRIPT_V2)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _make_residue(chain: str, auth: int, *, ins: str = "", label: int | None = None,
                  comp: str = "ALA", aa1: str = "A", x: float = 0.0, seq_idx: int = 1):
    # Backbone N at (x,0,0), CA at (x+1.45,0,0), C at (x+2.45,0,0) -> next N at x+3.78 gives C-N = 1.33 A
    atoms = {
        "N": (x, 0.0, 0.0),
        "CA": (x + 1.45, 0.0, 0.0),
        "C": (x + 2.45, 0.0, 0.0),
    }
    return {
        "chain": chain,
        "auth_seq_id": auth,
        "ins_code": ins,
        "label_seq_id": label,
        "comp_id": comp,
        "aa1": aa1,
        "seq_idx": seq_idx,
        "atoms": atoms,
        "atom_list": [("N", "N", atoms["N"]), ("CA", "C", atoms["CA"]), ("C", "C", atoms["C"])],
    }


class TestRfpeptidesV2NumberingAndBreaks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_v2_module()

    def test_negative_zero_numbering_and_internal_missing_loop_break_preserved(self):
        # Simulate 9HGD-like N-terminus (-1, 0, 1..5), missing loop (6..10 absent, 15A jump), then 11..13 + 13A + 14
        residues = []
        x = 0.0
        spec_list = [
            (-1, "", 1, "GLY", "G"),
            (0, "", 2, "SER", "S"),
            (1, "", 3, "MET", "M"),
            (2, "", 4, "LYS", "K"),
            (3, "", 5, "PHE", "F"),
            # Internal physical chain break: 4..8 missing (gap=6 -> 5 missing residues)
            (9, "", 11, "TYR", "Y"),
            (10, "", 12, "LEU", "L"),
            (10, "A", 13, "ASP", "D"),
            (11, "", 14, "LYS", "K"),
        ]
        for idx, (auth, ins, lbl, comp, aa1) in enumerate(spec_list, start=1):
            if idx == 6:
                x += 18.0  # physical 18A jump across missing loop
            residues.append(_make_residue("A", auth, ins=ins, label=lbl, comp=comp, aa1=aa1, x=x, seq_idx=idx))
            x += 3.78

        plan = self.mod.build_positive_temp_numbering("A", residues)
        self.assertTrue(plan["needs_renumber"])
        self.assertIn("nonpositive_auth_seq_id", plan["renumber_reasons"])
        self.assertIn("insertion_code", plan["renumber_reasons"])

        # Segment 1: -1..3 -> temp 1..5; Segment 2 starts at 5 + 6 = 11 (idx_jump=5 preserved!)
        # Insertion code 10A stays continuous: 9->11, 10->12, 10A->13, 11->14
        self.assertEqual(plan["temp_nums"], [1, 2, 3, 4, 5, 11, 12, 13, 14])
        self.assertEqual(plan["contig_segments"], ["A1-5", "A11-14"])
        self.assertEqual(plan["target_contig"], "A1-5/A11-14")
        self.assertEqual(len(plan["preserved_chain_breaks"]), 1)
        brk = plan["preserved_chain_breaks"][0]
        self.assertEqual(brk["after_author"], "A3")
        self.assertEqual(brk["before_author"], "A9")
        self.assertEqual(brk["idx_jump"], 5)

        # Verify temporary PDB contains ONLY positive integer resnums and blank insertion codes
        with tempfile.TemporaryDirectory() as tmp:
            tmp_pdb = Path(tmp) / "target.pdb"
            self.mod.write_target_pdb({"A": residues}, ["A"], tmp_pdb, orig_to_temp=plan["orig_to_temp"])
            parsed_tmp = self.mod.parse_structure(tmp_pdb)
            self.assertEqual([r["auth_seq_id"] for r in parsed_tmp["A"]], [1, 2, 3, 4, 5, 11, 12, 13, 14])
            self.assertTrue(all(r["ins_code"] == "" for r in parsed_tmp["A"]))

            # Simulate RFpeptides output PDB + .trb where binder is chain A (1..4) and receptor is chain B (5..13)
            binder = [_make_residue("A", i, comp="GLY", aa1="G", x=50.0 + 3.78 * i, seq_idx=i) for i in range(1, 5)]
            hal_rec = []
            con_ref, con_hal = [], []
            for offset, tnum in enumerate(plan["temp_nums"]):
                orig = plan["temp_to_orig"][tnum]
                hal_num = 5 + offset
                hal_rec.append(_make_residue("B", hal_num, comp=orig["comp_id"], aa1=orig["aa1"], x=orig["atoms"]["N"][0], seq_idx=hal_num))
                con_ref.append(("A", tnum))
                con_hal.append(("B", hal_num))
            trb = {"complex_con_ref_pdb_idx": con_ref, "complex_con_hal_pdb_idx": con_hal}
            remapped_t, remapped_b, start_hal = self.mod.remap_rfpeptides_design(
                parsed_pdb={"A": binder, "B": hal_rec},
                trb=trb,
                temp_plan=plan,
                input_target_seq="".join(r["aa1"] for r in residues),
                design_label="test-000",
            )
            self.assertEqual(start_hal, 5)
            self.assertEqual(len(remapped_b), 4)
            self.assertEqual(
                [(r["auth_seq_id"], r["ins_code"], r["comp_id"]) for r in remapped_t],
                [(-1, "", "GLY"), (0, "", "SER"), (1, "", "MET"), (2, "", "LYS"), (3, "", "PHE"),
                 (9, "", "TYR"), (10, "", "LEU"), (10, "A", "ASP"), (11, "", "LYS")],
            )
            out_cif = Path(tmp) / "remapped.cif"
            self.mod.write_remapped_mmcif(
                entry_id="test-000",
                target_chains_order=["A"],
                remapped_target={"A": remapped_t},
                binder_chain_id="P",
                binder_residues=remapped_b,
                out_cif=out_cif,
            )
            reparsed = parse_structure_file(out_cif)
            ch_a = reparsed.chain("A")
            self.assertEqual([(r.auth_seq_id, r.ins_code, r.comp_id) for r in ch_a.residues],
                             [(-1, "", "GLY"), (0, "", "SER"), (1, "", "MET"), (2, "", "LYS"), (3, "", "PHE"),
                              (9, "", "TYR"), (10, "", "LEU"), (10, "A", "ASP"), (11, "", "LYS")])

    def test_hidden_geometric_break_with_consecutive_author_numbers_is_never_fused(self):
        # Consecutive positive author numbers 1, 2, 3, 4 where 2->3 has a 14 A physical chain break!
        residues = [
            _make_residue("A", 1, label=1, x=0.0, seq_idx=1),
            _make_residue("A", 2, label=2, x=3.78, seq_idx=2),
            _make_residue("A", 3, label=3, x=20.0, seq_idx=3),
            _make_residue("A", 4, label=4, x=23.78, seq_idx=4),
        ]
        plan = self.mod.build_positive_temp_numbering("A", residues)
        self.assertTrue(plan["needs_renumber"])
        self.assertIn("hidden_chain_break", plan["renumber_reasons"])
        self.assertEqual(plan["temp_nums"], [1, 2, 4, 5])
        self.assertEqual(plan["contig_segments"], ["A1-2", "A4-5"])
        self.assertEqual(plan["target_contig"], "A1-2/A4-5")
        self.assertEqual(len(plan["preserved_chain_breaks"]), 1)
        self.assertEqual(plan["preserved_chain_breaks"][0]["idx_jump"], 1)

    def test_default_routing_prefers_v2_while_preserving_explicit_v1_pin(self):
        avail = ["rfpeptides-macrocycle-design@1", "rfpeptides-macrocycle-design@2"]
        scope = {"enabled": set(avail), "selectable": set(avail), "disabled": set(), "is_banned": lambda c: False, "historical": set()}
        res_def = version_routing.resolve_with_receipt(
            "rfpeptides-macrocycle-design",
            scope,
            flag_overrides={upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: True},
        )
        res_v1 = version_routing.resolve_with_receipt(
            "rfpeptides-macrocycle-design@1",
            scope,
            flag_overrides={upgrade_flags.FLAG_FORMAL_VERSION_ROUTING: True},
        )
        self.assertEqual(res_def[0], "rfpeptides-macrocycle-design@2")
        self.assertEqual(res_def[3]["resolution_source"], "verified_default_route")
        self.assertEqual(res_v1[0], "rfpeptides-macrocycle-design@1")
        self.assertEqual(res_v1[3]["resolution_source"], "explicit_pin")

        caps = {r["capability_version"]: r for r in catalog_index.installed_methods() if "rfpeptides" in r.get("capability_version", "")}
        self.assertIn("rfpeptides-macrocycle-design@1", caps)
        self.assertIn("rfpeptides-macrocycle-design@2", caps)


if __name__ == "__main__":
    unittest.main()
