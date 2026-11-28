"""Archive five supplied sensor identities, then verify outcomes from two real batch calculations."""
import csv
from decimal import Decimal
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from acceptance.release_runtime import provision_runtime
from acceptance.harness_refactor.modules import research_study
from gx_core import config, contracts
from gx_core.capabilities import manifest as capabilities
from gx_core.p0 import candidate_cohort, v621_metrics, v62_outputs
from gx_core.plugins import cli as plugin_cli
from gx_core.plugins.catalog import package_digest

HERE = Path(__file__).resolve().parent
PRODUCT = HERE.parents[2]
METER = "archived-voltmeter@1"
PUBLISH = "candidate-cohort@1"


def install_release(case, directory, *, stage_modes=None):
    package = directory / "deployment"
    release = package / "gx-h"
    release.mkdir(parents=True)
    provision_runtime(PRODUCT, package)
    for name in ("contracts", "adapters", "runtime", "workflows"):
        (release / name).symlink_to(config.HARNESS_ROOT / name, target_is_directory=True)
    shutil.copytree(config.HARNESS_ROOT / "gx_core", release / "gx_core", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(config.CONFIG_DIR, release / "config")
    (package / "bin").mkdir()
    shutil.copy2(PRODUCT / "bin/gx-p0", package / "bin/gx-p0")
    catalog = release / "config/workflow_packages.json"
    catalog.write_text(json.dumps({**json.loads(catalog.read_bytes()), "plugins": []}))
    fixture = directory / "meter-package"
    shutil.copytree(HERE / "measured_fixture", fixture)
    if stage_modes:
        (fixture / "stage_modes.json").write_text(json.dumps(stage_modes))
    method_path = fixture / "method.json"
    method = json.loads(method_path.read_bytes())
    fields = {}
    for slot in range(4):
        row = f"/rows/{slot}"
        fields[f"error_{slot}"] = {"reader": "json/1", "op": "decimal/1", "pointer": row + "/error",
            "unit": "mV", "places": 3, "scope": {"input_sha256": "/input_sha256", "cohort_stage": "/cohort_stage",
                                                "record_id": row + "/record_id", "member_key": row + "/member_key"}}
    method["manifest"]["outputs"][0]["metric_specs"] = fields
    method_path.write_text(json.dumps(method))
    for source in (fixture, config.HARNESS_ROOT / "plugins/installed/org.gx.candidate-cohort/1.0.0"):
        plugin_cli._install(source, package_digest(source), release / "plugins/installed", catalog)
    for owner, key, value in [(config, "HARNESS_ROOT", release), (config, "CONFIG_DIR", release / "config"),
                              (contracts, "HARNESS_ROOT", release), (capabilities, "HARNESS_ROOT", release),
                              (research_study, "PRODUCT", package)]:
        case.enterContext(patch.object(owner, key, value))
    return package / "bin/gx-p0"


class MeasuredArchive(unittest.TestCase):
    def test_verified_rows_match_exact_records_and_do_not_credit_imported_labels(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cli = install_release(self, directory)
        study_dir = directory / "study"
        samples = PRODUCT / "examples/v61-sensor-calibration/measurements.csv"
        with samples.open(newline="") as stream:
            pairs = list(csv.DictReader(stream))
        records = [{"record_id": f"sample-{index}", "technical_status": "succeeded", "scientific_status": "positive",
                    "member": {"monomers": [{"symbol": f"sensor-row-{index}", "stereochemistry": "fixture"}],
                               "closure": {"kind": "head_tail"}}} for index in range(1, 6)]
        batch = directory / "supplied.json"
        batch.write_text(json.dumps({"schema": "gx.cohort-records/1", "stage": "supplied",
                                     "route": "voltmeter", "records": records}))
        settings = {"research_modules": [], "research_effort": "quick", "capability_collections": [],
                    "plugins": ["org.gx.candidate-cohort@1.0.0", "org.example.archived-voltmeter@1.0.0"],
                    "capabilities": [PUBLISH, METER], "input_files": [{"path": str(batch), "role": "batch"},
                                                                    {"path": str(samples), "role": "samples"}]}
        stages = ["signed", "absolute"]
        with research_study.ResearchStudy(study_dir, spec_updates=settings) as s:
            raw, csv_ref = s.materials
            branch = {"op": "open_branch", "branch": "local:archive", "hypothesis": "Sensor errors overlap by stage.",
                      "alternative": "Different archive samples were measured.", "method_family": "voltage calibration",
                      "discriminating_observation": "Match each voltage measurement to the admitted archive record.",
                      "stop_condition": "Stop once the selected batches are compared.",
                      "budget_limits": {"job_submissions": 3, "cpu_seconds": 180}}
            ops = [branch, {"op": "add_node", "branch": "local:archive", "node": "local:labels", "capability": PUBLISH,
                            "inputs": [raw], "parameters": {}, "question": "Which records were supplied?"}]
            for stage in stages:
                archived = stage == "absolute"
                op = {"op": "add_node", "branch": "local:archive", "node": "local:" + stage, "capability": METER,
                      "parameters": {"cohort_stage": stage}, "inputs": ["local:labels" if archived else raw, csv_ref],
                      "question": "What voltage errors were measured in the selected records?"}
                if archived:
                    op.update(depends_on=["local:labels"], input_ports=[{"index": 0, "output": "cohort-batch.json"}])
                ops.append(op)
            receipt = s.call(s.lead, "gx_decide_revision", {"decision": {"ops": ops,
                "rationale": "Archive the supplied labels and calculate voltage errors independently from recorded samples.",
                "evidence_refs": [raw, csv_ref]}}, "measure")
            nodes = {name: s.settle(receipt["aliases"]["local:" + name]) for name in ("labels", *stages)}
            run = s.run_id
            publications = {}
            for name in ("labels", *stages):
                publication, = v62_outputs.published_outputs(s.conn, run, nodes[name]["job_id"])
                publications[name] = publication
                readings = v621_metrics.from_output(s.conn, run, publication["artifact_ref"])
                if name == "labels":
                    self.assertEqual(readings, [])
                    continue
                self.assertEqual(len(readings), 4)
                numeric = [r for r in readings if r["schema"] == v621_metrics.SCHEMA]
                self.assertEqual(len(numeric), 3)
                self.assertEqual([r["metric_id"] for r in readings if r["schema"] == v621_metrics.MISSING], ["error_3"])
                for measurement in numeric:
                    scope = measurement["scope"]
                    source_row = pairs[int(scope["record_id"].removeprefix("sample-")) - 1]
                    expected = Decimal(source_row["reading_mV"]) - Decimal(source_row["reference_mV"])
                    if name == "absolute":
                        expected = abs(expected)
                    self.assertLess(abs(Decimal(measurement["raw_value"]) - expected), Decimal("1e-12"))
                    self.assertEqual(measurement["unit"], "mV")
                    self.assertEqual(scope["cohort_stage"], name)
            self.assertEqual(len(s.rows("SELECT job_id FROM jobs WHERE run_id=?", run)), 3)
            report = candidate_cohort.report(s.conn, run, stages=stages)
            self.assertTrue("measured" in report, f"The original report exposes only {sorted(report)}")
            self.assertEqual(report["reported"]["distinct_members"], 5)
            measured = report["measured"]
            self.assertEqual(measured["distinct_members"], 3)
            self.assertEqual({name: v["distinct_members"] for name, v in measured["stages"].items()},
                             {"signed": 2, "absolute": 2})
            self.assertEqual(measured["intersection"], {"stages": stages, "distinct_members": 1})
            self.assertEqual((measured["metric_count"], measured["excluded_count"]), (4, 4))
            supplied_only = candidate_cohort.report(s.conn, run, stages=stages, filter_stage="supplied")
            self.assertEqual(set(supplied_only["outcomes"]["counts"].values()), {0})
            observed = {(r["stage"], r["record_id"]): r for r in measured["observations"]}
            self.assertEqual(set(observed), {("signed", "sample-1"), ("signed", "sample-2"),
                                             ("absolute", "sample-2"), ("absolute", "sample-3")})
            for (stage, record_id), reading in observed.items():
                pair = pairs[int(record_id.removeprefix("sample-")) - 1]
                expected = Decimal(pair["reading_mV"]) - Decimal(pair["reference_mV"])
                expected = abs(expected) if stage == "absolute" else expected
                self.assertLess(abs(Decimal(str(reading["value"])) - expected), Decimal("1e-12"))
                self.assertEqual(reading["unit"], "mV")
                expected_ref = publications["labels"]["artifact_ref"] if stage == "absolute" else raw
                self.assertEqual(reading["source_input"]["artifact_ref"], expected_ref)
                self.assertEqual(reading["job_id"], nodes[stage]["job_id"])

        cold = subprocess.run([sys.executable, "-B", str(cli), "cohort", "--state", str(study_dir / "state"),
                               "--run-id", run, "--stage", stages[0], "--stage", stages[1], "--members"],
                              env={**os.environ, "GX_CODEX_OFFLINE": "1"}, text=True, capture_output=True, timeout=30)
        self.assertEqual(cold.returncode, 0, cold.stderr)
        self.assertEqual(json.loads(cold.stdout), report)
        if target := os.environ.get("GX_MEASURED_RECEIPT"):
            Path(target).write_text(json.dumps({"run_id": run, "cold_cli_equal": True,
                "jobs": {name: {**publications[name], "job_id": row["job_id"]} for name, row in nodes.items()},
                "decimal_recalculation_tolerance_mV": "1e-12", "report": report}, indent=2) + "\n")
