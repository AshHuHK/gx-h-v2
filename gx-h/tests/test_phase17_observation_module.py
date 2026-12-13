"""Current module decisions can compare their own nodes, including after a cold reopen."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from acceptance.v62a.interleavings_fixture import Scenario, draft
from gx_core.errors import SchemaInvalid
from gx_core.native_release import native_state
from gx_core.p0 import harness_policy, v6_goal, v6_native
from gx_core.persistence import store
from tests import test_v62_outputs as series
from tests.test_phase17_equivalence import angle
from tests.test_v621_named_outputs import module_fixture


class ModuleObservation(unittest.TestCase):
    def start(self, *, slow_baseline=False):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        study = tmp / "study"
        state = study / "state"
        source = module_fixture(tmp)
        card = source / "series.json"
        method = json.loads(card.read_bytes())
        metric = angle(conditions={}, scope=None)
        if slow_baseline:
            # All nodes promise 3600 s. Only B will actually measure 86400 s.
            metric = angle()
            self.gate = tmp / "release-b"
            self.addCleanup(self.gate.touch)
            method["manifest"]["parameter_defaults"] = {"sensor": "primary"}
            method["manifest"]["entry"]["argv_template"].append("{param.sensor}")
            script = source / "measure.py"
            script.write_text(script.read_text().replace("main(*sys.argv[1:])", "main(*sys.argv[1:3])") + f"""
if __name__ == "__main__":
    import time
    gate = Path({str(self.gate)!r})
    window = 86400 if sys.argv[3] == "late" else 3600
    while window == 86400 and gate.parent.exists() and not gate.exists():
        time.sleep(.025)
    mean = Path(sys.argv[2]) / "mean.json"
    mean.write_text(json.dumps(dict(json.loads(mean.read_bytes()), window_s=window)))
