"""Step 19 Phase 7 Track 7B-Bio: Bio.PDB parser unification & contract/slimming tests.

Verifies:
1. Closed-interval Phase 7B-Bio (`68ae7e77..bc7fff99`) 0 files / 0 B gx-h/gx_core diff AND exact
   tree SHA-1 equality (`547fa42d1a360e824cf8cf2561a1599d94239f25`), plus live current-tree
   switches.modify_shared_conda_envs==False, CAND_PYC==0, verify-catalog ok==True, and release_sync --check ok==True.
2. Exact package digests, 4-cell version routing gates, collection membership, bio.* cross-edge
   object_type compatibility (`colabfold-af2-fold@4` -> `bio.structure/1` -> `ligandmpnn-enzyme-design@3`
   -> `bio.candidate_cohort/4`), severed `org.gx.enzyme-panel@1.0.0` dependency, and plugin.py slimming.
3. Declarative `parameter_specs` + real `v6_jobs.validate_node` (`414` effective_parameters before
   `434` validate_declared_parameters) + unknown-parameter & domain-invariant rejections.
4. Full 17-fixture differential parity harness (13 real RCSB PDB/mmCIF fixtures + 4 adversarial cases)
   executed inside BOTH pre-installed `colabfold-af2` and `ligandmpnn` conda envs (`biopython 1.79`).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from gx_core import config
from gx_core.capabilities import contract as cap_contract, manifest as cap_manifest
from gx_core.errors import SchemaInvalid
from gx_core.p0 import capability_views, catalog_index, harness_policy, v6_jobs, version_routing
from gx_core.plugins import catalog as plugin_catalog, loader as plugin_loader

REPO_ROOT = Path(__file__).resolve().parents[2]
HARNESS_ROOT = REPO_ROOT / "gx-h"
INSTALLED = HARNESS_ROOT / "plugins/installed"

CORE_BATCH1_LOCKED_COMMIT = "68ae7e772148cb2be2f98ac472802f1dec9b0213"
PHASE7_BIO_END_COMMIT = "bc7fff9906e34714b1894f56eddfcf8e06f0f0e9"
CORE_BATCH1_LOCKED_GX_CORE_TREE = "547fa42d1a360e824cf8cf2561a1599d94239f25"

PHASE7_BIO_2 = [
    (
        "org.gx.model-colabfold",
        "1.2.0",
        "1.3.0",
        "colabfold-af2-fold",
        "colabfold-af2-fold@4",
        "colabfold-af2-fold@3",
        {"colabfold-af2-fold@3", "colabfold-af2-fold@2"},
        ["fold_orthogonal"],
    ),
    (
        "org.gx.seq-ligandmpnn",
        "1.0.1",
        "1.1.0",
        "ligandmpnn-enzyme-design",
        "ligandmpnn-enzyme-design@3",
        "ligandmpnn-enzyme-design@2",
        {"ligandmpnn-enzyme-design@2", "ligandmpnn-enzyme-design@1"},
        ["enzyme_stability", "enzyme_activity"],
    ),
]


PARITY_HARNESS_CODE = r"""
import importlib.util, json, math, sys, tempfile
from pathlib import Path

repo = Path(sys.argv[1])
installed = repo / "gx-h/plugins/installed"

def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

cf_old = _load("cf_old", installed / "org.gx.model-colabfold/1.2.0/job-scripts/colabfold_af2_fold.py")
cf_new = _load("cf_new", installed / "org.gx.model-colabfold/1.3.0/job-scripts/colabfold_af2_fold.py")
sys.path.insert(0, str(installed / "org.gx.enzyme-panel/1.0.0"))
import enzyme_panel_lib as ep_old
lm_old = _load("lm_old", installed / "org.gx.seq-ligandmpnn/1.0.1/job-scripts/ligandmpnn_design.py")
lm_new = _load("lm_new", installed / "org.gx.seq-ligandmpnn/1.1.0/job-scripts/ligandmpnn_design.py")

