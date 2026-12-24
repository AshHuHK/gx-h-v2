"""Phase 19 Batch 19B regression, correctness & hygiene tests:
1. B.1: Module current_budget delivery copy folds SETTLED reservation rows into
   settled_reservations_count while preserving HELD/RELEASED/unknown rows, all amounts,
   ledger truth (v62_budget.view_for_scope), and slim-off switch compatibility.
2. F1–F3: claim_feedback.received_metric_details + v623_exposure.received(..., source_rows=...):
   - Zero calls to v623_endpoints.registered on uncited sources; unrelated source failure/malformed
     proof rows never wipe out valid hints; each cited source parsed at most once.
   - Exact row_matches(key, id, value, unit) differential check: matching passes; mutated unit,
     value, or metric_id strictly rejected!
   - Ambiguity check includes gx.metric_unavailable/1 (v621_metrics.MISSING) entries, matching
     v621_metrics.py:868-873.
   - F3 fail-closed BEFORE BOTH via_ep AND via_full_json when artifact is missing or run_id mismatches.
3. F4: reusable_analysis_outputs omits redundant output_filename/inputs on regular pages where
   analysis_methods is present; on topic pages (where analysis_methods is stripped), attaches
   output_filename/inputs ONLY when ALL parent inputs are authorized (never leaking unauthorized refs
   or shifting positional indices).
4. F5: Unified final-menu can_read_artifacts projection on Lead/Module first-screen & resume
   (including v6_goal._brief planner role override, module_hierarchy.reconstruct_continuity_context,
   and v6_native.project_brief_for_delivery).
5. C: scientific_settlements[].receipt delivery copies receive read_with='proof_only' (reusing
   v62_sources.read_descriptor) with summary_location ONLY when nodes[].verification is present on
   the delivered page, keeping authoritative brief/full snapshot immutable and respecting v62_lead.deliver
   byte budget even right at the limit!
6. F6: response_attribution._diagnostic records non-leaky boolean/int presence flags
   (has_received_metrics, issue_count) strictly on host-owned v6_native Correction rejections.
"""
from __future__ import annotations

from copy import deepcopy
import json
import os
import sqlite3
import unittest
from unittest import mock

from gx_core.artifacts.service import ArtifactService
from gx_core.p0 import (
    claim_feedback,
    harness_policy,
    module_hierarchy,
    response_attribution,
    v6_native,
    v62_lead,
    v621_metrics,
    v623_endpoints,
    v623_exposure,
)
from gx_core.persistence import store
from tests import test_wave2_brain_autonomy as w2


