"""Independent unit tests for `gx_struct_math` using analytical geometry ground truth
and manually verified crystal/historical coordinates (never self-generated expectations).
"""
from __future__ import annotations

import math
import os
from pathlib import Path
import unittest

import gx_struct_math as sm

PORTABLE = Path(__file__).resolve().parent / "fixtures/phase1_portable"
WORKSPACE = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh")


def _pick_path(ssd_path: Path, portable_rel: str) -> Path:
    if os.environ.get("GX_PORTABLE_FIXTURES_ONLY") == "1" or not ssd_path.exists():
        return PORTABLE / portable_rel
    return ssd_path


class TestGxStructMathAnalytical(unittest.TestCase):
    def test_kabsch_exact_proper_rotation_and_translation(self) -> None:
        # Exact 90-degree rotation around Z-axis plus translation (3, -4, 5):
        # (x, y, z) -> (-y + 3, x - 4, z + 5)
        ref_pts = [
            (1.0, 0.0, 0.0),
            (0.0, 2.0, 0.0),
            (0.0, 0.0, 3.0),
            (1.0, 2.0, 3.0),
        ]
        # Inverse-transformed mobile points so that R @ mobile + t == ref
        # Since R = [[0,-1,0],[1,0,0],[0,0,1]], R^T @ (q - t) = (qy+4, -(qx-3), qz-5)
        mobile_pts = [(q[1] + 4.0, -(q[0] - 3.0), q[2] - 5.0) for q in ref_pts]
        fit = sm.kabsch_align_proper(mobile_pts, ref_pts)
        self.assertAlmostEqual(fit["det_R"], 1.0, places=10)
        self.assertFalse(fit["reflection_corrected"])
        self.assertAlmostEqual(fit["rmsd_angstrom"], 0.0, places=10)
        aligned = sm.apply_rigid_transform(mobile_pts, fit["rotation"], fit["translation"])
        for a, r in zip(aligned, ref_pts):
            self.assertAlmostEqual(a[0], r[0], places=9)
            self.assertAlmostEqual(a[1], r[1], places=9)
            self.assertAlmostEqual(a[2], r[2], places=9)

    def test_kabsch_forbids_mirror_reflection(self) -> None:
        # Asymmetric non-coplanar chiral simplex and its exact mirror image (z -> -z).
        # An improper O(3) transform would achieve RMSD = 0.0; proper SO(3) MUST keep det(R) = +1
        # and strictly positive RMSD.
        # Take centered vertices along axes: (2,0,0), (0,3,0), (0,0,1), (-2,-3,-1)
        ref_pts = [
            (2.0, 0.0, 0.0),
            (0.0, 3.0, 0.0),
            (0.0, 0.0, 1.0),
            (-2.0, -3.0, -1.0),
        ]
        mirrored = [(x, y, -z) for (x, y, z) in ref_pts]
        fit = sm.kabsch_align_proper(mirrored, ref_pts)
        self.assertAlmostEqual(fit["det_R"], 1.0, places=10)
        self.assertTrue(fit["reflection_corrected"])
        # Best SO(3) flips z by rotating 180 deg around x or y, leaving smallest singular value inverted;
        # specifically optimal squared error for z-flip of these points is <= 4*(1^2+1^2)=8 -> RMSD <= sqrt(2)
        # and strictly > 0.
        self.assertGreater(fit["rmsd_angstrom"], 0.5)
        # Verify orthogonality R^T R == I
        R = fit["rotation"]
        for i in range(3):
            for j in range(3):
                dot = sum(R[k][i] * R[k][j] for k in range(3))
                self.assertAlmostEqual(dot, 1.0 if i == j else 0.0, places=10)

    def test_signed_tetrahedral_volume_exact_basis_and_mirror(self) -> None:
        # Exact analytical ground truth:
        # CA at (1, 2, 3); N - CA = (2, 0, 0); C - CA = (0, 3, 0); CB - CA = (0, 0, 4)
        # [(2,0,0) x (0,3,0)] . (0,0,4) = (0,0,6) . (0,0,4) = +24.0
        ca = (1.0, 2.0, 3.0)
        n = (3.0, 2.0, 3.0)
        c = (1.0, 5.0, 3.0)
        cb_pos = (1.0, 2.0, 7.0)
        cb_neg = (1.0, 2.0, -1.0)
        self.assertAlmostEqual(sm.signed_tetrahedral_volume(n, ca, c, cb_pos), 24.0, places=12)
        self.assertAlmostEqual(sm.signed_tetrahedral_volume(n, ca, c, cb_neg), -24.0, places=12)

        # Invariant under arbitrary proper rotation (e.g. 90 deg around X: (x,y,z) -> (x,-z,y))
        def rot_x90(p):
            return (p[0], -p[2], p[1])

        self.assertAlmostEqual(
            sm.signed_tetrahedral_volume(rot_x90(n), rot_x90(ca), rot_x90(c), rot_x90(cb_pos)),
            24.0,
            places=12,
        )

    def test_receptor_aligned_ligand_rmsd_no_refit_no_cyclic_shift(self) -> None:
        # Receptor chain A identical in both structures (4 non-coplanar CAs);
        # Ligand chain B shifted rigidly by +5.0 A along X in structure B.
        # Direct receptor-aligned ligand RMSD MUST be exactly 5.0 A (would be 0.0 if ligand were re-fit!).
        cif_a = """\
data_A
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
_atom_site.occupancy
ATOM 1 C CA ALA A 1 A 1 0.0 0.0 0.0 1.0
ATOM 2 C CA ALA A 2 A 2 4.0 0.0 0.0 1.0
ATOM 3 C CA ALA A 3 A 3 0.0 5.0 0.0 1.0
ATOM 4 C CA ALA A 4 A 4 0.0 0.0 6.0 1.0
ATOM 5 C CA GLY B 1 B 1 10.0 0.0 0.0 1.0
ATOM 6 C CA ALA B 2 B 2 10.0 3.0 0.0 1.0
ATOM 7 C CA SER B 3 B 3 13.0 3.0 0.0 1.0
#
"""
        cif_b = """\
data_B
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
_atom_site.occupancy
ATOM 1 C CA ALA A 1 A 1 0.0 0.0 10.0 1.0
ATOM 2 C CA ALA A 2 A 2 0.0 4.0 10.0 1.0
ATOM 3 C CA ALA A 3 A 3 -5.0 0.0 10.0 1.0
ATOM 4 C CA ALA A 4 A 4 0.0 0.0 16.0 1.0
ATOM 5 C CA GLY B 1 B 1 0.0 15.0 10.0 1.0
ATOM 6 C CA ALA B 2 B 2 -3.0 15.0 10.0 1.0
ATOM 7 C CA SER B 3 B 3 -3.0 18.0 10.0 1.0
#
"""
        # Structure B is Structure A rotated +90 deg around Z and translated (0, 0, +10),
        # with ligand B additionally translated +5 A along original X (which is +5 A along Y after +90 Z rot).
        sa = sm.parse_mmcif_text(cif_a)
        sb = sm.parse_mmcif_text(cif_b)
        res = sm.receptor_aligned_ligand_rmsd(
            sa, sb, receptor_chain_a="A", receptor_chain_b="A", ligand_chain_a="B", ligand_chain_b="B"
        )
        self.assertAlmostEqual(res["receptor_ca_rmsd_angstrom"], 0.0, places=9)
        self.assertAlmostEqual(res["ligand_rmsd_angstrom"], 5.0, places=9)
        self.assertAlmostEqual(res["det_R"], 1.0, places=9)

    def test_specified_closure_and_oxt_rejection(self) -> None:
        # 2-residue cyclic peptide with C-N = 1.33 A, explicit _struct_conn, and residual OXT -> FAIL
        cif_oxt = """\
data_OXT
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
_atom_site.occupancy
ATOM 1 N N ALA B 1 B 1 0.00 0.00 0.00 1.0
ATOM 2 C CA ALA B 1 B 1 1.45 0.00 0.00 1.0
ATOM 3 C C ALA B 1 B 1 2.00 1.40 0.00 1.0
ATOM 4 O O ALA B 1 B 1 1.40 2.40 0.00 1.0
ATOM 5 N N ALA B 2 B 2 3.30 1.40 0.00 1.0
ATOM 6 C CA ALA B 2 B 2 3.90 0.05 0.00 1.0
ATOM 7 C C ALA B 2 B 2 1.33 0.00 0.00 1.0
ATOM 8 O O ALA B 2 B 2 1.33 -1.20 0.00 1.0
ATOM 9 O OXT ALA B 2 B 2 1.33 1.20 0.50 1.0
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
covale1 covale B 2 ALA C B 1 ALA N
#
"""
        s_oxt = sm.parse_mmcif_text(cif_oxt)
        res = sm.check_specified_closure(s_oxt, "B", chemistry="head_to_tail_amide", require_struct_conn=True)
        self.assertAlmostEqual(res["bond_length_angstrom"], 1.33, places=4)
        self.assertTrue(res["bond_length_in_range"])
        self.assertEqual(res["matching_struct_conn_count"], 1)
        self.assertTrue(res["residual_oxt_present"])
        self.assertEqual(res["verdict"], "FAIL")

        # Without OXT -> PASS
        s_clean = sm.parse_mmcif_text("\n".join(ln for ln in cif_oxt.splitlines() if "OXT" not in ln))
        res2 = sm.check_specified_closure(s_clean, "B", chemistry="head_to_tail_amide", require_struct_conn=True)
        self.assertEqual(res2["verdict"], "PASS")
        self.assertFalse(res2["residual_oxt_present"])

    def test_append_only_lineage_preserves_colabdesign_ancestor(self) -> None:
        # ColabDesign -> Rosetta bridge -> Stage-1 -> AF2 MUST preserve alphafold2 ancestor
        gen = sm.append_lineage_chain(
            None,
            {"capability": "colabdesign-macrocycle-design@1", "package_id": "org.gx.model-colabdesign"},
        )
        bridged = sm.append_lineage_chain(
            gen,
            {"capability": "rosetta-macrocycle-bridge@1", "package_id": "org.gx.macrocycle-rosetta-bridge"},
        )
        staged = sm.append_lineage_chain(
            bridged,
            {"capability": "macrocycle-stage1-filter@6", "package_id": "org.gx.macrocycle-stage1-filter"},
        )
        self.assertEqual(len(staged), 3)
        self.assertEqual(sm.generator_families_in_lineage(staged), ["alphafold2"])
        af2_check = sm.check_orthogonality(staged, evaluator_capability="af2-macrocycle-cofold-eval@1")
        self.assertFalse(af2_check["is_cross_architecture_orthogonal"])
        self.assertEqual(af2_check["orthogonality_status"], "same_architecture_heldout_weights")
        boltz_check = sm.check_orthogonality(staged, evaluator_capability="macrocycle-boltz2-cofold-eval@5")
        self.assertTrue(boltz_check["is_cross_architecture_orthogonal"])
        self.assertEqual(boltz_check["orthogonality_status"], "cross_architecture_orthogonal")


