"""Phase 16 De-Bureaucracy Batch 2 regression tests:
1. Blind Spot #2: compact_brief_operations deduplicates & compacts repeated historical module
   operations (gx_query_catalog, gx_python_transform, gx_task_context, gx_read_source) while
   preserving recent ops, artifact refs, and on-demand gx_task_context history.
2. #5: Default auto-spawn fault-triage is OFF (0 auto-spawn on job failure & 2x SchemaInvalid),
   per-incident dedup prevents re-opening even under opt-in, explicit help stays enabled,
   and successful open_branch clears stale open_branch refusal tracker in the same scope.
3. #6: Single-entry unambiguous form normalization: flat decision args auto-wrapped (unknown
   keys still rejected), empty amend normalized to resolve (closure fields never misnormalized),
   standalone open_branch without budget_limits accepted under root_on_demand/1, already-settled
   visible job_settled watch dropped with explicit receipt notice and default wake fallback
   (unknown / private watches still rejected).
4. #4: Auto-pooled branches do not double-lock Run root headroom via phantom _branch_promises,
   while minimal explicit open_branch caps (e.g. job_submissions=1, explicit 0) remain binding.
"""
import json
import unittest

from gx_core.errors import BudgetExceeded, SchemaInvalid
from gx_core.p0 import fault_triage, v62_budget, v6_decisions, v6_jobs, v6_native
from gx_core.persistence import store
from tests import test_wave2_brain_autonomy as w2


