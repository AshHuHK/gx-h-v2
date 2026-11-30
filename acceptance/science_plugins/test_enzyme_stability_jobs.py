"""Compare two stability models on the same glycosidase panel through detached GX Jobs."""
from contextlib import closing, nullcontext
import json
import math
import os
from pathlib import Path
import runpy
import tempfile
import unittest

from acceptance.science_capabilities.recipe_reuse import lead
from acceptance.science_plugins.enzyme_mining.jobs import ROOT, dispatch, read_report, wait_outputs
from acceptance.science_plugins.test_mpnn_job_path import cli
from gx_core.native_release import native_state
from gx_core.p0 import capability_views, v6_goal
from gx_core.persistence import store


PACKAGE = "org.gx.glycosidase-stability"
SA = "sa-mpnn-stability@1"
BASELINE = "thermompnn-stability@1"
COMPARE = "glycosidase-stability-compare@1"
SCORERS = (SA, BASELINE)
METHODS = (*SCORERS, COMPARE)
FIXTURES = ROOT / "acceptance/science_plugins/enzyme_stability"
PDB = ROOT / "gx-h/var/science-assets/glycosidase-stability/assay-sources/9UPT.pdb"
# Independent upstream runs used the original 9UPT chain A with each author's
# TransferModelPL.load_from_checkpoint and parser. Do not pass these scores to GX.
AUTHOR_SCORES = {
    SA: {"A17S": 0.838529706, "S39T": 0.180190921, "T105V": -0.962263763,
         "N153Y": -0.270879745, "G168W": -0.052837431, "A246W": -0.861433983},
    BASELINE: {"A17S": 1.127068281, "S39T": -0.054751158, "T105V": -0.633841693,
               "N153Y": 0.212298512, "G168W": 0.872152448, "A246W": -1.647844672},
}


