"""End-to-end acceptance suite for RFDpoly RNA aptamer integration AND cyclic-peptide / enzyme task regressions.

Verifies that installing ``org.gx.model-rfdpoly@1.0.0``, adding ``rna_aptamer_design`` to
station routing, and upgrading shared ``gx_struct_math`` + ``sci_verification`` +
``consumption_gate``:

1. Exposes ``rfdpoly-rna-aptamer-design@1`` and ``nampnn-rna-sequence-design@1`` through
   ordinary ``default_site`` research discovery without perturbing macrocycle or enzyme recall;
2. Preserves real detached GX Job execution on the **cyclic-peptide** line
   (``macrocycle-target-prep@5`` on 6BEN.cif + ``macrocycle-closure-check@4`` on 4DJS);
3. Preserves real detached GX Job execution on the **enzyme** line
   (``enzyme-panel-build@2`` with real 9UPT.pdb, an epistasis quad, and optional port omitted);
4. Verifies ``org.gx.model-rfdpoly@1.0.0`` pin integrity, zero bytecode, optional input-port
   staging (0/1/2 inputs), ``backbone_downstream`` handoff resolution, and (when
   ``GX_ASH_PROJ_ROOT`` is set) ``gx-rfdpoly`` HEALTHY environment probe.
"""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
GX_H = ROOT / "gx-h"
for _path in (str(ROOT), str(GX_H)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from acceptance.science_capabilities.recipe_reuse import lead  # noqa: E402
from acceptance.science_plugins.enzyme_mining.jobs import dispatch, read_report, wait_outputs  # noqa: E402
from acceptance.science_plugins.test_mpnn_job_path import cli  # noqa: E402
from gx_core.capabilities import manifest as cap_manifest  # noqa: E402
from gx_core.native_release import native_state  # noqa: E402
from gx_core.p0 import capability_views, catalog_index, consumption_gate, research, v6_goal  # noqa: E402
from gx_core.persistence import store  # noqa: E402
from gx_core.plugins import loader as plugin_loader  # noqa: E402
from gx_core.plugins.catalog import Catalog  # noqa: E402
from gx_libs.gx_struct_math import parse_structure_text  # noqa: E402

REAL_6BEN = ROOT / "acceptance/science_capabilities/structure_controls/materials/6BEN.cif"
REAL_4DJS = GX_H / "var/science-data/cyclic-closure-controls/cpsea_head_tail_4djs.cif.gz"
REAL_9UPT = GX_H / "var/science-assets/glycosidase-stability/assay-sources/9UPT.pdb"


class RFDpolyAndRegressionTasksTests(unittest.TestCase):
    def _open_default_study(self, run_key: str, goal: str):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        args = SimpleNamespace(
            command="research",
            state=state,
            run_key=run_key,
            run_id=None,
            goal=goal,
            goal_file=None,
            goal_config=None,
            research_effort=None,
            capability=None,
            input=None,
            timeout=0,
        )
        with patch.dict(os.environ, {"GX_CODEX_OFFLINE": "1"}):
            started = research.execute(args, state)
        run_id = started["run_id"]
        conn = self.enterContext(closing(store.open_store(state / "gx.db")))
        inputs = json.loads(
            conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()[0]
        )["inputs"]
        brief = {"scope": "run", "question": goal, "catalog_discovery": {"question": goal}}
        return conn, run_id, brief, inputs

    def test_01_bilingual_catalog_discovery_across_rna_macrocycle_and_enzyme(self):
        # 1) RNA aptamer task recalls RFDpoly, NA-MPNN, AF3, and Protenix under ordinary default_site scope.
        conn, run_id, brief, inputs = self._open_default_study(
            "rna-discovery",
            "设计针对靶蛋白的高亲和力 RNA 适配体并做核酸逆折叠序列设计与 AF3/Protenix 复合物验证。",
        )
        options = capability_views.goal_options(inputs)
        for cap in (
            "rfdpoly-rna-aptamer-design@1",
            "nampnn-rna-sequence-design@1",
            "af3-fold@2",
            "protenix-v2-fold@1",
        ):
            self.assertIn(cap, options, f"Missing RNA/cofold capability in default_site options: {cap}")

        q_rna = catalog_index.query(
            conn, run_id, brief, {"kind": "method", "query": "RNA 适配体 aptamer 核酸逆折叠", "limit": 20}, inputs
        )
        refs_rna = [item["reference"] for item in q_rna["items"]]
        self.assertIn("rfdpoly-rna-aptamer-design@1", refs_rna)
        self.assertIn("nampnn-rna-sequence-design@1", refs_rna)

        # 2) Macrocycle task still exposes and recalls macrocycle methods cleanly.
        conn_m, run_m, brief_m, inputs_m = self._open_default_study(
            "macrocycle-discovery",
            "设计靶向蛋白质表面的大环肽结合剂，执行靶点准备、大环闭合检查与正交复折叠筛选。",
        )
        options_m = capability_views.goal_options(inputs_m)
        for cap in (
            "macrocycle-target-prep@5",
            "macrocycle-closure-check@4",
            "rfd4-macrocycle-design@1",
            "macrocycle-stage1-filter@8",
            "af2-macrocycle-cofold-eval@4",
            "protenix-20250630-macrocycle-cofold-eval@5",
        ):
            self.assertIn(cap, options_m, f"Missing macrocycle capability in default_site options: {cap}")
        q_mac = catalog_index.query(
            conn_m, run_m, brief_m, {"kind": "method", "query": "大环肽 闭合检查 macrocycle closure", "limit": 15}, inputs_m
        )
        refs_mac = [item["reference"] for item in q_mac["items"]]
        self.assertTrue(
            any(r.startswith("macrocycle-") or r.startswith("rfd4-macrocycle-") for r in refs_mac[:6]),
            f"Macrocycle methods displaced from top discovery results: {refs_mac[:8]}",
        )

        # 3) Enzyme task still exposes and recalls enzyme-line methods cleanly.
        conn_e, run_e, brief_e, inputs_e = self._open_default_study(
            "enzyme-discovery",
            "针对食品糖苷酶变体面板执行稳定性与催化活性上位性评估。",
        )
        options_e = capability_views.goal_options(inputs_e)
        for cap in (
            "enzyme-panel-build@2",
            "enzyme-sa-mpnn@3",
            "enzyme-thermompnn@3",
            "enzyme-catapro@5",
            "enzyme-catpred@5",
            "enzyme-dltkcat@5",
            "enzyme-epistasis-review@6",
        ):
            self.assertIn(cap, options_e, f"Missing enzyme capability in default_site options: {cap}")
        q_enz = catalog_index.query(
            conn_e, run_e, brief_e, {"kind": "method", "query": "酶 变体面板 上位性 enzyme epistasis", "limit": 15}, inputs_e
        )
        refs_enz = [item["reference"] for item in q_enz["items"]]
        self.assertTrue(
            any(r.startswith("enzyme-") for r in refs_enz[:6]),
            f"Enzyme methods displaced from top discovery results: {refs_enz[:8]}",
        )

    def test_02_real_cyclic_peptide_tasks_execute_through_gx_jobs(self):
        self.assertTrue(REAL_6BEN.is_file(), f"Missing fixture {REAL_6BEN}")
        self.assertTrue(REAL_4DJS.is_file(), f"Missing fixture {REAL_4DJS}")

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            state = work / "state"
            cli(ROOT, "science-env", "register", "--state", state, "--env-id", "control-plane-python")

            # Prepare explicit head-tail closure TargetSpec for 4DJS control macrocycle
            spec_4djs = work / "target_spec_4djs.json"
            spec_4djs.write_text(json.dumps({
                "schema": "gx.target_spec/1",
                "target_id": "4djs_macrocycle_control",
                "entities": [{"role": "binder", "chain": "L"}],
                "design_constraints": {
                    "closure": {
                        "chemistry": "head_tail",
                        "endpoints": [
                            {"chain": "L", "residue_name": "THR", "residue_number": 183},
                            {"chain": "L", "residue_name": "ASN", "residue_number": 179},
                        ],
                    }
                },
            }))

            grant = work / "grant.json"
            grant.write_text(json.dumps({
                "project": "regression-cyclic-peptide-tasks",
                "research_effort": "quick",
                "plugins": [
                    "org.gx.macrocycle-target-prep@1.2.2",
                    "org.gx.macrocycle-closure@1.0.3",
                ],
                "capabilities": [
                    "macrocycle-target-prep@5",
                    "macrocycle-closure-check@4",
                ],
                "research_modules": [],
                "input_files": [
                    {"role": "structure", "path": str(REAL_6BEN)},
                    {"role": "macrocycle_control", "path": str(REAL_4DJS)},
                    {"role": "closure_spec", "path": str(spec_4djs)},
                ],
                "run_budget": {
                    "job_submissions": 4,
                    "cpu_seconds": 3600,
                    "gpu_jobs": 0,
                    "gpu_minutes": 0,
                    "worker_tasks": 4,
                    "api_calls": 4,
                    "tokens": 100000,
                },
            }))

            started = cli(
                ROOT, "start", "--state", state, "--run-key", "cyclic-regression",
                "--goal-config", grant,
                "--goal", "Prepare the 6BEN receptor target and verify covalent closure on the 4DJS macrocycle.",
            )
            run_id = started["run_id"]

            with native_state(state), closing(store.open_store(state / "gx.db")) as db:
                files = {
                    row["role"]: row
                    for row in json.loads(
                        db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()[0]
                    )["files"]
                }
                graph = [
                    {
                        "op": "open_branch",
                        "branch": "local:cyclic",
                        "hypothesis": "Cyclic-peptide target preparation and closure verification continue to execute cleanly.",
                        "alternative": "Core polymer parsing or settlement edits break cyclic-peptide execution.",
                        "method_family": "Macrocycle target preparation and closure check",
                        "discriminating_observation": "Prepared target spec/criteria and 3/3 closure controls + 1 closed candidate",
                        "stop_condition": "Both detached Jobs succeed and publish valid artifacts.",
                        "budget_limits": {"job_submissions": 2, "cpu_seconds": 1800},
                    },
                    {
                        "op": "add_node",
                        "branch": "local:cyclic",
                        "node": "local:target_prep",
                        "capability": "macrocycle-target-prep@5",
                        "inputs": [files["structure"]["artifact_ref"]],
                        "parameters": {
                            "target_id": "6ben_test",
                            "target_chains": "A",
                            "hotspot_origin": "auto_surface_heuristic",
                        },
                        "depends_on": [],
                        "question": "Prepare 6BEN receptor coordinates and freeze evaluation criteria.",
                    },
                    {
                        "op": "add_node",
                        "branch": "local:cyclic",
                        "node": "local:closure_check",
                        "capability": "macrocycle-closure-check@4",
                        "inputs": [
                            files["macrocycle_control"]["artifact_ref"],
                            files["closure_spec"]["artifact_ref"],
                        ],
                        "depends_on": [],
                        "question": "Verify head-to-tail covalent closure on 4DJS macrocycle control.",
                    },
                ]
                dispatch(db, run_id, state, graph, "Run cyclic-peptide target prep and closure check.")
                results = wait_outputs(
                    db, run_id, ["macrocycle-target-prep@5", "macrocycle-closure-check@4"]
                )

                # Verify target prep outputs
                prep_outputs = results["macrocycle-target-prep@5"]["outputs"]
                self.assertIn("target-spec.json", prep_outputs)
                self.assertIn("evaluation-criteria.json", prep_outputs)
                self.assertIn("prepared-target.cif", prep_outputs)
                ts_doc = read_report(db, prep_outputs["target-spec.json"])
                self.assertEqual(ts_doc["schema"], "gx.target_spec/2")

                # Verify closure check outputs and exact control / candidate verdicts
                closure_outputs = results["macrocycle-closure-check@4"]["outputs"]
                self.assertIn("candidate-cohort.json", closure_outputs)
                cohort = read_report(db, closure_outputs["candidate-cohort.json"])
                self.assertEqual(cohort["denominators"]["controls_passed"], 3)
                self.assertEqual(cohort["denominators"]["passed"], 1)

                # Verify Lead artifact reading path works on both outputs
                v6_goal.ensure_task(db, run_id)
                call = lead(db, run_id, state)
                page = call("gx_read_artifact", {
                    "ref": closure_outputs["candidate-cohort.json"]["artifact_ref"],
                    "endpoint_offset": 0,
                })
                by_metric = {row["id"]: row for row in page["endpoint_rows"]}
                self.assertEqual(int(by_metric["controls_passed"]["value"].split()[0]), 3)
                self.assertEqual(int(by_metric["closed_candidates"]["value"].split()[0]), 1)

    def test_03_real_enzyme_panel_task_executes_through_gx_job(self):
        self.assertTrue(REAL_9UPT.is_file(), f"Missing fixture {REAL_9UPT}")

        # Validate our upgraded gx_struct_math parses 9UPT cleanly as peptide_l and extract its exact sequence
        parsed_9upt = parse_structure_text(REAL_9UPT.read_text(errors="replace"), fmt="pdb")
        self.assertIn("A", parsed_9upt.chains)
        self.assertEqual(parsed_9upt.chains["A"].polymer_type, "peptide_l")
        parent_seq = parsed_9upt.chains["A"].sequence
        self.assertGreater(len(parent_seq), 50)
        mut1 = f"{parent_seq[9]}10{'A' if parent_seq[9] != 'A' else 'G'}"
        mut2 = f"{parent_seq[19]}20{'A' if parent_seq[19] != 'A' else 'G'}"

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            state = work / "state"
            cli(ROOT, "science-env", "register", "--state", state, "--env-id", "control-plane-python")

            parent_spec_path = work / "parent_spec.json"
            parent_spec_path.write_text(json.dumps({
                "parent_id": "P26208",
                "chain": "A",
                "sequence": parent_seq,
                "construct_crosswalk": {"auto_align": True},
            }))
            mutations_spec_path = work / "mutations_spec.json"
            mutations_spec_path.write_text(json.dumps({
                "variants": [
                    {"id": mut1, "mutations": [mut1]},
                    {"id": mut2, "mutations": [mut2]},
                    {"id": f"{mut1}+{mut2}", "mutations": [mut1, mut2]},
                ]
            }))
            assay_path = work / "assay.json"
            assay_path.write_text(json.dumps({
                "schema": "gx.enzyme_assay/2",
                "parent_id": "P26208",
                "substrate_id": "cellobiose",
                "substrate_smiles": "OC[C@H]1O[C@@H](O[C@H]2[C@H](O)[C@@H](O)[C@H](O)O[C@@H]2CO)[C@H](O)[C@@H](O)[C@@H]1O",
                "temperature_c": 50.0,
                "ph": 6.5,
                "duration_minutes": 30.0,
                "target_endpoint": {
                    "measurement_stage": "initial_rate_kinetics",
                    "endpoint": "kcat",
                    "unit": "s^-1",
                    "source": "Regression assay definition",
                },
            }))

            grant = work / "grant.json"
            grant.write_text(json.dumps({
                "project": "regression-enzyme-panel-task",
                "research_effort": "quick",
                "plugins": ["org.gx.enzyme-panel@1.2.0"],
                "capabilities": ["enzyme-panel-build@2"],
                "research_modules": [],
                "input_files": [
                    {"role": "parent_spec", "path": str(parent_spec_path)},
                    {"role": "structure", "path": str(REAL_9UPT)},
                    {"role": "mutations_spec", "path": str(mutations_spec_path)},
                    {"role": "assay", "path": str(assay_path)},
                ],
                "run_budget": {
                    "job_submissions": 2,
                    "cpu_seconds": 1800,
                    "gpu_jobs": 0,
                    "gpu_minutes": 0,
                    "worker_tasks": 4,
                    "api_calls": 4,
                    "tokens": 100000,
                },
            }))

            started = cli(
                ROOT, "start", "--state", state, "--run-key", "enzyme-regression",
                "--goal-config", grant,
                "--goal", "Build a SHA-256-verified 9UPT glycosidase epistasis variant panel.",
            )
            run_id = started["run_id"]

            with native_state(state), closing(store.open_store(state / "gx.db")) as db:
                files = {
                    row["role"]: row
                    for row in json.loads(
                        db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()[0]
                    )["files"]
                }
                graph = [
                    {
                        "op": "open_branch",
                        "branch": "local:enzyme",
                        "hypothesis": "Enzyme variant panel construction continues to execute cleanly.",
                        "alternative": "Core or routing changes break enzyme-panel-build@2.",
                        "method_family": "Enzyme variant panel construction",
                        "discriminating_observation": "4 variants, 1 multi-mutant, 1 epistasis quad, and parent-backbone.pdb",
                        "stop_condition": "Detached enzyme-panel-build@2 Job succeeds.",
                        "budget_limits": {"job_submissions": 1, "cpu_seconds": 600},
                    },
                    {
                        "op": "add_node",
                        "branch": "local:enzyme",
                        "node": "local:panel",
                        "capability": "enzyme-panel-build@2",
                        "inputs": [
                            files["parent_spec"]["artifact_ref"],
                            files["structure"]["artifact_ref"],
                            files["mutations_spec"]["artifact_ref"],
                            files["assay"]["artifact_ref"],
                        ],
                        "parameters": {},
                        "depends_on": [],
                        "question": "Build 9UPT WT/A17S/S39T/A17S+S39T epistasis panel.",
                    },
                ]
                dispatch(db, run_id, state, graph, "Run enzyme-panel-build@2 on 9UPT.")
                results = wait_outputs(db, run_id, ["enzyme-panel-build@2"])
                outputs = results["enzyme-panel-build@2"]["outputs"]
                self.assertIn("panel.json", outputs)
                self.assertIn("assay.json", outputs)
                self.assertIn("parent-backbone.pdb", outputs)

                panel = read_report(db, outputs["panel.json"])
                self.assertEqual(panel["schema"], "gx.enzyme_variant_panel/2")
                self.assertEqual(panel["n_variants"], 3)
                self.assertEqual(panel["n_multi_variants"], 1)
                self.assertEqual(panel["n_epistasis_quads"], 1)

                v6_goal.ensure_task(db, run_id)
                call = lead(db, run_id, state)
                page = call("gx_read_artifact", {
                    "ref": outputs["panel.json"]["artifact_ref"],
                    "endpoint_offset": 0,
                })
                by_metric = {row["id"]: row for row in page["endpoint_rows"]}
                self.assertEqual(int(by_metric["n_variants"]["value"].split()[0]), 3)
                self.assertEqual(int(by_metric["n_epistasis_quads"]["value"].split()[0]), 1)

    def test_04_rfdpoly_plugin_installed_clean_contracts_and_optional_ports(self):
        cat = Catalog.current(include_archived=False)
        pkg = cat.verified(("org.gx.model-rfdpoly", "1.0.0"))
        self.assertEqual(list(pkg.directory.rglob("*.pyc")), [])
        self.assertEqual([p for p in pkg.directory.rglob("__pycache__") if p.is_dir()], [])

        verified = cli(ROOT, "plugin", "verify", "org.gx.model-rfdpoly@1.0.0")
        self.assertEqual(verified["failures"], {})
        self.assertEqual(len(verified["plugins"]), 1)
        self.assertEqual(
            set(verified["plugins"][0]["contributions"]["capabilities"]),
            {"methods/rfdpoly-rna-aptamer-design.json", "methods/nampnn-rna-sequence-design.json"},
        )
        rfd_raw = json.loads((pkg.directory / "methods/rfdpoly-rna-aptamer-design.json").read_text())
        na_raw = json.loads((pkg.directory / "methods/nampnn-rna-sequence-design.json").read_text())
        rfd_manifest = rfd_raw["manifest"]
        na_manifest = na_raw["manifest"]
        self.assertEqual(cap_manifest.optional_input_roles(rfd_manifest), {"structure", "target_spec"})
        self.assertEqual(cap_manifest.staged_roles(rfd_manifest, []), [])
        self.assertEqual(
            cap_manifest.staged_roles(rfd_manifest, [{"role": "structure", "bytes": 128}]),
            ["structure"],
        )
        self.assertEqual(
            cap_manifest.staged_roles(
                rfd_manifest,
                [{"role": "structure", "bytes": 128}, {"role": "target_spec", "bytes": 128}],
            ),
            ["structure", "target_spec"],
        )
        self.assertEqual(
            consumption_gate.resolve_port_purpose(
                "nampnn-rna-sequence-design@1", port_role="structure", manifest_doc=na_manifest
            ),
            ("backbone_downstream", True),
        )
        self.assertEqual(
            consumption_gate.resolve_port_purpose(
                "nampnn-rna-sequence-design@1", port_role=None, manifest_doc=na_manifest
            ),
            ("backbone_downstream", True),
        )

        if os.environ.get("GX_ASH_PROJ_ROOT"):
            with tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp) / "state"
                out = cli(ROOT, "science-env", "register", "--state", state, "--env-id", "gx-rfdpoly")
                self.assertIn("gx-rfdpoly", out)
                self.assertIn("HEALTHY", out, f"gx-rfdpoly probe not HEALTHY: {out}")


if __name__ == "__main__":
    unittest.main()