class Batch2BriefCompactionTests(unittest.TestCase):
    def test_compact_brief_operations_dedups_and_compacts_non_read_ops(self):
        ops = [
            {
                "tool": "gx_query_catalog",
                "operation_key": f"cat-{i}",
                "call_id": f"c-cat-{i}",
                "result_sha256": "a" * 64,
                "artifact_refs": [f"gxa_cat_{i}"],
                "payload": "x" * 180,
            }
            for i in range(6)
        ] + [
            {
                "tool": "gx_python_transform",
                "operation_key": f"py-{i}",
                "call_id": f"c-py-{i}",
                "result_sha256": "b" * 64,
                "artifact_refs": [f"gxa_py_{i}"],
                "payload": "y" * 180,
            }
            for i in range(4)
        ]
        packet = {"scope": "module:m1", "operations": ops}
        compacted = v6_native.compact_brief_operations(None, "r1", "t1", packet, same_thread=True)
        self.assertEqual(len(compacted["operations"]), 2)
        summary = compacted["folded_prior_operations"]
        self.assertEqual(summary["folded_count"], 8)
        self.assertEqual(summary["by_tool"], {"gx_python_transform": 2, "gx_query_catalog": 6})
        self.assertEqual(summary["full_history_via"], "gx_task_context")
        self.assertIn("gxa_cat_0", summary["artifact_refs"])
        self.assertIn("gxa_py_1", summary["artifact_refs"])

        fresh_compacted = v6_native.compact_brief_operations(None, "r1", "t1", packet, same_thread=False)
        self.assertEqual(len(fresh_compacted["operations"]), 4)
        self.assertEqual(fresh_compacted["folded_prior_operations"]["folded_count"], 6)

    def test_current_context_restores_full_operations_from_folded_prior_operations_alone(self):
        """Architect Final R01 BLOCK regression: both same-thread (1 read + 6 catalog + 1 context)
        and fresh-thread deliveries with folded_prior_operations alone must expand all 8 original
        operations in order via gx_task_context (current_context) and clear the folded summary."""
        study = w2._open_wave25_study(self)
        conn, rid = study.conn, study.run_id
        opened = w2._open_adhoc_module(study, "m-expand", inputs=study.materials)
        worker = study.next_actor(opened["scope"])
        orig_ops = (
            [
                {
                    "tool": "gx_query_catalog",
                    "operation_key": f"cat-{i}",
                    "call_id": f"c-cat-{i}",
                    "result_sha256": f"{i}" * 64,
                    "artifact_refs": [f"gxa_cat_{i}"],
                    "payload": "x" * 200,
                }
                for i in range(6)
            ]
            + [
                {
                    "tool": "gx_read_artifact",
                    "operation_key": "read-0",
                    "call_id": "c-read-0",
                    "result_sha256": "r" * 64,
                    "artifact_refs": [study.materials[0]],
                },
                {
                    "tool": "gx_task_context",
                    "operation_key": "ctx-0",
                    "call_id": "c-ctx-0",
                    "result_sha256": "c" * 64,
                    "artifact_refs": [],
                },
            ]
        )
        # Seed a fresh immutable research_contexts row with all 8 operations and bind the task to it.
        ctx_row = conn.execute(
            "SELECT rc.* FROM v6_decision_tasks dt JOIN research_contexts rc USING(context_ref, run_id) "
            "WHERE dt.task_id=?",
            (worker.task_id,),
        ).fetchone()
        snap = json.loads(ctx_row["snapshot_json"])
        snap["operations"] = orig_ops
        new_ctx_ref = f"{ctx_row['context_ref']}_r02"
        with store.transaction(conn):
            conn.execute(
                "INSERT INTO research_contexts(context_ref, run_id, version, previous_context_ref, snapshot_json, sha256, event_cursor, created_by, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    new_ctx_ref,
                    rid,
                    int(ctx_row["version"]) + 100,
                    ctx_row["context_ref"],
                    json.dumps(snap),
                    "0" * 64,
                    ctx_row["event_cursor"],
                    "test",
                    ctx_row["created_at"],
                ),
            )
            conn.execute(
                "UPDATE v6_decision_tasks SET context_ref=? WHERE task_id=?",
                (new_ctx_ref, worker.task_id),
            )
        row = dict(conn.execute("SELECT * FROM p0_roots WHERE task_id=?", (worker.task_id,)).fetchone())
        for same_thread, expected_inline in ((True, 2), (False, 4)):
            with self.subTest(same_thread=same_thread):
                pkt = v6_native.fold_same_thread_read_operations(conn, rid, worker.task_id, snap) if same_thread else snap
                pkt = v6_native.compact_brief_operations(conn, rid, worker.task_id, pkt, same_thread=same_thread)
                self.assertNotIn("folded_read_operations", pkt)
                self.assertIn("folded_prior_operations", pkt)
                self.assertEqual(len(pkt["operations"]), expected_inline)
                test_row = {**row, "brief": v6_native.PREFIX + json.dumps(pkt)}
                # Phase 18 Batch 1: modern harness_policy module gx_task_context keeps folded ops compact by default
                compact_ctx = v6_native.current_context(conn, test_row)
                self.assertEqual(len(compact_ctx["operations"]), expected_inline)
                self.assertIn("folded_prior_operations", compact_ctx)
                self.assertEqual(
                    compact_ctx["folded_prior_operations"]["full_history_via"],
                    "gx_task_context(include_operations=true)",
                )
                # Explicit include_operations=True expands all 8 original operations in exact order and clears folded summary
                expanded = v6_native.current_context(conn, test_row, include_operations=True)
                self.assertEqual(expanded["operations"], orig_ops)
                self.assertNotIn("folded_prior_operations", expanded)
                self.assertNotIn("folded_read_operations", expanded)


