"""Step 4B Independent Biology Science Layer Acceptance Suite.

Independently verifies EVERY historical multi-chain, subchain, all-atom co-chain ligand,
water/bystander isolation, chemical identity, multi-format CIF/PDB verification & slicing,
single-evaluation counting, atomic rank-1 handoff publication, tri-state orthogonality,
MSA/template SHA-256 disambiguation, and PEP 660 `gx-bio-entity` + `org.gx.bio-verifier@1.0.0`
integration contract.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import gx_bio_entity as gbe
from gx_core.capabilities import environments
from gx_core.jobs import verification as verification_mod
from gx_core.p0 import consumption_gate, lineage_orthogonality
from gx_core.plugins import loader
from gx_core.plugins.catalog import package_digest

REPO_ROOT = Path(__file__).resolve().parents[2]
GXH_ROOT = REPO_ROOT / "gx-h"
BIO_VERIFIER_DIR = GXH_ROOT / "plugins/installed/org.gx.bio-verifier/1.0.0"
NACRAFT_DIR = GXH_ROOT / "plugins/installed/org.gx.model-nacraft/1.0.0"
RFDPOLY11_DIR = GXH_ROOT / "plugins/installed/org.gx.model-rfdpoly/1.1.0"
BOLTZ1_CCD_PKL = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx/weights/boltz1/ccd.pkl")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_subchain_pq_cif(path: Path) -> None:
    """Legal mmCIF where author chain B contains two distinct polymer subchains:
    P (4 residues, 20 heavy atoms: ALA, GLY, ALA, GLY -> 5+4+5+4? Let's give each res exact 5 atoms -> 20 and 15!).
    """
    lines = [
        "data_subchain_pq",
        "loop_",
        "_atom_site.group_PDB",
        "_atom_site.id",
        "_atom_site.type_symbol",
        "_atom_site.label_atom_id",
        "_atom_site.label_alt_id",
        "_atom_site.label_comp_id",
        "_atom_site.label_asym_id",
        "_atom_site.label_entity_id",
        "_atom_site.label_seq_id",
        "_atom_site.Cartn_x",
        "_atom_site.Cartn_y",
        "_atom_site.Cartn_z",
        "_atom_site.occupancy",
        "_atom_site.B_iso_or_equiv",
        "_atom_site.auth_seq_id",
        "_atom_site.auth_comp_id",
        "_atom_site.auth_asym_id",
        "_atom_site.pdbx_PDB_model_num",
    ]
    aid = 1
    # Binder RNA chain A (3 nt, 5 atoms each, far away at x=0)
    for r_i, base in enumerate(("A", "G", "U"), start=1):
        for a_i, (el, aname) in enumerate((("P", "P"), ("C", "C4'"), ("C", "C3'"), ("C", "C1'"), ("O", "O2'"))):
            lines.append(
                f"ATOM {aid} {el} {aname} . {base} A 1 {r_i} {r_i*3.0:.3f} {a_i*1.2:.3f} 0.000 1.00 20.00 {r_i} {base} A 1"
            )
            aid += 1
    # Subchain P under author chain B: 4 ALA residues x 5 heavy atoms = 20 heavy atoms (at z=10.0)
    for r_i, comp in enumerate(("ALA", "VAL", "LEU", "ILE"), start=1):
        for a_i, (el, aname) in enumerate((("N", "N"), ("C", "CA"), ("C", "C"), ("O", "O"), ("C", "CB"))):
            lines.append(
                f"ATOM {aid} {el} {aname} . {comp} P 2 {r_i} {r_i*3.0:.3f} {a_i*1.2:.3f} 10.000 1.00 20.00 {r_i} {comp} B 1"
            )
            aid += 1
    # Subchain Q under SAME author chain B: 3 ALA/SER/THR residues x 5 heavy atoms = 15 heavy atoms (at z=25.0)
    for r_i, comp in enumerate(("SER", "THR", "ASN"), start=1):
        for a_i, (el, aname) in enumerate((("N", "N"), ("C", "CA"), ("C", "C"), ("O", "O"), ("C", "CB"))):
            lines.append(
                f"ATOM {aid} {el} {aname} . {comp} Q 3 {r_i} {r_i*3.0:.3f} {a_i*1.2:.3f} 25.000 1.00 20.00 {100 + r_i} {comp} B 1"
            )
            aid += 1
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_cochain_multiligand_cif(path: Path, *, water_clash: bool = True, include_bystander_x: bool = True) -> None:
    """Complex mmCIF:
      - Chain A: RNA binder (3 nt, at x=0..6, y=0, z=0)
      - Chain B: protein (2 res, z=15) + ATP ligand (res 301, z=16) + GOL ligand (res 302, z=18) + optional HOH at 0.5A from RNA!
      - Chain C: second real protein chain (2 res, z=30) -> tests that B's ligands NEVER steal chain ID 'C'!
      - Optional Chain X: unbound bystander UNL ligand (res 901, z=40)
    """
    lines = [
        "data_cochain_multi",
        "loop_",
        "_atom_site.group_PDB",
        "_atom_site.id",
        "_atom_site.type_symbol",
        "_atom_site.label_atom_id",
        "_atom_site.label_alt_id",
        "_atom_site.label_comp_id",
        "_atom_site.label_asym_id",
        "_atom_site.label_entity_id",
        "_atom_site.label_seq_id",
        "_atom_site.Cartn_x",
        "_atom_site.Cartn_y",
        "_atom_site.Cartn_z",
        "_atom_site.occupancy",
        "_atom_site.B_iso_or_equiv",
        "_atom_site.auth_seq_id",
        "_atom_site.auth_comp_id",
        "_atom_site.auth_asym_id",
        "_atom_site.pdbx_PDB_model_num",
    ]
    aid = 1
    for r_i, base in enumerate(("A", "U", "G"), start=1):
        for a_i, (el, aname) in enumerate((("P", "P"), ("C", "C4'"), ("C", "C3'"), ("C", "C1'"), ("O", "O2'"))):
            lines.append(
                f"ATOM {aid} {el} {aname} . {base} A 1 {r_i} {r_i*2.0:.3f} {a_i*1.0:.3f} 0.000 1.00 20.00 {r_i} {base} A 1"
            )
            aid += 1
    # Protein on chain B
    for r_i, comp in enumerate(("ALA", "VAL"), start=1):
        for a_i, (el, aname) in enumerate((("N", "N"), ("C", "CA"), ("C", "C"), ("O", "O"), ("C", "CB"))):
            lines.append(
                f"ATOM {aid} {el} {aname} . {comp} B 2 {r_i} {r_i*2.0:.3f} {a_i*1.0:.3f} 15.000 1.00 20.00 {r_i} {comp} B 1"
            )
            aid += 1
    # ATP ligand on SAME author chain B (label L1, res 301)
    for a_i, (el, aname) in enumerate((("P", "PA"), ("O", "O1A"), ("C", "C1'"), ("N", "N9"))):
        lines.append(
            f"HETATM {aid} {el} {aname} . ATP L1 3 . {a_i*1.4:.3f} 0.000 16.000 1.00 20.00 301 ATP B 1"
        )
        aid += 1
    # GOL ligand (exact C3O3 heavy atoms!) on SAME author chain B (label L2, res 302)
    for a_i, (el, aname) in enumerate((("C", "C1"), ("O", "O1"), ("C", "C2"), ("O", "O2"), ("C", "C3"), ("O", "O3"))):
        lines.append(
            f"HETATM {aid} {el} {aname} . GOL L2 4 . {a_i*1.4:.3f} 2.000 18.000 1.00 20.00 302 GOL B 1"
        )
        aid += 1
    # Water on SAME author chain B placed 0.5A from RNA atom (2.0, 0.0, 0.0)
    if water_clash:
        lines.append(
            f"HETATM {aid} O O . HOH W1 5 . 2.000 0.000 0.500 1.00 20.00 501 HOH B 1"
        )
        aid += 1
    # Real protein chain C
    for r_i, comp in enumerate(("GLY", "SER"), start=1):
        for a_i, (el, aname) in enumerate((("N", "N"), ("C", "CA"), ("C", "C"), ("O", "O"))):
            lines.append(
                f"ATOM {aid} {el} {aname} . {comp} C 6 {r_i} {r_i*2.0:.3f} {a_i*1.0:.3f} 30.000 1.00 20.00 {r_i} {comp} C 1"
            )
            aid += 1
    # Unbound bystander UNL on chain X
    if include_bystander_x:
        for a_i, (el, aname) in enumerate((("C", "C1"), ("C", "C2"), ("O", "O1"))):
            lines.append(
                f"HETATM {aid} {el} {aname} . UNL X1 7 . {a_i*1.4:.3f} 0.000 40.000 1.00 20.00 901 UNL X 1"
            )
            aid += 1
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_simple_rna_atp_cif_and_pdb(cif_path: Path, pdb_path: Path, *, rna_seq: str = "AUG", ligand_comp: str = "ATP") -> None:
    """Write identical RNA + ligand coordinates in both mmCIF and PDB via Gemmi."""
    import gemmi

    st = gemmi.Structure()
    st.name = "rna_atp"
    model = gemmi.Model(1)

    ch_a = gemmi.Chain("A")
    for idx, ch in enumerate(rna_seq, start=1):
        res = gemmi.Residue()
        res.name = ch
        res.seqid = gemmi.SeqId(idx, " ")
        res.subchain = "A"
        for a_i, (el, aname) in enumerate((("P", "P"), ("C", "C4'"), ("C", "C3'"), ("C", "C1'"), ("O", "O2'"))):
            a = gemmi.Atom()
            a.name = aname
            a.element = gemmi.Element(el)
            a.pos = gemmi.Position(idx * 3.0, a_i * 1.2, 0.0)
            a.occ = 1.0
            a.b_iso = 20.0
            res.add_atom(a)
        ch_a.add_residue(res)
    model.add_chain(ch_a)

    ch_b = gemmi.Chain("B")
    lig = gemmi.Residue()
    lig.name = ligand_comp
    lig.het_flag = "H"
    lig.seqid = gemmi.SeqId(1, " ")
    lig.subchain = "B"
    atoms = (
        (("C", "C1"), ("O", "O1"), ("C", "C2"), ("O", "O2"), ("C", "C3"), ("O", "O3"))
        if ligand_comp == "GOL"
        else (("P", "PA"), ("O", "O1A"), ("C", "C1'"), ("N", "N9"))
    )
    for a_i, (el, aname) in enumerate(atoms):
        a = gemmi.Atom()
        a.name = aname
        a.element = gemmi.Element(el)
        a.pos = gemmi.Position(a_i * 1.4, 0.0, 4.0)
        a.occ = 1.0
        a.b_iso = 20.0
        lig.add_atom(a)
    ch_b.add_residue(lig)
    model.add_chain(ch_b)
    st.add_model(model)
    st.setup_entities()
    st.make_mmcif_document().write_file(str(cif_path))
    st.write_pdb(str(pdb_path))


class Step4BioScienceLayerTests(unittest.TestCase):
    def test_01_pep660_bio_entity_digest_and_verifier_closure(self):
        # 1. Identical PEP 660 content SHA-256 in .venv and gx-nacraft under python -I
        venv_py = str(REPO_ROOT / ".venv/bin/python")
        p_venv = environments.probe(
            {"env_id": "venv", "kind": "VENV", "python_executable": venv_py, "requirements": {"gx-bio-entity": ">=1.0.0", "gemmi": ">=0.7.0"}},
            content_digest_packages=["gx-bio-entity"],
        )
        self.assertEqual(p_venv["status"], "HEALTHY")
        sha_venv = p_venv["package_content_sha256"].get("gx-bio-entity")
        self.assertTrue(sha_venv and len(sha_venv) == 64)

        nac_py = Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx/envs/gx-nacraft/bin/python")
        if nac_py.exists():
            p_nac = environments.probe(
                {"env_id": "gx-nacraft", "kind": "CONDA", "python_executable": str(nac_py), "requirements": {"gx-bio-entity": ">=1.0.0", "gemmi": ">=0.7.0"}},
                content_digest_packages=["gx-bio-entity"],
            )
            self.assertEqual(p_nac["status"], "HEALTHY")
            sha_nac = p_nac["package_content_sha256"].get("gx-bio-entity")
            self.assertTrue(sha_nac and len(sha_nac) == 64)
            # Only require cross-env digest equality when gx-nacraft resolves inside this checkout;
            # during isolated candidate development gx-nacraft points at untouched production gx/repo.
            import subprocess as _sp
            nac_loc = _sp.check_output(
                [str(nac_py), "-I", "-B", "-c", "import gx_bio_entity, pathlib; print(pathlib.Path(gx_bio_entity.__file__).resolve())"],
                text=True,
                timeout=15,
            ).strip()
            if str(REPO_ROOT.resolve()) in nac_loc:
                self.assertEqual(sha_nac, sha_venv)

        # 2. Environment lacking gx-bio-entity fails cleanly (NOT silent degradation!)
        sys_py = "/usr/bin/python3"
        if Path(sys_py).exists():
            p_miss = environments.probe(
                {"env_id": "sys-no-bio", "kind": "SYSTEM_BINARY", "python_executable": sys_py, "requirements": {"gx-bio-entity": ">=1.0.0"}},
                content_digest_packages=["gx-bio-entity"],
            )
            self.assertNotEqual(p_miss["status"], "HEALTHY")

        # 3. Archived historical pins STILL auto-resolve org.gx.bio-verifier@1.0.0 with pinned verifier_digest
        from gx_core.plugins.catalog import Pin
        rfd10_dir = GXH_ROOT / "plugins/installed/org.gx.model-rfdpoly/1.0.0"
        reg = loader.bootstrap(selected=[
            Pin("org.gx.model-nacraft", "1.0.0", package_digest(NACRAFT_DIR)),
            Pin("org.gx.model-rfdpoly", "1.1.0", package_digest(RFDPOLY11_DIR)),
            Pin("org.gx.model-rfdpoly", "1.0.0", package_digest(rfd10_dir)),
            ("org.gx.knowledge.rna-aptamer-design-playbook", "1.0.0"),
        ])
        by_id_ver = {(p.pin.id, p.pin.version): p for p in reg.plugins.values()}
        self.assertIn(("org.gx.bio-verifier", "1.0.0"), by_id_ver)
        self.assertIn(("org.gx.model-nacraft", "1.0.0"), by_id_ver)
        self.assertIn(("org.gx.model-rfdpoly", "1.1.0"), by_id_ver)
        self.assertIn(("org.gx.model-rfdpoly", "1.0.0"), by_id_ver)

        bv_pkg = by_id_ver[("org.gx.bio-verifier", "1.0.0")]
        expected_dig = package_digest(BIO_VERIFIER_DIR)
        self.assertEqual(bv_pkg.pin.digest, expected_dig)
        self.assertIn("org.gx.bio.structure_verifier/1", bv_pkg.contributions.verifiers)

        # Check NACraft manifests pin exact verifier {id, digest} at manifest.applicable_domain
        for mfile in (NACRAFT_DIR / "methods/nacraft-aptamer-design.json", NACRAFT_DIR / "methods/nacraft-protein-design.json"):
            doc = json.loads(mfile.read_text(encoding="utf-8"))
            vdecl = doc["manifest"]["applicable_domain"]["gx.method_contract/1"]["verifier"]
            self.assertEqual(vdecl["id"], "org.gx.bio.structure_verifier/1")
            self.assertEqual(vdecl["digest"], expected_dig)

        # 4. Exercise real v6_method_context dependencies callback signature (capability, executable, *, probe=...)
        nac_pkg = by_id_ver[("org.gx.model-nacraft", "1.0.0")]
        for cap_id in ("nacraft-aptamer-design@1", "nacraft-protein-design@1"):
            gm = nac_pkg.contributions.goal_methods[cap_id]
            self.assertIsNotNone(gm.dependencies)
            captured = {}

            def _fake_probe(interp, reqs, *, source_digest_key=None, content_digest_packages=()):
                captured["interp"] = interp
                captured["reqs"] = dict(reqs)
                captured["cdigs"] = list(content_digest_packages)
                return {"gx-bio-entity": "1.0.0", "package_content_sha256:gx-bio-entity": sha_venv}

            dep_vals = gm.dependencies(cap_id, venv_py, probe=_fake_probe)
            self.assertEqual(captured["interp"], venv_py)
            self.assertIn("gx-bio-entity", captured["reqs"])
            self.assertIn("gx-bio-entity", captured["cdigs"])
            self.assertEqual(dep_vals["package_content_sha256:gx-bio-entity"], sha_venv)

    def test_02_subchains_pq_distinct_in_input_geometry_and_handoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            cif = Path(tmp) / "subchains_pq.cif"
            _write_subchain_pq_cif(cif)
            bundle = gbe.parse_structure(cif)

            p_inst = bundle.by_label("P")
            q_inst = bundle.by_label("Q")
            self.assertEqual(len(p_inst), 1)
            self.assertEqual(len(q_inst), 1)
            # Exact residue and atom counts: 4 res / 20 atoms and 3 res / 15 atoms (NEVER merged 35!)
            self.assertEqual((p_inst[0].length, p_inst[0].heavy_atom_count, p_inst[0].sequence), (4, 20, "AVLI"))
            self.assertEqual((q_inst[0].length, q_inst[0].heavy_atom_count, q_inst[0].sequence), (3, 15, "STN"))

            # Selecting BOTH P and Q in one TargetSpec yields two distinct sequences, coords, and chain IDs
            tspec = {
                "schema": "gx.target_spec/2",
                "entities": [
                    {"role": "receptor", "molecule": "protein", "chain": "B", "label_asym_id": "P"},
                    {"role": "receptor", "molecule": "protein", "chain": "B", "label_asym_id": "Q"},
                ],
            }
            sel = gbe.select_bound_entities(bundle, binder_chains=["A"], target_spec=tspec)
            self.assertEqual(sel.unresolved_reasons, ())
            recs = sel.receptors()
            self.assertEqual(len(recs), 2)
            self.assertEqual([r.sequence for r in recs], ["AVLI", "STN"])
            self.assertEqual([r.instance.heavy_atom_count for r in recs], [20, 15])
            self.assertEqual(len({r.output_chain_id for r in recs}), 2)
            self.assertEqual(set(sel.target_subchain_map.keys()), {"P", "Q"})

            # AF3 & Protenix carry BOTH subchains distinctly
            af3, af3_skip, _ = gbe.serialize_af3_request(sel, name="pq_test")
            ptx, ptx_skip = gbe.serialize_protenix_request(sel, name="pq_test")
            self.assertIsNone(af3_skip)
            self.assertIsNone(ptx_skip)
            af3_prot_seqs = [s["protein"]["sequence"] for s in af3["sequences"] if "protein" in s]
            ptx_prot_seqs = [s["proteinChain"]["sequence"] for s in ptx[0]["sequences"] if "proteinChain" in s]
            self.assertEqual(af3_prot_seqs, ["AVLI", "STN"])
            self.assertEqual(ptx_prot_seqs, ["AVLI", "STN"])

            # Explicit non-existent label_asym_id MUST report unresolved instead of returning merged B!
            bad_spec = {
                "schema": "gx.target_spec/2",
                "entities": [{"role": "receptor", "molecule": "protein", "chain": "B", "label_asym_id": "NO_SUCH"}],
            }
            bad_sel = gbe.select_bound_entities(bundle, binder_chains=["A"], target_spec=bad_spec)
            self.assertIn("unresolved_target_label:NO_SUCH", bad_sel.unresolved_reasons)
            af3_bad, af3_bad_skip, _ = gbe.serialize_af3_request(bad_sel, name="bad_lbl")
            self.assertIsNone(af3_bad)
            self.assertIn("unresolved_target_label:NO_SUCH", af3_bad_skip)

    def test_03_cochain_multiligand_atp_gol_and_bystander_water_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            cif = Path(tmp) / "cochain.cif"
            _write_cochain_multiligand_cif(cif, water_clash=True, include_bystander_x=True)
            bundle = gbe.parse_structure(cif)
            self.assertEqual(bundle.water_count, 1)

            # Bind A (RNA), B (protein + ATP + GOL), and C (protein); X (UNL) is unbound bystander!
            tspec = {
                "schema": "gx.target_spec/2",
                "entities": [
                    {"role": "receptor", "molecule": "protein", "chain": "B"},
                    {"role": "receptor", "molecule": "ligand", "chain": "B", "ccd": "ATP"},
                    {"role": "receptor", "molecule": "ligand", "chain": "B", "ccd": "GOL"},
                    {"role": "receptor", "molecule": "protein", "chain": "C"},
                ],
            }
            sel = gbe.select_bound_entities(bundle, binder_chains=["A"], target_spec=tspec)
            self.assertEqual(sel.unresolved_reasons, ())
            # B's ligands MUST NOT steal chain ID 'C' from real protein chain C, and MUST NOT merge!
            out_ids = [e.output_chain_id for e in sel.entities]
            self.assertEqual(len(out_ids), len(set(out_ids)))
            self.assertEqual(len(out_ids), 5)  # A, B(prot), ATP, GOL, C(prot) — NO X!
            prot_c = [e for e in sel.entities if e.source_auth_asym_id == "C"][0]
            self.assertEqual(prot_c.output_chain_id, "C")

            af3, af3_skip, _ = gbe.serialize_af3_request(sel, name="cochain_ok")
            ptx, ptx_skip = gbe.serialize_protenix_request(sel, name="cochain_ok")
            self.assertIsNone(af3_skip)
            self.assertIsNone(ptx_skip)
            af3_ligs = [s["ligand"]["ccdCodes"] for s in af3["sequences"] if "ligand" in s]
            ptx_ligs = [s["ligand"]["ligand"] for s in ptx[0]["sequences"] if "ligand" in s]
            self.assertEqual(af3_ligs, [["ATP"], ["GOL"]])
            self.assertEqual(ptx_ligs, ["CCD_ATP", "CCD_GOL"])  # NEVER CCD_ATP_GOL!

            # Water placed at 0.5A on author chain B MUST NOT cause false clashes!
            iface = gbe.compute_interface_metrics(sel)
            self.assertEqual(iface["cross_interface_severe_clashes"], 0)
            self.assertGreater(iface["min_heavy_atom_dist_A"], 14.0)

            # Pure ligand-only coordinate file (zero polymers, e.g. intact ATP reference PDB)
            # binds its ligand target naturally when no TargetSpec/target_chain is supplied.
            import gemmi
            atp_only = Path(tmp) / "atp_only.pdb"
            st = gemmi.Structure()
            mdl = gemmi.Model(1)
            ch = gemmi.Chain("A")
            res = gemmi.Residue()
            res.name, res.het_flag, res.seqid, res.subchain = "ATP", "H", gemmi.SeqId(1, " "), "A"
            for i, (el, nm) in enumerate((("P", "PA"), ("O", "O1A"), ("C", "C1'"), ("N", "N9"))):
                a = gemmi.Atom()
                a.name, a.element, a.pos, a.occ, a.b_iso = nm, gemmi.Element(el), gemmi.Position(i * 1.4, 0.0, 0.0), 1.0, 20.0
                res.add_atom(a)
            ch.add_residue(res)
            mdl.add_chain(ch)
            st.add_model(mdl)
            st.setup_entities()
            st.write_pdb(str(atp_only))
            prep_lig = gbe.prepare_target_inputs(structure_path=atp_only)
            self.assertEqual(prep_lig["target_entities"], [("ccd", "ATP")])

            # Also verify RFDpoly 1.1.0 build_fold_requests_bio_entity with chain-only B + C keeps ATP & GOL distinct and drops X!
            sys.path.insert(0, str(RFDPOLY11_DIR / "job-scripts"))
            try:
                import rfdpoly_common as rc11  # type: ignore[import-not-found]
                res11 = rc11.build_fold_requests_bio_entity(
                    name="rfd11_cochain",
                    structure_path=cif,
                    binder_chains=["A"],
                    receptor_chains=["B", "C"],
                )
            finally:
                sys.path.pop(0)
            self.assertIsNone(res11["af3_skip_reason"])
            self.assertIsNone(res11["protenix_skip_reason"])
            ptx11_ligs = [s["ligand"]["ligand"] for s in res11["protenix_request"][0]["sequences"] if "ligand" in s]
            self.assertEqual(ptx11_ligs, ["CCD_ATP", "CCD_GOL"])
            self.assertNotIn("X", [c["source_chain_id"] for c in res11["chains"]])

    def test_04_chemical_identity_tristate_local_ccd_and_dna_chain_map(self):
        with tempfile.TemporaryDirectory() as tmp:
            cif = Path(tmp) / "cochain.cif"
            _write_cochain_multiligand_cif(cif, water_clash=False, include_bystander_x=True)
            bundle = gbe.parse_structure(cif)
            ccd_lookup = gbe.LocalCCDLookup(BOLTZ1_CCD_PKL if BOLTZ1_CCD_PKL.is_file() else None)

            # 1. Protein chain B declared as RNA -> CONTRADICTED (never overwritten!)
            bad_poly = {
                "schema": "gx.target_spec/2",
                "entities": [{"role": "receptor", "molecule": "rna", "chain": "B"}],
            }
            sel_bp = gbe.select_bound_entities(bundle, binder_chains=["A"], target_spec=bad_poly, ccd_lookup=ccd_lookup)
            self.assertEqual(sel_bp.receptors()[0].identity_status, "contradicted")
            self.assertIn("polymer_type_conflict", sel_bp.receptors()[0].identity_detail)
            af3_bp, skip_bp, _ = gbe.serialize_af3_request(sel_bp, name="bad_poly")
            self.assertIsNone(af3_bp)
            self.assertIn("polymer_type_conflict", skip_bp)

            # 2. GOL coordinates declared with official canonical GOL SMILES -> CONFIRMED!
            gol_ok = {
                "schema": "gx.target_spec/2",
                "entities": [{"role": "receptor", "molecule": "ligand", "chain": "B", "label_asym_id": "L2", "smiles": "OCC(O)CO"}],
            }
            sel_gol_ok = gbe.select_bound_entities(bundle, binder_chains=["A"], target_spec=gol_ok, ccd_lookup=ccd_lookup)
            self.assertEqual(sel_gol_ok.receptors()[0].identity_status, "confirmed")
            af3_ok, skip_ok, _ = gbe.serialize_af3_request(sel_gol_ok, name="gol_ok")
            ptx_ok, pskip_ok = gbe.serialize_protenix_request(sel_gol_ok, name="gol_ok")
            self.assertIsNone(skip_ok)
            self.assertIsNone(pskip_ok)
            self.assertEqual(af3_ok["sequences"][1]["ligand"]["smiles"], "OCC(O)CO")

            # 3. GOL coordinates declared with conflicting SMILES CC -> CONTRADICTED!
            gol_bad = {
                "schema": "gx.target_spec/2",
                "entities": [{"role": "receptor", "molecule": "ligand", "chain": "B", "label_asym_id": "L2", "smiles": "CC"}],
            }
            sel_gol_bad = gbe.select_bound_entities(bundle, binder_chains=["A"], target_spec=gol_bad, ccd_lookup=ccd_lookup)
            self.assertEqual(sel_gol_bad.receptors()[0].identity_status, "contradicted")
            af3_gb, skip_gb, _ = gbe.serialize_af3_request(sel_gol_bad, name="gol_bad")
            self.assertIsNone(af3_gb)
            self.assertIn("ligand_formula_mismatch", skip_gb)

            # 4. UNL + explicitly bound SMILES -> UNVERIFIED (preserves legacy compatibility without CONTRADICTED!)
            unl_spec = {
                "schema": "gx.target_spec/2",
                "entities": [{"role": "receptor", "molecule": "ligand", "chain": "X", "smiles": "CCO"}],
            }
            sel_unl = gbe.select_bound_entities(bundle, binder_chains=["A"], target_spec=unl_spec, ccd_lookup=ccd_lookup)
            self.assertEqual(sel_unl.receptors()[0].identity_status, "unverified")
            af3_u, skip_u, _ = gbe.serialize_af3_request(sel_unl, name="unl_ok")
            self.assertIsNone(skip_u)
            self.assertEqual(af3_u["sequences"][1]["ligand"]["smiles"], "CCO")

            # 5. Binder-only mismatch does NOT mark receptor conservation FAIL!
            req_binder_bad = [
                {"chain_id": "A", "coord_chain_id": "A", "role": "binder", "entity_kind": "polymer", "polymer_type": "rna", "sequence": "GGG"},  # actual is AUG
                {"chain_id": "B", "coord_chain_id": "B", "role": "receptor", "entity_kind": "polymer", "polymer_type": "protein", "sequence": "AV"},
            ]
            sel_bb = gbe.select_bound_entities(bundle, required_entities=req_binder_bad)
            self.assertEqual(sel_bb.binders()[0].identity_status, "contradicted")
            rec_cons = gbe.check_receptor_conservation(sel_bb)
            self.assertEqual(rec_cons["verdict"], "PASS")
            self.assertTrue(rec_cons["receptor_conserved"])
            self.assertEqual(rec_cons["total_receptor_mutations"], 0)

    def test_05_two_state_cif_pdb_verifier_slice_and_atomic_top_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            st_dir = out / "structures"
            st_dir.mkdir(parents=True)
            # State 0 (valid RNA=AUG + ATP): both CIF & PDB
            s0_cif, s0_pdb = st_dir / "c0_s0.cif", st_dir / "c0_s0.pdb"
            _write_simple_rna_atp_cif_and_pdb(s0_cif, s0_pdb, rna_seq="AUG", ligand_comp="ATP")
            # State 1 (contradicted RNA=GGG while candidate declares AUG): both CIF & PDB
            s1_cif, s1_pdb = st_dir / "c0_s1.cif", st_dir / "c0_s1.pdb"
            _write_simple_rna_atp_cif_and_pdb(s1_cif, s1_pdb, rna_seq="GGG", ligand_comp="ATP")

            cohort = gbe.build_cohort_v4(
                job_id="gxj_bio_test",
                capability="nacraft-aptamer-design@1",
                stage="generation",
                architecture_family="boltz1",
                stage_role="generation",
                candidates=[{
                    "candidate_id": "cand-0",
                    "sequence": "AUG",
                    "polymer_type": "rna",
                    "rank": 1,
                    "states": [
                        {
                            "state_index": 0,
                            "evaluation_id": "eval_s0",
                            "member_id": "cand-0:s0",
                            "files": [
                                {"format": "cif", "path": "structures/c0_s0.cif", "sha256": _sha256(s0_cif)},
                                {"format": "pdb", "path": "structures/c0_s0.pdb", "sha256": _sha256(s0_pdb)},
                            ],
                            "scores": [{"metric": "boltz1_self_iptm", "value": 0.91, "unit": "1", "scope": {"self_assessment": True}}],
                            "raw_measurements": {"iptm": 0.91},
                            "chain_mapping": {"binder_chain": "A", "receptor_chains": ["B"]},
                            "chemical_identity": {"confirmed": True, "polymer_type": "rna"},
                        },
                        {
                            "state_index": 1,
                            "evaluation_id": "eval_s1",
                            "member_id": "cand-0:s1",
                            "files": [
                                {"format": "cif", "path": "structures/c0_s1.cif", "sha256": _sha256(s1_cif)},
                                {"format": "pdb", "path": "structures/c0_s1.pdb", "sha256": _sha256(s1_pdb)},
                            ],
                            "scores": [{"metric": "boltz1_self_iptm", "value": 0.23, "unit": "1", "scope": {"self_assessment": True}}],
                            "raw_measurements": {"iptm": 0.23},
                            "chain_mapping": {"binder_chain": "A", "receptor_chains": ["B"]},
                            "chemical_identity": {"confirmed": True, "polymer_type": "rna"},
                        },
                    ],
                }],
            )
            # Single raw_measurements per evaluation_id: format copy s0.pdb MUST OMIT raw_measurements (not {})!
            c0 = cohort["candidates"][0]
            self.assertIn("raw_measurements", c0)
            s0_pdb_mem = [m for m in c0["conformer_members"] if (m["structure"].get("artifact_ref") or m["structure"].get("path", "")).endswith("c0_s0.pdb")][0]
            self.assertNotIn("raw_measurements", s0_pdb_mem)
            s1_cif_mem = [m for m in c0["conformer_members"] if (m["structure"].get("artifact_ref") or m["structure"].get("path", "")).endswith("c0_s1.cif")][0]
            s1_pdb_mem = [m for m in c0["conformer_members"] if (m["structure"].get("artifact_ref") or m["structure"].get("path", "")).endswith("c0_s1.pdb")][0]
            self.assertIn("raw_measurements", s1_cif_mem)
            self.assertNotIn("raw_measurements", s1_pdb_mem)

            cohort_path = out / "candidate-cohort.json"
            cohort_path.write_text(json.dumps(cohort, indent=2), encoding="utf-8")

            # Run real org.gx.bio-verifier@1.0.0!
            reg = loader.bootstrap(selected=[("org.gx.bio-verifier", "1.0.0")])
            bv = next(iter(reg.plugins.values())).contributions.verifiers["org.gx.bio.structure_verifier/1"]
            staged = {
                "candidate-cohort.json": (cohort_path, _sha256(cohort_path)),
                "structures/c0_s0.cif": (s0_cif, _sha256(s0_cif)),
                "structures/c0_s0.pdb": (s0_pdb, _sha256(s0_pdb)),
                "structures/c0_s1.cif": (s1_cif, _sha256(s1_cif)),
                "structures/c0_s1.pdb": (s1_pdb, _sha256(s1_pdb)),
            }
            receipt = bv.evaluate(
                job_id="gxj_bio_test",
                run_id="gxr_bio_test",
                capability="nacraft-aptamer-design@1",
                staged_files=staged,
            )
            self.assertEqual(receipt["overall_scientific_verdict"], "PARTIALLY_VERIFIED")
            self.assertTrue(receipt["schema_validation"]["valid"])
            # Verifier library content SHA-256 MUST be recorded in receipt and match environments.probe!
            p_venv = environments.probe(
                {"env_id": "venv", "kind": "VENV", "python_executable": str(REPO_ROOT / ".venv/bin/python"),
                 "requirements": {"gx-bio-entity": ">=1.0.0"}},
                content_digest_packages=["gx-bio-entity"],
            )
            lib_sha = receipt.get("verifier_library_sha256")
            self.assertEqual(lib_sha, p_venv["package_content_sha256"]["gx-bio-entity"])
            self.assertEqual(receipt["layer1_frozen_intent"]["verifier_library_sha256"], lib_sha)
            # Step 9 Stage 1: v1 operator_version matches frozen plugin.py constant (lib_sha stays in verifier_library_sha256)
            self.assertEqual(receipt["operator_version"], bv.operator_version)
            self.assertNotIn(lib_sha[:16], receipt["operator_version"])
            status_by_file = {
                r["output_name"]: r["eligibility_status"]
                for r in receipt["consumption_eligibility"]
                if r["downstream_purpose"] == "general_downstream"
            }
            # CIF and PDB of state0 BOTH ELIGIBLE; CIF and PDB of state1 BOTH INELIGIBLE_CONTRADICTED!
            self.assertEqual(status_by_file["structures/c0_s0.cif"], "ELIGIBLE")
            self.assertEqual(status_by_file["structures/c0_s0.pdb"], "ELIGIBLE")
            self.assertEqual(status_by_file["structures/c0_s1.cif"], "INELIGIBLE_CONTRADICTED")
            self.assertEqual(status_by_file["structures/c0_s1.pdb"], "INELIGIBLE_CONTRADICTED")

            # Round-trip through real SQLite consumption_gate.record_receipt_and_eligibility!
            import sqlite3
            conn = sqlite3.connect(":memory:")
            conn.row_factory = sqlite3.Row
            consumption_gate.ensure_tables(conn)
            with conn:
                consumption_gate.record_receipt_and_eligibility(
                    conn,
                    run_id="gxr_bio_test",
                    job_id="gxj_bio_test",
                    capability="nacraft-aptamer-design@1",
                    receipt_doc=receipt,
                    receipt_artifact_ref="gxa_receipt_test",
                    receipt_sha256="a" * 64,
                    published_by_name={
                        "candidate-cohort.json": {"artifact_ref": "gxa_cohort_test", "sha256": _sha256(cohort_path)},
                        "structures/c0_s0.cif": {"artifact_ref": "gxa_s0_cif", "sha256": _sha256(s0_cif)},
                        "structures/c0_s0.pdb": {"artifact_ref": "gxa_s0_pdb", "sha256": _sha256(s0_pdb)},
                        "structures/c0_s1.cif": {"artifact_ref": "gxa_s1_cif", "sha256": _sha256(s1_cif)},
                        "structures/c0_s1.pdb": {"artifact_ref": "gxa_s1_pdb", "sha256": _sha256(s1_pdb)},
                    },
                )
            db_elig = {
                r["output_name"]: r["eligibility_status"]
                for r in conn.execute(
                    "SELECT output_name, eligibility_status FROM p0_consumption_eligibility WHERE downstream_purpose='general_downstream'"
                ).fetchall()
            }
            self.assertEqual(db_elig["structures/c0_s0.cif"], "ELIGIBLE")
            self.assertEqual(db_elig["structures/c0_s0.pdb"], "ELIGIBLE")
            self.assertEqual(db_elig["structures/c0_s1.cif"], "INELIGIBLE_CONTRADICTED")
            self.assertEqual(db_elig["structures/c0_s1.pdb"], "INELIGIBLE_CONTRADICTED")
            rec_row = conn.execute("SELECT summary_json, operator_version FROM p0_sci_verification_receipts").fetchone()
            summary = json.loads(rec_row["summary_json"])
            self.assertEqual(summary["eligible_member_count"], 2)
            self.assertEqual(summary["blocked_member_count"], 2)
            self.assertEqual(rec_row["operator_version"], bv.operator_version)
            self.assertNotIn(lib_sha[:16], rec_row["operator_version"])
            conn.close()

            # Also verify atomic top-candidate sync clears stale requests when rank-1 changes to requestless winner!
            (out / "handoff-requests").mkdir()
            (out / "handoff-requests/old_af3.json").write_text('{"name":"old"}\n', encoding="utf-8")
            (out / "handoff-requests/old_ptx.json").write_text('[{"name":"old"}]\n', encoding="utf-8")
            gbe.publish_top_candidate_bundle(
                out,
                top_state={
                    "cif_path": "structures/c0_s0.cif",
                    "handoff_requests": {"af3_path": "handoff-requests/old_af3.json", "protenix_path": "handoff-requests/old_ptx.json"},
                },
            )
            self.assertTrue((out / "af3-request.json").exists())
            self.assertTrue((out / "protenix-request.json").exists())
            # Rank-1 switches to candidate B with NO valid requests -> stale files MUST be removed!
            gbe.publish_top_candidate_bundle(
                out,
                top_state={"cif_path": "structures/c0_s1.cif", "handoff_requests": {"af3_path": None, "protenix_path": None}},
            )
            self.assertFalse((out / "af3-request.json").exists())
            self.assertFalse((out / "protenix-request.json").exists())
            self.assertEqual(_sha256(out / "top-candidate.cif"), _sha256(s1_cif))

    def test_06_tristate_orthogonality_and_msa_template_sha256_disambiguation(self):
        # Tri-state orthogonality in gx_core.p0.lineage_orthogonality
        boltz1_gen = [{"capability": "nacraft-aptamer-design@1", "architecture_family": "boltz1", "stage_role": "generation"}]
        o_b2 = lineage_orthogonality.check_orthogonality(boltz1_gen, evaluator_family="boltz2")
        self.assertIs(o_b2["is_cross_architecture_orthogonal"], False)
        self.assertEqual(o_b2["orthogonality_status"], "same_ecosystem_related_architecture")
        self.assertTrue(lineage_orthogonality.is_non_orthogonal_status(o_b2))

        o_af3 = lineage_orthogonality.check_orthogonality(boltz1_gen, evaluator_family="alphafold3")
        self.assertIs(o_af3["is_cross_architecture_orthogonal"], True)
        self.assertEqual(o_af3["orthogonality_status"], "cross_architecture_orthogonal")

        o_unk_eval = lineage_orthogonality.check_orthogonality(boltz1_gen, evaluator_family=None)
        self.assertIsNone(o_unk_eval["is_cross_architecture_orthogonal"])

        mixed_gen = [
            {"architecture_family": "boltz1", "stage_role": "generation"},
            {"architecture_family": "unknown", "stage_role": "generation"},
        ]
        o_mixed = lineage_orthogonality.check_orthogonality(mixed_gen, evaluator_family="alphafold3")
        self.assertIsNone(o_mixed["is_cross_architecture_orthogonal"])
        # None lineage_chain must not raise TypeError, and plugin-declared ecosystem_group works without core table edits!
        o_none = lineage_orthogonality.check_orthogonality(None, evaluator_family="alphafold3")
        self.assertIsNone(o_none["is_cross_architecture_orthogonal"])
        self.assertEqual(o_none["lineage_depth"], 0)
        o_eco = lineage_orthogonality.check_orthogonality(
            [{"architecture_family": "future_gen_v1", "ecosystem_group": "future_eco", "stage_role": "generation"}],
            evaluator_family="future_eval_v2",
            evaluator_ecosystem="future_eco",
        )
        self.assertIs(o_eco["is_cross_architecture_orthogonal"], False)
        self.assertEqual(o_eco["orthogonality_status"], "same_ecosystem_related_architecture")

        # MSA + template content SHA-256 disambiguation
        data_json = {
            "sequences": [
                {
                    "protein": {
                        "id": "A",
                        "sequence": "ACDEFGHIK",
                        "unpairedMsa": ">q\nACDEFGHIK\n>h1\nACDEFGHIR\n",
                        "pairedMsa": "",
                        "templates": [{"mmcif": "data_t1\n# template_1"}],
                    }
                },
                {
                    "protein": {
                        "id": "D",
                        "sequence": "ACDEFGHIK",
                        "unpairedMsa": ">q\nACDEFGHIK\n>h1\nACDEFGHIR\n",
                        "pairedMsa": "",
                        "templates": [{"mmcif": "data_t2\n# DIFFERENT_template_2"}],
                    }
                },
                {
                    "protein": {
                        "id": "BAD",
                        "sequence": "MMMMM",
                        "unpairedMsa": ">q\nWWWWW\n",
                        "pairedMsa": "",
                        "templates": [],
                    }
                },
            ]
        }
        idx = gbe.index_af3_search(data_json)
        # 1. Exact chain rename A -> B succeeds!
        feat_ren, acc_ren = gbe.lookup_msa_template(idx, chain_id="B", source_chain_id="A", sequence="ACDEFGHIK")
        self.assertIsNotNone(feat_ren)
        self.assertEqual(acc_ren["match_mode"], "source_chain_id")
        self.assertEqual(feat_ren["templates"][0]["mmcif"], "data_t1\n# template_1")
        # 2. Sequence-only fallback with same sequence + same MSA + DIFFERENT template content -> REJECTED as ambiguous!
        feat_amb, acc_amb = gbe.lookup_msa_template(idx, chain_id="Z", source_chain_id="Z", sequence="ACDEFGHIK")
        self.assertIsNone(feat_amb)
        self.assertEqual(acc_amb["match_mode"], "ambiguous_same_sequence_different_features")
        # 3. Mismatched A3M query sequence -> REJECTED!
        feat_bad, acc_bad = gbe.lookup_msa_template(idx, chain_id="BAD", source_chain_id="BAD", sequence="MMMMM")
        self.assertIsNone(feat_bad)
        self.assertEqual(acc_bad["match_mode"], "a3m_query_mismatch")

    def test_07_frozen_gx_struct_math_and_zero_plugin_branching_in_core(self):
        # Verify frozen gx_libs/gx_struct_math & handoff_adapters.py via content SHA-256 (works in non-git archives too!)
        import os

        sm_dir = GXH_ROOT / "gx_libs/gx_struct_math"
        h = hashlib.sha256()
        for root_d, dirs, files in os.walk(sm_dir):
            dirs[:] = [x for x in sorted(dirs) if x != "__pycache__"]
            for fn in sorted(files):
                if fn.endswith((".pyc", ".pyo")):
                    continue
                p = Path(root_d) / fn
                h.update(p.relative_to(sm_dir).as_posix().encode("utf-8") + b"\0" + p.read_bytes() + b"\0")
        self.assertEqual(
            h.hexdigest(),
            "c471a240ad3b82bdcf710032b47729d5061cc0c8b07c0413573d9df5e1c599ef",
            "gx_libs/gx_struct_math MUST remain 100% byte-frozen!",
        )
        ha_sha = _sha256(GXH_ROOT / "gx_core/p0/handoff_adapters.py")
        self.assertEqual(
            ha_sha,
            "f7e9643f236da8cf1d3cffd5a71ca094ec8dc3ea2fea7d07e6c880a6665277bf",
            "gx_core/p0/handoff_adapters.py MUST remain 100% unchanged!",
        )
        # Zero 'nacraft' strings anywhere in gx_core source tree!
        for py in (GXH_ROOT / "gx_core").rglob("*.py"):
            self.assertNotIn("nacraft", py.read_text(encoding="utf-8").lower(), f"Found nacraft in {py}")


if __name__ == "__main__":
    unittest.main()
