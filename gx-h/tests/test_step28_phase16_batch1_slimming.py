"""Phase 16 Batch 1 tests: lazy refusal-only declared_fields, _FIELD removal, and verify-catalog GPU scope visibility."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from gx_core.errors import SchemaInvalid
from gx_core.persistence import store
from gx_core.p0 import response_attribution, roots, v6_native
from gx_core.plugins import catalog_invariants


class Phase16Batch1SlimmingTests(unittest.TestCase):
    def test_01_unknown_plugin_tool_never_echoes_cross_tool_decision_paths(self):
        """Without host declared_fields, a plugin tool cannot echo ops[N].parameters or other tools' fields."""
        self.assertIsNone(response_attribution.fold_public_field("ops[12345].parameters", tool="gx_plugin_probe"))
        self.assertIsNone(response_attribution.fold_public_field("reconsider_when[7].subject_ref", tool="gx_plugin_probe"))
        self.assertIsNone(response_attribution.fold_public_field("SECRET-VALUE", tool="gx_plugin_probe"))
        # Decision tool and tool=None preserve legitimate decision field folding
        self.assertEqual(
            response_attribution.fold_public_field("ops[0].parameters.temperature", tool="gx_decide_revision"),
            "ops[0].parameters",
        )
        self.assertEqual(
            response_attribution.fold_public_field("ops[0].parameters.temperature", allowed_subkeys=["temperature"]),
            "ops[0].parameters.temperature",
        )
        self.assertEqual(response_attribution.fold_public_field("json_pointer"), "json_pointer")

    def test_02_declared_fields_lazy_on_refusal_only_zero_calls_on_success(self):
        """Successful callbacks never call _declared_fields_for/_tools_for; failed callbacks attach host declared_fields."""
        with tempfile.TemporaryDirectory() as td:
            conn = store.open_store(Path(td) / "lazy.db")
            try:
                conn.execute(
                    "INSERT INTO runs(run_id, project_ref, status, objective, inputs_json, created_at, updated_at) "
                    "VALUES('r1', 'p1', 'RUNNING', 'test', '{}', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
                )
                rt = object.__new__(roots.Roots)
                rt.conn = conn
                rt.run_id = "r1"
                rt.terminal_products = None
                rt.worker_prepare = None
                rt.main_call = None
                rt._extension_tools = frozenset()
                rt._plugin_tools = frozenset()
                rt.main_tools = []
                rt.worker_tools = [{
                    "name": "gx_probe_lazy",
                    "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}},
                }]
                rt.active_turns = {"th1": "turn1"}
                rt.delivery = SimpleNamespace(attribution=response_attribution.Attribution(conn, "r1"))
                rt.delivery.attribution.turns[("th1", "turn1")] = response_attribution._Turn(ordinal=1, seen_calls={"c_ok", "c_err"})
                bound_row = {
                    "thread_id": "th1", "task_id": "t1", "lease_id": "l1",
                    "role": "planner", "root_key": "rk1", "pool_id": "oauth",
                    "effective_profile_json": "{}", "tool_names_json": json.dumps(["gx_probe_lazy"]),
                    "brief": v6_native.PREFIX + json.dumps({"scope": "run"}),
                }
                rt._binding = lambda tid: bound_row if tid == "th1" else None
                rt._pool_for_row = lambda row: "oauth"
                calls = [0]
                orig_tools_for = rt._tools_for

                def counting_tools_for(row):
                    calls[0] += 1
                    return orig_tools_for(row)

                rt._tools_for = counting_tools_for

                def handler(_rt, p):
                    if p["callId"] == "c_err":
                        raise SchemaInvalid("fail", details={"field": "secret-val", "allowed_keys": ["secret-val"]})
                    return {"ok": True}

                rt.mode = SimpleNamespace(
                    decision_root=lambda row: False,
                    decision_tools=frozenset(),
                    callback=lambda c, rid, t: handler if t == "gx_probe_lazy" else None,
                )

                # 1) Successful callback: _tools_for MUST NOT be called (0 extra queries!)
                rt._callback(SimpleNamespace(message={
                    "method": "item/tool/call",
                    "params": {"threadId": "th1", "turnId": "turn1", "callId": "c_ok",
                               "tool": "gx_probe_lazy", "arguments": {"query": "ok"}},
                }))
                self.assertEqual(calls[0], 0)

                # 2) Refused callback: _tools_for called lazily ONCE; host declared_fields blocks untrusted leak
                rt._callback(SimpleNamespace(message={
                    "method": "item/tool/call",
                    "params": {"threadId": "th1", "turnId": "turn1", "callId": "c_err",
                               "tool": "gx_probe_lazy", "arguments": {"query": "secret-val"}},
                }))
                self.assertEqual(calls[0], 1)
                row = conn.execute(
                    "SELECT diagnostic_json FROM p0_response_tools WHERE run_id='r1' AND call_id='c_err'"
                ).fetchone()
                self.assertNotIn("secret-val", row[0])
                diag = json.loads(row[0])
                self.assertIsNone(diag["field"])
                self.assertEqual(diag["rejected_shape"], {"fields": [["query", "str", 2]], "unknown_keys": 0})
            finally:
                conn.close()

    def test_03_verify_catalog_reports_zero_unlisted_gpu_scopes(self):
        """Release catalog reports gpu_scope_unlisted=[] when all active GPU capabilities align with limits.json."""
        report = catalog_invariants.release_catalog_report()
        self.assertTrue(report["ok"], report["problems"])
        self.assertEqual(report["checked"]["gpu_scope_unlisted"], [])


if __name__ == "__main__":
    unittest.main()
