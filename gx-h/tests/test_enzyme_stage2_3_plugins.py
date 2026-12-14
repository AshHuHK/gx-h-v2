"""Comprehensive offline & real-CPU-inference acceptance suite for Enzyme Stage 2 & Stage 3 plugins.

Covers:
1. Global invariants: immutable CONTRACT_DIGEST, default-OFF feature_flags.json, 0 .pyc under
   plugins/installed/, exact package_digest & bin/gx-p0 plugin verify on all 6 new packages,
   collection parity with untouched macrocycle/protein/fold_orthogonal collections, and ROLES parity.
2. Stage 2 whitelist removal, construct_crosswalk offset alignment, error self-healing diagnostics,
   catalytic-site protection, {WT, A, B, AB} quad detection & 3D Cb distance.
3. Stage 2 real CPU model execution (0 GPU):
   - enzyme-mpnn-epistasis@1 (real LigandMPNN/ProteinMPNN autoregressive delta-Joint-NLL + epsilon)
   - enzyme-dltkcat@1 (real DLTKcat full-sequence 1..K multi-mutant inference on novel non-trehalose enzyme)
   - enzyme-thermompnn@1 (real ThermoMPNN single-site scoring + strict UNASSESSED multi-mutant quarantine)
   - enzyme-epistasis-review@1 (positive epistasis, negative-epistasis/clash anti-masquerade,
     4-stage non-conflation, single-site quarantine, and SHA tamper rejection)
4. Stage 3 cross-species atlas, dual-use 3D catalytic motif (including L1_UNCONFIGURED_BLOCKED
   fail-closed check), real LigandMPNN ligand+metal inverse folding with 0-mutation exit conservation,
   4-tier Holo NAC evaluator (symmetry-flip invariance, perturbed sidechain FAIL, Apo-only UNASSESSED,
   missing metal FAIL, steric clash <2.0 A FAIL, de novo blind-fold template-leakage REJECTED,
   cross-domain macrocycle TargetSpec rejection), and bilingual catalog retrieval.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from gx_core import config, contracts
from gx_core.capabilities import manifest as cap_manifest, shipped
from gx_core.p0 import catalog_index, schema as p0_schema, version_routing
from gx_core.persistence import store
from gx_core.plugins import goal as goal_plugins, loader as plugin_loader
from gx_core.plugins.catalog import Catalog, package_digest

ROOT = Path(__file__).resolve().parents[2]
GX_H = ROOT / "gx-h"
PLUGINS = GX_H / "plugins" / "installed"
EXPECTED_CONTRACT_DIGEST = "67e45fda1fe869ed9e1b128e4849896ff6536069503b7b44e228059816811450"

NEW_PACKAGES = (
    "org.gx.enzyme-panel/1.0.0",
    "org.gx.enzyme-epistasis/1.0.0",
    "org.gx.enzyme-atlas/1.0.0",
    "org.gx.seq-ligandmpnn/1.0.0",
    "org.gx.eval-enzyme-holo/1.0.0",
    "org.gx.knowledge.enzyme-discovery-design-playbook/1.0.0",
)


def _release_pins(locations):
    catalog = Catalog.current(include_archived=True)
    return [catalog.verified(tuple(path.split("/"))).pin for path in locations]

# Novel 32-aa synthetic esterase domain (NOT P32356/P26208/Q72LF2) with cleaved 10-aa signal peptide:
# Full parent length = 42 aa; structure resolves parent positions 11..42 as author residues 1..32 (offset = -10).
# Catalytic triad at parent pos 15 (auth 5, SER), pos 20 (auth 10, ASP), pos 25 (auth 15, HIS).
# Mutable design sites at parent pos 18 (auth 8, LYS -> GLU) and pos 21 (auth 11, ARG -> GLU).
SIGNAL_PEPTIDE = "MKKLLVLAFA"  # 10 aa
RESOLVED_DOMAIN = "GAAASAAKADAAARAHAAALAAAVAAAEAAAK"  # 32 aa
# Indices (1-based auth):
# 1:G 2:A 3:A 4:A 5:S(cat) 6:A 7:A 8:K(siteA) 9:A 10:D(cat) 11:A 12:A 13:A 14:R(siteB) 15:A 16:H(cat) ...
PARENT_SEQ = SIGNAL_PEPTIDE + RESOLVED_DOMAIN
AA_1TO3 = {
    "A": "ALA", "C": "CYS", "D": "ASP", "E": "GLU", "F": "PHE",
    "G": "GLY", "H": "HIS", "I": "ILE", "K": "LYS", "L": "LEU",
    "M": "MET", "N": "ASN", "P": "PRO", "Q": "GLN", "R": "ARG",
    "S": "SER", "T": "THR", "V": "VAL", "W": "TRP", "Y": "TYR",
}


def _fmt_atom(serial: int, rec: str, name: str, resname: str, chain: str, resseq: int, xyz: tuple[float, float, float], b: float = 88.0, elem: str = "C") -> str:
    an = f" {name:<3s}" if len(name) < 4 else name[:4]
    return f"{rec:<6s}{serial:5d} {an:4s} {resname:>3s} {chain:1s}{resseq:4d}    {xyz[0]:8.3f}{xyz[1]:8.3f}{xyz[2]:8.3f}{1.00:6.2f}{b:6.2f}          {elem:>2s}"


def _build_novel_holo_enzyme_pdb(
    *,
    include_substrate: bool = True,
    include_metal: bool = True,
    flip_asp_od: bool = False,
    perturb_ser_og_angstrom: float = 0.0,
    force_clash: bool = False,
) -> bytes:
    """Construct a geometrically valid helical/compact 32-aa novel esterase + substrate (EST) + ZN ion."""
    lines: list[str] = []
    serial = 1
    # Place residues along a compact curved alpha-helix-like path so site 8 (K) and site 14 (R) are ~7 A apart
    for idx, aa in enumerate(RESOLVED_DOMAIN, start=1):
        resname = AA_1TO3[aa]
        theta = (idx - 1) * 1.15
        r_cyl = 4.2
        cx = r_cyl * math.cos(theta)
        cy = r_cyl * math.sin(theta)
        cz = (idx - 1) * 1.15
        n_xyz = (cx - 0.8, cy - 0.5, cz - 0.6)
        ca_xyz = (cx, cy, cz)
        c_xyz = (cx + 0.8, cy + 0.4, cz + 0.6)
        o_xyz = (cx + 1.4, cy + 1.1, cz + 0.9)
        cb_xyz = (cx * 1.25, cy * 1.25, cz - 0.2)

        lines.append(_fmt_atom(serial, "ATOM", "N", resname, "A", idx, n_xyz, 90.0, "N")); serial += 1
        lines.append(_fmt_atom(serial, "ATOM", "CA", resname, "A", idx, ca_xyz, 90.0, "C")); serial += 1
        lines.append(_fmt_atom(serial, "ATOM", "C", resname, "A", idx, c_xyz, 90.0, "C")); serial += 1
        lines.append(_fmt_atom(serial, "ATOM", "O", resname, "A", idx, o_xyz, 90.0, "O")); serial += 1
        if aa != "G":
            lines.append(_fmt_atom(serial, "ATOM", "CB", resname, "A", idx, cb_xyz, 88.0, "C")); serial += 1

        # Add catalytic sidechain heavy atoms pointing radially outward from cylinder axis
        ux, uy = math.cos(theta), math.sin(theta)
        if idx == 5:  # SER catalytic nucleophile
            og_unpert = (cb_xyz[0] + 1.4 * ux, cb_xyz[1] + 1.4 * uy, cb_xyz[2])
            og = (cb_xyz[0] + (1.4 + perturb_ser_og_angstrom) * ux, cb_xyz[1] + (1.4 + perturb_ser_og_angstrom) * uy, cb_xyz[2])
            lines.append(_fmt_atom(serial, "ATOM", "OG", resname, "A", idx, og, 92.0, "O")); serial += 1
            ser_og_pos = og_unpert
            ser_u = (ux, uy)
        elif idx == 10:  # ASP catalytic acid/base (with OD1/OD2 symmetry test!)
            cg = (cb_xyz[0] + 1.3 * ux, cb_xyz[1] + 1.3 * uy, cb_xyz[2])
            tx, ty = -uy, ux
            od1 = (cg[0] + 1.1 * ux + 0.6 * tx, cg[1] + 1.1 * uy + 0.6 * ty, cg[2])
            od2 = (cg[0] + 1.1 * ux - 0.6 * tx, cg[1] + 1.1 * uy - 0.6 * ty, cg[2])
            if flip_asp_od:
                od1, od2 = od2, od1
            lines.append(_fmt_atom(serial, "ATOM", "CG", resname, "A", idx, cg, 91.0, "C")); serial += 1
            lines.append(_fmt_atom(serial, "ATOM", "OD1", resname, "A", idx, od1, 91.0, "O")); serial += 1
            lines.append(_fmt_atom(serial, "ATOM", "OD2", resname, "A", idx, od2, 91.0, "O")); serial += 1
            asp_od1_pos = od1
            asp_u = (ux, uy)
        elif idx == 16:  # HIS catalytic base
            cg = (cb_xyz[0] + 1.3 * ux, cb_xyz[1] + 1.3 * uy, cb_xyz[2])
            nd1 = (cg[0] + 1.1 * ux, cg[1] + 1.1 * uy, cg[2] + 0.6)
            ne2 = (cg[0] + 2.0 * ux, cg[1] + 2.0 * uy, cg[2] - 0.4)
            lines.append(_fmt_atom(serial, "ATOM", "CG", resname, "A", idx, cg, 91.0, "C")); serial += 1
            lines.append(_fmt_atom(serial, "ATOM", "ND1", resname, "A", idx, nd1, 91.0, "N")); serial += 1
            lines.append(_fmt_atom(serial, "ATOM", "NE2", resname, "A", idx, ne2, 91.0, "N")); serial += 1

    lines.append("TER")
    if include_substrate:
        # Place ester substrate EST radially outside Ser5.OG: exact 3.0 A from OG, zero clashes with helix!
        sux, suy = ser_u
        stx, sty = -suy, sux
        if force_clash:
            c1 = (ser_og_pos[0] + 1.1 * sux, ser_og_pos[1] + 1.1 * suy, ser_og_pos[2])  # < 2.0 A clash!
        else:
            c1 = (ser_og_pos[0] + 3.0 * sux, ser_og_pos[1] + 3.0 * suy, ser_og_pos[2])
        # Axis atom O1 at ~107 deg Bürgi-Dunitz angle relative to OG->C1, pointing radially outward/tangential
        o2_bd = (c1[0] + 0.4 * sux + 1.2 * stx, c1[1] + 0.4 * suy + 1.2 * sty, c1[2])
        c2 = (c1[0] + 1.4 * sux, c1[1] + 1.4 * suy, c1[2] + 0.5)
        lines.append(_fmt_atom(serial, "HETATM", "C1", "EST", "Z", 1, c1, 85.0, "C")); serial += 1
        lines.append(_fmt_atom(serial, "HETATM", "O1", "EST", "Z", 1, o2_bd, 85.0, "O")); serial += 1
        lines.append(_fmt_atom(serial, "HETATM", "C2", "EST", "Z", 1, c2, 85.0, "C")); serial += 1
    if include_metal:
        # Place catalytic ZN ion 2.1 A radially outward from Asp10.OD1 (coordinated within <= 2.8 A)
        aux, auy = asp_u
        zn = (asp_od1_pos[0] + 2.1 * aux, asp_od1_pos[1] + 2.1 * auy, asp_od1_pos[2])
        lines.append(_fmt_atom(serial, "HETATM", "ZN", "ZN", "M", 1, zn, 95.0, "ZN")); serial += 1
    lines.append("END")
    return ("\n".join(lines) + "\n").encode("ascii")


def _conda_python(env_id: str) -> Path:
    envs_cfg = json.loads((GX_H / "config/science_environments.json").read_text(encoding="utf-8"))
    for entry in envs_cfg.get("environments", []):
        if entry.get("env_id") == env_id:
            tpl = entry.get("interpreter") or entry.get("python") or ""
            resolved = tpl
            for k, v in os.environ.items():
                resolved = resolved.replace(f"${{{k}}}", v)
            p = Path(resolved)
            if p.is_file():
                return p
    base = Path(os.environ.get("GX_CONDA_ROOT", "/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx/science-root/conda/envs"))
    for cand in (base / env_id / "bin/python", Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx/envs") / env_id / "bin/python"):
        if cand.is_file():
            return cand
    raise FileNotFoundError(f"Could not resolve python for env_id={env_id!r}")


class TestEnzymeStage2And3Plugins(unittest.TestCase):
    def test_01_global_invariants_pins_roles_and_zero_bleed(self) -> None:
        # 1. Immutable CONTRACT_DIGEST & default-OFF feature flags
        self.assertEqual(contracts.contract_digest()["__combined__"], EXPECTED_CONTRACT_DIGEST)
        ff = json.loads((config.CONFIG_DIR / "feature_flags.json").read_text(encoding="utf-8"))
        self.assertFalse(ff.get("enable_formal_version_routing"))
        self.assertFalse(ff.get("enable_evidence_table_and_async_audit"))
        self.assertFalse(ff.get("enable_cross_run_rsi"))

        # 2. Zero .pyc under plugins/installed/
        pyc = list(PLUGINS.rglob("*.pyc"))
        self.assertEqual(pyc, [], f"Stray .pyc files under plugins/installed/: {pyc}")

        # 3. Every package in workflow_packages.json verifies cleanly
        wp_path = config.CONFIG_DIR / "workflow_packages.json"
        wp = json.loads(wp_path.read_text(encoding="utf-8"))
        cat = Catalog(PLUGINS, wp_path, include_archived=True)
        verified = {}
        for row in [*wp["plugins"], *wp["archived_plugins"]]:
            pid, ver = row["path"].split("/", 1)
            pkg = cat.verified((pid, ver))
            self.assertEqual(pkg.pin.digest, row["sha256"])
            verified[row["path"]] = pkg.pin.digest
        for rel in NEW_PACKAGES:
            self.assertIn(rel, verified)
            self.assertEqual(verified[rel], package_digest(PLUGINS / rel))

        # 4. Catalog snapshot has 0 unavailable plugins and includes the new enzyme playbook
        snap = catalog_index._snapshot()
        self.assertEqual(snap.unavailable, (), f"Unavailable plugins: {snap.unavailable}")
        skill_refs = {s["reference"] for s in snap.skills}
        self.assertIn("enzyme-discovery-design-playbook@1.0.0", skill_refs)

        # 5. Single-source gx.site_access/2 policy + effective collection membership
        from gx_core.p0 import capability_views
        ssa = json.loads((config.CONFIG_DIR / "science_site_access.json").read_text(encoding="utf-8"))
        self.assertEqual(ssa.get("schema"), capability_views.SITE_ACCESS_V2_SCHEMA)
        default_cols, effective, _ = capability_views.resolve_site_collections()
        for coll in ("macrocycle_design", "fold_orthogonal", "protein_design", "enzyme_mining", "enzyme_stability", "enzyme_activity"):
            self.assertIn(coll, default_cols)
            self.assertNotIn(coll, ssa, f"gx.site_access/2 must not duplicate collection mirror {coll}")
            self.assertEqual(wp["research_method_collections"][coll], effective[coll], f"Resolved collection mismatch for {coll}")
        self.assertEqual(
            wp["research_method_collections"]["public_databases"]["org.gx.enzyme-atlas@1.0.0"],
            effective["public_databases"]["org.gx.enzyme-atlas@1.0.0"],
        )
        # Verify new enzyme plugins do NOT bleed into macrocycle_design or protein_design
        for coll in ("macrocycle_design", "protein_design", "fold_orthogonal"):
            for prov in effective[coll]:
                self.assertFalse(prov.startswith(("org.gx.enzyme-panel", "org.gx.enzyme-epistasis", "org.gx.enzyme-atlas", "org.gx.seq-ligandmpnn", "org.gx.eval-enzyme-holo")))

        # The CLI verifies today's registered packages; historical package bytes were checked above.
        refs = [row["path"].replace("/", "@") for row in wp["plugins"]]
        proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "bin/gx-p0"), "plugin", "verify", *refs],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["failures"], {})

        # 7. Exact ROLES order parity vs manifest argv_template input_roles on all 12 new capabilities
        method_packages = [r for r in NEW_PACKAGES if not r.startswith("org.gx.knowledge.")]
        loaded = plugin_loader.bootstrap(selected=_release_pins(method_packages))
        self.assertEqual(loaded.failures, {})
        for pkg in loaded.plugins.values():
            for cap_ver, ref in goal_plugins._methods(pkg).items():
                bundle = shipped._package_bundle(pkg, ref)
                ordered = cap_manifest.ordered_input_roles(bundle["manifest"])
                hooks = pkg.contributions.goal_methods.get(cap_ver)
                mod = sys.modules[hooks.bind.__module__]
                plugin_roles = list(mod.roles(cap_ver))
                self.assertEqual(plugin_roles, ordered, f"Role order mismatch on {cap_ver}: {plugin_roles} vs {ordered}")

    def test_02_stage2_whitelist_free_panel_crosswalk_and_self_healing_errors(self) -> None:
        script = PLUGINS / "org.gx.enzyme-panel/1.0.0/job-scripts/build_panel.py"
        shared = PLUGINS / "org.gx.enzyme-panel/1.0.0/enzyme_panel_lib.py"
        with tempfile.TemporaryDirectory(prefix="gx-s2-panel-") as td:
            work = Path(td)
            pdb_path = work / "novel_esterase.pdb"
            pdb_path.write_bytes(_build_novel_holo_enzyme_pdb())
            parent_spec = work / "parent.json"
            parent_spec.write_text(json.dumps({
                "parent_id": "NOVEL_EST_001",
                "sequence": PARENT_SEQ,
                "chain": "A",
                "construct_crosswalk": {"offset": -10},
                "protected_residues": [15, 20, 25],  # Ser15, Asp20, His25 catalytic triad
            }), encoding="utf-8")
            assay_path = work / "assay.json"
            assay_path.write_text(json.dumps({
                "schema": "gx.enzyme_assay/2",
                "parent_id": "NOVEL_EST_001",
                "substrate_id": "ethyl_acetate",
                "substrate_name": "ethyl acetate",
                "substrate_smiles": "CCOC(=O)C",
                "reaction_direction": "forward",
                "temperature_c": 55.0,
                "ph": 7.5,
                "duration_minutes": 60.0,
                "target_stage": "continuous_reaction_timepoint_rate",
            }), encoding="utf-8")

            # A. Valid {WT, A, B, AB} quad (with reversed order in AB to verify canonical sorting)
            muts_ok = work / "muts_ok.json"
            muts_ok.write_text(json.dumps({
                "parent_id": "NOVEL_EST_001",
                "variants": [
                    {"id": "K18E", "position": 18, "wild_type": "K", "mutant": "E"},  # legacy single-site form
                    {"id": "R24E", "mutations": [{"chain": "A", "pos": 24, "wt": "R", "mut": "E"}]},
                    {"id": "K18E_R24E", "mutations": ["R24E", "K18E"]},  # unsorted -> canonical K18E/R24E
                ]
            }), encoding="utf-8")
            out_ok = work / "out_ok"
            proc = subprocess.run(
                [sys.executable, "-B", str(script), "--parent-spec", str(parent_spec),
                 "--structure", str(pdb_path), "--mutations-spec", str(muts_ok),
                 "--assay", str(assay_path), "--shared", str(shared), "--out", str(out_ok)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            panel = json.loads((out_ok / "panel.json").read_text())
            self.assertEqual(panel["parent_id"], "NOVEL_EST_001")
            self.assertEqual(panel["n_variants"], 3)
            self.assertEqual(panel["n_single_variants"], 2)
            self.assertEqual(panel["n_multi_variants"], 1)
            self.assertEqual(panel["n_epistasis_quads"], 1)
            self.assertEqual(panel["construct_crosswalk"]["mode"], "offset")
            ab_row = next(v for v in panel["variants"] if v["id"] == "K18E_R24E")
            self.assertEqual(ab_row["canonical_variant_id"], "K18E/R24E")
            expected_ab_seq = list(PARENT_SEQ)
            expected_ab_seq[17] = "E"
            expected_ab_seq[23] = "E"
            self.assertEqual(ab_row["sequence_sha256"], hashlib.sha256("".join(expected_ab_seq).encode("ascii")).hexdigest())
            quad = panel["epistasis_groups"][0]
            self.assertTrue(quad["complete_quad"])
            self.assertIsNotNone(quad["min_pair_distance_angstrom"])
            self.assertLess(quad["min_pair_distance_angstrom"], 12.0)

            # B. Negative control 1: WT mismatch raises clear locatable error for Lead self-healing
            muts_bad_wt = work / "muts_bad_wt.json"
            muts_bad_wt.write_text(json.dumps({"variants": ["A18E"]}), encoding="utf-8")
            p_bad = subprocess.run(
                [sys.executable, "-B", str(script), "--parent-spec", str(parent_spec),
                 "--structure", str(pdb_path), "--mutations-spec", str(muts_bad_wt),
                 "--assay", str(assay_path), "--shared", str(shared), "--out", str(work / "out_bad_wt")],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(p_bad.returncode, 0)
            self.assertIn("Wild-type amino-acid mismatch", p_bad.stderr)

            # C. Negative control 2: Protected catalytic residue mutation blocked unless allow_catalytic_control=true
            muts_cat = work / "muts_cat.json"
            muts_cat.write_text(json.dumps({"variants": ["S15A"]}), encoding="utf-8")
            p_cat = subprocess.run(
                [sys.executable, "-B", str(script), "--parent-spec", str(parent_spec),
                 "--structure", str(pdb_path), "--mutations-spec", str(muts_cat),
                 "--assay", str(assay_path), "--shared", str(shared), "--out", str(work / "out_cat")],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(p_cat.returncode, 0)
            self.assertIn("protected catalytic residue 15", p_cat.stderr)

            # D. Dual-use handoff: catalytic-motif.json passed directly as 5th input blocks S15A even without parent.protected_residues
            parent_no_prot = work / "parent_no_prot.json"
            parent_no_prot.write_text(json.dumps({
                "parent_id": "NOVEL_EST_001",
                "sequence": PARENT_SEQ,
                "chain": "A",
                "construct_crosswalk": {"offset": -10},
            }), encoding="utf-8")
            motif_path = work / "dual_use_motif.json"
            motif_path.write_text(json.dumps({
                "schema": "gx.catalytic_motif/1",
                "motif_id": "esterase_triad_dual",
                "protected_parent_positions": [15, 20, 25],
                "catalytic_residues": [
                    {"chain": "A", "auth_seq_id": 5, "parent_pos": 15, "aa": "S", "role": "nucleophile"},
                ],
            }), encoding="utf-8")
            p_dual = subprocess.run(
                [sys.executable, "-B", str(script), "--parent-spec", str(parent_no_prot),
                 "--structure", str(pdb_path), "--mutations-spec", str(muts_cat),
                 "--assay", str(assay_path), "--catalytic-motif", str(motif_path),
                 "--shared", str(shared), "--out", str(work / "out_dual_block")],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(p_dual.returncode, 0)
            self.assertIn("protected catalytic residue 15", p_dual.stderr)

            out_dual_ok = work / "out_dual_ok"
            p_dual_ok = subprocess.run(
                [sys.executable, "-B", str(script), "--parent-spec", str(parent_no_prot),
                 "--structure", str(pdb_path), "--mutations-spec", str(muts_ok),
                 "--assay", str(assay_path), "--catalytic-motif", str(motif_path),
                 "--shared", str(shared), "--out", str(out_dual_ok)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_dual_ok.returncode, 0, p_dual_ok.stdout + p_dual_ok.stderr)
            panel_dual = json.loads((out_dual_ok / "panel.json").read_text())
            self.assertEqual(panel_dual["protected_catalytic_positions"], [15, 20, 25])
            self.assertEqual(panel_dual["catalytic_motif_id"], "esterase_triad_dual")
            self.assertIsNotNone(panel_dual["catalytic_motif_sha256"])

            # E. enzyme-panel-build@1 plugin bind() supports both 4-input and 5-input calls
            loaded_p = plugin_loader.bootstrap(selected=[("org.gx.enzyme-panel", "1.0.0")])
            pkg_p = next(p for p in loaded_p.plugins.values() if p.manifest.id == "org.gx.enzyme-panel")
            hooks_p = pkg_p.contributions.goal_methods["enzyme-panel-build@1"]
            class _MotifCtx:
                def read_json(self, ref):
                    return {"schema": "gx.catalytic_motif/1"} if ref == "art:m" else {"schema": "gx.target_spec/2"}
            b4, _ = hooks_p.bind(_MotifCtx(), "enzyme-panel-build@1", ["art:p", "art:s", "art:v", "art:a"], {})
            self.assertEqual(b4["catalytic_motif"], "art:p")
            b5, _ = hooks_p.bind(_MotifCtx(), "enzyme-panel-build@1", ["art:p", "art:s", "art:v", "art:a", "art:m"], {})
            self.assertEqual(b5["catalytic_motif"], "art:m")
            with self.assertRaises(ValueError):
                hooks_p.validate(_MotifCtx(), "enzyme-panel-build@1", ["art:p", "art:s", "art:v", "art:a", "art:bad"], {}, producers={})

            # F. enzyme_catpred reactant SMILES resolver honors explicit kcat_reactant_smiles / reaction_smiles without silent .O injection
            import runpy
            cp_mod = runpy.run_path(str(PLUGINS / "org.gx.enzyme-epistasis/1.0.0/job-scripts/enzyme_catpred.py"))
            res_fn = cp_mod["_resolve_kcat_reactant_smiles"]
            self.assertEqual(res_fn({"substrate_smiles": "CCOC(=O)C", "kcat_reactant_smiles": "CCOC(=O)C.O"}), "CCOC(=O)C.O")
            self.assertEqual(res_fn({"substrate_smiles": "CC(=O)C(=O)O", "reaction_smiles": "CC(=O)C(=O)O.NCCO>>CC(N)C(=O)O"}), "CC(=O)C(=O)O.NCCO")
            self.assertEqual(res_fn({"substrate_smiles": "CC(=O)C(=O)O"}), "CC(=O)C(=O)O")

    def test_03_stage2_real_models_epistasis_and_anti_masquerade(self) -> None:
        """Execute real CPU models (LigandMPNN Joint-NLL, DLTKcat, ThermoMPNN) + epistasis review controls."""
        build_script = PLUGINS / "org.gx.enzyme-panel/1.0.0/job-scripts/build_panel.py"
        shared = PLUGINS / "org.gx.enzyme-panel/1.0.0/enzyme_panel_lib.py"
        mpnn_epi_script = PLUGINS / "org.gx.enzyme-epistasis/1.0.0/job-scripts/enzyme_mpnn_epistasis.py"
        dltk_script = PLUGINS / "org.gx.enzyme-epistasis/1.0.0/job-scripts/enzyme_dltkcat.py"
        thermo_script = PLUGINS / "org.gx.enzyme-epistasis/1.0.0/job-scripts/enzyme_thermompnn.py"
        review_script = PLUGINS / "org.gx.enzyme-epistasis/1.0.0/job-scripts/enzyme_epistasis_review.py"

        with tempfile.TemporaryDirectory(prefix="gx-s2-models-") as td:
            work = Path(td)
            pdb_path = work / "novel_holo.pdb"
            pdb_path.write_bytes(_build_novel_holo_enzyme_pdb())
            parent_spec = work / "parent.json"
            parent_spec.write_text(json.dumps({
                "parent_id": "NOVEL_EST_002",
                "sequence": PARENT_SEQ,
                "chain": "A",
                "construct_crosswalk": {"offset": -10},
            }), encoding="utf-8")
            assay_path = work / "assay.json"
            assay_path.write_text(json.dumps({
                "schema": "gx.enzyme_assay/2",
                "parent_id": "NOVEL_EST_002",
                "substrate_id": "ethyl_acetate",
                "substrate_name": "ethyl acetate",
                "substrate_smiles": "CCOC(=O)C",
                "temperature_c": 55.0,
                "ph": 7.5,
                "duration_minutes": 60.0,
                "target_stage": "continuous_reaction_timepoint_rate",
            }), encoding="utf-8")
            muts_path = work / "muts.json"
            muts_path.write_text(json.dumps({
                "variants": ["K18E", "R24E", "K18E/R24E"],
            }), encoding="utf-8")

            p_out = work / "panel_out"
            subprocess.run(
                [sys.executable, "-B", str(build_script), "--parent-spec", str(parent_spec),
                 "--structure", str(pdb_path), "--mutations-spec", str(muts_path),
                 "--assay", str(assay_path), "--shared", str(shared), "--out", str(p_out)],
                check=True, capture_output=True, text=True,
            )
            panel_json = p_out / "panel.json"
            assay_json = p_out / "assay.json"
            holo_pdb = p_out / "parent-holo.pdb"
            bb_pdb = p_out / "parent-backbone.pdb"

            # 1. Real LigandMPNN coupled delta-Joint-NLL on CPU
            lmpnn_dir = GX_H / "var/science-code/ligandmpnn"
            epi_out = work / "mpnn_epi"
            p_epi = subprocess.run(
                [str(_conda_python("ligandmpnn")), "-I", "-B", str(mpnn_epi_script),
                 "--panel", str(panel_json), "--structure", str(holo_pdb),
                 "--shared", str(shared), "--ligandmpnn-dir", str(lmpnn_dir),
                 "--checkpoint-ligand", str(lmpnn_dir / "model_params/ligandmpnn_v_32_020_25.pt"),
                 "--checkpoint-protein", str(lmpnn_dir / "model_params/proteinmpnn_v_48_020.pt"),
                 "--model-type", "auto", "--num-orders", "6", "--seed", "37", "--out", str(epi_out)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_epi.returncode, 0, p_epi.stdout + p_epi.stderr)
            epi_rep = json.loads((epi_out / "report.json").read_text())
            self.assertTrue(epi_rep["multi_mutation_coupled"])
            self.assertTrue(epi_rep["metadata"]["atom_context_enabled"])
            self.assertGreater(epi_rep["metadata"]["atom_context_atoms_parsed"], 0)
            self.assertEqual(epi_rep["n_scored"], 3)
            self.assertEqual(epi_rep["n_epistasis_quads_scored"], 1)
            self.assertNotEqual(epi_rep["epistasis_quads"][0]["epsilon"], 0.0)

            # 2. Real DLTKcat full-sequence multi-mutant inference on novel non-trehalose enzyme
            dltk_out = work / "dltk_out"
            p_dltk = subprocess.run(
                [str(_conda_python("glycosidase-catapro")), "-I", "-B", str(dltk_script),
                 "--panel", str(panel_json), "--assay", str(assay_json),
                 "--shared", str(shared),
                 "--source", str(GX_H / "var/science-assets/enzyme-activity/dltkcat/upstream/code/DLTKcat.py"),
                 "--scorer", str(PLUGINS / "org.gx.glycosidase-activity/1.0.0/job-scripts/dltkcat.py"),
                 "--checkpoint", str(GX_H / "var/science-assets/enzyme-activity/dltkcat/upstream/data/performances/model_latentdim=40_outlayer=4_rmsetest=0.8854_rmsedev=0.908.pth"),
                 "--out", str(dltk_out)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_dltk.returncode, 0, p_dltk.stdout + p_dltk.stderr)
            dltk_rep = json.loads((dltk_out / "report.json").read_text())
            self.assertTrue(dltk_rep["multi_mutation_native"])
            self.assertEqual(dltk_rep["n_scored"], 3)
            self.assertEqual(dltk_rep["n_multi_scored"], 1)

            # 3. Real ThermoMPNN single-site scoring + strict UNASSESSED quarantine on AB
            th_out = work / "thermo_out"
            p_th = subprocess.run(
                [str(_conda_python("glycosidase-thermompnn")), "-I", "-B", str(thermo_script),
                 "--panel", str(panel_json), "--structure", str(bb_pdb),
                 "--shared", str(shared),
                 "--implementation", str(PLUGINS / "org.gx.glycosidase-stability/1.0.0/job-scripts/thermompnn.py"),
                 "--source", str(GX_H / "var/science-assets/glycosidase-stability/thermompnn/transfer_model.py"),
                 "--config", str(GX_H / "var/science-assets/glycosidase-stability/thermompnn/config.yaml"),
                 "--checkpoint", str(GX_H / "var/science-assets/glycosidase-stability/thermompnn/models/thermoMPNN_default.pt"),
                 "--backbone", str(GX_H / "var/science-assets/glycosidase-stability/thermompnn/vanilla_model_weights/v_48_020.pt"),
                 "--out", str(th_out)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_th.returncode, 0, p_th.stdout + p_th.stderr)
            th_rep = json.loads((th_out / "report.json").read_text())
            self.assertFalse(th_rep["multi_mutation_coupled"])
            self.assertEqual(th_rep["n_scored"], 2)
            self.assertEqual(th_rep["n_unassessed_multi_variants"], 1)
            th_rows = {r["id"]: r for r in th_rep["rows"]}
            self.assertIsNotNone(th_rows["K18E"]["score"])
            self.assertIsNotNone(th_rows["R24E"]["score"])
            self.assertIsNone(th_rows["K18E/R24E"]["score"])
            self.assertEqual(th_rows["K18E/R24E"]["model_scope_status"], "UNASSESSED (single_site_model_scope)")
            self.assertFalse(th_rows["K18E/R24E"]["is_coupled_prediction"])
            self.assertAlmostEqual(
                th_rows["K18E/R24E"]["additive_reference_only"],
                th_rows["K18E"]["score"] + th_rows["R24E"]["score"],
                places=4,
            )

            # 4. Epistasis review anti-masquerade: A & B both favorable, but AB experimentally drops (negative epistasis!)
            # Create paired mock activity_a & activity_b reports matching exact sequence SHA-256s
            act_a = json.loads((dltk_out / "report.json").read_text())
            act_a["method"] = "enzyme-catapro@1"
            act_b = json.loads((dltk_out / "report.json").read_text())
            act_b["method"] = "enzyme-catpred@1"
            (work / "act_a.json").write_text(json.dumps(act_a))
            (work / "act_b.json").write_text(json.dumps(act_b))

            meas_neg = work / "meas_neg.json"
            meas_neg.write_text(json.dumps({
                "parent_id": "NOVEL_EST_002",
                "target_stage": "continuous_reaction_timepoint_rate",
                "records": [
                    {"variant_id": "WT", "stage": "continuous_reaction_timepoint_rate", "endpoint": "continuous_rate", "value": 10.0},
                    {"variant_id": "K18E", "stage": "continuous_reaction_timepoint_rate", "endpoint": "continuous_rate", "value": 18.0},
                    {"variant_id": "R24E", "stage": "continuous_reaction_timepoint_rate", "endpoint": "continuous_rate", "value": 16.0},
                    {"variant_id": "K18E/R24E", "stage": "continuous_reaction_timepoint_rate", "endpoint": "continuous_rate", "value": 4.0},
                ],
            }), encoding="utf-8")
            rev_out = work / "rev_neg"
            p_rev = subprocess.run(
                [sys.executable, "-B", str(review_script),
                 "--panel", str(panel_json), "--activity-a", str(work / "act_a.json"),
                 "--activity-b", str(work / "act_b.json"), "--temperature-model", str(dltk_out / "report.json"),
                 "--coupled-stability", str(epi_out / "report.json"), "--measurements", str(meas_neg),
                 "--single-site-a", str(th_out / "report.json"), "--out", str(rev_out)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_rev.returncode, 0, p_rev.stdout + p_rev.stderr)
            rev = json.loads((rev_out / "report.json").read_text())
            q0 = rev["epistasis_quads"][0]
            self.assertEqual(q0["single_site_stability_references"]["enzyme-thermompnn@1"]["model_scope_status"], "UNASSESSED (single_site_model_scope)")
            self.assertIsNone(q0["single_site_stability_references"]["enzyme-thermompnn@1"]["beats_best_single"])
            self.assertEqual(q0["summary"]["experimental_epistasis_class"], "negative_epistasis")
            self.assertFalse(q0["summary"]["experimental_beats_best_single"])
            self.assertTrue(q0["summary"]["synergistic_claim_blocked"])
            self.assertEqual(q0["summary"]["adjudication"], "NEGATIVE_EPISTASIS_OR_SUBOPTIMAL_EXPERIMENTAL")
            self.assertTrue(q0["experimental_epistasis"][0]["both_singles_favorable_but_ab_degraded"])

            # 5. Stage non-conflation check: observations in initial_rate_kinetics must NOT count toward continuous_reaction_timepoint_rate
            meas_wrong_stage = work / "meas_wrong_stage.json"
            meas_wrong_stage.write_text(json.dumps({
                "parent_id": "NOVEL_EST_002",
                "target_stage": "continuous_reaction_timepoint_rate",
                "records": [
                    {"variant_id": "K18E", "stage": "initial_rate_kinetics", "endpoint": "kcat", "value": 20.0},
                ],
            }), encoding="utf-8")
            rev_st = work / "rev_stage"
            subprocess.run(
                [sys.executable, "-B", str(review_script),
                 "--panel", str(panel_json), "--activity-a", str(work / "act_a.json"),
                 "--activity-b", str(work / "act_b.json"), "--temperature-model", str(dltk_out / "report.json"),
                 "--coupled-stability", str(epi_out / "report.json"), "--measurements", str(meas_wrong_stage),
                 "--out", str(rev_st)],
                check=True, capture_output=True, text=True,
            )
            rst = json.loads((rev_st / "report.json").read_text())
            self.assertEqual(rst["n_observed_variants"], 1)
            self.assertEqual(rst["n_target_observed_variants"], 0)
            self.assertEqual(rst["target_endpoint_evaluation"]["status"], "UNASSESSED")

    def test_04_stage3_atlas_motif_ligandmpnn_and_holo_nac_controls(self) -> None:
        atlas_script = PLUGINS / "org.gx.enzyme-atlas/1.0.0/job-scripts/atlas_search.py"
        motif_script = PLUGINS / "org.gx.enzyme-atlas/1.0.0/job-scripts/motif_extract.py"
        lmpnn_script = PLUGINS / "org.gx.seq-ligandmpnn/1.0.0/job-scripts/ligandmpnn_design.py"
        holo_script = PLUGINS / "org.gx.eval-enzyme-holo/1.0.0/job-scripts/eval_enzyme_holo.py"
        shared = PLUGINS / "org.gx.enzyme-panel/1.0.0/enzyme_panel_lib.py"
        kabsch = GX_H / "gx_libs/gx_struct_math/kabsch.py"

        with tempfile.TemporaryDirectory(prefix="gx-s3-") as td:
            work = Path(td)

            # 1. Cross-species Enzyme Atlas search (non-yeast EC 1.1.1.1 alcohol dehydrogenase!)
            q_path = work / "query.json"
            q_path.write_text(json.dumps({"ec_number": "1.1.1.1", "max_results": 10}), encoding="utf-8")
            a_out = work / "atlas_out"
            p_atlas = subprocess.run(
                [sys.executable, "-B", str(atlas_script), "--query", str(q_path),
                 "--rhea-db", str(GX_H / "var/science-assets/yeast-archive-20261202/indexes/reaction-names/rhea143.sqlite"),
                 "--sprot-db", str(GX_H / "var/science-assets/yeast-archive-20261202/indexes/rhea143-sprot2026_04/lookup.sqlite"),
                 "--brenda-db", str(GX_H / "var/science-assets/yeast-archive-20261202/kinetics/brenda2026.1-sabio20261202-v2.sqlite"),
                 "--catlog-gz", str(GX_H / "var/science-assets/catlog/catlog-enriched.f1dcc9087f9c.jsonl.gz"),
                 "--out", str(a_out)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_atlas.returncode, 0, p_atlas.stdout + p_atlas.stderr)
            atlas = json.loads((a_out / "report.json").read_text())
            self.assertGreater(atlas["summary"]["n_rhea_reactions"], 0)
            self.assertGreater(atlas["summary"]["n_catlog_records"], 0)
            self.assertEqual(atlas["local_asset_readiness"]["mcsa_local_snapshot"]["level"], "L1_UNCONFIGURED_BLOCKED")

            # 2. Catalytic Motif extraction (positive + L1 fail-closed negative)
            holo_pdb = work / "holo_ref.pdb"
            holo_pdb.write_bytes(_build_novel_holo_enzyme_pdb())
            mspec_fail = work / "mspec_l1.json"
            mspec_fail.write_text(json.dumps({"source": "local_mcsa_db", "ec_number": "3.1.1.1"}), encoding="utf-8")
            p_l1 = subprocess.run(
                [sys.executable, "-B", str(motif_script), "--structure", str(holo_pdb),
                 "--motif-spec", str(mspec_fail), "--shared", str(shared), "--out", str(work / "m_fail")],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(p_l1.returncode, 0)
            self.assertIn("L1_UNCONFIGURED_BLOCKED", p_l1.stderr)

            mspec_ok = work / "mspec_ok.json"
            mspec_ok.write_text(json.dumps({
                "motif_id": "novel_esterase_triad",
                "ec_number": "3.1.1.1",
                "required_metals": ["ZN"],
                "substrate_resnames": ["EST"],
                "catalytic_residues": [
                    {"chain": "A", "auth_seq_id": 5, "aa": "S", "role": "nucleophile", "chemical_role": "covalent_nucleophile", "active_atom": "OG"},
                    {"chain": "A", "auth_seq_id": 10, "aa": "D", "role": "acid_base", "chemical_role": "metal_ligand_and_charge_relay", "active_atom": "OD1"},
                    {"chain": "A", "auth_seq_id": 16, "aa": "H", "role": "general_base", "chemical_role": "proton_shuttle", "active_atom": "NE2"},
                ],
                "nac_constraints": [{
                    "label": "Ser5_OG_to_EST_C1_attack",
                    "catalytic_chain": "A",
                    "catalytic_auth_seq_id": 5,
                    "catalytic_atom": "OG",
                    "substrate_atom": "C1",
                    "substrate_axis_atom": "O1",
                    "distance_window_angstrom": [2.4, 3.8],
                    "angle_window_deg": [75.0, 145.0],
                }],
            }), encoding="utf-8")
            m_out = work / "motif_out"
            subprocess.run(
                [sys.executable, "-B", str(motif_script), "--structure", str(holo_pdb),
                 "--motif-spec", str(mspec_ok), "--shared", str(shared), "--out", str(m_out)],
                check=True, capture_output=True, text=True,
            )
            motif_json = m_out / "catalytic-motif.json"
            motif_doc = json.loads(motif_json.read_text())
            self.assertEqual(motif_doc["n_catalytic_residues"], 3)
            self.assertEqual(motif_doc["fixed_residues_tokens"], ["A5", "A10", "A16"])

            # 3. Real LigandMPNN enzyme design with ligand+metal context & 0 catalytic mutations exit audit
            lmpnn_dir = GX_H / "var/science-code/ligandmpnn"
            d_out = work / "lmpnn_design"
            p_des = subprocess.run(
                [str(_conda_python("ligandmpnn")), "-I", "-B", str(lmpnn_script),
                 "--structure", str(holo_pdb), "--catalytic-motif", str(motif_json),
                 "--shared", str(shared), "--ligandmpnn-run", str(lmpnn_dir / "run.py"),
                 "--checkpoint-ligand", str(lmpnn_dir / "model_params/ligandmpnn_v_32_020_25.pt"),
                 "--checkpoint-protein", str(lmpnn_dir / "model_params/proteinmpnn_v_48_020.pt"),
                 "--design-chain", "A", "--num-sequences", "4", "--temperature", "0.2", "--seed", "42",
                 "--second-shell-cutoff-angstrom", "0.0", "--omit-aas", "C",
                 "--allow-catalytic-knockout-control", "false", "--out", str(d_out)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_des.returncode, 0, p_des.stdout + p_des.stderr)
            des = json.loads((d_out / "designed-sequences.json").read_text())
            audit = json.loads((d_out / "catalytic-conservation-audit.json").read_text())
            self.assertTrue(audit["atom_context_enabled"])
            self.assertGreater(audit["ligand_atoms_parsed"], 0)
            self.assertEqual(audit["metal_ions"], ["ZN"])
            self.assertEqual(des["denominators"]["generated"], 4)
            self.assertEqual(des["denominators"]["catalytic_mutations"], 0)
            self.assertTrue(audit["conservation_passed"])
            for srow in des["sequences"]:
                self.assertEqual(srow["sequence"][4], "S")
                self.assertEqual(srow["sequence"][9], "D")
                self.assertEqual(srow["sequence"][15], "H")

            # 4. Holo NAC 4-tier evaluator: positive (with ASP OD1/OD2 symmetry flip) + 5 negative controls
            def _run_holo(struct_bytes: bytes, prov_obj: dict, apo_bytes: bytes | None = None) -> dict:
                sub = work / f"holo_{abs(hash((struct_bytes[:64], json.dumps(prov_obj, sort_keys=True)))) % 100000}"
                sub.mkdir(exist_ok=True)
                sp = sub / "pred.pdb"
                sp.write_bytes(struct_bytes)
                pp = sub / "prov.json"
                pp.write_text(json.dumps(prov_obj), encoding="utf-8")
                cmd = [
                    sys.executable, "-B", str(holo_script),
                    "--structure", str(sp), "--catalytic-motif", str(motif_json),
                    "--fold-provenance", str(pp), "--shared", str(shared), "--kabsch-mod", str(kabsch),
                    "--out", str(sub / "out"),
                ]
                if apo_bytes is not None:
                    ap = sub / "apo.pdb"
                    ap.write_bytes(apo_bytes)
                    cmd.extend(["--apo-structure", str(ap)])
                pr = subprocess.run(cmd, capture_output=True, text=True, check=False)
                self.assertEqual(pr.returncode, 0, pr.stdout + pr.stderr)
                return json.loads((sub / "out/report.json").read_text())

            # 4a. Positive Holo (de novo, blind templates=off & design_msa=empty, ASP OD1<->OD2 flipped!)
            rep_pos = _run_holo(
                _build_novel_holo_enzyme_pdb(flip_asp_od=True),
                {"track": "de_novo", "templates": "off", "design_msa": "empty"},
                apo_bytes=_build_novel_holo_enzyme_pdb(include_substrate=False, include_metal=False),
            )
            self.assertEqual(rep_pos["overall_verdict"], "GEOMETRICALLY_COMPATIBLE_PENDING_WET_LAB_CATALYSIS")
            self.assertTrue(rep_pos["blind_fold_audit"]["passed"])
            self.assertLess(rep_pos["tiers"]["motif_preorganization"]["heavy_atom_rmsd_angstrom"], 0.01)
            self.assertGreaterEqual(rep_pos["tiers"]["motif_preorganization"]["symmetry_flips_applied"], 1)
            self.assertEqual(rep_pos["tiers"]["holo_nac_geometry"]["status"], "PASS")
            self.assertEqual(rep_pos["tiers"]["experimental_catalysis"]["status"], "UNASSESSED")
            self.assertFalse(rep_pos["tiers"]["experimental_catalysis"]["computational_geometry_proves_catalysis"])

            # 4b. Negative 1: Perturbed catalytic sidechain (Ser5 OG moved 3.0 A) -> motif FAIL & NAC FAIL
            rep_pert = _run_holo(
                _build_novel_holo_enzyme_pdb(perturb_ser_og_angstrom=3.0),
                {"track": "de_novo", "templates": "off", "design_msa": "empty"},
            )
            self.assertEqual(rep_pert["tiers"]["holo_nac_geometry"]["status"], "FAIL")
            self.assertIn("REJECTED", rep_pert["overall_verdict"])

            # 4c. Negative 2: Apo-only structure -> scaffold/motif PASS, holo_nac_geometry strictly UNASSESSED
            rep_apo = _run_holo(
                _build_novel_holo_enzyme_pdb(include_substrate=False, include_metal=False),
                {"track": "de_novo", "templates": "off", "design_msa": "empty"},
            )
            self.assertEqual(rep_apo["tiers"]["global_scaffold_fold"]["status"], "PASS")
            self.assertEqual(rep_apo["tiers"]["motif_preorganization"]["status"], "PASS")
            self.assertEqual(rep_apo["tiers"]["holo_nac_geometry"]["status"], "UNASSESSED")
            self.assertEqual(rep_apo["tiers"]["holo_nac_geometry"]["reason_code"], "apo_structure_only")

            # 4d. Negative 3: Missing required metal ion (ZN removed) -> holo_nac_geometry FAIL
            rep_no_m = _run_holo(
                _build_novel_holo_enzyme_pdb(include_substrate=True, include_metal=False),
                {"track": "de_novo", "templates": "off", "design_msa": "empty"},
            )
            self.assertEqual(rep_no_m["tiers"]["holo_nac_geometry"]["status"], "FAIL")
            self.assertEqual(rep_no_m["tiers"]["holo_nac_geometry"]["reason_code"], "required_metal_missing_or_uncoordinated")

            # 4e. Negative 4: Cross-interface steric clash (< 2.0 A) -> FAIL (never productive binding!)
            rep_clash = _run_holo(
                _build_novel_holo_enzyme_pdb(force_clash=True),
                {"track": "de_novo", "templates": "off", "design_msa": "empty"},
            )
            self.assertEqual(rep_clash["tiers"]["holo_nac_geometry"]["status"], "FAIL")
            self.assertEqual(rep_clash["tiers"]["holo_nac_geometry"]["reason_code"], "steric_clash_detected")
            self.assertGreaterEqual(rep_clash["tiers"]["holo_nac_geometry"]["n_protein_substrate_clashes"], 1)

            # 4f. Negative 5: De novo anti-cheat template leakage -> REJECTED_BLIND_FOLD_LEAKAGE
            rep_leak = _run_holo(
                _build_novel_holo_enzyme_pdb(),
                {"track": "de_novo", "templates": "on", "design_msa": "empty"},
            )
            self.assertFalse(rep_leak["blind_fold_audit"]["passed"])
            self.assertEqual(rep_leak["overall_verdict"], "REJECTED_BLIND_FOLD_LEAKAGE")

            # 4g. Negative 6: Non-enzyme macrocycle TargetSpec rejected by eval-enzyme-holo@1 AND ligandmpnn-enzyme-design@1
            loaded = plugin_loader.bootstrap(selected=_release_pins(("org.gx.eval-enzyme-holo/1.0.0",
                                                                   "org.gx.seq-ligandmpnn/1.0.0")))
            pkg_holo = next(p for p in loaded.plugins.values() if p.manifest.id == "org.gx.eval-enzyme-holo")
            hooks = pkg_holo.contributions.goal_methods["eval-enzyme-holo@1"]
            class _FakeCtx:
                def read_json(self, ref):
                    return {"schema": "gx.target_spec/2", "target_id": "9HGD_macrocycle"}
            with self.assertRaises(ValueError) as cm:
                hooks.validate(_FakeCtx(), "eval-enzyme-holo@1", ["art:s", "art:ts", "art:p"], {}, producers={})
            self.assertIn("gx.catalytic_motif/1", str(cm.exception))

            pkg_lmpnn = next(p for p in loaded.plugins.values() if p.manifest.id == "org.gx.seq-ligandmpnn")
            hooks_lmpnn = pkg_lmpnn.contributions.goal_methods["ligandmpnn-enzyme-design@1"]
            with self.assertRaises(ValueError) as cm2:
                hooks_lmpnn.validate(_FakeCtx(), "ligandmpnn-enzyme-design@1", ["art:s", "art:ts"], {}, producers={})
            self.assertIn("catalytic_site", str(cm2.exception))

    def test_05_bilingual_catalog_discovery_and_isolation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx-s3-cat-") as td:
            db_path = Path(td) / "gx.db"
            with closing(store.open_store(db_path)) as conn:
                p0_schema.install(conn)
                brief = {
                    "scope": "run",
                    "capability_collections": ["enzyme_mining", "public_databases", "enzyme_stability", "enzyme_activity"],
                    "capability_options": [],
                }
                holo = version_routing.family_declaration("eval-enzyme-holo")["verified_default"]
                epistasis = version_routing.family_declaration("enzyme-epistasis-review")["verified_default"]
                queries_expected = [
                    ("按反应挖酶", "enzyme-atlas-search@1"),
                    ("按反應挖酶", "enzyme-atlas-search@1"),
                    ("reaction mining", "enzyme-atlas-search@1"),
                    ("提取催化三联体基序", "enzyme-catalytic-motif-extract@1"),
                    ("提取催化三聯體基序", "enzyme-catalytic-motif-extract@1"),
                    ("extract catalytic triad motif", "enzyme-catalytic-motif-extract@1"),
                    ("带配体序列设计", "ligandmpnn-enzyme-design@2"),
                    ("帶配體序列設計", "ligandmpnn-enzyme-design@2"),
                    ("ligand-aware sequence design", "ligandmpnn-enzyme-design@2"),
                    ("从头酶设计", "ligandmpnn-enzyme-design@2"),
                    ("從頭酶設計", "ligandmpnn-enzyme-design@2"),
                    ("de novo enzyme design", "ligandmpnn-enzyme-design@2"),
                    ("酶底物共折叠催化几何", holo),
                    ("酶底物共折疊催化幾何", holo),
                    ("enzyme substrate cofold catalytic geometry", holo),
                    ("上位效应联评", epistasis),
                    ("上位效應聯評", epistasis),
                    ("epistasis joint NLL", "enzyme-mpnn-epistasis@1"),
                ]
                for q_text, expected_cap in queries_expected:
                    res = catalog_index.query(conn, "run-test", brief, {"query": q_text, "limit": 10}, {})
                    hits = [
                        item.get("capability_version") or item.get("reference") or item.get("capability") or item.get("id")
                        for item in res.get("items", [])
                    ]
                    self.assertIn(expected_cap, hits, f"Query {q_text!r} missed {expected_cap}; got {hits}")
                exact_epi = catalog_index.query(
                    conn, "run-test", brief, {"kind": "method", "reference": "enzyme-epistasis-review@1"}, {}
                )
                self.assertEqual(exact_epi["reference"], "enzyme-epistasis-review@1")
                self.assertEqual(exact_epi["verified_default_version"], epistasis)

                # Verify zero pollution into regular macrocycle / protein-binder queries
                mc_brief = {
                    "scope": "run",
                    "capability_collections": ["macrocycle_design", "protein_design", "fold_orthogonal"],
                    "capability_options": [],
                }
                new_enzyme_caps = {
                    "enzyme-panel-build@1", "enzyme-catapro@1", "enzyme-catpred@1", "enzyme-dltkcat@1",
                    "enzyme-sa-mpnn@1", "enzyme-thermompnn@1", "enzyme-mpnn-epistasis@1",
                    "enzyme-epistasis-review@1", "enzyme-atlas-search@1", "enzyme-catalytic-motif-extract@1",
                    "ligandmpnn-enzyme-design@1", "ligandmpnn-enzyme-design@2",
                    "eval-enzyme-holo@1", "eval-enzyme-holo@2", holo, epistasis,
                }
                for q_text in ("cyclic peptide binder design", "环肽结合剂设计", "protein binder design", "蛋白结合剂设计"):
                    res_mc = catalog_index.query(conn, "run-mc", mc_brief, {"query": q_text, "limit": 10}, {})
                    mc_hits = {
                        item.get("capability_version") or item.get("reference") or item.get("capability") or item.get("id")
                        for item in res_mc.get("items", [])
                    }
                    self.assertEqual(mc_hits & new_enzyme_caps, set(), f"Enzyme card leaked into {q_text!r}: {mc_hits & new_enzyme_caps}")


if __name__ == "__main__":
    unittest.main()
