"""Read natural-enzyme assay evidence through real, offline GX Jobs."""
from contextlib import closing, contextmanager
import json
import os
import runpy
from pathlib import Path
import tempfile
import unittest

from acceptance.science_capabilities.recipe_reuse import lead
from acceptance.science_plugins.enzyme_mining.jobs import ROOT, dispatch, read_report, wait_outputs
from acceptance.science_plugins.test_mpnn_job_path import cli
from gx_core.artifacts import ArtifactService
from gx_core.native_release import native_state
from gx_core.p0 import capability_views, v6_goal
from gx_core.persistence import store


THERMAL = "enzyme-thermal-evidence@1"
EZHIT = "enzyme-ezhit@1"
CONDITIONS = {"target_temperature_c": 60, "ph": 6.0}
COUNTS = ("n_candidates", "n_sequence_supported", "n_accession_supported")
ASSETS = ROOT / "gx-h" / "var" / "science-assets"
READER = ROOT / "gx-h/plugins/installed/org.gx.enzyme-thermal/1.0.0"


@contextmanager
def controlled_study(key, question, inputs, methods):
    with tempfile.TemporaryDirectory(dir=os.environ.get("GX_ENZYME_JOB_WORK")) as tmp:
        work = Path(tmp)
        state = work / "state"
        files = []
        for role, data in inputs.items():
            path = work / f"{role}.json"
            path.write_text(json.dumps(data))
            files.append({"role": role, "path": str(path)})
        packages = ["org.gx.enzyme-thermal@1.0.0"]
        if EZHIT in methods:
            packages.append("org.gx.enzyme-ezhit@1.0.0")
            environment = cli(ROOT, "science-env", "register", "--state", state, "--env-id", "enzyme-ezhit-cpu")
            if "HEALTHY" not in str(environment):
                raise AssertionError(environment)
        grant = work / "goal.json"
        grant.write_text(json.dumps({
            "project": key, "research_effort": "deep", "research_modules": [],
            "capabilities": methods, "plugins": packages, "input_files": files,
            "run_budget": {"job_submissions": len(methods), "cpu_seconds": 12000, "worker_tasks": 4,
                           "tokens": 80000, "api_calls": 4, "gpu_jobs": 0, "gpu_minutes": 0},
        }))
        run = cli(ROOT, "start", "--state", state, "--run-key", key, "--goal-config", grant, "--goal", question)["run_id"]
        with native_state(state), closing(store.open_store(state / "gx.db")) as db:
            raw = db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0]
            yield db, run, state, {row["role"]: row for row in json.loads(raw)["files"]}


def evidence_rows(db, output):
    data = ArtifactService(db).read_bytes(output["artifact_ref"], expected_sha256=output["sha256"])
    return [json.loads(line) for line in data.splitlines()]


def branch(job_count):
    return {"op": "open_branch", "branch": "local:conditions",
            "hypothesis": "The archive records a matching assay for a selected natural enzyme.",
            "alternative": "The selected proteins lack measurements at the requested setpoint.",
            "method_family": "Natural enzyme activity at stated assay conditions",
            "discriminating_observation": "Compare identity, measured quantity, reaction and assay conditions.",
            "stop_condition": "Read observations for every selected candidate.",
            "budget_limits": {"job_submissions": job_count, "cpu_seconds": 12000}}


