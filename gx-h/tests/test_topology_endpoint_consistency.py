"""Construct-locked cyclization endpoints, row-order invariance and same-system _struct_conn matching."""
from __future__ import annotations

import hashlib
import json
import random
import unittest
from unittest.mock import patch

from hypothesis import given, settings, strategies as st

import gx_struct_math as sm
from gx_core.artifacts import ArtifactService
from gx_core.p0 import consumption_gate as gate
from tests import test_unified_assessment_receipts as fixture


def _gg_mmcif(
    *,
    insertion: str = "",
    oxt: bool = False,
    length: float = 1.51,
    bond_kind: str = "closing",
    swap_residues: bool = False,
    atom_perm_seed: int | None = None,
    include_label_seq_in_conn: bool = False,
) -> str:
    """GG complex (receptor A + dipeptide P):
    res1 (label=1, auth=1, ins=''): N at (length, 3, 1), CA(2,4,1), C(3,5,1), O(3,6,1)
    res2 (label=2, auth=1 if ins else 2, ins=insertion): N(2.06,5.94,1) (~1.329 A from res1.C),
        CA(0,4,1), C(0,3,1), O(0,3,2), optional OXT(-1,3,1)
    """
    r2_auth = 1 if insertion else 2
    r2_ins = insertion or "."
    rec_atoms = [
        ("A", 1, "A", 1, ".", "GLY", "N", "N", (21.0, 5.0, 1.0)),
        ("A", 1, "A", 1, ".", "GLY", "CA", "C", (21.0, 6.0, 1.0)),
        ("A", 1, "A", 1, ".", "GLY", "C", "C", (22.0, 6.0, 1.0)),
        ("A", 1, "A", 1, ".", "GLY", "O", "O", (22.0, 6.0, 2.0)),
    ]
    r1_atoms = [
        ("P", 1, "P", 1, ".", "GLY", "N", "N", (length, 3.0, 1.0)),
        ("P", 1, "P", 1, ".", "GLY", "CA", "C", (2.0, 4.0, 1.0)),
        ("P", 1, "P", 1, ".", "GLY", "C", "C", (3.0, 5.0, 1.0)),
        ("P", 1, "P", 1, ".", "GLY", "O", "O", (3.0, 6.0, 1.0)),
    ]
    r2_atoms = [
        ("P", 2, "P", r2_auth, r2_ins, "GLY", "N", "N", (2.06, 5.94, 1.0)),
        ("P", 2, "P", r2_auth, r2_ins, "GLY", "CA", "C", (0.0, 4.0, 1.0)),
        ("P", 2, "P", r2_auth, r2_ins, "GLY", "C", "C", (0.0, 3.0, 1.0)),
        ("P", 2, "P", r2_auth, r2_ins, "GLY", "O", "O", (0.0, 3.0, 2.0)),
    ]
    if oxt:
        r2_atoms.append(("P", 2, "P", r2_auth, r2_ins, "GLY", "OXT", "O", (-1.0, 3.0, 1.0)))

    all_atoms = rec_atoms + (r2_atoms + r1_atoms if swap_residues else r1_atoms + r2_atoms)
    if atom_perm_seed is not None:
        rng = random.Random(atom_perm_seed)
        all_atoms = list(all_atoms)
        rng.shuffle(all_atoms)

    lines = [
        "data_gg",
        "loop_",
        "_struct_asym.id",
        "_struct_asym.entity_id",
        "A 1",
        "P 2",
        "#",
        "loop_",
        "_entity_poly_seq.entity_id",
        "_entity_poly_seq.num",
        "_entity_poly_seq.mon_id",
        "1 1 GLY",
        "2 1 GLY",
        "2 2 GLY",
        "#",
        "loop_",
        "_atom_site.group_PDB",
        "_atom_site.id",
        "_atom_site.type_symbol",
        "_atom_site.label_atom_id",
        "_atom_site.label_comp_id",
        "_atom_site.label_asym_id",
        "_atom_site.label_seq_id",
        "_atom_site.auth_asym_id",
        "_atom_site.auth_seq_id",
        "_atom_site.pdbx_PDB_ins_code",
        "_atom_site.Cartn_x",
        "_atom_site.Cartn_y",
        "_atom_site.Cartn_z",
    ]
    for idx, (la, ls, aa, asq, ins, comp, aname, el, (x, y, z)) in enumerate(all_atoms, 1):
        lines.append(f"ATOM {idx} {el} {aname} {comp} {la} {ls} {aa} {asq} {ins} {x:.3f} {y:.3f} {z:.3f}")

    lines.extend([
        "#",
        "loop_",
        "_struct_conn.id",
        "_struct_conn.conn_type_id",
        "_struct_conn.ptnr1_auth_asym_id",
        "_struct_conn.ptnr1_auth_seq_id",
        "_struct_conn.pdbx_ptnr1_PDB_ins_code",
        "_struct_conn.ptnr1_label_comp_id",
        "_struct_conn.ptnr1_label_atom_id",
        "_struct_conn.ptnr2_auth_asym_id",
        "_struct_conn.ptnr2_auth_seq_id",
        "_struct_conn.pdbx_ptnr2_PDB_ins_code",
        "_struct_conn.ptnr2_label_comp_id",
        "_struct_conn.ptnr2_label_atom_id",
    ])
    if include_label_seq_in_conn:
        lines.extend(["_struct_conn.ptnr1_label_seq_id", "_struct_conn.ptnr2_label_seq_id"])

    if bond_kind == "closing":
        row = f"edge_p covale P {r2_auth} {r2_ins} GLY C P 1 . GLY N"
        if include_label_seq_in_conn:
            row += " 2 1"
        lines.append(row)
    elif bond_kind == "internal":
        row = f"pep_p covale P 1 . GLY C P {r2_auth} {r2_ins} GLY N"
        if include_label_seq_in_conn:
            row += " 1 2"
        lines.append(row)
    return "\n".join(lines) + "\n"


