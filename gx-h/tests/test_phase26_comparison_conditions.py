"""Exercise condition checks through the same comparison tool a Lead receives."""
import unittest
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.domain import ids
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.p0 import (observation_contract, v6_decisions, v6_native, v621_metrics,
                        v623_comparison, v623_exposure, v624_comparison)
from gx_core.persistence import store
from tests import test_phase25_condition_use as windows
from tests.test_v6_decisions import draft


class ComparisonConditions(unittest.TestCase):
    def study(self, actual, *, endpoint="reported_angle", ack=True, **settings):
        s = windows.RegisteredWindow()
        self.addCleanup(s.doCleanups)

        def open_plan(route, node, *, claim):
            request = draft({**route, "budget_limits": {"job_submissions": 2, "cpu_seconds": 90}}, node)
            request.update(evidence_refs=[s.raw, claim], rationale="Measure an angle over the specified interval.",
                           comparison_plan=dict(branch="local:sample", material_role="series", reference_refs=[s.raw],
                                                method=dict(capability="independent@1", parameters={},
                                                            output_name="reading.json", metric_id=endpoint, unit="deg")))
            return s.request(v6_native.DECIDE, {"decision": request})

        s.decide = open_plan
        s.measure(actual, 3, **settings)
        s.comparison, = v623_comparison.bindings(s.db, s.run, 1)
        s.chosen = s.metrics[endpoint]["metric_ref"]
        s.bind()
        if ack:
            thread = s.call["threadId"]
            root = s.db.execute("SELECT * FROM p0_roots WHERE thread_id=?", (thread,)).fetchone()
            delivery = s.db.execute("SELECT * FROM p0_root_deliveries WHERE thread_id=?", (thread,)).fetchone()
            with store.transaction(s.db, transaction_owner="Test", operation="accept_fixture_brief"):
                v623_exposure.brief_ack(s.db, root, delivery)
        return s

    def act(self, s, kind, *, numeric=True, call="act"):
        branch = s.comparison["branch"]
        if kind == "CHANGE":
            op = dict(op="stop_branch", branch=branch, reason="Check the actual integration interval.")
        elif kind == "STOP":
            op = dict(op="close_run", claim_refs=[], unresolved=[], reason="End the comparison.")
        else:
            op = dict(op="add_node", branch=branch, node="local:repeat", capability="independent@1",
                      inputs=[dict(role="series", ref=s.raw)], parameters={}, question="Does the mean repeat?")
        body = dict(draft(op), evidence_refs=[s.ref], rationale="Review the measurement window.",
                    comparison_id=s.comparison["comparison_id"], disposition=kind)
        if kind == "STOP":
            body["stop_reason"] = "SCIENTIFIC_COMPLETION"
        if numeric:
            body["metric_refs"] = [s.chosen]
        return v6_native.call(s.roots, dict(s.call, tool=v6_native.DECIDE, arguments={"decision": body}, callId=call))

    @staticmethod
    def state(s):
        return (v6_decisions.head(s.db, s.run), s.db.execute("SELECT count(*) FROM jobs").fetchone()[0],
                s.db.execute("SELECT count(*) FROM v6_decisions").fetchone()[0],
                [tuple(row) for row in s.db.execute("SELECT branch_id,status FROM v6_branches ORDER BY branch_id")],
                [tuple(row) for row in s.db.execute("SELECT spent_json,reserved_json FROM budgets ORDER BY budget_ref")])

    def test_action_preserves_eligible_readings(self):
        for kind in ("MAINTAIN", "CHANGE", "STOP"):
            with self.subTest(kind=kind):
                s = self.study(3600)
                result = self.act(s, kind)
                self.assertEqual(result["comparison_action"]["metric_refs"], [s.chosen])
                self.assertEqual(result["comparison_action"]["disposition"], kind)
                self.assertEqual(s.comparison.get("scope_rule"), observation_contract.SCOPE_RULE)

    def test_mismatch_rolls_back_but_allows_artifact_only_recovery(self):
        for kind in ("MAINTAIN", "CHANGE", "STOP"):
            with self.subTest(kind=kind):
                s = self.study(86400)
                before = self.state(s)
                with self.assertRaises(SchemaInvalid) as failure:
                    self.act(s, kind)
                self.assertEqual(failure.exception.details["reason"], "observation_scope_conflict")
                self.assertEqual(failure.exception.details["field"], "metric_refs")
                self.assertEqual(failure.exception.details["options"], [])
                self.assertNotIn(s.ref, str(failure.exception.details))
                self.assertEqual(self.state(s), before)
                recovered = self.act(s, "CHANGE", numeric=False, call="repair")
                action = recovered["comparison_action"]
                self.assertIn(s.ref, action["evidence_refs"])
                self.assertFalse(action.get("metric_refs"))

    def test_delivery_precedes_condition_check(self):
        s = self.study(86400, ack=False)
        with self.assertRaises(ScopeDenied) as failure:
            self.act(s, "CHANGE")
        self.assertEqual(failure.exception.details["reason"], "endpoint_not_received")

    def test_scope_before_display_and_effective_parameters(self):
        for options in ({"supplement": 3600}, {"param": "duration"}):
            with self.subTest(options=options):
                s = self.study(86400, **options)
                with self.assertRaises(SchemaInvalid) as failure:
                    self.act(s, "CHANGE")
                self.assertEqual(failure.exception.details["reason"], "observation_scope_conflict")

    def test_sibling_is_eligible_without_rereading_the_output(self):
        s = self.study(86400, sibling=True, endpoint="day")
        read = ArtifactService.read_bytes
        reads = []
        def count(assets, ref, *args, **kwargs):
            if ref == s.ref:
                reads.append(ref)
            return read(assets, ref, *args, **kwargs)
        with patch.object(ArtifactService, "read_bytes", count):
            accepted = self.act(s, "CHANGE")
        self.assertEqual(accepted["comparison_action"]["metric_refs"], [s.chosen])
        self.assertEqual(reads, [s.ref])

    def test_render_cache_cannot_grant_a_vote_or_change_presentation(self):
        s = self.study(86400, supplement=3600)
        cache = {}
        shown = v621_metrics._cited(s.db, s.run, [s.ref], cache)
        checks = v621_metrics.ReadingChecks()
        fresh = v621_metrics._cited(s.db, s.run, [s.ref], cache, checks=checks)
        self.assertEqual(fresh, shown)
        self.assertEqual(checks.issue(s.ref, s.chosen), "observation_scope_conflict")
        self.assertEqual(checks.issue("not-delivered", s.chosen), "observation_unverified")
        self.assertNotIn("scope_issue", next(m for m in fresh if m["metric_ref"] == s.chosen))

    def test_historical_unpinned_and_unknown_version(self):
        # Emulate the rule handed to the opening writer. Leave the action path unchanged.
        for pin in ({}, {"scope_rule": "future"}):
            with self.subTest(pin=pin), patch.object(observation_contract, "scope_pin", return_value=pin):
                s = self.study(86400)
            if pin:
                with self.assertRaises(SchemaInvalid) as failure:
                    self.act(s, "CHANGE")
                self.assertEqual(failure.exception.details["reason"], "observation_unverified")
            else:
                self.assertNotIn("scope_rule", s.comparison)
                original = {k: v for k, v in s.comparison.items() if k != "comparison_id"}
                self.assertEqual(s.comparison["comparison_id"], "cmp_" + ids.sha256_of_obj(original))
                result = self.act(s, "CHANGE")
                self.assertEqual(result["comparison_action"]["metric_refs"], [s.chosen])

    def test_old_and_current_choices_stay_ambiguous(self):
        s = self.study(86400)
        legacy = dict(s.comparison, comparison_id="old")
        legacy.pop("scope_rule", None)
        current = dict(s.comparison, comparison_id="new", scope_rule=observation_contract.SCOPE_RULE)
        body = dict(ops=[dict(op="stop_branch", branch=current["branch"])], metric_refs=[s.chosen])
        task = dict(run_id=s.run, scope="run", goal_version=1,
                    event_cursor=s.db.execute("SELECT max(event_id) FROM events").fetchone()[0])
        for choices in ([legacy, current], [current, legacy]):
            with patch.object(v623_comparison, "bindings", return_value=choices):
                with self.assertRaises(SchemaInvalid) as failure:
                    v624_comparison.normalize(s.db, task, body, {s.chosen: s.metrics["reported_angle"]},
                                               {s.chosen: {}}, packet={"comparisons": choices})
            self.assertEqual(failure.exception.details["reason"], "comparison_choice_required")