real_fixtures = [
    repo / "examples/ispetase-immobilization/materials/5XJH.cif",
    repo / "examples/ispetase-immobilization/materials/5XG0.cif",
    repo / "examples/ispetase-immobilization/materials/6EQE.cif",
    repo / "acceptance/science_assets/reuse/materials/1MBN.pdb",
    repo / "acceptance/science_assets/reuse/materials/1MBN.cif",
    repo / "acceptance/science_assets/reuse/materials/1CLL.cif",
    repo / "acceptance/science_assets/reuse/materials/1UBQ.pdb",
    repo / "acceptance/science_assets/reuse/materials/1UBQ.cif",
    repo / "acceptance/science_capabilities/structure_controls/materials/1QYS.pdb",
    repo / "acceptance/science_capabilities/structure_controls/materials/1QYS.cif",
    repo / "acceptance/science_capabilities/structure_controls/materials/6BEN.pdb",
    repo / "acceptance/science_capabilities/structure_controls/materials/6BEN.cif",
    Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx-phase1/step18_stage60_baseline/frozen_benchmarks/participant_packets/inputs/9HGD.cif"),
]

# 4 adversarial fixtures: missing '?' coords in mmCIF, high-occ altloc B vs primary A, insertion codes + 2-model NMR, DAL D-AA refusal + MSE tolerance
adv_cif_qmark = (
    "data_adv_q\nloop_\n"
    "_atom_site.group_PDB\n_atom_site.id\n_atom_site.type_symbol\n_atom_site.label_atom_id\n"
    "_atom_site.label_alt_id\n_atom_site.label_comp_id\n_atom_site.auth_asym_id\n"
    "_atom_site.auth_seq_id\n_atom_site.pdbx_PDB_ins_code\n_atom_site.Cartn_x\n"
    "_atom_site.Cartn_y\n_atom_site.Cartn_z\n_atom_site.occupancy\n_atom_site.B_iso_or_equiv\n"
    "_atom_site.pdbx_PDB_model_num\n"
    "ATOM 1 N N . ALA A 1 ? 1.0 2.0 3.0 1.0 10.0 1\n"
    "ATOM 2 C CA . ALA A 1 ? ? ? ? 1.0 10.0 1\n"
    "ATOM 3 C CA . GLY A 2 ? 4.0 5.0 6.0 1.0 10.0 1\n"
    "ATOM 4 C CA . VAL A 3 ? 7.0 8.0 9.0 1.0 10.0 1\n"
    "ATOM 5 C CA . LEU A 4 ? 10.0 11.0 12.0 1.0 10.0 1\n"
    "ATOM 6 C CA . SER A 5 ? 13.0 14.0 15.0 1.0 10.0 1\n"
    "HETATM 7 ZN ZN . ZN A 101 ? 1.5 2.5 3.5 1.0 5.0 1\n"
)
adv_pdb_altloc_b = "\n".join([
    "ATOM      1  CA AALA A   1       1.000   2.000   3.000  0.20 10.00           C",
    "ATOM      2  CA BALA A   1       9.000   9.000   9.000  0.80 10.00           C",
    "ATOM      3  CA  GLY A   2       4.000   5.000   6.000  1.00 10.00           C",
    "ATOM      4  CA  VAL A   3       7.000   8.000   9.000  1.00 10.00           C",
    "ATOM      5  CA  LEU A   4      10.000  11.000  12.000  1.00 10.00           C",
    "ATOM      6  CA  SER A   5      13.000  14.000  15.000  1.00 10.00           C",
    "END",
]) + "\n"
adv_pdb_nmr_ins = "\n".join([
    "MODEL        1",
    "ATOM      1  CA  ALA A   1       1.000   2.000   3.000  1.00 10.00           C",
    "ATOM      2  CA  GLY A   1A      2.000   3.000   4.000  1.00 10.00           C",
    "ATOM      3  CA  VAL A   2       3.000   4.000   5.000  1.00 10.00           C",
    "ATOM      4  CA  LEU A   3       4.000   5.000   6.000  1.00 10.00           C",
    "ATOM      5  CA  SER A   4       5.000   6.000   7.000  1.00 10.00           C",
    "ENDMDL",
    "MODEL        2",
    "ATOM      6  CA  TRP A   1      99.000  99.000  99.000  1.00 10.00           C",
    "ENDMDL",
    "END",
]) + "\n"
adv_pdb_daa_mse = "\n".join([
    "ATOM      1  CA  ALA A   1       1.000   2.000   3.000  1.00 10.00           C",
    "HETATM    2  CA  MSE A   2       2.000   3.000   4.000  1.00 10.00           C",
    "HETATM    3  CA  DAL A   3       3.000   4.000   5.000  1.00 10.00           C",
    "ATOM      4  CA  LEU A   4       4.000   5.000   6.000  1.00 10.00           C",
    "ATOM      5  CA  SER A   5       5.000   6.000   7.000  1.00 10.00           C",
    "END",
]) + "\n"

