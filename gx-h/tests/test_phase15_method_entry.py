"""One current, caller-facing syntax. Keep frozen graph inputs and legacy callers readable."""
from copy import deepcopy
import json
import unittest

from gx_core.errors import SchemaInvalid
from gx_core.p0 import catalog_index, harness_policy, pools, v6_native, v621_policy, v624_operations
from gx_core.p0.roots import Roots
from tests import test_phase1_operations as ops, test_v6_named_ports as graph


def decision_tool(brief, pool):
    specs = pools.normalize_dynamic_tools_for_pool(v6_native.tool_specs([], brief), pool)
    return next(t for t in specs if t["name"] == v6_native.DECIDE)


def advertised(brief, pool):
    spec = decision_tool(brief, pool)
    variants = spec["inputSchema"]["properties"]["decision"]["properties"]["ops"]["items"]["oneOf"]
    return next(v["properties"] for v in variants if v["properties"]["op"]["const"] == "add_node")


class MethodEntry(unittest.TestCase):
    def test_equivalence_is_an_optional_add_node_request_only_on_current_named_drafts(self):
        from gx_core.p0 import v6_graph
        for scope in ("run", "module:m"):
            current = dict(scope=scope, allowed_tools=[v6_native.DECIDE], harness_policy=harness_policy.VERSION,
                           evidence_policy=v621_policy.VERSION, research_evidence_version="gx.research.v6.2b.1")
            for pool in ("oauth", pools.KIMI_POOL):
                with self.subTest(scope=scope, pool=pool):
                    decision = decision_tool(current, pool)
                    variants = decision["inputSchema"]["properties"]["decision"]["properties"]["ops"]["items"]["oneOf"]
                    node, = [v for v in variants if v["properties"]["op"].get("const") == "add_node"]
                    self.assertEqual(node["properties"].get("equivalent_to"), {"type": "string"})
                    self.assertFalse(any("equivalent_to" in v["properties"] for v in variants if v is not node))
                    self.assertNotIn("equivalent_to", node["required"])
                    self.assertIn("add_node.equivalent_to", decision["description"])
                    for previous in (dict(current, harness_policy="gx.harness/2"),
                                     dict(current, evidence_policy=v621_policy.V623)):
                        self.assertNotIn("equivalent_to", json.dumps(decision_tool(previous, pool)))
        self.assertNotIn("equivalent_to", json.dumps(v6_graph.decision_schema()))

    def test_preview_does_not_relax_shared_route_contracts(self):
        from gx_core.p0 import v6_routes
        brief = dict(scope="run", allowed_tools=[v6_native.DECIDE],
                     harness_policy=harness_policy.VERSION, evidence_policy=v621_policy.VERSION)
        before = deepcopy((v6_routes.TEXT, v6_routes.LIST))
        advertised(brief, "oauth")
        self.assertEqual((v6_routes.TEXT, v6_routes.LIST), before)
        self.assertEqual(v6_routes.TEXT["minLength"], 1)
        self.assertIs(v6_routes.LIST["uniqueItems"], True)

    def test_nested_fields_survive_in_the_outer_help_and_named_draft_fits_native_budget(self):
        for scope in ("run", "module:m"):
            request = dict(scope=scope, allowed_tools=[v6_native.DECIDE], harness_policy=harness_policy.VERSION,
                           evidence_policy=v621_policy.VERSION, research_evidence_version="gx.research.v6.2b.1")
            for pool in ("oauth", pools.KIMI_POOL):
                with self.subTest(scope=scope, pool=pool):
                    tool = decision_tool(request, pool)
                    size = len(json.dumps(tool["inputSchema"], ensure_ascii=False, separators=(",", ":")).encode())
                    self.assertLess(size, 5000)
                    self.assertIn("Use declared method roles", advertised(request, pool)["inputs"]["description"])
                    if scope == "run":
                        for group in ("reinterpretation", "comparison_plan", "wake_condition", "convergence",
                                      "pi_questions[]", "pi_dispositions[]", "request_diagnostic_help"):
                            self.assertIn(group + "{", tool["description"])
                        self.assertIn("segment_id,original_claim,revised_claim,original_method,revised_method",
                                      tool["description"])
                        self.assertIn("source_ref?", tool["description"])

    def test_current_lead_module_and_both_pools_agree_without_mutating_old_tools(self):
        for scope in ("run", "module:m"):
            for pool in ("oauth", pools.KIMI_POOL):
                with self.subTest(scope=scope, pool=pool):
                    current = dict(scope=scope, allowed_tools=[v6_native.DECIDE],
                                   harness_policy=harness_policy.VERSION, evidence_policy=v621_policy.VERSION)
                    old = dict(current, harness_policy="gx.harness/2")
                    before = deepcopy(advertised(old, pool))
                    fields = advertised(current, pool)
                    item = fields["inputs"]["items"]
                    self.assertEqual(item["type"], "object")
                    self.assertEqual(set(item["properties"]), {"role", "ref", "output"})
                    self.assertEqual(set(item["required"]), {"role", "ref"})
                    self.assertFalse(item["additionalProperties"])
                    self.assertNotIn("input_ports", fields)
                    self.assertEqual(advertised(old, pool), before)
                    self.assertEqual(before["inputs"]["items"]["type"], "string")
                    replay = dict(current, evidence_policy=v621_policy.V623)
                    self.assertEqual(advertised(replay, pool)["inputs"]["items"]["type"], "string")

    def test_alias_conflicts_report_both_paths_and_do_not_commit_a_graph(self):
        ops.RequestIdentity.start(self)
        for first, second, other in (("role", "name", "control"), ("role", "port", "control"),
                                     ("ref", "artifact_ref", self.b), ("ref", "node", self.b),
                                     ("ref", "id", self.b)):
            with self.subTest(alias=second):
                item = {"role": "readings", "ref": self.a, second: other}
                with self.assertRaises(SchemaInvalid) as err:
                    ops.v6_decisions.adopt(self.db, **self.call, decision=ops.draft(ops.node([item])))
                details = err.exception.details
                self.assertEqual(details["reason"], "ambiguous_field_alias")
                self.assertEqual({details["field"], details["other_field"]},
                                 {f"ops[0].inputs[0].{name}" for name in (first, second)})
                self.assertEqual(self.db.execute("SELECT COUNT(*) FROM v6_nodes").fetchone()[0], 0)
        same = dict(name="readings", role=" readings ", port="readings",
                    ref=self.a, artifact_ref=self.a, node=self.a, id=self.a)
        result = v624_operations.prepare_shorthand(self.db, self.run, ops.draft(ops.node([same])))
        self.assertEqual(result["ops"][0]["inputs"], [self.a])

    def test_catalogue_dispatch_example_has_named_roles_from_manifest(self):
        ops.RequestIdentity.start(self)
        root_row = dict(self.db.execute("SELECT * FROM p0_roots").fetchone())
        brief = v6_native.brief(root_row)
        bound_tools = v6_native.lead_tool_names(brief, conn=self.db, run_id=self.run)
        inputs = json.loads(self.db.execute("SELECT inputs_json FROM runs").fetchone()[0])["inputs"]
        args = {"kind": "method", "reference": ops.COMPARE}
        result = catalog_index.query(self.db, self.run, brief, args, inputs, available_tools=bound_tools)
        self.assertEqual(result["dispatch_example"]["inputs"], [
            {"role": "readings", "ref": "<artifact_ref:readings>"},
            {"role": "control", "ref": "<optional_artifact_ref:control>"}])

    def test_public_controls_keep_all_operations_without_relaxing_admission(self):
        from gx_core.p0 import v6_graph, v6_routes
        ops.RequestIdentity.start(self)
        brief = v6_native.brief(dict(self.db.execute("SELECT * FROM p0_roots").fetchone()))
        spec = next(s for s in v6_native.tool_specs([], brief) if s["name"] == v6_native.DECIDE)
        body = spec["inputSchema"]["properties"]["decision"]
        published = body["properties"]["ops"]["items"]["oneOf"]
        controls = next(op["properties"] for op in published if "enum" in op["properties"]["op"])
        expected = v6_routes.with_operations(v6_graph.decision_schema(), reinterpretation=True)
        variants = expected["properties"]["ops"]["items"]["oneOf"]
        names = {op["properties"]["op"]["const"] for op in variants} - {"add_node"}
        self.assertEqual(set(controls["op"]["enum"]), names)
        for variant in variants:
            if variant["properties"]["op"]["const"] in names:
                self.assertTrue(set(variant["properties"]) <= controls.keys())
        self.assertIn('"inputs":[{"role":', spec["description"])
        for op in (dict(op="cancel_node", reason="missing node"),
                   dict(op="open_intent", question="Test?", node="local:foreign")):
            with self.subTest(op=op["op"]), self.assertRaises(SchemaInvalid):
                ops.v6_decisions.adopt(self.db, **self.call, decision=ops.draft(op))

    def test_selection_request_points_to_original_role_and_accepts_correction(self):
        ops.RequestIdentity.start(self, ("signal", "control?", "baseline"))
        parent = ops.node([dict(role="readings", ref=self.a)], capability=ops.series.METHOD, node="local:split")
        child = ops.node([dict(role="baseline", ref="local:split", output="next.json"),
                          dict(role="signal", ref="local:split")])
        with self.assertRaises(SchemaInvalid) as error:
            ops.v6_decisions.adopt(self.db, **self.call, decision=ops.draft(parent, child))
        details = error.exception.details
        self.assertEqual(details["reason"], "selection_required")
        self.assertEqual(details["field"], "ops[1].inputs[1].output")
        self.assertEqual(details["choices"][0]["input_index"], 1)
        self.assertIn("mean.json", details["options"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM v6_nodes").fetchone()[0], 0)
        child["inputs"][1]["output"] = "mean.json"
        res = ops.v6_decisions.adopt(self.db, **dict(self.call, call_id="retry"), decision=ops.draft(parent, child))
        self.assertEqual(res["task_status"], "ACCEPTED")

    def test_official_decision_callback_named_outputs_and_exact_replay(self):
        ops.RequestIdentity.start(self, ("signal", "control?", "baseline"))
        thread, turn = self.call["thread_id"], self.call["turn_id"]
        roots = Roots(self.db, run_id=self.run, cwd=self.tmp)
        roots.active_turns[thread] = turn
        self.db.execute("UPDATE p0_roots SET tool_names_json=? WHERE thread_id=?",
                        (json.dumps([v6_native.DECIDE]), thread))
        split = ops.node([dict(role="readings", ref=self.a)], capability=ops.series.METHOD, node="local:split")
        compare = ops.node([dict(role="baseline", ref="local:split", output="next.json"),
                            dict(role="signal", ref="local:split", output="mean.json")], node="local:compare")
        call = dict(threadId=thread, turnId=turn, callId="real-call", tool=v6_native.DECIDE,
                    arguments={"decision": ops.draft(split, compare)})
        original = deepcopy(call)
        response = v6_native.call(roots, call)
        self.assertEqual(response["task_status"], "ACCEPTED")
        self.assertEqual(call, original)
        self.assertEqual(v6_native.call(roots, original), response)
        child = response["aliases"]["local:compare"]
        parent = response["aliases"]["local:split"]
        spec = json.loads(self.db.execute("SELECT spec_json FROM v6_nodes WHERE node_id=?", (child,)).fetchone()[0])
        self.assertEqual(spec["inputs"], [parent, parent])
        self.assertEqual(spec["input_ports"], [{"index": 0, "output": "mean.json"}, {"index": 1, "output": "next.json"}])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM v6_nodes").fetchone()[0], 2)
        result = graph.NamedOutputs.settle(self, [child], self.db)[child]
        self.assertEqual(ops.ArtifactService(self.db).read_json(result["result_ref"]), {"difference": 4})