""")
        method["manifest"]["outputs"][0]["metric_specs"] = {"mean_angle": metric}
        method["manifest"]["method_card"]["applicable_domain"] = {"randomness": {"mode": "deterministic"}}
        card.write_text(json.dumps(method))
        with native_state(state), closing(store.open_store(state / "gx.db")) as conn:
            with patch.object(series, "FIXTURE", source):
                _, raw = series.start_series_goal(self, conn, tmp, effort="deep",
                    extra_spec={"harness_policy": harness_policy.VERSION})

        self.raw = raw
        return study

    def open_module(self, s, key, *, jobs=2):
        args = s.open_args(key, caps=[series.METHOD], inputs=[self.raw],
                           limits=dict(worker_tasks=jobs + 1, cpu_seconds=jobs * 15, api_calls=jobs + 1,
                                       tokens=(jobs + 1) * 1000, job_submissions=jobs))
        args.update(module_id="series_inventory", expected_delivery="Report the mean angle.")
        return s.call(s.lead, "gx_open_module", args, key)

    def node(self, s, actor, name, target=None, **params):
        op = s.node(actor, name, self.raw, capability=series.METHOD, parameters=params)
        op.update(inputs=[dict(role="readings", ref=self.raw)], question="What is the mean angle?")
        if target:
            op["equivalent_to"] = target
        return op

    def submit(self, s, actor, name, target=None, key=None):
        op = self.node(s, actor, name, target)
        body = draft(op, watches=[dict(event="job_settled", subject_ref="local:" + name)])
        result = s.call(actor, v6_native.DECIDE, {"decision": body}, key or name)
        return result["aliases"]["local:" + name]

    def test_same_grant_same_input_only_own_module_reference(self):
        study = self.start()

        with Scenario(study, reopen=True) as s:
            s.next_actor("run")
            peer, owner = self.open_module(s, "peer"), self.open_module(s, "owner")
            other, worker = s.next_actor(peer["scope"]), s.next_actor(owner["scope"])
            s.call(s.lead, v6_native.DECIDE, {"decision": draft()}, "seal")
            neighbor = self.submit(s, other, "peer_sample")
            baseline = self.submit(s, worker, "B")
            s.settle(neighbor)
            original = s.settle(baseline)

        with Scenario(study, reopen=True) as s:
            s.advance()
            worker = s.next_actor(owner["scope"])
            self.assertTrue(harness_policy.named_method_inputs(s.brief(worker)))

            def snapshot():
                return (s.head(), s.rows("SELECT node_id,status,job_id FROM v6_nodes ORDER BY node_id"),
                        s.rows("SELECT job_id,status FROM jobs ORDER BY job_id"))

            before = snapshot()
            with self.assertRaises(SchemaInvalid) as error:
                self.submit(s, worker, "C", neighbor, "foreign")
            self.assertEqual(error.exception.details["field"], "ops[0].equivalent_to")
            self.assertEqual(error.exception.details["reason"], "observation_unknown")
            self.assertEqual(error.exception.details["mismatch"], "reference")
            self.assertEqual(snapshot(), before)
            candidate = self.submit(s, worker, "C", baseline, "own")
            settled = s.settle(candidate)
            self.assertEqual((settled["status"], settled["job_id"]), ("REUSED", original["job_id"]))
            self.assertEqual(snapshot()[2], before[2])
            event, = s.rows("SELECT payload_json FROM events WHERE subject_id=? AND kind='v6.node.settled'", candidate)
            self.assertEqual(json.loads(event["payload_json"])["observation_equivalence"],
                             dict(status="confirmed", reason=None, equivalent_to=baseline))
            review = s.next_actor(owner["scope"])
            checks = [dict(node_id=candidate, equivalent_to=baseline, settled_status="confirmed",
                           current_status="confirmed", candidate_self_valid=True, reason=None)]
            self.assertEqual(s.brief(review)["observation_equivalences"], checks)
            self.assertEqual(v6_native.brief(s.roots._binding(review.thread))["observation_equivalences"], checks)

    def test_late_refutation_reaches_only_the_owning_module(self):
        study = self.start(slow_baseline=True)
        with Scenario(study, reopen=True) as s:
            s.next_actor("run")
            peer, owner = self.open_module(s, "peer"), self.open_module(s, "owner", jobs=3)
            other, worker = s.next_actor(peer["scope"]), s.next_actor(owner["scope"])
            s.call(s.lead, v6_native.DECIDE, {"decision": draft()}, "seal")
            # Another local settlement wakes this module while B is in flight.
            body = draft(self.node(s, worker, "B", sensor="late"), self.node(s, worker, "wake", sensor="aux"),
                         watches=[dict(event="job_settled", subject_ref="local:wake")])
            result = s.call(worker, v6_native.DECIDE, {"decision": body}, "start")
            baseline = result["aliases"]["local:B"]
            s.settle(result["aliases"]["local:wake"])
            worker = s.next_actor(owner["scope"])
            candidate = self.submit(s, worker, "C", baseline)
            self.assertEqual(s.settle(candidate)["status"], "SUCCEEDED")
            self.assertEqual(s.rows("SELECT status FROM v6_nodes WHERE node_id=?", baseline), [{"status": "RUNNING"}])
            first = s.next_actor(owner["scope"])
            check = dict(node_id=candidate, equivalent_to=baseline, settled_status="confirmed",
                         current_status="confirmed", candidate_self_valid=True, reason=None)
            self.assertEqual(s.brief(first)["observation_equivalences"], [check])
            s.call(first, v6_native.DECIDE, {"decision": draft()}, "wait")
            self.gate.touch()
            self.assertEqual(s.settle(baseline)["status"], "SUCCEEDED")
            latest = s.next_actor(owner["scope"])
            refuted = dict(check, current_status="baseline_refuted", reason="observation_scope_conflict")
            self.assertEqual(s.brief(latest)["observation_equivalences"], [refuted])
            self.assertEqual(v6_native.brief(s.roots._binding(latest.thread))["observation_equivalences"], [refuted])
            self.assertEqual(s.brief(first)["observation_equivalences"], [check])

            # Obtain fresh briefs after B finished, not the empty ones from before the claim.
            s.settle(self.submit(s, other, "peer_sample"))
            v6_goal.record_observation(s.conn, s.run_id, self.raw, source="review", acquisition=series.acquired("s1"))
            event, = s.rows("SELECT event_id FROM events WHERE kind='v6.node.settled' AND subject_id=?", baseline)
            for scope in (peer["scope"], "run"):
                actor = s.next_actor(scope)
                ctx, = s.rows("SELECT event_cursor FROM research_contexts JOIN v6_decision_tasks USING(context_ref) "
                              "WHERE task_id=?", actor.task_id)
                self.assertGreaterEqual(ctx["event_cursor"], event["event_id"])
                for brief in (s.brief(actor), v6_native.brief(s.roots._binding(actor.thread))):
                    self.assertNotIn("observation_equivalences", brief)
                    # GX identities and a reused_from reference can be visible, not the private comparison.
                    packet = json.dumps(brief)
                    for private in ('"equivalent_to"', "observation_scope_conflict", "baseline_refuted"):
                        self.assertNotIn(private, packet)
                    if scope != "run":
                        self.assertNotIn(baseline, packet)
                    for node in brief.get("nodes", ()):
                        if node["node_id"] in (candidate, baseline):
                            self.assertEqual(scope, "run")
                            self.assertIsNone(node.get("result_ref"))
                            self.assertNotIn("commission", node)
