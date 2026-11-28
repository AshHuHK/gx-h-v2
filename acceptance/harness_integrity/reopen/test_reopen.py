"""A normal Goal reconsiders one interpretation of the same rain-gauge table."""
import json
import os
from pathlib import Path
import tempfile
import unittest

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from gx_core.errors import SchemaInvalid
from gx_core.p0 import v6_claims, v6_jobs, v6_native


class SameSourceReopen(unittest.TestCase):
    def test_same_table_corrects_method_once_with_an_unrelated_active_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            table = path / "rain.md"
            table.write_text("# Table 1. Station coverage\n\n"
                             "| station | wet days | observed days |\n"
                             "| :-- | --: | --: |\n| Hill | 6 | 10 |\n| Bay | 8 | 20 |\n")
            material = path / "instrument.json"
            material.write_text(json.dumps({"fixture_version": "1", "synthetic": True, "method_id": "fixture-grid",
                "method_version": "1", "delay_seconds": 1, "candidates": [{"candidate_id": "two", "x": 2}]}))
            with ResearchStudy(path, spec_updates={"capabilities": ["fixture-grid@1"], "input_files": [
                    {"path": str(table), "role": "material"}, {"path": str(material), "role": "material"}]}) as s:
                ref, cpu = s.materials

                def decide(actor, key, ops, reason, refs=()):
                    return s.call(actor, "gx_decide_revision", {"decision": {
                        "ops": ops, "rationale": reason, "evidence_refs": list(refs)}}, key)

                def graph(version):
                    row, = s.rows("SELECT graph_json FROM v6_graph_versions WHERE run_id=? AND version=?",
                                  s.run_id, version)
                    return json.loads(row["graph_json"])["intents"]

                opened = decide(s.lead, "open", [
                    {"op": "open_intent", "intent": "local:rain", "question": "Which station is wetter?"},
                    {"op": "open_intent", "intent": "local:cpu", "question": "Does the instrument grid run?"}],
                    "Inspect the station ranking and instrument independently.")
                route, other = (opened["aliases"]["local:" + name] for name in ("rain", "cpu"))
                actor = s.next_actor("run")
                passage = s.call(actor, "gx_read_source", {"source_ref": ref, "segment_id": "p2"}, "read-table")
                old_claim = "Bay has the higher wet-day frequency."
                first = decide(actor, "settle", [
                    {"op": "converge_intent", "intent": route, "revision": 1, "evidence_refs": [ref]},
                    {"op": "open_branch", "branch": "local:grid", "hypothesis": "The numeric grid is readable.",
                     "alternative": "The file is invalid.", "method_family": "numeric inventory",
                     "discriminating_observation": "A finite grid reading.", "stop_condition": "When the grid is read.",
                     "budget_limits": {"job_submissions": 2, "cpu_seconds": 120}},
                    {"op": "add_node", "node": "local:read", "branch": "local:grid", "capability": "fixture-grid@1",
                     "inputs": [cpu], "parameters": {"operation": "original"}, "question": "Read the grid."},
                    {"op": "bind_intent", "intent": other, "revision": 1, "nodes": ["local:read"]},
                    {"op": "open_intent", "intent": "local:coverage", "question": "Are the denominators equal?"}],
                    old_claim, [ref])
                node = first["aliases"]["local:read"]
                v6_jobs.advance(s.conn, s.run_id)
                node_sql = "SELECT job_id,operation_key,version,spec_json,status FROM v6_nodes WHERE node_id=?"
                running, = s.rows(node_sql, node)
                self.assertEqual(running["status"], "RUNNING")
                before = graph(first["result_head"]["version"])
                actor = s.next_actor("run")
                change = {"segment_id": passage["segment_id"], "original_claim": old_claim,
                          "revised_claim": "Hill has the higher wet-day frequency over observed days.",
                          "original_method": "Rank stations by the raw wet-day count.",
                          "revised_method": "Divide each wet-day count by its station's observed-day count."}
                reason = "Hill has 6/10 wet days and Bay has 8/20. Compare rates over the observed periods."
                operation = {"op": "reopen_intent", "intent": route, "revision": 2, "evidence_refs": [ref],
                             "reinterpretation": change}
                self.assertIn("Bay | 8 | 20", passage["text"])
                reopened = decide(actor, "same-table", [operation], reason, [ref])
                self.assertEqual(decide(actor, "same-table", [operation], reason, [ref]), reopened)
                routes = graph(reopened["result_head"]["version"])
                revised = routes[route]
                basis = revised["reopen_basis"]
                self.assertEqual((revised["phase"], revised["revision"]), ("OPEN", 3))
                self.assertEqual((basis["kind"], basis["status"]), ("same_source_reinterpretation", "exploratory"))
                self.assertEqual((basis["prior_decision_ref"], basis["prior_evidence_refs"]), (first["decision_ref"], [ref]))
                self.assertEqual((basis["source_sha256"], basis["text_sha256"], basis["locator"]),
                                 (passage["source_sha256"], passage["text_sha256"], passage["label"]))
                self.assertEqual({k: basis[k] for k in change}, change)
                self.assertEqual({k: v for k, v in routes.items() if k != route},
                                 {k: v for k, v in before.items() if k != route})
                self.assertEqual(graph(first["result_head"]["version"]), before)
                self.assertEqual(s.rows(node_sql, node), [running])
                self.assertEqual(v6_claims.current(s.conn, s.run_id), [])

                actor = s.next_actor("run")
                closed = decide(actor, "resettle", [
                    {"op": "converge_intent", "intent": route, "revision": 3, "evidence_refs": [ref]},
                    {"op": "open_intent", "intent": "local:season", "question": "Is the seasonal coverage comparable?"}],
                    change["revised_claim"], [ref])
                actor = s.next_actor("run")
                repeat = {**operation, "revision": 4}
                head = s.head()
                with self.assertRaisesRegex(SchemaInvalid, "already") as duplicate:
                    decide(actor, "repeat", [repeat], "Another look at this table.", [ref])
                self.assertEqual(duplicate.exception.details["prior_reopen_decision"], reopened["decision_ref"])
                for name, wrong in (
                        ("same-method", {"revised_method": change["original_method"].upper()}),
                        ("same-claim", {"revised_claim": old_claim}),
                        ("bad-passage", {"segment_id": "p908"}),
                        ("uncited-source", {"source_ref": cpu})):
                    with self.subTest(name=name), self.assertRaises(SchemaInvalid):
                        decide(actor, name, [{**repeat, "reinterpretation": {**change, **wrong}}], reason, [ref])
                with self.assertRaisesRegex(SchemaInvalid, "already cited"):
                    decide(actor, "other-visible-source", [{**repeat, "evidence_refs": [ref, cpu],
                           "reinterpretation": {**change, "source_ref": cpu}}], reason, [ref, cpu])
                missing = {k: v for k, v in change.items() if k != "original_claim"}
                with self.assertRaises(SchemaInvalid):
                    decide(actor, "missing-claim", [{**repeat, "reinterpretation": missing}], reason, [ref])
                self.assertEqual(s.head(), head)
                settled = s.settle(node)
                self.assertEqual(settled["job_id"], running["job_id"])
                self.assertEqual(s.rows("SELECT job_id FROM jobs"), [{"job_id": running["job_id"]}])
                events = s.rows("SELECT payload_json FROM events WHERE subject_id=? AND kind='v6.route.revised' "
                                "AND json_extract(payload_json,'$.op')='reopen_intent'", route)
                self.assertEqual(len(events), 1)
                self.assertEqual(json.loads(events[0]["payload_json"])["reopen_basis"], basis)
                if target := os.environ.get("GX_REOPEN_RECEIPT"):
                    Path(target).write_text(json.dumps({"transport": "controlled native callbacks, real local CPU Job",
                        "run_id": s.run_id, "route": route, "before": before[route], "basis": basis,
                        "reopened_receipt": reopened, "resettled_receipt": closed,
                        "unchanged_job": running["job_id"], "job_result": settled["result_ref"],
                        "reopen_events": len(events), "published_claims": []}, indent=2) + "\n")

    def test_historical_tool_projection(self):
        from gx_core.p0 import harness_policy, v621_policy
        raw = v6_native._legacy_goal_tools(v621_policy.VERSION)[0]
        def variant(version):
            spec = v6_native._research_decision_tool(raw, {"scope": "run", "harness_policy": version})
            return next(item for item in spec["inputSchema"]["properties"]["decision"]["properties"]["ops"]["items"]["oneOf"]
                        if item["properties"]["op"]["const"] == "reopen_intent")["properties"]
        self.assertNotIn("reinterpretation", variant(harness_policy.LEGACY_VERSION))
        self.assertIn("reinterpretation", variant(harness_policy.VERSION))
