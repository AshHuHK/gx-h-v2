"""An execution uses two slots. Each subscribing node retains its own two reference edges."""
from contextlib import closing
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.p0 import consumption_gate, manifest, v6_decisions, v6_goal, v6_jobs
from gx_core.persistence import store
from tests import test_v62_outputs as series, test_v6_named_ports as graph
from tests.test_v6_decisions import bind_native_fixture, branch, draft


class InputOccurrences(unittest.TestCase):
    def test_same_artifact_via_direct_and_named_slots_in_opposite_orders(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        package = shutil.copytree(series.FIXTURE, tmp / "package")
        path = package / "series.json"
        doc = json.loads(path.read_bytes())
        method = doc["manifest"]
        method["entry"]["argv_template"].insert(-1, "{in.control}")
        method["outputs"] = [dict(name="result.json", kind="file:series_statistic", required=True,
                                  nature="analysis", source_roles=["readings", "control"], media_type="application/json")]
        path.write_text(json.dumps(doc))
        (package / "measure.py").write_text(
            "import json, sys\nfrom pathlib import Path\n"
            "series = [x for file in sys.argv[1:3] for x in json.loads(Path(file).read_text())['readings']]\n"
            "(Path(sys.argv[3])/'result.json').write_text(json.dumps({'readings':[sum(series)/len(series)]}))\n"
        )
        self.enterContext(patch.object(series, "FIXTURE", package))
        control = tmp / "control.json"
        control.write_text('{"readings":[6]}')
        db = self.enterContext(closing(store.open_store(tmp / "gx.db")))
        self.run, original = series.start_series_goal(self, db, tmp, readings={"readings":[4,8]},
                                                     extra_files=[dict(role="control", path=str(control))])
        files = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (self.run,)).fetchone()[0])
        control_ref = next(f["artifact_ref"] for f in files["files"] if f["role"] == "control")
        def node(name, branch_ref, inputs, **kw):
            return dict(op="add_node", branch=branch_ref, node="local:"+name, inputs=inputs,
                        capability=series.METHOD, question="Compare the series.", parameters={}, **kw)
        call = bind_native_fixture(db, self.run, tmp)
        result = v6_decisions.adopt(db, **call, decision=draft(
            {**branch(), "budget_limits":{"cpu_seconds":120,"job_submissions":4}},
            node("archive","local:sample",[original, control_ref], depends_on=[])))
        parent = result["aliases"]["local:archive"]
        producer = graph.NamedOutputs.settle(self,[parent],db)[parent]
        ref = producer["result_ref"]
        v6_goal.record_observation(db,self.run,ref,source="archived readings")
        jobs = []
        for named, slots in ((1, [ref, parent]), (0, [parent, ref])):
            v6_goal.ensure_task(db, self.run)
            call = bind_native_fixture(db, self.run, tmp)
            name = "compare" + str(named)
            aliases = v6_decisions.adopt(db, **call, decision=draft(node(name, result["aliases"]["local:sample"],
                slots, depends_on=[parent], input_ports=[dict(index=named, output="result.json")])))["aliases"]
            child = aliases["local:" + name]
            if not jobs:
                with patch.object(v6_jobs, "_prospective", side_effect=InterruptedError("after binding")):
                    with self.assertRaises(InterruptedError):
                        v6_jobs.advance(db, self.run)
                db.close()
                db = self.enterContext(closing(store.open_store(tmp / "gx.db")))
            with patch.object(consumption_gate, "check_artifact_consumable",
                              wraps=consumption_gate.check_artifact_consumable) as check:
                row = graph.NamedOutputs.settle(self, [child], db)[child]
            observed = {(call.kwargs.get("output_name"), call.kwargs.get("consumption_path"))
                        for call in check.call_args_list if len(call.args) >= 3 and call.args[2] == ref}
            expected = {(role, "named_port" if index == named else "direct_artifact_ref")
                        for index, role in enumerate(("readings", "control"))}
            self.assertTrue(expected <= observed, observed)
            self.assertEqual(row["status"], "REUSED" if jobs else "SUCCEEDED")
            jobs.append(row["job_id"])
            self.assertEqual(ArtifactService(db).read_json(row["result_ref"]), {"readings": [6]})
            bindings = json.loads(db.execute("SELECT request_json FROM v6_job_attempts WHERE node_id=?",
                                             (child,)).fetchone()[0])["binding"]["input_edges"]
            self.assertEqual([(b["input_index"], b["role"], b["source_artifact_ref"], b["artifact_ref"]) for b in bindings],
                             [(0,"readings",ref,ref),(1,"control",ref,ref)])
            for index, edge in enumerate(bindings):
                self.assertEqual(edge["consumption_path"], "named_port" if index == named else "direct_artifact_ref")
                self.assertEqual(edge.get("upstream_node_id"), parent if index == named else None)
                self.assertEqual(edge.get("upstream_output_name"), "result.json" if index == named else None)
            entries = manifest.read_manifest(db, row["job_id"])["admission"]["inputs"]
            self.assertEqual([(r["role"], r["artifact_ref"]) for r in entries], [("readings",ref),("control",ref)])
            self.assertFalse(any("consumption_path" in item for item in entries))
        self.assertEqual(jobs[0], jobs[1])