class EnzymeThermalEvidence(unittest.TestCase):
    def test_ordinary_question_offers_temperature_evidence(self):
        from acceptance.harness_refactor.catalog.test_open_discovery import OpenDiscovery

        fixture = OpenDiscovery()
        self.addCleanup(fixture.doCleanups)
        study, _ = fixture.admit("Can a natural enzyme hydrolyze trehalose at a specified temperature?")
        self.assertIn(THERMAL, capability_views.goal_options(fixture.inputs))
        self.assertEqual(capability_views.current(study.conn, study.run_id)["active"], {})

    @unittest.skipUnless(os.environ.get("GX_ASH_PROJ_ROOT"), "Set GX_ASH_PROJ_ROOT for mounted model and assay data")
    def test_ezhit_report_is_the_thermal_job_input(self):
        panel = ["P32356", "Q2V2P4"]
        inputs = {"query": {"rhea_id": 32676, "accessions": panel, "top_k": 2}, "conditions": CONDITIONS}
        question = "Do the ranked candidates have measured activity at 60 °C and pH 6?"
        with controlled_study("thermal-handoff", question, inputs, [EZHIT, THERMAL]) as (db, run, state, material):
            query = material["query"]["artifact_ref"]
            conditions = material["conditions"]["artifact_ref"]
            dispatch(db, run, state, [
                branch(2),
                {"op": "add_node", "node": "local:rank", "branch": "local:conditions", "capability": EZHIT,
                 "inputs": [query], "parameters": {}, "depends_on": [],
                 "question": "What is the trehalose reaction compatibility of these two proteins?"},
                {"op": "add_node", "node": "local:assays", "branch": "local:conditions", "capability": THERMAL,
                 "inputs": ["local:rank", conditions], "input_ports": [{"index": 0, "output": "report.json"}],
                 "parameters": {}, "depends_on": ["local:rank"],
                 "question": "What published observations support activity at the attached assay conditions?"},
            ], "Follow the named model report into a condition-specific measurement lookup.")
            jobs = wait_outputs(db, run, [EZHIT, THERMAL])
            producer, consumer = jobs[EZHIT], jobs[THERMAL]
            ranked = producer["outputs"]["report.json"]
            consumed = {row["role"]: row for row in consumer["proof"]["admission"]["inputs"]}
            for role, original in (("candidates", ranked), ("conditions", material["conditions"])):
                for field in ("artifact_ref", "sha256"):
                    self.assertEqual(consumed[role][field], original[field])
            ranked_candidates = read_report(db, ranked)["ranking"]
            report_output = consumer["outputs"]["report.json"]
            report = read_report(db, report_output)
            self.assertEqual(report["conditions"], CONDITIONS)
            self.assertEqual(report["rhea_id"], 32676)
            self.assertEqual(report["candidate_input_sha256"], ranked["sha256"])
            self.assertEqual(report["conditions_input_sha256"], material["conditions"]["sha256"])
            self.assertEqual(tuple(report[k] for k in COUNTS), (2, 0, 0))
            self.assertEqual({row["activity_support"] for row in report["candidates"]}, {"insufficient_evidence"})
            self.assertEqual([(r["accession"], r["sequence_sha256"]) for r in report["candidates"]],
                             [(r["accession"], r["sequence_sha256"]) for r in ranked_candidates])
            evidence_output = consumer["outputs"]["evidence.jsonl"]
            evidence = evidence_rows(db, evidence_output)
            self.assertEqual(report["evidence_sha256"], evidence_output["sha256"])
            self.assertTrue(all(row["accession"] in panel for row in evidence))
            self.assertTrue(any(row["measurement_kind"] == "temperature_optimum" and
                                row["activity_support"] == "context_only" for row in evidence))
            v6_goal.ensure_task(db, run)
            page = lead(db, run, state)("gx_read_artifact", {"ref": report_output["artifact_ref"],
                                                             "endpoint_offset": 0})
            endpoints = {row["id"]: row for row in page["endpoint_rows"]}
            for metric in COUNTS:
                self.assertEqual(int(endpoints[metric]["value"].split()[0]), report[metric])
            if target := os.environ.get("GX_THERMAL_JOB_RECEIPT"):
                Path(target).write_text(json.dumps({
                    "transport": "controlled native callbacks with detached CPU Jobs", "run_id": run,
                    "methods": {key: {"job_id": item["proof"]["job_id"],
                                      "admission_sha256": item["proof"]["admission_hash"],
                                      "completion_sha256": item["proof"]["manifest_hash"]} for key, item in jobs.items()},
                    "admitted_inputs": consumed, "rhea_id": report["rhea_id"], "conditions": report["conditions"],
                    "report_output": report_output, "evidence_output": evidence_output, "evidence_rows": len(evidence),
                    "candidates": report["candidates"],
                    "read_endpoints": {key: {"key": endpoints[key]["key"], "value": endpoints[key]["value"]}
                                       for key in COUNTS},
                }, indent=2, sort_keys=True) + "\n")

    @unittest.skipUnless(os.environ.get("GX_ASH_PROJ_ROOT"), "Set GX_ASH_PROJ_ROOT for the assay archives")
    def test_measured_maltose_control_and_unmatched_conditions(self):
        candidate = {"accession": "Q72LF2", "sequence_sha256":
                     "9c2ac69a59b442aa7fadbc340445697847c19d95dd3caad6033ab3d0e78c0f5c"}
        conditions = {"target_temperature_c": 70, "ph": 7}
        inputs = {"candidates": {"schema": "gx.enzyme_candidates/1", "rhea_id": 68797, "candidates": [candidate]},
                  "conditions": conditions}
        question = "Which measured rates support maltose hydrolysis by Q72LF2 at 70 °C and pH 7?"
        with controlled_study("maltose-assay-control", question, inputs, [THERMAL]) as (db, run, state, material):
            dispatch(db, run, state, [branch(1), {
                "op": "add_node", "node": "local:assays", "branch": "local:conditions", "capability": THERMAL,
                "inputs": [material[role]["artifact_ref"] for role in ("candidates", "conditions")],
                "parameters": {}, "depends_on": [], "question": question,
            }], "Check the published maltose turnover and its preparation.")
            job = wait_outputs(db, run, [THERMAL])[THERMAL]
            report_output = job["outputs"]["report.json"]
            report = read_report(db, report_output)
            self.assertEqual(tuple(report[k] for k in COUNTS), (1, 0, 1))
            self.assertEqual((report["rhea_id"], report["conditions"]), (68797, conditions))
            summary, = report["candidates"]
            self.assertEqual(summary["sequence_sha256"], candidate["sequence_sha256"])
            self.assertEqual(summary["reference_sequence_check"], "matches_reference_sequence")
            self.assertEqual(summary["activity_support"], "wild_type_accession")
            assay_rows = evidence_rows(db, job["outputs"]["evidence.jsonl"])
            kcat = {(r["source"], r["source_record_id"]): r for r in assay_rows if r["measurement_kind"] == "kcat"}
            sabio, catlog = kcat["SABIO-RK", "36304"], kcat["CatLog", "4e5fdf227c5df6c2"]
            for row in (sabio, catlog):
                self.assertEqual((float(row["value"]), row["unit"], str(row["pmid"])), (22.0, "s^(-1)", "18223075"))
                self.assertEqual((row["temperature_c"], row["ph"]), (70, 7))
                self.assertFalse(row["sequence_verified"])
            self.assertEqual(sabio["activity_support"], "wild_type_accession")
            self.assertEqual(sabio["reaction_identity"], "substrate_hydrolysis_only")
            self.assertEqual(catlog["activity_support"], "preparation_only")

            # Exercise the production classifier on the Job's original archived observations.
            # Only the requested conditions or the submitted identity change across these controls.
            assess = runpy.run_path(str(READER / "job-scripts/lookup.py"))["assess_candidate"]
            cases = [
                ("ph_mismatch", candidate, {**conditions, "ph": 6}, "insufficient_evidence"),
                ("temperature_mismatch", candidate, {**conditions, "target_temperature_c": 65}, "insufficient_evidence"),
                ("hold_requested", candidate, {**conditions, "hold_minutes": 30}, "wild_type_accession"),
                ("reference_mismatch", {**candidate, "sequence_sha256": "0" * 64}, conditions, "preparation_only"),
            ]
            checks = {}
            for case, identity, requested, expected in cases:
                with self.subTest(case=case):
                    result = assess(identity, requested, [dict(row) for row in assay_rows])
                    self.assertEqual(result["activity_support"], expected)
                    self.assertEqual(result["n_matching_hold_observations"], 0)
                    if case == "reference_mismatch":
                        self.assertEqual(result["reference_sequence_check"], "reference_sequence_mismatch")
                    checks[case] = {"activity_support": result["activity_support"],
                                    "matching_hold_observations": result["n_matching_hold_observations"]}
            if target := os.environ.get("GX_THERMAL_CONTROL_REPORT"):
                original = ArtifactService(db).read_bytes(report_output["artifact_ref"],
                                                          expected_sha256=report_output["sha256"])
                Path(target).write_bytes(original)
            if target := os.environ.get("GX_THERMAL_CONTROL_RECEIPT"):
                proof = job["proof"]
                fields = ("source", "source_record_id", "value", "unit", "substrate", "temperature_c", "ph",
                          "attribution", "construct", "sequence_verified", "activity_support", "pmid")
                Path(target).write_text(json.dumps({
                    "transport": "controlled native callback with a detached CPU Job", "run_id": run,
                    "method": THERMAL, "job_id": proof["job_id"], "admission_sha256": proof["admission_hash"],
                    "completion_sha256": proof["manifest_hash"], "report": report_output,
                    "evidence": job["outputs"]["evidence.jsonl"], "candidate": candidate,
                    "rhea_id": report["rhea_id"], "conditions": report["conditions"], "sources": report["sources"],
                    "counts": {key: report[key] for key in COUNTS}, "source_observations": [
                        {key: row[key] for key in fields} for row in (sabio, catlog)],
                    "reaction_evidence": sabio["reaction_identity"], "controls_on_saved_observations": checks,
                }, indent=2, sort_keys=True) + "\n")

    @unittest.skipUnless(os.environ.get("GX_ASH_PROJ_ROOT"), "Set GX_ASH_PROJ_ROOT for the BRENDA snapshot")
    def test_reported_heat_exposure_preserves_the_separate_readout(self):
        records = runpy.run_path(str(READER / "thermal_stability.py"))["search"](
            ASSETS / "brenda-thermal/brenda_2026_1.json.tar.gz", 32676, ["A1XBT9"])["A1XBT9"]
        hold, = [row for row in records if row["source_record_id"] == "3.2.1.28/temperature_stability/52"]
        self.assertEqual((hold["hold_temperature_c"], hold["hold_minutes"], hold["hold_ph"]), (80, 10, 6.5))
        self.assertEqual((hold["residual_percent"], hold["residual_relation"]), (50, "="))
        self.assertIn("16944251", hold["pmids"])
        self.assertIsNone(hold["temperature_c"])
        self.assertFalse(hold["activity_at_assay_temperature"])
        # Reference digest from CatLog record 4cd4a573e802bcd0 for A1XBT9.
        candidate = {"accession": "A1XBT9", "sequence_sha256":
                     "2c50204bf3e14baaff152ba1356d07fc85775eb047a863f67ab095fefb41fa17"}
        assess = runpy.run_path(str(READER / "job-scripts/lookup.py"))["assess_candidate"]
        conditions = {"target_temperature_c": 80, "hold_minutes": 10, "ph": 6.5}
        for ph, matches in ((6.5, 1), (7, 0)):
            with self.subTest(ph=ph):
                outcome = assess(candidate, {**conditions, "ph": ph}, [dict(row) for row in records])
                self.assertEqual(outcome["activity_support"], "insufficient_evidence")
                self.assertEqual(outcome["n_matching_hold_observations"], matches)


if __name__ == "__main__":
    unittest.main()
