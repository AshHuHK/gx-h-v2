"""Step 10 Batch 2 · Stage 2C.2b Acceptance Tests (Benchmark 2 — Shared Bio mmCIF View, ISOLATED_SITE).

Covers:
1. Pre-edit `@1.0.0` baseline archive integrity (`bc97f4bc` reproducible digest == `be967f06...`,
   strictly distinct from post-edit live `gx-bio-entity` digest), read-only immutable `DepositedEntryView`
   (zero mutable `gemmi` objects exposed, explicit `present`/`missing`/`unknown`/`out_of_scope` provenance),
   and `@1` red / `@2` green vs independent pre-annotated ground truth on real PDB (`1CLL`, `1CRN`, `1QYS`,
   `6BEN`, `6BEN-minus-closure`, `2RE9`) + controlled edge-case (`GXEDGE1`).
2. Frozen 1A compilation of isolated `@2.0.0` plugins (`org.gx.deposited-structure-qc@2.0.0`,
   `org.gx.polymer-record-qc@2.0.0`), real isolated-station Lead Job execution verifying `runtime_dependencies`
   `at_launch`/`at_finish` + `worker_observation` match, 3-state probe distinction (equal / mutated / unobserved),
   and pre-launch missing-dependency `EnvNotReady` refusal (0 jobs created, 0 compute).
3. `archived_structure` collection expansion, exact-version + exact content-digest (`portable_sha256`)
   authorization controls (`@1`-only, `@2`-only, tampered-digest rejection), dual-provider conflict refusal,
   site deny-map enforcement, and Four-Zero + `0` `gx_core/` diff invariants (`BENCH2_SITE: ISOLATED_SITE`).
"""
from __future__ import annotations

from dataclasses import FrozenInstanceError
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import venv

import gemmi

from gx_core import contracts
from gx_core.capabilities import pkg_digest
from gx_core.errors import EnvNotReady
from gx_core.jobs.runner import Runner
from gx_core.plugins import catalog as plugin_catalog
from gx_libs.gx_plugin_build import thin_compiler
import gx_bio_entity
from gx_bio_entity import (
    ALTLOC_POLICY,
    DEPOSITED_VIEW_SCHEMA,
    DepositedEntryView,
    FieldValue,
    SourceLocation,
    load_deposited_mmcif,
)

ROOT = Path(__file__).resolve().parents[2]
GX_H = ROOT / "gx-h"
BASELINE_DIR = GX_H / "tests" / "fixtures" / "step10_stage2c_2b_baseline"
V2_SPECS_DIR = GX_H / "tests" / "fixtures" / "step10_stage2c_2b_v2_specs"

EXPECTED_CONTRACT_DIGEST = "10f2621dac9798d58e0b8b2e2f404d7c3543281b99fc17de1793acdad0a1c142"
EXPECTED_STATIC_INDEX_SHA256 = "a21ebaa824b10160273278f9120151e19b480b17551ce3efd5f3f1c296917c8d"


