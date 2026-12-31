"""GX v3.6 P1.6 acceptance tests: 5-layer inspectable plain-file plugins, transparent methods, and board comparison view."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import random
import sys
import tempfile
import tokenize
import unittest
from unittest import mock

_GX_H = Path(__file__).resolve().parents[2]
if str(_GX_H) not in sys.path:
    sys.path.insert(0, str(_GX_H))

from gx_core.v2.artifacts import ArtifactStore
from gx_core.v2.budgets import BudgetLedger
from gx_core.v2.compute import ComputeEngine
from gx_core.v2.store import open_store
from gx_core.v3.catalog import v3_limits_provider
from gx_core.v3.session import ResearchSession, resident_tool_schemas


def _mk_session(root: Path, *, load_installed: bool = True) -> tuple[ResearchSession, object]:
    root.mkdir(parents=True, exist_ok=True)
    store = open_store(root / "project.db")
    artifacts = ArtifactStore(store, root / "objects")
    budgets = BudgetLedger(store)
    budgets.init_budget("b1", {
        "job_submissions": 500, "cpu_seconds": 3_600_000, "gpu_jobs": 200,
        "gpu_minutes": 10_000, "gpu_seconds": 600_000, "wall_seconds": 3_600_000, "memory_mib": 1_000_000,
    })
    store.create_run("proj:p16", run_id="run_p16", pins={})
    engine = ComputeEngine(store, artifacts, budgets, jobs_root=root / "jobs", limits_provider=v3_limits_provider)
    sess = ResearchSession(
        store, artifacts, budgets, engine,
        run_id="run_p16", work_dir=root / "work", budget_ref="b1",
        load_installed_catalog=load_installed,
    )
    return sess, store


class TestV36P16PluginsAndBoard(unittest.TestCase):
    def test_01_five_layer_plain_file_plugins_and_source_paths(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_p16_plug_") as td:
            root = Path(td)
            st_home = root / "station"
            wf_dir = st_home / "station_memory" / "workflows"
            wf_dir.mkdir(parents=True, exist_ok=True)
            (wf_dir / "custom-station-wf.md").write_text("# Custom Station Workflow\nStation-local plain workflow.\n", encoding="utf-8")

            with mock.patch.dict(os.environ, {"GX_STATION_HOME": str(st_home)}):
                sess, store = _mk_session(root, load_installed=True)
                try:
                    # 1. All 4 plain-file plugin layers discoverable via gx_find(kind=...) with real filesystem paths
                    for layer, want_id in (
                        ("macro_module", "ddg-binding-mechanism"),
                        ("sub_module", "calibrated-intervals-cv"),
                        ("workflow", "multi-physics-ddg"),
                        ("workflow", "custom-station-wf"),
                        ("database", "skempi2-ppi"),
                    ):
                        res = sess.gx_find(kind=layer)
                        ids = {it["id"]: it for it in res["items"]}
                        self.assertIn(want_id, ids, f"Missing {want_id} in layer {layer}: {list(ids)}")
                        self.assertTrue(Path(ids[want_id]["path"]).is_file())

                    # 2. Direct gx_find(ref=...) reads full Markdown or parsed JSON database descriptor
                    mm = sess.gx_find(ref="ddg-binding-mechanism")
                    self.assertEqual(mm["kind"], "macro_module")
                    self.assertIn("bio-openmm-ddg@1", mm["content"])
                    db = sess.gx_find(ref="skempi2-ppi")
                    self.assertEqual(db["kind"], "database")
                    self.assertEqual(db["data"]["schema"], "gx.database/1")

                    # 3. New standalone methods expose readable source_path for direct native bash inspection/forking
                    for mid in ("bio-openmm-ddg@1", "bio-pyrosetta-cycle@1", "regime-statespace@1"):
                        card = sess.gx_find(ref=mid)
                        self.assertEqual(card["kind"], "method_card")
                        sp = Path(str(card.get("source_path") or ""))
                        self.assertTrue(sp.is_file(), f"{mid} missing real source_path: {card}")

                    # 4. Default compact gx_find() remains compact (<= 6 items, <= 2400 B) and surfaces plugin_layers
                    browse = sess.gx_find()
                    self.assertLessEqual(len(browse["items"]), 6)
                    self.assertIn("plugin_layers", browse)
                    self.assertGreaterEqual(browse["plugin_layers"].get("macro_module", 0), 3)
                    self.assertLessEqual(len(json.dumps(browse, ensure_ascii=False).encode("utf-8")), 2400)

                    # 5. Keyword search naturally hits plain-file plugins across layers
                    q_res = sess.gx_find(query="skempi2")
                    self.assertTrue(any(it["id"] == "skempi2-ppi" for it in q_res["items"]), q_res)
                finally:
                    sess.close()
                    store.close()

    def test_02_regime_statespace_managed_execution_and_comparison_board(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_p16_run_") as td:
            root = Path(td)
            sess, store = _mk_session(root, load_installed=True)
            try:
                # 1. Synthetic non-bio 2-regime VAR(1) trace with common-mode drift & changepoint at t=150
                rng = random.Random(7)
                xs, ys = [0.0], [0.0]
                for t in range(1, 300):
                    drift = 1.5 * math.sin(2.0 * math.pi * t / 250.0)
                    x_clean = 0.65 * (xs[-1] - 1.5 * math.sin(2.0 * math.pi * (t - 1) / 250.0)) + rng.gauss(0, 0.35)
                    b = -0.55 if t < 150 else 0.65
                    y_clean = 0.35 * (ys[-1] - 1.5 * math.sin(2.0 * math.pi * (t - 1) / 250.0)) + b * (xs[-1] - 1.5 * math.sin(2.0 * math.pi * (t - 1) / 250.0)) + rng.gauss(0, 0.25)
                    xs.append(x_clean + drift)
                    ys.append(y_clean + drift)
                data_csv = sess.work_dir / "data" / "trace.csv"
                data_csv.parent.mkdir(parents=True, exist_ok=True)
                data_csv.write_text("t,x,y\n" + "\n".join(f"{i},{xs[i]:.5f},{ys[i]:.5f}" for i in range(300)) + "\n", encoding="utf-8")
                fut_csv = sess.work_dir / "data" / "fut_x.csv"
                fut_csv.write_text("t,x\n" + "\n".join(f"{300 + i},{xs[-1]:.5f}" for i in range(20)) + "\n", encoding="utf-8")

                r = sess.gx_run(
                    "regime-statespace@1",
                    inputs=[{"role": "data", "path": "data/trace.csv"}, {"role": "future_x", "path": "data/fut_x.csv"}],
                    params={"min_segment": 40, "step": 5},
                    wait=True,
                )
                self.assertEqual(r["status"], "SUCCEEDED", r)
                summ = sess.artifacts.read_json(r["outputs"]["summary.json"], run_id=sess.run_id)
                self.assertEqual(summ["causal_direction"], "X->Y")
                self.assertTrue(summ["common_mode_artifact_detected"])
                self.assertLessEqual(abs(int(summ["changepoint_t"]) - 150), 20)
                self.assertEqual(summ["regime1_coupling_sign"], "negative")
                self.assertEqual(summ["regime2_coupling_sign"], "positive")
                self.assertEqual(summ["n_forecast"], 20)

                # 2. Board comparison_matrix surfaces competing hypotheses, valid vs retracted support & contested flag
                s_a = sess.artifacts.seal(sess.run_id, b"evidence_a", media_type="text/plain").ref
                s_b = sess.artifacts.seal(sess.run_id, b"evidence_b", media_type="text/plain").ref
                sess.record_source("src_a", s_a)
                sess.record_source("src_b", s_b)
                sess.gx_send("board", "H_static: static coupling", hypothesis_id="H_static", relation="propose")
                sess.gx_send("board", "H_switch: two-regime switch", hypothesis_id="H_switch", relation="propose")
                sess.gx_send("board", "Initial support for static", refs=[s_a], hypothesis_id="H_static", relation="supports", observation={"observation_id": "obs_s1", "metric": "bic_gain", "value": 1.0})
                sess.gx_send("board", "Refutes static", refs=[s_b], hypothesis_id="H_static", relation="refutes", observation={"observation_id": "obs_s2", "metric": "bic_gain", "value": 700.0})
                sess.gx_send("board", "Supports switch", refs=[s_b], hypothesis_id="H_switch", relation="supports", observation={"observation_id": "obs_sw1", "metric": "bic_gain", "value": 700.0})
                sess.gx_send("board", "Retract flawed static source", retract_ref=s_a, retract_reason="drift_artifact")

                bview = sess.gx_find(kind="board")["board"]
                cmat = {row["hypothesis_id"]: row for row in bview.get("comparison_matrix") or ()}
                self.assertIn("H_static", cmat)
                self.assertIn("H_switch", cmat)
                self.assertEqual(cmat["H_static"]["retracted_supports"], 1)
                self.assertEqual(cmat["H_static"]["valid_refutes"], 1)
                self.assertTrue(cmat["H_static"]["contested"])
                self.assertEqual(cmat["H_switch"]["valid_supports"], 1)
                self.assertFalse(cmat["H_switch"]["contested"])
            finally:
                sess.close()
                store.close()

        # 3. Core P1.6 red-line invariants
        lead = resident_tool_schemas(blind=False)
        blind = resident_tool_schemas(blind=True)
        self.assertEqual(len(lead), 7)
        self.assertEqual(len(blind), 3)
        self.assertLessEqual(len(json.dumps(lead, ensure_ascii=False, separators=(",", ":")).encode("utf-8")), 2800)
        v3_dir = _GX_H / "gx_core" / "v3"
        semis = []
        for p in sorted(v3_dir.glob("*.py")):
            with p.open("rb") as fh:
                semis.extend(f"{p.name}:{tok.start[0]}" for tok in tokenize.tokenize(fh.readline) if tok.type == tokenize.OP and tok.string == ";")
        self.assertEqual(semis, [])


if __name__ == "__main__":
    unittest.main()
