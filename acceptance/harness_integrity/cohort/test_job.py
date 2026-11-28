"""Public numerical archive labels, artificial directed rings, and one local Job per supplied batch."""
import csv
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from gx_core.artifacts import ArtifactService
from gx_core.p0 import manifest, v6_jobs, v62_outputs

PRODUCT = Path(__file__).resolve().parents[3]
METHOD = "candidate-cohort@1"


def tagged_records():
    # Instrument reference voltages supply identifiers only. Ring placement, tags and statuses are fixtures.
    with (PRODUCT / "examples/v61-sensor-calibration/measurements.csv").open(newline="") as source:
        symbols = list(dict.fromkeys("label-" + row["reference_mV"] for row in csv.DictReader(source)))
    a, b, c = ({"symbol": symbol, "stereochemistry": "a"} for symbol in symbols[:3])

    def row(key, ordered, technical="succeeded", scientific="positive"):
        return {"record_id": key, "member": {"monomers": ordered, "closure": {"kind": "head_tail"}},
                "technical_status": technical, "scientific_status": scientific}

    first = [row("first-original", [a, b, c]), row("first-rotated", [b, c, a]),
             row("first-reverse", [c, b, a], scientific="negative")]
    second = [row("second-rotated", [c, a, b], "failed", "unassessed"),
              row("second-alternate-tag", [a, b, {**c, "stereochemistry": "b"}], scientific="negative")]
    malformed = [row("bad-conclusion", [a, b, c], "failed", "negative")]
    return [{"schema": "gx.cohort-records/1", "route": route, "stage": stage, "records": records}
            for route, stage, records in (("alpha", "first", first), ("beta", "second", second),
                                         ("invalid", "invalid", malformed))]


def prepare_study(path, batches):
    paths = []
    for batch in batches:
        target = path / (batch["route"] + ".json")
        target.write_text(json.dumps(batch))
        paths.append({"path": str(target), "role": "records"})
    return ResearchStudy(path, spec_updates={"plugins": ["org.gx.candidate-cohort@1.0.0"],
                                            "capabilities": [METHOD], "input_files": paths})


def submit(study):
    branch = {"op": "open_branch", "branch": "local:archive", "hypothesis": "The stages share archive records.",
              "alternative": "The stages contain disjoint records.", "method_family": "archival accounting",
              "discriminating_observation": "Count distinct records in the stage intersection.",
              "stop_condition": "Stop after accounting for each input batch.",
              "budget_limits": {"job_submissions": len(study.materials), "cpu_seconds": 120 * len(study.materials)}}
    ops = [branch]
    for ref in study.materials:
        route = ArtifactService(study.conn).read_json(ref)["route"]
        ops.append({"op": "add_node", "branch": "local:archive", "node": "local:" + route, "capability": METHOD,
                    "inputs": [ref], "parameters": {}, "question": "What members occur in this deposited batch?"})
    decision = {"decision": {"rationale": "Use each supplied batch to account for the observed stage memberships.",
                             "evidence_refs": study.materials, "ops": ops}}
    answer = study.call(study.lead, "gx_decide_revision", decision, "archive-cohorts")
    return decision, answer


