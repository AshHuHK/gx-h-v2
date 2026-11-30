"""Run activity inference and review for a food glycosidase with published paired kinetics."""
from contextlib import closing, nullcontext
import hashlib
import json
import math
import os
from pathlib import Path
import runpy
from statistics import correlation
import tempfile
import unittest

from acceptance.science_capabilities.recipe_reuse import lead
from acceptance.science_plugins.enzyme_mining.jobs import ROOT, dispatch, read_report, wait_outputs
from acceptance.science_plugins.test_mpnn_job_path import cli
from gx_core.native_release import native_state
from gx_core.p0 import capability_views, v6_goal
from gx_core.persistence import store


FIXTURES = ROOT / "acceptance/science_plugins"
PACKAGE = "org.gx.glycosidase-activity@1.0.0"
CATAPRO = "catapro-activity@1"
CATPRED = "catpred-activity@1"
DLTKCAT = "dltkcat-activity@1"
REVIEW = "glycosidase-activity-review@1"
SCORERS = (CATAPRO, CATPRED, DLTKCAT)
METHODS = (*SCORERS, REVIEW)


def p26208_inputs():
    stability = FIXTURES / "enzyme_stability"
    data = FIXTURES / "enzyme_activity/p26208"
    return {
        "panel": stability / "panel/panel.json",
        "assay": data / "assay.json",
        "stability": stability / "live/glycosidase-stability-compare-report.json",
        "measurements": data / "measurements.json",
    }


def fingerprints(items):
    return sorted((item["artifact_ref"], item["sha256"]) for item in items)


def average_ranks(values):
    return [1 + sum(y < x for y in values) + (values.count(x) - 1) / 2 for x in values]


def analysis_graph(files, methods):
    branch = "local:food-catalysis"
    graph = [{
        "op": "open_branch", "branch": branch,
        "hypothesis": "Sequence and substrate scores recover observed activity differences on laminaribiose.",
        "alternative": "Substitutions on this enzyme fall below the models' predictive resolution.",
        "method_family": "Within-parent catalytic prediction",
        "discriminating_observation": "Agreement of mutant-versus-parent predictions and measured effects",
        "stop_condition": "Observe the paired scores and the review with the matched kinetic measurements.",
        "budget_limits": {"job_submissions": len(methods), "cpu_seconds": 36000},
    }]
    sources = []
    for method in methods:
        if method == REVIEW:
            continue
        name = "local:" + method.split("@")[0]
        graph.append({
            "op": "add_node", "node": name, "branch": branch, "capability": method,
            "depends_on": [], "parameters": {},
            "inputs": [files[k]["artifact_ref"] for k in ("panel", "assay")],
            "question": "How does each P26208 substitution change predicted kinetics on laminaribiose?",
        })
        sources.append(name)
    graph.append({
        "op": "add_node", "node": "local:review", "branch": branch, "capability": REVIEW, "parameters": {},
        "depends_on": sources, "inputs": [*sources, files["stability"]["artifact_ref"], files["measurements"]["artifact_ref"]],
        "input_ports": [{"index": i, "output": "report.json"} for i in range(len(sources))],
        "question": "What do the paired predictions, published matched measurements and stability results support?",
    })
    return graph