class EnzymeStabilityJobs(unittest.TestCase):
    def test_ordinary_goal_offers_the_two_models_and_comparison(self):
        from acceptance.harness_refactor.catalog.test_open_discovery import OpenDiscovery

        fixture = OpenDiscovery()
        self.addCleanup(fixture.doCleanups)
        study, _ = fixture.admit("Compare the stability predictions for variants of this food glycosidase.")
        self.assertTrue(set(METHODS).issubset(capability_views.goal_options(fixture.inputs)))
        self.assertEqual(capability_views.current(study.conn, study.run_id)["active"], {})

    @unittest.skipUnless(os.environ.get("GX_ASH_PROJ_ROOT"), "Set GX_ASH_PROJ_ROOT for station coordinates")
    def test_parent_mapping_and_predicted_coordinates(self):
        prepare = runpy.run_path(str(ROOT / "gx-h/plugins/installed" / PACKAGE / "1.0.0/panel.py"))["prepare"]
        trehalose = FIXTURES / "trehalose/panel.json"
        structure = PDB.with_name("AF-Q72LF2-F1-model_v6.pdb")
        with tempfile.TemporaryDirectory() as scratch:
            panel, _, variants = prepare(trehalose, structure, scratch)
            self.assertEqual((panel["structure_kind"], panel["n_resolved"]), ("predicted", 528))
            self.assertEqual([v["model_index"] for v in variants], [24, 26, 44])
            with self.assertRaisesRegex(ValueError, "mapped structure"):
                prepare(trehalose, PDB, scratch)
            original = json.loads((FIXTURES / "panel/panel.json").read_bytes())
            original["variants"] = [{"id": "M1A", "position": 1, "wild_type": "M", "mutant": "A"}]
            path = Path(scratch) / "unresolved.json"
            path.write_text(json.dumps(original))
            with self.assertRaisesRegex(ValueError, "No resolved backbone"):
                prepare(path, PDB, scratch)

    @staticmethod
    def comparison_graph(materials):
        branch = {"op": "open_branch", "branch": "local:stability",
                  "hypothesis": "The models distinguish different stabilities among variants of one parent.",
                  "alternative": "Their ranks disagree with each other or with the measured stability order.",
                  "method_family": "Paired structure-based stability prediction",
                  "discriminating_observation": "Predicted score order and measured stability on the matched panel",
                  "stop_condition": "Read the two score tables and their comparison with observations.",
                  "budget_limits": {"job_submissions": 3, "cpu_seconds": 36000}}
        graph = [branch]
        predictions = []
        for method in SCORERS:
            name = "local:" + method.split("@")[0]
            graph.append({"op": "add_node", "branch": branch["branch"], "node": name,
                          "capability": method, "parameters": {}, "depends_on": [],
                          "inputs": [materials[k]["artifact_ref"] for k in ("panel", "structure")],
                          "question": "What is the stability ranking on this prespecified panel?"})
            predictions.append(name)
        graph.append({"op": "add_node", "branch": branch["branch"], "node": "local:comparison",
                      "capability": COMPARE, "parameters": {}, "depends_on": predictions,
                      "inputs": [*predictions, materials["measurements"]["artifact_ref"]],
                      "input_ports": [{"index": i, "output": "report.json"} for i in range(len(predictions))],
                      "question": "How well do each model's ranks agree with the same-parent measurements?"})
        return graph

    def assert_admission(self, job, expected):
        def identity(files):
            return sorted((row["artifact_ref"], row["sha256"]) for row in files)

        self.assertEqual(identity(job["proof"]["admission"]["inputs"]), identity(expected))

    def check_predictions(self, receipt, panel):
        variants = {r["id"]: r for r in panel["variants"]}
        comparison = receipt["jobs"][COMPARE]["report"]
        self.assertEqual(comparison["structure_kind"], "experimental")
        self.assertEqual(comparison["n_common_scored"], len(variants))
        self.assertAlmostEqual(comparison["model_rank_agreement"]["rho"], 27 / 35)
        cohorts = {c["id"]: c for c in comparison["cohorts"]}
        self.assertEqual({k: c["n_paired"] for k, c in cohorts.items()}, {
            "cd_tm_calfitter": 6, "laminaribiose_efficiency_60c": 3, "heat_half_life_70c": 3,
            "cellulose_cocktail_glucose_70c": 1, "laminaran_cocktail_glucose_70c": 1,
        })
        # Table 2 CD melting temperatures vs independent native scores, with lower ddG favorable.
        tm = cohorts["cd_tm_calfitter"]["spearman_vs_measured_change"]
        self.assertAlmostEqual(tm[SA]["rho"], -17 / 35)
        self.assertAlmostEqual(tm[BASELINE]["rho"], -9 / 35)
        for cohort in cohorts.values():
            for metric in cohort["spearman_vs_measured_change"].values():
                self.assertEqual(metric["n"], cohort["n_paired"])
                if cohort["n_paired"] == 1:
                    self.assertIsNone(metric["rho"])
        compared = {r["id"]: r for r in comparison["rows"]}
        self.assertEqual(compared.keys(), variants.keys())
        for method in SCORERS:
            report = receipt["jobs"][method]["report"]
            self.assertEqual(report["method"], method)
            self.assertEqual(report["sequence_sha256"], panel["sequence_sha256"])
            self.assertEqual((report["parent_id"], report["chain"]), ("P26208", "A"))
            self.assertEqual(report["n_scored"], len(variants))
            self.assertEqual((report["unit"], report["direction"]), ("kcal/mol", "lower_is_more_stable"))
            scores = {r["id"]: r["score"] for r in report["rows"]}
            self.assertEqual(scores.keys(), variants.keys())
            for row in report["rows"]:
                key = row["id"]
                self.assertTrue(math.isfinite(row["score"]))
                self.assertEqual(row["model_index"], variants[key]["position"] - 2)
                for field in ("position", "wild_type", "mutant"):
                    self.assertEqual(row[field], variants[key][field])
                score = scores[key]
                self.assertAlmostEqual(score, AUTHOR_SCORES[method][key], delta=1e-4)
                lower = sum(x < score for x in scores.values())
                tied = sum(x == score for x in scores.values())
                rank = 1 + lower + (tied - 1) / 2
                self.assertEqual(row["rank"], rank)
                self.assertEqual(compared[key]["models"][method], {"score": score, "rank": rank})

    @unittest.skipUnless(os.environ.get("GX_ASH_PROJ_ROOT"), "Set GX_ASH_PROJ_ROOT for station model assets")
    def test_paired_predictions_and_measurement_handoff(self):
        # Setting a scratch directory retains the original Job logs and manifests for diagnosis.
        scratch = os.environ.get("GX_STABILITY_JOB_WORK")
        directory = nullcontext(tempfile.mkdtemp(dir=scratch)) if scratch else tempfile.TemporaryDirectory()
        with directory as tmp:
            work = Path(tmp)
            state = work / "state"
            registration = cli(ROOT, "science-env", "register", "--state", state, "--family", "enzyme_stability")
            healthy = {line.split()[0] for line in registration.splitlines() if line.split()[1:2] == ["HEALTHY"]}
            self.assertEqual(healthy, {"glycosidase-sa-mpnn", "glycosidase-thermompnn"})
            materials = {"panel": FIXTURES / "panel/panel.json", "structure": PDB,
                         "measurements": FIXTURES / "panel/measurements.json"}
            grant = work / "grant.json"
            grant.write_text(json.dumps({
                "project": "paired-glycosidase-stability", "research_effort": "deep",
                "capabilities": list(METHODS), "plugins": [PACKAGE + "@1.0.0"], "research_modules": [],
                "input_files": [{"role": k, "path": str(v)} for k, v in materials.items()],
                "run_budget": {"job_submissions": 3, "cpu_seconds": 36000, "gpu_jobs": 0, "gpu_minutes": 0,
                               "worker_tasks": 4, "api_calls": 4, "tokens": 80000},
            }))
            run = cli(ROOT, "start", "--state", state, "--run-key", "paired-stability", "--goal-config", grant,
                      "--goal", "How do the two models rank the same measured glycosidase variants?")["run_id"]
            with native_state(state), closing(store.open_store(state / "gx.db")) as db:
                raw = db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0]
                files = {row["role"]: row for row in json.loads(raw)["files"]}
                dispatch(db, run, state, self.comparison_graph(files),
                         "Score the same structure and variants, then compare against the experimental readout.")
                results = wait_outputs(db, run, list(METHODS))
                for method in SCORERS:
                    self.assert_admission(results[method], [files["panel"], files["structure"]])
                reports = {k: v["outputs"]["report.json"] for k, v in results.items()}
                self.assert_admission(results[COMPARE], [reports[SA], reports[BASELINE], files["measurements"]])
                v6_goal.ensure_task(db, run)
                read = lead(db, run, state)
                receipt = {"run_id": run, "transport": "controlled Lead callbacks and detached GX Jobs", "jobs": {}}
                for method in METHODS:
                    job = results[method]["proof"]
                    artifact = reports[method]
                    report = read_report(db, artifact)
                    page = read("gx_read_artifact", {"ref": artifact["artifact_ref"], "endpoint_offset": 0})
                    endpoints = page["endpoint_rows"]
                    metric = "n_common_scored" if method == COMPARE else "n_scored"
                    by_metric = {row["id"]: row for row in endpoints}
                    self.assertEqual(int(by_metric[metric]["value"].split()[0]), report[metric])
                    self.assertEqual(report["panel_sha256"], files["panel"]["sha256"])
                    self.assertEqual(report["structure_sha256"], files["structure"]["sha256"])
                    receipt["jobs"][method] = {
                        "status": "SUCCEEDED", "job_id": job["job_id"], "inputs": job["admission"]["inputs"],
                        "admission_sha256": job["admission_hash"], "completion_sha256": job["manifest_hash"],
                        "output_ref": artifact["artifact_ref"], "output_sha256": artifact["sha256"],
                        "read_endpoints": endpoints, "report": report,
                    }
                self.check_predictions(receipt, json.loads(materials["panel"].read_bytes()))
                if target := os.environ.get("GX_STABILITY_JOB_RECEIPT"):
                    Path(target).write_text(json.dumps(receipt, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    unittest.main()