class CohortJobs(unittest.TestCase):
    def test_published_batches_overlap_replay_and_cold_recovery(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            batches = tagged_records()[:2]
            with prepare_study(root, batches) as s:
                from gx_core.p0 import candidate_cohort
                decision, receipt = submit(s)
                self.assertEqual(s.call(s.lead, "gx_decide_revision", decision, "archive-cohorts"), receipt)
                outputs = {}
                for batch in batches:
                    route = batch["route"]
                    node = s.settle(receipt["aliases"]["local:" + route])
                    job = node["job_id"]
                    output, = v62_outputs.published_outputs(s.conn, s.run_id, job)
                    self.assertEqual((output["output_name"], output["kind"], output["nature"]),
                                     ("cohort-batch.json", "candidate_cohort", "analysis"))
                    proof = manifest.validate_evidence(s.conn, run_id=s.run_id, job_id=job,
                                                       artifact_ref=output["artifact_ref"])
                    data = manifest.read_manifest(s.conn, job)
                    self.assertEqual(proof["sha256"], output["sha256"])
                    self.assertEqual(data["completion"]["status"], "SUCCEEDED")
                    outputs[route] = {**output, "job_id": job, "source_inputs": data["admission"]["inputs"]}
                stages = ["first", "second"]
                report = candidate_cohort.report(s.conn, s.run_id, stages=stages)
                self.assertEqual(report["measured"]["distinct_members"], 0)
                self.assertEqual(report["measured"]["metric_count"], 0)
                reported = report["reported"]
                self.assertEqual(reported["distinct_members"], 3)
                self.assertEqual(reported["intersection"]["stages"], stages)
                self.assertEqual(reported["intersection"]["distinct_members"], 1)
                first, second = (reported["stages"][stage] for stage in stages)
                self.assertEqual([first["distinct_members"], second["distinct_members"]], [2, 2])
                self.assertEqual(first["technical_status"]["succeeded"], 2)
                self.assertEqual(first["scientific_status"]["positive"], 1)
                self.assertEqual(first["scientific_status"]["negative"], 1)
                self.assertEqual(second["technical_status"]["failed"], 1)
                self.assertEqual(second["technical_status"]["succeeded"], 1)
                self.assertEqual(second["scientific_status"]["negative"], 1)
                self.assertEqual(second["scientific_status"]["unassessed"], 1)

                by_id = {}
                for member in reported["members"]:
                    for item in member["provenance"]:
                        name, origin = item["record_id"], outputs[item["route"]]
                        self.assertNotIn(name, by_id)
                        by_id[name] = member["member_key"]
                        for key in ("job_id", "artifact_ref", "sha256", "nature"):
                            self.assertEqual(item[key], origin[key])
                        expected_input, = origin["source_inputs"]
                        pin, = item["source_inputs"]
                        for key in ("role", "artifact_ref", "sha256", "bytes"):
                            self.assertEqual(pin[key], expected_input[key])
                self.assertEqual(set(by_id), {record["record_id"] for batch in batches for record in batch["records"]})
                self.assertEqual(by_id["first-original"], by_id["first-rotated"])
                self.assertEqual(by_id["first-original"], by_id["second-rotated"])
                self.assertEqual(len({by_id["first-original"], by_id["first-reverse"], by_id["second-alternate-tag"]}), 3)
                run = s.run_id

            invocation = [sys.executable, "-B", str(PRODUCT / "bin/gx-p0"), "cohort", "--state", str(root / "state"),
                          "--run-id", run, "--stage", "first", "--stage", "second", "--members"]
            cli = subprocess.run(invocation, text=True, capture_output=True, timeout=30,
                                 env={**os.environ, "GX_CODEX_OFFLINE": "1"})
            self.assertEqual(cli.returncode, 0, cli.stderr)
            self.assertEqual(json.loads(cli.stdout), report)
            with ResearchStudy(root, reopen=True) as cold:
                self.assertEqual(cold.run_id, run)
                self.assertEqual(candidate_cohort.report(cold.conn, run, stages=stages), report)
                self.assertEqual(candidate_cohort.report(cold.conn, run, stages=stages), report)
                self.assertEqual(len(cold.rows("SELECT job_id FROM jobs WHERE run_id=?", run)), 2)
                self.assertEqual(len(cold.rows("SELECT node_id FROM v6_nodes WHERE run_id=?", run)), 2)
                if target := os.environ.get("GX_COHORT_JOB_RECEIPT"):
                    Path(target).write_text(json.dumps({"run_id": run, "transport": "controlled native callbacks",
                        "jobs": outputs, "report": report, "cold_replay_equal": True, "public_cli_equal": True}, indent=2) + "\n")

    def test_failed_technical_measurement_cannot_record_a_negative_finding(self):
        with tempfile.TemporaryDirectory() as temp, prepare_study(Path(temp), tagged_records()[2:]) as s:
            from gx_core.p0 import candidate_cohort
            _, receipt = submit(s)
            node = receipt["aliases"]["local:invalid"]
            until = time.monotonic() + 30
            while time.monotonic() < until:
                v6_jobs.advance(s.conn, s.run_id)
                row, = s.rows("SELECT job_id,status FROM v6_nodes WHERE node_id=?", node)
                if row["status"] in v6_jobs.NODE_TERMINAL:
                    break
                time.sleep(.04)
            self.assertEqual(row["status"], "FAILED", row)
            self.assertIsNotNone(row["job_id"])
            self.assertEqual(manifest.read_manifest(s.conn, row["job_id"])["completion"]["status"], "FAILED")
            self.assertEqual(v62_outputs.published_outputs(s.conn, s.run_id, row["job_id"]), [])
            report = candidate_cohort.report(s.conn, s.run_id)
            self.assertEqual(report["reported"]["distinct_members"], 0)
            self.assertEqual(report["reported"]["members"], [])
            self.assertEqual(report["measured"]["distinct_members"], 0)
            failed, = report["failed_jobs"]
            self.assertEqual((failed["job_id"], failed["status"]), (row["job_id"], "FAILED"))
            self.assertTrue(failed["logs"])
            self.assertEqual(failed["source_inputs"][0]["artifact_ref"], s.materials[0])
            self.assertEqual(report["reported"]["scientific_status"]["negative"], 0)
