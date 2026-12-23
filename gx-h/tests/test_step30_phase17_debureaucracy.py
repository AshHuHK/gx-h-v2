"""Phase 17 (Step 30) De-Bureaucracy & Brain-Ergonomics tests + scientific red-line controls.

Covers Batch 1 + Batch 2 from GXStep30_Phase17_DeBureaucracy_Brainstorm_R01:
1. Catalog vs PI-quantity decoupling (read-only search never blocked by PI quantity writing,
   invalid PI quantity rolls back cleanly via savepoint while returning catalog rows, unauthorized
   scopes still get ScopeDenied, limit > 40 clamps cleanly, structured diagnostics).
2. Read ergonomics (empty json_pointer reads normally, missing pointer returns nearest parent index
   as SUMMARY without forging full-body receipt, JSON view budget raised to frozen 24 KB contract,
   browsed vs full-body offset guidance on derived transforms, proof_only_receipt readable outputs).
3. gx_task_context topic-refresh slimming (no full folded_prior_operations re-expansion on
   refresh_topics=True while preserving retractions/budget/read locators and full {} cold resume).
4. Delegation ergonomics (partial sub_budget inherits omitted worker_tasks while respecting explicit 0,
   no hardcoded 6/4 or 3/2 caps, delegatable capabilities reported on scope refusal, soft_tokens passive
   telemetry under modern harness_policy while legacy stays strict).
5. Scientific red-line positive & negative controls (_UncitedNumber allows declared cited object IDs
   & validated structural residue ranges while rejecting undeclared IDs & uncited measurements;
   endpoint_use_unspecified at formal closeout still blocks assistant-only/unread sources and lists
   unread_by_lead + compact delivered_candidates; response_attribution preserves registered reasons
   and flags unlisted_reason without leaking text).
"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from gx_core import budgets, contracts
from gx_core.artifacts import ArtifactService
from gx_core.domain import ids
from gx_core.errors import BudgetExceeded, HoldActive, SchemaInvalid, ScopeDenied
from gx_core.persistence import records, store
from gx_core.p0 import (
    claim_feedback,
    derived_handoff,
    evidence_delivery,
    harness_policy,
    meter_limits,
    pi_quantities,
    response_attribution,
    roots,
    v621_metrics,
    v623_endpoint_use,
    v62_catalog,
    v62_modules,
    v62_native,
    v6_native,
)


class Phase17DeBureaucracyTests(unittest.TestCase):
    def test_01_catalog_limit_clamp_and_structured_diagnostics(self):
        """Positive limit > 40 clamps cleanly; invalid pagination / kind carry structured reason & field."""
        with tempfile.TemporaryDirectory() as td:
            conn = store.open_store(Path(td) / "cat.db")
            try:
                inputs = {
                    "inputs": {
                        "harness_policy": harness_policy.VERSION,
                        "research_catalog": {
                            "policy": {"effort": "medium", "max_parallel": 2, "max_rounds": 4,
                                       "catalog_limit": 10, "catalog_bytes": 4096},
                            "modules": [{
                                "module_id": "m1", "version": "1", "purpose": "p", "output": "o",
                                "cost_class": "low", "focuses": ["f"], "plugin": None,
                                "provider_closure": [], "declaration_sha256": "a" * 64,
                            }],
                        },
                    }
                }
                conn.execute(
                    "INSERT INTO runs(run_id, project_ref, status, objective, inputs_json, created_at, updated_at) "
                    "VALUES('r1', 'p1', 'RUNNING', 'test', ?, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                    (json.dumps(inputs),),
                )
                brief = {"run_id": "r1", "scope": "run"}
                res = v62_catalog.query(conn, "r1", brief, {"kind": "module", "limit": 60})
                self.assertEqual(res["limit"], 40)
                self.assertEqual(res["limit_clamped_from"], 60)
                self.assertEqual(res["total"], 1)

                with self.assertRaises(SchemaInvalid) as bad_lim:
                    v62_catalog.query(conn, "r1", brief, {"kind": "module", "limit": 0})
                self.assertEqual(bad_lim.exception.details["reason"], "invalid_pagination")
                self.assertEqual(bad_lim.exception.details["field"], "limit")

                with self.assertRaises(SchemaInvalid) as bad_kind:
                    v62_catalog.query(conn, "r1", brief, {"kind": "bogus"})
                self.assertEqual(bad_kind.exception.details["reason"], "invalid_catalog_kind")
                self.assertEqual(bad_kind.exception.details["field"], "kind")

                diag = json.loads(response_attribution._diagnostic(
                    {"path": "v6_native", "code": "SCHEMA_INVALID", "details": bad_lim.exception.details},
                    "SCHEMA_INVALID", {"kind": "module", "limit": 0}, tool="gx_query_catalog",
                ))
                self.assertEqual(diag["reason"], "invalid_pagination")
                self.assertEqual(diag["field"], "limit")
            finally:
                conn.close()

    def test_02_catalog_decoupled_from_pi_quantities_savepoint_rollback(self):
        """Read-only catalog query leaves pending pi_quantity_scope untouched; invalid pi_quantities rolls back without blocking catalog."""
        from tests.test_step14_phase2 import METER_INGEST_CAP, ResearchStudy
        with tempfile.TemporaryDirectory() as td:
            f_in = Path(td) / "raw.csv"
            f_in.write_text("t,v\n1,2\n", encoding="utf-8")
            with ResearchStudy(
                Path(td) / "work",
                spec_updates={
                    "project": "p17-piq",
                    "research_effort": "medium",
                    "capabilities": [METER_INGEST_CAP],
                    "input_files": [{"path": str(f_in), "role": "raw_telemetry"}],
                    "intent_items": [{
                        "item_id": "sample_min",
                        "item_type": "quantitative_commitment",
                        "value": "Run at least 2-3 samples across 2 methods",
                    }],
                },
            ) as s:
                # 1) Plain read-only catalog query succeeds and does NOT auto-record [] into research.pi.quantities
                r1 = s.call(s.lead, v62_native.QUERY, {"kind": "all", "limit": 50}, "q-ro-1")
                self.assertIn("items", r1)
                self.assertEqual(r1.get("limit_clamped_from"), 50)
                self.assertEqual(pi_quantities.description(s.conn, s.run_id)["status"], "pending")

                # 2) Mixed catalog query + invalid range '2-3' rolls back pi_quantities write AND returns catalog rows!
                r2 = s.call(
                    s.lead,
                    v62_native.QUERY,
                    {
                        "kind": "all",
                        "limit": 10,
                        "pi_quantities": [{
                            "item_id": "sample_min",
                            "quote": "Run at least 2-3 samples across 2 methods",
                            "quantity_text": "2-3",
                            "minimum": 2,
                        }],
                    },
                    "q-bad-piq",
                )
                self.assertIn("items", r2)
                self.assertIn("pi_quantities_error", r2)
                self.assertTrue(r2["pi_quantities_error"]["rolled_back"])
                self.assertEqual(r2["pi_quantities_error"]["details"]["reason"], "invalid_pi_quantity")
                self.assertEqual(pi_quantities.description(s.conn, s.run_id)["status"], "pending")
                # Zero research.pi.quantities events committed!
                piq_rows = s.conn.execute(
                    "SELECT count(*) FROM events WHERE run_id=? AND kind=?",
                    (s.run_id, pi_quantities.EVENT),
                ).fetchone()[0]
                self.assertEqual(piq_rows, 0)

                # 2b) Repeating the same invalid query with a new call_id MUST NOT crash with KeyError('interpretation')!
                r2_repeat = s.call(
                    s.lead,
                    v62_native.QUERY,
                    {
                        "kind": "all",
                        "limit": 10,
                        "pi_quantities": [{
                            "item_id": "sample_min",
                            "quote": "Run at least 2-3 samples across 2 methods",
                            "quantity_text": "2-3",
                            "minimum": 2,
                        }],
                    },
                    "q-bad-piq-2",
                )
                self.assertIn("pi_quantities_error", r2_repeat)
                self.assertEqual(r2_repeat["pi_quantity_scope"]["status"], "pending")

                # 3) Valid single-number pi_quantities commits cleanly (no stale pi_quantities_error!)
                r3 = s.call(
                    s.lead,
                    v62_native.QUERY,
                    {
                        "kind": "all",
                        "limit": 10,
                        "pi_quantities": [{
                            "item_id": "sample_min",
                            "quote": "Run at least 2-3 samples across 2 methods",
                            "quantity_text": "2",
                            "minimum": 2,
                        }],
                    },
                    "q-good-piq",
                )
                self.assertNotIn("pi_quantities_error", r3)
                self.assertEqual(r3["pi_quantity_scope"]["status"], "recorded")
                self.assertEqual(len(r3["pi_quantity_scope"]["bindings"]), 1)

                # 4) Subsequent plain read-only query with same args MUST show live 'recorded' status (never stale 'pending')!
                r4 = s.call(s.lead, v62_native.QUERY, {"kind": "all", "limit": 10}, "q-ro-after-record")
                self.assertNotIn("pi_quantities_error", r4)
                self.assertEqual(r4["pi_quantity_scope"]["status"], "recorded")
                self.assertEqual(len(r4["pi_quantity_scope"]["bindings"]), 1)

                # 5) Exact same call_id replay preserves historical receipt verbatim
                r2_replay = s.call(
                    s.lead,
                    v62_native.QUERY,
                    {
                        "kind": "all",
                        "limit": 10,
                        "pi_quantities": [{
                            "item_id": "sample_min",
                            "quote": "Run at least 2-3 samples across 2 methods",
                            "quantity_text": "2-3",
                            "minimum": 2,
                        }],
                    },
                    "q-bad-piq",
                )
                self.assertIn("pi_quantities_error", r2_replay)

                # 6) Pre-validation invalid pi_quantities=[{}] carries rollback_scope='pi_quantities_only' cleanly
                r5 = s.call(
                    s.lead,
                    v62_native.QUERY,
                    {"kind": "all", "limit": 10, "working_plan": [], "pi_quantities": [{}]},
                    "q-preval-piq",
                )
                self.assertIn("pi_quantities_error", r5)
                self.assertEqual(r5["pi_quantities_error"].get("rollback_scope"), "pi_quantities_only")

    def test_03_json_read_view_empty_pointer_missing_fallback_and_24kb_budget(self):
        """Empty pointer reads normally; missing pointer returns nearest parent index (never full-body); 15 KB JSON fits in 1 projection."""
        doc = {
            "section_a": {"payload": "x" * 14000},
            "section_b": {"items": [{"k": 1}, {"k": 2}]},
        }
        sha = ids.sha256_of_obj(doc)
        # 1) 14 KB fragment fits under 24,000 B frozen ceiling (previously fell back to index at 8,192 B!)
        proj = evidence_delivery.build_json_read_view(
            doc, "gxa_1", sha, pointer="/section_a",
            budget=min(24000, contracts.response_limits()["max_response_bytes"]),
            fallback_missing=True,
        )
        self.assertEqual(proj["schema"], evidence_delivery.JSON_PROJECTION_SCHEMA)
        self.assertEqual(len(proj["value"]["payload"]), 14000)

        # 2) Missing segment with fallback_missing=True returns nearest visible parent index (SUMMARY)
        miss = evidence_delivery.build_json_read_view(
            doc, "gxa_1", sha, pointer="/section_b/nonexistent/deep",
            budget=24000, fallback_missing=True,
        )
        self.assertEqual(miss["schema"], evidence_delivery.JSON_INDEX_SCHEMA)
        self.assertEqual(miss["fallback_reason"], "pointer_not_found")
        self.assertEqual(miss["pointer"], "/section_b")
        self.assertEqual(miss["missing_segment"], "nonexistent")
        self.assertEqual([e["key"] for e in miss["entries"]], ["items"])

        # 3) RFC 6901 syntax errors (no leading slash, bad ~3 escape, leading-zero index) STILL raise SchemaInvalid
        for bad in ("section_a", "/section_a~3", "/section_b/items/01"):
            with self.assertRaises(SchemaInvalid):
                evidence_delivery.build_json_read_view(doc, "gxa_1", sha, pointer=bad, budget=24000, fallback_missing=True)

        # 4) Default strict mode (fallback_missing=False) still raises SchemaInvalid on missing segment
        with self.assertRaises(SchemaInvalid):
            evidence_delivery.build_json_read_view(doc, "gxa_1", sha, pointer="/missing", budget=8192)

        # 5) Exact final canonical envelope size check: long key + 23,486 B scalar exceeds 24,000 B -> MUST fall back to index!
        long_key = "a" * 256
        boundary_doc = {long_key: "x" * 23486}
        b_res = evidence_delivery.build_json_read_view(
            boundary_doc, "gxa_" + "0" * 20, "f" * 64, pointer="/" + long_key, budget=24000, fallback_missing=True,
        )
        self.assertEqual(b_res["schema"], evidence_delivery.JSON_INDEX_SCHEMA)
        self.assertEqual(b_res["fallback_reason"], "scalar_exceeds_budget")
        self.assertLessEqual(len(ids.canonical_json(b_res).encode("utf-8")), 24000)

        # 6) Pathological index envelopes (12 KB missing pointer & 24 KB single key) MUST STILL stay <= 24,000 B with no stuck cursor!
        huge_miss = evidence_delivery.build_json_read_view(
            {"k": 1}, "gxa_" + "0" * 20, "f" * 64, pointer="/" + "a" * 12000, budget=24000, fallback_missing=True,
        )
        self.assertEqual(huge_miss["schema"], evidence_delivery.JSON_INDEX_SCHEMA)
        self.assertLessEqual(len(ids.canonical_json(huge_miss).encode("utf-8")), 24000)

        huge_key_doc = {"k" * 24000: 1}
        huge_idx = evidence_delivery.build_json_read_view(
            huge_key_doc, "gxa_" + "0" * 20, "f" * 64, view="index", budget=24000, fallback_missing=True,
        )
        self.assertEqual(huge_idx["schema"], evidence_delivery.JSON_INDEX_SCHEMA)
        self.assertEqual(huge_idx["entries"], [])
        self.assertNotIn("next_offset", huge_idx)
        self.assertLessEqual(len(ids.canonical_json(huge_idx).encode("utf-8")), 24000)

    def test_04_derived_missing_full_body_offset_never_forged_by_pointer_reads(self):
        """Pointer/index reads never satisfy full-body coverage; missing_full_body_offset reports exact next_offset."""
        with tempfile.TemporaryDirectory() as td:
            conn = store.open_store(Path(td) / "dh.db")
            try:
                conn.execute(
                    "INSERT INTO runs(run_id, project_ref, status, objective, inputs_json, created_at, updated_at) "
                    "VALUES('r1', 'p1', 'RUNNING', 'test', '{}', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
                )
                svc = ArtifactService(conn)
                art = svc.publish_bytes(
                    namespace="r1", rel_path="derived.json", kind="derived_transform",
                    data=b'{"a":"' + b"x" * 20000 + b'"}', media_type="application/json",
                    run_id="r1", actor="test", origin="BACKEND",
                )
                # Pointer read alone -> covered=False, next_offset=0
                ptr_receipt = [{"delivery_kind": "SUMMARY", "range_spec": {"unit": "json_pointer", "pointer": "/a"}}]
                covered, nxt, total = derived_handoff.missing_full_body_offset(conn, art.artifact_ref, ptr_receipt)
                self.assertFalse(covered)
                self.assertEqual(nxt, 0)
                self.assertEqual(total, art.bytes)

                # Partial byte read [0, 10000) -> covered=False, next_offset=10000
                part_receipt = [{
                    "delivery_kind": "RAW_SPAN",
                    "range_spec": {"unit": "bytes", "start": 0, "end": 10000, "text_sha256": "abc"},
                }]
                covered2, nxt2, _ = derived_handoff.missing_full_body_offset(conn, art.artifact_ref, part_receipt)
                self.assertFalse(covered2)
                self.assertEqual(nxt2, 10000)

                # Full byte read [0, 10000) + [10000, total) -> covered=True, next_offset=None
                full_receipt = part_receipt + [{
                    "delivery_kind": "RAW_SPAN",
                    "range_spec": {"unit": "bytes", "start": 10000, "end": art.bytes, "text_sha256": "def"},
                }]
                covered3, nxt3, _ = derived_handoff.missing_full_body_offset(conn, art.artifact_ref, full_receipt)
                self.assertTrue(covered3)
                self.assertIsNone(nxt3)
            finally:
                conn.close()

    def test_05_partial_sub_budget_inherits_worker_tasks_and_respects_explicit_zero(self):
        """Partial sub_budget={'api_calls': 16} fills omitted worker_tasks; auto-budget drops 6/4 cap; explicit 0 stays 0."""
        from tests.test_step14_phase2 import METER_INGEST_CAP, ResearchStudy
        with tempfile.TemporaryDirectory() as td:
            f_in = Path(td) / "raw.csv"
            f_in.write_text("t,v\n1,2\n", encoding="utf-8")
            with ResearchStudy(
                Path(td) / "work",
                spec_updates={
                    "project": "p17-deleg",
                    "research_effort": "medium",
                    "capabilities": [METER_INGEST_CAP],
                    "input_files": [{"path": str(f_in), "role": "raw_telemetry"}],
                },
            ) as s:
                raw_ref = s.materials[0]
                # 1) Partial sub_budget omitting worker_tasks succeeds (Astro #6 fix!)
                mod1 = s.call(
                    s.lead,
                    v62_native.OPEN,
                    {
                        "question": "Check telemetry anomalies",
                        "expected_output": "Summary report",
                        "input_refs": [raw_ref],
                        "sub_budget": {"api_calls": 10},
                    },
                    "open-partial-1",
                )
                row1 = s.conn.execute(
                    "SELECT budget_json FROM v62_modules WHERE module_instance_id=?",
                    (mod1["module_instance_id"],),
                ).fetchone()
                b1 = json.loads(row1[0])
                self.assertEqual(b1["api_calls"], 10)
                self.assertGreaterEqual(b1["worker_tasks"], 1)

                # 2) Omitted sub_budget allocates proportionally (>6 when parent headroom allows, no 6/4 cap!)
                mod2 = s.call(
                    s.lead,
                    v62_native.OPEN,
                    {
                        "question": "Second independent analysis",
                        "expected_output": "Second report",
                        "input_refs": [raw_ref],
                    },
                    "open-auto-2",
                )
                row2 = s.conn.execute(
                    "SELECT budget_json FROM v62_modules WHERE module_instance_id=?",
                    (mod2["module_instance_id"],),
                ).fetchone()
                b2 = json.loads(row2[0])
                self.assertGreater(b2["api_calls"], 6)

                # 3) Explicit zero api_calls with omitted worker_tasks succeeds (worker_tasks=1, api_calls=0 untouched!)
                s.call(s.lead, v62_native.CANCEL, {"module_instance_id": mod2["module_instance_id"], "reason": "free slot", "operation_key": "cancel-2"}, "cancel-2")
                mod3 = s.call(
                    s.lead,
                    v62_native.OPEN,
                    {
                        "question": "Zero-turn handback test",
                        "expected_output": "Handback",
                        "input_refs": [raw_ref],
                        "sub_budget": {"api_calls": 0},
                    },
                    "open-zero-3",
                )
                b3 = json.loads(s.conn.execute(
                    "SELECT budget_json FROM v62_modules WHERE module_instance_id=?",
                    (mod3["module_instance_id"],),
                ).fetchone()[0])
                self.assertEqual(b3["api_calls"], 0)
                self.assertEqual(b3["worker_tasks"], 1)

                # 4) Unauthorized capability returns delegatable_capabilities in details (Bio #26 fix!)
                s.call(s.lead, v62_native.CANCEL, {"module_instance_id": mod1["module_instance_id"], "reason": "free slot", "operation_key": "cancel-1"}, "cancel-1")
                with self.assertRaises(ScopeDenied) as cap_err:
                    s.call(
                        s.lead,
                        v62_native.OPEN,
                        {
                            "question": "Try bogus capability",
                            "expected_output": "None",
                            "input_refs": [raw_ref],
                            "capabilities": ["nonexistent.cap@9"],
                        },
                        "open-bad-cap",
                    )
                self.assertEqual(cap_err.exception.details.get("reason"), "capability_exceeds_parent_grant")
                self.assertIn(METER_INGEST_CAP, cap_err.exception.details.get("delegatable_capabilities", []))

    def test_06_soft_tokens_passive_under_modern_harness_policy_strict_under_legacy(self):
        """soft_tokens becomes passive advisory under modern harness_policy while legacy & enforce_soft_tokens keep HoldActive."""
        from tests import test_p0_meter_recovery as fixtures
        f = fixtures.TurnMeterTests()
        f.setUp()
        try:
            f.db.execute(
                "UPDATE runs SET inputs_json=? WHERE run_id=?",
                (json.dumps({"inputs": {
                    "harness_policy": harness_policy.VERSION,
                    "p0_spec": {"metering": {"soft_tokens": 10}},
                }}), f.run),
            )
            budgets.spend(f.db, budget_ref=f.budget, subject_kind="fixture", subject_id="early", amounts={"tokens": 20}, actor="test")
            low = records.create_task(
                f.db, run_id=f.run, actor="test", kind="research_round", role="evidence_reviewer",
                task_input={"priority": "low"},
            )
            # Modern harness_policy -> passive advisory dict (NO HoldActive!)
            adv = meter_limits.check_soft(f.db, f.run, low)
            self.assertIsInstance(adv, dict)
            self.assertEqual(adv["reason"], "soft_budget_advisory")

            # Legacy run (without harness_policy) -> still enforces HoldActive
            f.db.execute(
                "UPDATE runs SET inputs_json=? WHERE run_id=?",
                (json.dumps({"inputs": {
                    "p0_spec": {"metering": {"soft_tokens": 10}},
                }}), f.run),
            )
            with self.assertRaises(HoldActive):
                meter_limits.check_soft(f.db, f.run, low)
        finally:
            f.doCleanups()

    def test_07_redline_claim_number_never_exempts_filenames_or_free_labels(self):
        """Strict red-line control: filenames & free-text labels MUST NEVER exempt uncited numbers in formal claims."""
        with tempfile.TemporaryDirectory() as td:
            conn = store.open_store(Path(td) / "metrics.db")
            try:
                conn.execute(
                    "INSERT INTO runs(run_id, project_ref, status, objective, inputs_json, created_at, updated_at) "
                    "VALUES('r1', 'p1', 'RUNNING', 'test', ?, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                    (json.dumps({"inputs": {"evidence_policy": "gx.evidence/6.2.4"}}),),
                )
                svc = ArtifactService(conn)
                cases = [
                    ("frequency_42.json", {}, "The measured frequency 42 Hz was stable."),
                    ("detected_37.json", {}, "We detected 37 events."),
                    ("was_13.json", {}, "The measured amplitude was 13."),
                    ("observed_12.json", {}, "We observed 12 events."),
                    ("other.json", {"label": "observed 12"}, "We observed 12 events."),
                    ("control.json", {}, "Uncited measurement was 3.2 ms."),
                    ("control2.json", {}, "Passed 149/164 candidates."),
                ]
                for fname, doc, stmt in cases:
                    art = svc.publish_bytes(
                        namespace="r1", rel_path=fname, kind="data",
                        data=json.dumps(doc).encode("utf-8"),
                        media_type="application/json", run_id="r1", actor="test", origin="BACKEND",
                    )
                    with self.assertRaises(v621_metrics._UncitedNumber, msg=f"Filename/label loophole on {fname}: {stmt}"):
                        v621_metrics.render_fields(
                            conn, "r1", [art.artifact_ref], {"statement": stmt},
                            structure_notes=True, qualitative_statement=False,
                        )
            finally:
                conn.close()

    def test_08_response_attribution_unlisted_reason_flag_zero_leak(self):
        """Registered reasons pass through; unknown private text masks to None + unlisted_reason=True with zero leak."""
        ok = json.loads(response_attribution._diagnostic(
            {"path": "v6_native", "code": "SCOPE_DENIED", "details": {"reason": "capability_exceeds_parent_grant", "field": "capabilities"}},
            "SCOPE_DENIED", {"capabilities": ["x@1"]}, tool="gx_open_module",
        ))
        self.assertEqual(ok["reason"], "capability_exceeds_parent_grant")
        self.assertNotIn("unlisted_reason", ok)

        raw = response_attribution._diagnostic(
            {"path": "v6_native", "code": "SCHEMA_INVALID", "details": {"reason": "secret_private_token_xyz"}},
            "SCHEMA_INVALID", {},
        )
        masked = json.loads(raw)
        self.assertIsNone(masked["reason"])
        self.assertTrue(masked["unlisted_reason"])
        self.assertNotIn("secret_private_token_xyz", raw)

    def test_09_topic_refresh_context_is_slim_while_empty_context_stays_full(self):
        """gx_task_context({refresh_topics: True}) omits heavy static brief dumps; gx_task_context({}) stays full."""
        from tests.test_arch_unify_batch1 import SnapshotPaginationTests
        helper = SnapshotPaginationTests()
        s = helper._setup_topic_study()
        try:
            full_ctx = s.call(s.lead, "gx_task_context", {}, "ctx-full")
            self.assertIn("materials", full_ctx)
            self.assertNotIn("context_view", full_ctx)

            slim_ctx = s.call(s.lead, "gx_task_context", {"refresh_topics": True}, "ctx-slim")
            self.assertEqual(slim_ctx.get("context_view"), "topic_page")
            self.assertIn("research_topic_findings", slim_ctx)
            self.assertIn("research_topic_page", slim_ctx)
            self.assertIn("current_budget", slim_ctx)
            self.assertIn("authorized_read_locators", slim_ctx)
            self.assertNotIn("materials", slim_ctx)
            self.assertNotIn("operations", slim_ctx)
            self.assertLess(len(json.dumps(slim_ctx)), len(json.dumps(full_ctx)))
        finally:
            s.tearDown()
            s.doCleanups()

    def test_10_redline_closeout_endpoint_use_unspecified_unread_and_delivered_candidates(self):
        """Formal closeout still blocks assistant-only/unread sources AND surfaces unread_by_lead + delivered_candidates."""
        from unittest.mock import patch
        from gx_core.p0 import v623_endpoints, v623_exposure
        with tempfile.TemporaryDirectory() as td:
            conn = store.open_store(Path(td) / "ep.db")
            try:
                task = {"task_id": "t1"}
                root = {"run_id": "r1", "lease_id": "l1", "thread_id": "th_lead"}
                inventory = (
                    {"gxa_unread": {"m_u1"}, "gxa_deliv": {"m_d1"}},
                    {"gxa_unread#k1": "m_u1", "gxa_deliv#k2": "m_d1"},
                )
                # Only gxa_deliv was delivered to this Lead; gxa_unread was NOT delivered to Lead!
                fake_deliveries = {
                    "m_d1": {"source_ref": "gxa_deliv", "event_id": 10},
                }
                fake_reg = {
                    "gxa_deliv": [{"metric_ref": "m_d1", "metric_id": "iptm_score"}],
                    "gxa_unread": [{"metric_ref": "m_u1", "metric_id": "rmsd_score"}],
                }
                decision = {
                    "rationale": "Closing run with two evidence sources.",
                    "evidence_refs": ["gxa_unread", "gxa_deliv"],
                    "metric_refs": [],
                    "ops": [{"op": "close_run", "reason": "Done"}],
                }
                with (
                    patch.object(v623_exposure, "received", return_value=fake_deliveries),
                    patch.object(v623_endpoints, "registered", side_effect=lambda c, r, src, **kw: fake_reg.get(src, [])),
                ):
                    with self.assertRaises(SchemaInvalid) as err:
                        v623_endpoint_use.verify(conn, task, root, "turn1", decision, inventory, closing=True)
                details = err.exception.details
                self.assertEqual(details["reason"], "endpoint_use_unspecified")
                self.assertEqual(details["unread_by_lead"], ["gxa_unread"])
                self.assertEqual(details["delivered_candidates"], {"gxa_deliv": ["gxa_deliv#iptm_score"]})

                # Verify real wire refusal projection forwards unread_by_lead + delivered_candidates (not filtered out!)
                conn.execute(
                    "INSERT INTO runs(run_id, project_ref, status, objective, inputs_json, created_at, updated_at) "
                    "VALUES('r1', 'p1', 'RUNNING', 'test', ?, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                    (json.dumps({"inputs": {"evidence_policy": "gx.evidence/6.2.4"}}),),
                )
                rt = object.__new__(roots.Roots)
                rt.conn = conn
                rt.run_id = "r1"
                status, wire = rt._project_refusal(v6_native.CLOSE, err.exception, "ERROR", {"path": "v6_native"})
                self.assertEqual(status, "SCHEMA_INVALID")
                self.assertEqual(wire.get("unread_by_lead"), ["gxa_unread"])
                self.assertEqual(wire.get("delivered_candidates"), {"gxa_deliv": ["gxa_deliv#iptm_score"]})
                # Also verify proof_only_receipt & capability_exceeds_parent_grant wire projections
                _, wire_rec = rt._project_refusal(
                    "gx_read_artifact",
                    ScopeDenied("proof only", details={"reason": "proof_only_receipt", "field": "ref", "read_with": "proof_only",
                                                       "summary_location": "brief.nodes[].verification", "readable_output_refs": ["gxa_out1"],
                                                       "internal_secret": "NEVER_FORWARD"}),
                    "ERROR", {"path": "roots"},
                )
                self.assertEqual(wire_rec.get("readable_output_refs"), ["gxa_out1"])
                self.assertNotIn("internal_secret", wire_rec)
                _, wire_cap = rt._project_refusal(
                    v62_native.OPEN,
                    ScopeDenied("bad cap", details={"reason": "capability_exceeds_parent_grant", "field": "capabilities",
                                                    "delegatable_capabilities": ["cap-a@1"], "internal_secret": "NEVER_FORWARD"}),
                    "ERROR", {"path": "v6_native"},
                )
                self.assertEqual(wire_cap.get("delegatable_capabilities"), ["cap-a@1"])
                self.assertNotIn("internal_secret", wire_cap)

                # Codex R02 #1: proof_only_receipt readable_output_refs MUST include ONLY top-level job outputs,
                # NEVER nested parent/upstream input refs inside outcome_json!
                from tests.test_step16_phase4_read import _seed_task_and_root
                _seed_task_and_root(conn, run_id="r1", task_id="t1", thread_id="th1")
                svc = ArtifactService(conn)
                up_art = svc.publish_bytes(namespace="r1", rel_path="parent.json", kind="data", data=b"{}",
                                           media_type="application/json", run_id="r1", actor="test", origin="BACKEND")
                out_art = svc.publish_bytes(namespace="r1", rel_path="out.json", kind="data", data=b"{}",
                                            media_type="application/json", run_id="r1", actor="test", origin="BACKEND")
                rec_art = svc.publish_bytes(namespace="r1", rel_path="rec.json", kind="sci_verification_receipt", data=b"{}",
                                            media_type="application/json", run_id="r1", actor="test", origin="BACKEND")
                conn.execute(
                    "INSERT INTO jobs(job_id, run_id, task_id, capability_id, capability_version, env_id, status, "
                    "idempotency_key, submit_intent_json, scheduler_kind, input_manifest_ref, resources_json, "
                    "preflight_json, side_effect_status, timeout_seconds, staging_ref, outcome_json, created_at) "
                    "VALUES('gxj_1', 'r1', 't1', 'cap', '1', 'env', 'SUCCEEDED', 'ik1', '{}', 'local', 'gxa_im', '{}', "
                    "'{}', 'NONE', 60, 'stg', ?, '2026-01-01T00:00:00Z')",
                    (json.dumps({"outputs": [{"artifact_ref": out_art.artifact_ref, "parent_ref": up_art.artifact_ref}]}),),
                )
                conn.execute(
                    "INSERT INTO p0_sci_verification_receipts(job_id, run_id, capability, receipt_artifact_ref, "
                    "receipt_sha256, overall_scientific_verdict, operator_version, summary_json, recorded_at) "
                    "VALUES('gxj_1', 'r1', 'cap@1', ?, ?, 'UNASSESSED', 'v1', '{}', '2026-01-01T00:00:00Z')",
                    (rec_art.artifact_ref, rec_art.sha256),
                )
                conn.execute("INSERT INTO p0_root_artifact_reads(root_key, artifact_ref) VALUES('rk_th1', ?)", (up_art.artifact_ref,))
                conn.execute("INSERT INTO p0_root_artifact_reads(root_key, artifact_ref) VALUES('rk_th1', ?)", (out_art.artifact_ref,))
                with self.assertRaises(ScopeDenied) as rec_err:
                    rt._artifact_access({"root_key": "rk_th1", "task_id": "t1"}, rec_art.artifact_ref)
                self.assertEqual(rec_err.exception.details.get("reason"), "proof_only_receipt")
                self.assertEqual(rec_err.exception.details.get("readable_output_refs"), [out_art.artifact_ref])
                self.assertNotIn(up_art.artifact_ref, rec_err.exception.details.get("readable_output_refs", []))
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