def _14mer_mmcif(*, include_entity_poly_seq: bool = True, present_range: tuple[int, int] = (2, 13)) -> str:
    """14-mer polymer where only present_range (inclusive) carries coordinates, with endpoints 2 and 13 at 1.33 A."""
    lines = ["data_mer14"]
    if include_entity_poly_seq:
        lines.extend([
            "loop_",
            "_struct_asym.id",
            "_struct_asym.entity_id",
            "A 1",
            "P 2",
            "#",
            "loop_",
            "_entity_poly_seq.entity_id",
            "_entity_poly_seq.num",
            "_entity_poly_seq.mon_id",
            "1 1 GLY",
            *[f"2 {i} GLY" for i in range(1, 15)],
            "#",
        ])
    lines.extend([
        "loop_",
        "_atom_site.group_PDB",
        "_atom_site.id",
        "_atom_site.type_symbol",
        "_atom_site.label_atom_id",
        "_atom_site.label_comp_id",
        "_atom_site.label_asym_id",
        "_atom_site.label_seq_id",
        "_atom_site.auth_asym_id",
        "_atom_site.auth_seq_id",
        "_atom_site.Cartn_x",
        "_atom_site.Cartn_y",
        "_atom_site.Cartn_z",
        "ATOM 1 N N GLY A 1 A 1 21.000 5.000 1.000",
        "ATOM 2 C CA GLY A 1 A 1 21.000 6.000 1.000",
        "ATOM 3 C C GLY A 1 A 1 22.000 6.000 1.000",
        "ATOM 4 O O GLY A 1 A 1 22.000 6.000 2.000",
    ])
    aid = 5
    lo, hi = present_range
    for pos in range(lo, hi + 1):
        if pos == lo:
            coords = [("N", "N", (1.33, 3.0, 1.0)), ("CA", "C", (2.0, 4.0, 1.0)), ("C", "C", (3.0, 4.0, 1.0)), ("O", "O", (3.0, 5.0, 1.0))]
        elif pos == hi:
            coords = [("N", "N", (0.0, 5.0, 1.0)), ("CA", "C", (0.0, 4.0, 1.0)), ("C", "C", (0.0, 3.0, 1.0)), ("O", "O", (0.0, 3.0, 2.0))]
        else:
            coords = [("N", "N", (float(pos), 6.0, 1.0)), ("CA", "C", (float(pos), 7.0, 1.0)), ("C", "C", (float(pos) + 0.5, 7.0, 1.0)), ("O", "O", (float(pos) + 0.5, 8.0, 1.0))]
        for aname, el, (x, y, z) in coords:
            lines.append(f"ATOM {aid} {el} {aname} GLY P {pos} P {pos} {x:.3f} {y:.3f} {z:.3f}")
            aid += 1
    lines.extend([
        "#",
        "loop_",
        "_struct_conn.id",
        "_struct_conn.conn_type_id",
        "_struct_conn.ptnr1_auth_asym_id",
        "_struct_conn.ptnr1_auth_seq_id",
        "_struct_conn.ptnr1_label_atom_id",
        "_struct_conn.ptnr2_auth_asym_id",
        "_struct_conn.ptnr2_auth_seq_id",
        "_struct_conn.ptnr2_label_atom_id",
        f"c_inner covale P {hi} C P {lo} N",
    ])
    return "\n".join(lines) + "\n"


