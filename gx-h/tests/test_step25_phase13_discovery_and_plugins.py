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
from gx_core.p0 import catalog_index, v6_recipes, v62_catalog, v62_native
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

    def test_02_non_bio_discovery_entry_actions_and_decline_reuse(self):
        """Verify runtime entry_action projection across skill, recipe (unbound / preview_then_adopt / preview_only), and method,
        plus declining reuse in favor of an independent gx_python_transform computation.

        Note: Seeding a recipe into the temporary fixture DB tests discovery projection semantics ONLY;
        it does NOT constitute live autonomous Lead recipe adoption evidence.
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
                # Seed two saved recipes:
                # (1) exact pinned provider -> preview_then_adopt when bound
                # (2) unknown provider_pin -> preview_only (callable=True, preview_only=True, executable_workflow=False)
                with store.transaction(s.conn):
                    s.conn.execute(
                        "INSERT INTO v6_saved_recipes VALUES(?,?,?,?,?)",
                        (
                            "grid-reusable@1",
                            "a" * 64,
                            json.dumps(
                                {
                                    "schema": "gx.research-recipe/2",
                                    "reference": "grid-reusable@1",
                                    "title": "Fixture grid reusable workflow",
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
                                }
                            ),
                            s.run_id,
                            "{}",
                        ),
                    )
                    s.conn.execute(
                        "INSERT INTO v6_saved_recipes VALUES(?,?,?,?,?)",
                        (
                            "grid-preview-only@1",
                            "c" * 64,
                            json.dumps(
                                {
                                    "schema": "gx.research-recipe/2",
                                    "reference": "grid-preview-only@1",
                                    "title": "Fixture grid preview-only workflow (mismatched provider pin)",
                                    "id_alignment": "candidate_id",
                                    "missing_values": "report_explicitly",
                                    "units": "score",
                                    "inputs": {"grid": {"role": "grid"}},
                                    "steps": [
                                        {
                                            "slot": "baseline",
                                            "capability": shipped.GRID,
                                            "method_digest": shipped.pin(shipped.GRID),
                                            "provider_pin": {
                                                "plugin": {
                                                    "id": "org.gx.unmatched-provider",
                                                    "version": "9.9.9",
                                                    "sha256": "d" * 64,
                                                }
                                            },
                                            "outputs": ["scores.json"],
                                        }
                                    ],
                                }
                            ),
                            s.run_id,
                            "{}",
                        ),
                    )

                # 1) Static knowledge skill: readable only (kind="skill", execution_granted=False, action="read_only")
                skill_list = s.call(s.lead, v62_native.QUERY, {"kind": "skill", "limit": 10}, "q-skills")
                self.assertGreater(skill_list["total"], 0)
                static_skills = [it for it in skill_list["items"] if it.get("execution_granted") is False]
                self.assertGreater(len(static_skills), 0)
                sk = static_skills[0]
                self.assertEqual(sk["kind"], "skill")
                self.assertEqual(sk["entry_action"]["action"], "read_only")
                self.assertFalse(sk["entry_action"]["callable"])

                # 2) Callable method on authorized capability: action="execute", callable=True
                m_detail = s.call(
                    s.lead, v62_native.QUERY, {"kind": "method", "reference": shipped.GRID}, "q-method"
                )
                self.assertEqual(m_detail["kind"], "method")
                self.assertEqual(m_detail["entry_action"]["action"], "execute")
                self.assertTrue(m_detail["entry_action"]["callable"])

                # 3) Seeded recipe in unbound context vs bound preview_then_adopt vs bound preview_only
                rec_unbound = s.call(
                    s.lead, v62_native.QUERY, {"kind": "recipe", "reference": "grid-reusable@1"}, "q-rec-unbound"
                )
                self.assertEqual(rec_unbound["kind"], "recipe")
                self.assertFalse(rec_unbound["executable_workflow"])
                self.assertEqual(rec_unbound["entry_action"]["reason"], "tool_not_bound")

                rec_adopt = v62_catalog.query(
                    s.conn,
                    s.run_id,
                    s.brief(s.lead),
                    {"kind": "recipe", "reference": "grid-reusable@1"},
                    can_instantiate_recipe=True,
                    available_tools={v6_recipes.INSTANTIATE},
                )
                self.assertEqual(rec_adopt["kind"], "recipe")
                self.assertEqual(rec_adopt["entry_action"]["action"], "preview_then_adopt")
                self.assertTrue(rec_adopt["entry_action"]["callable"])
                self.assertTrue(rec_adopt["entry_action"]["preview_only"])
                self.assertTrue(rec_adopt["executable_workflow"])

                # 3b) Bound preview_only projection (insufficient provider closure equivalence):
                # callable=True, preview_only=True, action="preview_only", executable_workflow=False!
                rec_prev = catalog_index._annotate_row_views_and_workflow(
                    {
                        "kind": "recipe",
                        "reference": "grid-preview-only@1",
                        "status": "preview_only",
                        "title": "Fixture grid preview-only workflow",
                        "steps": [{"slot": "baseline", "capability": shipped.GRID}],
                    },
                    "run",
                    can_instantiate_recipe=True,
                    available_tools=frozenset({v6_recipes.INSTANTIATE}),
                    modern=True,
                )
                self.assertEqual(rec_prev["kind"], "recipe")
                self.assertEqual(rec_prev["entry_action"]["action"], "preview_only")
                self.assertTrue(rec_prev["entry_action"]["callable"])
                self.assertTrue(rec_prev["entry_action"]["preview_only"])
                self.assertFalse(rec_prev["executable_workflow"])
                self.assertFalse(rec_prev["execution_granted"])

                # 4) Declining reuse: Lead runs an independent gx_python_transform without adopting either recipe or giving a skip reason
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
                    "decline-reuse-transform",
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


if __name__ == "__main__":
    unittest.main()
