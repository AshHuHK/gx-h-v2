"""Phase 14 Batch 1a (2A-2C) tests: read de-blinding, proactive child verify, privacy-safe auth, slim handoff."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from gx_core.artifacts import ArtifactService
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.p0 import response_attribution, v6_native
from gx_core.p0.roots import Roots, WORKER_TOOLS
from gx_core.persistence import store


class Phase14Batch1aTests(unittest.TestCase):
    def test_non_json_read_surfaces_stable_reason_without_raw_exception(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        conn = self.enterContext(closing(store.open_store(work / "gx.db")))
        assets = ArtifactService(conn)
        ref = assets.publish_bytes(
            namespace="reads", rel_path="receptor.pdb", kind="structure",
            data=b"ATOM      1  N   ALA A   1      10.000  20.000  30.000\n",
            media_type="chemical/x-pdb",
        ).artifact_ref
        with self.assertRaises(SchemaInvalid) as cm:
            assets.read_json(ref)
        self.assertIn("is not JSON", str(cm.exception))
        self.assertNotIn("Expecting value", str(cm.exception))
        self.assertEqual(cm.exception.details.get("reason"), "artifact_not_json")
        self.assertEqual(cm.exception.details.get("read_with"), "gx_read_artifact")

        # Deep nesting maps to the exact same stable classification
        depth = sys.getrecursionlimit() + 50
        deep_ref = assets.publish_bytes(
            namespace="reads", rel_path="deep.json", kind="json_report",
            data=("[" * depth + "]" * depth).encode("utf-8"),
            media_type="application/json",
        ).artifact_ref
        with self.assertRaises(SchemaInvalid) as cm_deep:
            assets.read_json(deep_ref)
        self.assertEqual(cm_deep.exception.details.get("reason"), "artifact_not_json")

    def test_fold_public_field_and_diagnostic_preserve_view_json_pointer_sub_budget_and_reason(self):
        for fname in ("view", "json_pointer", "sub_budget"):
            self.assertEqual(response_attribution.fold_public_field(fname), fname)
        diag_raw = response_attribution._diagnostic(
            {
                "path": "native_child",
                "code": "SCHEMA_INVALID",
                "details": {"field": "view", "reason": "artifact_not_json"},
            },
            "SCHEMA_INVALID",
            {"ref": "gxa_012345678901234567", "view": "index"},
            tool="gx_read_artifact",
        )
        diag = json.loads(diag_raw)
        self.assertEqual(diag["reason"], "artifact_not_json")
        self.assertEqual(diag["field"], "view")

    def test_tool_specs_document_root_only_compact_and_json_only_views(self):
        specs = v6_native.tool_specs(
            WORKER_TOOLS,
            {"evidence_policy": "gx.evidence/6.2.4", "read_view_version": "2", "scope": "run"},
        )
        read_spec = next(s for s in specs if s["name"] == "gx_read_artifact")
        desc = read_spec["description"]
        self.assertIn("subagents omit endpoint_view", desc)
        self.assertIn("JSON: view='index'", desc)
        self.assertIn("UTF-8 text/CSV/XML/CIF:", desc)
        self.assertIn("omit them and use offset=0 for raw byte paging", desc)

    def test_project_refusal_hides_private_branch_internal_reason_and_exposes_safe_hints(self):
        roots = object.__new__(Roots)
        roots.mode = mock.Mock(decision_tools=frozenset())
        status, proj = roots._project_refusal(
            "gx_read_artifact",
            ScopeDenied(
                "this artifact is not authorized for this task",
                details={
                    "field": "ref",
                    "reason": "artifact_not_authorized",
                    "internal_reason": "private_branch_isolated",
                    "available_refs": ["gxa_ok_1", "gxa_ok_2"],
                },
            ),
            "ERROR",
            {"path": "roots"},
        )
        self.assertEqual(status, "SCOPE_DENIED")
        self.assertEqual(proj["reason"], "artifact_not_authorized")
        self.assertEqual(proj["available_refs"], ["gxa_ok_1", "gxa_ok_2"])
        self.assertNotIn("internal_reason", proj)
        self.assertNotIn("private_branch", json.dumps(proj))

        status2, proj2 = roots._project_refusal(
            "gx_read_artifact",
            SchemaInvalid(
                "This artifact cannot be read as JSON",
                details={
                    "field": "view",
                    "reason": "artifact_not_json",
                    "media_type": "chemical/x-pdb",
                    "read_with": "gx_read_artifact",
                    "read_views": ["raw"],
                },
            ),
            "ERROR",
            {"path": "native_child"},
        )
        self.assertEqual(status2, "SCHEMA_INVALID")
        self.assertEqual(proj2["reason"], "artifact_not_json")
        self.assertEqual(proj2["media_type"], "chemical/x-pdb")
        self.assertEqual(proj2["read_views"], ["raw"])

    def test_schedule_child_verify_coalesces_by_pool_and_child_without_cross_pool_collision(self):
        roots = object.__new__(Roots)
        roots._pending_child_reads = {}
        roots._verify_seen = set()
        roots._allow_callback_pause = False
        roots.clients = {}
        roots.client = None
        roots.pool_for_thread = lambda tid: None

        roots._schedule_child_verify("child-1", None, "pool-a")
        roots._schedule_child_verify("child-1", "turn-a1", "pool-a")
        roots._schedule_child_verify("child-1", "turn-b1", "pool-b")
        self.assertEqual(roots._pending_child_reads[("pool-a", "child-1")], ("turn-a1", "pool-a"))
        self.assertEqual(roots._pending_child_reads[("pool-b", "child-1")], ("turn-b1", "pool-b"))
        # Calling again with None preserves concrete turn
        roots._schedule_child_verify("child-1", None, "pool-a")
        self.assertEqual(roots._pending_child_reads[("pool-a", "child-1")], ("turn-a1", "pool-a"))

    def test_proactive_turn_started_before_spawn_schedules_child_verify(self):
        from gx_core.p0.root_delivery import RootDelivery

        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        conn = self.enterContext(closing(store.open_store(work / "gx.db")))
        from gx_core.p0 import schema as p0_schema
        p0_schema.install(conn)
        scheduled = []
        fake_roots = mock.Mock()
        fake_roots.conn = conn
        fake_roots.run_id = "gxr_test"
        fake_roots._binding.return_value = None
        fake_roots._ordinary_forks = set()
        fake_roots._schedule_child_verify.side_effect = lambda cid, turn, pid: scheduled.append((cid, turn, pid))
        fake_roots.pool_for_thread.return_value = "oauth"
        delivery = RootDelivery(fake_roots)
        delivery.observe_descendant("turn/started", {"threadId": "child-early", "turn": {"id": "t-1"}})
        self.assertEqual(scheduled, [("child-early", "t-1", "oauth")])


if __name__ == "__main__":
    unittest.main()