cases = [(fp.name, fp.read_bytes(), fp.suffix.lower() in (".cif", ".mmcif")) for fp in real_fixtures if fp.exists()]
cases += [
    ("adv_qmark.cif", adv_cif_qmark.encode("utf-8"), True),
    ("adv_altloc_b.pdb", adv_pdb_altloc_b.encode("utf-8"), False),
    ("adv_nmr_ins.pdb", adv_pdb_nmr_ins.encode("utf-8"), False),
    ("adv_daa_mse.pdb", adv_pdb_daa_mse.encode("utf-8"), False),
]

def _hkey(h):
    return (h["chain"], h["auth_seq_id"], h["resname"], h["atom_name"], h["is_metal"])

def _hets_match(h1, h2):
    if len(h1) != len(h2):
        return False
    s1 = sorted(h1, key=lambda h: (_hkey(h), tuple(round(v, 1) for v in h["xyz"])))
    s2 = sorted(h2, key=lambda h: (_hkey(h), tuple(round(v, 1) for v in h["xyz"])))
    for a, b in zip(s1, s2):
        if _hkey(a) != _hkey(b):
            return False
        if any(abs(a["xyz"][k] - b["xyz"][k]) > 1e-3 for k in range(3)):
            return False
    return True

results = []
for name, raw, is_cif in cases:
    txt = raw.decode("utf-8", errors="replace")
    # 1. colabfold parity
    try:
        leg_cf = cf_old._extract_structure_chains(txt, is_cif)
        leg_err = None
    except cf_old.Refused as e:
        leg_cf, leg_err = None, str(e)
    try:
        new_cf = cf_new._extract_structure_chains(txt, is_cif)
        new_err = None
    except cf_new.Refused as e:
        new_cf, new_err = None, str(e)
    cf_ok = (leg_cf == new_cf) and ((leg_err is None) == (new_err is None))

    # 2. ligandmpnn parse + PDBIO holo round-trip parity
    leg_lm = ep_old.parse_structure_coords(raw, filename=name)
    new_lm = lm_new.parse_structure_coords(raw, filename=name)
    lm_ok = set(leg_lm["chains"]) == set(new_lm["chains"]) and _hets_match(leg_lm["hetatms"], new_lm["hetatms"])
    if lm_ok:
        for ch in sorted(leg_lm["chains"]):
            lr, nr = leg_lm["chains"][ch], new_lm["chains"][ch]
            if len(lr) != len(nr):
                lm_ok = False; break
            for a, b in zip(lr, nr):
                if (a["auth_seq_id"], a["ins_code"], a["resname"], a["aa"]) != (b["auth_seq_id"], b["ins_code"], b["resname"], b["aa"]):
                    lm_ok = False; break
                if set(a["atoms"]) != set(b["atoms"]):
                    lm_ok = False; break
                for an in a["atoms"]:
                    if any(abs(a["atoms"][an][k] - b["atoms"][an][k]) > 1e-3 for k in range(3)):
                        lm_ok = False; break
    with tempfile.TemporaryDirectory() as td:
        p1, p2 = Path(td) / "leg.pdb", Path(td) / "new.pdb"
        lm_old._write_author_numbered_holo_pdb(leg_lm, p1)
        lm_new._write_author_numbered_holo_pdb(new_lm, p2)
        rt1 = ep_old.parse_structure_coords(p1.read_bytes(), filename="leg.pdb")
        rt2 = ep_old.parse_structure_coords(p2.read_bytes(), filename="new.pdb")
        rt_ok = (
            {c: [(r["auth_seq_id"], r["aa"], len(r["atoms"])) for r in rs] for c, rs in rt1["chains"].items()}
            == {c: [(r["auth_seq_id"], r["aa"], len(r["atoms"])) for r in rs] for c, rs in rt2["chains"].items()}
            and len(rt1["hetatms"]) == len(rt2["hetatms"])
        )
    results.append({"fixture": name, "cf_ok": cf_ok, "cf_refused": bool(new_err), "lm_ok": lm_ok, "rt_ok": rt_ok, "hets": len(new_lm["hetatms"])})