class TestGxStructMathHistoricalCrystals(unittest.TestCase):
    def test_6ben_crystal_and_inversions(self) -> None:
        root = WORKSPACE / "gx_working_history/wt-full-var/wave2-h800-smoke"
        ref_p = _pick_path(root / "c1a-protenix-6ben-cyclic/state/artifacts/gxr_01m8qdveyp1830anfk/inputs/000c14272535e109760ccd3b/6BEN.cif", "6ben/6BEN.cif")
        ptx_p = _pick_path(root / "c1a-protenix-6ben-cyclic/state/artifacts/gxr_01m8qdveyp1830anfk/jobs/gxj_01m8qdvf4939mcq8nb/files/refolded-complex.cif", "6ben/protenix_refolded.cif")
        af3_p = _pick_path(root / "c2a-af3-6ben-cyclic/state/artifacts/gxr_01m8qep6e7q83cnv5v/jobs/gxj_01m8qep6n2fkfj5jz8/files/refolded-complex.cif", "6ben/af3_refolded.cif")
        self.assertTrue(ref_p.is_file() and ptx_p.is_file() and af3_p.is_file())

        s_ref = sm.parse_structure_file(ref_p)
        s_ptx = sm.parse_structure_file(ptx_p)
        s_af3 = sm.parse_structure_file(af3_p)
        rc = s_ref.chain("A")
        pc = s_ptx.chain("A")
        ac = s_af3.chain("P")
        assert rc and pc and ac

        # Manually verified crystal closing C-N = 1.33514 A
        ref_cl = sm.check_specified_closure(s_ref, "A", require_struct_conn=False)
        self.assertAlmostEqual(ref_cl["bond_length_angstrom"], 1.33514, places=4)
        # Positive control: reference against itself passes 0/8 inversions
        self_ch = sm.check_chirality(rc, ref_chain=rc)
        self.assertEqual(self_ch["verdict"], "PASS")
        self.assertEqual(self_ch["evaluated_centers"], 8)
        self.assertEqual(self_ch["inverted_centers"], 0)

        # Old Protenix: C-N 1.30893 A preserved, 4/8 D-residues inverted + 4 proxy substitutions
        ptx_cl = sm.check_specified_closure(s_ptx, "A", require_struct_conn=True)
        self.assertAlmostEqual(ptx_cl["bond_length_angstrom"], 1.30893, places=4)
        ptx_ch = sm.check_chirality(pc, ref_chain=rc)
        self.assertEqual(ptx_ch["verdict"], "CONTRADICTED")
        self.assertEqual(ptx_ch["inverted_centers"], 4)
        self.assertEqual(ptx_ch["proxy_residue_substitution_count"], 4)

        # AF3: C-N 1.32162 A preserved, 4/8 positions (5-8) inverted
        af3_cl = sm.check_specified_closure(s_af3, "P", require_struct_conn=True)
        self.assertAlmostEqual(af3_cl["bond_length_angstrom"], 1.32162, places=4)
        af3_ch = sm.check_chirality(ac, ref_chain=rc)
        self.assertEqual(af3_ch["verdict"], "CONTRADICTED")
        self.assertEqual(af3_ch["inverted_centers"], 4)

    def test_6eqe_rfd4_occupancy_zero_and_boltzgen_origin_sidechains(self) -> None:
        rfd4_dir = _pick_path(
            WORKSPACE / "gx_working_history/wt-full-var/wave2-ispetase-6eqe-live-v4/artifacts/gxr_01m8rtxs7tfrj3vwhw/jobs/gxj_01m8rvmcqxwtbb9ya9/files/structures",
            "6eqe/rfd4/structures",
        )
        expected = {
            "rfd4-mc-000.cif": ("NTVGAASG", 8),
            "rfd4-mc-001.cif": ("SGSDSSNLGG", 10),
            "rfd4-mc-002.cif": ("TAASTAHTAYSS", 12),
            "rfd4-mc-003.cif": ("TGPGSYTGSADSTG", 14),
        }
        for fname, (seq, length) in expected.items():
            s = sm.parse_structure_file(rfd4_dir / fname)
            lig = s.chain("P")
            assert lig is not None
            self.assertEqual(lig.length, length)
            self.assertEqual(lig.sequence, seq)
            self.assertEqual(lig.valid_backbone_fraction, 1.0)
            self.assertGreater(lig.occupancy_zero_backbone_atoms, 0)

        bg_dir = _pick_path(
            WORKSPACE / "gx_working_history/wt-full-var/wave2-ispetase-6eqe-live-v4/artifacts/gxr_01m8rtxs7tfrj3vwhw/jobs/gxj_01m8rvmcbebwq1wp2y/files/structures",
            "6eqe/boltzgen/structures",
        )
        counts = []
        for idx in range(4):
            s = sm.parse_structure_file(bg_dir / f"boltzgen-00{idx}.cif")
            lig = s.chain("B")
            assert lig is not None
            counts.append(lig.origin_unplaced_sidechain_atoms)
            self.assertEqual(lig.valid_sidechain_atom_fraction, 0.0)
            self.assertFalse(lig.all_atom_assessable)
            clash = sm.check_clashes_and_hotspots(s, ligand_chain_id="B")
            self.assertEqual(clash["all_atom_clash_status"], "UNASSESSED")
            self.assertEqual(clash["backbone_clash_status"], "PASS")
        self.assertEqual(counts, [36, 29, 34, 12])
        self.assertEqual(sum(counts), 111)

    def test_7zkr_egsl_direct_rmsd_and_clash_filtered_hotspots(self) -> None:
        zkr = WORKSPACE / "gx/results/auto-gabarap-macrocycle-20261202/state/artifacts/gxr_01m8vrbdxm8stye7pb/jobs"
        s_af2 = sm.parse_structure_file(_pick_path(zkr / "gxj_01m8vwdb90n9sj4pnf/files/refolded-complex.cif", "7zkr/af2_egsl.cif"))
        s_btz = sm.parse_structure_file(_pick_path(zkr / "gxj_01m8vwrpkjk7cys856/files/refolded-complex.cif", "7zkr/boltz2_egsl.cif"))
        res = sm.receptor_aligned_ligand_rmsd(
            s_af2, s_btz, receptor_chain_a="A", receptor_chain_b="A", ligand_chain_a="P", ligand_chain_b="P"
        )
        self.assertAlmostEqual(res["ligand_rmsd_angstrom"], 10.0304, places=3)

        hotspots = [{"chain": "A", "number": n} for n in (51, 52, 62, 65, 66)]
        s_ffdd = sm.parse_structure_file(_pick_path(zkr / "gxj_01m8vx3ybn04qz5kc4/files/refolded-complex.cif", "7zkr/af2_ffdd.cif"))
        ch = sm.check_clashes_and_hotspots(
            s_ffdd, ligand_chain_id="B", receptor_chain_id="A", hotspots=hotspots, min_hotspot_hits=2
        )
        self.assertEqual(ch["cross_interface_severe_clash_count"], 2)
        self.assertEqual(ch["raw_hotspot_hits"], 2)
        self.assertEqual(ch["effective_hotspot_hits"], 1)
        self.assertEqual(ch["hotspot_verdict"], "UNMET")


if __name__ == "__main__":
    unittest.main()
