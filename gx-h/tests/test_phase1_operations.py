"""Phase 1: keep input requests on their own calls, from shorthand through graph adoption."""
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.errors import SchemaInvalid
from gx_core.p0 import fault_triage, harness_policy, v6_decisions, v6_goal, v6_jobs, v6_recipes, v624_operations
from gx_core.persistence import store
from tests import test_v62_outputs as series, test_v6_named_ports as graph
from tests.test_v6_decisions import bind_native_fixture, branch, draft

COMPARE = "compare-series@1"
FUNDED = {**branch(), "budget_limits": {"cpu_seconds": 120, "job_submissions": 4}}


def node(inputs, *, capability=COMPARE, **kwargs):
    return dict(op="add_node", inputs=inputs, capability=capability, parameters={},
                question="Compare numerical readings", **kwargs)


class RequestIdentity(unittest.TestCase):
    def start(self, roles=("readings", "control?")):
        # The producer and a distinct consumer are both registered in the private release.
        tmp = self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        pkg = shutil.copytree(series.FIXTURE, tmp / "plugin")
        doc = json.loads((pkg / "series.json").read_bytes())
        method = doc["manifest"]
        method["method_card"]["applicable_domain"] = {"randomness": {"mode": "deterministic"}}
        (pkg / "series.json").write_text(json.dumps(doc))
        method["capability_id"] = COMPARE.split("@")[0]
        method["source"]["path"] = method["source"]["path"].replace("measure.py", "compare.py")
        doc["entry_script"] = "compare.py"
        (pkg / "compare.py").write_text(
            'import json, sys\nfrom pathlib import Path\n'
            'x, y = [json.loads(Path(p).read_text())["value"] for p in sys.argv[1:-1]]\n'
            'for name in ("mean.json", "next.json", "optional.json"):\n'
            '    (Path(sys.argv[-1]) / name).write_text(json.dumps({"difference": y - x}))\n')
        argv = method["entry"]["argv_template"]
        argv[-2:-1] = ["{in." + role + "}" for role in roles]
        for output in method["outputs"]:
            output.update(required=True, nature="analysis", source_roles=[r for r in roles if not r.endswith("?")])
        (pkg / "compare.json").write_text(json.dumps(doc))
        with (pkg / "plugin.py").open("a") as handle:
            handle.write("    ctx.capabilities.add_manifest('compare.json')\n")
        path = pkg / "gx_plugin.json"
        plugin = json.loads(path.read_bytes())
        plugin["extensions"].append(dict(id=method["capability_id"], contract="capability", version="1.0"))
        path.write_text(json.dumps(plugin))
        self.enterContext(patch.object(series, "FIXTURE", pkg))
        self.db = self.enterContext(closing(store.open_store(tmp / "gx.db")))
        control = tmp / "control.json"
        control.write_text('{"readings":[6,9]}')
        self.run, self.a = series.start_series_goal(
            self, self.db, tmp, extra_files=[dict(role="control", path=str(control))],
            extra_spec={"harness_policy": harness_policy.VERSION, "capabilities": [series.METHOD, COMPARE]})
        data = json.loads(self.db.execute("SELECT inputs_json FROM runs").fetchone()[0])
        self.b = next(f["artifact_ref"] for f in data["files"] if f["role"] == "control")
        self.assertNotEqual(self.a, self.b)
        self.call = bind_native_fixture(self.db, self.run, tmp)

    def adopt(self, *ops):
        decision = draft(*ops)
        original = deepcopy(decision)
        answer = v6_decisions.adopt(self.db, **self.call, decision=decision)
        self.assertEqual(decision, original)
        self.aliases = answer["aliases"]
        rows = self.db.execute("SELECT * FROM v6_nodes ORDER BY rowid").fetchall()
        return [(row, json.loads(row["spec_json"]),
                 fault_triage.requested_slots_for_node(self.db, row["node_id"])) for row in rows]

    def compile(self, row, spec):
        edges = []
        refs = v6_jobs._dependencies(self.db, row, spec, graph_inputs=edges)
        self.assertIsNotNone(refs)
        v6_jobs._compile(self.db, row, refs, graph_inputs=edges)

    def test_swapped_calls_keep_original_requests_with_and_without_implicit_branch_or_name(self):
        for auto_branch in (True, False):
            for auto_node in (True, False):
                with self.subTest(auto_branch=auto_branch, auto_node=auto_node):
                    try:
                        self.start()
                        requested = [dict(readings=self.a, control=self.b), dict(readings=self.b, control=self.a)]
                        calls = [node(req) for req in requested]
                        if not auto_node:
                            for i, call in enumerate(calls):
                                call["node"] = f"local:m{i}"
                        if not auto_branch:
                            for call in calls:
                                call["branch"] = "local:sample"
                            calls.insert(0, FUNDED)
                        rows = self.adopt(*calls)
                        self.assertEqual([r[1]["inputs"] for r in rows], [list(req.values()) for req in requested])
                        self.assertEqual([r[2] for r in rows], requested)
                        for row, spec, _ in rows:
                            self.compile(row, spec)
                        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)
                    finally:
                        self.doCleanups()

    def test_mixed_positional_and_named_calls_share_or_contain_inputs_in_either_order(self):
        self.start()
        positional = node([self.a, self.b])
        equal = node(dict(control=self.b, readings=self.a))
        subset = node(dict(readings=self.a))
        different = node(dict(readings=self.a), capability=series.METHOD)
        # The second positional call follows both subsets.
        rows = self.adopt(FUNDED, positional, equal, subset, different, deepcopy(positional))
        self.assertEqual([r[2] for r in rows], [None, equal["inputs"], subset["inputs"], different["inputs"], None])
        self.assertEqual([s["capability"] for _, s, _ in rows], [COMPARE]*3 + [series.METHOD, COMPARE])
        for row, spec, _ in rows:
            self.compile(row, spec)

    def test_automatic_inputs_follow_manifest_order_and_explicit_positional_inputs_keep_their_order(self):
        self.start(("readings", "control"))
        call = node([self.b, self.a])
        result = v624_operations.prepare_shorthand(
            self.db, self.run, draft(call), working_plan_policy=True)
        self.assertEqual(result["ops"][0]["inputs"], [self.b, self.a])
        (row, spec, ledger), = self.adopt(node([]))
        self.assertIsNone(ledger)
        self.assertEqual(spec["inputs"], [self.a, self.b])
        self.compile(row, spec)

    def test_optional_first_middle_last_omissions_with_reserved_names(self):
        self.start(("leading?", "readings", "middle?", "control", "trailing?"))
        request = dict(control=self.b, readings=self.a)
        rows = self.adopt(node(request), node(request, node="local:measurement"))
        for alias, (row, spec, ledger) in zip(("local:measurement-2", "local:measurement"), rows, strict=True):
            self.assertEqual(self.aliases[alias], row["node_id"])
            self.assertEqual(ledger, request)
            self.assertEqual(spec["inputs"], [self.a, self.b])
            self.assertEqual(spec["input_role_order"], ["readings", "control"])
            self.compile(row, spec)

    def split(self, ports):
        split = node([self.a], capability=series.METHOD, node="local:split")
        consume = node([dict(role="baseline", node="local:split", output="next.json"),
                        dict(role="signal", node="local:split", output="mean.json")], input_ports=ports)
        return self.adopt(split, consume)

    def test_reversed_named_outputs_merge_by_compact_position_and_keep_roles(self):
        self.start(("signal", "control?", "baseline"))
        (producer, _, _), (child, spec, ledger) = self.split([dict(index=0, output="mean.json")])
        upstream = producer["node_id"]
        self.assertEqual(spec["inputs"], [upstream] * 2)
        self.assertEqual(spec["input_ports"], [dict(index=0, output="mean.json"), dict(index=1, output="next.json")])
        self.assertEqual(spec["input_role_order"], ["signal", "baseline"])
        self.assertEqual(ledger, {"signal": upstream, "baseline": upstream})
        # Hold the consumer pending to verify real producer receipts before any downstream submission.
        run_node = v6_jobs._run_node
        def hold_consumer(db, row, service, window):
            return "waiting" if row["node_id"] == child["node_id"] else run_node(db, row, service, window)
        with patch.object(v6_jobs, "_run_node", hold_consumer):
            graph.NamedOutputs.settle(self, [upstream], self.db)
        self.compile(child, spec)
        bind = v6_jobs.bind_inputs
        def swap_roles(*args, **kwargs):
            bound, params = bind(*args, **kwargs)
            return {"signal": bound["baseline"], "baseline": bound["signal"]}, params
        with patch.object(v6_jobs, "bind_inputs", swap_roles), self.assertRaises(SchemaInvalid) as mismatch:
            self.compile(child, spec)
        self.assertEqual(mismatch.exception.details["reason"], "platform_slot_binding_mismatch")
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)
        self.assertEqual(fault_triage.requested_slots_for_node(self.db, child["node_id"]), ledger)

    def test_reopen_and_reuse_recipe_preserving_noncontiguous_inputs_and_distinct_output_ports(self):
        self.start(("signal", "control?", "baseline"))
        (producer, _, _), (child, spec, ledger) = self.split([])
        self.db.close()
        self.db = self.enterContext(closing(store.open_store(self.tmp / "gx.db")))
        settled = graph.NamedOutputs.settle(self, [child["node_id"]], self.db)
        result = settled[child["node_id"]]
        self.assertEqual(result["status"], "SUCCEEDED")
        self.assertEqual(ArtifactService(self.db).read_json(result["result_ref"]), {"difference": 4})
        self.assertEqual(fault_triage.requested_slots_for_node(self.db, child["node_id"]), ledger)
        card = v6_recipes.save(self.db, self.run, dict(
            recipe_id="difference", version="1", title="Check drift", units="counts",
            missing_values="Reject incomplete series", id_alignment="By declared role",
            nodes=[dict(slot="split", node_id=producer["node_id"]), dict(slot="compare", node_id=child["node_id"])],
            inputs=[dict(name="raw", artifact_ref=self.a)]))
        ops = v6_recipes.instantiate(self.db, self.run, dict(
            recipe=card["reference"], digest=card["digest"], prefix="again", inputs={"raw": self.a},
            branch=spec["branch"]))["ops"]
        v6_goal.ensure_task(self.db, self.run)
        self.call = bind_native_fixture(self.db, self.run, self.tmp)
        self.adopt(*ops)
        new_child = self.aliases["local:again-compare"]
        new_parent = self.aliases["local:again-split"]
        self.assertEqual(fault_triage.requested_slots_for_node(self.db, new_child),
                         {"signal": new_parent, "baseline": new_parent})
        reused = graph.NamedOutputs.settle(self, [new_child], self.db)[new_child]
        self.assertEqual(reused["status"], "REUSED")
        self.assertEqual(reused["job_id"], result["job_id"])
        self.assertEqual(fault_triage.requested_slots_for_node(self.db, child["node_id"]), ledger)
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 2)

    def test_conflicting_selectors_cite_original_fields_before_implicit_branch(self):
        self.start(("signal", "control?", "baseline"))
        with self.assertRaises(SchemaInvalid) as caught:
            self.split([dict(index=0, output="next.json"), dict(index=1, output="mean.json")])
        details = caught.exception.details
        self.assertEqual(details["reason"], "conflicting_input_output")
        self.assertEqual(details["field"], "ops[1].input_ports[0].output")
        self.assertEqual(details["other_field"], "ops[1].inputs[1].output")
        self.assertEqual(self.db.execute("SELECT count(*) FROM v6_nodes").fetchone()[0], 0)