print(json.dumps({"total": len(results), "all_ok": all(r["cf_ok"] and r["lm_ok"] and r["rt_ok"] for r in results), "results": results}))
"""


class Step19Phase7BioTests(unittest.TestCase):
    def test_01_strict_zero_core_diff_locked_tree_and_catalog_invariants(self):
        """Track 7B-Bio historical receipt: closed Phase 7B-Bio range 68ae7e77..bc7fff99 had 0 B gx_core diff."""
        # Closed-interval tree SHA-1 pin for Phase 7B-Bio completion commit bc7fff99
        bio_tree = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "rev-parse", f"{PHASE7_BIO_END_COMMIT}:gx-h/gx_core"], text=True
        ).strip()
        self.assertEqual(bio_tree, CORE_BATCH1_LOCKED_GX_CORE_TREE)
        diff_core = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "diff", f"{CORE_BATCH1_LOCKED_COMMIT}..{PHASE7_BIO_END_COMMIT}", "--", "gx-h/gx_core"],
            text=True,
        )
        self.assertEqual(
            diff_core,
            "",
            f"Track 7B-Bio closed range {CORE_BATCH1_LOCKED_COMMIT}..{PHASE7_BIO_END_COMMIT} MUST have 0 B gx_core diff:\n{diff_core[:400]}",
        )

        # Shared conda env mutation switch MUST remain False
        limits = json.loads((HARNESS_ROOT / "config/limits.json").read_text(encoding="utf-8"))
        sw = limits.get("switches", {}).get("modify_shared_conda_envs")
        self.assertIs(sw["value"] if isinstance(sw, dict) else sw, False)

        # Zero .pyc under gx-h
        self.assertEqual(list(HARNESS_ROOT.rglob("*.pyc")), [])

        # Official verify-catalog & release_sync --check
        py = sys.executable
        proc = subprocess.run(
            [py, "-B", "bin/gx-p0", "plugin", "verify-catalog"],
            cwd=str(REPO_ROOT), capture_output=True, text=True, check=True,
        )
        doc = json.loads(proc.stdout)
        self.assertTrue(doc["ok"], doc)
        self.assertEqual(doc["problems"], [], doc)
        self.assertEqual(doc["checked"]["static_catalog_index"], "valid", doc)

        rs = subprocess.run(
            [py, "-B", "gx-h/gx_libs/gx_plugin_build/release_sync.py", "--check"],
            cwd=str(REPO_ROOT), capture_output=True, text=True,
            env={**os.environ, "PYTHONPATH": f"{HARNESS_ROOT}:{HARNESS_ROOT / 'gx_libs'}"},
            check=True,
        )
        self.assertIn("ok", rs.stdout.lower())

    def test_02_routing_digests_severed_dependency_slimming_and_bio_object_types(self):
        """Verify 4-cell routing, exact digests, bio.* cross-edge object_types, severed enzyme-panel dep, and plugin.py slimming."""
        cfg = config.CONFIG_DIR
        wp = json.loads((cfg / "workflow_packages.json").read_text(encoding="utf-8"))
        rmc = wp["research_method_collections"]
        pinned_digests = {row["path"]: row["sha256"] for row in wp["plugins"]}

        frozen = capability_views.freeze_scope({
            "harness_policy": harness_policy.VERSION,
            "discovery_policy": capability_views.DISCOVERY_POLICY,
        })
        frozen_methods = {item["method"] for item in frozen["capability_options"]}
        full_scope = {"enabled": set(), "selectable": frozen_methods, "disabled": set(), "is_banned": lambda _: False}

        for pid, old_pver, new_pver, fam, new_cap, prev_cap, narrow_set, cols in PHASE7_BIO_2:
            with self.subTest(family=fam, new_cap=new_cap):
                pkg_rel = f"{pid}/{new_pver}"
                self.assertEqual(
                    pinned_digests.get(pkg_rel),
                    plugin_catalog.package_digest(INSTALLED / pkg_rel),
                )
                for col in cols:
                    self.assertIn(f"{pid}@{new_pver}", rmc[col])
                    self.assertIn(new_cap, rmc[col][f"{pid}@{new_pver}"])
                self.assertIn(new_cap, frozen_methods)
                self.assertIn(prev_cap, frozen_methods)

                # 4-cell routing gates
                decl = version_routing.family_declaration(fam)
                self.assertTrue(decl["compatibility_confirmed"])
                self.assertEqual(decl["verified_default"], new_cap)

                res_full, _, err_full, rec_full = version_routing.resolve_with_receipt(fam, full_scope)
                self.assertIsNone(err_full)
                self.assertEqual(res_full, new_cap)
                self.assertEqual(rec_full["resolution_source"], "verified_default_route")

                narrow_scope = {"enabled": set(), "selectable": set(narrow_set), "disabled": set(), "is_banned": lambda _: False}
                res_fb, _, err_fb, _ = version_routing.resolve_with_receipt(fam, narrow_scope)
                self.assertIsNone(err_fb)
                self.assertEqual(res_fb, prev_cap)

                res_pin, _, err_pin, rec_pin = version_routing.resolve_with_receipt(prev_cap, full_scope)
                self.assertIsNone(err_pin)
                self.assertEqual(res_pin, prev_cap)
                self.assertEqual(rec_pin["resolution_source"], "explicit_pin")

                # plugin.py slimming check
                old_loc = len((INSTALLED / pid / old_pver / "plugin.py").read_text(encoding="utf-8").splitlines())
                new_loc = len((INSTALLED / pid / new_pver / "plugin.py").read_text(encoding="utf-8").splitlines())
                self.assertLess(new_loc, old_loc, f"{pkg_rel}/plugin.py should be slimmer than {old_pver}")

        # Severed cross-edition dependency check on org.gx.seq-ligandmpnn/1.1.0
        lm_dir = INSTALLED / "org.gx.seq-ligandmpnn/1.1.0"
        lm_gp = json.loads((lm_dir / "gx_plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(lm_gp.get("dependencies"), [])
        lm_man = json.loads((lm_dir / "methods/ligandmpnn-enzyme-design.json").read_text(encoding="utf-8"))["manifest"]
        self.assertNotIn("--shared", lm_man["entry"]["argv_template"])
        self.assertTrue(all("enzyme_panel_lib" not in d for d in lm_man["required_data"]))
        self.assertNotIn("enzyme_panel_lib", (lm_dir / "job-scripts/ligandmpnn_design.py").read_text(encoding="utf-8"))

        # bio.* cross-edge object_type compatibility: colabfold ranked_0.pdb -> ligandmpnn structure -> candidate-cohort.json
        cf_man = json.loads((INSTALLED / "org.gx.model-colabfold/1.3.0/methods/colabfold-af2-fold.json").read_text(encoding="utf-8"))["manifest"]
        cf_out = cap_contract.manifest_output_object_types(cf_man)
        lm_in = cap_contract.manifest_input_object_types(lm_man)
        lm_out = cap_contract.manifest_output_object_types(lm_man)
        self.assertEqual(cf_out.get("ranked_0.pdb"), "bio.structure/1")
        self.assertEqual(lm_in.get("structure"), "bio.structure/1")
        self.assertEqual(lm_out.get("candidate-cohort.json"), "bio.candidate_cohort/4")
        self.assertTrue(cap_contract.object_types_compatible(cf_out["ranked_0.pdb"], lm_in["structure"]))

    def test_03_declarative_parameter_specs_v6_jobs_414_434_and_domain_guards(self):
        """Verify declarative parameter_specs, real v6_jobs.validate_node (414 before 434), and domain guards."""
        selected = [(pid, new_pver) for pid, _, new_pver, *_ in PHASE7_BIO_2]
        reg = plugin_loader.bootstrap(selected=selected)
        self.assertEqual(reg.failures, {}, reg.failures)
        gm_by_cap = {
            new_cap: reg.get(pid, new_pver).contributions.goal_methods[new_cap]
            for pid, _, new_pver, _, new_cap, *_ in PHASE7_BIO_2
        }

        from gx_core.artifacts.service import ArtifactService
        with tempfile.TemporaryDirectory(prefix="gx_s19_bio_v6jobs_") as td:
            with ResearchStudy(
                Path(td) / "ws",
                spec_updates={"project": "p7-bio-v6jobs", "capability_collections": ["fold_orthogonal", "enzyme_activity"]},
            ) as s:
                svc = ArtifactService(s.conn)
                struct_ref = svc.publish_bytes(
                    namespace=s.run_id, rel_path="s.pdb", kind="file:pdb",
                    data=b"ATOM      1  N   ALA A   1       0.000   0.000   0.000  1.00 20.00           N\nEND\n",
                    media_type="chemical/x-pdb", run_id=s.run_id, actor="test", origin="INGEST",
                    provenance={"object_type": "bio.structure/1"},
                ).artifact_ref
                motif_ref = svc.publish_bytes(
                    namespace=s.run_id, rel_path="motif.json", kind="file:json_report",
                    data=json.dumps({"schema": "gx.catalytic_motif/1", "catalytic_residues": [{"chain": "A", "auth_seq_id": 1, "aa": "A"}]}).encode("utf-8"),
                    media_type="application/json", run_id=s.run_id, actor="test", origin="INGEST",
                ).artifact_ref
                s.conn.commit()
                for pid, _, new_pver, fam, new_cap, *_ in PHASE7_BIO_2:
                    with self.subTest(capability=new_cap):
                        mdoc = json.loads((INSTALLED / pid / new_pver / "methods" / f"{fam}.json").read_text(encoding="utf-8"))
                        manifest = mdoc["manifest"]
                        pspecs = cap_contract.project_parameter_specs(manifest)
                        self.assertIsNotNone(pspecs)
                        self.assertEqual(set(pspecs), set(manifest["parameter_defaults"]))

                        calls: list[str] = []
                        orig_eff = v6_jobs.manifest.effective_parameters
                        orig_val = v6_jobs.capability_contract.validate_declared_parameters

                        def _spy_eff(m, supplied, _o=orig_eff):
                            calls.append("effective_parameters")
                            return _o(m, supplied)

                        def _spy_val(m, supplied, _o=orig_val, **kw):
                            calls.append("validate_declared_parameters")
                            self.assertEqual(set(supplied), set(m["parameter_defaults"]))
                            return _o(m, supplied, **kw)

                        hooks = gm_by_cap[new_cap]
                        inputs_list = [struct_ref] if fam == "colabfold-af2-fold" else [struct_ref, motif_ref]
                        with patch.object(v6_jobs, "authorized_method", return_value=({"manifest": manifest, "bundle": None}, None)), \
                             patch.object(v6_jobs.goal_plugins, "method", return_value=hooks), \
                             patch.object(v6_jobs.manifest, "effective_parameters", side_effect=_spy_eff), \
                             patch.object(v6_jobs.capability_contract, "validate_declared_parameters", side_effect=_spy_val):
                            v6_jobs.validate_node(
                                s.conn, s.run_id,
                                {"branch": "b1", "capability": new_cap, "inputs": inputs_list, "parameters": {}, "depends_on": []},
                                node_ids=(), visible_refs=tuple(inputs_list),
                            )
                            self.assertEqual(calls[:2], ["effective_parameters", "validate_declared_parameters"])
                        with patch.object(v6_jobs, "authorized_method", return_value=({"manifest": manifest, "bundle": None}, None)), \
                             patch.object(v6_jobs.goal_plugins, "method", return_value=hooks), \
                             self.assertRaises(SchemaInvalid) as bad:
                            v6_jobs.validate_node(
                                s.conn, s.run_id,
                                {"branch": "b1", "capability": new_cap, "inputs": inputs_list, "parameters": {"bogus_param": 1}, "depends_on": []},
                                node_ids=(), visible_refs=tuple(inputs_list),
                            )
                        self.assertEqual(bad.exception.details.get("reason"), "invalid_parameter")

        # Domain guards not expressible in flat scalar parameter_specs
        cf_hooks = gm_by_cap["colabfold-af2-fold@4"]
        with self.assertRaises(ValueError):
            cf_hooks.validate(None, "colabfold-af2-fold@4", ["gxa_1"], {"chain_id": "-bad"}, producers={})

        lm_hooks = gm_by_cap["ligandmpnn-enzyme-design@3"]
        class _NonEnzymeCtx:
            def read_json(self, ref):
                return {"schema": "gx.target_spec/2", "target_id": "binder_only"}
        with self.assertRaises(ValueError):
            lm_hooks.validate(_NonEnzymeCtx(), "ligandmpnn-enzyme-design@3", ["gxa_s", "gxa_ts"], {"temperature": 0.15}, producers={})
        with self.assertRaises(ValueError):
            lm_hooks.validate(_NonEnzymeCtx(), "ligandmpnn-enzyme-design@3", ["gxa_s", "gxa_ts"], {"temperature": 0.0}, producers={"gxa_ts": "n1"})

    def test_04_biopdb_17_fixture_differential_parity_in_both_conda_envs(self):
        """Run 17-fixture Bio.PDB differential parity (13 RCSB + 4 adversarial) inside colabfold-af2 AND ligandmpnn."""
        conda_root = Path(os.environ.get("GX_CONDA_ROOT", "/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx/science-root/conda/envs"))
        for env_name in ("colabfold-af2", "ligandmpnn"):
            py = conda_root / env_name / "bin/python"
            if not py.is_file():
                self.skipTest(f"Shared conda env {env_name} not present at {py}")
            with self.subTest(conda_env=env_name):
                proc = subprocess.run(
                    [str(py), "-I", "-B", "-c", PARITY_HARNESS_CODE, str(REPO_ROOT)],
                    capture_output=True, text=True, check=True,
                )
                doc = json.loads(proc.stdout)
                self.assertEqual(doc["total"], 17, doc)
                self.assertTrue(doc["all_ok"], json.dumps([r for r in doc["results"] if not (r["cf_ok"] and r["lm_ok"] and r["rt_ok"])], indent=2))
                # Verify D-AA fixture was actively refused (not silently passed!)
                daa_row = next(r for r in doc["results"] if r["fixture"] == "adv_daa_mse.pdb")
                self.assertTrue(daa_row["cf_refused"], "D-AA fixture MUST be refused by colabfold Bio.PDB parser")


if __name__ == "__main__":
    unittest.main()
