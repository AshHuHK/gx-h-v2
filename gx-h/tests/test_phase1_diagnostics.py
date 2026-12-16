"""Exercise method validation and the official tool reply on a local numeric series."""
from contextlib import closing
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from unittest.mock import patch

from gx_core.errors import SchemaInvalid
from gx_core.hostobs.app_server_client import NO_TOOL_RESPONSE, ReceivedMessage
from gx_core.native_release import native_state
from gx_core.p0 import harness_policy, prerequisites, response_attribution, v6_decisions, v6_jobs, v6_method_context, v6_native
from gx_core.p0.roots import Roots
from gx_core.persistence import store
from tests import test_p0_roots, test_v62_outputs as series
from tests.test_v6_decisions import bind_native_fixture


class MethodDiagnostics(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(native_state(tmp))
        package = shutil.copytree(series.FIXTURE, tmp / "package")
        path = package / "series.json"
        doc = json.loads(path.read_bytes())
        method = doc["manifest"]
        method["entry"]["argv_template"][-1:-1] = ["--control={in.control?}", "{param.aggregate}"]
        method["parameter_defaults"] = {"aggregate": "mean"}
        path.write_text(json.dumps(doc))
        descriptor = package / "gx_plugin.json"
        description = json.loads(descriptor.read_bytes())
        description["extensions"].append(dict(id="method", contract="goal_method", version="1.0"))
        descriptor.write_text(json.dumps(description))
        (package / "plugin.py").write_text("""
def validate(ctx, capability, refs, params, *, producers):
    if set(params) != {"aggregate"}:
        ctx.parameter_error(next(iter(set(params) - {"aggregate"})), options=["aggregate"])
    if params["aggregate"] not in ("mean", "median", "broken"):
        ctx.binding_error("parameters.aggregate", "Invalid input JSON aggregate", [])

def bind(ctx, capability, refs, params):
    if params["aggregate"] == "broken":
        raise ValueError("input JSON parameter private-marker")
    return dict(zip(("readings", "control"), refs)), params

def register(ctx):
    ctx.capabilities.add_manifest('series.json')
    ctx.goal_methods.register('instrument-series@1', validate=validate, bind=bind)
""")
        self.enterContext(patch.object(series, "FIXTURE", package))
        self.db = self.enterContext(closing(store.open_store(tmp / "gx.db")))
        self.run, self.ref = series.start_series_goal(
            self, self.db, tmp, extra_spec={"harness_policy": harness_policy.VERSION})
        call = bind_native_fixture(self.db, self.run, tmp)
        self.thread, self.turn = call["thread_id"], call["turn_id"]
        self.db.execute("UPDATE p0_roots SET tool_names_json=? WHERE thread_id=?",
                        (json.dumps([v6_native.DECIDE, "gx_task_context"]), self.thread))
        self.roots = Roots(self.db, run_id=self.run, cwd=tmp)
        self.roots.active_turns[self.thread] = self.turn
        self.roots.delivery.attribution.start(self.thread, self.turn)

    def submit(self, call, params, *, inputs=None):
        node = dict(op="add_node", capability=series.METHOD, question="Aggregate the sample.",
                    inputs={"readings": self.ref} if inputs is None else inputs, parameters=params)
        args = dict(decision=dict(ops=[node], rationale="Compare the sample."))
        request = dict(threadId=self.thread, turnId=self.turn, callId=call, tool=v6_native.DECIDE,
                       namespace="gx", arguments=args)
        reply = self.roots._callback(ReceivedMessage(1, dict(method="item/tool/call", params=request)))
        if reply is NO_TOOL_RESPONSE:
            return reply
        return json.loads(reply["contentItems"][0]["text"])

    def diagnostics(self):
        return {call: json.loads(raw) for call, raw in self.db.execute(
            "SELECT call_id,diagnostic_json FROM p0_response_tools WHERE source LIKE 'GX%' AND diagnostic_json IS NOT NULL")}

    def test_unknown_name_and_explicit_bad_value(self):
        for name, value in (("summary", "mean"), ("aggregate", "bad")):
            with self.subTest(name=name):
                reply = self.submit(name, {name: value})
                self.assertEqual(reply.get("reason"), "invalid_parameter", reply)
                self.assertEqual(reply.get("field"), "ops[0].parameters." + name, reply)
                self.assertEqual(reply["allowed_parameters"], ["aggregate"])
                if name == "summary":
                    self.assertEqual(reply["options"], ["aggregate"])
                self.assertNotIn("valid_syntax", reply)
                self.assertNotIn("prerequisite_receipt", reply)
                # A diagnostic seat may appear once after the original refusal was durably saved.
                replay = self.submit(name, {name: value})
                self.assertEqual({k: v for k, v in reply.items() if k != "diagnostic_module_id"}, replay)
                event = self.diagnostics()[name]
                self.assertEqual(event["path"], "v6_native")
                self.assertEqual(event["stage"], "validate")
                expected_pub_field = reply["field"] if name == "aggregate" else "ops[0].parameters"
                self.assertEqual(event["field"], expected_pub_field)
                self.assertEqual(event["reason"], reply["reason"])
                receipt = self.db.execute("SELECT result_json FROM p0_root_calls WHERE call_id=?", (name,)).fetchone()
                self.assertEqual(json.loads(receipt[0])["decision_refusal"]["details"]["field"], reply["field"])
        group, = response_attribution.callback_report(self.db, self.run)
        self.assertEqual((group["known_reason"], group["attempts"]), (2, 2))
        self.assertNotIn("without_receipt", group)
        self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE kind='v624.decision.rejected'").fetchone()[0], 2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)

    def test_unknown_bind_failure_is_not_reclassified(self):
        reply = self.submit("bind", {"aggregate": "broken"})
        self.assertEqual(reply.get("code"), "SCHEMA_INVALID", reply)
        self.assertNotIn(reply.get("reason"), ("prerequisite_missing", "invalid_parameter"), reply)
        self.assertNotIn("prerequisite_receipt", reply)
        self.assertNotIn("valid_syntax", reply)
        event = self.diagnostics()["bind"]
        self.assertEqual(event["stage"], "bind")
        self.assertIsNone(event["reason"])
        self.assertNotIn("private-marker", json.dumps(event))
        self.assertNotIn("private-marker", json.dumps(reply))
        self.assertEqual(reply, self.submit("bind", {"aggregate": "broken"}))
        private = self.db.execute("SELECT result_json FROM p0_root_calls WHERE call_id='bind'").fetchone()
        self.assertIn("private-marker", private[0])
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)

    def test_required_role_is_missing(self):
        reply = self.submit("missing", {}, inputs={"control": self.ref})
        self.assertEqual(reply.get("reason"), "prerequisite_missing", reply)
        self.assertEqual(reply["field"], "ops[0].inputs")
        self.assertIn("readings", json.dumps(reply["prerequisite_receipt"]))

        self.assertEqual(self.diagnostics()["missing"]["reason"], "prerequisite_missing")
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)

    def assert_accepted(self, params, effective):
        self.assertIs(self.submit("accept", params), NO_TOOL_RESPONSE)
        self.assertEqual(self.diagnostics()["accept"]["code"], "ACCEPTED")
        row, = self.db.execute("SELECT * FROM v6_nodes")
        spec = json.loads(row["spec_json"])
        self.assertEqual(spec["parameters"], params)
        edges = []
        refs = v6_jobs._dependencies(self.db, row, spec, graph_inputs=edges)
        v6_jobs._compile(self.db, row, refs, graph_inputs=edges)
        request, = self.db.execute("SELECT request_json FROM v6_job_attempts")
        self.assertEqual(json.loads(request[0])["parameters"], {"aggregate": effective})

    def test_implicit_branch_and_repeated_method_preserve_the_second_source_index(self):
        node = dict(op="add_node", capability=series.METHOD, question="Aggregate the series.",
                    inputs=[self.ref], parameters={})
        args = dict(decision=dict(ops=[node, {**node, "parameters": {"aggregate": "bad"}}],
                                  rationale="Compare measurements."))
        request = dict(threadId=self.thread, turnId=self.turn, callId="second", tool=v6_native.DECIDE,
                       namespace="gx", arguments=args)
        result = self.roots._callback(ReceivedMessage(1, dict(method="item/tool/call", params=request)))
        reply = json.loads(result["contentItems"][0]["text"])
        self.assertEqual(reply.get("field"), "ops[1].parameters.aggregate", reply)
        self.assertEqual(self.db.execute("SELECT count(*) FROM v6_nodes").fetchone()[0], 0)

    def test_omitted_optional_role_and_default_value(self):
        self.assert_accepted({}, "mean")

    def test_corrected_explicit_value_after_a_refusal(self):
        self.assertEqual(self.submit("refuse", {"aggregate": "bad"})["reason"], "invalid_parameter")
        self.assert_accepted({"aggregate": "median"}, "median")
        self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE kind='v624.decision.corrected'").fetchone()[0], 1)

    def test_cannot_write_diagnostic_still_delivers_the_same_reply(self):
        self.db.execute("""CREATE TEMP TRIGGER fail_diagnostic BEFORE INSERT ON p0_response_tools
                        WHEN NEW.diagnostic_json IS NOT NULL BEGIN SELECT RAISE(ABORT, 'unavailable'); END""")
        with self.assertLogs("gx_core.p0.response_attribution", "WARNING"):
            first = self.submit("original", {"aggregate": "wrong"})
        observer = self.roots.delivery.attribution
        self.assertEqual(observer.callback_gaps["write_failure"], 1)
        observer.callback_diagnostics = False
        self.assertEqual(first, self.submit("original", {"aggregate": "wrong"}))
        self.assertEqual(self.db.execute("SELECT count(*) FROM p0_root_calls").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM events WHERE kind='v624.decision.rejected'").fetchone()[0], 1)
        group, = response_attribution.callback_report(self.db, self.run)
        self.assertEqual((group["unobserved"], group["attempts"]), (1, 1))

    def test_observation_cannot_roll_back_an_existing_transaction(self):
        self.db.execute("""CREATE TEMP TRIGGER fail_diagnostic BEFORE INSERT ON p0_response_tools
                        BEGIN SELECT RAISE(ROLLBACK, 'unavailable'); END""")
        self.db.execute("BEGIN")
        try:
            with self.assertRaisesRegex(RuntimeError, "outside the GX writer"):
                self.submit("pending", {})
            self.assertTrue(self.db.in_transaction)
            self.assertEqual(self.roots.delivery.attribution.callback_gaps["active_transaction"], 1)
        finally:
            self.db.rollback()

    def test_unexpected_exception_survives_observer_failure(self):
        with patch.object(self.roots, "_call", side_effect=RuntimeError("original")), patch.object(
                self.roots.delivery.attribution, "outcome", side_effect=RuntimeError("observer")):
            with self.assertLogs("gx_core.p0.roots", "WARNING"), self.assertRaisesRegex(RuntimeError, "original"):
                self.submit("unexpected", {})

    def test_unlinked_no_turn_does_not_change_usage(self):
        request = dict(threadId=self.thread, callId="missing-turn", tool=v6_native.DECIDE,
                       namespace="gx", arguments={"script": "must not escape"})
        before = response_attribution.report(self.db, self.run)
        for _ in range(2):
            reply = self.roots._callback(ReceivedMessage(1, dict(method="item/tool/call", params=request)))
            self.assertFalse(reply["success"])
        self.assertEqual(before, response_attribution.report(self.db, self.run))
        event = self.diagnostics()["missing-turn"]
        self.assertIsNone(event["root_key"])
        self.assertNotIn("must not escape", json.dumps(event))
        group, = response_attribution.callback_report(self.db, self.run)
        self.assertEqual((group["attempts"], group["unknown_reason"], group["without_receipt"]), (1, 1, 1))


class PassiveDiagnostics(unittest.TestCase):
    def test_manifest_only_unknown_parameter_with_a_default_already_resolved(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        package = shutil.copytree(series.FIXTURE, tmp / "ordinary")
        path = package / "series.json"
        doc = json.loads(path.read_bytes())
        method = doc["manifest"]
        method["entry"]["argv_template"][-1:-1] = ["--control={in.control?}", "{param.aggregate}"]
        method["parameter_defaults"] = {"aggregate": "mean"}
        path.write_text(json.dumps(doc))
        self.enterContext(patch.object(series, "FIXTURE", package))
        db = self.enterContext(closing(store.open_store(tmp / "gx.db")))
        run, ref = series.start_series_goal(self, db, tmp, extra_spec={"harness_policy": harness_policy.VERSION})
        call = bind_native_fixture(db, run, tmp)
        op = dict(op="add_node", capability=series.METHOD, question="Summarize the series.",
                  inputs=[ref], parameters={"summary": "mean"})
        with self.assertRaises(SchemaInvalid) as caught:
            v6_decisions.adopt(db, **call, decision=dict(ops=[op], rationale="Summarize the series."))
        details = caught.exception.details
        self.assertEqual(details["reason"], "invalid_parameter")
        self.assertEqual(details["field"], "ops[0].parameters.summary")
        self.assertEqual(details["validation_stage"], "manifest")
        self.assertNotIn("valid_syntax", details)
        self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)

    def test_known_field_no_invented_allow_list_or_rewritten_request(self):
        op = {"op": "add_node", "node": "local:abc", "capability": series.METHOD,
              "parameters": {"aggregate": "unsupported"}}
        error = SchemaInvalid("Unknown", details={"reason": "invalid_parameter", "parameter": "aggregate"})
        scope = dict(enabled={series.METHOD}, selectable={}, disabled=set(), is_banned=lambda _: False)
        prerequisites.attach_non_prerequisite_syntax({"ops": [op]}, error, scope)
        self.assertNotIn("valid_syntax", error.details)
        self.assertNotIn("allowed_parameters", error.details)
        self.assertNotIn("[]", error.suggested_recovery)
        self.assertEqual(op["parameters"]["aggregate"], "unsupported")

    def test_no_declared_cli_slots_is_not_a_parameter_ban_for_custom_callbacks(self):
        manifest = {"entry": {"argv_template": ["measure"]}}
        error = SchemaInvalid("bad input", details={"validation_stage": "validate", "parameter": "window"})
        v6_method_context.annotate_parameters(error, manifest, {"window": 0})
        self.assertNotIn("allowed_parameters", error.details)
        error = SchemaInvalid("unknown", details={"validation_stage": "manifest", "reason": "invalid_parameter"})
        v6_method_context.annotate_parameters(error, manifest, {"window": 0})
        self.assertEqual(error.details["allowed_parameters"], [])
        self.assertEqual(error.details["parameter"], "window")

    def test_non_validation_exceptions_and_grouped_counts_are_not_material_misses(self):
        def reject():
            raise TypeError("Missing input JSON")
        for stage in ("bind", "dependencies", "tool", "validate"):
            with self.assertRaises(SchemaInvalid) as caught:
                v6_method_context.invoke(reject, _gx_stage=stage)
            error = caught.exception
            self.assertEqual(error.details["validation_stage"], stage)
            error.details.update(declared_input_roles=["readings"], input_count=3)
            self.assertFalse(prerequisites.is_prerequisite_error(error))
            self.assertNotIn("reason", error.details)

    def test_direct_child_ownership_and_no_unverified_attribution(self):
        f = test_p0_roots.DurableRoots()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.child_research()
        f.child_spawn()
        def call(name, tid, turn, args):
            request = dict(threadId=tid, turnId=turn, callId=name, tool="gx_task_context", arguments=args)
            return f.roots._callback(ReceivedMessage(1, dict(method="item/tool/call", params=request)))
        self.assertFalse(call("unverified", "child", "ct", {})["success"])
        f.roots._request = lambda *a, **kw: {"thread": f.child_facts()}
        f.roots.poll()
        for index in range(2):
            self.assertTrue(call("child-ok", "child", "ct", {})["success"])
            self.assertTrue(call("root-ok", f.pid, "turn", {})["success"])
        self.assertFalse(call("child-bad", "child", "ct", {"script": "must not escape"})["success"])
        self.assertFalse(call("root-bad", f.pid, "expired", {})["success"])
        rows = {call: json.loads(raw) for call, raw in f.conn.execute(
            "SELECT call_id,diagnostic_json FROM p0_response_tools WHERE source LIKE 'GX%'")}
        self.assertEqual(len(rows), 5)
        self.assertIsNone(rows["unverified"]["root_key"])
        self.assertEqual(rows["child-ok"]["path"], "native_child")
        self.assertEqual(rows["root-ok"]["path"], "roots")
        digest = json.loads(f.parent["effective_profile_json"])["dynamic_tools_sha256"]
        self.assertEqual(rows["root-ok"]["dynamic_tools_sha256"], digest)
        self.assertIsNone(rows["child-ok"]["dynamic_tools_sha256"])
        self.assertIsNone(rows["unverified"]["dynamic_tools_sha256"])

        self.assertEqual(rows["child-ok"]["root_key"], rows["root-ok"]["root_key"])
        self.assertEqual(rows["child-bad"]["code"], "SCHEMA_INVALID")
        self.assertEqual(rows["root-bad"]["code"], "SCOPE_DENIED")
        self.assertNotIn("must not escape", json.dumps(rows))
        for name, tid, turn in (("root", f.pid, "turn"), ("child", "child", "ct")):
            f.roots.delivery.attribution.callback_diagnostics = False
            plain = call("off-" + name, tid, turn, {})
            f.roots.delivery.attribution.callback_diagnostics = True
            with patch.object(f.roots.delivery.attribution, "outcome", side_effect=RuntimeError("down")):
                with self.assertLogs("gx_core.p0.roots", "WARNING"):
                    self.assertEqual(call("failed-" + name, tid, turn, {}), plain)
