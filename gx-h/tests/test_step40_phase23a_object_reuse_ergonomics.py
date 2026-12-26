"""Phase 23A acceptance tests: metering/callback baseline, context delta slimming,
structured rejection diagnostics, canonical JSON publication, and permission-safe
on-demand object discovery (`gx_task_context(objects={...})`).
"""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest

from gx_core import budgets
from gx_core.artifacts import (
    CANONICAL_JSON_VERSION,
    MAX_SEMANTIC_KEY_LEN,
    ArtifactService,
    canonical_json_bytes,
    canonical_json_sha256,
    document_origin,
    parse_strict_json,
)
from gx_core.domain import clock, ids
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.hostobs.app_server_client import ReceivedMessage
from gx_core.native_release import native_state
from gx_core.p0 import (
    claim_feedback,
    harness_policy,
    metering,
    metering_report,
    object_discovery,
    response_attribution,
    roots,
    schema,
    v62_catalog,
    v62_modules,
    v62_native,
    v62_sources,
    v6_costs,
    v6_native,
)
from gx_core.persistence import records, store
from acceptance.harness_refactor.modules.research_study import ResearchStudy


class Phase23ACanonicalJsonTests(unittest.TestCase):
    def test_canonical_json_normalizes_keys_and_whitespace_but_preserves_order_and_types(self):
        raw_a = '{\n  "b": [1, 2, 2],\n  "a": {"y": 1, "x": 1.0}\n}\n'
        raw_b = '{"a":{"x":1.0,"y":1},"b":[1,2,2]}'
        bytes_a, sha_a = canonical_json_sha256(raw_a)
        bytes_b, sha_b = canonical_json_sha256(raw_b)
        self.assertEqual(bytes_a, bytes_b)
        self.assertEqual(sha_a, sha_b)
        self.assertFalse(bytes_a.endswith(b"\n"))

        # Array order and numeric representation (1 vs 1.0) remain distinct.
        self.assertNotEqual(
            canonical_json_bytes({"b": [1, 2]}),
            canonical_json_bytes({"b": [2, 1]}),
        )
        self.assertNotEqual(
            canonical_json_bytes({"x": 1}),
            canonical_json_bytes({"x": 1.0}),
        )

    def test_canonical_json_rejects_duplicate_keys_and_non_finite_numbers(self):
        with self.assertRaises(SchemaInvalid) as dup:
            parse_strict_json('{"a": 1, "a": 2}')
        self.assertEqual(dup.exception.details.get("reason"), "duplicate_json_key")

        for raw in ('{"a": NaN}', '{"a": Infinity}', '{"a": -Infinity}', '{"a": 1e400}'):
            with self.subTest(raw=raw):
                with self.assertRaises(SchemaInvalid) as nf:
                    parse_strict_json(raw)
                self.assertEqual(nf.exception.details.get("reason"), "non_finite_json_number")

        # Bare string exclude_display_keys MUST be rejected (never iterated char-by-char!)
        with self.assertRaises(SchemaInvalid) as bare_ex:
            canonical_json_bytes({"title": "X", "t": 1, "i": 2}, exclude_display_keys="title")
        self.assertEqual(bare_ex.exception.details.get("field"), "exclude_display_keys")
        # Proper tuple strips ONLY top-level 'title' and preserves 't' and 'i'
        kept = json.loads(canonical_json_bytes({"title": "X", "t": 1, "i": 2}, exclude_display_keys=("title",)))
        self.assertEqual(kept, {"t": 1, "i": 2})

        for bad_val in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(bad_val=bad_val):
                with self.assertRaises(SchemaInvalid) as nf:
                    canonical_json_bytes({"x": bad_val})
                self.assertEqual(nf.exception.details.get("reason"), "non_finite_json_number")

    def test_canonical_json_excludes_only_explicit_display_keys_and_keeps_distinct_refs(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            with closing(store.open_store(tmp / "gx.db")) as conn:
                schema.install(conn)
                run_id = records.create_run(conn, objective="Table test", project_ref="p23", actor="pi")
                svc = ArtifactService(conn, root=tmp / "artifacts")
                a1 = svc.publish_canonical_json_object(
                    namespace=f"{run_id}/tables",
                    rel_path="table_a.json",
                    kind="summary_table",
                    object_type="stats.summary_table/1",
                    value={"title": "Run 1", "rows": [{"k": "mean", "v": 2.5}]},
                    exclude_display_keys=("title",),
                    semantic_key="table:alpha",
                    provenance={"role": "source_a"},
                    run_id=run_id,
                    actor="worker_a",
                    origin="BACKEND",
                )
                a2 = svc.publish_canonical_json_object(
                    namespace=f"{run_id}/tables",
                    rel_path="table_b.json",
                    kind="summary_table",
                    object_type="stats.summary_table/1",
                    value={"title": "Run 2", "rows": [{"v": 2.5, "k": "mean"}]},
                    exclude_display_keys=("title",),
                    semantic_key="table:alpha",
                    provenance={"role": "source_b"},
                    run_id=run_id,
                    actor="worker_b",
                    origin="BACKEND",
                )
                self.assertNotEqual(a1.artifact_ref, a2.artifact_ref)
                self.assertEqual(a1.sha256, a2.sha256)
                raw1 = svc.read_bytes(a1.artifact_ref)
                self.assertEqual(raw1, b'{"rows":[{"k":"mean","v":2.5}]}')
                prov1 = json.loads(
                    conn.execute("SELECT provenance_json FROM artifacts WHERE artifact_ref=?", (a1.artifact_ref,)).fetchone()[0]
                )
                self.assertEqual(prov1["object_type"], "stats.summary_table/1")
                self.assertEqual(prov1["canonical_json_version"], CANONICAL_JSON_VERSION)
                self.assertEqual(prov1["canonical_object_key"], "table:alpha")

                # Wrong expected_sha256 MUST fail (never silently ignored!)
                with self.assertRaises(SchemaInvalid) as bad_sha:
                    svc.publish_canonical_json_object(
                        namespace=f"{run_id}/tables", rel_path="table_bad_sha.json",
                        kind="summary_table", object_type="stats.summary_table/1",
                        value={"k": 1}, expected_sha256="0" * 64,
                        run_id=run_id, actor="worker_a", origin="BACKEND",
                    )
                self.assertEqual(bad_sha.exception.details.get("reason"), "sha256_mismatch")

                # Same path + same bytes with DIFFERENT object_type or semantic_key MUST conflict!
                with self.assertRaises(SchemaInvalid) as conf_type:
                    svc.publish_canonical_json_object(
                        namespace=f"{run_id}/tables", rel_path="table_a.json",
                        kind="summary_table", object_type="stats.other_total/1",
                        value={"title": "Run 1", "rows": [{"k": "mean", "v": 2.5}]},
                        exclude_display_keys=("title",), semantic_key="table:beta",
                        provenance={"role": "source_a"}, run_id=run_id, actor="worker_a", origin="BACKEND",
                    )
                self.assertEqual(conf_type.exception.details.get("reason"), "canonical_object_conflict")

                # Exact idempotent retry reuses the same artifact_ref cleanly
                retry = svc.publish_canonical_json_object(
                    namespace=f"{run_id}/tables", rel_path="table_a.json",
                    kind="summary_table", object_type="stats.summary_table/1",
                    value={"title": "Run 1", "rows": [{"v": 2.5, "k": "mean"}]},
                    exclude_display_keys=("title",), semantic_key="table:alpha",
                    provenance={"role": "source_a", "entity_key": "smuggled_should_strip"},
                    run_id=run_id, actor="worker_a", origin="BACKEND",
                )
                self.assertTrue(retry.reused)
                self.assertEqual(retry.artifact_ref, a1.artifact_ref)
                # Provenance-dict smuggled reserved keys never enter stored provenance
                a3 = svc.publish_canonical_json_object(
                    namespace=f"{run_id}/tables", rel_path="table_c.json",
                    kind="summary_table", object_type="stats.summary_table/1",
                    value={"k": 2},
                    provenance={"canonical_object_key": "unvalidated", "entity_key": "unvalidated", "role": "ok"},
                    run_id=run_id, actor="worker_c", origin="BACKEND",
                )
                prov3 = json.loads(
                    conn.execute("SELECT provenance_json FROM artifacts WHERE artifact_ref=?", (a3.artifact_ref,)).fetchone()[0]
                )
                self.assertNotIn("canonical_object_key", prov3)
                self.assertNotIn("entity_key", prov3)
                self.assertEqual(prov3["role"], "ok")

                # Single-variable conflict checks: evidence_origin, origin, job_id, and provenance bool-vs-int
                parent_a = svc.publish_bytes(
                    namespace=f"{run_id}/raw", rel_path="parent_a.json", kind="raw_input",
                    data=b'{"src":"A"}', media_type="application/json", run_id=run_id, actor="pi", origin="BACKEND",
                )
                parent_b = svc.publish_bytes(
                    namespace=f"{run_id}/raw", rel_path="parent_b.json", kind="raw_input",
                    data=b'{"src":"B"}', media_type="application/json", run_id=run_id, actor="pi", origin="BACKEND",
                )
                base_kwargs = dict(
                    namespace=f"{run_id}/tables",
                    rel_path="table_lineage.json",
                    kind="summary_table",
                    object_type="stats.summary_table/1",
                    value={"rows": [{"k": "mean", "v": 1.0}]},
                    semantic_key="table:lineage",
                    provenance={"flags": [True], "role": "derived"},
                    run_id=run_id,
                    job_id="job_alpha",
                    actor="worker_a",
                    origin="BACKEND",
                    evidence_origin=document_origin([parent_a.artifact_ref]),
                )
                lin_first = svc.publish_canonical_json_object(**base_kwargs)
                self.assertFalse(lin_first.reused)
                orig_bytes = Path(lin_first.path).read_bytes()
                orig_ev_count = conn.execute(
                    "SELECT count(*) FROM events WHERE run_id=? AND subject_id=? AND kind='artifact.published'",
                    (run_id, lin_first.artifact_ref),
                ).fetchone()[0]
                self.assertEqual(orig_ev_count, 1)

                # 1) Different evidence_origin parents -> canonical_object_conflict
                # 2) Different origin (BACKEND -> HOST_PUT) -> canonical_object_conflict
                # 3) Different job_id -> canonical_object_conflict
                # 4) Provenance bool vs int ([True] -> [1]) -> canonical_object_conflict
                for label, override in (
                    ("evidence_origin", {"evidence_origin": document_origin([parent_b.artifact_ref])}),
                    ("origin", {"origin": "HOST_PUT"}),
                    ("job_id", {"job_id": "job_beta"}),
                    ("prov_bool_vs_int", {"provenance": {"flags": [1], "role": "derived"}}),
                ):
                    with self.subTest(conflict=label):
                        with self.assertRaises(SchemaInvalid) as conf_err:
                            svc.publish_canonical_json_object(**{**base_kwargs, **override})
                        self.assertEqual(conf_err.exception.details.get("reason"), "canonical_object_conflict")
                        self.assertEqual(conf_err.exception.details.get("artifact_ref"), lin_first.artifact_ref)

                # Original file, artifact row, and single artifact.published event pointing to parent_a remain intact
                self.assertEqual(Path(lin_first.path).read_bytes(), orig_bytes)
                ev_rows = conn.execute(
                    "SELECT json_extract(payload_json, '$.evidence_origin.parents') FROM events "
                    "WHERE run_id=? AND subject_id=? AND kind='artifact.published'",
                    (run_id, lin_first.artifact_ref),
                ).fetchall()
                self.assertEqual(len(ev_rows), 1)
                self.assertEqual(json.loads(ev_rows[0][0]), [parent_a.artifact_ref])

                # Exact identical retry still reuses cleanly
                lin_retry = svc.publish_canonical_json_object(**base_kwargs)
                self.assertTrue(lin_retry.reused)
                self.assertEqual(lin_retry.artifact_ref, lin_first.artifact_ref)

                # Publisher enforces the same 256-char normalized semantic_key cap as object_discovery queries
                too_long_key = "表" * (MAX_SEMANTIC_KEY_LEN + 1)
                with self.assertRaises(SchemaInvalid) as long_err:
                    svc.publish_canonical_json_object(
                        namespace=f"{run_id}/tables", rel_path="table_long_key.json",
                        kind="summary_table", object_type="stats.summary_table/1",
                        value={"k": 1}, semantic_key=too_long_key,
                        run_id=run_id, actor="worker_a", origin="BACKEND",
                    )
                self.assertEqual(long_err.exception.details.get("reason"), "invalid_parameter")
                self.assertEqual(long_err.exception.details.get("field"), "semantic_key")

                # Normal publish_bytes retains original same-path idempotent semantics
                plain_1 = svc.publish_bytes(
                    namespace=f"{run_id}/raw", rel_path="plain_same.json", kind="raw_input",
                    data=b'{"x":1}', media_type="application/json", run_id=run_id, actor="pi", origin="BACKEND",
                )
                plain_2 = svc.publish_bytes(
                    namespace=f"{run_id}/raw", rel_path="plain_same.json", kind="raw_input",
                    data=b'{"x":1}', media_type="application/json", run_id=run_id, actor="pi", origin="HOST_PUT",
                )
                self.assertTrue(plain_2.reused)
                self.assertEqual(plain_2.artifact_ref, plain_1.artifact_ref)


class Phase23AMeteringAndCallbackTests(unittest.TestCase):
    def test_usage_summary_keeps_distinct_views_non_additive_including_in_flight_disputes_and_late_receipts(self):
        cost_report = {
            "PROVIDER_CONFIRMED": {"tokens": 79_503_437},
            "ESTIMATED": {"tokens": 284_924_482, "provisional_budget_tokens": 321_053_325},
            "UNRESOLVED": {"tokens": None, "reservation_refs": ["res_1"]},
            "UNATTRIBUTED_DELTA": {"tokens": 42},
            "possibly_understated_estimate_refs": ["res_2", "res_3"],
            "threads": [],
            "turn_receipts": [
                {"thread_id": "t1", "turn_id": "u1", "disputed": False},
                {"thread_id": "t1", "turn_id": "u2", "disputed": True},
            ],
        }
        risk = {
            "settled_tokens": 364_427_919,
            "reserved_tokens": 50_000,
            "observed_in_flight_tokens": 12_500,
            "committed_tokens": 364_477_919,
        }
        adjustments = [
            {"basis": "TURN_RECEIPT", "delta": -100},
            {"basis": "THREAD_BUDGET_CHECKPOINT", "delta": -500},
            {"basis": "THREAD_BUDGET_CHECKPOINT", "delta": -200},
        ]
        summary = metering_report.usage_summary(cost_report, risk, adjustments=adjustments)
        self.assertEqual(summary["attributed_tokens"], 79_503_437)
        self.assertEqual(summary["provisional_exposure_tokens"], 284_924_482)
        self.assertEqual(summary["provisional_budget_tokens"], 321_053_325)
        self.assertEqual(summary["settled_tokens"], 364_427_919)
        self.assertEqual(summary["reserved_tokens"], 50_000)
        self.assertEqual(summary["observed_in_flight_tokens"], 12_500)
        self.assertEqual(summary["net_risk_tokens"], 364_477_919)
        self.assertNotEqual(summary["net_risk_tokens"], summary["settled_tokens"])
        self.assertEqual(summary["unattributed_delta_tokens"], 42)
        self.assertEqual(summary["unresolved_reservation_count"], 1)
        self.assertEqual(summary["possibly_understated_estimate_count"], 2)
        self.assertEqual(summary["disputed_turn_count"], 1)
        self.assertEqual(summary["late_receipt_adjustment_count"], 1)
        self.assertEqual(summary["checkpoint_adjustment_count"], 2)
        self.assertIn("must not be assumed equal or summed", summary["non_additive_note"])

    def test_metering_inspect_and_resource_report_expose_usage_summary_and_callback_summary_separates_shadow_rows(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            with closing(store.open_store(tmp / "gx.db")) as conn:
                schema.install(conn)
                run_id = records.create_run(conn, objective="Meter check", project_ref="p23", actor="pi")
                root_b = budgets.create_root(conn, run_id=run_id, profile_name="p0", actor="pi", limits={"tokens": 1000})
                conn.execute("UPDATE runs SET budget_ref=? WHERE run_id=?", (root_b, run_id))
                mi = metering.inspect(conn, run_id)
                self.assertIsNotNone(mi["usage_summary"])
                self.assertEqual(mi["usage_summary"]["attributed_tokens"], 0)
                rr = v6_costs.resource_report(conn, run_id, meter=mi)
                self.assertEqual(rr["token_usage_summary"], mi["usage_summary"])

                # Insert authoritative GX ACCEPTED + suppressed MODEL failed shadow + GX_UNLINKED + GX rejection
                diag_ok = json.dumps({"path": "v6_native", "code": "ACCEPTED", "reason": None, "field": None,
                                      "root_key": "rk1", "pool_id": "kimi", "dynamic_tools_sha256": None, "request_sha": "a" * 64})
                diag_rej = json.dumps({"path": "v6_native", "code": "SCOPE_DENIED", "reason": "source_read_receipt_required",
                                       "field": "receipt_id", "root_key": "rk1", "pool_id": "kimi", "dynamic_tools_sha256": None, "request_sha": "b" * 64})
                diag_unlinked = json.dumps({"path": "roots", "code": "SCOPE_DENIED", "reason": None, "field": None,
                                            "root_key": None, "pool_id": "kimi", "dynamic_tools_sha256": None, "request_sha": "c" * 64})
                conn.executemany(
                    "INSERT INTO p0_response_tools(run_id,thread_id,turn_id,call_id,source,tool,namespace,model_call_id,link,outcome,diagnostic_json) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    [
                        (run_id, "th1", "tu1", "c1", "GX", "gx_decide_revision", "gx", "c1", "call_id", "ACCEPTED", diag_ok),
                        (run_id, "th1", "tu1", "c1", "MODEL", "gx_decide_revision", "gx", "c1", "raw_item", "failed", None),
                        (run_id, "th1", "tu1", "c_unpaired_m", "MODEL", "local_shell_call", None, "c_unpaired_m", "raw_item", "completed", None),
                        (run_id, "th1", "tu1", "c2", "GX", "gx_extract_evidence", "gx", "c2", "call_id", "SCOPE_DENIED", diag_rej),
                        (run_id, "th1", "", "c3", "GX_UNLINKED", "gx_read_artifact", "gx", None, None, "SCOPE_DENIED", diag_unlinked),
                        (run_id, "th1", "tu1", "c4_nodiag", "GX", "gx_read_artifact", "gx", "c4_nodiag", "call_id", "SCOPE_DENIED", None),
                    ],
                )
                conn.commit()
                cb = response_attribution.callback_summary(conn, run_id)
                self.assertEqual(cb["gx_attempts"], 4)
                self.assertEqual(cb["gx_linked_attempts"], 3)
                self.assertEqual(cb["gx_unlinked_attempts"], 1)
                self.assertEqual(cb["gx_rejected_total"], 3)
                self.assertEqual(cb["gx_rejected_known_reason"], 1)
                self.assertEqual(cb["gx_rejected_unknown_reason"], 1)
                self.assertEqual(cb["gx_rejected_without_diagnostic"], 1)
                self.assertEqual(cb["gx_unobserved"], 1)
                self.assertEqual(cb["gx_accepted_with_model_failed"], 1)
                self.assertEqual(cb["model_rows_total"], 2)
                self.assertEqual(cb["model_paired_gx_call_rows"], 1)
                self.assertEqual(cb["model_unpaired_rows"], 1)


class Phase23AContextDeltaAndObjectDiscoveryTests(unittest.TestCase):
    def _seed_context_call(self, conn, thread_id, turn_id, call_id, args, result):
        req = {"threadId": thread_id, "turnId": turn_id, "callId": call_id, "tool": "gx_task_context", "arguments": args}
        conn.execute(
            "INSERT INTO p0_v6_native_calls(thread_id,call_id,turn_id,request_json) VALUES(?,?,?,?)",
            (thread_id, call_id, turn_id, ids.canonical_json(req)),
        )
        conn.execute(
            "INSERT INTO p0_root_calls(thread_id,call_id,turn_id,request_sha,result_json) VALUES(?,?,?,?,?)",
            (thread_id, call_id, turn_id, ids.sha256_of_obj(req), ids.canonical_json(result)),
        )

    def test_include_operations_delta_chain_preserves_operations_and_isolates_objects_page_and_compaction(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            with ResearchStudy(tmp) as study:
                conn, run_id = study.conn, study.run_id
                tid, turn_id = study.lead.thread, study.lead.turn
                mod_id = "mod_1"
                scope = f"module:{mod_id}"
                conn.execute(
                    "INSERT OR IGNORE INTO p0_root_deliveries(run_id,event_id,thread_id,client_id,text_sha256,human,interrupt,state,method,turn_id) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (run_id, "module_turn:p23", tid, "cid_p23", "0" * 64, 0, 0, "acknowledged", "turn/start", turn_id),
                )
                row = dict(conn.execute("SELECT * FROM p0_roots WHERE thread_id=?", (tid,)).fetchone())
                big_verified = [{"job_id": f"gxj_{i:04d}", "status": "SUCCEEDED", "summary": "x" * 120} for i in range(40)]
                folded_ops = [{"op": "recent_1"}, {"op": "recent_2"}]
                full_ops = [{"op": f"op_{i}", "payload": "y" * 40} for i in range(12)]
                base_common = {
                    "run_id": run_id,
                    "scope": scope,
                    "module_instance_id": mod_id,
                    "harness_policy": harness_policy.VERSION,
                    "verified_jobs": big_verified,
                }
                doc_default = {**base_common, "operations": folded_ops, "folded_prior_operations": {"count": 10}}
                doc_expand = {**base_common, "operations": full_ops}

                # 1) Initial default call (establishes full anchor)
                self._seed_context_call(conn, tid, turn_id, "c1_def", {}, doc_default)

                # 2) Expand (include_operations=True): keeps operations FULL, folds unchanged verified_jobs!
                exp1 = v6_native.project_context_delta(
                    conn, row, turn_id, doc_expand,
                    force_full=False,
                    always_full_keys=("operations",),
                    full_context_via="gx_task_context(full=true, include_operations=true)",
                )
                self.assertEqual(exp1.get("context_mode"), "delta")
                self.assertEqual(exp1.get("full_context_via"), "gx_task_context(full=true, include_operations=true)")
                self.assertEqual(exp1["operations"], full_ops)
                self.assertTrue(v6_native.is_unchanged_marker(exp1["verified_jobs"]))
                self.assertLess(len(ids.canonical_json(exp1)), len(ids.canonical_json(doc_expand)))
                self._seed_context_call(conn, tid, turn_id, "c2_exp1", {"include_operations": True}, exp1)

                # 3) Re-expand (include_operations=True twice): operations STILL full (NOT folded into marker!)
                exp2 = v6_native.project_context_delta(
                    conn, row, turn_id, doc_expand,
                    force_full=False,
                    always_full_keys=("operations",),
                    full_context_via="gx_task_context(full=true, include_operations=true)",
                )
                self.assertEqual(exp2.get("context_mode"), "delta")
                self.assertEqual(exp2["operations"], full_ops)
                self.assertTrue(v6_native.is_unchanged_marker(exp2["verified_jobs"]))
                self._seed_context_call(conn, tid, turn_id, "c3_exp2", {"include_operations": True}, exp2)

                # 4) Insert standalone objects_page call in the middle — MUST NOT disturb delta baseline!
                obj_page = {
                    "schema": object_discovery.SCHEMA,
                    "context_view": object_discovery.CONTEXT_VIEW,
                    "scope": scope,
                    "snapshot_event_cursor": 10,
                    "query": {},
                    "items": [],
                    "returned": 0,
                    "total_authorized_matching": 0,
                    "next_cursor": None,
                }
                self._seed_context_call(conn, tid, turn_id, "c4_objs", {"objects": {}}, obj_page)

                # 5) Back to default: still chains from c3_exp2 (skipping c4_objs!), folds verified_jobs
                def2 = v6_native.project_context_delta(conn, row, turn_id, doc_default, force_full=False)
                self.assertEqual(def2.get("context_mode"), "delta")
                self.assertEqual(def2.get("baseline_call_id"), "c3_exp2")
                self.assertEqual(def2["operations"], folded_ops)
                self.assertTrue(v6_native.is_unchanged_marker(def2["verified_jobs"]))
                self._seed_context_call(conn, tid, turn_id, "c5_def2", {}, def2)

                # 6) Double true (full=True, include_operations=True): bypasses delta completely
                dbl = v6_native.project_context_delta(
                    conn, row, turn_id, doc_expand,
                    force_full=True,
                    always_full_keys=("operations",),
                    full_context_via="gx_task_context(full=true, include_operations=true)",
                )
                self.assertNotIn("context_mode", dbl)
                self.assertEqual(dbl, doc_expand)

                # Replay chain verifies 100% exact reconstruction of every regular step
                replay = v6_native.replay_context_delta_chain(
                    conn, run_id, tid, filter_scope=scope, filter_module_instance_id=mod_id, track_values=True,
                )
                reconstructed = {r["call_id"]: r["reconstructed"] for r in replay["records"]}
                self.assertNotIn("c4_objs", reconstructed)
                self.assertEqual(reconstructed["c2_exp1"], doc_expand)
                self.assertEqual(reconstructed["c3_exp2"], doc_expand)
                self.assertEqual(reconstructed["c5_def2"], doc_default)

                # 7) Compaction cutoff NEVER crossed
                last_rowid = conn.execute("SELECT MAX(rowid) FROM p0_root_calls WHERE thread_id=?", (tid,)).fetchone()[0]
                store.append_event(
                    conn, run_id=run_id, kind="p0.thread.compacted", actor="host",
                    subject_kind="thread", subject_id=tid,
                    payload={"last_call_rowid": last_rowid},
                    evidence_level="EXECUTION_OBSERVED",
                )
                after_compact = v6_native.project_context_delta(
                    conn, row, turn_id, doc_expand,
                    force_full=False,
                    always_full_keys=("operations",),
                    full_context_via="gx_task_context(full=true, include_operations=true)",
                )
                self.assertNotIn("context_mode", after_compact)
                self.assertEqual(after_compact, doc_expand)

    def test_object_discovery_security_controls_pagination_and_two_consumer_adoption(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            with ResearchStudy(tmp) as study:
                conn, rid = study.conn, study.run_id
                svc = ArtifactService(conn)

                # 1) Publish canonical summary tables BEFORE task freeze
                t_auth = svc.publish_canonical_json_object(
                    namespace=f"{rid}/stats",
                    rel_path="summary_a.json",
                    kind="summary_table",
                    object_type="stats.summary_table/1",
                    value={"rows": [{"metric": "mean", "value": 10.0}]},
                    semantic_key="dataset:cohort_1",
                    provenance={"role": "primary_table"},
                    run_id=rid,
                    actor="producer_1",
                    origin="BACKEND",
                )
                # Negative control 1: identical bytes & object_type, NOT authorized in Lead's task visible_refs
                t_unauth_same_digest = svc.publish_canonical_json_object(
                    namespace=f"{rid}/stats",
                    rel_path="summary_secret_copy.json",
                    kind="summary_table",
                    object_type="stats.summary_table/1",
                    value={"rows": [{"value": 10.0, "metric": "mean"}]},
                    semantic_key="dataset:cohort_1",
                    provenance={"role": "restricted_copy"},
                    run_id=rid,
                    actor="producer_secret",
                    origin="BACKEND",
                )
                self.assertEqual(t_auth.sha256, t_unauth_same_digest.sha256)

                # Negative control 2: same semantic_key, DIFFERENT source/provenance, authorized
                t_alt_source = svc.publish_canonical_json_object(
                    namespace=f"{rid}/stats",
                    rel_path="summary_b.json",
                    kind="summary_table",
                    object_type="stats.summary_table/1",
                    value={"rows": [{"metric": "mean", "value": 11.2}]},
                    semantic_key="dataset:cohort_1",
                    provenance={"role": "recalibrated_table"},
                    run_id=rid,
                    actor="producer_2",
                    origin="BACKEND",
                )

                # Negative control 4: retracted primary source
                t_retracted = svc.publish_canonical_json_object(
                    namespace=f"{rid}/stats",
                    rel_path="summary_retracted.json",
                    kind="summary_table",
                    object_type="stats.summary_table/1",
                    value={"rows": [{"metric": "mean", "value": 99.0}]},
                    semantic_key="dataset:retracted",
                    provenance={"role": "withdrawn_table"},
                    run_id=rid,
                    actor="producer_3",
                    origin="BACKEND",
                )
                now_ts = clock.now_iso()
                conn.execute(
                    "INSERT INTO sources(source_id,namespace,status,kind,tier,title,version,"
                    "blob_artifact_ref,blob_sha256,bytes,media_type,parser,parser_version,"
                    "text_coverage,segments_count,retraction_status,sha256,origin,provenance_json,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("gxs_retracted_1", rid, "RETRACTED", "article", "PRIMARY", "Retracted table", t_retracted.sha256,
                     t_retracted.artifact_ref, t_retracted.sha256, t_retracted.bytes, "application/json",
                     "gx.offline.paragraphs.2", "2", "FULL_TEXT", 1, "RETRACTED",
                     t_retracted.sha256, "BACKEND", "{}", now_ts, now_ts),
                )

                # Negative control 5: undeclared/legacy artifact AND derived_transform artifact
                t_untyped = svc.publish_bytes(
                    namespace=f"{rid}/raw",
                    rel_path="legacy.json",
                    kind="legacy_blob",
                    data='{"untyped": true}',
                    media_type="application/json",
                    run_id=rid,
                    actor="legacy",
                    origin="BACKEND",
                )
                t_derived = svc.publish_bytes(
                    namespace=f"{rid}/derived",
                    rel_path="derived.json",
                    kind="derived_transform",
                    data='{"derived": true}',
                    media_type="application/json",
                    provenance={"object_type": "stats.summary_table/1"},
                    run_id=rid,
                    actor="transform",
                    origin="BACKEND",
                )

                # Negative control 6: job output from independent_repeat=True node (discovered, whole_job_reusable=False)
                jid_rep = ids.new_id("job")
                in_man = svc.make_input_manifest(namespace=f"{rid}/inputs", run_id=rid, entries=[])
                conn.execute(
                    "INSERT INTO jobs(job_id,run_id,capability_id,capability_version,status,"
                    "idempotency_key,submit_intent_json,input_manifest_ref,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (jid_rep, rid, "stats-summary", "1", "SUCCEEDED",
                     "idem_rep_1", "{}", in_man.artifact_ref, now_ts),
                )
                t_repeat = svc.publish_canonical_json_object(
                    namespace=f"{rid}/jobs",
                    rel_path="repeat_summary.json",
                    kind="summary_table",
                    object_type="stats.summary_table/1",
                    value={"rows": [{"metric": "mean", "value": 10.5}]},
                    semantic_key="dataset:repeat_1",
                    run_id=rid,
                    job_id=jid_rep,
                    actor="runner",
                    origin="JOB_OUTPUT",
                )
                nid_rep = "node_repeat_1"
                dec_art = svc.publish_bytes(
                    namespace=f"{rid}/decisions", rel_path="dec_rep.json", kind="decision",
                    data="{}", media_type="application/json", run_id=rid, actor="test", origin="BACKEND",
                )
                conn.execute(
                    "INSERT INTO v6_graph_versions(run_id,version,sha256,graph_json,decision_ref) VALUES(?,?,?,?,?)",
                    (rid, 1, dec_art.sha256, "{}", dec_art.artifact_ref),
                )
                conn.execute(
                    "INSERT INTO v6_branches(branch_id,run_id,decision_ref,spec_json,status) VALUES(?,?,?,?,?)",
                    ("branch_main", rid, dec_art.artifact_ref, "{}", "OPEN"),
                )
                conn.execute(
                    "INSERT INTO v6_nodes(node_id,run_id,branch_id,version,decision_ref,operation_key,spec_json,status,job_id,result_ref) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (nid_rep, rid, "branch_main", 1, dec_art.artifact_ref, "op_rep",
                     json.dumps({"capability": "stats-summary@1", "independent_repeat": True}),
                     "SUCCEEDED", jid_rep, t_repeat.artifact_ref),
                )
                store.append_event(
                    conn, run_id=rid, kind="v6.node.settled", actor="gx:job",
                    subject_kind="node", subject_id=nid_rep, new_state="SUCCEEDED",
                    payload={"job_id": jid_rep, "result_ref": t_repeat.artifact_ref},
                    evidence_level="EXECUTION_OBSERVED",
                )

                # Snapshot cursor BEFORE publishing the future artifact (Negative control 3)
                cursor_now = v62_sources.head_seq(conn, rid)
                lead_row = dict(conn.execute("SELECT * FROM p0_roots WHERE thread_id=?", (study.lead.thread,)).fetchone())
                dt_row = conn.execute(
                    "SELECT rc.*, dt.visible_refs_json FROM v6_decision_tasks dt "
                    "JOIN research_contexts rc ON rc.context_ref=dt.context_ref AND rc.run_id=dt.run_id "
                    "WHERE dt.run_id=? AND dt.task_id=?",
                    (rid, lead_row["task_id"]),
                ).fetchone()

                # Authorize t_auth, t_alt_source, t_retracted, t_untyped, t_derived, t_repeat (NOT t_unauth_same_digest!)
                granted_refs = sorted(
                    set(json.loads(dt_row["visible_refs_json"]))
                    | {
                        t_auth.artifact_ref,
                        t_alt_source.artifact_ref,
                        t_retracted.artifact_ref,
                        t_untyped.artifact_ref,
                        t_derived.artifact_ref,
                        t_repeat.artifact_ref,
                    }
                )
                new_ctx_ref = f"{dt_row['context_ref']}_p23"
                conn.execute(
                    "INSERT INTO research_contexts(context_ref,run_id,version,previous_context_ref,"
                    "snapshot_json,sha256,event_cursor,created_by,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (new_ctx_ref, rid, int(dt_row["version"]) + 50, dt_row["context_ref"],
                     dt_row["snapshot_json"], dt_row["sha256"], cursor_now, "test", dt_row["created_at"]),
                )
                conn.execute(
                    "UPDATE v6_decision_tasks SET context_ref=?, visible_refs_json=? WHERE run_id=? AND task_id=?",
                    (new_ctx_ref, json.dumps(granted_refs), rid, lead_row["task_id"]),
                )
                study.roots._allow_refs(lead_row["root_key"], granted_refs)

                # Negative control 3: artifact published AFTER task event_cursor (even if added to visible & reads!)
                t_future = svc.publish_canonical_json_object(
                    namespace=f"{rid}/stats",
                    rel_path="summary_future.json",
                    kind="summary_table",
                    object_type="stats.summary_table/1",
                    value={"rows": [{"metric": "mean", "value": 999.0}]},
                    semantic_key="dataset:future",
                    run_id=rid,
                    actor="future_worker",
                    origin="BACKEND",
                )
                conn.execute(
                    "UPDATE v6_decision_tasks SET visible_refs_json=? WHERE run_id=? AND task_id=?",
                    (json.dumps(sorted(set(granted_refs) | {t_future.artifact_ref})), rid, lead_row["task_id"]),
                )
                study.roots._allow_refs(lead_row["root_key"], [t_future.artifact_ref])
                conn.commit()

                # Default gx_task_context() adds ZERO object discovery list / counts
                default_ctx = study.call(study.lead, "gx_task_context", {}, "p23-def-ctx")
                self.assertNotIn("objects", default_ctx)
                self.assertNotIn("object_counts", default_ctx)

                # Standalone objects query (full page)
                page = study.call(
                    study.lead,
                    "gx_task_context",
                    {"objects": {"object_type": "stats.summary_table/1"}},
                    "p23-obj-all",
                )
                self.assertEqual(page["schema"], object_discovery.SCHEMA)
                self.assertEqual(page["context_view"], object_discovery.CONTEXT_VIEW)
                self.assertEqual(page["snapshot_event_cursor"], cursor_now)
                refs_found = [item["artifact_ref"] for item in page["items"]]
                self.assertEqual(
                    set(refs_found),
                    {t_auth.artifact_ref, t_alt_source.artifact_ref, t_repeat.artifact_ref},
                )
                # Strict negative controls: NONE of these may appear!
                self.assertNotIn(t_unauth_same_digest.artifact_ref, refs_found)
                self.assertNotIn(t_future.artifact_ref, refs_found)
                self.assertNotIn(t_retracted.artifact_ref, refs_found)
                self.assertNotIn(t_untyped.artifact_ref, refs_found)
                self.assertNotIn(t_derived.artifact_ref, refs_found)

                # No cross-seat sibling or raw filesystem path leaks
                for item in page["items"]:
                    self.assertNotIn("same_content_siblings", item)
                    self.assertNotIn("rel_path", item)

                # Same semantic_key different provenance -> both preserved with distinct source_summary
                by_key = study.call(
                    study.lead,
                    "gx_task_context",
                    {"objects": {"semantic_key": "dataset:cohort_1"}},
                    "p23-obj-skey",
                )
                self.assertEqual(
                    {i["artifact_ref"] for i in by_key["items"]},
                    {t_auth.artifact_ref, t_alt_source.artifact_ref},
                )
                self.assertEqual(
                    {i["source_summary"]["role"] for i in by_key["items"]},
                    {"primary_table", "recalibrated_table"},
                )

                # Independent repeat job output is discovered but whole_job_reusable is NOT affirmed
                repeat_item = next(i for i in page["items"] if i["artifact_ref"] == t_repeat.artifact_ref)
                self.assertEqual(repeat_item["source_summary"]["producer_capability"], "stats-summary@1")
                self.assertNotIn("whole_job_reusable", repeat_item["source_summary"])

                # Cursor-exact job_status: post-cursor job.transition to SUCCEEDED must NOT mutate earlier cursor!
                store.append_event(
                    conn, run_id=rid, kind="job.transition", actor="runner",
                    subject_kind="job", subject_id=jid_rep, prev_state="RUNNING", new_state="SUCCEEDED",
                    payload={}, evidence_level="EXECUTION_OBSERVED",
                )
                page_after_job_ev = study.call(
                    study.lead,
                    "gx_task_context",
                    {"objects": {"object_type": "stats.summary_table/1"}},
                    "p23-obj-after-job-ev",
                )
                repeat_after = next(i for i in page_after_job_ev["items"] if i["artifact_ref"] == t_repeat.artifact_ref)
                self.assertNotIn("job_status", repeat_after["source_summary"])

                # Positive single-predicate whole_job_reusable=True delegation check
                from unittest.mock import patch
                from gx_core.p0 import v6_jobs
                fake_reusable = [{"job_id": jid_rep, "result_ref": t_repeat.artifact_ref, "reusable_across_seats": True}]
                with patch.object(v6_jobs, "reusable_public_job_outputs", return_value=fake_reusable):
                    page_reusable = object_discovery.query_authorized_objects(
                        conn, lead_row, {"object_type": "stats.summary_table/1"},
                    )
                rep_pos = next(i for i in page_reusable["items"] if i["artifact_ref"] == t_repeat.artifact_ref)
                self.assertTrue(rep_pos["source_summary"].get("whole_job_reusable"))
                auth_pos = next(i for i in page_reusable["items"] if i["artifact_ref"] == t_auth.artifact_ref)
                self.assertNotIn("whole_job_reusable", auth_pos["source_summary"])

                # 256-char CJK semantic_key cursor remains compact (<256 chars) and round-trips cleanly
                cjk_key = "表" * 256
                cjk_1 = svc.publish_canonical_json_object(
                    namespace=f"{rid}/cjk", rel_path="cjk_1.json", kind="summary_table",
                    object_type="stats.cjk_table/1", value={"n": 1}, semantic_key=cjk_key,
                    run_id=rid, actor="lead", origin="BACKEND",
                )
                cjk_2 = svc.publish_canonical_json_object(
                    namespace=f"{rid}/cjk", rel_path="cjk_2.json", kind="summary_table",
                    object_type="stats.cjk_table/1", value={"n": 2}, semantic_key=cjk_key,
                    run_id=rid, actor="lead", origin="BACKEND",
                )
                cjk_cur = v62_sources.head_seq(conn, rid)
                dt_cjk = conn.execute(
                    "SELECT rc.*, dt.visible_refs_json FROM v6_decision_tasks dt "
                    "JOIN research_contexts rc ON rc.context_ref=dt.context_ref AND rc.run_id=dt.run_id "
                    "WHERE dt.run_id=? AND dt.task_id=?",
                    (rid, lead_row["task_id"]),
                ).fetchone()
                cjk_ctx = f"{dt_cjk['context_ref']}_cjk"
                conn.execute(
                    "INSERT INTO research_contexts(context_ref,run_id,version,previous_context_ref,"
                    "snapshot_json,sha256,event_cursor,created_by,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (cjk_ctx, rid, int(dt_cjk["version"]) + 80, dt_cjk["context_ref"],
                     dt_cjk["snapshot_json"], dt_cjk["sha256"], cjk_cur, "test", dt_cjk["created_at"]),
                )
                conn.execute(
                    "UPDATE v6_decision_tasks SET context_ref=?, visible_refs_json=? WHERE run_id=? AND task_id=?",
                    (cjk_ctx, json.dumps(sorted(set(json.loads(dt_cjk["visible_refs_json"])) | {cjk_1.artifact_ref, cjk_2.artifact_ref})),
                     rid, lead_row["task_id"]),
                )
                study.roots._allow_refs(lead_row["root_key"], [cjk_1.artifact_ref, cjk_2.artifact_ref])
                conn.commit()
                cjk_p1 = object_discovery.query_authorized_objects(
                    conn, lead_row, {"semantic_key": cjk_key, "limit": 1},
                )
                self.assertIsNotNone(cjk_p1["next_cursor"])
                self.assertLess(len(cjk_p1["next_cursor"]), 256)
                # Keyset continuation stability: revoking page 1's item MUST NOT skip page 2's item!
                conn.execute(
                    "DELETE FROM p0_root_artifact_reads WHERE root_key=? AND artifact_ref=?",
                    (lead_row["root_key"], cjk_p1["items"][0]["artifact_ref"]),
                )
                conn.commit()
                cjk_p2 = object_discovery.query_authorized_objects(
                    conn, lead_row, {"semantic_key": cjk_key, "limit": 1, "cursor": cjk_p1["next_cursor"]},
                )
                self.assertEqual(len(cjk_p2["items"]), 1)
                self.assertNotEqual(cjk_p2["items"][0]["artifact_ref"], cjk_p1["items"][0]["artifact_ref"])
                # Restore lead task cursor back to cursor_now for subsequent checks
                conn.execute(
                    "UPDATE v6_decision_tasks SET context_ref=? WHERE run_id=? AND task_id=?",
                    (new_ctx_ref, rid, lead_row["task_id"]),
                )
                conn.commit()

                # Cursor pagination (limit=1 across 3 items) & mismatched filter rejection
                p1 = study.call(
                    study.lead,
                    "gx_task_context",
                    {"objects": {"object_type": "stats.summary_table/1", "limit": 1}},
                    "p23-obj-p1",
                )
                self.assertEqual(len(p1["items"]), 1)
                self.assertIsNotNone(p1["next_cursor"])
                self.assertIn("repeat the same filter", p1["note"])
                p2 = study.call(
                    study.lead,
                    "gx_task_context",
                    {"objects": {"object_type": "stats.summary_table/1", "limit": 1, "cursor": p1["next_cursor"]}},
                    "p23-obj-p2",
                )
                self.assertEqual(len(p2["items"]), 1)
                self.assertNotEqual(p1["items"][0]["artifact_ref"], p2["items"][0]["artifact_ref"])
                with self.assertRaises(SchemaInvalid) as mismatch:
                    study.call(
                        study.lead,
                        "gx_task_context",
                        {"objects": {"object_type": "stats.other_table/1", "cursor": p1["next_cursor"]}},
                        "p23-obj-bad-cursor",
                    )
                self.assertEqual(mismatch.exception.details.get("reason"), "invalid_pagination")

                # Cannot combine objects with full or other context flags
                with self.assertRaises(SchemaInvalid) as combo:
                    study.call(study.lead, "gx_task_context", {"objects": {}, "full": True}, "p23-obj-combo")
                self.assertEqual(combo.exception.details.get("reason"), "invalid_parameter")
                self.assertEqual(combo.exception.details.get("field"), "objects")

                # Zero read receipts created by discovery itself
                read_ev_count = conn.execute(
                    "SELECT count(*) FROM events WHERE run_id=? AND kind LIKE '%artifact_read%' AND subject_id=?",
                    (rid, t_auth.artifact_ref),
                ).fetchone()[0]
                self.assertEqual(read_ev_count, 0)

                # Two consumers (Lead + authorized Module) discover same ref via same entrypoint;
                # revoking read access fails closed on live receipt replay.
                read_back = study.call(study.lead, "gx_read_artifact", {"ref": t_auth.artifact_ref}, "p23-read-auth")
                self.assertEqual(read_back["rows"][0]["value"], 10.0)
                # Swap to second consumer object (t_alt_source) while preserving t_auth untouched
                read_alt = study.call(study.lead, "gx_read_artifact", {"ref": t_alt_source.artifact_ref}, "p23-read-alt")
                self.assertEqual(read_alt["rows"][0]["value"], 11.2)
                self.assertEqual(json.loads(svc.read_bytes(t_auth.artifact_ref))["rows"][0]["value"], 10.0)
                conn.execute(
                    "DELETE FROM p0_root_artifact_reads WHERE root_key=? AND artifact_ref=?",
                    (lead_row["root_key"], t_auth.artifact_ref),
                )
                conn.commit()
                with self.assertRaises(ScopeDenied):
                    object_discovery.check_live_receipt(conn, lead_row, page)

    def test_module_scope_object_discovery_and_unauthorized_read_reason(self):
        from tests import test_wave2_brain_autonomy as w2

        study = w2._open_wave25_study(self)
        conn, rid = study.conn, study.run_id
        svc = ArtifactService(conn)
        t_shared = svc.publish_canonical_json_object(
            namespace=f"{rid}/stats", rel_path="shared_table.json", kind="summary_table",
            object_type="stats.summary_table/1", value={"rows": [{"k": "n", "v": 42}]},
            semantic_key="table:shared", provenance={"role": "shared_input"},
            run_id=rid, actor="lead", origin="BACKEND",
        )
        t_lead_only = svc.publish_canonical_json_object(
            namespace=f"{rid}/stats", rel_path="lead_only_table.json", kind="summary_table",
            object_type="stats.summary_table/1", value={"rows": [{"k": "n", "v": 42}]},
            semantic_key="table:shared", provenance={"role": "lead_private"},
            run_id=rid, actor="lead", origin="BACKEND",
        )
        # Grant t_shared + t_lead_only to Lead, then open module with ONLY t_shared in inputs
        lead_row = dict(conn.execute("SELECT * FROM p0_roots WHERE thread_id=?", (study.lead.thread,)).fetchone())
        dt_lead = conn.execute(
            "SELECT visible_refs_json FROM v6_decision_tasks WHERE run_id=? AND task_id=?",
            (rid, lead_row["task_id"]),
        ).fetchone()
        lead_vis = sorted(set(json.loads(dt_lead["visible_refs_json"])) | {t_shared.artifact_ref, t_lead_only.artifact_ref})
        with store.transaction(conn):
            conn.execute(
                "UPDATE v6_decision_tasks SET visible_refs_json=? WHERE run_id=? AND task_id=?",
                (json.dumps(lead_vis), rid, lead_row["task_id"]),
            )
        study.roots._allow_refs(lead_row["root_key"], [t_shared.artifact_ref, t_lead_only.artifact_ref])

        opened = w2._open_adhoc_module(study, "m-p23-obj", inputs=study.materials)
        worker = study.next_actor(opened["scope"])
        # Grant ONLY t_shared to this module (NOT t_lead_only even though identical canonical bytes!)
        mod_row = dict(conn.execute("SELECT * FROM p0_roots WHERE task_id=?", (worker.task_id,)).fetchone())
        mod_inst = conn.execute(
            "SELECT module_instance_id, grant_json FROM v62_modules WHERE run_id=? AND scope=?",
            (rid, opened["scope"]),
        ).fetchone()
        grant = json.loads(mod_inst["grant_json"])
        grant["input_refs"] = sorted(set(grant.get("input_refs") or ()) | {t_shared.artifact_ref})
        dt_mod = conn.execute(
            "SELECT rc.*, dt.visible_refs_json FROM v6_decision_tasks dt "
            "JOIN research_contexts rc ON rc.context_ref=dt.context_ref AND rc.run_id=dt.run_id "
            "WHERE dt.run_id=? AND dt.task_id=?",
            (rid, worker.task_id),
        ).fetchone()
        mod_vis = sorted(set(json.loads(dt_mod["visible_refs_json"])) | {t_shared.artifact_ref})
        mod_cursor = v62_sources.head_seq(conn, rid)
        new_mod_ctx = f"{dt_mod['context_ref']}_p23m"
        with store.transaction(conn):
            conn.execute(
                "UPDATE v62_modules SET grant_json=? WHERE run_id=? AND module_instance_id=?",
                (json.dumps(grant), rid, mod_inst["module_instance_id"]),
            )
            conn.execute(
                "INSERT INTO research_contexts(context_ref,run_id,version,previous_context_ref,"
                "snapshot_json,sha256,event_cursor,created_by,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (new_mod_ctx, rid, int(dt_mod["version"]) + 60, dt_mod["context_ref"],
                 dt_mod["snapshot_json"], dt_mod["sha256"], mod_cursor, "test", dt_mod["created_at"]),
            )
            conn.execute(
                "UPDATE v6_decision_tasks SET context_ref=?, visible_refs_json=? WHERE run_id=? AND task_id=?",
                (new_mod_ctx, json.dumps(mod_vis), rid, worker.task_id),
            )
        study.roots._allow_refs(mod_row["root_key"], [t_shared.artifact_ref])
        # Module sees ONLY t_shared (NEVER t_lead_only even though identical canonical bytes!)
        mod_page = study.call(
            worker,
            "gx_task_context",
            {"objects": {"object_type": "stats.summary_table/1"}, "operation_key": "op-mod-objs-1"},
            "p23-mod-objs",
        )
        self.assertEqual([i["artifact_ref"] for i in mod_page["items"]], [t_shared.artifact_ref])

        # Two real consumers (Lead + Module) both read the exact same discovered artifact_ref
        lead_doc = study.call(study.lead, "gx_read_artifact", {"ref": t_shared.artifact_ref}, "p23-lead-read-shared")
        mod_doc = study.call(worker, "gx_read_artifact", {"ref": t_shared.artifact_ref}, "p23-mod-read-shared")
        self.assertEqual(lead_doc, {"rows": [{"k": "n", "v": 42}]})
        self.assertEqual(mod_doc, lead_doc)

        # Replay path 1: exact same call_id replay via real Roots._call while still authorized -> identical hash
        same_call_req = {
            "threadId": worker.thread,
            "turnId": worker.turn,
            "callId": "p23-mod-objs",
            "tool": "gx_task_context",
            "arguments": {"objects": {"object_type": "stats.summary_table/1"}, "operation_key": "op-mod-objs-1"},
        }
        replayed_ok = study.roots._call(same_call_req)
        self.assertEqual(ids.sha256_of_obj(replayed_ok), ids.sha256_of_obj(mod_page))

        # Replay path 2: different call_id, same operation_key replay via v62_native.perform_read -> identical hash
        op_replay_ok = study.call(
            worker,
            "gx_task_context",
            {"objects": {"object_type": "stats.summary_table/1"}, "operation_key": "op-mod-objs-1"},
            "p23-mod-objs-op-replay-ok",
        )
        self.assertEqual(ids.sha256_of_obj(op_replay_ok), ids.sha256_of_obj(mod_page))

        # Revoke module read access on t_shared -> ALL replay/redelivery paths MUST fail closed!
        with store.transaction(conn):
            conn.execute(
                "DELETE FROM p0_root_artifact_reads WHERE root_key=? AND artifact_ref=?",
                (mod_row["root_key"], t_shared.artifact_ref),
            )
        # 1) Exact call_id replay via real Roots._call (previously bypassed check_live_receipt!)
        with self.assertRaises(ScopeDenied):
            study.roots._call(same_call_req)
        # 2) Same operation_key replay with new call_id via v62_native.perform_read!
        with self.assertRaises(ScopeDenied):
            study.call(
                worker,
                "gx_task_context",
                {"objects": {"object_type": "stats.summary_table/1"}, "operation_key": "op-mod-objs-1"},
                "p23-mod-objs-op-replay-revoked",
            )
        # 3) Reconnect / resume redelivery via real Roots._send_saved_turn!
        with self.assertRaises(ScopeDenied):
            study.roots._send_saved_turn(mod_row, worker.turn, ["p23-mod-objs"], terminal=False)
        # 4) Fresh query returns empty (revoked item gone)
        mod_after_revoke = study.call(
            worker, "gx_task_context", {"objects": {"object_type": "stats.summary_table/1"}}, "p23-mod-objs-after-revoke",
        )
        self.assertEqual(mod_after_revoke["items"], [])

        # Restore read access, then RETRACT primary source -> ALL 3 replay/redelivery paths MUST also fail closed!
        study.roots._allow_refs(mod_row["root_key"], [t_shared.artifact_ref])
        now_ts = clock.now_iso()
        with store.transaction(conn):
            conn.execute(
                "INSERT INTO sources(source_id,namespace,status,kind,tier,title,version,"
                "blob_artifact_ref,blob_sha256,bytes,media_type,parser,parser_version,"
                "text_coverage,segments_count,retraction_status,sha256,origin,provenance_json,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("gxs_mod_retracted", rid, "RETRACTED", "article", "PRIMARY", "Retracted shared", t_shared.sha256,
                 t_shared.artifact_ref, t_shared.sha256, t_shared.bytes, "application/json",
                 "gx.offline.paragraphs.2", "2", "FULL_TEXT", 1, "RETRACTED",
                 t_shared.sha256, "BACKEND", "{}", now_ts, now_ts),
            )
        with self.assertRaises(ScopeDenied):
            study.roots._call(same_call_req)
        with self.assertRaises(ScopeDenied):
            study.call(
                worker,
                "gx_task_context",
                {"objects": {"object_type": "stats.summary_table/1"}, "operation_key": "op-mod-objs-1"},
                "p23-mod-objs-op-replay-retracted",
            )
        with self.assertRaises(ScopeDenied):
            study.roots._send_saved_turn(mod_row, worker.turn, ["p23-mod-objs"], terminal=False)

        # Module attempting to read unauthorized t_lead_only gets structured reason='artifact_not_authorized' + field='ref'
        req = {
            "threadId": worker.thread,
            "turnId": worker.turn,
            "callId": "p23-mod-unauth-read",
            "tool": "gx_read_artifact",
            "arguments": {"ref": t_lead_only.artifact_ref},
        }
        res = study.roots._callback(ReceivedMessage(1, {"method": "item/tool/call", "params": req}))
        self.assertFalse(res["success"])
        body = json.loads(res["contentItems"][0]["text"])
        self.assertEqual(body["reason"], "artifact_not_authorized")
        self.assertEqual(body["field"], "ref")
        diag = json.loads(
            conn.execute(
                "SELECT diagnostic_json FROM p0_response_tools WHERE call_id=? AND source LIKE 'GX%'",
                ("p23-mod-unauth-read",),
            ).fetchone()[0]
        )
        self.assertEqual(diag["reason"], "artifact_not_authorized")
        self.assertEqual(diag["field"], "ref")

    def test_send_saved_turn_does_not_misclassify_ordinary_json_read_and_checks_mixed_and_unrecorded_receipts(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            with ResearchStudy(tmp) as study:
                conn, rid = study.conn, study.run_id
                svc = ArtifactService(conn)
                # Publish ordinary JSON whose payload happens to look like an objects_page
                ordinary = svc.publish_bytes(
                    namespace=f"{rid}/docs",
                    rel_path="ordinary_looks_like_page.json",
                    kind="summary_note",
                    data=json.dumps({"context_view": "objects_page", "items": [{"n": 2}]}).encode("utf-8"),
                    media_type="application/json",
                    run_id=rid,
                    actor="lead",
                    origin="BACKEND",
                )
                typed_obj = svc.publish_canonical_json_object(
                    namespace=f"{rid}/tables",
                    rel_path="real_obj.json",
                    kind="summary_table",
                    object_type="stats.summary_table/1",
                    value={"rows": [{"k": "x", "v": 1}]},
                    semantic_key="table:real",
                    run_id=rid,
                    actor="lead",
                    origin="BACKEND",
                )
                lead_row = dict(conn.execute("SELECT * FROM p0_roots WHERE thread_id=?", (study.lead.thread,)).fetchone())
                dt = conn.execute(
                    "SELECT rc.*, dt.visible_refs_json FROM v6_decision_tasks dt "
                    "JOIN research_contexts rc ON rc.context_ref=dt.context_ref AND rc.run_id=dt.run_id "
                    "WHERE dt.run_id=? AND dt.task_id=?",
                    (rid, lead_row["task_id"]),
                ).fetchone()
                cur_seq = v62_sources.head_seq(conn, rid)
                new_ctx = f"{dt['context_ref']}_mixed"
                vis = sorted(set(json.loads(dt["visible_refs_json"])) | {ordinary.artifact_ref, typed_obj.artifact_ref})
                with store.transaction(conn):
                    conn.execute(
                        "INSERT INTO research_contexts(context_ref,run_id,version,previous_context_ref,"
                        "snapshot_json,sha256,event_cursor,created_by,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                        (new_ctx, rid, int(dt["version"]) + 90, dt["context_ref"],
                         dt["snapshot_json"], dt["sha256"], cur_seq, "test", dt["created_at"]),
                    )
                    conn.execute(
                        "UPDATE v6_decision_tasks SET context_ref=?, visible_refs_json=? WHERE run_id=? AND task_id=?",
                        (new_ctx, json.dumps(vis), rid, lead_row["task_id"]),
                    )
                study.roots._allow_refs(lead_row["root_key"], [ordinary.artifact_ref, typed_obj.artifact_ref])

                # 1) Read ordinary JSON via real gx_read_artifact + verify exact call_id replay
                read_call_id = "p23-ordinary-json-read"
                read_res = study.call(study.lead, "gx_read_artifact", {"ref": ordinary.artifact_ref}, read_call_id)
                self.assertEqual(read_res, {"context_view": "objects_page", "items": [{"n": 2}]})
                replay_read = study.roots._call({
                    "threadId": study.lead.thread,
                    "turnId": study.lead.turn,
                    "callId": read_call_id,
                    "tool": "gx_read_artifact",
                    "arguments": {"ref": ordinary.artifact_ref},
                })
                self.assertEqual(replay_read, read_res)

                # 2) Also perform a real gx_task_context(objects=...) discovery call in the same turn
                obj_call_id = "p23-real-obj-page"
                obj_res = study.call(
                    study.lead, "gx_task_context", {"objects": {"object_type": "stats.summary_table/1"}}, obj_call_id,
                )
                self.assertEqual([i["artifact_ref"] for i in obj_res["items"]], [typed_obj.artifact_ref])

                # Spy terminal delivery so _send_saved_turn can be verified cleanly
                delivered: list[tuple[str, str, str]] = []
                orig_delivery = study.roots.delivery

                class _SpyDelivery:
                    def __init__(self):
                        self._rows = {}

                    def deliver(self, thread_id, text, *, event_id):
                        import hashlib
                        turn_id = f"rec_turn_{len(delivered) + 1}"
                        delivered.append((thread_id, event_id, text))
                        self._rows[event_id] = {
                            "state": "acknowledged",
                            "run_id": rid,
                            "thread_id": thread_id,
                            "turn_id": turn_id,
                            "method": "turn/steer",
                            "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                        }
                        return {"turn_id": turn_id}

                    def _get(self, event_id):
                        return self._rows.get(event_id)

                study.roots.delivery = _SpyDelivery()
                try:
                    # 2a) Ordinary JSON receipt alone MUST deliver cleanly (never misclassified as objects_page!)
                    study.roots._send_saved_turn(lead_row, study.lead.turn, [read_call_id], terminal=False)
                    self.assertEqual(len(delivered), 1)

                    # 2b) Mixed receipts [ordinary JSON read, real objects_page] while authorized -> delivers cleanly
                    study.roots._send_saved_turn(lead_row, study.lead.turn, [read_call_id, obj_call_id], terminal=False)
                    self.assertEqual(len(delivered), 2)

                    # 2c) Revoke typed_obj -> mixed turn MUST fail closed while ordinary JSON read alone still delivers!
                    with store.transaction(conn):
                        conn.execute(
                            "DELETE FROM p0_root_artifact_reads WHERE root_key=? AND artifact_ref=?",
                            (lead_row["root_key"], typed_obj.artifact_ref),
                        )
                    with self.assertRaises(ScopeDenied):
                        study.roots._send_saved_turn(
                            lead_row, study.lead.turn, [read_call_id, obj_call_id], terminal=False,
                        )
                    self.assertEqual(len(delivered), 2)
                    study.roots._send_saved_turn(lead_row, study.lead.turn, [read_call_id], terminal=False)
                    self.assertEqual(len(delivered), 3)

                    # 2d) Missing p0_v6_native_calls audit row for an objects_page-shaped receipt fails closed conservatively!
                    unrecorded_call_id = "p23-unrecorded-obj-page"
                    with store.transaction(conn):
                        conn.execute(
                            "INSERT INTO p0_root_calls VALUES(?,?,?,?,?)",
                            (
                                study.lead.thread,
                                unrecorded_call_id,
                                study.lead.turn,
                                "d" * 64,
                                ids.canonical_json({"context_view": "objects_page", "items": [{"artifact_ref": typed_obj.artifact_ref}]}),
                            ),
                        )
                    with self.assertRaises(ScopeDenied):
                        study.roots._send_saved_turn(
                            lead_row, study.lead.turn, [unrecorded_call_id], terminal=False,
                        )
                    self.assertEqual(len(delivered), 3)
                finally:
                    study.roots.delivery = orig_delivery


class Phase23ADiagnosticsAndClaimRecoveryTests(unittest.TestCase):
    def test_structured_reasons_in_model_reply_and_redacted_ledger_while_unknown_stays_null(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            with ResearchStudy(tmp) as study:
                conn, rid = study.conn, study.run_id
                # 1) gx_read_source invalid param combo -> reason='invalid_parameter' in BOTH model reply & ledger!
                req = {
                    "threadId": study.lead.thread,
                    "turnId": study.lead.turn,
                    "callId": "p23-src-bad-combo",
                    "tool": "gx_read_source",
                    "arguments": {"source_ref": "gxa_missing", "segment_ids": ["s1"], "query": "foo"},
                }
                # Ensure source tool is in tool_names_json and dispatch via _callback
                raw_tools = json.loads(
                    conn.execute("SELECT tool_names_json FROM p0_roots WHERE thread_id=?", (study.lead.thread,)).fetchone()[0]
                )
                if "gx_read_source" not in raw_tools:
                    raw_tools.append("gx_read_source")
                    conn.execute("UPDATE p0_roots SET tool_names_json=? WHERE thread_id=?", (json.dumps(raw_tools), study.lead.thread))
                    conn.commit()
                res = study.roots._callback(ReceivedMessage(1, {"method": "item/tool/call", "params": req}))
                self.assertFalse(res["success"])
                body = json.loads(res["contentItems"][0]["text"])
                self.assertIn(body["reason"], ("source_not_visible", "source_not_registered", "source_tool_not_granted", "invalid_parameter"))
                diag = json.loads(
                    conn.execute(
                        "SELECT diagnostic_json FROM p0_response_tools WHERE call_id=? AND source LIKE 'GX%'",
                        ("p23-src-bad-combo",),
                    ).fetchone()[0]
                )
                self.assertEqual(diag["reason"], body["reason"])
                self.assertFalse(diag.get("unlisted_reason", False))

                # 1b) Direct v62_sources invalid combo & missing read receipt reasons
                with self.assertRaises(SchemaInvalid) as combo_err:
                    v62_sources._read(
                        conn,
                        {"source_id": "s_fake", "segments_count": 1},
                        {"segment_ids": ["p1"], "query": "x"},
                        {"scope": "run", "task_id": "t", "lease_id": "l", "thread_id": "th"},
                    )
                self.assertEqual(combo_err.exception.details.get("reason"), "invalid_parameter")
                self.assertEqual(combo_err.exception.details.get("field"), "segment_ids")

                # 1c) claim_feedback.require_references keeps unavailable ref rejected + reports presented_evidence_count
                lead_row = dict(conn.execute("SELECT * FROM p0_roots WHERE thread_id=?", (study.lead.thread,)).fetchone())
                with self.assertRaises(ScopeDenied) as cref_err:
                    claim_feedback.require_references(
                        conn, lead_row, "run", ["gxa_visible_1", "gxa_invisible_secret"], {"gxa_visible_1"},
                    )
                corr = cref_err.exception.claim_correction
                reply_payload = corr.reply("SCOPE_DENIED")
                self.assertEqual(reply_payload["reason"], "claim_references")
                self.assertEqual(reply_payload["references"], [{"index": 0, "status": "presented"}, {"index": 1, "status": "unavailable"}])
                self.assertEqual(reply_payload["presented_evidence_count"], 1)
                self.assertNotIn("gxa_invisible_secret", json.dumps(reply_payload))

                # 2) v62_catalog unavailable reference -> catalog_reference_unavailable in _REASONS (no unlisted_reason!)
                with self.assertRaises(ScopeDenied) as cat_err:
                    v62_catalog.query(
                        conn, rid,
                        v6_native.brief(dict(conn.execute("SELECT * FROM p0_roots WHERE thread_id=?", (study.lead.thread,)).fetchone())),
                        {"kind": "method", "reference": "nonexistent-cap@99"},
                    )
                self.assertEqual(cat_err.exception.details.get("reason"), "catalog_reference_unavailable")
                self.assertIn("catalog_reference_unavailable", response_attribution._REASONS)
                self.assertIn("invalid_watch_subject", response_attribution._REASONS)
                self.assertIn("watch_subject_ambiguous", response_attribution._REASONS)

                # 3) Truly unknown unclassified error stays reason=None in ledger (never fabricated!)
                obs = {"path": "v6_native", "code": "SCHEMA_INVALID", "details": {"reason": "never_registered_internal_xyz"}}
                diag_unknown = json.loads(response_attribution._diagnostic(obs, "SCHEMA_INVALID", {}, tool="gx_read_artifact"))
                self.assertIsNone(diag_unknown["reason"])
                self.assertTrue(diag_unknown.get("unlisted_reason"))

                # 4) Context-only fields (objects, include_operations) stay isolated to gx_task_context (never leak to gx_decide_revision)
                self.assertEqual(response_attribution.fold_public_field("objects", tool="gx_task_context"), "objects")
                self.assertEqual(
                    response_attribution.fold_public_field("include_operations", tool="gx_task_context"),
                    "include_operations",
                )
                self.assertIsNone(response_attribution.fold_public_field("objects", tool="gx_decide_revision"))
                self.assertIsNone(response_attribution.fold_public_field("draft_ref", tool="gx_decide_revision"))


if __name__ == "__main__":
    unittest.main()
