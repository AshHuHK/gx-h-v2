"""Phase 14 Batch 2c (3C) tests: publish-time default-site reverse check & drop len(collections) ranking bias."""
from __future__ import annotations

import unittest

from gx_core.p0 import catalog_index
from gx_core.plugins import catalog_invariants


class Phase14Batch2cTests(unittest.TestCase):
    def test_release_catalog_report_classifies_default_visibility_and_enforces_explicit_promises(self):
        rep = catalog_invariants.release_catalog_report()
        self.assertTrue(rep["ok"], rep["problems"])
        vis = rep["checked"]["default_site_visibility"]
        self.assertGreater(vis["default_selectable_count"], 100)
        self.assertGreaterEqual(vis["auto_enforced_routed_heads_count"], 40)
        self.assertIsInstance(vis["site_restricted"], list)
        self.assertIsInstance(vis["explicit_only_not_in_release_collection"], list)

        # Promising all 4 Phase 13 default methods passes cleanly
        ok_rep = catalog_invariants.release_catalog_report(
            expected_default_methods=[
                "bindcraft2-binder-design@1",
                "macrocycle-chem-prepare@1",
                "cpmp-permeability-predict@1",
                "gnina-ligand-dock@1",
            ]
        )
        self.assertTrue(ok_rep["ok"], ok_rep["problems"])

        # Promising an explicit-only method (if any exist) or nonexistent method fails with exact classification
        if vis["explicit_only_not_in_release_collection"]:
            ex = vis["explicit_only_not_in_release_collection"][0]
            bad = catalog_invariants.release_catalog_report(expected_default_methods=[ex])
            self.assertFalse(bad["ok"])
            self.assertTrue(any("explicit_only" in p for p in bad["problems"]), bad["problems"])

        missing = catalog_invariants.release_catalog_report(expected_default_methods=["nonexistent-cap@99"])
        self.assertFalse(missing["ok"])
        self.assertTrue(any("not an active capability" in p for p in missing["problems"]), missing["problems"])

    def test_auto_publish_time_enforcement_catches_dropped_collection_without_explicit_list(self):
        """3C: real verify-catalog path (expected_default_methods=None) fails closed when a routed/labeled method is omitted."""
        import json
        import shutil
        import tempfile
        from pathlib import Path
        from gx_core import config

        tmp_cfg = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for fname in ("workflow_packages.json", "version_routing.json", "science_site_access.json"):
            shutil.copy2(config.CONFIG_DIR / fname, tmp_cfg / fname)

        # Sanity: unmodified copy passes with expected_default_methods=None
        clean = catalog_invariants.release_catalog_report(config_dir=tmp_cfg)
        self.assertTrue(clean["ok"], clean["problems"])

        # Drop bindcraft2-binder-design@1 from research_method_collections -> MUST fail closed automatically!
        wp_path = tmp_cfg / "workflow_packages.json"
        wp = json.loads(wp_path.read_text(encoding="utf-8"))
        for col_provs in (wp.get("research_method_collections") or {}).values():
            if isinstance(col_provs, dict):
                col_provs.pop("org.gx.model-bindcraft2@1.0.0", None)
        wp_path.write_text(json.dumps(wp, indent=2) + "\n", encoding="utf-8")

        broken = catalog_invariants.release_catalog_report(config_dir=tmp_cfg)
        self.assertFalse(broken["ok"])
        self.assertTrue(
            any("bindcraft2-binder-design@1" in p and "explicit_only" in p for p in broken["problems"]),
            broken["problems"],
        )

    def test_site_policy_deny_is_reported_as_fact_not_publish_veto_unless_explicitly_promised(self):
        """Architect R02 #3: legitimate science_site_access.json deny policy does NOT veto publish without explicit promise."""
        import json
        import shutil
        import tempfile
        from pathlib import Path
        from gx_core import config

        tmp_cfg = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for fname in ("workflow_packages.json", "version_routing.json", "science_site_access.json"):
            shutil.copy2(config.CONFIG_DIR / fname, tmp_cfg / fname)

        sa_path = tmp_cfg / "science_site_access.json"
        sa = json.loads(sa_path.read_text(encoding="utf-8"))
        sa.setdefault("deny", {})["public_sources"] = ["*"]
        sa["deny"]["cpu_analysis"] = ["*"]
        sa_path.write_text(json.dumps(sa, indent=2) + "\n", encoding="utf-8")

        # Without explicit expected_default_methods promise: ok=True and site_restricted records the fact!
        rep = catalog_invariants.release_catalog_report(config_dir=tmp_cfg)
        self.assertTrue(rep["ok"], rep["problems"])
        restricted = rep["checked"]["default_site_visibility"]["site_restricted"]
        self.assertTrue(len(restricted) > 0, "Expected public_sources capabilities to be reported in site_restricted")

        # With explicit expected_default_methods promise on a restricted capability: MUST fail closed!
        promised = catalog_invariants.release_catalog_report(
            config_dir=tmp_cfg, expected_default_methods=[restricted[0]]
        )
        self.assertFalse(promised["ok"])
        self.assertTrue(any("site_restricted" in p for p in promised["problems"]), promised["problems"])

    def test_collection_count_does_not_bias_tied_catalog_ranking(self):
        import tempfile
        from contextlib import closing
        from pathlib import Path
        from unittest import mock
        from gx_core.p0 import schema as p0_schema
        from gx_core.persistence import records, store

        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        conn = self.enterContext(closing(store.open_store(work / "gx.db")))
        p0_schema.install(conn)
        run_id = records.create_run(conn, objective="Rank check", project_ref="rank", actor="test")

        def make_row(ref, cols):
            return {
                "kind": "method",
                "reference": ref,
                "name": ref,
                "provider": f"org.test.{ref.split('@')[0]}@1.0.0",
                "provider_version": "1.0.0",
                "status": "selectable",
                "installation_status": "installed",
                "execution_granted": True,
                "collections": list(cols),
                "selection_weight": 50,
                "summary": "Dock ligand into binding site",
                "description": "Dock ligand into binding site",
                "aliases": [],
                "tags": ["docking"],
                "outputs": [],
                "input_roles": {},
                "_dependencies": None,
            }

        def run_query(rows):
            with mock.patch("gx_core.p0.v62_catalog._methods", return_value=[]), mock.patch(
                "gx_core.p0.catalog_index._method_rows", return_value=rows
            ), mock.patch(
                "gx_core.p0.catalog_index._module_instances_index", return_value={}
            ):
                res = catalog_index.query(
                    conn, run_id,
                    {"scope": "run", "goal_version": 1, "materials": []},
                    {"kind": "method", "query": "docking", "limit": 5},
                    {"inputs": {}},
                )
                return [item["reference"] for item in res["items"]]

        refs_a = run_query([
            make_row("alpha-dock@1", ["docking", "extra_a", "extra_b", "extra_c"]),
            make_row("beta-dock@1", ["docking"]),
        ])
        refs_b = run_query([
            make_row("alpha-dock@1", ["docking"]),
            make_row("beta-dock@1", ["docking", "extra_a", "extra_b", "extra_c"]),
        ])
        self.assertEqual(len(refs_a), 2)
        self.assertEqual(refs_a, refs_b)


if __name__ == "__main__":
    unittest.main()
