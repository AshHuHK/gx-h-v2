"""The signed AF2 binder can assign one caller input to several worker slots."""
from contextlib import closing
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from gx_core.p0 import consumption_gate, v6_decisions, v6_goal, v6_jobs
from gx_core.persistence import store
from tests import test_v62_outputs as series, test_v6_named_ports as graph
from tests.test_v6_decisions import bind_native_fixture, branch, draft

READER = "fixture-bound-aliases@1"


class SignedAliasBindings(unittest.TestCase):
    def test_one_occurrence_fills_three_roles_at_dispatch_and_after_recovery(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        pkg = shutil.copytree(series.FIXTURE, tmp / "package")
        signed = Path(series.__file__).resolve().parents[1] / "plugins/installed/org.gx.model-af2-macrocycle/1.0.3/plugin.py"
        shutil.copy(signed, pkg / "signed_bind.py")
        desc = pkg / "gx_plugin.json"
        plugin = json.loads(desc.read_bytes())
        plugin["extensions"] += [dict(id="aliases", contract="capability", version="1.0"),
                                 dict(id="goals", contract="goal_method", version="1.0")]
        desc.write_text(json.dumps(plugin))
        card = json.loads((pkg / "series.json").read_bytes())
        roles = ["structure", "target_spec", "evaluation_criteria", "parent_cohort"]
        card["entry_script"] = "cpu_consumer.py"
        card["manifest"].update(capability_id=READER.split("@")[0],
            source={"path": "{harness}/plugins/installed/org.example.instrument-series/1.0.0/cpu_consumer.py"},
            entry={"argv_template": ["{env.python}", "-I", "-B", "{entry_script}",
                                      *["{in."+r+"}" for r in roles], "{out.dir}"]},
            outputs=[dict(name="result.json",kind="file:series_statistic",required=True,nature="analysis",
                          source_roles=roles,media_type="application/json")])
        (pkg/"reader.json").write_text(json.dumps(card))
        (pkg/"plugin.py").write_text(
            "from pathlib import Path\nimport runpy\n"
            "signed=runpy.run_path(str(Path(__file__).with_name('signed_bind.py'))); defaults={'num_models':1,'num_recycles':1,'seed':0}\n"
            "def bind(ctx, cap, refs, parameters):\n"
            "    roles, _ = signed['bind'](ctx, cap, refs, dict(defaults, **parameters))\n    return roles, parameters\n"
            "def validate(ctx, cap, refs, parameters, *, producers):\n"
            "    return signed['validate'](ctx, cap, refs, dict(defaults, **parameters), producers=producers)\n"
            "def register(ctx):\n    ctx.capabilities.add_manifest('series.json')\n"
            "    ctx.capabilities.add_manifest('reader.json')\n"
            "    ctx.goal_methods.register('fixture-bound-aliases@1', bind=bind, validate=validate)\n")
        (pkg/"cpu_consumer.py").write_text("from pathlib import Path\nimport json,sys\n"
            "docs = [json.loads(Path(f).read_bytes()) for f in sys.argv[2:5]]\n"
            "assert docs[0] == docs[1] == docs[2]\n"
            "(Path(sys.argv[-1]) / 'result.json').write_text(json.dumps(docs[1]))\n")
        start = v6_goal.start
        def register(conn, spec, **kw):
            return start(conn, dict(spec, capabilities=[series.METHOD, READER]), **kw)
        dbpath = tmp / "gx.db"
        conn = self.enterContext(closing(store.open_store(dbpath)))
        coordinates = tmp / "input.pdb"
        coordinates.write_text("ATOM      1  CA  GLY A   1       1.000   2.000   3.000  1.00 20.00           C\nEND\n")
        with patch.object(series, "FIXTURE", pkg), patch.object(v6_goal, "start", register):
            self.run, original = series.start_series_goal(self, conn, tmp, extra_files=[dict(role="coordinates", path=str(coordinates))])
        raw_inputs = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (self.run,)).fetchone()[0])
        coord_ref = next(entry["artifact_ref"] for entry in raw_inputs["files"] if entry["role"] == "coordinates")
        def node(name, inputs, cap, branch_id, **extras):
            return dict(op="add_node", branch=branch_id, node="local:"+name, inputs=inputs, capability=cap,
                        question="Run the instrument.", parameters={}, **extras)
        decision = draft({**branch(), "budget_limits":{"cpu_seconds":120,"job_submissions":4}},
                         node("parent",[original],series.METHOD,"local:sample",depends_on=[]))
        aliases = v6_decisions.adopt(conn, **bind_native_fixture(conn,self.run,tmp), decision=decision)["aliases"]
        parent = aliases["local:parent"]
        producer = graph.NamedOutputs.settle(self,[parent],conn)[parent]
        self.assertEqual(producer["status"], "SUCCEEDED")
        v6_goal.ensure_task(conn, self.run)
        decision = draft(node("child",[coord_ref,parent],READER,aliases["local:sample"],depends_on=[parent],
                              input_ports=[dict(index=1,output="mean.json")]))
        child = v6_decisions.adopt(conn, **bind_native_fixture(conn,self.run,tmp), decision=decision)["aliases"]["local:child"]
        class InterruptAfterBinding(BaseException):
            pass
        with patch.object(v6_jobs.JobService, "submit", side_effect=InterruptAfterBinding), \
             self.assertRaises(InterruptAfterBinding):
            v6_jobs.advance(conn,self.run)
        request = json.loads(conn.execute("SELECT request_json FROM v6_job_attempts WHERE node_id=?", (child,)).fetchone()[0])
        consuming = consumption_gate.check_artifact_consumable
        seen = {}
        def observe(db, rid, ref, **kw):
            if kw.get("consumer_capability") == READER:
                seen[kw["output_name"]] = kw.get("upstream_node_id"), kw.get("consumption_path")
            return consuming(db, rid, ref, **kw)
        with closing(store.open_store(dbpath)) as reopened, \
             patch.object(consumption_gate,"check_artifact_consumable",side_effect=observe):
            finished = graph.NamedOutputs.settle(self,[child],reopened)[child]
            self.assertEqual(finished["status"], "SUCCEEDED", dict(finished))
        self.assertCountEqual([edge["role"] for edge in request["binding"]["input_edges"]], roles)
        self.assertCountEqual(seen, roles)
        for edge in request["binding"]["input_edges"]:
            role = edge["role"]
            expected = ((1,parent,"named_port") if role != "structure" else (0,None,"direct_artifact_ref"))
            with self.subTest(role=role):
                self.assertEqual((edge.get("input_index"),edge.get("upstream_node_id"),edge["consumption_path"]),expected)
                self.assertEqual(seen[role], expected[1:])