def _run_production_closure(coords: str, *, sequence: str = "GG", require_struct_conn: bool = True):
    sha = hashlib.sha256(coords.encode()).hexdigest()
    target = {
        "schema": "gx.target_spec/1",
        "target_id": "audit-fixture",
        "entities": [{"role": "target", "chain": "A"}, {"role": "binder", "chain": "P"}],
        "design_constraints": {"chemistry": "head_to_tail_amide"},
    }
    target_sha = hashlib.sha256(json.dumps(target).encode()).hexdigest()
    orig_criteria = fixture.criteria

    def patched_criteria(*args, **kwargs):
        c = orig_criteria(*args, **kwargs)
        c["dimensions"]["geometry"]["require_struct_conn"] = require_struct_conn
        return c

    rule = patched_criteria(1, False, direct=False)
    rule["target_spec_sha256"] = target_sha
    rule["dimensions"]["geometry"].update(
        required=True,
        closure_required=True,
        chemistry="head_to_tail_amide",
        bond_range_angstrom=[1.28, 1.38],
    )
    rule_sha = hashlib.sha256(json.dumps(rule).encode()).hexdigest()
    cohort = fixture.cohort(sequence, 1, rule_sha, "MET")
    cand, = cohort["candidates"]
    cand.update(
        sequence=sequence,
        chemistry="head_to_tail_amide",
        structure={"artifact_ref": f"{sequence}.cif", "sha256": sha, "format": "mmcif"},
    )
    cand["evaluation_lineage"].pop("seed", None)
    cand["evaluation_lineage"]["target_spec_sha256"] = target_sha

    claims = {"frozen_closure_geometry": fixture.claimed_range([0.128, 0.138])}
    case = fixture.UnifiedAssessmentReceipts()
    try:
        with patch.object(fixture, "TWO_CHAINS", coords), patch.object(fixture, "criteria", side_effect=patched_criteria):
            _, result, _ = case.study(
                claims,
                [(sequence, sequence, 1.33)],
                {},
                project_window=[1.28, 1.38],
                cohort_body=json.dumps(cohort),
            )
        db, _, job, _ = case.artifacts
        ref, = db.execute("SELECT receipt_artifact_ref FROM p0_sci_verification_receipts WHERE job_id=?", (job,)).fetchone()
        receipt = ArtifactService(db).read_json(ref)
        case.assertTrue(receipt["schema_validation"]["valid"], receipt["schema_validation"])
        structure, = receipt["layer3_coordinate_recomputation"]["structures"]
        row, = [r for r in result["evidence_table"]["rows"] if r["dimension"] == "frozen_closure_geometry" and r["affects_promotion"]]
        sref = row.get("structure_ref") or db.execute(
            "SELECT artifact_ref FROM artifacts WHERE run_id=? AND job_id=? AND sha256=? LIMIT 1",
            (case.run, job, sha),
        ).fetchone()[0]
        try:
            consume = gate.check_artifact_consumable(
                db, case.run, sref, consumption_path="named_port",
                consumer_capability="fixture-solver@1", output_name="structure",
                explicit_purpose=gate.PURPOSE_RAW_COVALENT,
            )
        except gate.ConsumptionEligibilityBlocked as exc:
            consume = dict(exc.details, eligible=False)
        return {
            "closure": structure["closure"],
            "row": row,
            "verdict": result["molecule_adjudications"][0]["molecule_verdict"],
            "promotable": result["promotable_candidates"],
            "consume": consume,
        }
    finally:
        case.doCleanups()