class EnzymeActivityJobs(unittest.TestCase):
    def test_methods_are_visible_to_ordinary_goals(self):
        from acceptance.harness_refactor.catalog.test_open_discovery import OpenDiscovery

        methods = set(METHODS)
        fixture = OpenDiscovery()
        self.addCleanup(fixture.doCleanups)
        study, _ = fixture.admit("Compare the paired kinetic and stability scores on a food glycosidase.")
        self.assertTrue(methods <= set(capability_views.goal_options(fixture.inputs)))
        self.assertEqual(capability_views.current(study.conn, study.run_id)["active"], {})

    def test_paired_inputs_reject_cross_substrate_and_reserved_wild_type_label(self):
        packages = ROOT / "gx-h/plugins/installed"
        parse = runpy.run_path(str(packages / "org.gx.glycosidase-activity/1.0.0/activity.py"))["prepare"]
        parents = packages / "org.gx.glycosidase-stability/1.0.0/parents.json"
        inputs = p26208_inputs()
        wrong_assay = FIXTURES / "enzyme_activity/q72lf2/assay.json"
        with self.assertRaisesRegex(ValueError, "different parents"):
            parse(inputs["panel"], wrong_assay, parents)
        panel = json.loads(inputs["panel"].read_bytes())
        panel["variants"][0]["id"] = "WT"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "reserved.json"
            path.write_text(json.dumps(panel))
            with self.assertRaisesRegex(ValueError, "WT is reserved"):
                parse(path, inputs["assay"], parents)

    @unittest.skipUnless(os.environ.get("GX_ASH_PROJ_ROOT"), "Set GX_ASH_PROJ_ROOT for station model assets")
    def test_detached_jobs_preserve_parent_substrate_and_measurement_handoff(self):
        methods = METHODS
        inputs = p26208_inputs()
        scratch = os.environ.get("GX_ACTIVITY_JOB_WORK")
        tmp_dir = nullcontext(tempfile.mkdtemp(dir=scratch)) if scratch else tempfile.TemporaryDirectory()
        with tmp_dir as tmp:
            work = Path(tmp)
            state = work / "state"
            registration = cli(ROOT, "science-env", "register", "--state", state, "--family", "enzyme_activity")
            self.assertIn("HEALTHY", registration)
            self.assertNotIn("DEGRADED", registration)
            grant = work / "grant.json"
            grant.write_text(json.dumps({
                "project": "food-glycosidase-paired-activity", "research_effort": "deep",
                "capabilities": methods, "plugins": [PACKAGE], "research_modules": [],
                "input_files": [{"role": role, "path": str(path)} for role, path in inputs.items()],
                "run_budget": {"job_submissions": len(methods), "cpu_seconds": 36000,
                               "worker_tasks": 4, "api_calls": 4, "tokens": 80000,
                               "gpu_jobs": 0, "gpu_minutes": 0},
            }))
            run = cli(ROOT, "start", "--state", state, "--run-key", "paired-kinetics", "--goal-config", grant,
                      "--goal", "Which within-parent activity predictions agree with the measured values?")["run_id"]
            with native_state(state), closing(store.open_store(state / "gx.db")) as db:
                raw = db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0]
                files = {row["role"]: row for row in json.loads(raw)["files"]}
                dispatch(db, run, state, analysis_graph(files, methods),
                         "Compare the same food glycosidase and laminaribiose across the published models.")
                jobs = wait_outputs(db, run, methods)
                artifacts = {method: result["outputs"]["report.json"] for method, result in jobs.items()}
                scorers = [method for method in methods if method != REVIEW]
                reports = {}
                receipt = {"run_id": run, "jobs": {}}
                v6_goal.ensure_task(db, run)
                read = lead(db, run, state)
                for method in methods:
                    expected = ([files["panel"], files["assay"]] if method in scorers else
                                [*(artifacts[s] for s in scorers), files["stability"], files["measurements"]])
                    proof = jobs[method]["proof"]
                    self.assertEqual(fingerprints(proof["admission"]["inputs"]), fingerprints(expected))
                    artifact = artifacts[method]
                    report = read_report(db, artifact)
                    reports[method] = report
                    endpoint = "n_variants" if method == REVIEW else "n_scored"
                    page = read("gx_read_artifact", {"ref": artifact["artifact_ref"], "endpoint_offset": 0})
                    values = {row["id"]: row["value"] for row in page["endpoint_rows"]}
                    self.assertEqual(int(values[endpoint].split()[0]), report[endpoint])
                    receipt["jobs"][method] = {
                        "job_id": proof["job_id"], "admission_sha256": proof["admission_hash"],
                        "completion_sha256": proof["manifest_hash"], "input_hashes": fingerprints(expected),
                        "report": artifact, "readback": values,
                    }
                self.check_scientific_results(reports, inputs)
                self.check_assay_mismatch(reports, inputs)
                if target := os.environ.get("GX_ACTIVITY_JOB_RECEIPT"):
                    Path(target).write_text(json.dumps(receipt, indent=2) + "\n")

    def test_source_activity_pairs_and_unobserved_trehalose(self):
        # Published laminaribiose values in Table 4 of DOI 10.1021/acsomega.5c02381.
        # In these units, 10^3 M^-1 s^-1 is numerically equal to mM^-1 s^-1.
        expected = {
            "kcat": ("s^-1", 152.0, [147.0, 111.0, 93.3]),
            "Km": ("mM", 0.55, [1.20, 0.68, 0.76]),
            "kcat_over_Km": ("mM^-1 s^-1", 278.0, [122.0, 163.0, 122.0]),
        }
        inputs = p26208_inputs()
        labels = json.loads(inputs["measurements"].read_bytes())
        self.assertEqual(labels["assay_sha256"], hashlib.sha256(inputs["assay"].read_bytes()).hexdigest())
        cohorts = {c["endpoint"]: c for c in labels["cohorts"]}
        self.assertEqual(cohorts.keys(), expected.keys())
        for endpoint, (unit, wt, vals) in expected.items():
            cohort = cohorts[endpoint]
            self.assertEqual((cohort["unit"], cohort["wt"]), (unit, wt))
            self.assertEqual(cohort["variants"], dict(zip(("A17S", "S39T", "T105V"), vals)))
            condition = cohort["conditions"]
            self.assertEqual((condition["substrate_id"], condition["temperature_c"], condition["ph"],
                              condition["duration_minutes"]), ("CHEBI:18411", 60, 5.5, 5))
        alternate = FIXTURES / "enzyme_activity/q72lf2"
        prospective = json.loads((alternate / "measurements.json").read_bytes())
        self.assertEqual(prospective["assay_sha256"], hashlib.sha256((alternate / "assay.json").read_bytes()).hexdigest())
        self.assertEqual(prospective["cohorts"], [])

    def check_scientific_results(self, reports, inputs):
        panel = json.loads(inputs["panel"].read_bytes())
        panel_hash = hashlib.sha256(inputs["panel"].read_bytes()).hexdigest()
        assay_hash = hashlib.sha256(inputs["assay"].read_bytes()).hexdigest()
        direct = json.loads((FIXTURES / "enzyme_activity/catapro_author_reference.json").read_bytes())
        catpred = json.loads((FIXTURES / "enzyme_activity/catpred_author_reference.json").read_bytes())
        dltkcat = json.loads((FIXTURES / "enzyme_activity/dltkcat_author_reference.json").read_bytes())
        reference_logs = {
            DLTKCAT: {k: {"kcat": v} for k, v in dltkcat["scores"]["P26208"]["60"].items()},
            CATAPRO: direct["native_log10_predictions"]["P26208"],
            CATPRED: {k: {"kcat": r["kcat_log10"], "Km": r["km_log10"],
                          "kcat_over_Km": math.log10(r["kcat_over_Km"])} for k, r in catpred["rows"]["P26208"].items()},
        }
        units = {"kcat": "s^-1", "Km": "mM", "kcat_over_Km": "mM^-1 s^-1"}
        for method, report in reports.items():
            self.assertEqual(report["parent_id"], "P26208")
            self.assertEqual(report["panel_sha256"], panel_hash)
            self.assertEqual(report["assay_sha256"], assay_hash)
            self.assertEqual(report["sequence_sha256"], panel["sequence_sha256"])
            if method != REVIEW:
                self.assertEqual(report["n_scored"], len(panel["variants"]))
                expected_endpoints = {"kcat"} if method == DLTKCAT else {"kcat", "Km", "kcat_over_Km"}
                self.assertEqual(report["units"], {e: units[e] for e in expected_endpoints})
                expected_conditions = ["temperature_c"] if method == DLTKCAT else []
                self.assertEqual(report["conditioned_on"], expected_conditions)
                self.assertEqual(report["substrate_id"], "CHEBI:18411")
                self.assertEqual((report["temperature_c"], report["ph"], report["duration_minutes"]), (60, 5.5, 5))
                rows = {r["id"]: r for r in report["rows"]}
                self.assertEqual(set(rows), {"WT", *(v["id"] for v in panel["variants"])})
                wt = rows["WT"]["values"]
                reference = reference_logs[method]
                self.assertEqual(set(reference), set(rows))
                for key, original in reference.items():
                    self.assertEqual(set(original), expected_endpoints)
                    current = rows[key]
                    for endpoint, native_log10 in original.items():
                        predicted = current["values"][endpoint]
                        self.assertAlmostEqual(math.log10(predicted), native_log10,
                                               delta=1e-4)
                        self.assertAlmostEqual(current["log2_ratio_to_wt"][endpoint],
                                               math.log2(predicted / wt[endpoint]), places=6)
        self.assertEqual(reports[REVIEW]["n_variants"], len(panel["variants"]))
        review = reports[REVIEW]
        self.assertEqual(review["n_observed_variants"], 3)
        measurements = json.loads(inputs["measurements"].read_bytes())
        observed = {c["endpoint"]: c for c in measurements["cohorts"]}
        rows = {r["id"]: r for r in review["rows"]}
        ids = [r["id"] for r in panel["variants"]]
        self.assertEqual(set(rows), set(ids))
        self.assertEqual({c["endpoint"] for c in review["cohorts"]}, observed.keys())
        for cohort in review["cohorts"]:
            endpoint = cohort["endpoint"]
            source = observed[endpoint]
            mutant_ids = list(source["variants"])
            changes = [math.log2(source["variants"][key] / source["wt"]) for key in mutant_ids]
            self.assertEqual(set(cohort["missing_ids"]), set(ids) - set(mutant_ids))
            self.assertEqual(cohort["n_paired"], len(mutant_ids))
            for key, change in zip(mutant_ids, changes):
                self.assertAlmostEqual(cohort["observed_log2_ratio_to_wt"][key], change)
            expected_methods = SCORERS if endpoint == "kcat" else (CATAPRO, CATPRED)
            self.assertEqual(set(cohort["by_method"]), set(expected_methods))
            baseline = cohort["wt_baseline"]
            self.assertIsNone(baseline["spearman"]["rho"])
            self.assertAlmostEqual(baseline["mean_absolute_log2_error"], sum(abs(x) for x in changes) / len(changes))
            for method, matched in cohort["by_method"].items():
                predicted = [rows[key]["activity_log2_ratio_to_wt"][method][endpoint] for key in mutant_ids]
                self.assertEqual(matched["n_paired"], len(mutant_ids))
                self.assertEqual(matched["spearman"]["n"], len(mutant_ids))
                actual_rho = matched["spearman"]["rho"]
                if len(set(predicted)) > 1 and len(set(changes)) > 1:
                    self.assertAlmostEqual(actual_rho, correlation(average_ranks(predicted), average_ranks(changes)))
                else:
                    self.assertIsNone(actual_rho)
                self.assertAlmostEqual(matched["mean_absolute_log2_error"],
                                       sum(abs(a - b) for a, b in zip(predicted, changes)) / len(changes))
                expected_correct = sum((a > 0) == (b > 0) and (a < 0) == (b < 0)
                                       for a, b in zip(predicted, changes))
                self.assertEqual(matched["n_direction_correct"], expected_correct)

    def check_assay_mismatch(self, reports, inputs):
        packages = ROOT / "gx-h/plugins/installed"
        activity = packages / "org.gx.glycosidase-activity/1.0.0"
        stability = packages / "org.gx.glycosidase-stability/1.0.0"
        check = runpy.run_path(str(activity / "job-scripts/review.py"))["review"]
        spearman = runpy.run_path(str(stability / "job-scripts/compare.py"))["spearman"]
        labels = json.loads(inputs["measurements"].read_bytes())
        labels["cohorts"][0]["conditions"]["temperature_c"] = 70
        with self.assertRaisesRegex(ValueError, "temperature|conditions"):
            check([reports[method] for method in SCORERS], json.loads(inputs["stability"].read_bytes()), labels,
                  json.loads((stability / "parents.json").read_bytes()),
                  json.loads((activity / "substrates.json").read_bytes()), spearman)


if __name__ == "__main__":
    unittest.main()
