"""Frozen conditions must constrain a vote without erasing earlier exposure."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest

from gx_core.p0 import (harness_policy, observation_contract, v621_gaps, v621_metrics,
                       v622_measurement, v62_maturity, v62_outputs, v6_claims, v6_goal, v6_native)
from gx_core.p0.roots import Roots
from gx_core.persistence import store
from tests import test_phase17_equivalence as angles, test_v62_outputs as series
from tests.test_v6_decisions import bind_native_fixture, branch, draft
from tests import test_v6_named_ports as graph


class RegisteredWindow(unittest.TestCase):
    def bind(self):
        binding = bind_native_fixture(self.db, self.run, self.tmp)
        thread, turn = binding["thread_id"], binding["turn_id"]
        self.roots.active_turns[thread] = turn
        self.db.execute("UPDATE p0_roots SET tool_names_json=? WHERE thread_id=?",
                        (json.dumps([v6_native.STAGE, v6_native.DECIDE]), thread))
        self.call = dict(threadId=thread, turnId=turn)

    def request(self, tool, arguments):
        return v6_native.call(self.roots, dict(self.call, tool=tool, arguments=arguments, callId=tool))

    def stage(self, metric="reported_angle"):
        prediction = dict(data_refs=[self.raw], observable="/value", operator="gt", threshold=2,
                          target="analysis", method=dict(capability="independent@1", output="reading.json",
                                                         metric_id=metric))
        answer = self.request(v6_native.STAGE, dict(
            statement="Mean angle exceeds two degrees in the selected window", scope=series.SCOPE, level="open",
            evidence_refs=[self.raw], criteria="Compare the mean with the registered threshold.",
            rationale="Test the integration window.", limitations="This series only.", prediction=prediction))
        return answer["claim_ref"]

    def decide(self, *ops, claim=None):
        plan = draft(*ops)
        plan.update(evidence_refs=[self.raw] + ([claim] if claim else []),
                    rationale="Measure the hourly mean for this sensor.")
        return self.request(v6_native.DECIDE, {"decision": plan})

    def measure(self, actual, value, *, late=False, supplement=None, param=None, sibling=False,
                register="reported_angle", declared=True, wrong_input=False, nested=None, top_level=None):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(closing(store.open_store(self.tmp / "gx.db")))
        pkg = self.tmp / "angle"
        spec = angles.angle()
        if param:
            spec["conditions"] = {"window_s": {"param": param}}
        if nested is not None:
            spec["conditions"]["duration_minutes"] = {"const": supplement // 60}
            spec["scope"]["duration_minutes"] = "/duration_minutes"
        if not declared:
            spec.pop("conditions")
            spec.pop("observable")
        if wrong_input:
            spec["scope"]["input_sha256"] = "/input_sha256"
        angles.instrument(pkg, "independent", spec)
        if param or sibling:
            path = pkg / "independent.json"
            wrapper = json.loads(path.read_text())
            method = wrapper["manifest"]
            if param:
                method["parameter_defaults"][param] = 3600
                method["entry"]["argv_template"].insert(-1, "{param." + param + "}")
            if sibling:
                method["outputs"][0]["metric_specs"]["day"] = angles.angle(
                    conditions={"window_s": {"const": 86400}})
            path.write_text(json.dumps(wrapper))
        if supplement is not None:
            desc = pkg / "gx_plugin.json"
            plugin = json.loads(desc.read_text())
            plugin["extensions"].append(dict(id="supplement", contract="goal_method", version="1.0"))
            desc.write_text(json.dumps(plugin))
            hook = {"version": "test/1", "metric_scopes": {"reading.json": {"reported_angle": "/details"}}}
            with (pkg / "plugin.py").open("a") as f:
                f.write(f'    ctx.goal_methods.register("independent@1", science_contract=lambda cap: {hook!r})\n')
        script = pkg / "independent.py"
        source = script.read_text()
        self.assertEqual(source.count("window = 3600"), 1)
        if supplement is not None:
            source = source.replace('(Path(sys.argv[-1])', 'result["details"] = {"conditions": {"window_s": '
                                    + str(supplement) + '}}\n(Path(sys.argv[-1])')
        if nested is not None:
            source = source.replace('(Path(sys.argv[-1])',
                                    'result["duration_minutes"] = result["window_s"] // 60\n'
                                    'result["details"]["duration_minutes"] = result["duration_minutes"]\n'
                                    'result["details"]["conditions"]["duration_minutes"] = '
                                    + str(nested // 60) + '\n(Path(sys.argv[-1])')
        if top_level is not None:
            source = source.replace('(Path(sys.argv[-1])',
                                    'result["details"]["window_s"] = ' + str(top_level) + '\n(Path(sys.argv[-1])')
        if wrong_input:
            source = source.replace('(Path(sys.argv[-1])', 'result["input_sha256"] = "0" * 64\n(Path(sys.argv[-1])')
        script.write_text(source.replace("window = 3600", 'window = sample["sensor_window"]'))
        self.run, self.raw = series.start_series_goal(
            self, self.db, self.tmp, effort="medium", extra_plugins=[pkg],
            readings=dict(readings=[value - 1, value, value + 1], sensor_window=actual),
            extra_spec={"harness_policy": harness_policy.VERSION, "capabilities": [series.METHOD, "independent@1"],
                        "plugins": ["org.example.instrument-series@1.0.0", "org.example.angle@1.0.0"]})
        v6_goal.record_observation(self.db, self.run, self.raw, source="instrument", acquisition=series.acquired("s1"))
        self.roots = Roots(self.db, run_id=self.run, cwd=self.tmp)
        self.bind()
        node = dict(op="add_node", branch="local:sample", node="local:measurement", capability="independent@1",
                    inputs=[dict(role="series", ref=self.raw)], parameters={}, question="What is the hourly mean?")
        added = self.decide({**branch(), "budget_limits": {"job_submissions": 1, "cpu_seconds": 90}},
                            node, claim=None if late else self.stage(register))
        key = added["aliases"]["local:measurement"]
        state = graph.NamedOutputs.settle(self, [key], self.db)[key]
        self.assertEqual(state["status"], "SUCCEEDED")
        self.ref = state["result_ref"]
        self.metrics = {m["metric_id"]: m for m in v621_metrics.from_output(self.db, self.run, self.ref)}
        metric = self.metrics["reported_angle"]
        if supplement is not None:
            self.assertEqual(metric["conditions"]["window_s"], supplement)
            self.assertEqual(metric["scope"]["window_s"], supplement)  # legacy rendering
        elif param != "window_s":
            self.assertEqual(metric["scope"]["window_s"], actual)
        if param == "window_s":
            self.assertEqual(metric["schema"], v621_metrics.MISSING)
        v6_goal.ensure_task(self.db, self.run)
        if late:
            self.bind()
            self.decide(claim=self.stage())
        revision, = v6_claims.current(self.db, self.run)
        with closing(store.open_store(self.tmp / "gx.db")) as cold:
            self.assertEqual(revision["maturity"], v62_maturity.recompute(cold, self.run, revision["claim_revision_id"]))
        m = revision["maturity"]
        self.reg = m["registration"]
        self.fact = v62_outputs.classify(self.db, self.run, self.ref)
        if supplement is not None:
            reason, reading = v622_measurement.match(self.db, self.reg, self.fact)
            self.assertIsNone(reason)
            self.assertEqual(reading["metric_scope"]["window_s"], actual)
            self.assertEqual(reading["metric_ref"], metric["metric_ref"])
        return m

    def test_controls(self):
        for value, direction in ((1, "opposed"), (3, "supported")):
            with self.subTest(value=value):
                m = self.measure(3600, value)
                self.assertEqual((m["stage"], m["direction"]), ("tested", direction))

    def test_wrong_window_does_not_vote(self):
        for value in (1, 3):
            with self.subTest(value=value):
                m = self.measure(86400, value)
                self.assertEqual(m["results"], [])
                self.assertEqual(m["direction"], "undetermined")
                self.assertIn("observation_scope_conflict", [g["kind"] for g in m["gaps"]])

    def test_wrong_window_still_known_at_later_registration(self):
        m = self.measure(86400, 3, late=True)
        self.assertTrue(m["preexisting_result"])
        self.assertTrue(all(m["registration"]["known_at_registration"].values()))
        self.assertEqual(m["material_coverage"][0]["qualification"], "retrospective")
        self.assertEqual(m["direction"], "undetermined")
        self.assertIn("observation_scope_conflict", [g["kind"] for g in m["gaps"]])

    def test_context_cannot_cover_a_conflict(self):
        m = self.measure(86400, 3, supplement=3600)
        self.assertEqual(m["results"], [])
        self.assertIn("observation_scope_conflict", [g["kind"] for g in m["gaps"]])

    def test_context_cannot_replace_an_observed_value(self):
        m = self.measure(3600, 3, supplement=86400)
        self.assertEqual(m["results"], [])
        self.assertIn("observation_scope_conflict", [g["kind"] for g in m["gaps"]])

    def test_renamed_parameter(self):
        m = self.measure(86400, 3, param="duration")
        self.assertEqual(m["results"], [])
        self.assertIn("observation_scope_conflict", [g["kind"] for g in m["gaps"]])

    def test_same_parameter_is_not_unseen(self):
        m = self.measure(86400, 3, param="window_s", late=True)
        self.assertTrue(m["preexisting_result"])
        self.assertEqual(m["material_coverage"][0]["qualification"], "retrospective")
        self.assertIn("observation_scope_conflict", [g["kind"] for g in m["gaps"]])

    def test_other_metric_in_same_output_is_usable(self):
        m = self.measure(86400, 3, sibling=True)
        self.assertEqual(self.metrics["day"]["schema"], v621_metrics.SCHEMA)
        self.assertEqual(m["results"], [])
        self.assertIn("observation_scope_conflict", [g["kind"] for g in m["gaps"]])
        day = self.measure(86400, 3, sibling=True, register="day")
        self.assertEqual((day["stage"], day["direction"]), ("tested", "supported"))

    def test_gap_uses_same_vote_rule_and_legacy_pin_replays(self):
        self.measure(86400, 3)
        reg = self.reg
        pin = reg["method_pin"]
        criterion = dict(nature="analysis", data_ref=self.raw, data_sha256=reg["data"][0]["sha256"],
                         applicability=reg["claim_scope"], method=pin["capability"],
                         method_sha256=pin["manifest_sha256"], output_name=pin["output"],
                         method_pin=pin, op="finite", measurement_schema=None, observable="/value")
        self.assertEqual(v621_gaps._match(self.db, self.fact, criterion, reg["event_id"]),
                         ("observation_scope_conflict", None))
        # A conflicting observation on another material is not this material's conflict.
        other = {self.raw: ["0" * 64]}
        self.assertEqual(v621_gaps._match(self.db, self.fact, criterion, reg["event_id"], endpoint=({}, {}, other)),
                         ("different_material", None))
        end = self.db.execute("SELECT max(event_id) FROM events").fetchone()[0]
        _, gaps, _ = v62_maturity._results(self.db, self.run, {"decision_scope": "run"}, reg, end, bindings=other)
        self.assertEqual([g["kind"] for g in gaps if g.get("artifact_ref") == self.ref],
                         ["no_individual_material_attribution"])
        old = {k: v for k, v in pin.items() if k != "scope_rule"}
        self.assertEqual(v621_gaps._match(self.db, self.fact, dict(criterion, method_pin=old),
                                         reg["event_id"])[0], "matched")

    def test_known_before_includes_conflicting_readings(self):
        for param in (None, "duration", "window_s"):
            with self.subTest(param=param):
                self.measure(86400, 3, param=param)
                end = self.db.execute("SELECT max(event_id) FROM events").fetchone()[0]
                reg = dict(self.reg, event_id=end)
                self.assertTrue(v62_maturity._known_before(self.db, reg, end))
                reason, value, _, reading = v62_maturity._reading(self.db, reg, self.fact)
                self.assertIsNone(reason)
                self.assertEqual(value, 3)
                self.assertEqual(reading["scope_issue"], "observation_scope_conflict")
                self.assertEqual(reading["metric_ref"], self.metrics["reported_angle"]["metric_ref"])

    def test_wrong_input_is_not_only_a_parameter_mismatch(self):
        m = self.measure(86400, 3, param="window_s", wrong_input=True, late=True)
        self.assertFalse(m["preexisting_result"])
        self.assertEqual(m["results"], [])
        self.assertIn("unavailable_metric", [gap["kind"] for gap in m["gaps"]])

    def test_unknown_scope_rule_and_original_pin(self):
        self.measure(86400, 3, param="window_s")
        old = dict(self.reg["method_pin"])
        self.assertEqual(old.pop("scope_rule"), observation_contract.SCOPE_RULE)
        for pin, expected in ((old, "unavailable_metric"), (dict(old, scope_rule="future"), "observation_unverified")):
            reg = dict(self.reg, method_pin=pin)
            self.assertEqual(v622_measurement.match(self.db, reg, self.fact), (expected, None))

    def test_other_run_remembers_scope_conflict_without_obtaining_a_vote(self):
        self.measure(86400, 3, param="window_s")
        spec = json.loads(self.db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (self.run,)).fetchone()[0])
        self.run = v6_goal.start(self.db, spec["inputs"]["p0_spec"], run_key="other", current=None)["run_id"]
        self.raw = json.loads(self.db.execute("SELECT inputs_json FROM runs WHERE run_id=?",
                                             (self.run,)).fetchone()[0])["files"][0]["artifact_ref"]
        v6_goal.record_observation(self.db, self.run, self.raw, source="instrument", acquisition=series.acquired("s1"))
        self.roots = Roots(self.db, run_id=self.run, cwd=self.tmp)
        self.bind()
        self.decide(claim=self.stage())
        m = v6_claims.current(self.db, self.run)[0]["maturity"]
        self.assertTrue(m["preexisting_result"])
        self.assertEqual(m["results"], [])
        self.assertNotIn(self.ref, json.dumps(m))

    def test_scope_check_unknown_and_typed_values(self):
        check = observation_contract.scope_issue
        spec = angles.angle(conditions={"window_s": {"param": "win"}})
        self.assertEqual(check(spec, {}, {}, {}), "observation_unverified")
        self.assertEqual(check(spec, {"win": 1}, {}, {"window_s": 1}), "observation_unverified")
        self.assertEqual(check(spec, {"win": 1}, {"window_s": True}, {}), "observation_scope_conflict")
        self.assertIsNone(check(spec, {"win": 1}, {"window_s": 1.0}, {}))
        self.assertIsNone(check(dict(spec, scope={}), {"win": 1}, {}, {}))

    def test_undeclared_conditions_same_parameter_conflict_still_seen(self):
        m = self.measure(86400, 3, param="window_s", late=True, declared=False)
        self.assertTrue(m["preexisting_result"])
        self.assertEqual(m["results"], [])
        self.assertIn("observation_scope_conflict", [g["kind"] for g in m["gaps"]])
        old = {k: v for k, v in self.reg["method_pin"].items() if k != "scope_rule"}
        self.assertEqual(v622_measurement.match(self.db, dict(self.reg, method_pin=old), self.fact),
                         ("unavailable_metric", None))

    def test_nested_conflict_cannot_hide_behind_top_level_condition(self):
        m = self.measure(3600, 3, supplement=3600, nested=86400)
        self.assertEqual(m["results"], [])
        self.assertIn("observation_scope_conflict", [g["kind"] for g in m["gaps"]])

    def test_unlisted_condition_name_at_top_level(self):
        m = self.measure(3600, 3, supplement=3600, top_level=86400)
        self.assertEqual(m["results"], [])
        self.assertIn("observation_scope_conflict", [g["kind"] for g in m["gaps"]])

    def test_malformed_input_never_recovered_preserves_error_priority(self):
        spec = angles.angle(scope={"window_s": "/window_s", "input_sha256": "/sha"})
        for invalid in ([], ["x"], "wrong"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(
                    ValueError, "^output scope differs from admitted method parameters$") as exc:
                v621_metrics.bound_reading(spec, dict(window_s=86400, sha=invalid, value=1),
                                           {"window_s": 3600}, [{"sha256": "x"}])
            self.assertIsNone(exc.exception.fields)

    def test_missing_declared_pointer_not_recovered(self):
        m = self.measure(None, 3, param="window_s", late=True)
        self.assertFalse(m["preexisting_result"])
        self.assertEqual(m["results"], [])
        self.assertIn("unavailable_metric", [g["kind"] for g in m["gaps"]])
