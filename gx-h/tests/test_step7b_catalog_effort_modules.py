"""Step 7B acceptance suite: zero-import static catalog index, unified card_from_bundle,
single-pass classification, single effort truth, discriminating-experiment big module,
5-class contribution sample, and 0.177.3 GX decision cold-resume combined probe.
"""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
ACCEPTANCE = REPO / "acceptance"
if str(ACCEPTANCE) not in sys.path:
    sys.path.insert(0, str(ACCEPTANCE))

from gx_core import budgets, config
from gx_core.artifacts import ArtifactService
from gx_core.capabilities import environments, science_sites, shipped
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.hostobs import codex_pin
from gx_core.p0 import (
    capability_views,
    catalog_index,
    catalog_resources,
    catalog_taxonomy,
    harness_policy,
    v62_catalog,
    v62_native,
    v6_goal,
    v6_native,
    v6_recipes,
)
from gx_core.persistence import store
from gx_core.plugins import catalog_invariants, goal as goal_plugins, loader, static_catalog_index
from gx_core.plugins.catalog import package_digest
from acceptance.v62a.interleavings_fixture import draft
from tests.test_step6_blueprint_6abc import ResearchStudy


class Step7BCatalogEffortModulesTests(unittest.TestCase):
    def test_01_fresh_process_zero_import_static_index_list_detail_and_selection(self):
        """Falsifiable fresh-process proof: hitting static_catalog_index performs 0 plugin imports,
        0 _register calls, and 0 loader.bootstrap calls across list, detail (with filled inputs!),
        module discovery, and provider selection; explicit dynamic validation & single-method load
        remain independently scoped to only their target closure.
        """
        idx_file = static_catalog_index.index_path(config.CONFIG_DIR)
        self.assertTrue(idx_file.is_file(), f"Missing generated static catalog index: {idx_file}")

        probe_code = r"""
import json, os, sys, tempfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from gx_core import config
from gx_core.capabilities import environments, science_sites, shipped
from gx_core.p0 import capability_views, catalog_index, harness_policy, v62_catalog, v6_goal
from gx_core.persistence import store
from gx_core.plugins import goal as goal_plugins, loader, static_catalog_index

# Spy on loader.bootstrap and loader._register before ANY catalog operation.
counts = {"bootstrap": 0, "register": 0, "bootstrap_selected": []}
orig_boot = loader.bootstrap
orig_reg = loader._register

def spy_boot(*args, **kwargs):
    counts["bootstrap"] += 1
    sel = kwargs.get("selected")
    if sel is None and len(args) >= 3:
        sel = args[2]
    counts["bootstrap_selected"].append(len(list(sel)) if sel is not None else -1)
    return orig_boot(*args, **kwargs)

def spy_reg(*args, **kwargs):
    counts["register"] += 1
    return orig_reg(*args, **kwargs)

loader.bootstrap = spy_boot
loader._register = spy_reg

before_mods = set(sys.modules)

# 1) Active + full snapshots
snap = catalog_index._snapshot(include_archived=False)
snap_full = catalog_index._snapshot(include_archived=True)

# 2) v62_catalog.for_start (medium + deep + capability_options)
grid_pin = shipped.pin(shipped.GRID)
med = v62_catalog.for_start({
    "research_effort": "medium",
    "harness_policy": harness_policy.VERSION,
    "capability_options": [{"method": shipped.GRID, "digest": grid_pin}],
})
deep = v62_catalog.for_start({
    "research_effort": "deep",
    "harness_policy": harness_policy.VERSION,
})

# 3) Pure-data provider selection (both plugin-backed and builtin)
sel_enzyme = goal_plugins.select_providers_from_index(
    ["catapro-activity@1"], ["org.gx.glycosidase-activity@1.0.0"]
)
sel_builtin = goal_plugins.select_providers_from_index([shipped.GRID], [])

# 4) Real gx.harness/3 Run with FILLED inputs matching a 59/158 _domain_provider card!
with tempfile.TemporaryDirectory() as tmp:
    folder = Path(tmp)
    panel = {"schema": "gx.glycosidase_stability_panel/1", "parent_id": "P26208"}
    assay = {"schema": "gx.glycosidase_activity_assay/1", "parent_id": "P26208",
             "substrate_id": "CHEBI:18411", "temperature_c": 50, "duration_minutes": 30, "ph": 5.5}
    other = dict(assay, substrate_id="CHEBI:16551")
    files = []
    for name, doc in (("panel", panel), ("assay", assay), ("other", other)):
        p = folder / f"{name}.json"
        p.write_text(json.dumps(doc), encoding="utf-8")
        files.append({"role": name, "path": str(p)})

    with closing(store.open_store(folder / "gx.db")) as conn:
        run_id = v6_goal.start(
            conn,
            {
                "project": "zero-import-probe",
                "mode": "goal",
                "objective": "Verify static index listing & detail with filled inputs.",
                "research_effort": "medium",
                "harness_policy": harness_policy.VERSION,
                "discovery_policy": capability_views.DISCOVERY_POLICY,
                "capabilities": [shipped.GRID],
                "input_files": files,
            },
            run_key="zero-import",
            current=None,
        )["run_id"]
        data = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()[0])
        refs = {f["role"]: f["artifact_ref"] for f in data["files"]}
        filled = [{"role": "panel", "artifact_ref": refs["panel"]}, {"role": "assay", "artifact_ref": refs["assay"]}]
        filled_bad = [{"role": "panel", "artifact_ref": refs["panel"]}, {"role": "assay", "artifact_ref": refs["other"]}]
        brief = {"run_id": run_id, "scope": "run", "materials": filled}

        # Listing with filled inputs (must NOT invoke dynamic validators!)
        listing = catalog_index.query(conn, run_id, brief, {"kind": "all", "limit": 40}, data["inputs"])
        catpred_list = catalog_index.query(conn, run_id, brief, {"kind": "method", "query": "catpred-activity@1"}, data["inputs"])
        # Detail on a _domain_provider card with filled inputs under gx.harness/3
        catpred_detail = catalog_index.query(
            conn, run_id, brief, {"kind": "method", "reference": "catpred-activity@1"}, data["inputs"]
        )
        # Detail on a non-_domain_provider builtin card
        grid_detail = catalog_index.query(
            conn, run_id, brief, {"kind": "method", "reference": shipped.GRID}, data["inputs"]
        )
        # Detail on TWO installed research modules via catalog_index AND v62_catalog (Codex R01 Blocker 1:
        # MUST stay 0 bootstrap, 0 register, 0 gx_ext_*)!
        mod_de_detail = catalog_index.query(
            conn, run_id, brief, {"kind": "module", "reference": "discriminating_experiment@1"}, data["inputs"]
        )
        mod_inv_detail = catalog_index.query(
            conn, run_id, brief, {"kind": "module", "reference": "investigation@1"}, data["inputs"]
        )
        mod_de_v62 = v62_catalog.query(
            conn, run_id, brief, {"kind": "module", "reference": "discriminating_experiment@1"}
        )

        phase1_plugin_mods = sorted(m for m in (set(sys.modules) - before_mods) if m.startswith("gx_ext_"))
        phase1 = {
            "counts": dict(counts),
            "plugin_mods": phase1_plugin_mods,
            "active_methods": len(snap.methods),
            "full_methods": len(snap_full.methods),
            "listing_total": listing["total"],
            "catpred_list_count": catpred_list["total"],
            "catpred_domain_static": catpred_detail["input_coverage"]["domain"],
            "grid_domain_static": grid_detail["input_coverage"]["domain"],
            "med_modules": [m["module_id"] for m in med["modules"]],
            "deep_modules": [m["module_id"] for m in deep["modules"]],
            "sel_enzyme_keys": sorted(sel_enzyme.keys()) if sel_enzyme else [],
            "sel_builtin_keys": sorted(sel_builtin.keys()) if sel_builtin is not None else None,
            "mod_de_caps": mod_de_detail["spec"]["capabilities"],
            "mod_de_tools": mod_de_detail["spec"]["tools"],
            "mod_inv_caps": mod_inv_detail["spec"]["capabilities"],
            "mod_de_v62_eq": mod_de_v62["spec"] == mod_de_detail["spec"],
        }

        # Verify static module detail matches live resolve(..., allow_static=False) identically!
        live_de = v62_catalog.resolve(conn, run_id, "discriminating_experiment", "1", allow_static=False)
        live_inv = v62_catalog.resolve(conn, run_id, "investigation", "1", allow_static=False)
        assert mod_de_detail["spec"] == live_de, (mod_de_detail["spec"], live_de)
        assert mod_inv_detail["spec"] == live_inv, (mod_inv_detail["spec"], live_inv)
        # Reset sys.modules / spy baseline after live module resolution check so Phase 2/3 measure their own delta
        after_mod_live_mods = set(sys.modules)
        after_mod_live_regs = counts["register"]

        # Phase 2: Explicit dynamic validation loads ONLY the target pinned provider closure (not 114)!
        dyn_ok = catalog_index.query(
            conn, run_id, brief, {"kind": "method", "reference": "catpred-activity@1"}, data["inputs"],
            validate_domain=True,
        )
        dyn_bad = catalog_index.query(
            conn, run_id, {"run_id": run_id, "scope": "run", "materials": filled_bad},
            {"kind": "method", "reference": "catpred-activity@1"}, data["inputs"],
            validate_domain=True,
        )
        phase2_root_namespaces = sorted({
            m.split(".", 1)[0] for m in (set(sys.modules) - after_mod_live_mods) if m.startswith("gx_ext_")
        })

        # Phase 3: goal._discover on a 2-plugin closure (scholarly-pages@1.1.0 -> scholarly-sources@1.0.0)
        # loads ONLY its 2-plugin closure, NOT all 114 plugins!
        before_p3_reg = counts["register"]
        disc = goal_plugins._discover(["scholarly-page-search@2"], [])
        p3_added_regs = counts["register"] - before_p3_reg

        print(json.dumps({
            "phase1": phase1,
            "phase2": {
                "dyn_ok_status": dyn_ok["input_coverage"]["domain"]["status"],
                "dyn_bad_status": dyn_bad["input_coverage"]["domain"]["status"],
                "loaded_plugin_namespaces": len(phase2_root_namespaces),
                "register_calls_after_p2": counts["register"] - after_mod_live_regs,
            },
            "phase3": {
                "discovered_caps": sorted(disc.keys()),
                "added_register_calls": p3_added_regs,
                "last_bootstrap_selected": counts["bootstrap_selected"][-1],
            },
        }))
"""
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONPATH"] = f"{REPO / 'gx-h'}:{REPO}"
        proc = subprocess.run(
            [sys.executable, "-B", "-c", probe_code],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, f"Subprocess failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        out = json.loads(proc.stdout.strip().splitlines()[-1])

        p1 = out["phase1"]
        self.assertEqual(p1["counts"]["bootstrap"], 0, p1)
        self.assertEqual(p1["counts"]["register"], 0, p1)
        self.assertEqual(p1["plugin_mods"], [], p1)
        self.assertGreaterEqual(p1["active_methods"], 158)
        self.assertGreater(p1["full_methods"], p1["active_methods"])
        self.assertEqual(p1["catpred_domain_static"]["status"], "unknown")
        self.assertEqual(p1["catpred_domain_static"]["reason"], "unverified_dynamic_validator")
        self.assertEqual(p1["catpred_domain_static"]["basis"], "static_declaration_only")
        self.assertIn("discriminating_experiment", p1["med_modules"])
        self.assertIn("discriminating_experiment", p1["deep_modules"])
        self.assertEqual(p1["sel_enzyme_keys"], ["catapro-activity@1"])
        self.assertEqual(p1["sel_builtin_keys"], [])
        self.assertIn("gx_submit_module_report", p1["mod_de_tools"])
        self.assertTrue(p1["mod_de_v62_eq"])

        # Phase 2: Explicit dynamic validation checks supported vs unsupported while loading ONLY its 2-pkg closure
        # (org.gx.glycosidase-activity@1.0.0 -> org.gx.glycosidase-stability@1.0.0, NOT all 114 plugins)!
        p2 = out["phase2"]
        self.assertEqual(p2["dyn_ok_status"], "supported")
        self.assertEqual(p2["dyn_bad_status"], "unsupported")
        self.assertEqual(p2["loaded_plugin_namespaces"], 2)

        # Phase 3: Single-capability discovery with 1 dependency loads ONLY its 2-plugin closure (NOT 114)!
        p3 = out["phase3"]
        self.assertEqual(p3["discovered_caps"], ["scholarly-page-search@2"])
        self.assertEqual(p3["last_bootstrap_selected"], 1)
        self.assertEqual(p3["added_register_calls"], 2)

    def test_02_static_index_invalidation_and_transparent_fallback(self):
        """Verify invalidation across dependency, taxonomy errata, retirement, routing, shipped, and corruption."""
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg = base / "config"
        cfg.mkdir(parents=True)
        install_root = base / "plugins" / "installed"
        install_root.mkdir(parents=True)

        # Copy 2 real small packages (one active with a method, one active research_module)
        pkg_names = ("org.gx.pcna-archive/1.0.0", "org.gx.discriminating-experiment/1.0.0")
        wp_plugins = []
        for rel in pkg_names:
            src = config.HARNESS_ROOT / "plugins" / "installed" / rel
            dst = install_root / rel
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__"))
            wp_plugins.append({"path": rel, "sha256": package_digest(dst)})

        wp_doc = {
            "plugins": wp_plugins,
            "archived_plugins": [],
            "archived_methods": {},
            "research_method_collections": {
                "public_databases": {
                    "org.gx.pcna-archive@1.0.0": ["pcna-archive-search@1", "pcna-archive-fetch@1"],
                }
            },
            "default_research_module_versions": {"gx.evidence/6.2.4": {"discriminating_experiment": "1"}},
        }
        (cfg / "workflow_packages.json").write_text(json.dumps(wp_doc, indent=2), encoding="utf-8")
        (cfg / "shipped.json").write_text(json.dumps({"capabilities": {}, "standalone_goal_methods": []}), encoding="utf-8")
        (cfg / "method_card_taxonomy.json").write_text(json.dumps({"entries": []}), encoding="utf-8")
        (cfg / "version_routing.json").write_text(json.dumps({"families": {}}), encoding="utf-8")
        (cfg / "science_site_access.json").write_text(
            json.dumps({"schema": "gx.site_access/2", "default_collections": ["public_databases"], "deny": {}}),
            encoding="utf-8",
        )

        with patch.object(config, "HARNESS_ROOT", base), patch.object(config, "CONFIG_DIR", cfg):
            catalog_index._installed.cache_clear()
            self.addCleanup(catalog_index._installed.cache_clear)

            # Build and write static index
            doc = static_catalog_index.build_index(base, cfg, install_root=install_root)
            static_catalog_index.write_index(doc, config_dir=cfg)
            self.assertIsNotNone(static_catalog_index.load_valid(base, cfg, install_root=install_root))

            # Read-only release_catalog_report reports static_catalog_index == "valid"
            rep_ok = catalog_invariants.release_catalog_report(config_dir=cfg, install_root=install_root)
            self.assertTrue(rep_ok["ok"], rep_ok)
            self.assertEqual(rep_ok["checked"]["static_catalog_index"], "valid")

            # Index hit uses 0 loader.bootstrap calls; repeated loads hit stat cache with 0 re-hashing!
            with patch.object(loader, "bootstrap", side_effect=AssertionError("must hit static index")):
                snap = catalog_index._snapshot(include_archived=False)
                self.assertEqual(len(snap.methods), 2)
                for_start = v62_catalog.for_start({"research_effort": "medium", "harness_policy": harness_policy.VERSION})
                self.assertEqual([m["module_id"] for m in for_start["modules"]], ["discriminating_experiment"])
                with patch.object(static_catalog_index, "package_digest", side_effect=AssertionError("must not re-hash unchanged trees")):
                    self.assertIsNotNone(static_catalog_index.load_valid(base, cfg, install_root=install_root))
                    snap2 = catalog_index._snapshot(include_archived=False)
                    self.assertEqual(len(snap2.methods), 2)

            # Save the post-write_index workflow_packages.json (which now pins static_catalog_index)
            orig_wp_pinned = (cfg / "workflow_packages.json").read_bytes()

            def _assert_invalidates_and_restores(mutate_fn, restore_fn, label):
                mutate_fn()
                try:
                    self.assertIsNone(
                        static_catalog_index.load_valid(base, cfg, install_root=install_root),
                        f"{label} did not invalidate static index",
                    )
                    rep_stale = catalog_invariants.release_catalog_report(config_dir=cfg, install_root=install_root)
                    self.assertFalse(rep_stale["ok"], f"{label}: verify-catalog should flag stale index")
                    self.assertEqual(rep_stale["checked"]["static_catalog_index"], "stale_or_invalid")
                finally:
                    restore_fn()
                self.assertIsNotNone(
                    static_catalog_index.load_valid(base, cfg, install_root=install_root),
                    f"{label} restore did not re-validate static index",
                )

            # Codex R01 Counterexample 2a: editing package-internal module_declaration.json (efforts -> deep only)
            # without touching workflow_packages.json MUST invalidate load_valid() and match no-index behavior!
            decl_path = install_root / "org.gx.discriminating-experiment/1.0.0/module_declaration.json"
            orig_decl = decl_path.read_bytes()
            mut_decl = json.loads(orig_decl)
            mut_decl["efforts"] = ["deep"]
            decl_path.write_text(json.dumps(mut_decl, indent=2), encoding="utf-8")
            try:
                self.assertIsNone(
                    static_catalog_index.load_valid(base, cfg, install_root=install_root),
                    "Tampering module_declaration.json must invalidate static index",
                )
                with self.assertRaisesRegex(SchemaInvalid, "Unavailable research module grants for medium"):
                    v62_catalog.for_start({
                        "research_effort": "medium",
                        "research_modules": ["discriminating_experiment@1"],
                    })
                rep_tamper = catalog_invariants.release_catalog_report(config_dir=cfg, install_root=install_root)
                self.assertFalse(rep_tamper["ok"])
            finally:
                decl_path.write_bytes(orig_decl)
            self.assertIsNotNone(static_catalog_index.load_valid(base, cfg, install_root=install_root))

            # Codex R01 Counterexample 2b: editing static_catalog_index.json (research_modules -> []) while keeping
            # invalidation_key intact MUST invalidate load_valid() and fall back identically to no-index behavior!
            idx_p = static_catalog_index.index_path(cfg)
            orig_idx_bytes = idx_p.read_bytes()
            tampered_idx = json.loads(orig_idx_bytes)
            tampered_idx["research_modules"] = []
            idx_p.write_text(json.dumps(tampered_idx), encoding="utf-8")
            try:
                self.assertIsNone(
                    static_catalog_index.load_valid(base, cfg, install_root=install_root),
                    "Tampering static_catalog_index.json content must fail trusted release SHA-256 pin",
                )
                fallback_start = v62_catalog.for_start({
                    "research_effort": "medium",
                    "research_modules": ["discriminating_experiment@1"],
                })
                self.assertEqual([m["module_id"] for m in fallback_start["modules"]], ["discriminating_experiment"])
                rep_idx_tamper = catalog_invariants.release_catalog_report(config_dir=cfg, install_root=install_root)
                self.assertFalse(rep_idx_tamper["ok"])
            finally:
                idx_p.write_bytes(orig_idx_bytes)
            self.assertIsNotNone(static_catalog_index.load_valid(base, cfg, install_root=install_root))

            # Unpinned static_catalog_index.json (pin removed from workflow_packages.json) must NOT be trusted!
            unpinned_wp = json.loads(orig_wp_pinned)
            unpinned_wp.pop("static_catalog_index", None)
            _assert_invalidates_and_restores(
                lambda: (cfg / "workflow_packages.json").write_text(json.dumps(unpinned_wp), encoding="utf-8"),
                lambda: (cfg / "workflow_packages.json").write_bytes(orig_wp_pinned),
                "unpinned_index",
            )

            # 1) Taxonomy errata mutation -> invalidates + transparent fallback picks up errata!
            orig_tax = (cfg / "method_card_taxonomy.json").read_bytes()
            new_tax = {
                "entries": [{
                    "capability_version": "pcna-archive-search@1",
                    "provider": "org.gx.pcna-archive@1.0.0",
                    "views": ["data_retrieval"],
                    "extra_aliases": ["step7b-errata-probe"],
                }]
            }
            _assert_invalidates_and_restores(
                lambda: (cfg / "method_card_taxonomy.json").write_text(json.dumps(new_tax), encoding="utf-8"),
                lambda: (cfg / "method_card_taxonomy.json").write_bytes(orig_tax),
                "taxonomy_errata",
            )
            # Confirm live fallback observes the mutated errata seamlessly
            (cfg / "method_card_taxonomy.json").write_text(json.dumps(new_tax), encoding="utf-8")
            snap_fallback = catalog_index._snapshot(include_archived=False)
            pcna = next(m for m in snap_fallback.methods if m["capability_version"] == "pcna-archive-search@1")
            self.assertIn("step7b-errata-probe", pcna["aliases"])
            (cfg / "method_card_taxonomy.json").write_bytes(orig_tax)

            # 2) Retirement status mutation (`archived_methods`) -> invalidates + live fallback hides retired method
            retired_wp = dict(json.loads(orig_wp_pinned), archived_methods={"org.gx.pcna-archive/1.0.0": ["pcna-archive-fetch@1"]})
            _assert_invalidates_and_restores(
                lambda: (cfg / "workflow_packages.json").write_text(json.dumps(retired_wp), encoding="utf-8"),
                lambda: (cfg / "workflow_packages.json").write_bytes(orig_wp_pinned),
                "archived_methods",
            )
            (cfg / "workflow_packages.json").write_text(json.dumps(retired_wp), encoding="utf-8")
            active_caps = {m["capability_version"] for m in catalog_index._snapshot(include_archived=False).methods}
            self.assertEqual(active_caps, {"pcna-archive-search@1"})
            (cfg / "workflow_packages.json").write_bytes(orig_wp_pinned)

            # 3) Dependency manifest mutation (`gx_plugin.json` edited) -> invalidates
            mpath = install_root / "org.gx.discriminating-experiment/1.0.0/gx_plugin.json"
            orig_m = mpath.read_bytes()
            mut_m = json.loads(orig_m)
            mut_m["description"] = "mutated-dependency-test"
            _assert_invalidates_and_restores(
                lambda: mpath.write_text(json.dumps(mut_m), encoding="utf-8"),
                lambda: mpath.write_bytes(orig_m),
                "dependency_manifest",
            )

            # 4) Version routing mutation -> invalidates
            orig_vr = (cfg / "version_routing.json").read_bytes()
            _assert_invalidates_and_restores(
                lambda: (cfg / "version_routing.json").write_text(
                    json.dumps({"families": {"pcna-archive-search": {"verified_versions": ["pcna-archive-search@1"]}}}),
                    encoding="utf-8",
                ),
                lambda: (cfg / "version_routing.json").write_bytes(orig_vr),
                "version_routing",
            )

            # 5) Shipped manifest pin mutation -> invalidates
            orig_ship = (cfg / "shipped.json").read_bytes()
            _assert_invalidates_and_restores(
                lambda: (cfg / "shipped.json").write_text(
                    json.dumps({"capabilities": {"fixture-grid@1": "0" * 64}, "standalone_goal_methods": []}),
                    encoding="utf-8",
                ),
                lambda: (cfg / "shipped.json").write_bytes(orig_ship),
                "shipped_json",
            )

            # 6) Corrupt JSON index -> graceful None + fallback
            idx_p = static_catalog_index.index_path(cfg)
            orig_idx = idx_p.read_bytes()
            idx_p.write_text("{broken json", encoding="utf-8")
            try:
                self.assertIsNone(static_catalog_index.load_valid(base, cfg, install_root=install_root))
                self.assertEqual(len(catalog_index._snapshot(include_archived=False).methods), 2)
            finally:
                idx_p.write_bytes(orig_idx)

    def test_03_card_from_bundle_parity_and_entry_action_derived_workflow_flags(self):
        """Verify unified card_from_bundle across all 3 callers and _project_entry_action-derived workflow flags."""
        # 1) card_from_bundle matches builtin _release_method_card & metric_contract projection
        grid_path = config.HARNESS_ROOT / shipped.MANIFESTS[shipped.GRID]
        grid_card = v62_catalog._release_method_card(shipped.GRID, grid_path)
        bundle = json.loads(grid_path.read_bytes())
        for slot in ("entry_script", "parser"):
            if bundle.get(slot):
                rel = bundle[slot]
                from gx_core.domain import ids
                bundle[slot] = {"path": rel, "sha256": ids.sha256_of_file(config.HARNESS_ROOT / rel)}
        pin = shipped.portable_digest(bundle)
        direct_false = v62_catalog.card_from_bundle(bundle, pin, metric_contract=False)
        direct_true = v62_catalog.card_from_bundle(bundle, pin, metric_contract=True)
        self.assertEqual(grid_card, direct_false)
        self.assertEqual(direct_true["capability_version"], shipped.GRID)
        self.assertEqual(direct_true["portable_sha256"], pin)

        # 2) Workflow flags (`executable_workflow`, `runnable_entry`, `linked_knowledge`) strictly mirror entry_action
        recipe_base = {
            "kind": "recipe",
            "reference": "demo-recipe@1",
            "status": "available",
            "digest": "a" * 64,
            "entry": "legacy_should_be_removed",
        }
        # Run Lead WITH gx_instantiate_recipe
        r_run = catalog_index._annotate_row_views_and_workflow(
            dict(recipe_base), "run", can_instantiate_recipe=True, available_tools={v6_recipes.INSTANTIATE}
        )
        self.assertTrue(r_run["entry_action"]["callable"])
        self.assertEqual(r_run["entry_action"]["action"], "preview_then_adopt")
        self.assertTrue(r_run["executable_workflow"])
        self.assertTrue(r_run["execution_granted"])
        self.assertEqual(r_run["runnable_entry"], v6_recipes.INSTANTIATE)
        self.assertNotIn("entry", r_run)

        # Run Lead WITHOUT gx_instantiate_recipe in available_tools -> NOT runnable
        r_notool = catalog_index._annotate_row_views_and_workflow(
            dict(recipe_base), "run", can_instantiate_recipe=True, available_tools={"gx_query_catalog"}
        )
        self.assertFalse(r_notool["entry_action"]["callable"])
        self.assertFalse(r_notool["executable_workflow"])
        self.assertFalse(r_notool["execution_granted"])
        self.assertNotIn("runnable_entry", r_notool)

        # Module scope shareable_suggest_lead -> NOT executable, keeps suggest entry
        r_mod = catalog_index._annotate_row_views_and_workflow(
            dict(recipe_base, status="shareable_suggest_lead", entry="suggest_to_lead_for_gx_instantiate_recipe"),
            "module:m1",
            can_instantiate_recipe=False,
            available_tools={"gx_query_catalog"},
        )
        self.assertEqual(r_mod["entry_action"]["action"], "suggest_to_lead")
        self.assertFalse(r_mod["executable_workflow"])
        self.assertNotIn("runnable_entry", r_mod)
        self.assertEqual(r_mod["entry"], "suggest_to_lead_for_gx_instantiate_recipe")

        # Skill and knowledge_guide -> read_only, executable_workflow=False, linked_knowledge=True
        s_row = catalog_index._annotate_row_views_and_workflow(
            {"kind": "skill", "reference": "gx2understand@1", "status": "available"}, "run"
        )
        self.assertFalse(s_row["entry_action"]["callable"])
        self.assertFalse(s_row["executable_workflow"])
        self.assertTrue(s_row["linked_knowledge"])
        self.assertNotIn("runnable_entry", s_row)

        kg_row = catalog_index._annotate_row_views_and_workflow(
            {"kind": "method", "reference": "guide@1", "status": "available", "resource_form": "knowledge_guide", "execution_granted": True},
            "run",
        )
        self.assertFalse(kg_row["entry_action"]["callable"])
        self.assertFalse(kg_row["executable_workflow"])
        self.assertFalse(kg_row["execution_granted"])
        self.assertTrue(kg_row["linked_knowledge"])

        # 3) Disabled & missing-deployment truthfulness on static-index cards
        pcna_card = next(
            c for c in catalog_index.installed_methods(registered_only=True)
            if c["capability_version"] == "pcna-archive-search@1"
        )
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "truthful"
            grid_file = Path(tmp) / "grid.json"
            grid_file.write_text(json.dumps({
                "fixture_version": "1", "synthetic": True, "method_id": "fixture-grid",
                "method_version": "1", "candidates": [{"candidate_id": "c1", "x": 1.0}],
            }), encoding="utf-8")
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": [shipped.GRID],
                    "capability_options": [
                        {"method": shipped.GRID, "digest": shipped.pin(shipped.GRID)},
                        {
                            "method": "pcna-archive-search@1",
                            "digest": pcna_card["portable_sha256"],
                            "provider": pcna_card["provider"],
                        },
                    ],
                    "input_files": [{"path": str(grid_file), "role": "grid"}],
                },
            ) as s:
                # Explicitly disable fixture-grid@1 -> static index query reports explicitly_disabled
                rev0 = capability_views.current(s.conn, s.run_id)["revision"]
                s.call(s.lead, "gx_select_capability", {"method": shipped.GRID, "action": "disable", "revision": rev0}, "dis")
                dis_detail = s.call(s.lead, v62_native.QUERY, {"kind": "method", "reference": shipped.GRID}, "q-dis")
                self.assertFalse(dis_detail["entry_action"]["callable"])
                self.assertEqual(dis_detail["entry_action"]["reason"], "explicitly_disabled")

                # Missing deployment file on a selectable static-index plugin method -> pinned_deployment_missing
                dep_files = pcna_card.get("_deployment_files") or []
                self.assertTrue(dep_files)
                orig_is_file = Path.is_file
                missing_suffix = dep_files[0]

                def fake_is_file(self_path):
                    if str(self_path).endswith(missing_suffix):
                        return False
                    return orig_is_file(self_path)

                with patch.object(Path, "is_file", fake_is_file):
                    miss_detail = s.call(
                        s.lead, v62_native.QUERY,
                        {"kind": "method", "reference": "pcna-archive-search@1"}, "q-miss",
                    )
                self.assertEqual(miss_detail["status"], "pinned_deployment_missing")
                self.assertEqual(miss_detail["installation_status"], "unavailable")
                self.assertFalse(miss_detail["entry_action"]["callable"])
                self.assertEqual(miss_detail["entry_action"]["reason"], "pinned_deployment_missing")

    def test_04_single_pass_taxonomy_and_database_split_regression(self):
        """Protect 13 intersection / 19 plugin_category-only database split & eliminate 2 false keyword appends."""
        snap = catalog_index._snapshot(include_archived=False)
        self.assertGreaterEqual(len(snap.methods), 158)

        db_pc = {(m["capability_version"], m.get("provider")) for m in snap.methods if m.get("plugin_category") == "database"}
        db_mk = {(m["capability_version"], m.get("provider")) for m in snap.methods if "database" in catalog_resources._method_kinds(m)}

        self.assertEqual(len(db_pc), 32)
        self.assertEqual(len(db_mk), 13)
        self.assertEqual(len(db_pc & db_mk), 13)
        self.assertEqual(len(db_pc - db_mk), 19)
        self.assertEqual(len(db_mk - db_pc), 0)

        # The two formerly misclassified evaluation cards must NOT get keyword-appended "database"!
        for eval_cap in ("archival-fab-coverage@1", "archival-peptide-coverage@1"):
            card = next(m for m in snap.methods if m["capability_version"] == eval_cap)
            self.assertEqual(card["views"], ["evaluation"])
            self.assertEqual(card["plugin_category"], "small_module")
            self.assertEqual(catalog_resources._method_kinds(card), set())
            self.assertEqual(card["_kinds"], ["method"])

        # Synthetic explicit declarations never get keyword-appended across categories:
        res_declared = {
            "catalog_kind": "research",
            "method": {"family": "literature_archive_database"},
            "outputs": [{"name": "out.json", "acquired_material": True}],
        }
        self.assertEqual(catalog_resources._method_kinds(res_declared), {"research"})

        db_declared = {
            "plugin_category": "database",
            "taxonomy_source": "plugin_native",
            "views": ["data_retrieval"],
            "method": {"family": "meter_telemetry_reader"},
            "outputs": [{"name": "series.json"}],
        }
        self.assertEqual(catalog_resources._method_kinds(db_declared), {"database"})

        non_db_declared = {
            "plugin_category": "small_module",
            "taxonomy_source": "plugin_native",
            "views": ["evaluation"],
            "method": {"family": "archive_database_checker"},
            "outputs": [{"name": "qc.json"}],
        }
        self.assertEqual(catalog_resources._method_kinds(non_db_declared), set())

    def test_05_single_effort_source_of_truth_and_legacy_parity(self):
        """Verify EFFORT_PROFILES in harness_policy is the sole immutable truth and parallel tables are deleted."""
        # Parallel tables must be gone!
        self.assertFalse(hasattr(v62_catalog, "_EFFORT"))
        self.assertFalse(hasattr(v62_catalog, "_QUICK"))
        self.assertFalse(hasattr(v6_goal, "EFFORT_TARGETS"))
        self.assertFalse(hasattr(v6_goal, "EFFORT_GUIDANCE"))
        self.assertFalse(hasattr(v6_goal, "_EFFORT_COMMON_GUIDANCE"))

        # EFFORT_PROFILES is immutable
        with self.assertRaises(TypeError):
            harness_policy.EFFORT_PROFILES["custom"] = None  # type: ignore[index]
        with self.assertRaises(Exception):
            harness_policy.EFFORT_PROFILES["quick"].legacy_parallel = 99  # type: ignore[misc]

        expected = {
            "quick": ((0, 0), (1, 1), False),
            "medium": ((4, 3), (4, 3), True),
            "deep": ((6, 5), (6, 5), True),
        }
        for effort, (legacy_lim, auto_lim, formal_flag) in expected.items():
            prof = harness_policy.EFFORT_PROFILES[effort]
            self.assertEqual(prof.limits(autonomous=False), legacy_lim)
            self.assertEqual(prof.limits(autonomous=True), auto_lim)
            self.assertEqual(prof.formal_rounds, formal_flag)
            self.assertEqual(v6_goal.effort_guidance_for(effort), prof.guidance)
            self.assertEqual(v6_goal.effort_targets_for(effort), dict(prof.targets))

            legacy_pol = v62_catalog._policy({"research_effort": effort})
            self.assertEqual((legacy_pol["max_parallel"], legacy_pol["max_rounds"]), legacy_lim)
            self.assertNotIn("round_policy", legacy_pol)

            auto_pol = v62_catalog._policy({"research_effort": effort, "harness_policy": harness_policy.VERSION})
            self.assertEqual((auto_pol["max_parallel"], auto_pol["max_rounds"]), auto_lim)
            if formal_flag:
                self.assertIn("round_policy", auto_pol)
            else:
                self.assertNotIn("round_policy", auto_pol)

        # Quick override still forbidden on legacy, allowed on autonomous
        with self.assertRaises(SchemaInvalid):
            v62_catalog._policy({"research_effort": "quick", "module_policy": {"max_rounds": 2}})
        auto_override = v62_catalog._policy({
            "research_effort": "quick",
            "harness_policy": harness_policy.VERSION,
            "module_policy": {"max_rounds": 2},
        })
        self.assertEqual(auto_override["max_rounds"], 2)
        self.assertTrue(auto_override["explicit_round_limit"])

    def test_06_discriminating_experiment_big_module_and_five_class_sample(self):
        """Verify Blueprint P3 right-side domain-neutral big module + all 5 P4 contribution classes end-to-end."""
        pkg_dir = config.HARNESS_ROOT / "plugins/installed/org.gx.discriminating-experiment/1.0.0"
        self.assertTrue((pkg_dir / "module_declaration.json").is_file())
        self.assertEqual(list(pkg_dir.rglob("*.pyc")), [])

        # Quick legacy rejects, medium & deep include discriminating_experiment alongside ad_hoc & investigation
        with self.assertRaises(SchemaInvalid):
            v62_catalog.for_start({"research_effort": "quick", "research_modules": ["discriminating_experiment@1"]})
        for effort in ("medium", "deep"):
            cat = v62_catalog.for_start({"research_effort": effort, "harness_policy": harness_policy.VERSION})
            mod_ids = {m["module_id"] for m in v62_catalog.module_choices(cat)}
            self.assertTrue({"discriminating_experiment", "investigation", "ad_hoc"}.issubset(mod_ids), (effort, mod_ids))

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "five_classes"
            grid_file = Path(tmp) / "grid.json"
            grid_file.write_text(json.dumps({
                "fixture_version": "1", "synthetic": True, "method_id": "fixture-grid",
                "method_version": "1", "candidates": [{"candidate_id": "c1", "x": 1.0}],
            }), encoding="utf-8")
            note_file = Path(tmp) / "obs_note.md"
            note_file.write_text("# Observation\nTwo competing mechanisms predict opposite residuals.\n", encoding="utf-8")

            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": [shipped.GRID],
                    "input_files": [
                        {"path": str(grid_file), "role": "grid"},
                        {"path": str(note_file), "role": "material"},
                    ],
                },
            ) as s:
                # Seed a saved recipe matching v6_recipes._card schema so all 5 classes appear live!
                with store.transaction(s.conn):
                    s.conn.execute(
                        "INSERT INTO v6_saved_recipes VALUES(?,?,?,?,?)",
                        (
                            "discriminating-check@1",
                            "b" * 64,
                            json.dumps({
                                "schema": "gx.research-recipe/2",
                                "reference": "discriminating-check@1",
                                "title": "Discriminating check workflow",
                                "id_alignment": "candidate_id",
                                "missing_values": "report_explicitly",
                                "units": "score",
                                "inputs": {"grid": {"role": "grid"}},
                                "steps": [{
                                    "slot": "baseline",
                                    "capability": shipped.GRID,
                                    "method_digest": shipped.pin(shipped.GRID),
                                    "outputs": ["scores.json"],
                                }],
                            }),
                            s.run_id,
                            "{}",
                        ),
                    )

                # Query all 5 blueprint categories via gx_query_catalog
                all_cat = s.call(s.lead, v62_native.QUERY, {"kind": "all", "limit": 40}, "q-all")
                counts_by_cat = all_cat["matched_by_plugin_category"]
                for cat_name in ("large_module", "small_module", "method_model", "workflow", "database"):
                    self.assertGreater(counts_by_cat[cat_name], 0, (cat_name, counts_by_cat))

                # 1. large_module: discriminating_experiment@1
                mod_detail = s.call(
                    s.lead, v62_native.QUERY,
                    {"kind": "module", "reference": "discriminating_experiment@1"}, "q-mod-de",
                )
                self.assertEqual(mod_detail["plugin_category"], "large_module")
                self.assertTrue(mod_detail["entry_action"]["callable"])
                self.assertEqual(mod_detail["entry_action"]["entry_tool"], "gx_open_module")

                # 2. method_model: installed model card
                model_list = s.call(
                    s.lead, v62_native.QUERY,
                    {"kind": "all", "plugin_category": "method_model", "limit": 5}, "q-models",
                )
                self.assertGreater(model_list["total"], 0)
                self.assertTrue(all(it["plugin_category"] == "method_model" for it in model_list["items"]))

                # 3. small_module: analytical method card (native subagent is NOT registered as a plugin!)
                sm_detail = s.call(
                    s.lead, v62_native.QUERY,
                    {"kind": "method", "reference": shipped.GRID}, "q-grid-sm",
                )
                self.assertEqual(sm_detail["plugin_category"], "small_module")
                self.assertEqual(sm_detail["entry_action"]["action"], "execute")

                # 4. workflow: saved recipe (not runnable on Turn 1 before tool handoff; runnable when bound!) + skill
                rec_unfrozen = s.call(
                    s.lead, v62_native.QUERY,
                    {"kind": "recipe", "reference": "discriminating-check@1"}, "q-recipe",
                )
                self.assertEqual(rec_unfrozen["plugin_category"], "workflow")
                self.assertFalse(rec_unfrozen["executable_workflow"])
                self.assertEqual(rec_unfrozen["entry_action"]["reason"], "tool_not_bound")
                self.assertNotIn("runnable_entry", rec_unfrozen)

                rec_bound = v62_catalog.query(
                    s.conn, s.run_id, s.brief(s.lead),
                    {"kind": "recipe", "reference": "discriminating-check@1"},
                    can_instantiate_recipe=True,
                    available_tools={v6_recipes.INSTANTIATE},
                )
                self.assertEqual(rec_bound["plugin_category"], "workflow")
                self.assertTrue(rec_bound["executable_workflow"])
                self.assertEqual(rec_bound["runnable_entry"], v6_recipes.INSTANTIATE)
                self.assertEqual(rec_bound["entry_action"]["action"], "preview_then_adopt")

                skill_detail = s.call(
                    s.lead, v62_native.QUERY,
                    {"kind": "skill", "reference": "gx2understand@1"}, "q-skill",
                )
                self.assertEqual(skill_detail["plugin_category"], "workflow")
                self.assertFalse(skill_detail["executable_workflow"])
                self.assertNotIn("runnable_entry", skill_detail)

                # 5. database: public archive + literature sources
                db_detail = s.call(
                    s.lead, v62_native.QUERY,
                    {"kind": "all", "plugin_category": "database", "query": "pcna-archive-search@1"}, "q-db",
                )
                self.assertGreater(db_detail["total"], 0)
                self.assertEqual(db_detail["items"][0]["plugin_category"], "database")

                # Open discriminating_experiment@1 end-to-end and deliver a discriminating report!
                opened = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "module_id": "discriminating_experiment",
                        "module_version": "1",
                        "question": "Distinguish hypothesis H1 (drift) vs H2 (propagation delay) with control evidence.",
                        "expected_output": "Competing predictions, control evidence, and remaining uncertainty.",
                        "input_refs": [s.materials[0], s.materials[1]],
                        "sub_budget": {"api_calls": 6, "worker_tasks": 4, "tokens": 20000},
                        "operation_key": "open-disc-exp",
                    },
                    "open-de-call",
                )
                worker = s.bind(opened["task_id"])
                w_brief = s.brief(worker)
                self.assertIn("gx_decide_revision", w_brief["allowed_tools"])
                self.assertIn("gx_submit_module_report", w_brief["allowed_tools"])
                self.assertIn("gx_read_source", w_brief["allowed_tools"])
                s.call(worker, "gx_read_source", {"source_ref": s.materials[1], "segment_id": "p1"}, "w-read")
                rep = s.call(
                    worker,
                    "gx_submit_module_report",
                    {
                        "operation_key": "de-report-1",
                        "status": "COMPLETE",
                        "findings": [{
                            "text": "H1 predicts synchronized shift across calibration pulse; H2 predicts fixed propagation offset; control pulse favors H2 with residual uncertainty.",
                            "source_refs": [s.materials[1]],
                        }],
                        "artifact_refs": [s.materials[1]],
                        "gaps": ["Holdout pulse at second temperature window not yet measured."],
                        "next_steps": ["Measure holdout pulse or retain explicit uncertainty."],
                    },
                    "w-report",
                )
                self.assertEqual(rep["status"], "COMPLETE")
                self.assertTrue(rep["report_ref"])

    def test_07_codex_01773_gx_decision_cold_resume_combined_probe(self):
        """Combined 0.177.3 pinned GX decision cold-resume probe (Codex R02 §4):
        real pinned codex-cli 0.177.3 + loopback Responses peer + real GX decision Roots/budget:
        1) binary matches codex_pin.VERSION (0.177.3),
        2) same-menu cold restart reuses the same thread, keeps declared GX tools in wire_catalog,
           delivers authorized callback, never re-dispatches settled work, settles cost once,
        3) menu-change after cold restart triggers handoff to a new thread with enriched wire_catalog,
           delivers newly authorized callback, keeps settled work intact, settles cost once.
        """
        from acceptance.native_probe import Probe, find_binary
        from acceptance.native_probe_peer import Peer, tool, wire_catalog

        binary = find_binary(None)
        version_out = subprocess.check_output([str(binary), "--version"], text=True).strip()
        self.assertIn(codex_pin.VERSION, version_out, f"Expected pinned {codex_pin.VERSION}, got {version_out}")

        class DecisionColdResumePeer(Peer):
            def __init__(self):
                super().__init__()
                self.observed_wire_tools: list[tuple[str, list[str]]] = []

            def record(self, body):
                row, n = super().record(body)
                _, exposed = wire_catalog(body)
                self.observed_wire_tools.append((row["scenario"], sorted(exposed)))
                return row, n

            def item(self, row, n):
                plan, ident = row["scenario"], row["id"]
                if plan == "turn1_ctx" and n == 1:
                    return tool("gx_task_context", {}, ident)
                if plan == "turn2_resume_ctx" and n == 1:
                    return tool("gx_task_context", {}, ident)
                if plan == "turn3_handoff_catalog" and n == 1:
                    return tool("gx_query_catalog", {"kind": "recipe"}, ident)
                return self.message(ident, f"Completed {plan}.")

        peer = DecisionColdResumePeer()
        server = threading.Thread(target=peer.serve_forever, daemon=True)
        server.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                grid_file = work / "grid.json"
                grid_file.write_text(json.dumps({
                    "fixture_version": "1", "synthetic": True, "method_id": "fixture-grid",
                    "method_version": "1", "candidates": [{"candidate_id": "c1", "x": 1.0}],
                }), encoding="utf-8")
                probe = Probe(work / "codex_probe", binary, peer)
                try:
                    with ResearchStudy(
                        work / "study",
                        spec_updates={
                            "research_effort": "medium",
                            "capabilities": [shipped.GRID],
                            "input_files": [{"path": str(grid_file), "role": "grid"}],
                        },
                    ) as s:
                        roots = s.roots
                        lead_row = roots._binding(s.lead.thread)
                        # Settle one real fixture-grid@1 job BEFORE cold resume so we can assert 0 re-dispatch!
                        d1 = s.call(
                            s.lead,
                            v6_native.DECIDE,
                            {
                                "decision": {
                                    "rationale": "Run initial fixture-grid measurement before cold restart.",
                                    "evidence_refs": [s.materials[0]],
                                    "ops": [{
                                        "op": "add_node",
                                        "node": "local:g1",
                                        "capability": shipped.GRID,
                                        "inputs": [{"role": "grid", "ref": s.materials[0]}],
                                        "parameters": {"operation": "direct"},
                                        "question": "Measure baseline grid.",
                                    }],
                                }
                            },
                            "pre-cold-add",
                        )
                        grid_node = d1["aliases"]["local:g1"]
                        settled = s.settle(grid_node)
                        self.assertEqual(settled["status"], "SUCCEEDED")
                        jobs_before = s.conn.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (s.run_id,)).fetchone()[0]
                        self.assertEqual(jobs_before, 1)

                        # Find the next open Run Lead decision task (after settling grid_node) and bind it
                        # directly to a REAL pinned Codex 0.177.3 App Server thread via production roots._claim/_bind!
                        t2_task_id = s.conn.execute(
                            "SELECT t.task_id FROM tasks t JOIN v6_decision_tasks d USING(task_id) "
                            "WHERE t.run_id=? AND d.scope='run' AND t.status IN ('PENDING','READY') "
                            "ORDER BY t.rowid DESC LIMIT 1",
                            (s.run_id,),
                        ).fetchone()[0]
                        row2 = roots._claim(t2_task_id)
                        t2_tools = roots._tools_for(row2)
                        t2_tool_names = sorted(t["name"] for t in t2_tools)
                        self.assertIn("gx_task_context", t2_tool_names)
                        self.assertIn(v6_recipes.SAVE, t2_tool_names)

                        # Start App Server PID #1 with real GX decision configuration (environments=[], read-only, dynamicTools=t2_tools)
                        probe.connect()
                        pid1 = probe.client.transport.process.pid

                        real_tid = probe.thread(
                            cwd=row2["cwd"],
                            environments=[],
                            dynamicTools=t2_tools,
                        )
                        roots._bind(row2, {"id": real_tid, "cwd": row2["cwd"], "source": "appServer"})

                        callbacks_seen = []

                        def _wire_callback(frame):
                            ans = roots._callback(frame)
                            callbacks_seen.append((probe.gen, frame.message["params"]["tool"], ans["success"]))
                            return ans

                        def _wire_notify(frame):
                            m = frame.message
                            if m.get("method") in ("turn/started", "turn/completed", "thread/tokenUsage/updated"):
                                roots._observe(frame)
                            probe.notification(frame)

                        probe.client.on_server_request = _wire_callback
                        probe.client.on_notification = _wire_notify

                        # Turn 1 on PID #1: execute authorized gx_task_context callback + record token usage once
                        peer.scenario("turn1_ctx")
                        req_text = row2["brief"]
                        t1_id = probe.start_turn(real_tid, req_text)
                        roots.active_turns[real_tid] = t1_id
                        probe.finish(real_tid, t1_id)
                        self.assertTrue(any(g == 1 and name == "gx_task_context" and ok for g, name, ok in callbacks_seen))
                        t1_tokens = sum(r["usage"]["total_tokens"] for r in peer.rows if r["scenario"] == "turn1_ctx")
                        self.assertGreater(t1_tokens, 0)

                        # Settle Turn 1 cost strictly once in GX budget ledger (and verify idempotent re-settle)
                        budget_ref = s.conn.execute("SELECT budget_ref FROM runs WHERE run_id=?", (s.run_id,)).fetchone()[0]
                        spent_before = dict(budgets.state(s.conn, budget_ref)["spent"])
                        with store.transaction(s.conn):
                            res1 = budgets.reserve(
                                s.conn, budget_ref=budget_ref, subject_kind="native_turn",
                                subject_id=f"{real_tid}:{t1_id}",
                                amounts={"tokens": t1_tokens, "api_calls": 1}, actor="cold-probe",
                            )
                            budgets.settle(
                                s.conn, res1["reservation_ref"],
                                actual={"tokens": t1_tokens, "api_calls": 1}, actor="cold-probe",
                            )
                            s.conn.execute(
                                "INSERT OR REPLACE INTO p0_root_turn_usage(thread_id,turn_id,terminal_status,measured_tokens,children_known,total_tokens) "
                                "VALUES(?,?,'completed',1,1,?)",
                                (real_tid, t1_id, t1_tokens),
                            )
                            s.conn.execute(
                                "UPDATE p0_root_terminals SET interrupt_ack_at='2026-12-15T00:00:00Z' WHERE thread_id=?",
                                (real_tid,),
                            )
                            s.conn.execute(
                                "UPDATE budget_reservations SET status='COMMITTED' "
                                "WHERE reservation_ref IN (SELECT reservation_ref FROM p0_root_deliveries WHERE thread_id=?)",
                                (real_tid,),
                            )
                            s.conn.execute("UPDATE leases SET released_at='2026-12-15T00:00:01Z' WHERE lease_id=?", (row2["lease_id"],))
                        roots.active_turns.pop(real_tid, None)
                        if roots.terminal_products is not None:
                            roots.terminal_products.due.clear()
                            roots.terminal_products.fresh.clear()
                        spent_after_t1 = budgets.state(s.conn, budget_ref)["spent"]
                        self.assertEqual(spent_after_t1.get("tokens", 0) - spent_before.get("tokens", 0), t1_tokens)

                        # ---- COLD RESTART: close PID #1, start fresh App Server PID #2 ----
                        probe.close()
                        probe.connect()
                        pid2 = probe.client.transport.process.pid
                        self.assertNotEqual(pid1, pid2)
                        probe.client.on_server_request = _wire_callback
                        probe.client.on_notification = _wire_notify

                        # Same-menu decision task after cold restart -> roots._rebind_for_lead MUST reuse real_tid!
                        # Create a genuine GX decision task via record_observation + advance (with real v6_decision_tasks row).
                        prev_drow = dict(s.conn.execute(
                            "SELECT * FROM v6_decision_tasks WHERE task_id=?", (t2_task_id,)
                        ).fetchone())
                        base_brief = v6_native.brief(roots._binding(real_tid))
                        lc = {
                            "scope": "run",
                            "resume_thread_id": real_tid,
                            "resume_pool_id": roots._pool_for_row(roots._binding(real_tid)),
                        }

                        def _make_decision_task(suffix, *, include_lc=True):
                            tid_val = f"gxt_7b_cold_{suffix}"
                            payload = {"brief": base_brief}
                            if include_lc:
                                payload["lead_continuation"] = dict(lc)
                            with store.transaction(s.conn):
                                s.conn.execute(
                                    "INSERT INTO tasks(task_id,run_id,kind,role,status,attempt,input_json,created_at,updated_at) "
                                    "VALUES(?,?,'decide_revision','planner','READY',1,?,'2026-12-15T00:00:02Z','2026-12-15T00:00:02Z')",
                                    (tid_val, s.run_id, json.dumps(payload)),
                                )
                                s.conn.execute(
                                    "INSERT INTO v6_decision_tasks(task_id,run_id,scope,context_ref,goal_version,"
                                    "base_json,visible_refs_json,event_key) VALUES(?,?,?,?,?,?,?,?)",
                                    (
                                        tid_val, s.run_id, "run", prev_drow["context_ref"],
                                        prev_drow["goal_version"], prev_drow["base_json"],
                                        prev_drow["visible_refs_json"], f"cold-probe-{suffix}",
                                    ),
                                )
                            return tid_val

                        task_same_id = _make_decision_task("same_menu")
                        rebound = roots._claim(task_same_id)
                        self.assertIsNotNone(rebound)
                        self.assertEqual(rebound["thread_id"], real_tid)

                        # Resume SAME thread on PID #2 and run Turn 2 invoking gx_task_context!
                        resumed = probe.rpc("thread/resume", {"threadId": real_tid, "excludeTurns": True})
                        self.assertEqual(resumed["thread"]["id"], real_tid)
                        peer.scenario("turn2_resume_ctx")
                        t2_id = probe.start_turn(real_tid, "Continue on resumed thread after cold restart.")
                        roots.active_turns[real_tid] = t2_id
                        probe.finish(real_tid, t2_id)
                        self.assertTrue(
                            any(g == 2 and name == "gx_task_context" and ok for g, name, ok in callbacks_seen),
                            f"Expected gx_task_context ok on gen=2, saw {callbacks_seen}",
                        )
                        # Verify wire_catalog on PID #2 still carries the GX menu!
                        t2_wire = [tools for sc, tools in peer.observed_wire_tools if sc == "turn2_resume_ctx"][0]
                        self.assertIn("gx_task_context", t2_wire)
                        self.assertIn(v6_recipes.SAVE, t2_wire)

                        t2_tokens = sum(r["usage"]["total_tokens"] for r in peer.rows if r["scenario"] == "turn2_resume_ctx")
                        with store.transaction(s.conn):
                            res2 = budgets.reserve(
                                s.conn, budget_ref=budget_ref, subject_kind="native_turn",
                                subject_id=f"{real_tid}:{t2_id}",
                                amounts={"tokens": t2_tokens, "api_calls": 1}, actor="cold-probe",
                            )
                            budgets.settle(
                                s.conn, res2["reservation_ref"],
                                actual={"tokens": t2_tokens, "api_calls": 1}, actor="cold-probe",
                            )
                            s.conn.execute(
                                "INSERT OR REPLACE INTO p0_root_turn_usage(thread_id,turn_id,terminal_status,measured_tokens,children_known,total_tokens) "
                                "VALUES(?,?,'completed',1,1,?)",
                                (real_tid, t2_id, t2_tokens),
                            )
                            s.conn.execute("UPDATE leases SET released_at='2026-12-15T00:00:03Z' WHERE lease_id=?", (rebound["lease_id"],))
                        roots.active_turns.pop(real_tid, None)

                        # ---- MENU CHANGE AFTER COLD RESTART: save recipe -> gx_instantiate_recipe enters menu! ----
                        with store.transaction(s.conn):
                            s.conn.execute(
                                "INSERT INTO v6_saved_recipes VALUES(?,?,?,?,?)",
                                ("cold-probe-recipe@1", "c" * 64, json.dumps({
                                    "schema": "gx.research-recipe/2",
                                    "reference": "cold-probe-recipe@1",
                                    "title": "Cold probe recipe",
                                    "id_alignment": "candidate_id",
                                    "missing_values": "report_explicitly",
                                    "units": "score",
                                    "inputs": {"grid": {"role": "grid"}},
                                    "steps": [{
                                        "slot": "baseline",
                                        "capability": shipped.GRID,
                                        "method_digest": shipped.pin(shipped.GRID),
                                        "outputs": ["scores.json"],
                                    }],
                                }), s.run_id, "{}"),
                            )
                        task_changed_id = _make_decision_task("menu_changed")
                        # Menu grew (gx_instantiate_recipe added) -> production roots._claim MUST hand off
                        # (allocate a brand-new unbound root_key instead of reusing real_tid)!
                        row_handoff = roots._claim(task_changed_id)
                        self.assertIsNone(row_handoff["thread_id"])
                        self.assertNotEqual(row_handoff["root_key"], rebound["root_key"])
                        t3_tools = roots._tools_for(row_handoff)
                        t3_tool_names = sorted(t["name"] for t in t3_tools)
                        self.assertIn(v6_recipes.INSTANTIATE, t3_tool_names)
                        handoff_tid = probe.thread(
                            cwd=row_handoff["cwd"],
                            environments=[],
                            dynamicTools=t3_tools,
                        )
                        self.assertNotEqual(handoff_tid, real_tid)
                        roots._bind(row_handoff, {"id": handoff_tid, "cwd": row_handoff["cwd"], "source": "appServer"})
                        peer.scenario("turn3_handoff_catalog")
                        t3_id = probe.start_turn(handoff_tid, "Inspect saved recipes on handoff thread.")
                        roots.active_turns[handoff_tid] = t3_id
                        probe.finish(handoff_tid, t3_id)
                        self.assertTrue(any(g == 2 and name == "gx_query_catalog" and ok for g, name, ok in callbacks_seen))
                        t3_wire = [tools for sc, tools in peer.observed_wire_tools if sc == "turn3_handoff_catalog"][0]
                        self.assertIn(v6_recipes.INSTANTIATE, t3_wire)
                        self.assertIn("gx_query_catalog", t3_wire)

                        t3_tokens = sum(r["usage"]["total_tokens"] for r in peer.rows if r["scenario"] == "turn3_handoff_catalog")
                        with store.transaction(s.conn):
                            res3 = budgets.reserve(
                                s.conn, budget_ref=budget_ref, subject_kind="native_turn",
                                subject_id=f"{handoff_tid}:{t3_id}",
                                amounts={"tokens": t3_tokens, "api_calls": 1}, actor="cold-probe",
                            )
                            budgets.settle(
                                s.conn, res3["reservation_ref"],
                                actual={"tokens": t3_tokens, "api_calls": 1}, actor="cold-probe",
                            )

                        # Original settled Job was NEVER re-dispatched, and total tokens settled strictly once per turn!
                        jobs_after = s.conn.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (s.run_id,)).fetchone()[0]
                        self.assertEqual(jobs_after, jobs_before)
                        spent_final = budgets.state(s.conn, budget_ref)["spent"]
                        self.assertEqual(spent_final.get("tokens", 0) - spent_before.get("tokens", 0), t1_tokens + t2_tokens + t3_tokens)
                        self.assertEqual(spent_final.get("api_calls", 0) - spent_before.get("api_calls", 0), 3)
                finally:
                    probe.close()
        finally:
            peer.shutdown()
            peer.server_close()
            server.join(timeout=5)

    def test_08_codex_r02_optional_archived_dep_hot_tamper_and_parent_symlink(self):
        """Codex R02 falsification lock:
        1) Active package with optional=True dependency on an archived-only module package MUST match
           no-index behavior identically (default modules, provider_closure, explicit grant refusal).
        2) Hot process after real gx_open_module: tampering module_declaration.json immediately fails
           both detail query and a second gx_open_module with VersionImmutable (no manual cache clear).
        3) Parent `plugins` dir swapped to symlink and restored back to physical dir (normal -> symlink
           -> restore) transitions cleanly for BOTH indexed and no-index paths without manual cache clear.
        """
        from gx_core.errors import SchemaInvalid, VersionImmutable
        from gx_core.p0 import v62_modules
        from gx_core.plugins import catalog as pkg_catalog, catalog_invariants, goal as goal_plugins

        # --- 1) Optional archived dependency parity (no-index vs build_index -> write_index) ---
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "harness"
            cfg = base / "config"
            install_root = base / "plugins" / "installed"
            cfg.mkdir(parents=True)
            install_root.mkdir(parents=True)
            shutil.copytree(
                config.HARNESS_ROOT / "plugins/installed/org.gx.discriminating-experiment/1.0.0",
                install_root / "org.gx.discriminating-experiment/1.0.0",
            )
            shutil.copytree(
                config.HARNESS_ROOT / "plugins/installed/org.gx.investigation/1.0.0",
                install_root / "org.gx.investigation/1.0.0",
            )
            shutil.copy2(config.CONFIG_DIR / "shipped.json", cfg / "shipped.json")
            (cfg / "version_routing.json").write_text(json.dumps({"families": {}}), encoding="utf-8")
            (cfg / "science_site_access.json").write_text(
                json.dumps({"schema": "gx.site_access/2", "default_collections": [], "extra_grants": {}, "deny": {}}),
                encoding="utf-8",
            )
            # Declare optional=True dependency from active A to archived B.
            a_man_p = install_root / "org.gx.discriminating-experiment/1.0.0/gx_plugin.json"
            a_man = json.loads(a_man_p.read_text(encoding="utf-8"))
            a_man["dependencies"] = [{"id": "org.gx.investigation", "version": "1.0.0", "optional": True}]
            a_man_p.write_text(json.dumps(a_man, indent=2), encoding="utf-8")

            sha_a = pkg_catalog.package_digest(install_root / "org.gx.discriminating-experiment/1.0.0")
            sha_b = pkg_catalog.package_digest(install_root / "org.gx.investigation/1.0.0")
            (cfg / "workflow_packages.json").write_text(
                json.dumps(
                    {
                        "plugins": [{"path": "org.gx.discriminating-experiment/1.0.0", "sha256": sha_a}],
                        "archived_plugins": [{"path": "org.gx.investigation/1.0.0", "sha256": sha_b}],
                        "research_method_collections": {},
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            # Symlink shipped manifests into temp harness so compute_invalidation_key / shipped work.
            (base / "adapters").symlink_to(config.HARNESS_ROOT / "adapters")
            (base / "capabilities").symlink_to(config.HARNESS_ROOT / "capabilities")

            spec_default = {"research_effort": "medium", "harness_policy": harness_policy.VERSION}
            spec_explicit_b = {
                "research_effort": "medium",
                "harness_policy": harness_policy.VERSION,
                "research_modules": ["investigation@1"],
            }
            with (
                patch.object(config, "HARNESS_ROOT", base),
                patch.object(config, "CONFIG_DIR", cfg),
            ):
                rep_no_idx = catalog_invariants.release_catalog_report(config_dir=cfg, install_root=install_root)
                self.assertTrue(rep_no_idx["ok"], rep_no_idx)
                self.assertEqual(rep_no_idx["checked"]["static_catalog_index"], "absent")
                start_no_idx = v62_catalog.for_start(spec_default)
                self.assertEqual([m["module_id"] for m in start_no_idx["modules"]], ["discriminating_experiment"])
                self.assertEqual(
                    [p["id"] for p in start_no_idx["modules"][0]["provider_closure"]],
                    ["org.gx.discriminating-experiment"],
                )
                with self.assertRaises(SchemaInvalid):
                    v62_catalog.for_start(spec_explicit_b)

                # Now build_index -> write_index and verify 100% identical authorization & closure!
                doc = static_catalog_index.build_index(base, cfg, install_root=install_root)
                static_catalog_index.write_index(doc, cfg)
                rep_idx = catalog_invariants.release_catalog_report(config_dir=cfg, install_root=install_root)
                self.assertTrue(rep_idx["ok"], rep_idx)
                self.assertEqual(rep_idx["checked"]["static_catalog_index"], "valid")
                start_idx = v62_catalog.for_start(spec_default)
                self.assertEqual(start_idx, start_no_idx)
                self.assertEqual([m["module_id"] for m in start_idx["modules"]], ["discriminating_experiment"])
                self.assertEqual(
                    [p["id"] for p in start_idx["modules"][0]["provider_closure"]],
                    ["org.gx.discriminating-experiment"],
                )
                with self.assertRaises(SchemaInvalid):
                    v62_catalog.for_start(spec_explicit_b)

        # --- 2) Hot process real gx_open_module -> in-place tamper -> detail & 2nd open both fail ---
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "harness"
            cfg = base / "config"
            install_root = base / "plugins" / "installed"
            shutil.copytree(config.CONFIG_DIR, cfg)
            static_catalog_index.index_path(cfg).unlink(missing_ok=True)
            install_root.mkdir(parents=True)
            shutil.copytree(
                config.HARNESS_ROOT / "plugins/installed/org.gx.discriminating-experiment/1.0.0",
                install_root / "org.gx.discriminating-experiment/1.0.0",
            )
            (cfg / "version_routing.json").write_text(json.dumps({"families": {}}), encoding="utf-8")
            (cfg / "science_site_access.json").write_text(
                json.dumps({"schema": "gx.site_access/2", "default_collections": [], "extra_grants": {}, "deny": {}}),
                encoding="utf-8",
            )
            sha_de = pkg_catalog.package_digest(install_root / "org.gx.discriminating-experiment/1.0.0")
            (cfg / "workflow_packages.json").write_text(
                json.dumps(
                    {
                        "plugins": [{"path": "org.gx.discriminating-experiment/1.0.0", "sha256": sha_de}],
                        "archived_plugins": [],
                        "research_method_collections": {},
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            (base / "adapters").symlink_to(config.HARNESS_ROOT / "adapters")
            (base / "capabilities").symlink_to(config.HARNESS_ROOT / "capabilities")

            work = Path(tmp) / "work"
            work.mkdir()
            note_file = Path(tmp) / "note.md"
            note_file.write_text("# Competing hypotheses\nH1 vs H2.\n", encoding="utf-8")
            with (
                patch.object(config, "HARNESS_ROOT", base),
                patch.object(config, "CONFIG_DIR", cfg),
            ):
                doc = static_catalog_index.build_index(base, cfg, install_root=install_root)
                static_catalog_index.write_index(doc, cfg)
                with ResearchStudy(
                    work,
                    spec_updates={
                        "research_effort": "medium",
                        "capabilities": [shipped.GRID],
                        "input_files": [{"path": str(note_file), "role": "material"}],
                    },
                ) as s:
                    # First official gx_open_module succeeds and mints task_id
                    opened1 = s.call(
                        s.lead,
                        "gx_open_module",
                        {
                            "module_id": "discriminating_experiment",
                            "module_version": "1",
                            "question": "Compare H1 vs H2",
                            "expected_output": "Competing predictions and control evidence.",
                            "input_refs": [s.materials[0]],
                            "sub_budget": {"api_calls": 4, "worker_tasks": 2, "tokens": 10000},
                            "operation_key": "open-de-1",
                        },
                        "call-open-de-1",
                    )
                    self.assertTrue(opened1.get("task_id"), opened1)

                    # Tamper module_declaration.json in place (trailing space) — ZERO manual cache clears!
                    decl_p = install_root / "org.gx.discriminating-experiment/1.0.0/module_declaration.json"
                    decl_p.write_text(decl_p.read_text(encoding="utf-8") + " ", encoding="utf-8")

                    self.assertIsNone(static_catalog_index.load_valid(base, cfg, install_root=install_root))
                    # Detail query fails with VersionImmutable (does NOT serve stale declaration!)
                    with self.assertRaises(VersionImmutable):
                        s.call(
                            s.lead,
                            v62_native.QUERY,
                            {"kind": "module", "reference": "discriminating_experiment@1"},
                            "call-detail-after-tamper",
                        )

                    # Second official gx_open_module with new question/op_key/call_id ALSO fails with VersionImmutable!
                    with self.assertRaises(VersionImmutable):
                        s.call(
                            s.lead,
                            "gx_open_module",
                            {
                                "module_id": "discriminating_experiment",
                                "module_version": "1",
                                "question": "Compare H3 vs H4 after tamper",
                                "expected_output": "Competing predictions and control evidence.",
                                "input_refs": [s.materials[0]],
                                "sub_budget": {"api_calls": 4, "worker_tasks": 2, "tokens": 10000},
                                "operation_key": "open-de-2",
                            },
                            "call-open-de-2",
                        )

        # --- 3) Parent `plugins` dir swapped to symlink & restored (normal -> symlink -> restore), ZERO cache clear ---
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "harness"
            cfg = base / "config"
            plugins_dir = base / "plugins"
            install_root = plugins_dir / "installed"
            cfg.mkdir(parents=True)
            install_root.mkdir(parents=True)
            shutil.copytree(
                config.HARNESS_ROOT / "plugins/installed/org.gx.pcna-archive/1.0.0",
                install_root / "org.gx.pcna-archive/1.0.0",
            )
            shutil.copytree(
                config.HARNESS_ROOT / "plugins/installed/org.gx.discriminating-experiment/1.0.0",
                install_root / "org.gx.discriminating-experiment/1.0.0",
            )
            (cfg / "shipped.json").write_text(
                json.dumps({"capabilities": {}, "standalone_goal_methods": []}), encoding="utf-8",
            )
            (cfg / "version_routing.json").write_text(json.dumps({"families": {}}), encoding="utf-8")
            (cfg / "science_site_access.json").write_text(
                json.dumps({"schema": "gx.site_access/2", "default_collections": [], "extra_grants": {}, "deny": {}}),
                encoding="utf-8",
            )
            wp = {
                "plugins": [
                    {
                        "path": "org.gx.pcna-archive/1.0.0",
                        "sha256": pkg_catalog.package_digest(install_root / "org.gx.pcna-archive/1.0.0"),
                    },
                    {
                        "path": "org.gx.discriminating-experiment/1.0.0",
                        "sha256": pkg_catalog.package_digest(install_root / "org.gx.discriminating-experiment/1.0.0"),
                    },
                ],
                "archived_plugins": [],
            }
            (cfg / "workflow_packages.json").write_text(json.dumps(wp, indent=2), encoding="utf-8")
            (base / "adapters").symlink_to(config.HARNESS_ROOT / "adapters")
            (base / "capabilities").symlink_to(config.HARNESS_ROOT / "capabilities")

            sibling_plugins = Path(tmp) / "plugins_moved"
            with (
                patch.object(config, "HARNESS_ROOT", base),
                patch.object(config, "CONFIG_DIR", cfg),
            ):
                # Mode A: with valid static index
                doc = static_catalog_index.build_index(base, cfg, install_root=install_root)
                static_catalog_index.write_index(doc, cfg)
                self.assertIsNotNone(static_catalog_index.load_valid(base, cfg, install_root=install_root))
                self.assertEqual(len(catalog_index._snapshot(include_archived=False).methods), 2)

                # Swap parent `plugins/` -> symlink to sibling_plugins (bytes unchanged, ZERO cache clears!)
                plugins_dir.rename(sibling_plugins)
                plugins_dir.symlink_to(sibling_plugins)
                try:
                    self.assertIsNone(static_catalog_index.load_valid(base, cfg, install_root=install_root))
                    self.assertEqual(len(catalog_index._snapshot(include_archived=False).methods), 0)
                finally:
                    plugins_dir.unlink()
                    sibling_plugins.rename(plugins_dir)

                # Restored physical `plugins/` -> recovers immediately with ZERO cache clears!
                self.assertIsNotNone(static_catalog_index.load_valid(base, cfg, install_root=install_root))
                self.assertEqual(len(catalog_index._snapshot(include_archived=False).methods), 2)

                # Mode B: without static index (pure live fallback), normal -> symlink -> restore, ZERO cache clears!
                static_catalog_index.index_path(cfg).unlink()
                self.assertEqual(len(catalog_index._snapshot(include_archived=False).methods), 2)
                plugins_dir.rename(sibling_plugins)
                plugins_dir.symlink_to(sibling_plugins)
                try:
                    self.assertEqual(len(catalog_index._snapshot(include_archived=False).methods), 0)
                finally:
                    plugins_dir.unlink()
                    sibling_plugins.rename(plugins_dir)
                self.assertEqual(len(catalog_index._snapshot(include_archived=False).methods), 2)


if __name__ == "__main__":
    unittest.main()
