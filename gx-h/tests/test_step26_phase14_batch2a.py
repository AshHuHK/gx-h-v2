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

    def test_derived_handoff_partial_raw_span_cannot_substitute_full_body(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        conn = self.enterContext(closing(store.open_store(work / "gx.db")))
        ref = ArtifactService(conn).publish_bytes(
            namespace="reads", rel_path="xform.json", kind="derived_transform",
            data=b"x" * 1000, media_type="application/json",
        ).artifact_ref
        # Partial RAW_SPAN [0, 500) does NOT cover 1000 bytes
        self.assertFalse(derived_handoff._covers_full_body(conn, ref, [
            {"delivery_kind": "RAW_SPAN", "range_spec": {"unit": "bytes", "start": 0, "end": 500}},
        ]))
        # Contiguous RAW_SPANs [0, 500) + [500, 1000) DO cover full 1000 bytes
        self.assertTrue(derived_handoff._covers_full_body(conn, ref, [
            {"delivery_kind": "RAW_SPAN", "range_spec": {"unit": "bytes", "start": 0, "end": 500}},
            {"delivery_kind": "RAW_SPAN", "range_spec": {"unit": "bytes", "start": 500, "end": 1000}},
        ]))
        # Gapped RAW_SPANs [0, 400) + [500, 1000) do NOT cover full body
        self.assertFalse(derived_handoff._covers_full_body(conn, ref, [
            {"delivery_kind": "RAW_SPAN", "range_spec": {"unit": "bytes", "start": 0, "end": 400}},
            {"delivery_kind": "RAW_SPAN", "range_spec": {"unit": "bytes", "start": 500, "end": 1000}},
        ]))
        # DOCUMENT covers full body directly
        self.assertTrue(derived_handoff._covers_full_body(conn, ref, [
            {"delivery_kind": "DOCUMENT", "range_spec": {}},
        ]))


if __name__ == "__main__":
    unittest.main()
