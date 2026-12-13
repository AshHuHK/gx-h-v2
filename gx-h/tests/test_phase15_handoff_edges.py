"""Cross-run learning only attributes a handoff to a proven data source."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gx_core.hostobs.app_server_client import NO_TOOL_RESPONSE, ReceivedMessage
from gx_core.p0 import cross_run_rsi, v6_jobs, v6_native
from gx_core.p0.roots import Roots
from tests import test_phase1_operations as prior
from tests.test_v6_decisions import draft


class HandoffEdges(unittest.TestCase):
    def admit(self, inputs, waits):
        prior.RequestIdentity.start(self)
        self.enterContext(patch.dict(os.environ, GX_ENABLE_CROSS_RUN_RSI="true", GX_RSI_MODE="shadow",
                                     GX_SITE_RSI_DB=str(self.tmp / "site.db")))
        thread, turn = self.call["thread_id"], self.call["turn_id"]
        self.db.execute("UPDATE p0_roots SET tool_names_json=? WHERE thread_id=?",
                        (json.dumps([v6_native.DECIDE]), thread))
        roots = Roots(self.db, run_id=self.run, cwd=self.tmp)
        roots.active_turns[thread] = turn
        roots.delivery.attribution.start(thread, turn)
        decision = draft(
            prior.FUNDED,
            prior.node([self.a, self.b], node="local:wait"),
            prior.node([self.a], capability=prior.series.METHOD, node="local:source"),
            prior.node(inputs or [self.b], node="local:child", depends_on=waits,
                       input_ports=[dict(index=i, output="mean.json") for i in range(len(inputs))]),
        )
        request = dict(threadId=thread, turnId=turn, callId="test", tool=v6_native.DECIDE,
                       namespace="gx", arguments=dict(decision=decision))
        with patch.object(cross_run_rsi.SiteRsiStore, "split_or_record_node_exposures") as capture:
            reply = roots._callback(ReceivedMessage(1, dict(method="item/tool/call", params=request)))
        self.assertIs(reply, NO_TOOL_RESPONSE, reply)
        capture.assert_called_once()
        nodes = capture.call_args.kwargs["nodes"]
        self.rows = [self.db.execute("SELECT * FROM v6_nodes WHERE node_id=?", (n["node_ref"],)).fetchone()
                     for n in nodes]
        self.child = self.rows[-1]
        self.exposure = nodes[-1]["handoff_edge"]

    def settle_failure(self):
        self.assertTrue(v6_jobs._finish(self.db, self.child, "FAILED", reason="reader failed"))
        receipt = self.db.execute("SELECT latest_receipt_json FROM p0_fault_incidents WHERE latest_node_id=?",
                                  (self.child["node_id"],)).fetchone()[0]
        return json.loads(receipt)["coalescing_key_5tuple"]

    def test_wait_order_does_not_change_admission_or_failure_attribution(self):
        for waits in (["local:wait", "local:source"], ["local:source", "local:wait"]):
            with self.subTest(waits=waits):
                try:
                    self.admit(["local:source"], waits)
                    key = self.settle_failure()
                    self.assertEqual(key["handoff_edge"], "instrument-series@1->compare-series@1")
                    self.assertEqual(key["input_origin"], "origin:instrument-series@1:" + self.rows[1]["branch_id"])
                    self.assertEqual(self.exposure, "instrument-series->compare-series")
                finally:
                    self.doCleanups()

    def test_distinct_input_producers_are_not_disambiguated_by_order(self):
        self.admit(["local:wait", "local:source"], ["local:source", "local:wait"])
        key = self.settle_failure()
        self.assertEqual(key["handoff_edge"], "unattributed")
        self.assertNotIn("origin:compare-series", key["input_origin"])
        self.assertIsNone(self.exposure)

    def test_raw_artifact_and_wait_only_dependency_have_no_producing_method(self):
        self.admit([], ["local:wait"])
        key = self.settle_failure()
        self.assertEqual(key["handoff_edge"], "unattributed")
        self.assertEqual(key["input_origin"], "artifact:" + self.b)
        self.assertIsNone(self.exposure)

    def test_frozen_binding_takes_priority_over_the_graph(self):
        self.admit(["local:wait", "local:source"], ["local:wait", "local:source"])
        # Simulate a binder selecting only the second graph input for this attempt.
        edge = dict(role="readings", input_index=1, upstream_node_id=self.rows[1]["node_id"],
                    source_artifact_ref=self.a, artifact_ref=self.a, consumption_path="named_port",
                    upstream_output_name="mean.json")
        self.db.execute(
            "INSERT INTO v6_job_attempts(node_id,run_id,operation_key,plan_key,exec_key,identity_json,"
            "request_json,request_sha256) VALUES(?,?,?,?,?,?,?,?)",
            (self.child["node_id"], self.run, self.child["operation_key"], "p", "e", "{}",
             json.dumps({"binding": {"input_edges": [edge]}}), "a" * 64))
        key = self.settle_failure()
        self.assertEqual(key["handoff_edge"], "instrument-series@1->compare-series@1")
        self.assertIsNone(self.exposure)

    def test_unattributed_node_cannot_inherit_edge_or_outcome_from_a_hint(self):
        self.admit(["local:wait", "local:source"], ["local:source", "local:wait"])
        site = cross_run_rsi.SiteRsiStore(Path(self.enterContext(tempfile.TemporaryDirectory())) / "site.db")
        edge = "instrument-series->compare-series"
        site.extract_experience(
            experience_id="series", kind="ToolPrior", capability_id="compare-series",
            capability_version=prior.COMPARE, handoff_edge=edge, applicability={}, hint_title="Series",
            hint_body="Compare means.", source_run_id="other", explicit_retry_link_verified=True,
            chain_integrity_verified=True)
        policy = dict(enabled=True, mode="shadow")
        match = dict(run_id=self.run, task_ref=self.call["task_id"], seat_scope="run", capability_version=prior.COMPARE,
                     input_conditions={}, rollout_policy=policy)
        self.assertEqual(len(site.match_hints_for_seat(**match)["exposures"]), 1)
        self.assertEqual(site.match_hints_for_seat(**match, node_ref=self.child["node_id"])["exposures"], [])
        self.settle_failure()
        self.assertEqual(site.reconcile_outcomes_from_run_db(self.db, self.run), [])
        self.assertEqual(len(site.match_hints_for_seat(**match, node_ref="node_b", handoff_edge=edge)["exposures"]), 1)
