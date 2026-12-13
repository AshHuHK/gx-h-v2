"""C3: replace a numeric measurement in one Run via the public Lead callback."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import time
import unittest

from gx_core.artifacts import ArtifactService
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.p0 import harness_policy, manifest, v6_decisions, v6_goal, v6_jobs, v6_native, v62_outputs
from gx_core.p0.roots import Roots
from gx_core.persistence import store
from tests import test_v62_outputs as series, test_v6_named_ports as graph
from tests.test_v6_decisions import bind_native_fixture, draft


def write_methods(pkg, methods, gate=None):
    """Use a file barrier so a real detached B can finish strictly after E'."""
    pkg.mkdir()
    plugin = json.loads((series.FIXTURE / "gx_plugin.json").read_bytes())
    plugin.update(id="org.example." + pkg.name, extensions=[])
    (pkg / "plugin.py").write_text("def register(ctx):\n")
    for name, factor in methods:
        wait = "" if factor != 2 else f"""
gate = Path({str(gate)!r})
gate.with_suffix('.started').touch()
while not gate.exists():
    time.sleep(.025)
"""
        (pkg / f"{name}.py").write_text(f"""import json, sys, time
from pathlib import Path
{wait}
value = json.loads(Path(sys.argv[1]).read_bytes())['value']
(Path(sys.argv[2]) / 'reading.json').write_text(json.dumps({{'value': value * {factor}}}))
""")
        desc = json.loads((series.FIXTURE / "series.json").read_bytes())
        desc["entry_script"] = f"{name}.py"
        method = desc["manifest"]
        method["capability_id"] = name
        method["source"]["path"] = f"{{harness}}/plugins/installed/{plugin['id']}/{plugin['version']}/{name}.py"
        method["resources"]["wall_seconds"] = 45
        method["method_card"].update(mechanism=f"Multiply the scalar reading by {factor}.",
                                     estimator=f"Fixed gain {factor}", objective="Apply instrument calibration.")
        method["outputs"] = [dict(method["outputs"][0], name="reading.json")]
        (pkg / f"{name}.json").write_text(json.dumps(desc))
        with (pkg / "plugin.py").open("a") as handle:
            handle.write(f"    ctx.capabilities.add_manifest('{name}.json')\n")
        plugin["extensions"].append(dict(id=name, contract="capability", version="1.0"))
    (pkg / "gx_plugin.json").write_text(json.dumps(plugin))


