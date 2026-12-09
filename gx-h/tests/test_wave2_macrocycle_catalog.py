"""Wave 2 macrocycle plugin catalog discovery, bilingual search, and selection tests."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from gx_core.p0 import capability_views as views, catalog_index, pi_method_scope, research
from gx_core.persistence import store


NEW_METHODS = {
    "rfd4-macrocycle-design@1": "org.gx.model-rfd4@1.2.0",
    "rfpeptides-macrocycle-design@1": "org.gx.macrocycle-rfpeptides@1.0.0",
    "mpnn-sequence-design@2": "org.gx.seq-mpnn@1.1.0",
    "rosetta-macrocycle-bridge@1": "org.gx.macrocycle-rosetta-bridge@1.0.0",
    "protenix-macrocycle-cofold-eval@1": "org.gx.model-protenix@1.1.0",
    "af3-macrocycle-cofold-eval@1": "org.gx.model-af3@1.1.0",
}


class Wave2MacrocycleCatalogTests(unittest.TestCase):
    def test_all_six_wave2_methods_loaded_with_zero_unavailable(self):
        snap = catalog_index._snapshot()
        self.assertEqual(snap.unavailable, (), f"Unavailable installed methods: {snap.unavailable}")
        by_cap = {m["capability_version"]: m for m in snap.methods}
        for cap, provider in NEW_METHODS.items():
            self.assertIn(cap, by_cap)
            self.assertEqual(by_cap[cap]["provider"], provider)
            self.assertIn("macrocycle_design", by_cap[cap]["collections"])

    def test_default_chinese_goal_discovers_and_enables_all_six_methods(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        goal_text = (
            "請針對工業聚酯降解酶 IsPETase（PDB 6EQE）開展固相固定化表面環肽錨定支架設計："
            "涵蓋 RFD4 與 RFpeptides 環肽生成、鎖受體鏈 MPNN 序列設計、PyRosetta 閉環鬆弛、"
            "以及 Boltz-2、Protenix、AF3 正交環肽復折疊評估。"
        )
        args = SimpleNamespace(
            command="research", state=state, run_key="wave2-zh-catalog-ut", run_id=None,
            goal=goal_text, goal_file=None, goal_config=None, research_effort=None,
            capability=None, input=None, timeout=0,
        )
        with patch.dict(os.environ, {"GX_CODEX_OFFLINE": "1"}):
            started = research.execute(args, state)
        run_id = started["run_id"]
        with closing(store.open_store(state / "gx.db")) as conn:
            inputs = json.loads(
                conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()[0]
            )["inputs"]
            opts = views.goal_options(inputs)
            for cap, provider in NEW_METHODS.items():
                self.assertIn(cap, opts)
                self.assertEqual(opts[cap]["provider"], provider)

            brief = {"scope": "run", "question": goal_text, "catalog_discovery": {"question": goal_text}}
            queries = [
                ("環肽設計", {"rfd4-macrocycle-design@1", "rfpeptides-macrocycle-design@2", "rosetta-macrocycle-bridge@1"}),
                ("RFD4 環肽", {"rfd4-macrocycle-design@1"}),
                ("RFpeptides 環肽", {"rfpeptides-macrocycle-design@2"}),
                ("鎖受體鏈 序列設計 MPNN", {"mpnn-sequence-design@3"}),
                ("PyRosetta 閉環鬆弛", {"rosetta-macrocycle-bridge@1"}),
                ("Protenix 環肽復折疊", {"protenix-20250630-macrocycle-cofold-eval@5"}),
                ("AF3 環肽復折疊", {"af3-macrocycle-cofold-eval@2"}),
                ("正交復折疊 環肽", {
                    "macrocycle-boltz2-cofold-eval@7",
                    "protenix-20250630-macrocycle-cofold-eval@5",
                    "af3-macrocycle-cofold-eval@2",
                }),
            ]
            for q, expected_refs in queries:
                page1 = catalog_index.query(conn, run_id, brief, {"kind": "all", "query": q, "limit": 15}, inputs)
                refs = {item["reference"] for item in page1.get("items", [])}
                self.assertTrue(
                    expected_refs.issubset(refs),
                    f"Query {q!r} missed {sorted(expected_refs - refs)} in page1={sorted(refs)}",
                )
            # Superseded & quarantined Wave 2 pins remain discoverable and selectable by exact reference lookup.
            for legacy_ref in (
                "rfpeptides-macrocycle-design@1",
                "mpnn-sequence-design@2",
                "af3-macrocycle-cofold-eval@1",
                "protenix-macrocycle-cofold-eval@1",
            ):
                exact = catalog_index.query(conn, run_id, brief, {"kind": "method", "reference": legacy_ref}, inputs)
                self.assertEqual(exact["reference"], legacy_ref)
                self.assertEqual(exact["status"], "selectable")

            pi_method_scope.record(
                conn,
                {"scope": "run", "goal_version": 1},
                [],
                {"run_id": run_id, "thread_id": "lead-ut", "turn_id": "turn-1", "call_id": "call-1"},
            )
            import sys as _sys
            from gx_core.capabilities import environments
            for eid in ("gx-rfd4-proteina", "gx-rfpeptides", "ligandmpnn", "gx-rosetta-mcp", "gx-protenix"):
                environments.register(conn, {
                    "env_id": eid,
                    "kind": "SYSTEM_BINARY",
                    "python_executable": _sys.executable,
                    "requirements": {},
                }, actor="test-operator")
            rev = 0
            for cap in sorted(NEW_METHODS):
                choice = opts[cap]
                res = views.change(
                    conn, run_id,
                    enable=cap,
                    provider=choice["provider"],
                    expected_digest=choice["digest"],
                    expected_provider_digest=choice["provider_digest"],
                    expected_revision=rev,
                    request_id=f"enable-{cap}",
                )
                rev = res["revision"]
            active = views.current(conn, run_id)["active"]
            for cap in NEW_METHODS:
                self.assertIn(cap, active)


if __name__ == "__main__":
    unittest.main()