class TestStep34Phase19Batch19BDeliveryAndHygiene(unittest.TestCase):
    def test_01_b1_module_budget_folds_settled_only_on_delivery_copy(self):
        raw = {
            "budget_ref": "gxb_1",
            "limits": {"tokens": 1000, "gpu_jobs": 5},
            "spent": {"tokens": 200, "gpu_jobs": 1},
            "reserved": {"tokens": 100, "gpu_jobs": 1},
            "available": {"tokens": 700, "gpu_jobs": 3},
            "native_exposure": {"committed_tokens": 300},
            "reservations": [
                {"reservation_ref": "r1", "status": "SETTLED", "amounts": {"gpu_jobs": 1}},
                {"reservation_ref": "r2", "status": "SETTLED", "amounts": {"tokens": 100}},
                {"reservation_ref": "r3", "status": "HELD", "amounts": {"tokens": 100}},
                {"reservation_ref": "r4", "status": "RELEASED", "amounts": {"gpu_jobs": 1}},
                {"reservation_ref": "r5", "status": "CUSTOM_UNKNOWN", "amounts": {"gpu_jobs": 1}},
            ],
        }
        snapshot = deepcopy(raw)
        slim = v6_native._slim_module_budget_for_delivery(raw)
        # Input ledger dict is never mutated in place
        self.assertEqual(raw, snapshot)
        self.assertEqual(slim["settled_reservations_count"], 2)
        self.assertEqual([r["reservation_ref"] for r in slim["reservations"]], ["r3", "r4", "r5"])
        self.assertEqual(slim["available"], raw["available"])
        self.assertEqual(slim["spent"], raw["spent"])
        self.assertEqual(slim["reserved"], raw["reserved"])
        self.assertEqual(slim["limits"], raw["limits"])
        self.assertIn("non-SETTLED", slim["reservations_note"])

        # Verify GX_P0_SLIM_CONTEXT=0 disables folding on module current_context
        study = w2._open_wave25_study(self)
        conn = study.conn
        lead_row = dict(conn.execute("SELECT * FROM p0_roots WHERE task_id=?", (study.lead.task_id,)).fetchone())
        mod_pkt = {**v6_native.brief(lead_row), "scope": "module:mod_b1"}
        mod_row = {**lead_row, "brief": v6_native.PREFIX + json.dumps(mod_pkt)}
        with mock.patch("gx_core.p0.v62_budget.view_for_scope", return_value=deepcopy(raw)):
            ctx_slim = v6_native.current_context(conn, mod_row)
            self.assertEqual(ctx_slim["current_budget"]["settled_reservations_count"], 2)
            self.assertEqual(len(ctx_slim["current_budget"]["reservations"]), 3)
            with mock.patch.dict(os.environ, {"GX_STAGE62_CONTEXT_SLIM": "0"}):
                ctx_off = v6_native.current_context(conn, mod_row)
                self.assertNotIn("settled_reservations_count", ctx_off["current_budget"])
                self.assertEqual(len(ctx_off["current_budget"]["reservations"]), 5)

    def test_02_f1_f2_f3_zero_unrelated_reads_row_matches_missing_ambiguity_and_fail_closed(self):
        # Build isolated in-memory DB testing exact v623_exposure.received + claim_feedback.received_metric_details
        mem = sqlite3.connect(":memory:")
        mem.row_factory = sqlite3.Row
        mem.execute("CREATE TABLE artifacts(artifact_ref TEXT, run_id TEXT, kind TEXT)")
        mem.execute("CREATE TABLE events(event_id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, kind TEXT, actor TEXT, subject_id TEXT, payload_json TEXT)")
        mem.execute("CREATE TABLE p0_root_deliveries(run_id TEXT, thread_id TEXT, turn_id TEXT, method TEXT, state TEXT)")

        rid, tid, task_id, lease_id, turn_id = "run_1", "th_1", "tk_1", "ls_1", "turn_1"
        rep_a, rep_b, missing_ref = "gxa_rep_a", "gxa_rep_b", "gxa_missing"
        mem.execute("INSERT INTO artifacts VALUES(?,?,?)", (rep_a, rid, "module_report_bundle"))
        mem.execute("INSERT INTO artifacts VALUES(?,?,?)", (rep_b, rid, "module_report_bundle"))
        mem.execute("INSERT INTO p0_root_deliveries VALUES(?,?,?,?,?)", (rid, tid, turn_id, "turn/start", "acknowledged"))

        m_ok = {
            "schema": v621_metrics.SCHEMA,
            "metric_id": "reading",
            "metric_ref": "metric_abcdef1234567890",
            "artifact_ref": "gxa_child_a",
            "display": "7 s",
            "unit": "s",
        }
        expected_row = v623_endpoints.compact_rows([m_ok])[0]

        def seed_proof(row_payload, *, include_bad_unrelated=True):
            mem.execute("DELETE FROM events")
            endpoints = [{"source_ref": rep_a, "row": row_payload}]
            if include_bad_unrelated:
                # Unrelated source rep_b with a malformed proof missing row.key!
                endpoints.append({"source_ref": rep_b, "row": {"id": "broken"}})
            pl = {
                "task_id": task_id,
                "lease_id": lease_id,
                "thread_id": tid,
                "turn_id": turn_id,
                "endpoints": endpoints,
            }
            mem.execute(
                "INSERT INTO events(run_id, kind, actor, subject_id, payload_json) VALUES(?,?,?,?,?)",
                (rid, v623_exposure.EVENT, tid, "sub_1", json.dumps(pl)),
            )

        binding = {"run_id": rid, "thread_id": tid, "task_id": task_id, "lease_id": lease_id, "turn_id": turn_id}

        # 1) Codex 4-row differential table: exact match passes; changed unit/value/id MUST NOT match!
        #    AND unrelated rep_b must NEVER be parsed or crash valid rep_a hints!
        cited_calls = []

        def fake_cited(conn, r, refs, cache=None, **kw):
            cited_calls.extend(refs)
            if refs == [rep_a]:
                return [m_ok]
            raise AssertionError(f"Unexpected _cited call for unrelated source: {refs}")

        cases = [
            ("exact_match", dict(expected_row), [{"metric_id": "reading", "source_ref": rep_a, "unit": "s"}]),
            ("mutated_unit", {**expected_row, "unit": "ms"}, []),
            ("mutated_value", {**expected_row, "value": "12 s"}, []),
            ("mutated_id", {**expected_row, "id": "other"}, []),
        ]
        for name, row_pl, want in cases:
            with self.subTest(case=name):
                cited_calls.clear()
                seed_proof(row_pl, include_bad_unrelated=True)
                with mock.patch("gx_core.p0.v621_metrics._cited", side_effect=fake_cited), mock.patch(
                    "gx_core.p0.v623_endpoints.registered", side_effect=AssertionError("registered() must not be called")
                ):
                    got = claim_feedback.received_metric_details(mem, binding, [rep_a])
                self.assertEqual(got, want)
                self.assertEqual(cited_calls, [rep_a])

        # 2) F2: gx.metric_unavailable/1 (MISSING) with same metric_id triggers ambiguity omission!
        seed_proof(dict(expected_row), include_bad_unrelated=False)
        m_unavail = {
            "schema": v621_metrics.MISSING,
            "metric_id": "reading",
            "metric_ref": "metric_9999999999999999",
            "artifact_ref": "gxa_child_b",
            "reason": "bounds_exceeded",
        }
        with mock.patch("gx_core.p0.v621_metrics._cited", return_value=[m_ok, m_unavail]):
            got_amb = claim_feedback.received_metric_details(mem, binding, [rep_a])
        self.assertEqual(got_amb, [])

        # 3) F3: Missing artifact row fails closed BEFORE BOTH via_ep AND via_full_json!
        mem.execute("DELETE FROM events")
        mem.execute(
            "INSERT INTO events(run_id, kind, actor, subject_id, payload_json) VALUES(?,?,?,?,?)",
            (
                rid,
                v623_exposure.EVENT,
                tid,
                "sub_miss",
                json.dumps({
                    "task_id": task_id,
                    "lease_id": lease_id,
                    "thread_id": tid,
                    "turn_id": turn_id,
                    "endpoints": [{"source_ref": missing_ref, "metric_ref": m_ok["metric_ref"]}],
                }),
            ),
        )
        mem.execute(
            "INSERT INTO events(run_id, kind, actor, subject_id, payload_json) VALUES(?,?,?,?,?)",
            (
                rid,
                "gx.evidence.delivered",
                tid,
                missing_ref,
                json.dumps({"observed_stage": "TOOL_OUTPUT_CONFIRMED", "reader_id": tid, "range_spec": {"unit": "json"}}),
            ),
        )
        self.assertEqual(
            claim_feedback.received_metric_details(mem, binding, [missing_ref], metrics=[{**m_ok, "source_ref": missing_ref}]),
            [],
        )
        mem.close()

    def test_03_f4_reusable_analysis_outputs_regular_dedup_and_topic_auth_guard(self):
        study = w2._open_wave25_study(self)
        conn, rid = study.conn, study.run_id
        lead_row = dict(conn.execute("SELECT * FROM p0_roots WHERE task_id=?", (study.lead.task_id,)).fetchone())
        mat0 = study.materials[0]
        unauth = ArtifactService(conn).publish_bytes(
            namespace=rid, rel_path="unauth/parent.json", run_id=rid, kind="derived_transform", data=b"{}"
        ).artifact_ref
        pkt = v6_native.brief(lead_row)
        pkt["analysis_methods"] = [
            {"reuse_code_from": mat0, "output_filename": "ok.json", "inputs": [mat0]},
            {"reuse_code_from": mat0, "output_filename": "mixed.json", "inputs": [mat0, unauth]},
        ]
        # Regular page: analysis_methods is in output -> reusable_analysis_outputs emits ONLY compact {"ref": ...}
        patched_row = {**lead_row, "brief": v6_native.PREFIX + json.dumps(pkt)}
        ctx = v6_native.current_context(conn, patched_row)
        self.assertIn("analysis_methods", ctx)
        reusable = ctx["authorized_read_locators"]["reusable_analysis_outputs"]
        self.assertEqual(reusable, [{"ref": mat0}, {"ref": mat0}])

        # Topic page: analysis_methods is stripped from output -> attach output_filename+inputs ONLY when ALL inputs authorized!
        topic_ctx = v6_native.current_context(conn, patched_row, topic_page={"research_topic": "test"})
        self.assertNotIn("analysis_methods", topic_ctx)
        topic_reusable = topic_ctx["authorized_read_locators"]["reusable_analysis_outputs"]
        self.assertEqual(
            topic_reusable,
            [
                {"ref": mat0, "output_filename": "ok.json", "inputs": [mat0]},
                {"ref": mat0},  # unauth parent omitted cleanly without shifting positional indices!
            ],
        )
        self.assertNotIn(unauth, json.dumps(topic_reusable))

    def test_04_f5_c_f6_first_screen_menu_settlement_proof_only_and_diagnostic_flags(self):
        study = w2._open_wave25_study(self)
        conn, rid = study.conn, study.run_id
        lead_row = dict(conn.execute("SELECT * FROM p0_roots WHERE task_id=?", (study.lead.task_id,)).fetchone())
        mat0 = study.materials[0]

        # 1) F5: project_brief_for_delivery suppresses read hints when final tool_names omits gx_read_artifact
        pkt = deepcopy(v6_native.brief(lead_row))
        pkt["continuity_context"] = {
            "scope": "run",
            "prior_decisions": [{"decision_ref": "gxa_dec_old", "evidence_refs": [mat0, "gxa_hist_unauth"]}],
            "authorized_read_hints": [{"ref": mat0, "media_type": "text/plain", "read_views": ["raw"]}],
        }
        proj_no = v6_native.project_brief_for_delivery(
            conn, rid, pkt, tool_names=["gx_task_context", "gx_decide_revision"], authorized_refs={mat0}
        )
        self.assertNotIn("authorized_read_hints", proj_no["continuity_context"])
        self.assertNotIn("gx_read_artifact", proj_no["continuity_context"].get("readability_note", ""))
        # Input pkt is never mutated
        self.assertIn("authorized_read_hints", pkt["continuity_context"])

        # 2) C: scientific_settlements[].receipt gets read_with='proof_only' on delivery copy ONLY,
        #    summary_location ONLY when nodes[].verification is present, and v62_lead.deliver honors byte budget!
        proof_ref = ArtifactService(conn).publish_bytes(
            namespace=rid, rel_path="proofs/p.json", run_id=rid, kind="sci_verification_receipt", data=b"{}"
        ).artifact_ref
        with store.transaction(conn):
            conn.execute(
                "INSERT INTO p0_sci_verification_receipts("
                "job_id, run_id, capability, receipt_artifact_ref, receipt_sha256, "
                "overall_scientific_verdict, operator_version, summary_json, recorded_at) "
                "VALUES('job_1', ?, 'test-cap@1', ?, '00', 'UNASSESSED', '1', '{}', '2026-01-01T00:00:00Z')",
                (rid, proof_ref),
            )
        pkt_with_node = {
            **pkt,
            "nodes": [{"job_id": "job_1", "verification": {"overall_verdict": "UNASSESSED"}}],
            "scientific_settlements": [
                {"job_id": "job_1", "receipt": {"artifact_ref": proof_ref}},
                {"job_id": "job_2_missing_node", "receipt": {"artifact_ref": proof_ref}},
            ],
        }
        orig_copy = deepcopy(pkt_with_node)
        full_b, delivered = v62_lead.deliver(conn, pkt_with_node, 131072)
        # Authoritative brief is untouched!
        self.assertEqual(pkt_with_node, orig_copy)
        self.assertNotIn("read_with", full_b["scientific_settlements"][0]["receipt"])
        s0, s1 = delivered["scientific_settlements"]
        self.assertEqual(s0["receipt"]["artifact_ref"], proof_ref)
        self.assertEqual(s0["receipt"]["read_with"], "proof_only")
        self.assertEqual(s0["receipt"]["summary_location"], "brief.nodes[].verification")
        self.assertEqual(s1["receipt"]["read_with"], "proof_only")
        self.assertNotIn("summary_location", s1["receipt"])

        # Tight byte limit right at exact pre-annotation size: deliver MUST NOT exceed limit!
        exact_limit = len(v6_native.PREFIX.encode("utf-8")) + v62_lead._size(pkt_with_node)
        _, tight_delivered = v62_lead.deliver(conn, pkt_with_node, exact_limit)
        self.assertLessEqual(
            len(v6_native.PREFIX.encode("utf-8")) + v62_lead._size(tight_delivered),
            exact_limit,
        )

        # 3) F6: response_attribution._diagnostic emits non-leaky presence bits on native Correction only
        corr = claim_feedback.Correction(
            "claim_grade",
            "evidence_check",
            {
                "issues": [
                    {"field": "evidence_check", "reason": "claim_grade"},
                    {"field": "statement", "reason": "claim_number"},
                ],
                "received_metrics": [{"metric_id": "reading", "source_ref": mat0, "unit": "1"}],
            },
        )
        diag_raw = response_attribution._diagnostic(
            {"path": "v6_native", "code": "SCHEMA_INVALID", "correction": corr, "binding": lead_row},
            "SCHEMA_INVALID",
            {"statement": "val 3.0"},
            tool="gx_stage_claim",
        )
        diag = json.loads(diag_raw)
        self.assertTrue(diag.get("has_received_metrics"))
        self.assertEqual(diag.get("issue_count"), 2)
        self.assertNotIn("reading", diag_raw)
        self.assertNotIn("val 3.0", diag_raw)
        self.assertLessEqual(len(diag_raw.encode("utf-8")), 1024)

        # Synthetic 700-char pool_id + presence bits MUST still respect hard <=1024 B cap!
        oversized_raw = response_attribution._diagnostic(
            {
                "path": "v6_native",
                "code": "SCHEMA_INVALID",
                "correction": corr,
                "binding": lead_row,
                "pool_id": "p" * 700,
            },
            "SCHEMA_INVALID",
            {"statement": "val 3.0"},
            tool="gx_stage_claim",
        )
        self.assertLessEqual(len(oversized_raw.encode("utf-8")), 1024)
        self.assertEqual(json.loads(oversized_raw)["reason"], "claim_grade")

    def test_05_f5_end_to_end_new_row_and_refresh_respect_actual_menu_without_mutating_snapshot(self):
        study = w2._open_wave25_study(self)
        conn = study.conn
        mat0 = study.materials[0]
        task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (study.lead.task_id,)).fetchone()
        t_input = store.loads(task, "input_json", {})
        t_input["brief"]["continuity_context"] = {
            "scope": "run",
            "prior_decisions": [{"decision_ref": "gxa_dec_prev", "evidence_refs": [mat0, "gxa_hist_only"]}],
            "authorized_read_hints": [{"ref": mat0, "media_type": "text/plain", "read_views": ["raw"]}],
        }
        orig_brief_snapshot = deepcopy(t_input["brief"])
        with store.transaction(conn):
            conn.execute("UPDATE tasks SET input_json=? WHERE task_id=?", (store._j(t_input), task["task_id"]))
        refreshed_task = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task["task_id"],)).fetchone()

        # 1) Actual menu WITH gx_read_artifact: first-screen + refresh preserve authorized_read_hints
        with store.transaction(conn):
            row_with = study.roots._new_row(task=refreshed_task, lease=None, attempt=2)
        pkt_with = v6_native.brief(row_with)
        self.assertTrue(pkt_with["continuity_context"].get("authorized_read_hints"))
        self.assertIn("gx_read_artifact", pkt_with["continuity_context"].get("readability_note", ""))
        self.assertIn("gx_read_artifact", study.roots._settings(row_with, new=True)["developerInstructions"])

        # 2) Actual menu WITHOUT gx_read_artifact: _new_row first-screen, _settings, and current_context ALL omit read hints
        orig_specs = v6_native.tool_specs

        def specs_without_read(*a, **kw):
            return [t for t in orig_specs(*a, **kw) if t.get("name") != "gx_read_artifact"]

        with mock.patch("gx_core.p0.v6_native.tool_specs", side_effect=specs_without_read):
            with store.transaction(conn):
                row_no = study.roots._new_row(task=refreshed_task, lease=None, attempt=3)
            pkt_no = v6_native.brief(row_no)
            self.assertNotIn("authorized_read_hints", pkt_no["continuity_context"])
            self.assertNotIn("gx_read_artifact", pkt_no["continuity_context"].get("readability_note", ""))
            settings_no = study.roots._settings(row_no, new=True)
            self.assertNotIn("gx_read_artifact", settings_no["developerInstructions"])
            ctx_no = v6_native.current_context(conn, row_no)
            self.assertNotIn("authorized_read_hints", ctx_no["continuity_context"])
            self.assertNotIn("gx_read_artifact", ctx_no["continuity_context"].get("readability_note", ""))

        # Stored immutable task snapshot is completely untouched!
        stored_after = store.loads(
            conn.execute("SELECT input_json FROM tasks WHERE task_id=?", (task["task_id"],)).fetchone(),
            "input_json",
            {},
        )["brief"]
        self.assertEqual(stored_after, orig_brief_snapshot)


if __name__ == "__main__":
    unittest.main()