class Rewire(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(closing(store.open_store(self.tmp / "gx.db")))
        pkg = self.tmp / "calibration"
        self.gate = self.tmp / "release-b"
        self.addCleanup(self.gate.touch)
        replacement = self.tmp / "new-calibration"
        write_methods(pkg, [("scale-two", 2), ("report", 1)], self.gate)
        write_methods(replacement, [("scale-three", 3)])
        self.run, self.raw = series.start_series_goal(
            self, self.db, self.tmp, extra_plugins=[pkg, replacement], extra_spec={
                "harness_policy": harness_policy.VERSION,
                "plugins": ["org.example.instrument-series@1.0.0", "org.example.calibration@1.0.0",
                            "org.example.new-calibration@1.0.0"],
                "capabilities": [series.METHOD, "scale-two@1", "scale-three@1", "report@1"]})
        v6_goal.record_observation(self.db, self.run, self.raw, source="instrument",
                                   acquisition=series.acquired("s1"))
        self.ids = {}
        self.roots = Roots(self.db, run_id=self.run, cwd=self.tmp)
        self.bind()

    def bind(self):
        call = bind_native_fixture(self.db, self.run, self.tmp)
        thread, turn = call["thread_id"], call["turn_id"]
        self.roots.active_turns[thread] = turn
        self.db.execute("UPDATE p0_roots SET tool_names_json=? WHERE thread_id=?",
                        (json.dumps([v6_native.DECIDE]), thread))
        self.call = dict(threadId=thread, turnId=turn, tool=v6_native.DECIDE)

    def decide(self, *operations, call_id="decide"):
        body = draft(*operations)
        body["rationale"] = "Use the current calibration for the mean while retaining the forecast."
        request = dict(self.call, callId=call_id, arguments={"decision": body})
        answer = v6_native.call(self.roots, request)
        self.assertEqual(answer["task_status"], "ACCEPTED")
        self.assertEqual(v6_native.call(self.roots, request), answer)
        self.ids.update({k.removeprefix("local:"): v for k, v in answer["aliases"].items()})

    def add(self, name, method, parent, output=None):
        item = dict(role="readings", ref=self.raw if not parent else self.ids.get(parent, "local:" + parent))
        if output:
            item["output"] = output
        return dict(op="add_node", branch=self.ids.get("sample", "local:sample"), node="local:" + name,
                    capability=method, parameters={}, inputs=[item], question="What is the calibrated reading?")

    def start(self, shared=False, jobs=8):
        branch = dict(op="open_branch", branch="local:sample", hypothesis="gain of two",
                      alternative="gain of three", method_family="instrument",
                      discriminating_observation="reference value", stop_condition="calibration complete",
                      budget_limits={"job_submissions": jobs, "cpu_seconds": 360})
        self.decide(branch, self.add("A", series.METHOD, None),
                    self.add("B", "scale-two@1", "A", "mean.json"), self.add("E", "report@1", "B"),
                    self.add("F", "report@1", "A", "next.json"),
                    *([self.add("G", "scale-three@1", "B")] if shared else []))

    def reconsider(self):
        ref = ArtifactService(self.db).put(run_id=self.run, content='{"reference_gain":3}', kind="observation",
            media_type="application/json", put_by="test", origin="INGEST").artifact_ref
        v6_goal.record_observation(self.db, self.run, ref, source="new-calibration")
        self.assertIsNotNone(v6_goal.ensure_task(self.db, self.run))
        self.bind()

    def replace(self, withdraw=False, method="scale-three@1", **kwargs):
        cancels = [dict(op="cancel_node", node=self.ids[k], reason="Revised gain")
                   for k in (("E", "B") if withdraw else ("E",))]
        self.decide(*cancels, self.add("C", method, "A", "mean.json"), self.add("E2", "report@1", "C"),
                    **kwargs)

    def state(self, name):
        return self.db.execute("SELECT * FROM v6_nodes WHERE node_id=?", (self.ids[name],)).fetchone()

    def settle(self, *names):
        graph.NamedOutputs.settle(self, [self.ids[n] for n in names], self.db)

    def assert_result(self, kept, shared=False):
        self.settle(*[k for k in self.ids if k != "sample"])
        values = {"F": 7, "C": 9, "E2": 9}
        if kept:
            values["B"] = 6
        if shared:
            values["G"] = 18
        for name in ("E",) if kept else ("B", "E"):
            row = self.state(name)
            self.assertEqual((row["status"], row["job_id"]), ("CANCELLED", None))
        assets = ArtifactService(self.db)
        self.assertEqual(self.state("A")["status"], "SUCCEEDED")
        for name, expected in values.items():
            row = self.state(name)
            self.assertEqual(row["status"], "SUCCEEDED", (name, dict(row)))
            self.assertEqual(assets.read_json(row["result_ref"]), {"value": expected})
            self.assertEqual(assets.describe(row["result_ref"])["job_id"], row["job_id"])
        inp, = manifest.read_manifest(self.db, self.state("E2")["job_id"])["admission"]["inputs"]
        self.assertEqual(inp["artifact_ref"], self.state("C")["result_ref"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 1 + len(values))
        info = v62_outputs.classify(self.db, self.run, self.state("E2")["result_ref"])
        self.assertEqual([o["artifact_ref"] for o in info["original_observations"]], [self.raw])
        if kept:
            b = self.state("B")["result_ref"]
            self.assertNotIn(b, [x["artifact_ref"] for x in info["data_refs"]])
            old = v62_outputs.classify(self.db, self.run, b)
            self.assertNotIn("capability:" + old["capability"]["sha256"], info["dependencies"]["processing"])

    def test_pending(self):
        self.start()
        self.reconsider()
        self.replace(withdraw=True)
        self.assert_result(False)

    def test_shared(self):
        self.start(shared=True)
        self.reconsider()
        head = v6_decisions.head(self.db, self.run)
        with self.assertRaisesRegex(SchemaInvalid, "live consumer"):
            self.replace(withdraw=True, call_id="unsafe")
        self.assertEqual(v6_decisions.head(self.db, self.run), head)
        self.assertEqual(self.state("B")["status"], "PENDING")
        self.replace()
        self.gate.touch()
        self.assert_result(True, shared=True)

    def in_flight(self, jobs=8):
        self.start(jobs=jobs)
        self.settle("F")
        deadline = time.monotonic() + 5
        while not self.gate.with_suffix(".started").exists():
            if time.monotonic() >= deadline:
                self.fail("B did not start")
            time.sleep(.025)
        self.assertEqual(self.state("B")["status"], "RUNNING")
        self.assertEqual(self.state("F")["status"], "SUCCEEDED")
        original = [tuple(self.state(k)) for k in ("A", "B", "F")]
        self.reconsider()
        self.replace()
        self.assertEqual([tuple(self.state(k)) for k in ("A", "B", "F")], original)
        return original

    def test_running(self):
        self.in_flight()
        self.gate.touch()
        self.assert_result(True)

    def test_unauthorized(self):
        self.start()
        self.reconsider()
        head = v6_decisions.head(self.db, self.run)
        for method in ("scale-four@1", "scale-four"):
            with self.subTest(method=method), self.assertRaises(ScopeDenied) as denied:
                self.replace(withdraw=True, method=method, call_id="denied-" + method)
            self.assertEqual(denied.exception.details["field"], "ops[2].capability")
            self.assertEqual(denied.exception.details["capability"], method)
        self.assertEqual(v6_decisions.head(self.db, self.run), head)
        self.assertEqual(self.state("B")["status"], "PENDING")
        self.assertEqual(self.state("E")["status"], "PENDING")
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)

    def test_budget(self):
        self.in_flight(jobs=4)
        self.gate.touch()
        self.settle("B", "C")
        v6_jobs.advance(self.db, self.run)
        self.assertEqual(self.state("C")["status"], "SUCCEEDED")
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 4)
        self.assertIsNone(self.state("E2")["job_id"])
        reason, = self.db.execute("SELECT wait_json FROM v6_node_waits WHERE node_id=?", (self.ids["E2"],)).fetchone()
        self.assertEqual(json.loads(reason)["details"]["line"], "job_submissions")

    def test_late(self):
        original = self.in_flight()
        self.settle("E2")
        self.assertEqual(self.state("E2")["status"], "SUCCEEDED")
        self.assertEqual([tuple(self.state(k)) for k in ("A", "B", "F")], original)
        published = [tuple(self.state(k)) for k in ("C", "E2")]
        self.gate.touch()
        self.assert_result(True)
        self.assertEqual([tuple(self.state(k)) for k in ("C", "E2")], published)
