"""Real CPU selection, admission, and reuse. Neither consumer output nor ledger is the oracle."""
import json
from unittest.mock import patch

from gx_core.p0 import (consumption_gate as gate, consensus_inputs, fault_triage, harness_policy,
                        v6_decisions, v6_goal, v6_jobs)
from tests.selected_cohort_fixture import SelectedCohortRun, settle_selection
from tests.test_publication_custody import ProductionStudy
from tests import test_v62_outputs as series, test_v6_named_ports as graph
from tests.test_v6_decisions import bind_native_fixture, draft


class NamedSelection(ProductionStudy):
    def prepare(self):
        start = series.start_series_goal
        def current(*args, **kwargs):
            path = series.FIXTURE / "series.json"
            spec = json.loads(path.read_bytes())
            spec["manifest"]["method_card"]["applicable_domain"] = {"randomness": {"mode": "deterministic"}}
            path.write_text(json.dumps(spec))
            return start(*args, **kwargs, extra_spec={"harness_policy": harness_policy.VERSION})
        with patch.object(series, "start_series_goal", current):
            study = self.study = SelectedCohortRun(self)
        self.db = study.conn
        self.parent = settle_selection(self, same_bytes=True, study=study)["candidate-cohort.json"]
        v6_goal.record_observation(self.db, study.run_id, self.parent, source="Two readings")

    def adopt(self, key):
        s = self.study
        v6_goal.ensure_task(self.db, s.run_id)
        call = bind_native_fixture(self.db, s.run_id, s.tmp)
        plan = draft(dict(op="add_node", branch=s.branch, node="local:" + key, capability=series.METHOD,
                          inputs={"readings": self.parent}, parameters={}, depends_on=[], question="Inspect a subset."))
        alias = v6_decisions.adopt(self.db, **call, decision=plan)["aliases"]["local:" + key]
        self.assertEqual(fault_triage.requested_slots_for_node(self.db, alias), {"readings": self.parent})
        return self.db.execute("SELECT * FROM v6_nodes WHERE node_id=?", (alias,)).fetchone()

    def compile(self, node):
        edges = []
        refs = v6_jobs._dependencies(self.db, node, json.loads(node["spec_json"]), graph_inputs=edges)
        v6_jobs._compile(self.db, node, refs, graph_inputs=edges)
        return json.loads(self.db.execute("SELECT request_json FROM v6_job_attempts WHERE node_id=?",
                                         (node["node_id"],)).fetchone()[0])["binding"]["input_edges"][0]

    def test_named_slice_and_reuse(self):
        self.prepare()
        job_ids = []
        for key in ("first", "again"):
            node = self.adopt(key)
            edge = self.compile(node)
            self.assertEqual(edge["source_artifact_ref"], self.parent)
            self.assertNotEqual(edge["artifact_ref"], self.parent)
            view = self.study.assets.read_json(edge["artifact_ref"])
            self.assertEqual(view["candidates"], self.candidates[:1])
            self.assertEqual(view["slice_provenance"]["parent_cohort_artifact_ref"], self.parent)
            alias = node["node_id"]
            self.assertEqual(fault_triage.requested_slots_for_node(self.db, alias), {"readings": self.parent})
            row = graph.NamedOutputs.settle(self, [alias], self.db)[alias]
            self.assertIn(row["status"], ("SUCCEEDED", "REUSED"))
            self.assertEqual(self.study.assets.read_json(row["result_ref"]), view)
            job_ids.append(row["job_id"])
        self.assertEqual(job_ids[0], job_ids[1])

    def assert_blocked(self, node):
        before = self.db.execute("SELECT count(*) FROM jobs").fetchone()[0]
        with self.assertRaises(v6_jobs.SchemaInvalid) as error:
            self.compile(node)
        self.assertEqual(error.exception.details["reason"], "platform_slot_binding_mismatch")
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], before)
        self.assertIsNone(self.db.execute("SELECT 1 FROM v6_job_attempts WHERE node_id=?",
                                          (node["node_id"],)).fetchone())
        self.assertEqual(fault_triage.requested_slots_for_node(self.db, node["node_id"]), {"readings": self.parent})

    def test_reject_other_selection_purpose_or_old_projection_before_reuse(self):
        self.prepare()
        node = self.adopt("scope")
        s = self.study
        decision = gate.check_artifact_consumable(self.db, s.run_id, self.parent,
            consumer_capability=series.METHOD, consumption_path="direct_artifact_ref",
            explicit_purpose=gate.PURPOSE_GENERAL)
        def build():
            return gate.materialize_filtered_cohort_if_needed(self.db, s.run_id, self.parent, decision)
        with patch.object(gate, "SLICE_PROJECTOR", "previous"):
            prior = build()
        with patch.dict(gate.SLICE_CONTRACT, {"selection": "previous"}):
            other_contract = build()
        approved = build()
        self.assertEqual(len({prior, other_contract, approved}), 3)
        self.assertEqual(build(), approved)
        doc = s.assets.read_json(approved)
        for wrong in (prior, other_contract, self.parent):
            with self.subTest(wrong=wrong), patch.object(gate, "materialize_filtered_cohort_if_needed",
                                                       return_value=wrong):
                self.assert_blocked(node)
        # Another view claims the correct parent and digest but delivers the other row.
        bad = s.assets.publish_bytes(namespace=f"{s.run_id}/filtered_views", rel_path="untrusted.json",
            run_id=s.run_id, kind="gx_candidate_cohort", media_type="application/json",
            data=json.dumps({**doc, "candidates": self.candidates[1:]}),
            provenance=doc["slice_provenance"], actor="fixture").artifact_ref
        with patch.object(gate, "materialize_filtered_cohort_if_needed", return_value=bad):
            self.assert_blocked(node)
        with patch.object(v6_jobs, "_check_bound_edge", return_value={**decision, "purpose": "unrelated"}), \
                patch.object(gate, "materialize_filtered_cohort_if_needed", return_value=approved):
            self.assert_blocked(node)
        self.assertEqual(self.compile(node)["artifact_ref"], approved)

    def test_slice_then_consumer_view_requires_both_hops(self):
        self.prepare()
        node = self.adopt("chain")
        real = consensus_inputs.bind_cohorts
        def project(*args, **kwargs):
            kwargs["contract"] = {"input_views": {"readings": consensus_inputs.ADAPTER}}
            return real(*args, **kwargs)
        def tamper(*args, **kwargs):
            result = project(*args, **kwargs)
            pin = kwargs["projections"]["readings"]
            pin["source_ref"] = self.parent
            return result
        def forget(*args, **kwargs):
            result = project(*args, **kwargs)
            kwargs["projections"].clear()
            return result
        def wrong_hash(*args, **kwargs):
            result = project(*args, **kwargs)
            kwargs["projections"]["readings"]["slice_sha256"] = "0" * 64
            return result
        def synthetic(row, *args):
            return {**row, "reading": 9}
        with patch.object(consensus_inputs, "candidate_view", synthetic):
            for fn in (tamper, forget, wrong_hash):
                with patch.object(consensus_inputs, "bind_cohorts", fn):
                    self.assert_blocked(node)
            with patch.object(consensus_inputs, "bind_cohorts", project):
                edge = self.compile(node)
        first, second = edge["projections"]
        self.assertEqual(first["source_ref"], self.parent)
        self.assertEqual(first["artifact_ref"], second["source_ref"])
        self.assertEqual(edge["artifact_ref"], second["artifact_ref"])
        self.assertEqual(len({self.parent, first["artifact_ref"], second["artifact_ref"]}), 3)
        self.assertEqual(self.study.assets.read_json(first["artifact_ref"])["candidates"], self.candidates[:1])
        self.assertEqual(self.study.assets.read_json(second["artifact_ref"])["candidates"],
                         [dict(self.candidates[0], reading=9)])
        self.assertEqual(fault_triage.requested_slots_for_node(self.db, node["node_id"]), {"readings": self.parent})
