"""Regression tests for multimodal Gemmi polymer views, settlement coverage, and nucleic-acid member identity."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

import gx_struct_math as sm
from adapters.scientific.method_contracts import member_entity_digest
from gx_core.artifacts import ArtifactService
from gx_core.p0 import consumption_gate as gate, sci_verification
from gx_core.persistence import store
from tests.test_phase1_commit1c import _publish_file, _run_real_job_settle, _seed_run


def _rna_mmcif(
    chain_id: str,
    sequence: str,
    *,
    backbone_only: bool = False,
    omit_base_on_idx: int | None = None,
    x_offset: float = 0.0,
    protein_chain: tuple[str, str, float] | None = None,
) -> str:
    """Build a minimal deterministic mmCIF containing an RNA chain (and optional protein chain)."""
    import gemmi

    ccd_root = Path(__file__).resolve().parents[1] / "var/science-data/ccd-mirror"
    lines = [
        "data_rna_test",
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
        "_atom_site.occupancy",
        "_atom_site.B_iso_or_equiv",
    ]
    serial = 1
    for i, base in enumerate(sequence, start=1):
        ccd_path = ccd_root / base[0] / base / f"{base}.cif"
        block = gemmi.cif.read_string(ccd_path.read_text(encoding="utf-8")).sole_block()
        comp = gemmi.make_chemcomp_from_block(block)
        atom_idx = 0
        for atom in comp.atoms:
            if atom.is_hydrogen() or atom.id == "OP3":
                continue
            is_bb = atom.id in sm.NUCLEIC_BACKBONE_ATOMS
            if backbone_only and not is_bb:
                continue
            if omit_base_on_idx is not None and i == omit_base_on_idx and not is_bb and atom.id != "N1":
                continue
            # Space atoms cleanly far apart so no accidental intra-chain clashes occur unless intended
            x = x_offset + i * 10.0 + (atom_idx % 5) * 0.5 + 0.1
            y = (atom_idx // 5) * 2.5 + 0.2
            z = (atom_idx % 3) * 2.3 + 0.3
            lines.append(
                f"ATOM {serial} {atom.el.name.upper()} {atom.id} {base} {chain_id} {i} "
                f"{chain_id} {i} {x:.3f} {y:.3f} {z:.3f} 1.00 20.00"
            )
            serial += 1
            atom_idx += 1

    if protein_chain is not None:
        p_cid, p_seq, p_y = protein_chain
        aa1_to_3 = {v: k for k, v in sm.L_AA_3TO1.items() if len(k) == 3 and k not in ("MSE", "SEC", "PYL")}
        for i, aa in enumerate(p_seq, start=1):
            comp_id = aa1_to_3[aa]
            bx = x_offset + i * 10.0
            # Valid L-amino-acid tetrahedral geometry (V > 0)
            coords = [
                ("N", "N", bx + 0.0, p_y + 0.0, 0.0),
                ("CA", "C", bx + 1.45, p_y + 0.0, 0.0),
                ("C", "C", bx + 2.0, p_y + 1.4, 0.0),
                ("O", "O", bx + 3.2, p_y + 1.6, 0.0),
            ]
            if comp_id != "GLY":
                coords.append(("CB", "C", bx + 2.0, p_y - 0.8, -1.3))
            if comp_id == "SER":
                coords.append(("OG", "O", bx + 2.5, p_y - 1.8, -2.0))
            for aname, el, x, y, z in coords:
                lines.append(
                    f"ATOM {serial} {el} {aname} {comp_id} {p_cid} {i} "
                    f"{p_cid} {i} {x:.3f} {y:.3f} {z:.3f} 1.00 20.00"
                )
                serial += 1
    lines.append("#")
    return "\n".join(lines) + "\n"


def _non_polymer_only_mmcif() -> str:
    return "\n".join([
        "data_ligand_only",
        "loop_",
        "_entity.id",
        "_entity.type",
        "1 non-polymer",
        "loop_",
        "_struct_asym.id",
        "_struct_asym.entity_id",
        "L 1",
        "loop_",
        "_atom_site.group_PDB",
        "_atom_site.id",
        "_atom_site.type_symbol",
        "_atom_site.label_atom_id",
        "_atom_site.label_comp_id",
        "_atom_site.label_asym_id",
        "_atom_site.label_entity_id",
        "_atom_site.label_seq_id",
        "_atom_site.auth_asym_id",
        "_atom_site.auth_seq_id",
        "_atom_site.Cartn_x",
        "_atom_site.Cartn_y",
        "_atom_site.Cartn_z",
        "HETATM 1 C C1 LIG L 1 . L 1 1.0 2.0 3.0",
        "HETATM 2 O O1 LIG L 1 . L 1 2.4 2.0 3.0",
        "#",
    ]) + "\n"


class MultimodalStructureVerificationTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.conn = self.enterContext(closing(store.open_store(self.work / "gx.db")))
        self.run_id = "gxr_multimodal_01"
        _seed_run(self.conn, self.run_id)
        self.assets = ArtifactService(self.conn)
        gate.ensure_tables(self.conn)

    def test_01_pure_rna_all_atom_settles_eligible_with_chirality_not_applicable(self):
        cif_bytes = _rna_mmcif("A", "GGCUAC").encode("utf-8")
        cif_path = self.work / "rna_only.cif"
        cif_path.write_bytes(cif_bytes)
        parsed = sm.parse_structure_file(cif_path)
        self.assertEqual(sorted(parsed.chains), ["A"])
        ch = parsed.chain("A")
        self.assertIsNotNone(ch)
        self.assertEqual(ch.polymer_type, "rna")
        self.assertEqual(ch.sequence, "GGCUAC")
        self.assertEqual(ch.valid_backbone_fraction, 1.0)
        self.assertEqual(ch.valid_sidechain_atom_fraction, 1.0)
        self.assertTrue(ch.all_atom_assessable)
        self.assertEqual(ch.sidechain_completeness, "COMPLETE")
        self.assertEqual(sm.check_chirality(ch)["verdict"], "NOT_APPLICABLE")

        sha = hashlib.sha256(cif_bytes).hexdigest()
        cohort = {
            "schema": "gx.candidate_cohort/4",
            "cohort_id": "rna-only-1",
            "target_id": "rna_denovo",
            "produced_by": {"capability": "rfdpoly-rna-aptamer-design@1", "env_id": "gx-rfdpoly"},
            "candidates": [{
                "candidate_id": "rna-000",
                "member_id": "rna-000",
                "chemistry": "linear",
                "sequence": "GGCUAC",
                "length": 6,
                "binder_chain": "A",
                "chain_mapping": {"receptor_chains": [], "binder_chain": "A"},
                "structure": {"artifact_ref": "structures/rna_only.cif", "format": "mmcif", "sha256": sha},
            }],
        }
        receipt = sci_verification.verify_staged_job_outputs(
            conn=None,
            run_id=self.run_id,
            job_id="job_rna_only",
            capability="rfdpoly-rna-aptamer-design@1",
            admission=None,
            staged_files={"structures/rna_only.cif": (cif_path, sha)},
            staged_docs={"candidate-cohort.json": cohort},
            bound_outputs={
                "structures/rna_only.cif": {"kind": "mmcif_structure"},
                "candidate-cohort.json": {"kind": "gx_candidate_cohort"},
            },
        )
        self.assertTrue(receipt["schema_validation"]["valid"], receipt["schema_validation"]["errors"])
        self.assertEqual(receipt["overall_scientific_verdict"], "VERIFIED")
        srep = receipt["layer3_coordinate_recomputation"]["structures"][0]
        self.assertEqual(srep["ligand_chain"], "A")
        self.assertEqual(srep["ligand_summary"]["polymer_type"], "rna")
        self.assertEqual(srep["chirality"]["verdict"], "NOT_APPLICABLE")
        elig = {r["downstream_purpose"]: r for r in receipt["consumption_eligibility"]}
        self.assertEqual(elig[gate.PURPOSE_GENERAL]["eligibility_status"], "ELIGIBLE")
        self.assertEqual(elig[gate.PURPOSE_BACKBONE]["eligibility_status"], "ELIGIBLE")
        self.assertIn("all_atom_sidechains", elig[gate.PURPOSE_GENERAL]["verified_dimensions"])
        self.assertNotIn("chirality", elig[gate.PURPOSE_GENERAL]["verified_dimensions"])

    def test_02_protein_rna_and_rna_receptor_respect_declared_roles_and_frozen_clash_cutoff(self):
        # Complex: Chain A = RNA (6 nt), Chain B = Protein (6 aa) placed 2.6 A away along Y (no clash at 2.0 A, clashes at 3.0 A)
        cif_bytes = _rna_mmcif("A", "GGCUAC", protein_chain=("B", "AGASAG", 2.8)).encode("utf-8")
        cif_path = self.work / "complex.cif"
        cif_path.write_bytes(cif_bytes)
        sha = hashlib.sha256(cif_bytes).hexdigest()

        # Orientation 1: Protein B = locked receptor, RNA A = binder
        ts_prot_rec = {
            "schema": "gx.target_spec/1",
            "target_id": "prot_rec",
            "entities": [
                {"chain": "B", "role": "target", "sequence": "AGASAG"},
                {"chain": "A", "role": "binder"},
            ],
        }
        criteria_3a = {
            "dimensions": {"geometry": {"required": True, "closure_required": False, "min_clash_angstrom": 3.0}},
        }
        r1 = sci_verification.verify_staged_job_outputs(
            conn=None, run_id=self.run_id, job_id="job_prot_rec",
            capability="rfdpoly-rna-aptamer-design@1", admission=None,
            staged_files={"complex.cif": (cif_path, sha)}, staged_docs={},
            bound_outputs={"complex.cif": {"kind": "mmcif_structure"}},
            explicit_target_spec=ts_prot_rec, explicit_criteria=criteria_3a,
        )
        s1 = r1["layer3_coordinate_recomputation"]["structures"][0]
        self.assertEqual((s1["receptor_chain"], s1["ligand_chain"]), ("B", "A"))
        self.assertTrue(s1["receptor_conservation"]["conserved"])
        self.assertEqual(s1["clashes_and_hotspots"]["clash_cutoff_angstrom"], 3.0)
        self.assertGreater(s1["clashes_and_hotspots"]["cross_interface_severe_clash_count_range"][0], 0)

        # Orientation 2: RNA A = locked receptor, Protein B = binder (with RNA receptor mutation detected!)
        ts_rna_rec = {
            "schema": "gx.target_spec/1",
            "target_id": "rna_rec",
            "entities": [
                {"chain": "A", "role": "target", "sequence": "GGCUAA"},  # 1-nt mismatch at pos 6
                {"chain": "B", "role": "binder"},
            ],
        }
        r2 = sci_verification.verify_staged_job_outputs(
            conn=None, run_id=self.run_id, job_id="job_rna_rec",
            capability="protein-binder-vs-rna@1", admission=None,
            staged_files={"complex.cif": (cif_path, sha)}, staged_docs={},
            bound_outputs={"complex.cif": {"kind": "mmcif_structure"}},
            explicit_target_spec=ts_rna_rec,
        )
        s2 = r2["layer3_coordinate_recomputation"]["structures"][0]
        self.assertEqual((s2["receptor_chain"], s2["ligand_chain"]), ("A", "B"))
        self.assertFalse(s2["receptor_conservation"]["conserved"])
        self.assertEqual(s2["receptor_conservation"]["mutation_count"], 1)
        self.assertEqual(s2["chirality"]["verdict"], "PASS")
        self.assertEqual(r2["overall_scientific_verdict"], "CONTRADICTED")

    def test_03_four_nampnn_backbone_only_rna_members_bind_and_gate_backbone_only(self):
        seqs = ["GGCUAC", "GCGCAU", "GACCUG", "GUCCGA"]
        staged_files: dict[str, bytes] = {}
        candidates = []
        for idx, seq in enumerate(seqs, start=1):
            rel = f"design_{idx}.cif"
            data = _rna_mmcif("A", seq, backbone_only=True, protein_chain=("B", "AGASAG", 25.0)).encode("utf-8")
            sha = hashlib.sha256(data).hexdigest()
            staged_files[rel] = data
            candidates.append({
                "candidate_id": f"nampnn_{idx}",
                "member_id": f"nampnn_{idx}",
                "chemistry": "linear",
                "sequence": seq,
                "length": len(seq),
                "binder_chain": "A",
                "designed_chains": ["A"],
                "chain_mapping": {"receptor_chains": ["B"], "binder_chain": "A"},
                "structure": {"artifact_ref": rel, "format": "mmcif", "sha256": sha},
            })
        cohort = {
            "schema": "gx.candidate_cohort/4",
            "cohort_id": "nampnn-4-backbone",
            "target_id": "prot_rec",
            "produced_by": {"capability": "nampnn-rna-sequence-design@1", "env_id": "gx-rfdpoly"},
            "candidates": candidates,
        }
        staged_files["candidate-cohort.json"] = json.dumps(cohort).encode("utf-8")
        settled = _run_real_job_settle(
            self.conn, self.assets, run_id=self.run_id, job_id="gxj_nampnn_4",
            capability_id="nampnn-rna-sequence-design", capability_version="1",
            outputs_contract=[
                {"name": "candidate-cohort.json", "kind": "gx_candidate_cohort", "required": True},
                *({"name": f"design_{i}.cif", "kind": "mmcif_structure", "required": True} for i in range(1, 5)),
            ],
            admission_inputs=[],
            staged_files=staged_files,
        )
        self.assertEqual(settled["status"], "SUCCEEDED")
        rec_row = self.conn.execute(
            "SELECT overall_scientific_verdict, receipt_artifact_ref FROM p0_sci_verification_receipts WHERE job_id=?",
            ("gxj_nampnn_4",),
        ).fetchone()
        self.assertEqual(rec_row["overall_scientific_verdict"], "BACKBONE_ONLY_VERIFIED")
        receipt = self.assets.read_json(rec_row["receipt_artifact_ref"])
        self.assertTrue(receipt["schema_validation"]["valid"])
        for row in receipt["consumption_eligibility"]:
            self.assertEqual(row["eligibility_status"], "BACKBONE_ONLY_ELIGIBLE")
            self.assertNotIn("missing_structure_coordinates", row["reason"])
            self.assertIn("all_atom_sidechains", row["missing_dimensions"])
            self.assertNotIn("all_atom_sidechains", row["verified_dimensions"])
        for srep in receipt["layer3_coordinate_recomputation"]["structures"]:
            self.assertEqual(srep["ligand_summary"]["sidechain_completeness"], "BACKBONE_ONLY")
            self.assertFalse(srep["ligand_summary"]["all_atom_assessable"])
            self.assertEqual(srep["clashes_and_hotspots"]["all_atom_clash_status"], "UNASSESSED")

        # Consumption gate: backbone_downstream succeeds; general_downstream is blocked!
        struct_ref, = self.conn.execute(
            "SELECT artifact_ref FROM artifacts WHERE job_id='gxj_nampnn_4' AND rel_path='files/design_1.cif'"
        ).fetchone()
        bb_ok = gate.check_artifact_consumable(
            self.conn, self.run_id, struct_ref, consumer_capability="next-bb@1",
            consumption_path="direct_artifact_ref", explicit_purpose=gate.PURPOSE_BACKBONE,
        )
        self.assertTrue(bb_ok["eligible"])
        with self.assertRaises(gate.ConsumptionEligibilityBlocked):
            gate.check_artifact_consumable(
                self.conn, self.run_id, struct_ref, consumer_capability="next-allatom@1",
                consumption_path="direct_artifact_ref", explicit_purpose=gate.PURPOSE_GENERAL,
            )

    def test_04_partial_rna_omits_all_atom_verification_and_non_polymer_stays_unassessed(self):
        # Partial base on residue 3 -> all_atom_assessable=False, sidechain_completeness=PARTIAL
        partial_path = self.work / "partial_rna.cif"
        partial_data = _rna_mmcif("A", "GGCUAC", omit_base_on_idx=3).encode("utf-8")
        partial_path.write_bytes(partial_data)
        p_struct = sm.parse_structure_file(partial_path)
        ch = p_struct.chain("A")
        self.assertEqual(ch.sidechain_completeness, "PARTIAL")
        self.assertFalse(ch.all_atom_assessable)
        self.assertEqual(sm.check_clashes_and_hotspots(p_struct, ligand_chain_id="A")["all_atom_clash_status"], "UNASSESSED")

        # Non-polymer-only coordinates -> parse_ok=True, INELIGIBLE_UNASSESSED (NOT REJECTED, NOT ELIGIBLE)
        lig_path = self.work / "lig_only.cif"
        lig_data = _non_polymer_only_mmcif().encode("utf-8")
        lig_path.write_bytes(lig_data)
        lig_sha = hashlib.sha256(lig_data).hexdigest()
        r_lig = sci_verification.verify_staged_job_outputs(
            conn=None, run_id=self.run_id, job_id="job_lig_only",
            capability="small-mol-dock@1", admission=None,
            staged_files={"lig_only.cif": (lig_path, lig_sha)}, staged_docs={},
            bound_outputs={"lig_only.cif": {"kind": "mmcif_structure"}},
        )
        self.assertEqual(r_lig["overall_scientific_verdict"], "UNASSESSED")
        self.assertTrue(r_lig["layer3_coordinate_recomputation"]["structures"][0]["parse_ok"])
        for row in r_lig["consumption_eligibility"]:
            self.assertEqual(row["eligibility_status"], "INELIGIBLE_UNASSESSED")
            self.assertEqual(row["reason"], "non_polymer_only_unassessed")

        # Truly empty coordinates -> still REJECTED as empty_structure_zero_atoms
        empty_path = self.work / "empty.cif"
        empty_data = b"data_empty\n#\n"
        empty_path.write_bytes(empty_data)
        r_empty = sci_verification.verify_staged_job_outputs(
            conn=None, run_id=self.run_id, job_id="job_empty",
            capability="rfdpoly-rna-aptamer-design@1", admission=None,
            staged_files={"empty.cif": (empty_path, hashlib.sha256(empty_data).hexdigest())}, staged_docs={},
            bound_outputs={"empty.cif": {"kind": "mmcif_structure"}},
        )
        self.assertEqual(r_empty["overall_scientific_verdict"], "REJECTED")
        self.assertEqual(r_empty["consumption_eligibility"][0]["reason"], "empty_structure_zero_atoms")

    def test_05_member_entity_digest_linear_vs_cyclic_rna_and_slice_reuse(self):
        # Unit-level topology semantics
        d_lin_1 = member_entity_digest({"sequence": "AACG"}, polymer_type="rna", cyclic=False)
        d_lin_2 = member_entity_digest({"sequence": "CGAA"}, polymer_type="rna", cyclic=False)
        d_lin_u = member_entity_digest({"sequence": "AACU"}, polymer_type="rna", cyclic=False)
        self.assertIsNotNone(d_lin_1)
        self.assertIsNotNone(d_lin_2)
        self.assertIsNotNone(d_lin_u)
        self.assertNotEqual(d_lin_1, d_lin_2)
        self.assertEqual(
            member_entity_digest({"sequence": "AACG"}, polymer_type="rna", cyclic=True),
            member_entity_digest({"sequence": "CGAA"}, polymer_type="rna", cyclic=True),
        )
        # Nucleic acid without settled topology returns None (never assumes linear)
        self.assertIsNone(member_entity_digest({"sequence": "AACG"}, polymer_type="rna", cyclic=None))
        # Peptide default behavior remains cyclic-rotation anti-tampering
        self.assertEqual(member_entity_digest({"sequence": "AACG"}), member_entity_digest({"sequence": "CGAA"}))

        # Full DB settlement: uncorroborated candidate chemistry (even peptide head_to_tail_amide OR 'linear')
        # MUST NOT forge nucleic-acid topology without bound TargetSpec or coordinate closure evidence.
        parent_cif = self.work / "rna_parent.cif"
        parent_cif.write_text(_rna_mmcif("A", "GGCUAC", backbone_only=True), encoding="utf-8")
        parent = _publish_file(
            self.conn, self.assets, run_id=self.run_id, namespace=f"{self.run_id}/in",
            rel_path="rna_parent.cif", src=parent_cif, kind="mmcif_structure", origin="INGEST",
        )
        def _seq_member(mid: str, seq: str, verdict: str | None = None, *, chemistry: str = "linear") -> dict:
            ev_id = f"ev-{mid}"
            return {
                "candidate_id": mid,
                "member_id": mid,
                "evaluation_id": ev_id,
                "chemistry": chemistry,
                "sequence": seq,
                "binder_chain": "A",
                "eval_role": "sequence_design",
                "evaluation_lineage": {
                    "evaluation_id": ev_id,
                    "stage": "sequence_design",
                    "parent_match_type": "backbone_input",
                    "input_structure_sha256": parent["sha256"],
                },
                **({"verdicts": {"overall_verdict": verdict}} if verdict else {}),
            }

        uncorroborated_doc = {
            "schema": "gx.candidate_cohort/4",
            "cohort_id": "seq-rna-uncorroborated",
            "target_id": "rna_parent",
            "eval_role": "sequence_design",
            "produced_by": {"capability": "nampnn-rna-sequence-design@1", "env_id": "gx-rfdpoly"},
            "candidates": [
                _seq_member("cand-lin", "AACG", chemistry="linear"),
                _seq_member("cand-pepcyc", "AACG", chemistry="head_to_tail_amide"),
            ],
        }
        self.assertTrue(sci_verification.validate_science_io_document(uncorroborated_doc)["valid"])
        _run_real_job_settle(
            self.conn, self.assets, run_id=self.run_id, job_id="gxj_rna_seq_uncorr",
            capability_id="nampnn-rna-sequence-design", capability_version="1",
            outputs_contract=[{"name": "candidate-cohort.json", "kind": "gx_candidate_cohort", "required": True}],
            admission_inputs=[{"role": "structure", "artifact_ref": parent["artifact_ref"], "sha256": parent["sha256"]}],
            staged_files={"candidate-cohort.json": json.dumps(uncorroborated_doc).encode("utf-8")},
        )
        uncorr_map = {
            r[0]: r[1]
            for r in self.conn.execute(
                "SELECT member_id, member_entity_sha256 FROM p0_consumption_eligibility_log "
                "WHERE job_id='gxj_rna_seq_uncorr' AND downstream_purpose=?",
                (gate.PURPOSE_BACKBONE,),
            ).fetchall()
        }
        self.assertEqual(uncorr_map, {"cand-lin": None, "cand-pepcyc": None})

        # Now supply a frozen TargetSpec explicitly declaring linear topology on RNA chain A ->
        # settlement writes exact directed linear RNA digests and filtered slicing reuses them.
        ts_linear_path = self.work / "ts_rna_linear.json"
        ts_linear_path.write_text(json.dumps({
            "schema": "gx.target_spec/1",
            "target_id": "rna_parent",
            "entities": [{"role": "binder", "chain": "A", "topology": "linear"}],
        }), encoding="utf-8")
        ts_linear = _publish_file(
            self.conn, self.assets, run_id=self.run_id, namespace=f"{self.run_id}/in",
            rel_path="ts_rna_linear.json", src=ts_linear_path, kind="gx_target_spec", origin="INGEST",
        )
        cohort_doc = {
            "schema": "gx.candidate_cohort/4",
            "cohort_id": "seq-rna-1",
            "target_id": "rna_parent",
            "eval_role": "sequence_design",
            "produced_by": {"capability": "nampnn-rna-sequence-design@1", "env_id": "gx-rfdpoly"},
            "candidates": [
                _seq_member("cand-000", "AACG", "REJECTED"),
                _seq_member("cand-001", "CGAA"),
                _seq_member("cand-002", "AACU"),
            ],
        }
        self.assertTrue(
            sci_verification.validate_science_io_document(cohort_doc)["valid"],
            sci_verification.validate_science_io_document(cohort_doc)["errors"],
        )
        settled = _run_real_job_settle(
            self.conn, self.assets, run_id=self.run_id, job_id="gxj_rna_seq_1",
            capability_id="nampnn-rna-sequence-design", capability_version="1",
            outputs_contract=[{"name": "candidate-cohort.json", "kind": "gx_candidate_cohort", "required": True}],
            admission_inputs=[
                {"role": "structure", "artifact_ref": parent["artifact_ref"], "sha256": parent["sha256"]},
                {"role": "target_spec", "artifact_ref": ts_linear["artifact_ref"], "sha256": ts_linear["sha256"]},
            ],
            staged_files={"candidate-cohort.json": json.dumps(cohort_doc).encode("utf-8")},
        )
        self.assertEqual(settled["status"], "SUCCEEDED")
        settled_map = {
            r[0]: r[1]
            for r in self.conn.execute(
                "SELECT member_id, member_entity_sha256 FROM p0_consumption_eligibility_log "
                "WHERE job_id='gxj_rna_seq_1' AND downstream_purpose=?",
                (gate.PURPOSE_BACKBONE,),
            ).fetchall()
        }
        self.assertEqual(settled_map, {"cand-000": d_lin_1, "cand-001": d_lin_2, "cand-002": d_lin_u})

        cohort_ref, = self.conn.execute(
            "SELECT artifact_ref FROM artifacts WHERE job_id='gxj_rna_seq_1' AND rel_path='files/candidate-cohort.json'"
        ).fetchone()
        decision = gate.check_artifact_consumable(
            self.conn, self.run_id, cohort_ref, consumer_capability="collector@1",
            consumption_path="direct_artifact_ref", explicit_purpose=gate.PURPOSE_BACKBONE,
        )
        self.assertTrue(decision["mixed_cohort_requires_slicing"])
        sliced_ref = gate.materialize_filtered_cohort_if_needed(
            self.conn, self.run_id, cohort_ref, decision, purpose=gate.PURPOSE_BACKBONE,
        )
        sliced_map = {
            r[0]: r[1]
            for r in self.conn.execute(
                "SELECT member_id, member_entity_sha256 FROM p0_consumption_eligibility_log WHERE artifact_ref=?",
                (sliced_ref,),
            ).fetchall()
        }
        # Slice MUST carry the exact settled linear RNA digests (not cyclic-peptide rotation digests or None)
        self.assertEqual(sliced_map, {"cand-001": d_lin_2, "cand-002": d_lin_u})

        # Parent RNA carrying explicit terminal covalent _struct_conn -> cyclic RNA digest via _least_rotation
        cyc_text = _rna_mmcif("A", "AACG", backbone_only=True) + (
            "\nloop_\n"
            "_struct_conn.id\n_struct_conn.conn_type_id\n"
            "_struct_conn.ptnr1_auth_asym_id\n_struct_conn.ptnr1_label_asym_id\n"
            "_struct_conn.ptnr1_auth_seq_id\n_struct_conn.ptnr1_label_seq_id\n"
            "_struct_conn.ptnr1_label_comp_id\n_struct_conn.ptnr1_label_atom_id\n"
            "_struct_conn.ptnr2_auth_asym_id\n_struct_conn.ptnr2_label_asym_id\n"
            "_struct_conn.ptnr2_auth_seq_id\n_struct_conn.ptnr2_label_seq_id\n"
            "_struct_conn.ptnr2_label_comp_id\n_struct_conn.ptnr2_label_atom_id\n"
            "c1 covale A A 4 4 G \"O3'\" A A 1 1 A P\n"
        )
        cyc_cif = self.work / "rna_parent_cyc.cif"
        cyc_cif.write_text(cyc_text, encoding="utf-8")
        cyc_parent = _publish_file(
            self.conn, self.assets, run_id=self.run_id, namespace=f"{self.run_id}/in",
            rel_path="rna_parent_cyc.cif", src=cyc_cif, kind="mmcif_structure", origin="INGEST",
        )
        d_cyc = member_entity_digest({"sequence": "AACG"}, polymer_type="rna", cyclic=True)
        cyc_doc = {
            "schema": "gx.candidate_cohort/4",
            "cohort_id": "seq-rna-cyc",
            "target_id": "rna_parent_cyc",
            "eval_role": "sequence_design",
            "produced_by": {"capability": "nampnn-rna-sequence-design@1", "env_id": "gx-rfdpoly"},
            "candidates": [
                {**_seq_member("cyc-1", "AACG"), "evaluation_lineage": {
                    "evaluation_id": "ev-cyc-1", "stage": "sequence_design",
                    "parent_match_type": "backbone_input", "input_structure_sha256": cyc_parent["sha256"],
                }},
                {**_seq_member("cyc-2", "CGAA"), "evaluation_lineage": {
                    "evaluation_id": "ev-cyc-2", "stage": "sequence_design",
                    "parent_match_type": "backbone_input", "input_structure_sha256": cyc_parent["sha256"],
                }},
            ],
        }
        _run_real_job_settle(
            self.conn, self.assets, run_id=self.run_id, job_id="gxj_rna_seq_cyc",
            capability_id="nampnn-rna-sequence-design", capability_version="1",
            outputs_contract=[{"name": "candidate-cohort.json", "kind": "gx_candidate_cohort", "required": True}],
            admission_inputs=[{"role": "structure", "artifact_ref": cyc_parent["artifact_ref"], "sha256": cyc_parent["sha256"]}],
            staged_files={"candidate-cohort.json": json.dumps(cyc_doc).encode("utf-8")},
        )
        cyc_map = {
            r[0]: r[1]
            for r in self.conn.execute(
                "SELECT member_id, member_entity_sha256 FROM p0_consumption_eligibility_log "
                "WHERE job_id='gxj_rna_seq_cyc' AND downstream_purpose=?",
                (gate.PURPOSE_BACKBONE,),
            ).fetchall()
        }
        self.assertEqual(cyc_map, {"cyc-1": d_cyc, "cyc-2": d_cyc})

    def test_06_conformer_digest_v3_distinguishes_polymer_type_and_pdb_chains(self):
        from gx_struct_math import conformer

        self.assertEqual(conformer.DIGEST_VERSION, "gx.conformer_digest/3")
        base_cif = _rna_mmcif("A", "GACG", backbone_only=True)
        # Add explicit _entity_poly / _struct_asym tables and flip ONLY _entity_poly.type
        # from polyribonucleotide -> polydeoxyribonucleotide on identical coordinate lines.
        poly_header = (
            "data_rna_test\n"
            "loop_\n"
            "_entity.id\n"
            "_entity.type\n"
            "1 polymer\n"
            "loop_\n"
            "_entity_poly.entity_id\n"
            "_entity_poly.type\n"
            "1 polyribonucleotide\n"
            "loop_\n"
            "_struct_asym.id\n"
            "_struct_asym.entity_id\n"
            "A 1\n"
        )
        rna_cif = base_cif.replace("data_rna_test\n", poly_header, 1)
        dna_cif = rna_cif.replace("polyribonucleotide", "polydeoxyribonucleotide")
        p_rna = sm.parse_structure_text(rna_cif, fmt="mmcif")
        p_dna = sm.parse_structure_text(dna_cif, fmt="mmcif")
        self.assertEqual(p_rna.chain("A").polymer_type, "rna")
        self.assertEqual(p_dna.chain("A").polymer_type, "dna")
        d_rna = conformer.conformer_digest(conformer.coordinate_facts(rna_cif.encode("utf-8"), chains=("A",)))
        d_dna = conformer.conformer_digest(conformer.coordinate_facts(dna_cif.encode("utf-8"), chains=("A",)))
        self.assertNotEqual(d_rna, d_dna)

        # PDB chains without construct_positions also carry polymer_type in coordinate_facts
        pdb_rna = (
            "ATOM      1  P     G A   1       0.000   0.000   0.000  1.00 20.00           P\n"
            "ATOM      2  O5'   G A   1       1.600   0.000   0.000  1.00 20.00           O\n"
            "ATOM      3  C5'   G A   1       2.800   0.800   0.000  1.00 20.00           C\n"
            "ATOM      4  C4'   G A   1       4.000   0.000   0.000  1.00 20.00           C\n"
            "ATOM      5  O4'   G A   1       4.200  -1.200   0.700  1.00 20.00           O\n"
            "ATOM      6  C3'   G A   1       5.200   0.600   0.000  1.00 20.00           C\n"
            "ATOM      7  O3'   G A   1       6.400   0.000   0.000  1.00 20.00           O\n"
            "ATOM      8  C2'   G A   1       5.200  -0.500   1.000  1.00 20.00           C\n"
            "ATOM      9  O2'   G A   1       6.300  -1.200   1.200  1.00 20.00           O\n"
            "ATOM     10  C1'   G A   1       4.500  -1.500   1.500  1.00 20.00           C\n"
            "END\n"
        )
        facts_pdb = conformer.coordinate_facts(pdb_rna.encode("utf-8"), chains=("A",))
        self.assertEqual(facts_pdb[2], ())  # no construct_positions
        self.assertEqual(facts_pdb[3], (("A", "A", "rna"),))

    def test_07_canonical_projection_1qys_mse_hotspots_and_chain_rename_conservation(self):
        # 1) Real 1QYS MSE A37 -> MET projection keeps 7 matching atoms and NEVER relabels SE as SD
        pdb_1qys = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx/science-root/code/RFDpoly/rf_diffusion/test_data/1qys.pdb")
        if pdb_1qys.is_file():
            parsed_1qys = sm.parse_structure_file(pdb_1qys)
            self.assertIn(("A", 37, ""), parsed_1qys.mod_residues)
            self.assertEqual(parsed_1qys.mod_residues[("A", 37, "")]["parent_comp_id"], "MET")
            proj = sm.project_chain_for_canonical_model(parsed_1qys, target_chain="A")
            self.assertEqual(proj.declared_length, 106)
            self.assertEqual(proj.observed_length, 92)
            self.assertEqual(len(proj.projected_residues), 1)
            pr = proj.projected_residues[0]
            self.assertEqual((pr["auth_seq_id"], pr["orig_comp_id"], pr["model_comp_id"], pr["model_index"]), (37, "MSE", "MET", 35))
            self.assertEqual(pr["kept_atoms"], ["C", "CA", "CB", "CE", "CG", "N", "O"])
            self.assertEqual(pr["omitted_atoms"], ["SE"])
            self.assertNotIn("SD", pr["kept_atoms"])
            # Original parsed structure remains completely unmutated (still MSE with SE)
            orig_res37 = parsed_1qys.chain("A").by_auth_key()[(37, "")]
            self.assertEqual(orig_res37.comp_id, "MSE")
            self.assertIn("SE", orig_res37.atoms)

        # 2) Insertion-code hotspot precision (A10 vs A10A distinct, wrong chain Z10 refused)
        ins_pdb = (
            "ATOM      1  N   ALA A  10       0.000   0.000   0.000  1.00 20.00           N\n"
            "ATOM      2  CA  ALA A  10       1.458   0.000   0.000  1.00 20.00           C\n"
            "ATOM      3  C   ALA A  10       2.009   1.420   0.000  1.00 20.00           C\n"
            "ATOM      4  O   ALA A  10       1.251   2.390   0.000  1.00 20.00           O\n"
            "ATOM      5  CB  ALA A  10       1.960  -0.750  -1.250  1.00 20.00           C\n"
            "ATOM      6  N   GLY A  10A      3.320   1.550   0.000  1.00 20.00           N\n"
            "ATOM      7  CA  GLY A  10A      3.950   2.860   0.000  1.00 20.00           C\n"
            "ATOM      8  C   GLY A  10A      5.450   2.860   0.000  1.00 20.00           C\n"
            "ATOM      9  O   GLY A  10A      6.100   1.820   0.000  1.00 20.00           O\n"
            "END\n"
        )
        p_ins = sm.parse_structure_text(ins_pdb, fmt="pdb")
        proj_ins = sm.project_chain_for_canonical_model(p_ins, target_chain="A")
        labels, recs = proj_ins.map_hotspots(
            [
                {"chain": "A", "number": 10, "scheme": "author", "expected_residue": "ALA"},
                {"chain": "A", "number": "10A", "scheme": "author", "expected_residue": "GLY"},
            ],
            output_chain_letter="B",
        )
        self.assertEqual(labels, ["B1", "B2"])
        self.assertEqual([(r["auth_seq_id"], r["ins_code"]) for r in recs], [(10, ""), (10, "A")])
        with self.assertRaises(ValueError):
            proj_ins.map_hotspots(["Z10"], output_chain_letter="B")

        # 3) Chain-renamed output (original TargetSpec locks protein A, model outputs RNA A + protein B with chain_mapping)
        #    MUST resolve receptor=B, ligand=A(rna), receptor_conservation.conserved=True (NOT CONTRADICTED against RNA!)
        prot_seq = "AAAA"
        rna_seq = "GGCUAC"
        renamed_cif = _rna_mmcif("A", rna_seq, protein_chain=("B", prot_seq, 25.0))
        renamed_path = self.work / "renamed_complex.cif"
        renamed_path.write_text(renamed_cif, encoding="utf-8")
        renamed_sha = hashlib.sha256(renamed_cif.encode("utf-8")).hexdigest()
        ts_doc = {
            "schema": "gx.target_spec/1",
            "target_id": "prot_A_target",
            "entities": [{"role": "target", "chain": "A", "sequence": prot_seq}],
        }
        cohort_doc = {
            "schema": "gx.candidate_cohort/4",
            "cohort_id": "c-renamed",
            "target_id": "prot_A_target",
            "produced_by": {"capability": "rfdpoly-rna-aptamer-design@1", "env_id": "gx-rfdpoly"},
            "candidates": [{
                "candidate_id": "design_0",
                "chemistry": "linear",
                "sequence": rna_seq,
                "chain_mapping": {"receptor_chains": ["B"], "binder_chain": "A", "target_chain_map": {"A": "B"}},
                "structure": {"artifact_ref": "renamed_complex.cif", "format": "mmcif", "sha256": renamed_sha},
            }],
        }
        receipt = sci_verification.verify_staged_job_outputs(
            conn=None, run_id=self.run_id, job_id="job_renamed_chain",
            capability="rfdpoly-rna-aptamer-design@1", admission=None,
            staged_files={"renamed_complex.cif": (renamed_path, renamed_sha)},
            staged_docs={"candidate-cohort.json": cohort_doc},
            explicit_target_spec=ts_doc,
            bound_outputs={"renamed_complex.cif": {"kind": "mmcif_structure"}, "candidate-cohort.json": {"kind": "gx_candidate_cohort"}},
        )
        self.assertEqual(receipt["overall_scientific_verdict"], "VERIFIED")
        st_rep = receipt["layer3_coordinate_recomputation"]["structures"][0]
        self.assertEqual(st_rep["receptor_chain"], "B")
        self.assertEqual(st_rep["ligand_chain"], "A")
        self.assertTrue(st_rep["receptor_conservation"]["conserved"])
        self.assertEqual(st_rep["receptor_conservation"]["mutation_count"], 0)
        self.assertEqual(st_rep["receptor_conservation"]["source_chain_id"], "A")
        self.assertEqual(st_rep["receptor_conservation"]["output_chain_id"], "B")

    def test_08_fold_serializers_preserve_x_protenix_ids_and_never_silently_drop_chains(self):
        # 1) Complex with 'X' in protein chain -> BOTH AF3 and Protenix preserve BOTH chains & explicit IDs
        chains_with_x = [
            {"chain_id": "A", "role": "receptor", "polymer_type": "peptide_l", "sequence": "ACDEFXGHIK"},
            {"chain_id": "B", "role": "binder", "polymer_type": "rna", "sequence": "GGGCCC"},
        ]
        af3, af3_err = sm.serialize_af3_request(name="complex_x", chains=chains_with_x, seed=1)
        ptx, ptx_err = sm.serialize_protenix_request(name="complex_x", chains=chains_with_x)
        self.assertIsNone(af3_err)
        self.assertIsNone(ptx_err)
        self.assertEqual(len(af3["sequences"]), 2)
        self.assertEqual(af3["sequences"][0]["protein"]["id"], "A")
        self.assertEqual(af3["sequences"][0]["protein"]["sequence"], "ACDEFXGHIK")
        self.assertEqual(af3["sequences"][1]["rna"]["id"], "B")
        self.assertEqual(len(ptx[0]["sequences"]), 2)
        self.assertEqual(ptx[0]["sequences"][0]["proteinChain"]["id"], ["A"])
        self.assertEqual(ptx[0]["sequences"][0]["proteinChain"]["sequence"], "ACDEFXGHIK")
        self.assertEqual(ptx[0]["sequences"][1]["rnaSequence"]["id"], ["B"])

        # 2) Unsupported polymer type (peptide_d) -> BOTH return (None, reason) atomically (NEVER drop a chain!)
        chains_d = [
            {"chain_id": "A", "role": "receptor", "polymer_type": "peptide_d", "sequence": "ACDEF"},
            {"chain_id": "B", "role": "binder", "polymer_type": "rna", "sequence": "GGGCCC"},
        ]
        af3_d, af3_d_err = sm.serialize_af3_request(name="complex_d", chains=chains_d)
        ptx_d, ptx_d_err = sm.serialize_protenix_request(name="complex_d", chains=chains_d)
        self.assertIsNone(af3_d)
        self.assertIn("peptide_d", af3_d_err or "")
        self.assertIsNone(ptx_d)
        self.assertIn("peptide_d", ptx_d_err or "")

        # 3) Backend-specific capability difference (selenocysteine 'U' in protein): AF3 accepts [A-Z]+,
        #    Protenix skips only its own request with explicit reason (zero chain dropping!).
        chains_u = [
            {"chain_id": "A", "role": "receptor", "polymer_type": "peptide_l", "sequence": "ACDUF"},
            {"chain_id": "B", "role": "binder", "polymer_type": "rna", "sequence": "GGGCCC"},
        ]
        af3_u, af3_u_err = sm.serialize_af3_request(name="complex_u", chains=chains_u)
        ptx_u, ptx_u_err = sm.serialize_protenix_request(name="complex_u", chains=chains_u)
        self.assertIsNone(af3_u_err)
        self.assertEqual(len(af3_u["sequences"]), 2)
        self.assertIsNone(ptx_u)
        self.assertIn("protenix_unsupported_protein_symbols:A:U", ptx_u_err or "")


if __name__ == "__main__":
    unittest.main()
