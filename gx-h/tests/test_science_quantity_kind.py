"""Scientific quantity types from a condition declaration to a settled CPU job."""
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gx_core.p0 import design_charter, manifest, v6_decisions, v6_goal, v6_jobs
from gx_core.persistence import store
from tests import test_v62_outputs as series, test_v6_named_ports as named_ports
from tests.test_v6_decisions import bind_native_fixture, branch, draft


class QuantityKind(unittest.TestCase):
    def test_evidence_from_a_reused_scalar_calculation(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        db = store.open_store(work / "gx.db")
        self.addCleanup(db.close)
        package = shutil.copytree(series.FIXTURE, work / "package")
        plugin_path = package / "gx_plugin.json"
        plugin = json.loads(plugin_path.read_bytes())
        plugin["extensions"].append({"id": "rate-reader", "contract": "goal_method", "version": "1.0"})
        plugin_path.write_text(json.dumps(plugin))
        (package / "plugin.py").write_text(
            'def describe(cap):\n    return {"parameter_units": {"rate": "1/s"}}\n'
            'def register(ctx):\n    ctx.capabilities.add_manifest("series.json")\n'
            '    ctx.goal_methods.register("instrument-series@1", describe=describe)\n')
        manifest_file = package / "series.json"
        descriptor = json.loads(manifest_file.read_bytes())
        method = descriptor["manifest"]
        method["method_card"]["applicable_domain"] = {"randomness": {"mode": "deterministic"}}
        method["entry"]["argv_template"].extend(["{param.rate}", "{param.instrument_mode}"])
        for output in method["outputs"]:
            output["media_type"] = "application/json"
        manifest_file.write_text(json.dumps(descriptor))
        (package / "measure.py").write_text(
            'import json, sys\nfrom pathlib import Path\nout = Path(sys.argv[2])\n'
            'reading = {"value":int(sys.argv[3]), "unit":"Hz", "quantity_kind":sys.argv[4]}\n'
            '(out / "mean.json").write_text(json.dumps(reading))\n'
            '(out / "next.json").write_text(json.dumps({"conditioned_on":["rate"],"rate":reading}))\n'
            '(out / "optional.json").write_text(json.dumps({"measured_conditions":{"rate":reading}}))\n')
        self.enterContext(patch.object(series, "FIXTURE", package))
        kinds = ("frequency", "activity")
        files = []
        for kind in kinds:
            path = work / (kind + ".json")
            path.write_text(json.dumps({"schema": "gx.research_conditions/1", "conditions":
                {"rate": {"role": "factor", "required_value": 1, "unit": "1/s", "quantity_kind": kind}}}))
            files.append({"role": kind, "path": str(path), "media_type": "application/json"})
        self.run, raw = series.start_series_goal(self, db, work, extra_files=files)
        inputs = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (self.run,)).fetchone()[0])
        refs = {f["role"]: f["artifact_ref"] for f in inputs["files"]}
        # Each instrument mode measures one physical quantity. Two branches ask
        # different questions about that result, without changing the worker's argv.
        pairs = [(mode, kind) for mode in kinds for kind in kinds]
        branches, nodes, adoptions = [], [], []
        for mode, kind in pairs:
            name = f"{mode}_{kind}"
            branches.append({**branch(name), "budget_limits": {"job_submissions": 1, "cpu_seconds": 60}})
            nodes.append(dict(op="add_node", node=f"local:measure_{name}", branch=f"local:{name}",
                              capability=series.METHOD, inputs=[raw], parameters={"rate": 1, "instrument_mode": mode},
                              depends_on=[], question="Evaluate this acquired rate."))
            adoptions.append(dict(role="research_conditions", branch=f"local:{name}", artifact_ref=refs[kind]))
        decision = draft(*branches, *nodes)
        decision["adopt_governing_versions"] = adoptions
        receipt = v6_decisions.adopt(db, **bind_native_fixture(db, self.run, work), decision=decision)
        nids = [receipt["aliases"][node["node"]] for node in nodes]
        rows = named_ports.NamedOutputs.settle(self, nids, db)
        v6_goal.record_observation(db, self.run, raw, source="compare-settlements")
        task = v6_goal.ensure_task(db, self.run)
        brief = json.loads(db.execute("SELECT input_json FROM tasks WHERE task_id=?", (task,)).fetchone()[0])["brief"]
        uses = {u["node_id"]: u for u in brief["condition_uses"]}
        evidence = []
        for (mode, kind), nid in zip(pairs, nids):
            request = json.loads(db.execute("SELECT request_json FROM v6_job_attempts WHERE node_id=?", (nid,)).fetchone()[0])
            frozen = request["binding"]["research_condition_slice"]
            use = uses[nid]
            self.assertEqual(use["condition_version"]["artifact_ref"], refs[kind])
            job = rows[nid]["job_id"]
            verified = v6_jobs.confirmed_result_identity(db, nid, manifest.read_manifest(db, job), verify_inputs=True)
            self.assertEqual(verified["exec_key"], request["binding"]["exec_key"])
            evidence.append({"worker_mode": mode, "declared_kind": kind, "node": nid, "job": job,
                             "status": rows[nid]["status"], "slice_sha256": frozen["slice_sha256"],
                             "exec_key": request["binding"]["exec_key"], "required_source": use["condition_version"],
                             "result": use["conditions"]["rate"]})
        if dest := os.environ.get("GX_QUANTITY_KIND_EVIDENCE"):
            Path(dest).write_text(json.dumps(evidence, indent=2) + "\n")
        self.assertEqual([e["result"]["model_scope"] for e in evidence], ["MATCH", "MISMATCH", "MISMATCH", "MATCH"])
        self.assertEqual([e["result"]["observation_scope"] for e in evidence], ["MATCH", "MISMATCH", "MISMATCH", "MATCH"])
        for left, right in (evidence[:2], evidence[2:]):
            self.assertEqual(left["job"], right["job"])
            self.assertEqual(left["exec_key"], right["exec_key"])
            self.assertNotEqual(left["slice_sha256"], right["slice_sha256"])
        self.assertNotEqual(evidence[0]["job"], evidence[2]["job"])

    def test_an_untyped_reading_does_not_attest_a_declared_kind(self):
        condition = {"unit": "1/s", "required_value": 1, "quantity_kind": "activity"}
        readings = design_charter.condition_readings(
            {"conditions": {"rate": condition}, "subscribed": {"rate": {"parameter_unit": "Hz"}}},
            model_inputs={"rate": 1}, observations={"rate": {"value": 1, "unit": "Hz"}})
        self.assertEqual(readings["rate"]["model_scope"], "UNASSESSED")
        self.assertEqual(readings["rate"]["observation_scope"], "UNASSESSED")
        self.assertFalse(design_charter._same_requirement(condition, dict(condition, quantity_kind="frequency")))
        self.assertFalse(design_charter._same_requirement({"unit":"Hz", "required_value":1}, condition))


if __name__ == "__main__":
    unittest.main()
