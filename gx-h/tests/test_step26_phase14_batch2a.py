"""Phase 14 Batch 2a (3A) tests: delegate prompt cleanup, caller budget shortfall, full-body derived_handoff."""
from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from gx_core.artifacts import ArtifactService
from gx_core.errors import BudgetExceeded
from gx_core.p0 import derived_handoff, response_attribution, v6_native, v62_native
from gx_core.p0.roots import Roots
from gx_core.persistence import store


class Phase14Batch2aTests(unittest.TestCase):
    def test_open_tool_with_seat_removes_contradictory_explicit_budget_prompt(self):
        base = {
            "name": v62_native.OPEN,
            "inputSchema": {
                "type": "object",
                "properties": {
                    "sub_budget": {"type": "object", "description": "Optional budget."},
                },
            },
        }
        updated = v6_native._open_tool_with_seat(base)
        desc = updated["inputSchema"]["properties"]["sub_budget"]["description"]
        self.assertNotIn("Set explicit api_calls and worker_tasks", desc)
        self.assertIn("omit sub_budget to auto-allocate", desc)
        self.assertIn("seat_category", updated["inputSchema"]["properties"])
        self.assertIn("budget_estimates", updated["inputSchema"]["properties"])

    def test_project_refusal_forwards_open_module_budget_shortfall_and_attribution_classifies_reason(self):
        roots = object.__new__(Roots)
        roots.mode = mock.Mock(decision_tools=frozenset())
        exc = BudgetExceeded(
            "Run Lead must retain closeout headroom",
            details={
                "field": "sub_budget",
                "reason": "insufficient_delegation_budget",
                "shortfall_kind": "closeout_reserve",
                "reserved_for_lead_closeout": {"api_calls": 1, "worker_tasks": 1},
                "shortfalls": [{"key": "worker_tasks", "requested": 4, "available": 4, "usable_for_child": 3}],
            },
        )
        status, proj = roots._project_refusal(v62_native.OPEN, exc, "ERROR", {"path": "v6_native"})
        self.assertEqual(status, "BUDGET_EXCEEDED")
        self.assertEqual(proj["reason"], "insufficient_delegation_budget")
        self.assertEqual(proj["shortfall_kind"], "closeout_reserve")
        self.assertEqual(proj["shortfalls"][0]["usable_for_child"], 3)

        diag = json.loads(response_attribution._diagnostic(
            {"path": "v6_native", "code": "BUDGET_EXCEEDED", "details": exc.details},
            "BUDGET_EXCEEDED",
            {"sub_budget": {"api_calls": 2, "worker_tasks": 4}},
            tool=v62_native.OPEN,
        ))
        self.assertEqual(diag["reason"], "insufficient_delegation_budget")
        self.assertEqual(diag["field"], "sub_budget")

        slot_exc = BudgetExceeded(
            "Parallel slot ceiling reached",
            details={
                "reason": "insufficient_delegation_parallel_slots",
                "open_modules": 2,
                "max_parallel": 2,
                "suggested_actions": ["Wait for an open module to finish."],
            },
        )
        slot_status, slot_proj = roots._project_refusal(v62_native.OPEN, slot_exc, "ERROR", {"path": "v6_native"})
        self.assertEqual(slot_status, "BUDGET_EXCEEDED")
        self.assertEqual(slot_proj["reason"], "insufficient_delegation_parallel_slots")
        self.assertEqual(slot_proj["open_modules"], 2)
        self.assertEqual(slot_proj["max_parallel"], 2)
        slot_diag = json.loads(response_attribution._diagnostic(
            {"path": "v6_native", "code": "BUDGET_EXCEEDED", "details": slot_exc.details},
            "BUDGET_EXCEEDED",
            {"module_id": "ad_hoc"},
            tool=v62_native.OPEN,
        ))
        self.assertEqual(slot_diag["reason"], "insufficient_delegation_parallel_slots")

    def test_derived_handoff_partial_raw_span_and_metadata_only_cannot_substitute_full_body(self):
        from gx_core.errors import ScopeDenied
        from gx_core.p0 import evidence_delivery, schema as p0_schema
        from gx_core.persistence import records

        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        conn = self.enterContext(closing(store.open_store(work / "gx.db")))
        p0_schema.install(conn)
        run_id = records.create_run(conn, objective="Handoff check", project_ref="handoff", actor="test")
        art_svc = ArtifactService(conn)
        ref = art_svc.publish_bytes(
            namespace="reads", rel_path="xform.json", kind="derived_transform",
            run_id=run_id, data=b"x" * 1000, media_type="application/json",
        ).artifact_ref
        # Partial RAW_SPAN [0, 500) does NOT cover 1000 bytes
        self.assertFalse(derived_handoff._covers_full_body(conn, ref, [
            {"delivery_kind": "RAW_SPAN", "range_spec": {"unit": "bytes", "start": 0, "end": 500, "text_sha256": "a" * 64}},
        ]))
        # Contiguous RAW_SPANs [0, 500) + [500, 1000) with text_sha256 DO cover full 1000 bytes
        self.assertTrue(derived_handoff._covers_full_body(conn, ref, [
            {"delivery_kind": "RAW_SPAN", "range_spec": {"unit": "bytes", "start": 0, "end": 500, "text_sha256": "a" * 64}},
            {"delivery_kind": "RAW_SPAN", "range_spec": {"unit": "bytes", "start": 500, "end": 1000, "text_sha256": "b" * 64}},
        ]))
        # Gapped RAW_SPANs [0, 400) + [500, 1000) do NOT cover full body
        self.assertFalse(derived_handoff._covers_full_body(conn, ref, [
            {"delivery_kind": "RAW_SPAN", "range_spec": {"unit": "bytes", "start": 0, "end": 400, "text_sha256": "a" * 64}},
            {"delivery_kind": "RAW_SPAN", "range_spec": {"unit": "bytes", "start": 500, "end": 1000, "text_sha256": "b" * 64}},
        ]))
        # Complete JSON DOCUMENT covers full body directly; endpoint / metadata-only DOCUMENT MUST NOT!
        self.assertTrue(derived_handoff._covers_full_body(conn, ref, [
            {"delivery_kind": "DOCUMENT", "parser_version": "gx.artifact.json/1", "range_spec": {"unit": "json"}},
        ]))
        self.assertFalse(derived_handoff._covers_full_body(conn, ref, [
            {"delivery_kind": "DOCUMENT", "parser_version": "gx.artifact.text/1", "range_spec": {"unit": "bytes"}},
        ]))
        self.assertFalse(derived_handoff._covers_full_body(conn, ref, [
            {"delivery_kind": "DOCUMENT", "parser_version": "gx.v623.endpoint_compact/1", "range_spec": {"unit": "endpoint"}},
        ]))

        # Codex R02 #3 end-to-end real ArtifactService.get -> evidence_delivery.confirm_read -> immediate_refs:
        from tests.test_wave2_brain_autonomy import _open_wave25_study

        study = _open_wave25_study(self)
        sconn, srun = study.conn, study.run_id
        lead = study.lead
        sart = ArtifactService(sconn)
        bin_rec = sart.publish_bytes(
            namespace="reads", rel_path="blob.bin", kind="derived_transform",
            run_id=srun, data=b"\x00\x01\x02\x03" * 200, media_type="application/octet-stream",
        )
        txt_rec = sart.publish_bytes(
            namespace="reads", rel_path="table.csv", kind="derived_transform",
            run_id=srun, data=b"a,b\n1,2\n", media_type="text/csv",
        )
        json_rec = sart.publish_bytes(
            namespace="reads", rel_path="summary.json", kind="derived_transform",
            run_id=srun, data=b'{"ok":true}\n', media_type="application/json",
        )
        identity = {
            "run_id": srun, "task_id": lead.task_id, "lease_id": lead.lease_id,
            "thread_id": lead.thread, "turn_id": lead.turn,
        }
        pool_id = evidence_delivery.receipt_pool(sconn, srun, lead.thread)
        # 1) Binary application/octet-stream returns metadata-only (content=None, returned_bytes=0) ->
        #    confirm_read records DOCUMENT/unit=bytes, yet immediate_refs MUST REFUSE!
        bin_page = sart.get(bin_rec.artifact_ref, offset=0)
        self.assertIsNone(bin_page["content"])
        self.assertEqual(bin_page["metadata"]["returned_bytes"], 0)
        bin_fact = {
            "thread_id": lead.thread, "parent_thread_id": lead.thread, "turn_id": lead.turn,
            "call_id": "call_bin", "task_id": lead.task_id, "pool_id": pool_id,
            "artifact_ref": bin_rec.artifact_ref, "tool": "gx_read_artifact",
        }
        with store.transaction(sconn):
            evidence_delivery.confirm_read(
                sconn, srun, "k_bin", bin_fact, bin_page, {"ref": bin_rec.artifact_ref, "offset": 0},
            )
        bin_receipts = evidence_delivery.receipt_metadata(
            sconn, srun, 10**9, lead.thread, bin_rec.artifact_ref, kinds=("DOCUMENT", "RAW_SPAN"), pool_id=pool_id
        )
        self.assertEqual(len(bin_receipts), 1)
        self.assertEqual(bin_receipts[0]["delivery_kind"], "DOCUMENT")
        self.assertEqual(bin_receipts[0]["range_spec"]["unit"], "bytes")
        with mock.patch.object(derived_handoff, "owned_transform", return_value=(bin_rec.sha256,)):
            with self.assertRaises(ScopeDenied) as ctx:
                derived_handoff.immediate_refs(sconn, identity, (bin_rec.artifact_ref,))
            self.assertEqual(ctx.exception.details.get("reason"), "derived_delivery_required")

        # 2) Real full text read -> confirm_read (RAW_SPAN with text_sha256) -> immediate_refs PASSES!
        txt_page = sart.get(txt_rec.artifact_ref, offset=0)
        self.assertEqual(txt_page["content"], "a,b\n1,2\n")
        txt_fact = {
            "thread_id": lead.thread, "parent_thread_id": lead.thread, "turn_id": lead.turn,
            "call_id": "call_txt", "task_id": lead.task_id, "pool_id": pool_id,
            "artifact_ref": txt_rec.artifact_ref, "tool": "gx_read_artifact",
        }
        with store.transaction(sconn):
            evidence_delivery.confirm_read(
                sconn, srun, "k_txt", txt_fact, txt_page, {"ref": txt_rec.artifact_ref, "offset": 0},
            )
        with mock.patch.object(derived_handoff, "owned_transform", return_value=(txt_rec.sha256,)):
            self.assertEqual(
                derived_handoff.immediate_refs(sconn, identity, (txt_rec.artifact_ref,)),
                (txt_rec.artifact_ref,),
            )

        # 3) Real full JSON document read -> confirm_read (DOCUMENT / gx.artifact.json/1) -> immediate_refs PASSES!
        json_doc = sart.read_json(json_rec.artifact_ref)
        json_fact = {
            "thread_id": lead.thread, "parent_thread_id": lead.thread, "turn_id": lead.turn,
            "call_id": "call_json", "task_id": lead.task_id, "pool_id": pool_id,
            "artifact_ref": json_rec.artifact_ref, "tool": "gx_read_artifact",
        }
        with store.transaction(sconn):
            evidence_delivery.confirm_read(
                sconn, srun, "k_json", json_fact, json_doc, {"ref": json_rec.artifact_ref},
            )
        with mock.patch.object(derived_handoff, "owned_transform", return_value=(json_rec.sha256,)):
            self.assertEqual(
                derived_handoff.immediate_refs(sconn, identity, (json_rec.artifact_ref,)),
                (json_rec.artifact_ref,),
            )


if __name__ == "__main__":
    unittest.main()
