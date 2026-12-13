"""A delivered Module report inherits the conditions of its exact named Job output."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest

from acceptance.v622.test_close import CloseStudy, actual_packet
from acceptance.v62a.interleavings_fixture import draft
from gx_core.artifacts import ArtifactService
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.native_release import native_state
from gx_core.p0 import harness_policy, v621_metrics, v623_endpoints, v6_goal, v6_native
from gx_core.persistence import store
from tests import test_v62_outputs as series
from tests.test_phase17_equivalence import angle, instrument


class SensorStudy(CloseStudy):
    def enterContext(self, ctx):
        return self.stack.enter_context(ctx)

    def _start_goal(self):
        self.state.mkdir()
        pkg = self.directory / "angle"
        spec = angle() if self.spec_updates["declared"] else angle(conditions=None, observable=None)
        instrument(pkg, "independent", spec, measured_window=self.spec_updates["window"])
        if self.spec_updates["missing"]:
            path = pkg / "independent.json"
            wrapper = json.loads(path.read_text())
            wrapper["manifest"]["outputs"][0]["metric_specs"]["absent"] = angle(pointer="/absent")
            path.write_text(json.dumps(wrapper))
        budget = dict(job_submissions=10, worker_tasks=40, cpu_seconds=600, api_calls=40, tokens=90000,
                      gpu_jobs=0, gpu_minutes=0, wall_hours=2)
        settings = dict(harness_policy=harness_policy.VERSION, run_budget=budget, workspace_budget=budget,
                        turn_token_budget=1000, research_modules=["ad_hoc@1"],
                        plugins=["org.example.instrument-series@1.0.0", "org.example.angle@1.0.0"],
                        capabilities=["independent@1", series.METHOD])
        with native_state(self.state), closing(store.open_store(self.state / "gx.db")) as db:
            run, raw = series.start_series_goal(self, db, self.directory, effort="medium", extra_plugins=[pkg],
                                               extra_spec=settings)
            v6_goal.record_observation(db, run, raw, source="meter", acquisition=series.acquired("test"))


class ReportComparisonConditions(unittest.TestCase):
    def compare(self, window, *, declared=True, missing=False, conflict=False):
        work = Path(self.enterContext(tempfile.TemporaryDirectory())) / "study"
        s = self.enterContext(SensorStudy(work, spec_updates=dict(window=window, declared=declared, missing=missing)))
        raw, = s.materials
        grant = s.call(s.lead, "gx_open_module", dict(
            question="Measure the average.", input_refs=[raw], expected_output="Report the sensor average.",
            capabilities=["independent@1"], operation_key="measure",
            sub_budget=dict(api_calls=6, worker_tasks=6, tokens=6000, cpu_seconds=180, job_submissions=2)), "delegate")
        worker = s.bind(grant["task_id"])
        branch = dict(op="open_branch", branch="local:sample", hypothesis="Clock drift", alternative="No drift",
                      method_family="measurements", discriminating_observation="Angle", stop_condition="After inspection",
                      budget_limits=dict(job_submissions=2, cpu_seconds=120))
        plan = draft(branch, evidence=[raw])
        plan.update(rationale="Inspect the average.", comparison_plan=dict(
            branch="local:sample", material_role="series", reference_refs=[raw],
            method=dict(capability="independent@1", parameters={"precision": "fp64"},
                        output_name="reading.json", metric_id="reported_angle", unit="deg")))
        comparison = s.call(s.lead, v6_native.DECIDE, dict(decision=plan), "register")["comparison"]
        op = dict(op="add_node", node="local:meter", branch=grant["branch_id"], capability="independent@1",
                  inputs=[dict(role="series", ref=raw)], parameters={}, question="Measure angle.")
        request = draft(op, watches=[dict(event="job_settled", subject_ref="local:meter")])
        scheduled = s.call(worker, v6_native.DECIDE, dict(decision=request), "sample")
        output = s.settle(scheduled["aliases"]["local:meter"])["result_ref"]
        worker = s.next_actor(grant["scope"])
        if missing:
            with self.assertRaises(SchemaInvalid) as err:
                s.report(worker, output, key="missing", findings=[],
                         metric_refs=[dict(artifact_ref=output, metric_id="absent")])
            self.assertEqual(err.exception.details["metric"]["schema"], v621_metrics.MISSING)
        report = s.report(worker, output, findings=[],
                          metric_refs=[dict(artifact_ref=output, metric_id="reported_angle")])["report_ref"]
        reading, = ArtifactService(s.conn).read_json(report)["verified_metrics"]
        ref = reading["metric_ref"]
        self.assertNotIn("scope_issue", reading)
        lead = s.next_actor("run")
        packet = actual_packet(s, lead)["packet"]
        if not any(x["report_ref"] == report for x in packet["module_reports"]):
            s.call(lead, v6_native.DECIDE, dict(decision=draft()), "wait")
            lead = s.next_actor("run")
            packet = actual_packet(s, lead)["packet"]
        projected, = [x for x in packet["module_reports"] if x["report_ref"] == report]
        short, = projected["endpoint_rows"]
        visible, = s.conn.execute("SELECT visible_refs_json FROM v6_decision_tasks WHERE task_id=?",
                                  (lead.task_id,)).fetchone()
        self.assertTrue({report, output} <= set(json.loads(visible)))

        def submit(source, key):
            body = draft(dict(op="stop_branch", branch=comparison["branch"], reason="Review interval."),
                         evidence=[source])
            body.update(rationale="Reconsider protocol.", metric_refs=[source + "#" + short["key"]],
                        comparison_id=comparison["comparison_id"], disposition="CHANGE")
            return s.call(lead, v6_native.DECIDE, dict(decision=body), key)

        before = s.head()
        with self.assertRaises(ScopeDenied) as denied:
            submit(output, "undelivered")
        self.assertEqual(denied.exception.details["reason"], "endpoint_not_received")
        self.assertEqual(s.head(), before)
        if conflict:
            with self.assertRaises(SchemaInvalid) as err:
                submit(report, "wrong-window")
            self.assertEqual(err.exception.details["reason"], "observation_scope_conflict")
            self.assertEqual(s.head(), before)
        else:
            reply = submit(report, "change")
            self.assertEqual(reply["comparison_action"]["disposition"], "CHANGE")
            self.assertEqual(reply["endpoint_use"]["receipts"][ref]["source_ref"], report)

        # The report and original share a metric_ref; catalog order conveys no authority.
        for sources in ((report, output), (output, report)):
            checks = v621_metrics.ReadingChecks()
            for source in sources:
                v623_endpoints.registered(s.conn, s.run_id, source, checks=checks)
                if source == sources[0] == report:
                    self.assertEqual(checks.issue(report, ref), "observation_unverified")
            self.assertEqual(checks.issue(report, ref), "observation_scope_conflict" if conflict else None)

    def test_hour_with_missing_sibling(self):
        self.compare(3600, missing=True)

    def test_day_cannot_vote_as_hour(self):
        self.compare(86400, conflict=True)

    def test_no_declared_conditions(self):
        self.compare(86400, declared=False)