def _build_isolated_station(
    work_root: Path,
    extra_packages: list[tuple[Path, str]],
    *,
    site_access_override: dict | None = None,
) -> tuple[Path, Path, Path]:
    """Create a self-contained isolated GX station with physical gx_core & plugins (zero mutation to repo)."""
    home = work_root / "gx-h"
    shutil.copytree(GX_H / "config", home / "config", ignore=shutil.ignore_patterns(".plugin-install.lock"))
    shutil.copytree(GX_H / "gx_core", home / "gx_core", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for name in ("gx_libs", "contracts", "adapters"):
        (home / name).symlink_to(GX_H / name, target_is_directory=True)
    install_root = home / "plugins" / "installed"
    wp_path = home / "config" / "workflow_packages.json"
    wp = json.loads(wp_path.read_text(encoding="utf-8"))
    shutil.copytree(GX_H / "plugins" / "installed", install_root, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for src_dir, expected_sha in extra_packages:
        files = plugin_catalog.read_package(src_dir)
        actual_sha = plugin_catalog.digest_files(files)
        assert actual_sha == expected_sha, f"digest mismatch: {actual_sha} != {expected_sha}"
        pmeta = json.loads(files["gx_plugin.json"].decode("utf-8"))
        rel = f"{pmeta['id']}/{pmeta['version']}"
        dest = install_root / rel
        if dest.exists():
            shutil.rmtree(dest)
        for rel_f, data in files.items():
            t = dest / rel_f
            t.parent.mkdir(parents=True, exist_ok=True)
            t.write_bytes(data)
        rec = {"path": rel, "sha256": expected_sha}
        wp["plugins"] = [r for r in wp["plugins"] if r.get("path") != rel]
        wp["plugins"].append(rec)
    wp_path.write_text(json.dumps(wp, indent=2) + "\n", encoding="utf-8")
    if site_access_override is not None:
        (home / "config" / "science_site_access.json").write_text(
            json.dumps(site_access_override, indent=2) + "\n", encoding="utf-8"
        )
    s_idx = home / "config" / "static_catalog_index.json"
    if s_idx.exists():
        s_idx.unlink()
    return home, install_root, wp_path


def _assert_no_gemmi_objects(obj: object, seen: set[int] | None = None) -> None:
    """Recursively verify that no mutable gemmi objects are exposed anywhere in a DepositedEntryView."""
    if seen is None:
        seen = set()
    oid = id(obj)
    if oid in seen:
        return
    seen.add(oid)
    mod_name = type(obj).__module__
    if mod_name.startswith("gemmi"):
        raise AssertionError(f"Mutable gemmi object leaked into read-only view: {type(obj)}")
    if isinstance(obj, (str, bytes, int, float, bool, type(None))):
        return
    if isinstance(obj, (tuple, list, frozenset, set)):
        for item in obj:
            _assert_no_gemmi_objects(item, seen)
        return
    if hasattr(obj, "items"):
        for k, v in obj.items():
            _assert_no_gemmi_objects(k, seen)
            _assert_no_gemmi_objects(v, seen)
        return
    if hasattr(obj, "__dataclass_fields__"):
        for fname in obj.__dataclass_fields__:
            _assert_no_gemmi_objects(getattr(obj, fname), seen)


class TestStage2C2bSharedBioMmcifView(unittest.TestCase):
    def test_01_baseline_archive_repro_read_only_view_and_v1_red_v2_green_truth(self):
        """Archive integrity (T-5), immutable view + provenance (Codex §4.2), and @1 red / @2 green vs independent ground truth."""
        baseline = json.loads((BASELINE_DIR / "baseline_env_and_observations.json").read_text(encoding="utf-8"))
        truth_doc = json.loads((BASELINE_DIR / "independent_ground_truth.json").read_text(encoding="utf-8"))
        entries = truth_doc["entries"]

        # 1) Claude T-5: verify archived @1 baseline commit reproduces exact baseline file hashes AND live digest changed!
        base_commit = baseline["baseline_git_commit"]
        base_files_map = baseline["gx_bio_entity_file_sha256"]
        self.assertGreaterEqual(len(base_files_map), 10)
        for rel, expected_fsha in base_files_map.items():
            if rel.startswith("gx_bio_entity/"):
                git_rel = f"gx-h/gx_libs/gx_bio_entity_pkg/src/{rel}"
                raw = subprocess.check_output(
                    ["git", "--no-optional-locks", "show", f"{base_commit}:{git_rel}"],
                    cwd=str(ROOT),
                )
                self.assertEqual(hashlib.sha256(raw).hexdigest(), expected_fsha, f"Baseline file mismatch for {rel}")
        live_dist_sha = pkg_digest.compute_distribution_digest("gx-bio-entity")
        self.assertIsNotNone(live_dist_sha)
        self.assertNotEqual(
            live_dist_sha,
            baseline["gx_bio_entity_distribution_sha256"],
            "Live gx-bio-entity digest must differ from archived @1 baseline after adding deposited_mmcif.py",
        )

        # 2) Confirm @1 RED archived divergences on BOTH real PDB 1CLL.cif AND controlled GXEDGE1!
        obs_v1 = baseline["baseline_v1_observations"]
        self.assertFalse(obs_v1["1CLL.cif"]["deposited_backbone_qc_v1"]["ok"])
        self.assertTrue(obs_v1["1CLL.cif"]["deposited_polymer_record_qc_v1"]["ok"])
        self.assertFalse(obs_v1["edge_polypeptide_altloc_tritium_covale.cif"]["deposited_backbone_qc_v1"]["ok"])
        self.assertFalse(obs_v1["edge_polypeptide_altloc_tritium_covale.cif"]["deposited_macrocycle_qc_v1"]["ok"])
        self.assertFalse(obs_v1["edge_polypeptide_altloc_tritium_covale.cif"]["deposited_polymer_record_qc_v1"]["ok"])

        # 3) Shared read-only view immutability, zero gemmi leakage, and missing/unknown/out_of_scope provenance
        edge_cif = BASELINE_DIR / "edge_polypeptide_altloc_tritium_covale.cif"
        view_edge = load_deposited_mmcif(edge_cif)
        self.assertIsInstance(view_edge, DepositedEntryView)
        self.assertEqual(view_edge.schema, DEPOSITED_VIEW_SCHEMA)
        self.assertEqual(view_edge.altloc_policy, ALTLOC_POLICY)
        _assert_no_gemmi_objects(view_edge)
        with self.assertRaises(FrozenInstanceError):
            view_edge.entry_id = "MUTATED"  # type: ignore[misc]
        with self.assertRaises(TypeError):
            view_edge.chem_comp_types["GLY"] = "MUTATED"  # type: ignore[index]
        with self.assertRaises(TypeError):
            view_edge.chains[0].positions[0].model1_primary_atoms["CA"] = (0.0, 0.0, 0.0)  # type: ignore[index]

        # Explicit cell-level provenance on unmodified GXEDGE1: EVERY SkippedRecord binds 1-to-1 to its exact cell & status!
        skipped_map = {
            (s.source.category, s.source.row_index, s.source.column): s.reason
            for s in view_edge.skipped_records
        }
        self.assertEqual(
            skipped_map,
            {
                ("_atom_site", 10, "type_symbol"): "hydrogen_isotope",
                ("_atom_site", 11, "type_symbol"): "hydrogen_isotope",
                ("_atom_site", 16, "occupancy"): "missing",
                ("_atom_site", 16, "Cartn_x"): "unknown",
                ("_atom_site", 16, "Cartn_y"): "unknown",
                ("_atom_site", 16, "Cartn_z"): "unknown",
            },
        )
        self.assertEqual(view_edge.backbone_summary()["skipped_atom_records"], 3)
        # On edge CIF, _struct_conn has '.' for ptnr2_alt_id ("missing"), '?' for pdbx_ptnr1_PDB_ins_code ("unknown"),
        # and explicit present '1_555' for symmetry with exact row_index and column provenance.
        disulf_conn = next(c for c in view_edge.connections if c.conn_id == "disulf1")
        self.assertEqual(disulf_conn.partner1.label_alt_id, FieldValue("present", "A", SourceLocation("_struct_conn", 1, "pdbx_ptnr1_label_alt_id")))
        self.assertEqual(disulf_conn.partner2.label_alt_id, FieldValue("missing", None, SourceLocation("_struct_conn", 1, "pdbx_ptnr2_label_alt_id")))
        self.assertEqual(disulf_conn.partner1.pdb_ins_code, FieldValue("unknown", None, SourceLocation("_struct_conn", 1, "pdbx_ptnr1_PDB_ins_code")))
        self.assertEqual(disulf_conn.partner1.symmetry, FieldValue("present", "1_555", SourceLocation("_struct_conn", 1, "ptnr1_symmetry")))
        self.assertEqual(disulf_conn.source, SourceLocation("_struct_conn", 1, "id"))
        # _chem_comp.type preserves exact row_index and status!
        self.assertEqual(view_edge.chem_comp_types["GLY"], FieldValue("present", "peptide linking", SourceLocation("_chem_comp", 0, "type")))
        self.assertEqual(view_edge.chem_comp_types["CYS"], FieldValue("present", "L-peptide linking", SourceLocation("_chem_comp", 1, "type")))
        self.assertEqual(view_edge.chem_comp_types["ALA"], FieldValue("present", "L-peptide linking", SourceLocation("_chem_comp", 2, "type")))

        # Codex R01 B1 & B2 semantic invariance + cell-status controls on mutated in-temp copies of GXEDGE1
        edge_text = edge_cif.read_text(encoding="utf-8")
        base_bb = {k: v for k, v in view_edge.backbone_summary().items() if k != "input_sha256"}
        base_mc = {k: v for k, v in view_edge.macrocycle_summary().items() if k != "input_sha256"}
        base_pr = {k: v for k, v in view_edge.polymer_record_summary().items() if k != "input_sha256"}
        with tempfile.TemporaryDirectory() as td_mut:
            mut_dir = Path(td_mut)
            # B1: bare A vs single-quoted 'A' vs double-quoted "A" (both same-table and cross-table!)
            variants = {
                "single_quote_atom": edge_text.replace("ATOM 9  S  SG  A CYS", "ATOM 9  S  SG  'A' CYS", 1),
                "double_quote_atom": edge_text.replace("ATOM 9  S  SG  A CYS", 'ATOM 9  S  SG  "A" CYS', 1),
                "cross_table_mixed_quotes": (
                    edge_text.replace("ATOM 9  S  SG  A CYS", 'ATOM 9  S  SG  "A" CYS', 1)
                    .replace("2.030 A .", "2.030 'A' .", 1)
                ),
            }
            for vname, vtext in variants.items():
                vp = mut_dir / f"{vname}.cif"
                vp.write_text(vtext, encoding="utf-8")
                vv = load_deposited_mmcif(vp)
                self.assertNotEqual(vv.input_sha256, view_edge.input_sha256)
                self.assertEqual(vv.chains[0].positions[1].named_alt_ids, ("A", "B"), vname)
                self.assertEqual(vv.chains[0].positions[1].model1_atom_alts["SG"], ("A", "B"), vname)
                vpr = vv.polymer_record_summary()
                self.assertEqual(vpr["disulfides"][0]["partners"][0]["model_1_atom_alt_ids"], ["A", "B"], vname)
                self.assertTrue(vpr["disulfides"][0]["partners"][0]["model_1_atom_observed"], vname)
                self.assertEqual({k: v for k, v in vv.backbone_summary().items() if k != "input_sha256"}, base_bb, vname)
                self.assertEqual({k: v for k, v in vv.macrocycle_summary().items() if k != "input_sha256"}, base_mc, vname)
                self.assertEqual({k: v for k, v in vpr.items() if k != "input_sha256"}, base_pr, vname)

            # B1 duplicate alt_id across quote styles ('A' duplicating A on same atom) MUST raise ValueError!
            dup_alt = mut_dir / "dup_alt_quote.cif"
            dup_alt.write_text(
                edge_text.replace(
                    "ATOM 10 S  SG  B CYS A 1 2 ?  4.750  4.100  0.500 0.40 12.0 2 CYS A SG  1",
                    "ATOM 10 S  SG 'A' CYS A 1 2 ?  4.750  4.100  0.500 0.40 12.0 2 CYS A SG  1",
                    1,
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "Duplicate model-1 atom site"):
                load_deposited_mmcif(dup_alt)

            # B2 Spot 2: _chem_comp.type '.' -> missing(row 0), '?' -> unknown(row 1), deleted row -> missing(row None)
            cc_mut = mut_dir / "chem_comp_states.cif"
            cc_mut.write_text(
                edge_text.replace("GLY 'peptide linking'", "GLY .", 1)
                .replace("CYS 'L-peptide linking'", "CYS ?", 1)
                .replace("ALA 'L-peptide linking'\n", "", 1),
                encoding="utf-8",
            )
            vcc = load_deposited_mmcif(cc_mut)
            self.assertEqual(vcc.chains[0].positions[0].comp_type, FieldValue("missing", None, SourceLocation("_chem_comp", 0, "type")))
            self.assertEqual(vcc.chains[0].positions[1].comp_type, FieldValue("unknown", None, SourceLocation("_chem_comp", 1, "type")))
            self.assertEqual(vcc.chains[0].positions[2].comp_type, FieldValue("missing", None, SourceLocation("_chem_comp", None, "type")))

            # B2 Spot 3: _struct_conn symmetry '.' (missing) vs '?' (unknown) vs quoted "'1_555'" (present)
            for sym_tok, exp_status, exp_val, exp_closure in (
                ("'1_555'", "present", "1_555", 1),
                (".", "missing", None, 0),
                ("?", "unknown", None, 0),
            ):
                sp = mut_dir / f"sym_{exp_status}.cif"
                sp.write_text(
                    edge_text.replace(
                        "covale1 COVALE A 4 CYS C 1_555 A 4",
                        f"covale1 COVALE A 4 CYS C {sym_tok} A 4",
                        1,
                    ),
                    encoding="utf-8",
                )
                vs = load_deposited_mmcif(sp)
                c0 = next(c for c in vs.connections if c.conn_id == "covale1")
                self.assertEqual(c0.partner1.symmetry, FieldValue(exp_status, exp_val, SourceLocation("_struct_conn", 0, "ptnr1_symmetry")))
                smc = vs.macrocycle_summary()
                self.assertEqual(smc["declared_closure"], exp_closure, sym_tok)
                self.assertEqual(smc["closure_link_ids"], ["covale1"] if exp_closure else [], sym_tok)

        # Multi-chain 2RE9 single-chain summary reports explicit out_of_scope unless chain_id is specified
        view_2re9 = load_deposited_mmcif(ROOT / entries["2RE9.cif"]["path"])
        with self.assertRaisesRegex(ValueError, "out_of_scope"):
            view_2re9.backbone_summary()

        # 4) Verify @2 view summaries match independent ground truth across ALL 7 deposited mmCIFs!
        for name, gt in entries.items():
            with self.subTest(mmcif=name):
                p = ROOT / gt["path"]
                self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), gt["sha256"])
                v = load_deposited_mmcif(p)
                _assert_no_gemmi_objects(v)
                self.assertEqual(v.entry_id, gt["entry"])
                self.assertEqual([c.label_asym_id for c in v.chains], gt["chains"])
                self.assertEqual(len(v.model_nums), gt["model_count"])

                # Polymer record summary matches ground truth on ALL 7 entries (including multi-chain 2RE9 & bare-polypeptide GXEDGE1!)
                pr = v.polymer_record_summary()
                self.assertEqual(pr["declared_positions"], gt["declared_positions"])
                self.assertEqual(pr["observed_positions"], gt["observed_positions"])
                self.assertEqual(pr["alt_positions"], gt["alt_positions"])
                self.assertEqual([d["id"] for d in pr["disulfides"]], gt["disulfide_ids"])
                self.assertEqual(pr["disulfide_records"], len(gt["disulfide_ids"]))
                observed_alt_detail = {
                    f"{ch['label_asym_id']}:{pos['label_seq_id']}": pos["named_alt_ids"]
                    for ch in pr["chains"]
                    for pos in ch["positions"]
                    if pos["named_alt_ids"]
                }
                self.assertEqual(observed_alt_detail, gt["named_alt_detail"])
                for dis in pr["disulfides"]:
                    for ptnr in dis["partners"]:
                        if "model_1_atom_observed" in ptnr:
                            self.assertTrue(ptnr["model_1_atom_observed"], (name, dis["id"], ptnr))

                # Single-chain backbone summary matches ground truth (including 1CLL where @1 crashed & GXEDGE1 where @1 crashed!)
                if len(gt["chains"]) == 1:
                    bb = v.backbone_summary()
                    self.assertEqual(bb["declared_residues"], gt["declared_positions"])
                    self.assertEqual(bb["observed_residues"], gt["observed_positions"])
                    self.assertEqual(bb["ca_count"], gt["ca_count"])
                    self.assertEqual(bb["complete_backbones"], gt["complete_backbones"])
                    self.assertEqual(bb["missing_label_positions"], gt["missing_label_positions"])
                    self.assertEqual(bb["alt_positions"], gt["alt_positions"])
                    if gt["ca_radius_of_gyration_A"] is not None:
                        self.assertAlmostEqual(bb["ca_radius_of_gyration_A"], gt["ca_radius_of_gyration_A"], places=6)

                    # Short peptide macrocycle summary (<= 64 residues: 1CRN, 6BEN, 6BEN-minus-closure, GXEDGE1)
                    if gt["declared_positions"] <= 64:
                        mc = v.macrocycle_summary()
                        self.assertEqual(mc["closure_link_ids"], gt["closure_link_ids"])
                        self.assertEqual(mc["declared_closure"], int(bool(gt["closure_link_ids"])))
                        self.assertEqual(mc["model_count"], gt["model_count"])
                        if gt["model_1_closure_distance_A"] is not None:
                            self.assertAlmostEqual(mc["model_1_distance_A"], gt["model_1_closure_distance_A"], places=6)
                    else:
                        with self.assertRaisesRegex(ValueError, "out_of_scope"):
                            v.macrocycle_summary()

    def test_02_isolated_v2_real_jobs_runtime_deps_dual_probe_and_prelaunch_refusal(self):
        """Frozen 1A compile of @2.0.0 plugins, real Lead Jobs + runtime_dependencies dual/worker observation + 3 probe states + T-6 pre-launch refusal."""
        live_dist_sha = pkg_digest.compute_distribution_digest("gx-bio-entity")
        baseline = json.loads((BASELINE_DIR / "baseline_env_and_observations.json").read_text(encoding="utf-8"))
        archived_dist_sha = baseline["gx_bio_entity_distribution_sha256"]
        truth = json.loads((BASELINE_DIR / "independent_ground_truth.json").read_text(encoding="utf-8"))["entries"]

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            pkg_struct = td_path / "pkg_struct_v2"
            pkg_poly = td_path / "pkg_poly_v2"
            res_struct = thin_compiler.compile_package(V2_SPECS_DIR / "spec_deposited_structure_qc_v2.py", pkg_struct)
            res_poly = thin_compiler.compile_package(V2_SPECS_DIR / "polymer_record_qc_v2.py", pkg_poly)

            # Also compile a missing-dependency plugin to prove Claude T-6 pre-launch refusal (0 jobs, 0 compute!)
            bad_dep_src = td_path / "missing_dep_plugin.py"
            bad_dep_src.write_text(
                (V2_SPECS_DIR / "polymer_record_qc_v2.py")
                .read_text(encoding="utf-8")
                .replace('"id": "org.gx.polymer-record-qc"', '"id": "org.gx.missing-dep-probe"')
                .replace('"capability_id": "deposited-polymer-record-qc"', '"capability_id": "missing-dep-probe"')
                .replace('"gemmi": ">=0.7"', '"gx-nonexistent-bench2-pkg": ">=9.9.9"'),
                encoding="utf-8",
            )
            pkg_bad_dep = td_path / "pkg_bad_dep"
            res_bad_dep = thin_compiler.compile_package(bad_dep_src, pkg_bad_dep)

            iso_home, iso_inst, iso_wp = _build_isolated_station(
                td_path / "iso_v2",
                [
                    (pkg_struct, res_struct["sha256"]),
                    (pkg_poly, res_poly["sha256"]),
                    (pkg_bad_dep, res_bad_dep["sha256"]),
                ],
            )
            cll_path = ROOT / truth["1CLL.cif"]["path"]
            edge_path = BASELINE_DIR / "edge_polypeptide_altloc_tritium_covale.cif"
            expected_deposited_file = str((GX_H / "gx_libs" / "gx_bio_entity_pkg" / "src" / "gx_bio_entity" / "deposited_mmcif.py").resolve())
            expected_sys_prefix = str(Path(sys.prefix).resolve())

            # Real negative control: build an isolated venv carrying the EXACT archived bc97f4bc gx-bio-entity==1.0.0 source!
            old_venv_dir = td_path / "archived_v1_venv"
            venv.create(old_venv_dir, symlinks=True, with_pip=False)
            old_py = old_venv_dir / "bin" / "python"
            py_ver_dir = f"python{sys.version_info.major}.{sys.version_info.minor}"
            old_site = old_venv_dir / "lib" / py_ver_dir / "site-packages"
            live_site = Path(sys.prefix) / "lib" / py_ver_dir / "site-packages"
            # Symlink gemmi & numpy (plus dist-info) into isolated archived venv WITHOUT gx-bio-entity 1.1.0!
            for item in live_site.iterdir():
                if item.name.startswith(("gemmi", "numpy")):
                    (old_site / item.name).symlink_to(item, target_is_directory=item.is_dir())
            # Materialize exact archived bc97f4bc gx_bio_entity==1.0.0 package!
            old_pkg_src = td_path / "archived_gx_bio_entity_src"
            base_commit = baseline["baseline_git_commit"]
            for rel in baseline["gx_bio_entity_file_sha256"]:
                if rel.startswith("gx_bio_entity/"):
                    git_rel = f"gx-h/gx_libs/gx_bio_entity_pkg/src/{rel}"
                    raw = subprocess.check_output(
                        ["git", "--no-optional-locks", "show", f"{base_commit}:{git_rel}"],
                        cwd=str(ROOT),
                    )
                    dst = old_pkg_src / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(raw)
            (old_site / "gx_bio_entity.pth").write_text(str(old_pkg_src) + "\n", encoding="utf-8")
            old_di = old_site / "gx_bio_entity-1.0.0.dist-info"
            old_di.mkdir()
            (old_di / "METADATA").write_text("Metadata-Version: 2.1\nName: gx-bio-entity\nVersion: 1.0.0\n", encoding="utf-8")
            (old_di / "INSTALLER").write_text("gx-local\n", encoding="utf-8")
            (old_di / "top_level.txt").write_text("gx_bio_entity\n", encoding="utf-8")
            (old_di / "direct_url.json").write_text(
                json.dumps({"url": old_pkg_src.parent.as_uri(), "dir_info": {"editable": True}}) + "\n",
                encoding="utf-8",
            )
            # Confirm archived 1.0.0 interpreter genuinely lacks load_deposited_mmcif AND reproduces archived digest!
            old_imp = subprocess.run(
                [str(old_py), "-I", "-B", "-c", "from gx_bio_entity import load_deposited_mmcif"],
                cwd=str(td_path), capture_output=True, text=True, timeout=30,
            )
            self.assertNotEqual(old_imp.returncode, 0)
            self.assertIn("ImportError", old_imp.stderr)
            old_probe_sha = Runner._observe_runtime_dependencies({
                "python_executable": str(old_py),
                "digest_module": str(GX_H / "gx_core" / "capabilities" / "pkg_digest.py"),
                "packages": ["gx-bio-entity"],
                "requirements": ["gemmi", "numpy", "gx-bio-entity"],
            })
            self.assertEqual(old_probe_sha["dists"]["gx-bio-entity"], "1.0.0")
            self.assertEqual(old_probe_sha["package_content_sha256"]["gx-bio-entity"], archived_dist_sha)

            probe = f"""
import json, math
from pathlib import Path
import gx_core
from gx_core import config
from gx_core.errors import EnvNotReady
from gx_core.native_release import native_state
from gx_core.p0 import capability_views, cli, harness_policy, v6_jobs, v6_method_context, v6_native
from gx_core.persistence import store
from acceptance.v622.test_close import SurveyedStudy
from acceptance.v62a.interleavings_fixture import branch as make_branch_op

config.HARNESS_ROOT = Path({str(iso_home)!r})
config.CONFIG_DIR = Path({str(iso_home / 'config')!r})
assert Path(gx_core.__file__).resolve().is_relative_to(Path({str(iso_home)!r}).resolve()), gx_core.__file__

class _Bench2Study(SurveyedStudy):
    def _start_goal(self):
        budget = {{"job_submissions": 20, "worker_tasks": 48, "cpu_seconds": 1200, "api_calls": 48, "tokens": 120000, "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 2}}
        spec = {{
            "project": "bench2-shared-mmcif",
            "mode": "goal",
            "objective": "Verify unified Gemmi-backed deposited mmCIF QC on 1CLL and GXEDGE1.",
            "harness_policy": harness_policy.VERSION,
            "discovery_policy": capability_views.DISCOVERY_POLICY,
            "research_effort": "medium",
            "run_budget": budget,
            "workspace_budget": budget,
            "turn_token_budget": 1000,
            "capabilities": [
                "deposited-backbone-qc@2",
                "deposited-macrocycle-qc@2",
                "deposited-polymer-record-qc@2",
                "missing-dep-probe@2",
            ],
            "input_files": [
                {{"path": {str(cll_path)!r}, "role": "structure_1cll"}},
                {{"path": {str(edge_path)!r}, "role": "structure_edge"}},
            ],
        }}
        self.state.mkdir(parents=True, exist_ok=True)
        with native_state(self.state):
            conn = store.open_store(self.state / "gx.db")
            try:
                cli.start(conn, self.state, spec, run_key="bench2-v2-run")
            finally:
                conn.close()

work = Path({str(td_path / 'bench2_run')!r})
with _Bench2Study(work) as s:
    lead = s.lead
    # 1) Run BOTH @2 methods on real PDB 1CLL (where @1 backbone crashed!) + all 3 @2 methods on GXEDGE1 (where ALL @1 methods crashed!)
    dec = s.call(lead, v6_native.DECIDE, {{"decision": {{
        "rationale": "Execute unified @2 deposited mmCIF QC methods on 1CLL and GXEDGE1.",
        "evidence_refs": [s.materials[0], s.materials[1]],
        "ops": [
            {{**make_branch_op("b_mmcif"), "budget_limits": {{"job_submissions": 10, "cpu_seconds": 600}}}},
            {{"op": "add_node", "branch": "local:b_mmcif", "node": "local:cll_bb", "capability": "deposited-backbone-qc@2", "inputs": [s.materials[0]], "parameters": {{}}, "question": "1CLL backbone QC"}},
            {{"op": "add_node", "branch": "local:b_mmcif", "node": "local:cll_pr", "capability": "deposited-polymer-record-qc@2", "inputs": [s.materials[0]], "parameters": {{}}, "question": "1CLL polymer records"}},
            {{"op": "add_node", "branch": "local:b_mmcif", "node": "local:edge_bb", "capability": "deposited-backbone-qc@2", "inputs": [s.materials[1]], "parameters": {{}}, "question": "GXEDGE1 backbone QC"}},
            {{"op": "add_node", "branch": "local:b_mmcif", "node": "local:edge_mc", "capability": "deposited-macrocycle-qc@2", "inputs": [s.materials[1]], "parameters": {{}}, "question": "GXEDGE1 macrocycle QC"}},
            {{"op": "add_node", "branch": "local:b_mmcif", "node": "local:edge_pr", "capability": "deposited-polymer-record-qc@2", "inputs": [s.materials[1]], "parameters": {{}}, "question": "GXEDGE1 polymer records"}},
        ],
    }}}}, "dec-bench2-v2")

    settled = {{}}
    for alias in ("local:cll_bb", "local:cll_pr", "local:edge_bb", "local:edge_mc", "local:edge_pr"):
        nid = dec["aliases"][alias]
        row = s.settle(nid)
        assert row["status"] == "SUCCEEDED", (alias, row)
        settled[alias] = row

    s.advance()
    lead = s.next_actor("run")
    brief = s.brief(lead)
    obs_by_node = {{o.get("node_id"): o.get("observation") for o in brief.get("observations") or () if o.get("node_id")}}

    # Verify Lead delivered summaries match independent ground truth!
    obs_cll_bb = obs_by_node[dec["aliases"]["local:cll_bb"]]
    assert obs_cll_bb["declared_residues"] == 148 and obs_cll_bb["observed_residues"] == 144 and obs_cll_bb["alt_positions"] == 1, obs_cll_bb
    assert math.isclose(obs_cll_bb["ca_radius_of_gyration_A"], {truth["1CLL.cif"]["ca_radius_of_gyration_A"]!r}, abs_tol=1e-6)
    # 1CLL full polymer-records.json exceeds 32,768 B inline threshold -> read via native Lead gx_read_artifact!
    obs_cll_pr = obs_by_node.get(dec["aliases"]["local:cll_pr"])
    if obs_cll_pr is None:
        obs_cll_pr = s.read_json_artifact(lead, settled["local:cll_pr"]["result_ref"], "read-cll-pr")
    assert obs_cll_pr["declared_positions"] == 148 and obs_cll_pr["observed_positions"] == 144 and obs_cll_pr["alt_positions"] == 1, obs_cll_pr

    obs_edge_bb = obs_by_node[dec["aliases"]["local:edge_bb"]]
    assert obs_edge_bb["declared_residues"] == 4 and obs_edge_bb["observed_residues"] == 4 and obs_edge_bb["alt_positions"] == 1, obs_edge_bb
    obs_edge_mc = obs_by_node[dec["aliases"]["local:edge_mc"]]
    assert obs_edge_mc["declared_closure"] == 1 and obs_edge_mc["closure_link_ids"] == ["covale1"], obs_edge_mc
    assert math.isclose(obs_edge_mc["model_1_distance_A"], 1.33, abs_tol=1e-6)
    obs_edge_pr = obs_by_node[dec["aliases"]["local:edge_pr"]]
    assert obs_edge_pr["declared_positions"] == 4 and obs_edge_pr["observed_positions"] == 4 and obs_edge_pr["disulfide_records"] == 1, obs_edge_pr

    # Verify host runner.py:747/864/929 start/end dual observation + worker_observation on ALL 5 settled Jobs!
    for alias in ("local:cll_bb", "local:cll_pr", "local:edge_bb", "local:edge_mc", "local:edge_pr"):
        jid = settled[alias]["job_id"]
        outcome = json.loads(s.conn.execute("SELECT outcome_json FROM jobs WHERE job_id=?", (jid,)).fetchone()[0])
        rt = outcome.get("runtime_dependencies") or {{}}
        at_launch = rt.get("at_launch") or {{}}
        at_finish = rt.get("at_finish") or {{}}
        worker_obs = rt.get("worker_observation") or {{}}
        assert at_launch.get("dists", {{}}).get("gemmi") == "0.7.5", (alias, at_launch)
        assert at_launch.get("dists", {{}}).get("numpy") == "1.26.4", (alias, at_launch)
        assert at_launch.get("dists", {{}}).get("gx-bio-entity") == "1.1.0", (alias, at_launch)
        assert at_finish.get("dists", {{}}).get("gx-bio-entity") == "1.1.0", (alias, at_finish)
        assert at_launch.get("package_content_sha256", {{}}).get("gx-bio-entity") == {live_dist_sha!r}, (alias, at_launch)
        assert at_finish.get("package_content_sha256", {{}}).get("gx-bio-entity") == {live_dist_sha!r}, (alias, at_finish)
        assert at_launch["package_content_sha256"]["gx-bio-entity"] != {archived_dist_sha!r}
        assert not rt.get("mutated_during_execution"), (alias, rt)
        assert worker_obs.get("gemmi_version") == "0.7.5", (alias, worker_obs)
        assert worker_obs.get("gx_bio_entity_version") == "1.1.0", (alias, worker_obs)
        assert Path(worker_obs["sys_prefix"]).resolve() == Path({expected_sys_prefix!r}).resolve(), (alias, worker_obs)
        assert Path(worker_obs["python_executable"]).absolute() == Path(at_launch["executable"]).absolute(), (alias, worker_obs, at_launch)
        assert Path(worker_obs["gx_bio_entity_file"]).resolve() == Path({expected_deposited_file!r}).resolve(), (alias, worker_obs)

    # Real archived bc97f4bc (gx-bio-entity==1.0.0) pre-launch negative control: @2 requires >=1.1.0 -> EnvNotReady!
    try:
        v6_method_context.dependencies(s.conn, s.run_id, "deposited-backbone-qc@2", {str(old_py)!r})
        raise AssertionError("Expected EnvNotReady when probing archived bc97f4bc gx-bio-entity==1.0.0 against @2 (>=1.1.0)")
    except EnvNotReady as exc:
        assert "release requirements" in exc.message, exc.message
        assert "gx-bio-entity" in exc.message or "gx-bio-entity" in str(exc.details), (exc.message, exc.details)

    # Claude T-6: Missing declared runtime dependency MUST refuse PRE-LAUNCH (EnvNotReady, 0 jobs created, exact wait reason)!
    jobs_before = s.conn.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (s.run_id,)).fetchone()[0]
    try:
        v6_method_context.dependencies(s.conn, s.run_id, "missing-dep-probe@2", {os.path.abspath(sys.executable)!r})
        raise AssertionError("Expected EnvNotReady for missing declared runtime_dependency")
    except EnvNotReady as exc:
        assert "release requirements" in exc.message, exc.message
    # Also verify via Lead add_node + v6_jobs.advance: parks node with exact ENV_NOT_READY wait reason and 0 jobs created!
    dec_bad = s.call(lead, v6_native.DECIDE, {{"decision": {{
        "rationale": "Attempt job whose declared runtime_dependency is absent.",
        "evidence_refs": [s.materials[1]],
        "ops": [{{
            "op": "add_node", "branch": dec["aliases"]["local:b_mmcif"], "node": "local:n_bad_dep",
            "capability": "missing-dep-probe@2", "inputs": [s.materials[1]], "parameters": {{}},
            "question": "Should refuse pre-launch on missing runtime dependency",
        }}],
    }}}}, "dec-missing-dep")
    bad_nid = dec_bad["aliases"]["local:n_bad_dep"]
    try:
        v6_jobs.advance(s.conn, s.run_id)
    except EnvNotReady:
        pass
    jobs_after = s.conn.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (s.run_id,)).fetchone()[0]
    assert jobs_after == jobs_before, f"Missing dependency created a job row! before={{jobs_before}} after={{jobs_after}}"
    bad_node = s.conn.execute("SELECT status, job_id FROM v6_nodes WHERE node_id=?", (bad_nid,)).fetchone()
    assert bad_node is not None and bad_node["status"] == "PENDING" and bad_node["job_id"] is None, dict(bad_node)
    wait_row = s.conn.execute("SELECT wait_json FROM v6_node_waits WHERE node_id=?", (bad_nid,)).fetchone()
    assert wait_row is not None, "Expected v6_node_waits record for EnvNotReady node"
    wait_doc = json.loads(wait_row[0])
    assert wait_doc.get("code") == "ENV_NOT_READY" and "release requirements" in (wait_doc.get("message") or ""), wait_doc

print("BENCH2_V2_JOBS_RUNTIME_DEPS_AND_T6_OK")
"""
            env_iso = {**os.environ, "GX_CODEX_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": f"{iso_home}:{ROOT}"}
            p_run = subprocess.run([sys.executable, "-B", "-c", probe], cwd=str(td_path), env=env_iso, text=True, capture_output=True, timeout=120)
            self.assertEqual(p_run.returncode, 0, p_run.stderr + p_run.stdout)
            self.assertIn("BENCH2_V2_JOBS_RUNTIME_DEPS_AND_T6_OK", p_run.stdout)

        # Codex §4.3: Verify 3 distinct runtime-dependency observation outcomes (reproducible / drift / unobserved)!
        # (a) Unobserved probe (bad python executable) -> explicit unobserved_reason, NEVER equal!
        unobs = Runner._observe_runtime_dependencies({
            "python_executable": "/nonexistent/python3",
            "digest_module": str(GX_H / "gx_core" / "capabilities" / "pkg_digest.py"),
            "packages": ["gx-bio-entity"],
            "requirements": ["gemmi"],
        })
        self.assertIn("unobserved_reason", unobs)
        self.assertNotIn("package_content_sha256", unobs)
        # (b) Reproducible probe -> equal at_launch & at_finish digests, zero conflict
        rep1 = Runner._observe_runtime_dependencies({
            "python_executable": sys.executable,
            "digest_module": str(GX_H / "gx_core" / "capabilities" / "pkg_digest.py"),
            "packages": ["gx-bio-entity"],
            "requirements": ["gemmi"],
        })
        self.assertEqual(rep1["package_content_sha256"]["gx-bio-entity"], live_dist_sha)
        ok_conflict = pkg_digest.runtime_dependency_conflict(
            {"method_dependencies": {"package_content_digest_spec": pkg_digest.DIGEST_SPEC, "package_content_sha256:gx-bio-entity": live_dist_sha}},
            {"runtime_dependencies": {"at_launch": rep1, "at_finish": rep1}},
        )
        self.assertIsNone(ok_conflict)
        # (c) Source drift vs archived @1 digest + mid-execution mutation -> runtime_dependency_conflict reports explicit conflict!
        drift_conflict = pkg_digest.runtime_dependency_conflict(
            {"method_dependencies": {"package_content_digest_spec": pkg_digest.DIGEST_SPEC, "package_content_sha256:gx-bio-entity": archived_dist_sha}},
            {"runtime_dependencies": {"at_launch": rep1, "at_finish": rep1}},
        )
        self.assertIsNotNone(drift_conflict)
        self.assertTrue(any(m.get("package") == "gx-bio-entity" and m.get("observed_sha256") == live_dist_sha for m in drift_conflict["mismatches"]), drift_conflict)
        mut_conflict = pkg_digest.runtime_dependency_conflict(
            {"method_dependencies": {"package_content_digest_spec": pkg_digest.DIGEST_SPEC, "package_content_sha256:gx-bio-entity": live_dist_sha}},
            {"runtime_dependencies": {"at_launch": rep1, "at_finish": {**rep1, "package_content_sha256": {"gx-bio-entity": archived_dist_sha}}, "mutated_during_execution": True}},
        )
        self.assertIsNotNone(mut_conflict)
        self.assertTrue(mut_conflict.get("mutated_during_execution"))

    def test_03_archived_structure_dual_version_exact_digest_auth_and_four_zero(self):
        """ISOLATED_SITE archived_structure collection expansion, @1-only & @2-only exact content-digest auth (T-7), dual-provider conflict, deny-map, and Four-Zero."""
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            pkg_struct = td_path / "pkg_struct_v2"
            pkg_poly = td_path / "pkg_poly_v2"
            res_struct = thin_compiler.compile_package(V2_SPECS_DIR / "spec_deposited_structure_qc_v2.py", pkg_struct)
            res_poly = thin_compiler.compile_package(V2_SPECS_DIR / "polymer_record_qc_v2.py", pkg_poly)

            # Second competing provider offering the SAME capability_version `deposited-backbone-qc@2` for dual-provider conflict test
            alt_spec = td_path / "alt_struct_v2.py"
            shutil.copytree(V2_SPECS_DIR / "scripts", td_path / "scripts")
            alt_spec.write_text(
                (V2_SPECS_DIR / "spec_deposited_structure_qc_v2.py")
                .read_text(encoding="utf-8")
                .replace('"id": "org.gx.deposited-structure-qc"', '"id": "org.gx.deposited-structure-qc-alt"'),
                encoding="utf-8",
            )
            pkg_struct_alt = td_path / "pkg_struct_alt"
            res_struct_alt = thin_compiler.compile_package(alt_spec, pkg_struct_alt)

            # Station 1: @1.0.0 + @2.0.0 co-installed in isolated station
            iso_home, iso_inst, iso_wp = _build_isolated_station(
                td_path / "iso_auth",
                [(pkg_struct, res_struct["sha256"]), (pkg_poly, res_poly["sha256"])],
            )
            # Station 2: Dual competing providers for deposited-backbone-qc@2
            iso_dup_home, _, _ = _build_isolated_station(
                td_path / "iso_dup",
                [(pkg_struct, res_struct["sha256"]), (pkg_struct_alt, res_struct_alt["sha256"])],
            )
            # Station 3: Site deny-map blocking deposited-backbone-qc@2 in archived_structure
            site_doc = json.loads((GX_H / "config" / "science_site_access.json").read_text(encoding="utf-8"))
            site_doc.setdefault("deny", {})["archived_structure"] = ["deposited-backbone-qc@2"]
            iso_deny_home, _, _ = _build_isolated_station(
                td_path / "iso_deny",
                [(pkg_struct, res_struct["sha256"]), (pkg_poly, res_poly["sha256"])],
                site_access_override=site_doc,
            )

            auth_probe = f"""
import gx_core
from pathlib import Path
from gx_core import config
from gx_core.errors import SchemaInvalid
from gx_core.p0 import capability_views, catalog_index

# 1) Co-installed @1.0.0 + @2.0.0 in isolated station
config.HARNESS_ROOT = Path({str(iso_home)!r})
config.CONFIG_DIR = Path({str(iso_home / 'config')!r})
assert Path(gx_core.__file__).resolve().is_relative_to(Path({str(iso_home)!r}).resolve()), gx_core.__file__

rows = {{r["capability_version"]: r for r in catalog_index.installed_methods(registered_only=True)}}
for cap in ("deposited-backbone-qc@1", "deposited-backbone-qc@2", "deposited-polymer-record-qc@1", "deposited-polymer-record-qc@2"):
    assert cap in rows, f"Missing {{cap}} in isolated station"

def _by_cap(scope_doc):
    return {{item["method"]: item for item in scope_doc["capability_options"]}}

# (a) Collection expansion `archived_structure` exposes BOTH @1 and @2 cleanly with exact provider + portable_sha256
exp = capability_views.freeze_scope({{
    "discovery_policy": capability_views.DISCOVERY_POLICY,
    "capability_collections": ["archived_structure"],
}})
ch = _by_cap(exp)
assert ch["deposited-backbone-qc@1"]["provider"] == "org.gx.deposited-structure-qc@1.0.0", ch
assert ch["deposited-backbone-qc@2"]["provider"] == "org.gx.deposited-structure-qc@2.0.0", ch
assert ch["deposited-polymer-record-qc@1"]["provider"] == "org.gx.polymer-record-qc@1.0.0", ch
assert ch["deposited-polymer-record-qc@2"]["provider"] == "org.gx.polymer-record-qc@2.0.0", ch
sha_bb1 = rows["deposited-backbone-qc@1"]["portable_sha256"]
sha_bb2 = rows["deposited-backbone-qc@2"]["portable_sha256"]
sha_pr2 = rows["deposited-polymer-record-qc@2"]["portable_sha256"]
assert sha_bb1 != sha_bb2

# (b) Exact-version + exact content-digest authorization of @1 ONLY (Claude T-7)
only_v1 = capability_views.freeze_scope({{
    "discovery_policy": capability_views.DISCOVERY_POLICY,
    "capability_options": [
        {{"method": "deposited-backbone-qc@1", "provider": "org.gx.deposited-structure-qc@1.0.0", "digest": sha_bb1}},
    ],
}})
ch_v1 = _by_cap(only_v1)
assert set(ch_v1) == {{"deposited-backbone-qc@1"}}
assert ch_v1["deposited-backbone-qc@1"]["digest"] == sha_bb1
assert not only_v1.get("unavailable_options")

# Tampered content-digest for @1 -> unavailable, ZERO silent fallback to @1 or @2!
bad_sha1 = ("0" if sha_bb1[0] != "0" else "1") + sha_bb1[1:]
tampered_v1 = capability_views.freeze_scope({{
    "discovery_policy": capability_views.DISCOVERY_POLICY,
    "capability_options": [
        {{"method": "deposited-backbone-qc@1", "provider": "org.gx.deposited-structure-qc@1.0.0", "digest": bad_sha1}},
    ],
}})
assert "deposited-backbone-qc@1" not in _by_cap(tampered_v1)
assert len(tampered_v1.get("unavailable_options") or []) == 1

# (c) Exact-version + exact content-digest authorization of @2 ONLY (Claude T-7)
only_v2 = capability_views.freeze_scope({{
    "discovery_policy": capability_views.DISCOVERY_POLICY,
    "capability_options": [
        {{"method": "deposited-backbone-qc@2", "provider": "org.gx.deposited-structure-qc@2.0.0", "digest": sha_bb2}},
        {{"method": "deposited-polymer-record-qc@2", "provider": "org.gx.polymer-record-qc@2.0.0", "digest": sha_pr2}},
    ],
}})
ch_v2 = _by_cap(only_v2)
assert set(ch_v2) == {{"deposited-backbone-qc@2", "deposited-polymer-record-qc@2"}}
assert "deposited-backbone-qc@1" not in ch_v2
assert not only_v2.get("unavailable_options")

# Tampered content-digest for @2 -> unavailable!
bad_sha2 = ("0" if sha_bb2[0] != "0" else "1") + sha_bb2[1:]
tampered_v2 = capability_views.freeze_scope({{
    "discovery_policy": capability_views.DISCOVERY_POLICY,
    "capability_options": [
        {{"method": "deposited-backbone-qc@2", "provider": "org.gx.deposited-structure-qc@2.0.0", "digest": bad_sha2}},
    ],
}})
assert "deposited-backbone-qc@2" not in _by_cap(tampered_v2)
assert len(tampered_v2.get("unavailable_options") or []) == 1
print("ISO_AUTH_STATION1_OK")
"""
            env1 = {**os.environ, "GX_CODEX_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": f"{iso_home}:{ROOT}"}
            p1 = subprocess.run([sys.executable, "-B", "-c", auth_probe], cwd=str(td_path), env=env1, text=True, capture_output=True, timeout=60)
            self.assertEqual(p1.returncode, 0, p1.stderr + p1.stdout)
            self.assertIn("ISO_AUTH_STATION1_OK", p1.stdout)

            # (d) Dual-provider conflict on identical capability ref without explicit provider pin -> REFUSED!
            dup_probe = f"""
import gx_core
from pathlib import Path
from gx_core import config
from gx_core.errors import SchemaInvalid
from gx_core.p0 import capability_views, catalog_index

config.HARNESS_ROOT = Path({str(iso_dup_home)!r})
config.CONFIG_DIR = Path({str(iso_dup_home / 'config')!r})
assert Path(gx_core.__file__).resolve().is_relative_to(Path({str(iso_dup_home)!r}).resolve()), gx_core.__file__

try:
    capability_views.freeze_scope({{
        "discovery_policy": capability_views.DISCOVERY_POLICY,
        "capability_collections": ["archived_structure"],
    }})
    raise AssertionError("Expected SchemaInvalid for dual competing providers offering deposited-backbone-qc@2")
except SchemaInvalid as exc:
    assert "Multiple providers offer" in exc.message, exc.message

# Explicit provider pin resolves the exact requested provider cleanly
rows = [r for r in catalog_index.installed_methods(registered_only=True) if r["capability_version"] == "deposited-backbone-qc@2"]
alt_row = next(r for r in rows if r["provider"] == "org.gx.deposited-structure-qc-alt@2.0.0")
pinned = capability_views.freeze_scope({{
    "discovery_policy": capability_views.DISCOVERY_POLICY,
    "capability_options": [
        {{"method": "deposited-backbone-qc@2", "provider": alt_row["provider"], "digest": alt_row["portable_sha256"]}},
    ],
}})
pinned_map = {{item["method"]: item for item in pinned["capability_options"]}}
assert pinned_map["deposited-backbone-qc@2"]["provider"] == "org.gx.deposited-structure-qc-alt@2.0.0"
print("ISO_AUTH_DUAL_PROVIDER_OK")
"""
            env2 = {**os.environ, "GX_CODEX_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": f"{iso_dup_home}:{ROOT}"}
            p2 = subprocess.run([sys.executable, "-B", "-c", dup_probe], cwd=str(td_path), env=env2, text=True, capture_output=True, timeout=60)
            self.assertEqual(p2.returncode, 0, p2.stderr + p2.stdout)
            self.assertIn("ISO_AUTH_DUAL_PROVIDER_OK", p2.stdout)

            # (e) Site deny-map enforcement on archived_structure
            deny_probe = f"""
import gx_core
from pathlib import Path
from gx_core import config
from gx_core.p0 import capability_views

config.HARNESS_ROOT = Path({str(iso_deny_home)!r})
config.CONFIG_DIR = Path({str(iso_deny_home / 'config')!r})
assert Path(gx_core.__file__).resolve().is_relative_to(Path({str(iso_deny_home)!r}).resolve()), gx_core.__file__

exp = capability_views.freeze_scope({{
    "discovery_policy": capability_views.DISCOVERY_POLICY,
    "capability_collections": ["archived_structure"],
}})
ch = {{item["method"]: item for item in exp["capability_options"]}}
assert "deposited-backbone-qc@2" not in ch, ch
assert "deposited-polymer-record-qc@2" in ch
assert "deposited-backbone-qc@1" in ch
print("ISO_AUTH_DENY_MAP_OK")
"""
            env3 = {**os.environ, "GX_CODEX_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": f"{iso_deny_home}:{ROOT}"}
            p3 = subprocess.run([sys.executable, "-B", "-c", deny_probe], cwd=str(td_path), env=env3, text=True, capture_output=True, timeout=60)
            self.assertEqual(p3.returncode, 0, p3.stderr + p3.stdout)
            self.assertIn("ISO_AUTH_DENY_MAP_OK", p3.stdout)

        # (f) Four-Zero behavioral invariants (commit-range 0 B gx_core/ proof is verified by stage gate, not permanent working-tree diff)
        self.assertEqual(contracts.contract_digest()["__combined__"], EXPECTED_CONTRACT_DIGEST)
        static_idx = GX_H / "config" / "static_catalog_index.json"
        self.assertEqual(hashlib.sha256(static_idx.read_bytes()).hexdigest(), EXPECTED_STATIC_INDEX_SHA256)
        self.assertEqual(len(list((GX_H / "plugins").rglob("*.pyc"))), 0)


if __name__ == "__main__":
    unittest.main()
