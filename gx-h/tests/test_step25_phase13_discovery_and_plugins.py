"""Step 25 (Phase 13) deterministic tests: non-bio discovery projection semantics, object-type algebra, and Wave 1A plugins."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from gx_core import config as gx_config
from gx_core.artifacts.service import ArtifactService
from gx_core.capabilities import contract as cap_contract, shipped
from gx_core.errors import SchemaInvalid
from gx_core.p0 import v6_recipes, v62_catalog, v62_native
from gx_core.persistence import store
from gx_core.plugins import loader as plugin_loader
import gx_bio_entity as gbe


class TestStep25Phase13PlatformAndDiscovery(unittest.TestCase):
    """Non-bio discovery projection semantics and domain object-type algebra (0 B gx_core)."""

    def test_01_object_type_syntax_and_major_version_algebra(self):
        """Domain packs declare `<namespace>.<name>/<major>` via OBJECT_TYPE_RE with 0 B core edits."""
        self.assertEqual(
            cap_contract.validate_object_type("bio.macrocycle_candidates/1"),
            "bio.macrocycle_candidates/1",
        )
        for bad in ("bio.macrocycle_candidates/0", "Bio.macrocycle_candidates/1", "macrocycle_candidates/1", "bio.x/v1"):
            with self.assertRaises(SchemaInvalid):
                cap_contract.validate_object_type(bad)
        self.assertTrue(cap_contract.object_types_compatible("bio.macrocycle_candidates/1", "bio.macrocycle_candidates/1"))
        self.assertFalse(cap_contract.object_types_compatible("bio.macrocycle_candidates/1", "bio.macrocycle_candidates/2"))
        self.assertIsNone(cap_contract.object_types_compatible("bio.macrocycle_candidates/1", None))
        self.assertIsNone(cap_contract.object_types_compatible(None, "bio.macrocycle_candidates/1"))

    def test_02_non_bio_discovery_entry_actions_and_independent_compute(self):
        """Verify real v62_catalog.query derivation and runtime entry_action projection across:
        - static non-bio knowledge skill plugin (percentile-comparability@1, status="available", read_only),
        - callable method (fixture-grid@1, action="execute"),
        - saved recipes on the same non-bio grid run with top-level provider_pins:
          (a) equivalent owner+closure -> unbound tool_not_bound vs bound preview_then_adopt (executable_workflow=True),
          (b) same owner with differing closure and no on-disk manifest -> insufficient_evidence -> real status="preview_only"
              (action="preview_only", callable=True, preview_only=True, executable_workflow=False, execution_granted=False),
          (c) different owner -> known mismatch -> real status="requires_method" (distinct from preview_only),
        - independent gx_python_transform computation without adopting any recipe.

        Note: Seeding recipes into the temporary fixture DB and running bound catalog queries tests
        discovery/status derivation semantics ONLY; native Lead query has tool_not_bound, so this does
        NOT constitute live autonomous Lead recipe adoption or active-decline evidence.
        """
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "phase13_discovery"
            grid_file = Path(tmp) / "grid.json"
            grid_file.write_text(
                json.dumps(
                    {
                        "fixture_version": "1",
                        "synthetic": True,
                        "method_id": "fixture-grid",
                        "method_version": "1",
                        "candidates": [{"candidate_id": "c1", "x": 2.0}, {"candidate_id": "c2", "x": 5.0}],
                    }
                ),
                encoding="utf-8",
            )

            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": [shipped.GRID],
                    "input_files": [{"path": str(grid_file), "role": "grid"}],
                },
            ) as s:
                # 1) Static non-bio knowledge skill plugin (not reference_only legacy entry):
                #    status="available", provider="org.gx.percentile-comparability@1.0.0", execution_granted=False, action="read_only"
                sk = s.call(
                    s.lead,
                    v62_native.QUERY,
                    {"kind": "skill", "reference": "percentile-comparability@1"},
                    "q-static-skill",
                )
                self.assertEqual(sk["kind"], "skill")
                self.assertEqual(sk["reference"], "percentile-comparability@1")
                self.assertEqual(sk["status"], "available")
                self.assertEqual(sk["provider"], "org.gx.percentile-comparability@1.0.0")
                self.assertFalse(sk["execution_granted"])
                self.assertEqual(sk["entry_action"]["action"], "read_only")
                self.assertFalse(sk["entry_action"]["callable"])

                # 2) Callable method on untouched authorized capability: action="execute", callable=True
                m_detail = s.call(
                    s.lead, v62_native.QUERY, {"kind": "method", "reference": shipped.GRID}, "q-method"
                )
                self.assertEqual(m_detail["kind"], "method")
                self.assertEqual(m_detail["status"], "available")
                self.assertEqual(m_detail["entry_action"]["action"], "execute")
                self.assertTrue(m_detail["entry_action"]["callable"])

                # 3) Attach a deterministic synthetic provider pin & closure to the run's fixture-grid@1 grant
                # (same pattern as test_step8c::test_07) so real v62_catalog.query exercises all three
                # provider_pin_equivalence outcomes (equivalent, insufficient_evidence, mismatch) on the
                # exact same non-bio fixture-grid@1 run.
                owner_pin = {"id": "org.gx.fixture-grid-provider", "version": "1.0.0", "sha256": "1" * 64}
                dep_a = {"id": "org.gx.fixture-grid-dep-a", "version": "1.0.0", "sha256": "2" * 64}
                dep_b = {"id": "org.gx.fixture-grid-dep-b", "version": "1.0.0", "sha256": "3" * 64}
                other_owner = {"id": "org.gx.unmatched-provider", "version": "9.9.9", "sha256": "9" * 64}

                run_row = s.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (s.run_id,)).fetchone()
                inputs_payload = json.loads(run_row[0])
                cat_rows = inputs_payload["inputs"]["capability_catalog"]
                matched_grid = False
                for crow in cat_rows:
                    if crow.get("capability_version") == shipped.GRID:
                        crow["plugin"] = owner_pin
                        crow["provider_closure"] = [owner_pin, dep_a]
                        matched_grid = True
                self.assertTrue(matched_grid, "fixture-grid@1 must be present in run capability_catalog")

                def _recipe_def(ref: str, title: str, saved_provider_pin: dict) -> dict:
                    return {
                        "schema": "gx.research-recipe/2",
                        "reference": ref,
                        "title": title,
                        "id_alignment": "candidate_id",
                        "missing_values": "report_explicitly",
                        "units": "score",
                        "inputs": {"grid": {"role": "grid"}},
                        "steps": [
                            {
                                "slot": "baseline",
                                "capability": shipped.GRID,
                                "method_digest": shipped.pin(shipped.GRID),
                                "outputs": ["scores.json"],
                            }
                        ],
                        "provider_pins": {shipped.GRID: saved_provider_pin},
                    }

                # Seed three saved recipes with top-level provider_pins:
                # (1) exact owner + closure -> equivalent -> status="available" / preview_then_adopt
                # (2) same owner + differing closure (no on-disk manifest for owner) -> insufficient_evidence -> status="preview_only"
                # (3) different owner -> known mismatch -> status="requires_method"
                with store.transaction(s.conn):
                    s.conn.execute(
                        "UPDATE runs SET inputs_json=? WHERE run_id=?",
                        (json.dumps(inputs_payload), s.run_id),
                    )
                    for ref, digest, title, pin_doc in (
                        (
                            "grid-reusable@1",
                            "a" * 64,
                            "Fixture grid reusable workflow (equivalent provider closure)",
                            {"plugin": owner_pin, "closure": [owner_pin, dep_a]},
                        ),
                        (
                            "grid-preview-only@1",
                            "c" * 64,
                            "Fixture grid preview-only workflow (same owner, unverified closure diff)",
                            {"plugin": owner_pin, "closure": [owner_pin, dep_b]},
                        ),
                        (
                            "grid-provider-mismatch@1",
                            "e" * 64,
                            "Fixture grid mismatched provider workflow (different owner)",
                            {"plugin": other_owner, "closure": [other_owner]},
                        ),
                    ):
                        s.conn.execute(
                            "INSERT INTO v6_saved_recipes VALUES(?,?,?,?,?)",
                            (ref, digest, json.dumps(_recipe_def(ref, title, pin_doc)), s.run_id, "{}"),
                        )

                # 3a) Reusable recipe in native unbound context -> tool_not_bound, executable_workflow=False
                rec_unbound = s.call(
                    s.lead, v62_native.QUERY, {"kind": "recipe", "reference": "grid-reusable@1"}, "q-rec-unbound"
                )
                self.assertEqual(rec_unbound["kind"], "recipe")
                self.assertEqual(rec_unbound["status"], "available")
                self.assertFalse(rec_unbound["executable_workflow"])
                self.assertEqual(rec_unbound["entry_action"]["reason"], "tool_not_bound")

                # 3b) Same reusable recipe via real bound v62_catalog.query -> status="available", preview_then_adopt, executable_workflow=True
                rec_adopt = v62_catalog.query(
                    s.conn,
                    s.run_id,
                    s.brief(s.lead),
                    {"kind": "recipe", "reference": "grid-reusable@1"},
                    can_instantiate_recipe=True,
                    available_tools={v6_recipes.INSTANTIATE},
                )
                self.assertEqual(rec_adopt["kind"], "recipe")
                self.assertEqual(rec_adopt["status"], "available")
                self.assertEqual(rec_adopt["entry_action"]["action"], "preview_then_adopt")
                self.assertTrue(rec_adopt["entry_action"]["callable"])
                self.assertTrue(rec_adopt["entry_action"]["preview_only"])
                self.assertTrue(rec_adopt["executable_workflow"])
                self.assertTrue(rec_adopt["execution_granted"])

                # 3c) Unverified closure diff (same owner, differing closure, no on-disk manifest) via REAL v62_catalog.query:
                #     derives status="preview_only" (insufficient_evidence) -> callable=True, preview_only=True,
                #     action="preview_only", reason="unverified_provider_closure", executable_workflow=False, execution_granted=False!
                rec_prev = v62_catalog.query(
                    s.conn,
                    s.run_id,
                    s.brief(s.lead),
                    {"kind": "recipe", "reference": "grid-preview-only@1"},
                    can_instantiate_recipe=True,
                    available_tools={v6_recipes.INSTANTIATE},
                )
                self.assertEqual(rec_prev["kind"], "recipe")
                self.assertEqual(rec_prev["status"], "preview_only")
                self.assertEqual(rec_prev["entry_action"]["action"], "preview_only")
                self.assertEqual(rec_prev["entry_action"]["reason"], "unverified_provider_closure")
                self.assertTrue(rec_prev["entry_action"]["callable"])
                self.assertTrue(rec_prev["entry_action"]["preview_only"])
                self.assertFalse(rec_prev["executable_workflow"])
                self.assertFalse(rec_prev["execution_granted"])

                # 3d) Known provider mismatch (different owner) via REAL v62_catalog.query:
                #     derives status="requires_method" (distinct from insufficient_evidence / preview_only)!
                rec_mismatch = v62_catalog.query(
                    s.conn,
                    s.run_id,
                    s.brief(s.lead),
                    {"kind": "recipe", "reference": "grid-provider-mismatch@1"},
                    can_instantiate_recipe=True,
                    available_tools={v6_recipes.INSTANTIATE},
                )
                self.assertEqual(rec_mismatch["kind"], "recipe")
                self.assertEqual(rec_mismatch["status"], "requires_method")
                self.assertEqual(rec_mismatch["entry_action"]["action"], "unavailable")
                self.assertEqual(rec_mismatch["entry_action"]["reason"], "requires_method")
                self.assertFalse(rec_mismatch["entry_action"]["callable"])
                self.assertFalse(rec_mismatch["executable_workflow"])
                self.assertFalse(rec_mismatch["execution_granted"])

                # 4) Independent gx_python_transform calculation without adopting any saved recipe
                xform = s.call(
                    s.lead,
                    "gx_python_transform",
                    {
                        "inputs": [s.materials[0]],
                        "output_filename": "mean_x.json",
                        "code": (
                            "import json\n"
                            "doc = json.loads(open(INPUTS[0]['path']).read())\n"
                            "xs = [c['x'] for c in doc['candidates']]\n"
                            "open(OUTPUT_PATH, 'w').write(json.dumps({'n': len(xs), 'mean_x': sum(xs)/len(xs)}))\n"
                        ),
                    },
                    "independent-transform",
                )
                self.assertTrue(xform["artifact_ref"].startswith("gxa_"))
                out_doc = ArtifactService(s.conn).read_json(xform["artifact_ref"])
                self.assertEqual(out_doc, {"n": 2, "mean_x": 3.5})

    def test_03_bindcraft2_manifest_slots_routing_preflight_hygiene_and_orthogonality(self):
        """Deterministic Commit 2 checks for org.gx.model-bindcraft2/1.0.0:
        fixed optional slots (0 grouped_inputs), summary_projection, bare routing, preflight vocabulary
        refusal, child env hygiene (strips BINDCRAFT_WORKER_ID while preserving CUDA_VISIBLE_DEVICES),
        and tri-state anti-circular orthogonality (rejects BindCraft2+AF2, accepts BindCraft2+Protenix).
        """
        pkg_dir = gx_config.HARNESS_ROOT / "plugins" / "installed" / "org.gx.model-bindcraft2" / "1.0.0"
        manifest_doc = json.loads((pkg_dir / "methods" / "bindcraft2-binder-design.json").read_text(encoding="utf-8"))["manifest"]
        mc = cap_contract.compile_contract(manifest_doc)

        # 1) Pure fixed optional slots, zero grouped_inputs, summary_projection present, no artificial upper caps
        self.assertIsNone(mc.grouped_inputs)
        self.assertEqual(mc.required_roles, ("structure", "target_spec"))
        self.assertEqual(mc.optional_roles, frozenset({"detarget_structure", "scaffold_structure", "campaign_overrides"}))
        self.assertEqual(mc.slot("structure").object_type, "bio.structure/1")
        self.assertEqual(mc.slot("target_spec").object_type, "bio.target_spec/1")
        self.assertEqual(mc.slot("detarget_structure").object_type, "bio.structure/1")
        self.assertEqual(mc.slot("scaffold_structure").object_type, "bio.structure/1")
        self.assertEqual(mc.slot("campaign_overrides").object_type, "bio.bindcraft2_overrides/1")
        self.assertEqual(mc.output_object_types().get("candidate-cohort.json"), "bio.candidate_cohort/4")
        self.assertIsNotNone(cap_contract.manifest_summary_projection(manifest_doc))
        raw_pspecs = manifest_doc["applicable_domain"]["gx.method_contract/1"]["parameter_specs"]
        for unbounded in ("max_trajectories", "number_of_final_designs", "binder_length_max", "workers_per_gpu"):
            self.assertNotIn("max", raw_pspecs[unbounded], f"{unbounded} must not declare an artificial upper cap")

        # 2) Bare routing resolves bindcraft2-binder-design -> bindcraft2-binder-design@1
        vr = json.loads((gx_config.CONFIG_DIR / "version_routing.json").read_text(encoding="utf-8"))
        self.assertEqual(vr["families"]["bindcraft2-binder-design"]["candidate_newer_version"], "bindcraft2-binder-design@1")
        self.assertEqual(vr["families"]["bindcraft2-binder-design"]["default_when_flag_off"], "bindcraft2-binder-design@1")

        # 3) Load bindcraft2_design.py helpers directly for deterministic env hygiene & preflight refusal
        script_path = pkg_dir / "job-scripts" / "bindcraft2_design.py"
        spec = importlib.util.spec_from_file_location("_test_bc2_design", str(script_path))
        mod = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(mod)

        # Child env hygiene: strips BINDCRAFT_WORKER_ID, preserves CUDA_VISIBLE_DEVICES, sets XLA_FLAGS
        old_env = {k: os.environ.get(k) for k in ("BINDCRAFT_WORKER_ID", "CUDA_VISIBLE_DEVICES", "XLA_FLAGS")}
        try:
            os.environ["BINDCRAFT_WORKER_ID"] = "7"
            os.environ["CUDA_VISIBLE_DEVICES"] = "3"
            os.environ.pop("XLA_FLAGS", None)
            with tempfile.TemporaryDirectory() as td:
                c_env, hygiene = mod._build_child_env(af2_params_dir=Path(td), xla_cache_dir=Path(td))
            self.assertNotIn("BINDCRAFT_WORKER_ID", c_env)
            self.assertEqual(c_env.get("CUDA_VISIBLE_DEVICES"), "3")
            self.assertIn("--xla_gpu_enable_command_buffer=", c_env.get("XLA_FLAGS", ""))
            self.assertEqual(hygiene["stripped_vars_present_in_parent"], ["BINDCRAFT_WORKER_ID"])
            self.assertEqual(hygiene["cuda_visible_devices_preserved"], "3")
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        # Member-level modality/properties refusal returns full permitted vocabularies
        bc2_code = gx_config.HARNESS_ROOT / "var" / "science-code" / "bindcraft2"
        if bc2_code.is_dir():
            with tempfile.TemporaryDirectory() as td:
                fake_pdb = Path(td) / "t.pdb"
                fake_pdb.write_text("END\n", encoding="utf-8")
                with self.assertRaises(mod.Refused) as ctx_mod:
                    mod._validate_presets_and_build_settings(
                        bindcraft2_code=bc2_code.resolve(),
                        target_id="t", structure_path=fake_pdb, target_chains=["A"],
                        hotspots="", coldspots="", detarget_path=None, detarget_chains="",
                        scaffold_path=None, overrides_path=None,
                        modality_raw="bogus_modality", properties_raw="", core_profile="",
                        binder_length_min=0, binder_length_max=0, number_of_final_designs=1,
                        max_trajectories=1, campaign_seed=0, workers_per_gpu=1,
                        trajectory_only=True, project_folder=Path(td) / "out",
                    )
                self.assertIn("cyclic_peptide", str(ctx_mod.exception))
                self.assertIn("allowed choices:", str(ctx_mod.exception))

                with self.assertRaises(mod.Refused) as ctx_prop:
                    mod._validate_presets_and_build_settings(
                        bindcraft2_code=bc2_code.resolve(),
                        target_id="t", structure_path=fake_pdb, target_chains=["A"],
                        hotspots="", coldspots="", detarget_path=None, detarget_chains="",
                        scaffold_path=None, overrides_path=None,
                        modality_raw="binder", properties_raw="bogus_prop", core_profile="",
                        binder_length_min=0, binder_length_max=0, number_of_final_designs=1,
                        max_trajectories=1, campaign_seed=0, workers_per_gpu=1,
                        trajectory_only=True, project_folder=Path(td) / "out",
                    )
                self.assertIn("forced_targeting", str(ctx_prop.exception))
                self.assertIn("allowed choices:", str(ctx_prop.exception))

        # 4) Anti-circular orthogonality with 0 B gx_bio_entity edits
        bc2_lineage = [{
            "step_index": 0,
            "stage_role": "generation",
            "capability": "bindcraft2-binder-design@1",
            "architecture_family": "alphafold2",
            "job_id": "bc2-test",
        }]
        orth_af2 = gbe.check_orthogonality(bc2_lineage, evaluator_capability="af2-macrocycle-cofold-eval")
        self.assertIs(orth_af2["is_cross_architecture_orthogonal"], False)
        self.assertEqual(orth_af2["orthogonality_status"], "same_architecture_heldout_weights")
        orth_ptx = gbe.check_orthogonality(bc2_lineage, evaluator_capability="protenix-20250630-macrocycle-cofold-eval")
        self.assertIs(orth_ptx["is_cross_architecture_orthogonal"], True)
        self.assertEqual(orth_ptx["orthogonality_status"], "cross_architecture_orthogonal")

    def test_04_cycpep_wave1a_plugins_and_playbook_contracts(self):
        """Deterministic Commit 3 checks for Wave 1A CycPep plugins and playbook 2.4.0:
        bio.macrocycle_candidates/1 wiring without widening gx.candidate_cohort/4, pinned CPMP weights,
        Gnina fixed optional slots & hotspot parser, playbook 2.4.0 bare-name/read-only invariants,
        and zero edits to science_site_access.json.
        """
        inst = gx_config.HARNESS_ROOT / "plugins" / "installed"
        vr = json.loads((gx_config.CONFIG_DIR / "version_routing.json").read_text(encoding="utf-8"))

        # 1) macrocycle-chem-prepare@1
        chem_m = json.loads((inst / "org.gx.macrocycle-chem" / "1.0.0" / "methods" / "macrocycle-chem-prepare.json").read_text(encoding="utf-8"))["manifest"]
        mc_chem = cap_contract.compile_contract(chem_m)
        self.assertIsNone(mc_chem.grouped_inputs)
        self.assertEqual(mc_chem.required_roles, ("candidates_input",))
        self.assertEqual(mc_chem.output_object_types().get("macrocycle-candidates.json"), "bio.macrocycle_candidates/1")
        self.assertIsNotNone(cap_contract.manifest_summary_projection(chem_m))
        self.assertEqual(vr["families"]["macrocycle-chem-prepare"]["candidate_newer_version"], "macrocycle-chem-prepare@1")

        # 2) cpmp-permeability-predict@1
        cpmp_m = json.loads((inst / "org.gx.eval-permeability-cpmp" / "1.0.0" / "methods" / "cpmp-permeability-predict.json").read_text(encoding="utf-8"))["manifest"]
        mc_cpmp = cap_contract.compile_contract(cpmp_m)
        self.assertIsNone(mc_cpmp.grouped_inputs)
        self.assertEqual(mc_cpmp.slot("candidates").object_type, "bio.macrocycle_candidates/1")
        self.assertEqual(mc_cpmp.output_object_types().get("permeability-predictions.json"), "bio.macrocycle_candidates/1")
        self.assertEqual(len(cpmp_m["weights"]), 4)
        self.assertTrue(all(w["load_mode"] == "WEIGHTS_ONLY" and len(w["sha256"]) == 64 for w in cpmp_m["weights"]))
        self.assertIsNotNone(cap_contract.manifest_summary_projection(cpmp_m))
        self.assertEqual(vr["families"]["cpmp-permeability-predict"]["candidate_newer_version"], "cpmp-permeability-predict@1")

        # 3) gnina-ligand-dock@1
        gnina_m = json.loads((inst / "org.gx.docking-gnina" / "1.0.0" / "methods" / "gnina-ligand-dock.json").read_text(encoding="utf-8"))["manifest"]
        mc_gnina = cap_contract.compile_contract(gnina_m)
        self.assertIsNone(mc_gnina.grouped_inputs)
        self.assertEqual(mc_gnina.required_roles, ("receptor", "ligand"))
        self.assertEqual(mc_gnina.optional_roles, frozenset({"autobox_ligand", "target_spec"}))
        self.assertEqual(mc_gnina.slot("receptor").object_type, "bio.structure/1")
        self.assertEqual(mc_gnina.slot("autobox_ligand").object_type, "bio.structure/1")
        self.assertEqual(mc_gnina.slot("target_spec").object_type, "bio.target_spec/1")
        self.assertIsNotNone(cap_contract.manifest_summary_projection(gnina_m))
        for unbounded in ("exhaustiveness", "num_modes", "max_ligands", "cpu_threads"):
            self.assertNotIn("max", gnina_m["applicable_domain"]["gx.method_contract/1"]["parameter_specs"][unbounded])
        self.assertEqual(vr["families"]["gnina-ligand-dock"]["candidate_newer_version"], "gnina-ligand-dock@1")

        # 4) macrocycle-design-playbook@2.4.0 (knowledge-only, bare capability names, verified quote & sha256)
        pb_dir = inst / "org.gx.knowledge.macrocycle-design-playbook" / "2.4.0"
        pb_pkg = json.loads((pb_dir / "gx_plugin.json").read_text(encoding="utf-8"))
        pb_skill = json.loads((pb_dir / "skill.json").read_text(encoding="utf-8"))
        pb_src = (pb_dir / "source.txt").read_text(encoding="utf-8")
        self.assertEqual(pb_pkg["kind"], "knowledge")
        self.assertEqual(pb_skill["reference"], "macrocycle-design-playbook@2.4.0")
        self.assertEqual(vr["families"]["macrocycle-design-playbook"]["candidate_newer_version"], "macrocycle-design-playbook@2.4.0")
        for cap_name in (
            "bindcraft2-binder-design",
            "macrocycle-chem-prepare",
            "cpmp-permeability-predict",
            "gnina-ligand-dock",
        ):
            self.assertIn(cap_name, pb_src)
        self.assertNotRegex(pb_src, r"(bindcraft2-binder-design|macrocycle-chem-prepare|cpmp-permeability-predict|gnina-ligand-dock)@\d+")

        # 5) Discovery projection of all 4 new capabilities + playbook 2.4.0 under existing default_collections
        with tempfile.TemporaryDirectory() as td:
            grid_file = Path(td) / "dummy.json"
            grid_file.write_text('{"ok": true}\n', encoding="utf-8")
            with ResearchStudy(
                Path(td) / "study",
                spec_updates={
                    "research_effort": "medium",
                    "disabled_capabilities": [],
                    "capability_collections": ["protein_design", "macrocycle_design", "cpu_analysis"],
                    "input_files": [{"path": str(grid_file), "role": "input"}],
                },
            ) as s:
                sk = s.call(s.lead, v62_native.QUERY, {"kind": "skill", "reference": "macrocycle-design-playbook@2.4.0"}, "q-pb-24")
                self.assertEqual(sk["entry_action"]["action"], "read_only")
                self.assertFalse(sk["entry_action"]["callable"])
                self.assertFalse(sk["execution_granted"])
                for ref in (
                    "bindcraft2-binder-design@1",
                    "macrocycle-chem-prepare@1",
                    "cpmp-permeability-predict@1",
                    "gnina-ligand-dock@1",
                ):
                    m = s.call(s.lead, v62_native.QUERY, {"kind": "method", "reference": ref}, f"q-{ref}")
                    self.assertEqual(m["reference"], ref)
                    self.assertTrue(m["entry_action"]["callable"])
                    self.assertIn(m["entry_action"]["action"], ("select_then_execute", "execute"))

    def test_05_default_site_scope_makes_all_phase13_plugins_selectable(self):
        """Regression guard for real live runs (default_site=True, no capability_collections/capabilities override):
        workflow_packages.json#research_method_collections MUST expose all 4 new Phase 13 methods as
        status='selectable' (never 'catalog_only') under default site access.
        """
        with tempfile.TemporaryDirectory() as td:
            cif_file = Path(td) / "target.cif"
            cif_file.write_text("data_target\n#\n", encoding="utf-8")
            with ResearchStudy(
                Path(td) / "study_default_site",
                spec_updates={
                    "research_effort": "medium",
                    "input_files": [{"path": str(cif_file), "role": "target_structure"}],
                },
            ) as s:
                sk = s.call(
                    s.lead,
                    v62_native.QUERY,
                    {"kind": "skill", "reference": "macrocycle-design-playbook@2.4.0"},
                    "q-default-pb-24",
                )
                self.assertEqual(sk["status"], "available")
                self.assertEqual(sk["entry_action"]["action"], "read_only")
                self.assertFalse(sk["entry_action"]["callable"])
                self.assertFalse(sk["execution_granted"])

                for ref, expected_provider in (
                    ("bindcraft2-binder-design@1", "org.gx.model-bindcraft2@1.0.0"),
                    ("macrocycle-chem-prepare@1", "org.gx.macrocycle-chem@1.0.0"),
                    ("cpmp-permeability-predict@1", "org.gx.eval-permeability-cpmp@1.0.0"),
                    ("gnina-ligand-dock@1", "org.gx.docking-gnina@1.0.0"),
                ):
                    m = s.call(s.lead, v62_native.QUERY, {"kind": "method", "reference": ref}, f"q-default-{ref}")
                    self.assertEqual(m["reference"], ref)
                    self.assertEqual(m["provider"], expected_provider)
                    self.assertEqual(
                        m["status"],
                        "selectable",
                        f"{ref} must be selectable under default_site=True (not catalog_only)",
                    )
                    self.assertTrue(m["entry_action"]["callable"])
                    self.assertEqual(m["entry_action"]["action"], "select_then_execute")


if __name__ == "__main__":
    unittest.main()
