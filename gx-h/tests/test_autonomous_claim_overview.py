"""A bounded Lead decision must see contrary, uncertain and missing outcomes."""
from copy import deepcopy
import json
import unittest
from unittest.mock import patch

from gx_core.errors import ScopeDenied
from gx_core.p0 import harness_policy, v62_lead as lead, v6_native, v623_endpoint_use


def check(metric, direction="supported"):
    pred = dict(method={"metric_id": metric}, operator="ge", threshold=1, data_refs=["raw"])
    result = dict(artifact_ref="common", supports=direction == "supported",
                  measurement=dict(metric_id=metric, metric_ref="metric_" + metric,
                                   comparison_value="1.00000000000001" if direction == "supported" else "0",
                                   unit="1"))
    return dict(claim_revision_id=metric + "@2", decision_scope="run", scope="測試", proof="x" * 12000,
                maturity=dict(registration={"prediction": pred}, direction=direction, stage="tested",
                              results=[result], gaps=[]))


class Overview(unittest.TestCase):
    def packet(self, claims, limit=16384, **extra):
        brief = dict(run_id="run", scope="run", goal_version=1, goal="Compare", research_effort="medium",
                     head={}, evidence_refs=["common"], trigger=dict(since_cursor=1, through_cursor=22),
                     claims=claims, budget={}, harness_policy=harness_policy.VERSION)
        brief.update(extra)
        original = deepcopy(brief)
        with patch.object(lead, "ArtifactService") as service:
            pub = service.return_value.publish_bytes
            pub.return_value.artifact_ref = "full"
            full, packet = lead.deliver(None, brief, limit)
            if pub.called:
                self.assertEqual(json.loads(pub.call_args.kwargs["data"]), original)
                self.assertEqual(packet["full_brief_ref"], "full")
                self.assertEqual(full["claims"], claims)
        self.assertEqual(original, brief)
        self.assertLessEqual(lead._size(packet) + len(v6_native.PREFIX.encode()), limit)
        return packet

    def test_order_does_not_hide_opposition_or_change_the_full_proof(self):
        a, b = check("average"), check("frequency", "opposed")
        packet = self.packet([a, b])
        self.assertEqual(packet["claims"], [])
        self.assertEqual(packet, self.packet([b, a]))
        view = packet["claim_overview"]
        self.assertEqual((view["total"], view["shown"]), (2, 2))
        self.assertEqual([r["comparison_value"] for r in view["checks"]], ["0", "1.00000000000001"])
        self.assertEqual([r["artifact_ref"] for r in view["checks"]], ["common"] * 2)
        self.assertTrue(all(r["stage"] == "tested" for r in view["checks"]))
        self.assertEqual(self.packet([a, b], 65536)["claims"], [a, b])
        self.assertEqual(self.packet([a], extra_data="q"*20000)["claims"], [a])

    def test_no_value_selected_for_ambiguous_or_unqualified_reading(self):
        a = check("x")
        for changes in (dict(results=a["maturity"]["results"] * 2), dict(direction="mixed"),
                        dict(disputed_extractions=["x"]), dict(preexisting_result=True),
                        dict(stage="grounded"), dict(direction="opposed"), dict(results=[])):
            with self.subTest(changes=changes):
                b = deepcopy(a)
                b["maturity"].update(changes)
                row, = self.packet([b], 4096)["claim_overview"]["checks"]
                self.assertTrue(row["read_full_brief"])
                self.assertNotIn("comparison_value", row)
                self.assertNotIn("metric_ref", row)

    def test_missing_is_not_a_negative_and_narrow_packet_retains_counts(self):
        missing = check("a", "undetermined")
        missing["maturity"].update(results=[], gaps=[{"kind":"engineering_gap"}], stage="preregistered")
        claims = [check("support" + str(n)) for n in range(40)] + [missing, check("b", "opposed")]
        packet = self.packet(claims, 4096, substantive_counterevidence=[{"summary":"correction"}])
        self.assertEqual(packet["substantive_counterevidence"], [{"summary":"correction"}])
        v = packet["claim_overview"]
        self.assertEqual(v["directions"], dict(undetermined=1, opposed=1, supported=40))
        self.assertEqual((v["with_gaps"], v["without_result"]), (1, 1))
        self.assertLess(v["shown"], v["registered"])
        self.assertEqual([r["metric_id"] for r in v["checks"][:2]], ["b", "a"])

    def test_long_rows_do_not_block_other_rows_and_byte_limit_is_exact(self):
        a = check("a", "opposed")
        a["scope"] = "雪"*10000
        view = self.packet([a, check("b")], 4096)["claim_overview"]
        self.assertEqual(view["shown"], 2)
        self.assertNotIn("scope", view["checks"][0])
        self.assertIn("comparison_value", view["checks"][1])
        header, rows = lead._prediction_overview(dict(scope="run", harness_policy=harness_policy.VERSION,
                                                     claims=[check("計量"+str(i)) for i in range(11)]))
        exact = lead._size({**header, "shown": 10, "checks": [r[0] for r in rows[:10]]})
        for delta, n in ((0,10), (-1,9)):
            view = deepcopy(header)
            lead._fit_predictions(view, rows, exact+delta)
            self.assertEqual(view["shown"], n)
            self.assertLessEqual(lead._size(view), exact+delta)

    def test_no_extra_fields_on_ordinary_legacy_or_complete_packets(self):
        self.assertNotIn("claim_overview", self.packet([], 4096, extra_data="x"*10000))
        self.assertNotIn("claim_overview", self.packet([check("a")]))
        self.assertNotIn("claim_overview", self.packet([check("a")], 4096,
                                                       harness_policy=harness_policy.LEGACY_VERSION))
        self.assertNotIn("claim_overview", self.packet([{"proof": "x"*20000}]))

    def test_historical_measurement_guides_retrieval_without_granting_a_receipt(self):
        claim = check("x")
        row = {"id": "x", "cite": "common#key"}
        for ref, metric, need_help in (("other", "x", True), ("common", "y", True), ("common", "x", False)):
            with self.subTest(ref=ref, metric=metric):
                page = self.packet([claim], 4096, observations=[
                    {"artifact_ref": ref, "endpoint_rows": [dict(row, id=metric)]}])
                self.assertEqual("citation_help" in page["claim_overview"], need_help)
        inventory = ({"common": {"metric_x"}}, {"common#key": "metric_x"})
        with patch("gx_core.p0.v623_exposure.received", return_value={}):
            with self.assertRaises(ScopeDenied) as error:
                v623_endpoint_use.resolve_delivered(
                    None, {"task_id": "t"}, {"run_id": "r", "lease_id": "l", "thread_id": "s"}, "turn",
                    {"metric_refs": [row["cite"]]}, inventory)
        self.assertEqual(error.exception.details["reason"], "endpoint_not_received")
        self.assertIn("endpoint_offset=0", str(error.exception))