class TopologyEndpointConsistency(unittest.TestCase):
    def test_gg_151_oxt_row_swap_invariance_end_to_end(self):
        orig = _run_production_closure(_gg_mmcif(oxt=True, length=1.51, swap_residues=False))
        swapped = _run_production_closure(_gg_mmcif(oxt=True, length=1.51, swap_residues=True))
        for obs in (orig, swapped):
            self.assertAlmostEqual(obs["closure"]["bond_length_angstrom"], 1.51, places=5)
            self.assertTrue(obs["closure"]["residual_oxt_present"])
            self.assertEqual(obs["closure"]["matching_struct_conn_count"], 1)
            self.assertEqual(obs["row"]["status"], "UNMET")
            self.assertEqual(obs["verdict"], "UNMET")
            self.assertEqual(obs["promotable"], [])
            self.assertFalse(obs["consume"].get("eligible", True))

    def test_internal_peptide_bond_rejected_under_1_2_and_1_1a_while_true_cyclic_passes(self):
        for insertion in ("", "A"):
            for with_label_seq in (False, True):
                with self.subTest(kind="internal", insertion=insertion, label_seq=with_label_seq):
                    cif = _gg_mmcif(insertion=insertion, oxt=False, length=1.33, bond_kind="internal",
                                    include_label_seq_in_conn=with_label_seq)
                    obs = _run_production_closure(cif, require_struct_conn=True)
                    self.assertEqual(obs["closure"]["matching_struct_conn_count"], 0)
                    self.assertFalse(obs["closure"]["struct_conn_ok"])
                    self.assertEqual(obs["row"]["status"], "UNMET")
                    self.assertEqual(obs["promotable"], [])
                    self.assertFalse(obs["consume"].get("eligible", True))
                with self.subTest(kind="cyclic", insertion=insertion, label_seq=with_label_seq):
                    cif = _gg_mmcif(insertion=insertion, oxt=False, length=1.33, bond_kind="closing",
                                    include_label_seq_in_conn=with_label_seq)
                    obs = _run_production_closure(cif, require_struct_conn=True)
                    self.assertEqual(obs["closure"]["matching_struct_conn_count"], 1)
                    self.assertTrue(obs["closure"]["struct_conn_ok"])
                    self.assertAlmostEqual(obs["closure"]["bond_length_angstrom"], 1.33, places=5)
                    self.assertEqual(obs["row"]["status"], "MET")
                    self.assertEqual(obs["promotable"], ["GG"])
                    self.assertTrue(obs["consume"].get("eligible"))

    def test_missing_construct_termini_marks_unassessed_instead_of_measuring_2_to_13(self):
        # 1) With _entity_poly_seq 1..14, coordinates only 2..13
        c_entity = sm.check_specified_closure(sm.parse_mmcif_text(_14mer_mmcif(include_entity_poly_seq=True)), "P", resolved_measurement=True)
        self.assertEqual(c_entity["verdict"], "UNASSESSED")
        self.assertIsNone(c_entity["bond_length_angstrom"])
        self.assertIn("1", c_entity["reason"])
        self.assertIn("14", c_entity["reason"])

        # 2) Without _entity_poly_seq, coordinates only 2..13 (missing label_seq_id=1)
        c_no_entity = sm.check_specified_closure(sm.parse_mmcif_text(_14mer_mmcif(include_entity_poly_seq=False)), "P", resolved_measurement=True)
        self.assertEqual(c_no_entity["verdict"], "UNASSESSED")
        self.assertIsNone(c_no_entity["bond_length_angstrom"])

        # 3) Coordinates 1..13 (C-terminus 14 missing), construct_sequence has length 14
        c_missing_c = sm.check_specified_closure(
            sm.parse_mmcif_text(_14mer_mmcif(include_entity_poly_seq=False, present_range=(1, 13))),
            "P",
            construct_sequence="G" * 14,
            resolved_measurement=True,
        )
        self.assertEqual(c_missing_c["verdict"], "UNASSESSED")
        self.assertIsNone(c_missing_c["bond_length_angstrom"])
        self.assertIn("14", c_missing_c["reason"])

        # 4) End-to-end production pipeline on 14-mer with only residues 2..13 present
        obs = _run_production_closure(_14mer_mmcif(include_entity_poly_seq=True, present_range=(2, 13)), sequence="G" * 14)
        self.assertEqual(obs["closure"]["verdict"], "UNASSESSED")
        self.assertIsNone(obs["closure"]["bond_length_angstrom"])
        self.assertEqual(obs["row"]["status"], "UNASSESSED")
        self.assertEqual(obs["promotable"], [])

    @settings(max_examples=12, deadline=None, derandomize=True)
    @given(
        seed=st.integers(min_value=0, max_value=10000),
        insertion=st.sampled_from(("", "A", "B")),
        oxt=st.booleans(),
        bond_kind=st.sampled_from(("closing", "internal")),
    )
    def test_arbitrary_atom_row_permutations_preserve_closure_verdict(self, seed, insertion, oxt, bond_kind):
        base = sm.check_specified_closure(
            sm.parse_mmcif_text(_gg_mmcif(insertion=insertion, oxt=oxt, length=1.33, bond_kind=bond_kind)),
            "P",
            resolved_measurement=True,
        )
        perm = sm.check_specified_closure(
            sm.parse_mmcif_text(_gg_mmcif(insertion=insertion, oxt=oxt, length=1.33, bond_kind=bond_kind, atom_perm_seed=seed)),
            "P",
            resolved_measurement=True,
        )
        for key in ("verdict", "bond_length_angstrom", "residual_oxt_present", "matching_struct_conn_count", "struct_conn_ok"):
            self.assertEqual(perm[key], base[key], f"mismatch on {key} for seed={seed}")


if __name__ == "__main__":
    unittest.main()