class Batch2FormBudgetAndTriageTests(unittest.TestCase):
    def test_flat_decision_wrapper_empty_amend_and_unknown_key_rejection(self):
        study = w2._open_wave25_study(self)
        # 1) Unknown top-level key MUST still raise DECISION_OBJECT_REQUIRED.
        with self.assertRaises(SchemaInvalid) as bad:
            study.call(study.lead, v6_native.DECIDE, {"ops": [], "rationale": "x", "unknown_extra": 1}, "flat-bad")
        self.assertEqual(bad.exception.details.get("reason"), "DECISION_OBJECT_REQUIRED")

        # 2) Valid flat top-level decision (including mode='amend' + ops=[]) auto-wraps and normalizes to resolve!
        rec = study.call(
            study.lead,
            v6_native.DECIDE,
            {"mode": "amend", "rationale": "Wait for more evidence without changing graph.", "ops": []},
            "flat-ok-empty-amend",
        )
        self.assertEqual(rec["task_status"], "ACCEPTED")
        self.assertEqual(rec["outcome"], "maintained")

    def test_standalone_open_branch_omitted_budget_and_no_phantom_promises(self):
        study = w2._open_wave25_study(self)
        conn, rid = study.conn, study.run_id
        # Standalone open_branch with NO add_node and NO budget_limits succeeds under root_on_demand/1!
        rec1 = study.call(
            study.lead,
            v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Open standalone exploratory branch without manual budget_limits.",
                    "ops": [{"op": "open_branch", "branch": "local:explore_a"}],
                }
            },
            "open-standalone-a",
        )
        b_a = rec1["aliases"]["local:explore_a"]
        self.assertEqual(dict(v62_budget._branch_promises(conn, rid)), {})

        # Opening a second standalone branch also creates 0 phantom promises and never hits branch_promises refusal.
        lead2 = study.next_actor("run")
        rec2 = study.call(
            lead2,
            v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Open second standalone branch.",
                    "ops": [{"op": "open_branch", "branch": "local:explore_b"}],
                }
            },
            "open-standalone-b",
        )
        self.assertIn("local:explore_b", rec2["aliases"])
        self.assertEqual(dict(v62_budget._branch_promises(conn, rid)), {})
        self.assertNotEqual(b_a, rec2["aliases"]["local:explore_b"])

    def test_settled_visible_watch_dropped_with_default_fallback_and_unknown_rejected(self):
        study = w2._open_wave25_study(self)
        conn, rid = study.conn, study.run_id
        # Commit one node and mark it SUCCEEDED.
        dec1 = study.call(
            study.lead,
            v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Run initial QC node.",
                    "ops": [
                        {
                            "op": "add_node",
                            "node": "local:qc1",
                            "capability": "deposited-polymer-record-qc@1",
                            "inputs": [study.materials[0]],
                            "parameters": {},
                            "question": "QC check.",
                        }
                    ],
                }
            },
            "add-qc-1",
        )
        nid = dec1["aliases"]["local:qc1"]
        with store.transaction(conn):
            conn.execute(
                "INSERT INTO jobs(job_id, run_id, capability_id, capability_version, env_id, status, idempotency_key, "
                "submit_intent_json, scheduler_kind, input_manifest_ref, resources_json, preflight_json, side_effect_status, timeout_seconds, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("gxj_done_123", rid, "deposited-polymer-record-qc", "1", "control-plane-python", "SUCCEEDED",
                 "ik_gxj_done_123", "{}", "LOCAL_SUBPROCESS", study.materials[0], "{}", "{}", "NONE", 60, "2026-12-23T00:00:00Z"),
            )
            conn.execute("UPDATE v6_nodes SET status='SUCCEEDED', job_id='gxj_done_123' WHERE node_id=?", (nid,))
            store.append_event(
                conn,
                run_id=rid,
                kind="v6.node.settled",
                actor="gx",
                subject_kind="node",
                subject_id=nid,
                new_state="SUCCEEDED",
                payload={"node_id": nid, "job_id": "gxj_done_123"},
            )

        lead2 = study.next_actor("run")
        # Unknown watch MUST still raise invalid_watch_subject.
        with self.assertRaises(SchemaInvalid) as unk:
            study.call(
                lead2,
                v6_native.DECIDE,
                {
                    "decision": {
                        "rationale": "Wait on unknown job.",
                        "ops": [],
                        "reconsider_when": [{"event": "job_settled", "subject_ref": "gxj_nonexistent_999"}],
                    }
                },
                "watch-unknown",
            )
        self.assertEqual(unk.exception.details.get("reason"), "invalid_watch_subject")

        # Already-settled visible job_id AND in-graph node_id in reconsider_when are BOTH dropped cleanly!
        for sub_ref, call_key in (("gxj_done_123", "watch-settled-job"), (nid, "watch-settled-node")):
            with self.subTest(subject_ref=sub_ref):
                actor = study.next_actor("run") if call_key != "watch-settled-job" else lead2
                rec_wait = study.call(
                    actor,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": f"Wait after completed QC via {sub_ref}.",
                            "ops": [],
                            "reconsider_when": [{"event": "job_settled", "subject_ref": sub_ref}],
                        }
                    },
                    call_key,
                )
                self.assertEqual(rec_wait["task_status"], "ACCEPTED")
                self.assertEqual(len(rec_wait["dropped_satisfied_watches"]), 1)
                self.assertEqual(rec_wait["dropped_satisfied_watches"][0]["subject_ref"], sub_ref)
                self.assertEqual(
                    rec_wait["reconsider_when"],
                    [
                        {"event": "evidence_added", "subject_ref": "run"},
                        {"event": "budget_changed", "subject_ref": "run"},
                    ],
                )
                if call_key == "watch-settled-job":
                    # Wake next Lead turn for the node_id subtest.
                    with store.transaction(conn):
                        store.append_event(
                            conn,
                            run_id=rid,
                            kind="v6.observation.added",
                            actor="gx",
                            subject_kind="source",
                            subject_id="obs_wake_node_test",
                            payload={"source": "obs_wake_node_test", "artifact_ref": study.materials[0], "scope": "run"},
                        )

    def test_create_branch_alias_explicit_budget_and_mixed_open_branch_no_double_count(self):
        """Codex Final R01 BLOCK #2 regression:
        1) Alias spelling `create_branch` + `branch_id` with explicit `budget_limits` MUST enforce
           the explicit cap identically to canonical `open_branch` (never treated as auto-pooled).
        2) Opening explicit branch A (`job_submissions=1`) AND omitted-budget branch B in the same
           decision when Run root has `job_submissions=1` MUST succeed without double-counting."""
        study = w2._open_wave25_study(self)
        conn, rid = study.conn, study.run_id
        # Tightly constrain root job_submissions to 1 for the mixed-open test.
        bud_ref = conn.execute("SELECT budget_ref FROM runs WHERE run_id=?", (rid,)).fetchone()[0]
        limits = json.loads(conn.execute("SELECT limits_json FROM budgets WHERE budget_ref=?", (bud_ref,)).fetchone()[0])
        limits["job_submissions"] = 1
        with store.transaction(conn):
            conn.execute("UPDATE budgets SET limits_json=? WHERE budget_ref=?", (json.dumps(limits), bud_ref))

        # 1) Same decision: branch A via `create_branch` with explicit `job_submissions=1`,
        #    branch B omitted with `local:`, and branch C omitted with bare shorthand name (no `local:`).
        rec = study.call(
            study.lead,
            v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Open explicit branch A via alias and omitted-budget branches B/C together.",
                    "ops": [
                        {"op": "create_branch", "branch_id": "local:explicit_a", "budget_limits": {"job_submissions": 1}},
                        {"op": "open_branch", "branch": "local:omitted_b"},
                        {"op": "open_branch", "branch": "omitted_bare"},
                    ],
                }
            },
            "mixed-open-alias",
        )
        self.assertEqual(rec["task_status"], "ACCEPTED")
        b_a = rec["aliases"]["local:explicit_a"]
        b_b = rec["aliases"]["local:omitted_b"]
        b_c = rec["aliases"]["local:omitted_bare"]
        spec_a = json.loads(conn.execute("SELECT spec_json FROM v6_branches WHERE branch_id=?", (b_a,)).fetchone()[0])
        spec_b = json.loads(conn.execute("SELECT spec_json FROM v6_branches WHERE branch_id=?", (b_b,)).fetchone()[0])
        spec_c = json.loads(conn.execute("SELECT spec_json FROM v6_branches WHERE branch_id=?", (b_c,)).fetchone()[0])
        # Alias `create_branch` with explicit cap is NOT auto-pooled; omitted branches B & bare C ARE auto-pooled!
        self.assertFalse(v6_jobs.branch_limits_auto_pooled(conn, rid, b_a, spec_a))
        self.assertTrue(v6_jobs.branch_limits_auto_pooled(conn, rid, b_b, spec_b))
        self.assertTrue(v6_jobs.branch_limits_auto_pooled(conn, rid, b_c, spec_c))
        # Explicit branch A still holds its 1 promise; auto-pooled branches B & bare C add 0 phantom promises.
        self.assertEqual(dict(v62_budget._branch_promises(conn, rid)), {"job_submissions": 1})
        # Attempting to charge 2 job_submissions on explicit branch A MUST be rejected by _branch_room!
        node_stub = {"run_id": rid, "branch_id": b_a, "branch_spec": json.dumps(spec_a)}
        with self.assertRaises(BudgetExceeded):
            v6_jobs._branch_room(conn, node_stub, {"job_submissions": 2})

    def test_shared_job_watch_keeps_active_sibling_when_earlier_node_cancelled(self):
        """Codex Final R02 shared-Job watch regression: when n1 (CANCELLED) and n2 (RUNNING) share
        one job_id, watching job_settled(job_id) MUST map to active n2 (never drop as already_settled)."""
        study = w2._open_wave25_study(self)
        conn, rid = study.conn, study.run_id
        dec1 = study.call(
            study.lead,
            v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Add two nodes sharing a job.",
                    "ops": [
                        {
                            "op": "add_node",
                            "node": "local:n1",
                            "capability": "deposited-polymer-record-qc@1",
                            "inputs": [study.materials[0]],
                            "parameters": {},
                            "question": "QC 1.",
                        },
                        {
                            "op": "add_node",
                            "node": "local:n2",
                            "capability": "deposited-polymer-record-qc@1",
                            "inputs": [study.materials[0]],
                            "parameters": {},
                            "question": "QC 2.",
                        },
                    ],
                }
            },
            "add-two-nodes",
        )
        n1, n2 = dec1["aliases"]["local:n1"], dec1["aliases"]["local:n2"]
        with store.transaction(conn):
            conn.execute(
                "INSERT INTO jobs(job_id, run_id, capability_id, capability_version, env_id, status, idempotency_key, "
                "submit_intent_json, scheduler_kind, input_manifest_ref, resources_json, preflight_json, side_effect_status, timeout_seconds, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("gxj_shared_1", rid, "deposited-polymer-record-qc", "1", "control-plane-python", "RUNNING",
                 "ik_gxj_shared_1", "{}", "LOCAL_SUBPROCESS", study.materials[0], "{}", "{}", "NONE", 60, "2026-12-23T00:00:00Z"),
            )
            conn.execute("UPDATE v6_nodes SET status='CANCELLED', job_id='gxj_shared_1' WHERE node_id=?", (n1,))
            conn.execute("UPDATE v6_nodes SET status='RUNNING', job_id='gxj_shared_1' WHERE node_id=?", (n2,))
            store.append_event(
                conn,
                run_id=rid,
                kind="v6.observation.added",
                actor="gx",
                subject_kind="source",
                subject_id="obs_wake_shared",
                payload={"source": "obs_wake_shared", "artifact_ref": study.materials[0], "scope": "run"},
            )
        lead2 = study.next_actor("run")
        rec = study.call(
            lead2,
            v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Wait on shared job.",
                    "ops": [],
                    "reconsider_when": [
                        {"event": "job_settled", "subject_ref": "gxj_shared_1"},
                        {"event": "budget_changed", "subject_ref": "run"},
                    ],
                }
            },
            "watch-shared-job",
        )
        self.assertEqual(rec["task_status"], "ACCEPTED")
        self.assertNotIn("dropped_satisfied_watches", rec)
        self.assertIn({"event": "job_settled", "subject_ref": n2}, rec["reconsider_when"])

        # Codex R03 #2: shared Job where n1=SUCCEEDED and n2 is BLOCKED or SKIPPED_UPSTREAM_EMPTY
        # (both in v6_jobs.NODE_TERMINAL) MUST drop as already_settled with default wake fallback!
        for term_state in ("BLOCKED", "SKIPPED_UPSTREAM_EMPTY"):
            with self.subTest(terminal_sibling=term_state):
                with store.transaction(conn):
                    conn.execute("UPDATE v6_nodes SET status='SUCCEEDED' WHERE node_id=?", (n1,))
                    conn.execute("UPDATE v6_nodes SET status=? WHERE node_id=?", (term_state, n2))
                    store.append_event(
                        conn,
                        run_id=rid,
                        kind="v6.observation.added",
                        actor="gx",
                        subject_kind="source",
                        subject_id=f"obs_wake_{term_state}",
                        payload={"source": f"obs_wake_{term_state}", "artifact_ref": study.materials[0], "scope": "run"},
                    )
                actor = study.next_actor("run")
                rec_term = study.call(
                    actor,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": f"Wait on shared job with {term_state} sibling.",
                            "ops": [],
                            "reconsider_when": [{"event": "job_settled", "subject_ref": "gxj_shared_1"}],
                        }
                    },
                    f"watch-shared-{term_state}",
                )
                self.assertEqual(rec_term["task_status"], "ACCEPTED")
                self.assertEqual(len(rec_term["dropped_satisfied_watches"]), 1)
                self.assertEqual(rec_term["dropped_satisfied_watches"][0]["reason"], "already_settled")
                self.assertEqual(
                    rec_term["reconsider_when"],
                    [
                        {"event": "evidence_added", "subject_ref": "run"},
                        {"event": "budget_changed", "subject_ref": "run"},
                    ],
                )

    def test_bare_whitespace_branch_and_explicit_local_branch_order_independent(self):
        """Codex Final R03 #1 regression: `branch='a b'` (normalizes to `local:a_b`) and
        `branch='local:a b'` (stays `local:a b` with explicit `job_submissions=1`) MUST be
        order-independent: explicit branch keeps promise 1 and rejects 2 in BOTH orders."""
        for order_name, ops in (
            (
                "bare_first",
                [
                    {"op": "open_branch", "branch": "a b"},
                    {"op": "open_branch", "branch": "local:a b", "budget_limits": {"job_submissions": 1}},
                ],
            ),
            (
                "explicit_first",
                [
                    {"op": "open_branch", "branch": "local:a b", "budget_limits": {"job_submissions": 1}},
                    {"op": "open_branch", "branch": "a b"},
                ],
            ),
        ):
            with self.subTest(order=order_name):
                study = w2._open_wave25_study(self)
                conn, rid = study.conn, study.run_id
                rec = study.call(
                    study.lead,
                    v6_native.DECIDE,
                    {"decision": {"rationale": f"Order test {order_name}.", "ops": ops}},
                    f"order-{order_name}",
                )
                self.assertEqual(rec["task_status"], "ACCEPTED")
                b_bare = rec["aliases"]["local:a_b"]
                b_explicit = rec["aliases"]["local:a b"]
                self.assertNotEqual(b_bare, b_explicit)
                spec_bare = json.loads(conn.execute("SELECT spec_json FROM v6_branches WHERE branch_id=?", (b_bare,)).fetchone()[0])
                spec_explicit = json.loads(conn.execute("SELECT spec_json FROM v6_branches WHERE branch_id=?", (b_explicit,)).fetchone()[0])
                self.assertTrue(v6_jobs.branch_limits_auto_pooled(conn, rid, b_bare, spec_bare))
                self.assertFalse(v6_jobs.branch_limits_auto_pooled(conn, rid, b_explicit, spec_explicit))
                self.assertEqual(dict(v62_budget._branch_promises(conn, rid)), {"job_submissions": 1})
                node_stub = {"run_id": rid, "branch_id": b_explicit, "branch_spec": json.dumps(spec_explicit)}
                with self.assertRaises(BudgetExceeded):
                    v6_jobs._branch_room(conn, node_stub, {"job_submissions": 2})

    def test_refusal_tracker_zero_auto_spawn_and_cleared_on_same_op_commit(self):
        study = w2._open_wave25_study(self)
        conn, rid = study.conn, study.run_id
        # Two consecutive SchemaInvalid open_branch attempts must NOT auto-spawn a diagnostic module.
        for i in range(2):
            with self.assertRaises(SchemaInvalid):
                study.call(
                    study.lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": f"Bad open_branch attempt {i}.",
                            "ops": [{"op": "open_branch", "branch": "local:bad_cap", "budget_limits": {"gpu_jobs": -5}}],
                        }
                    },
                    f"bad-open-{i}",
                )
        diag_cnt = conn.execute(
            "SELECT count(*) FROM v62_modules WHERE run_id=? AND json_extract(grant_json,'$.diagnostic_readonly')=1",
            (rid,),
        ).fetchone()[0]
        self.assertEqual(diag_cnt, 0)
        active_before = conn.execute(
            "SELECT count(*) FROM p0_decision_fault_tracker WHERE run_id=? AND action_key='open_branch' AND status='ACTIVE'",
            (rid,),
        ).fetchone()[0]
        self.assertGreaterEqual(active_before, 1)

        # Committing a valid open_branch in the same scope clears the stale open_branch refusal tracker!
        rec = study.call(
            study.lead,
            v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Valid open_branch clears prior refusal tracker.",
                    "ops": [{"op": "open_branch", "branch": "local:clean_branch"}],
                }
            },
            "good-open-branch",
        )
        self.assertEqual(rec["task_status"], "ACCEPTED")
        active_after = conn.execute(
            "SELECT count(*) FROM p0_decision_fault_tracker WHERE run_id=? AND action_key='open_branch' AND status='ACTIVE'",
            (rid,),
        ).fetchone()[0]
        self.assertEqual(active_after, 0)


if __name__ == "__main__":
    unittest.main()
