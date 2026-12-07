"""An archived JSON reaches the same actual readings role through either graph syntax."""
from contextlib import closing
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.p0 import manifest, v6_decisions, v6_goal, v62_outputs
from gx_core.persistence import store
from tests import test_v62_outputs as series, test_v6_named_ports as graph
from tests.test_v6_decisions import bind_native_fixture, branch, draft


class ReadingsPort(unittest.TestCase):
    def test_archive_from_named_output_then_reused_as_direct_input(self):
        self.exercise(("named", "direct"), "file:series_statistic")

    def test_archive_from_direct_input_then_reused_with_a_named_output(self):
        self.exercise(("direct", "named"), "file:attachment")

    def exercise(self, order, result_kind):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        package = shutil.copytree(series.FIXTURE, tmp / "package")
        bundle = package / "series.json"
        data = json.loads(bundle.read_bytes())
        data["manifest"]["outputs"][0]["kind"] = result_kind
        data["manifest"]["outputs"][-1]["kind"] = "file:attachment"
        bundle.write_text(json.dumps(data))
        with (package / "measure.py").open("a") as script:
            script.write('\n(Path(sys.argv[2]) / "optional.json").write_text(json.dumps({"readings":[4,8]}))\n')
        self.enterContext(patch.object(series, "FIXTURE", package))
        conn = self.enterContext(closing(store.open_store(tmp / "gx.db")))
        self.run, ref = series.start_series_goal(self, conn, tmp)
        call = bind_native_fixture(conn, self.run, tmp)
        def operation(name, source, branch_ref, dependency=None):
            op = dict(op="add_node", branch=branch_ref, node="local:"+name, inputs=[source], parameters={},
                      capability=series.METHOD, question="Measure the mean.", depends_on=[dependency] if dependency else [])
            if dependency:
                op["input_ports"] = [{"index": 0, "output": "optional.json"}]
            return op

        decision = draft({**branch(), "budget_limits":{"cpu_seconds":120,"job_submissions":4}},
                         operation("archive", ref, "local:sample"))
        answer = v6_decisions.adopt(conn, **call, decision=decision)
        parent = answer["aliases"]["local:archive"]
        parent_row = graph.NamedOutputs.settle(self, [parent], conn)[parent]
        self.assertEqual(parent_row["status"], "SUCCEEDED")
        archive, = [row for row in v62_outputs.published_outputs(conn, self.run, parent_row["job_id"])
                    if row["output_name"] == "optional.json"]
        v6_goal.record_observation(conn, self.run, archive["artifact_ref"], source="archived readings")
        branch_ref = answer["aliases"]["local:sample"]
        jobs = []
        for i, name in enumerate(order):
            source, dep = (parent, parent) if name == "named" else (archive["artifact_ref"], None)
            v6_goal.ensure_task(conn, self.run)
            call = bind_native_fixture(conn, self.run, tmp)
            change = v6_decisions.adopt(conn, **call,
                decision=draft(operation(name, source, branch_ref, dep)))
            node = change["aliases"]["local:"+name]
            row = graph.NamedOutputs.settle(self, [node], conn)[node]
            jobs.append(row["job_id"])
            self.assertEqual(row["status"], "REUSED" if i else "SUCCEEDED")
            proof = manifest.read_manifest(conn, row["job_id"])["admission"]["inputs"]
            self.assertEqual([(p["role"], p["artifact_ref"]) for p in proof], [("readings", archive["artifact_ref"])])
            self.assertEqual(ArtifactService(conn).read_json(row["result_ref"])["value"], 6)
        self.assertEqual(jobs[0], jobs[1])
