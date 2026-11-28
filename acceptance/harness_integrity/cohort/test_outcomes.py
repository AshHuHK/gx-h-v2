"""Project independently issued instrument channels through a filter and two measurements."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from acceptance.harness_integrity.cohort.test_measured import HERE, METER, PRODUCT, PUBLISH, install_release
from acceptance.harness_refactor.modules import research_study
from gx_core import config
from gx_core.p0 import candidate_cohort
from gx_core.plugins import cli as plugin_cli
from gx_core.plugins.catalog import package_digest


class CohortOutcomes(unittest.TestCase):
    def test_independent_origins_and_non_nested_measured_sets(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        stages = ["interface_eval", "topology_refold"]
        cli = install_release(self, folder, stage_modes=dict(zip(stages, ["signed", "absolute"])))
        fixture = HERE / "channel_fixture"
        plugin_cli._install(fixture, package_digest(fixture), config.HARNESS_ROOT / "plugins/installed",
                            config.CONFIG_DIR / "workflow_packages.json")
        # These are arbitrary tiles on instrument panels. The bond-class strings are identity labels.
        north_tiles = [{"name": "ring", "pattern": "ABCDEF"}, {"name": "ring-plus-one", "pattern": "BCDEFA"},
            {"name": "side-13", "pattern": "ABCDEF", "ports": [1, 3], "type": "side-chain-link"},
            {"name": "disulfide-13", "pattern": "ABCDEF", "ports": [1, 3], "type": "disulfide"}]
        south_tiles = [{"name": "ring-plus-two", "pattern": "CDEFAB"},
            {"name": "side-14", "pattern": "ABCDEF", "ports": [1, 4], "type": "side-chain-link"},
            {"name": "disulfide-14", "pattern": "ABCDEF", "ports": [1, 4], "type": "disulfide"},
            {"name": "disulfide-31", "pattern": "ABCDEF", "ports": [3, 1], "type": "disulfide"}]
        plans = {"north": {"route": "north", "channels": list(range(1, 55)), "tiles": north_tiles},
                 "south": {"route": "south", "channels": [2, 3, 6, *range(21, 37)], "tiles": south_tiles}}
        errors = {f"sample-{i}": 1 if i % 2 else 9 for i in range(6, 55) if i % 11}
        errors.update({"sample-1": 1, "sample-2": 7, "sample-3": -2, "sample-5": 9})
        inputs = []
        for name, value in (
            *plans.items(), ("errors", errors),
        ):
            path = folder / (name + ".json")
            path.write_text(json.dumps(value))
            inputs.append({"path": str(path), "role": name})
        inputs.append({"path": str(PRODUCT / "examples/v61-sensor-calibration/measurements.csv"), "role": "samples"})
        # An unrelated archive genuinely measures two of the generated descriptors, under different local record IDs.
        shadow = {"schema": "gx.cohort-records/1", "route": "supplied", "stage": "calibration", "records": []}
        for index, channel in enumerate((4, 5, 1, 2, 3), start=1):
            shadow["records"].append({"record_id": f"sample-{index}", "technical_status": "succeeded",
                "scientific_status": "positive", "member": {"closure": {"kind": "head_tail"},
                "monomers": [{"symbol": f"sensor-row-{channel}", "stereochemistry": "fixture"}]}})
        shadow_file = folder / "shadow.json"
        shadow_file.write_text(json.dumps(shadow))
        inputs.append({"path": str(shadow_file), "role": "archive"})
        setup = {"research_modules": [], "research_effort": "quick", "capability_collections": [],
                 "plugins": ["org.example.channel-plan@1.0.0", "org.example.archived-voltmeter@1.0.0",
                             "org.gx.candidate-cohort@1.0.0"],
                 "capabilities": ["channel-plan@1", "channel-calibration@1", METER, PUBLISH], "input_files": inputs}
        folder_study = folder / "study"
        with research_study.ResearchStudy(folder_study, spec_updates=setup) as study:
            north, south, error_ref, samples, supplied = study.materials
            ops = []
            for name, material in (("north", north), ("south", south)):
                branch = "local:station-" + name
                ops.extend([{"op": "open_branch", "branch": branch, "hypothesis": f"The {name} plan supplies usable channels.",
                             "alternative": "Some channels are outside the calibrated range.", "method_family": "channel plans",
                             "discriminating_observation": "Evaluate the specified channel labels and available measurements.",
                             "stop_condition": "Stop after the declared channel checks.",
                             "budget_limits": {"job_submissions": 6, "cpu_seconds": 300}},
                            {"op": "add_node", "branch": branch, "node": "local:" + name, "capability": "channel-plan@1",
                             "inputs": [material], "parameters": {}, "question": "Which channels does this plan issue?"}])
            for name, cap, parent, extra in (("filter", "channel-calibration@1", "north", error_ref),
                    (stages[0], METER, "north", samples), (stages[1], METER, "filter", samples)):
                parent_node = "local:" + parent
                ops.append({"op": "add_node", "branch": "local:station-north", "node": "local:" + name, "capability": cap,
                            "inputs": [parent_node, extra], "depends_on": [parent_node],
                            "input_ports": [{"index": 0, "output": "channels.json"}],
                            "parameters": {} if name == "filter" else {"cohort_stage": name},
                            "question": "Evaluate the channel records in this batch."})
            ops.extend([{"op": "add_node", "branch": "local:station-south", "node": "local:supplied", "capability": PUBLISH,
                         "inputs": [supplied], "parameters": {}, "question": "Which labels appear in the supplied archive?"},
                        {"op": "add_node", "branch": "local:station-south", "node": "local:shadow", "capability": METER,
                         "inputs": ["local:supplied", samples], "depends_on": ["local:supplied"],
                         "input_ports": [{"index": 0, "output": "cohort-batch.json"}], "parameters": {"cohort_stage": stages[0]},
                         "question": "What voltage errors can be measured from the separate archive?"}])
            request = {"decision": {"ops": ops, "rationale": "Compare both channel plans, their selection and overlap.",
                                    "evidence_refs": study.materials}}
            receipt = study.call(study.lead, "gx_decide_revision", request, "channels")
            self.assertEqual(study.call(study.lead, "gx_decide_revision", request, "channels"), receipt)
            jobs = {name: study.settle(receipt["aliases"]["local:" + name])["job_id"]
                    for name in ("north", "south", "filter", *stages, "supplied", "shadow")}
            run_id = study.run_id
            self.assertEqual(len(study.rows("SELECT job_id FROM jobs")), 7)
            result = candidate_cohort.report(study.conn, run_id, filter_stage="calibration", stages=stages)
            outcomes = result["outcomes"]
            self.assertEqual(result["measured"]["stages"][stages[0]]["distinct_members"], 4)
            generated_batches = [p for p in result["batches"] if p.get("kind") == "generated_cohort"]
            generated_rows = sum(p["record_count"] for p in generated_batches)
            self.assertEqual(generated_rows, 81)
            self.assertEqual(outcomes["counts"], {"unique_entities_generated": 59, "passed_stage1_filter": 24,
                "completed_interface_eval": 2, "completed_topology_refold": 2, "completed_both_stage2": 1,
                "technical_failures": 8, "scientifically_eliminated": 25})
            origins = outcomes["provenance_routes"]
            keys = {p["record_id"]: k for k, lineage in origins.items() for p in lineage}
            self.assertEqual(sum(map(len, origins.values())), generated_rows)
            self.assertEqual(keys["ring"], keys["ring-plus-one"])
            self.assertEqual(keys["ring"], keys["ring-plus-two"])
            self.assertEqual(keys["disulfide-13"], keys["disulfide-31"])
            self.assertEqual(len({keys[n] for n in ("ring", "side-13", "side-14", "disulfide-13", "disulfide-14")}), 5)
            for route, plan in plans.items():
                self.assertEqual({p["record_id"] for lineage in origins.values() for p in lineage if p["route"] == route},
                                 {f"sample-{n}" for n in plan["channels"]} | {tile["name"] for tile in plan["tiles"]})
            shared = origins[keys["sample-2"]]
            self.assertEqual({p["route"] for p in shared}, {"north", "south"})
            self.assertEqual({p["job_id"] for p in shared}, {jobs["north"], jobs["south"]})
            self.assertEqual(len({p["owner"]["branch_id"] for p in shared}), 2)
            passed = {keys[record] for record, error in errors.items() if abs(error) <= 3}
            eliminated = {keys[record] for record, error in errors.items() if abs(error) > 3}
            issued_by_north = {k for k, lineage in origins.items() if any(p["route"] == "north" for p in lineage)}
            expected = {"passed_stage1_filter": passed, "scientifically_eliminated": eliminated,
                        "technical_failures": issued_by_north - passed - eliminated,
                        "completed_interface_eval": {keys["sample-1"], keys["sample-2"]},
                        "completed_topology_refold": {keys["sample-2"], keys["sample-3"]},
                        "completed_both_stage2": {keys["sample-2"]}}
            for name, members in expected.items():
                self.assertEqual(set(outcomes["members"][name]), members)
            short = candidate_cohort.report(study.conn, run_id, filter_stage="calibration",
                                             stages=[stages[0], "absent"], include_members=False)["outcomes"]
            self.assertEqual(short["counts"]["completed_both_stage2"], 0)
            self.assertNotIn("provenance_routes", short)
            self.assertNotIn("members", short)

        cold = subprocess.run([sys.executable, "-B", str(cli), "cohort", "--state", str(folder_study / "state"),
                               "--run-id", run_id, "--filter-stage", "calibration", "--stage", stages[0],
                               "--stage", stages[1], "--members"], capture_output=True, text=True, timeout=30,
                              env={**os.environ, "GX_CODEX_OFFLINE": "1"})
        self.assertEqual(cold.returncode, 0, cold.stderr)
        self.assertEqual(json.loads(cold.stdout), result)
        if target := os.environ.get("GX_COHORT_OUTCOMES_RECEIPT"):
            receipt = {"run_id": run_id, "cold_cli_equal": True, "jobs": jobs, "outcomes": outcomes,
                       "generation_record_count": generated_rows, "all_signed_measurements": result["measured"]["stages"][stages[0]],
                       "source_batches": result["batches"], "measurements": result["measured"]["observations"]}
            Path(target).write_text(json.dumps(receipt, indent=2) + "\n")
