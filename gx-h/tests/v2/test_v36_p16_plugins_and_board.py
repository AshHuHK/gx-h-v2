"""GX v3.6 P1.6+P1.7 acceptance tests: Layer-A boundary, 5-layer empty-folder compatibility, boot snapshot, zero-form publish & R15."""
from __future__ import annotations

import json
import os
from pathlib import Path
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
from gx_core.v3.agent_loop import SYSTEM_PROMPT_LEAD
from gx_core.v3.catalog import build_ambient_station_snapshot, v3_limits_provider
from gx_core.v3.cli import _format_continue_context, continue_v3_run, open_v3_workspace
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
    store.create_run("proj:p17", run_id="run_p17", pins={})
    engine = ComputeEngine(store, artifacts, budgets, jobs_root=root / "jobs", limits_provider=v3_limits_provider)
    sess = ResearchSession(
        store, artifacts, budgets, engine,
        run_id="run_p17", work_dir=root / "work", budget_ref="b1",
        load_installed_catalog=load_installed,
    )
    return sess, store


class TestV36P17SubtractionAndFriction(unittest.TestCase):
    def test_01_layer_a_boundary_five_layer_compat_and_boot_snapshot(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_p17_plug_") as td:
            root = Path(td)
            st_home = root / "station"
            # Populate station-local plain-file plugins across all 4 layers to verify compatibility AND non-crowding!
            for dname, fname, body in (
                ("macro_modules", "custom-ddg-macro.md", "# ddG binding macro\nprotein binding affinity ddg interface\n"),
                ("sub_modules", "custom-ddg-sub.md", "# ddG sub\nprotein binding affinity ddg interface\n"),
                ("workflows", "custom-ddg-wf.md", "# ddG workflow\nprotein binding affinity ddg interface\n"),
                ("workflows", "custom-ddg-wf2.md", "# ddG workflow 2\nprotein binding affinity ddg interface\n"),
                ("workflows", "custom-ddg-wf3.md", "# ddG workflow 3\nprotein binding affinity ddg interface\n"),
                ("workflows", "custom-ddg-wf4.md", "# ddG workflow 4\nprotein binding affinity ddg interface\n"),
                ("workflows", "custom-ddg-wf5.md", "# ddG workflow 5\nprotein binding affinity ddg interface\n"),
            ):
                ldir = st_home / "station_memory" / dname
                ldir.mkdir(parents=True, exist_ok=True)
                (ldir / fname).write_text(body, encoding="utf-8")

            with mock.patch.dict(os.environ, {"GX_STATION_HOME": str(st_home)}):
                sess, store = _mk_session(root, load_installed=True)
                try:
                    # 1. Deleted P1.6 Layer-B wrappers & track-mirrored playbooks MUST be gone
                    for removed in ("bio-openmm-ddg@1", "bio-pyrosetta-cycle@1", "regime-statespace@1"):
                        self.assertIsNone(sess.catalog.resolve_method(removed), f"Layer-B method still present: {removed}")
                    for removed_md in ("ddg-binding-mechanism", "retraction-evidence-audit", "multi-physics-ddg"):
                        self.assertNotIn(removed_md, {it["id"] for it in sess.gx_find(kind="plugins")["items"]})

                    # 2. Layer-A heavy engines & databases remain intact with readable source_path
                    for mid in ("bio-fold@1", "bio-score-variants@1", "bio-physics-energy@1"):
                        card = sess.gx_find(ref=mid)
                        self.assertEqual(card["kind"], "method_card")
                        self.assertTrue(Path(str(card.get("source_path") or "")).is_file())
                    db = sess.gx_find(ref="skempi2-ppi")
                    self.assertEqual(db["kind"], "database")
                    self.assertEqual(db["data"]["schema"], "gx.database/1")
                    rcsb = sess.gx_find(ref="rcsb-pdb")
                    self.assertEqual(rcsb["kind"], "database")
                    self.assertNotIn("base_url", rcsb["data"])

                    # 3. Database discovery via gx_find(kind="database") stays intact (3-layer empty plain_plugins retired in v3.9)
                    self.assertIn("skempi2-ppi", {it["id"] for it in sess.gx_find(kind="database")["items"]})
                    self.assertIn("rcsb-pdb", {it["id"] for it in sess.gx_find(kind="database")["items"]})

                    # 4. Boot snapshot MUST NEVER be crowded out by .md playbooks AND aggregates multi-GPU free VRAM!
                    class _FakeMultiGpu:
                        def _device_probe(self, _timeout: float) -> dict[str, object]:
                            return {
                                "ok": True,
                                "devices": [
                                    {"name": "NVIDIA H800 80GB HBM3", "memory_free_mib": 65536},
                                    {"name": "NVIDIA H800 80GB HBM3", "memory_free_mib": 71680},
                                ],
                            }

                    snap = build_ambient_station_snapshot(
                        sess.catalog,
                        gpu_allocator=_FakeMultiGpu(),
                        task="Predict protein binding affinity ddG interface mutations for 1PPF",
                    )
                    self.assertIn("2x H800", snap)
                    self.assertIn("free 134 GiB (min 64)", snap)
                    self.assertLessEqual(len(snap.encode("utf-8")), 1100)
                    # At least 1 real Layer-A executable method MUST appear despite 7 matching .md plugins!
                    self.assertTrue(
                        any(m in snap for m in ("bio-physics-energy@1", "bio-score-variants@1", "bio-fold@1")),
                        f"Boot snapshot crowded out Layer-A methods:\n{snap}",
                    )
                    # Mixed-GPU inventory labels cleanly as 'mixed GPU' instead of devs[0]'s model!
                    class _FakeMixedGpu:
                        def _device_probe(self, _timeout: float) -> dict[str, object]:
                            return {
                                "ok": True,
                                "devices": [
                                    {"name": "NVIDIA H800 80GB HBM3", "memory_free_mib": 65536},
                                    {"name": "NVIDIA A100 80GB", "memory_free_mib": 40960},
                                ],
                            }
                    snap_mix = build_ambient_station_snapshot(sess.catalog, gpu_allocator=_FakeMixedGpu(), task="fold")
                    self.assertIn("2x mixed GPU", snap_mix)
                    self.assertIn("free 104 GiB (min 40)", snap_mix)
                    self.assertLessEqual(len(snap_mix.encode("utf-8")), 1100)
                finally:
                    sess.close()
                    store.close()

    def test_02_continue_inline_refs_zero_form_publish_and_r15_safety(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_p17_pub_") as td:
            root = Path(td)
            ws = root / "ws"
            w1_a = root / "batch_a.csv"
            w1_b = root / "batch_b.csv"
            w1_a.write_text("id,val\n1,10.0\n", encoding="utf-8")
            w1_b.write_text("id,val\n1,2.0\n", encoding="utf-8")

            # Wave 1: seal data + derive analysis + publish final
            s1, r1, _ = continue_v3_run(ws, data_files=[w1_a, w1_b])
            try:
                out_w1 = s1.work_dir / "out" / "w1_summary.json"
                out_w1.parent.mkdir(parents=True, exist_ok=True)
                out_w1.write_text(json.dumps({"hypothesis": "H_A", "val": 10.0}), encoding="utf-8")
                s1.gx_send("board", "Initial hypothesis H_A", hypothesis_id="H_A", relation="propose")
                pub1 = s1.gx_publish("Wave 1 favors H_A.", refs=["out/w1_summary.json"], claims=["H_A"], verdict="SUPPORTED", final=True)
                self.assertTrue(pub1["sealed"], pub1)
                self.assertIn("H_A", pub1["endorsed_hypotheses"])
            finally:
                s1.close()
                s1.store.close()

            # Wave 2: continue with new control file -> inline context MUST expose Wave 1 filename->ref + latest report + H_A
            w2_c = root / "control_c.csv"
            w2_c.write_text("id,val\n1,3.5\n", encoding="utf-8")
            s2, _r2, cinfo2 = continue_v3_run(ws, from_run_id=r1, data_files=[w2_c])
            try:
                ctx = _format_continue_context(s2, cinfo2)
                self.assertIn("data/batch_a.csv->gxa_", ctx)
                self.assertIn("data/batch_b.csv->gxa_", ctx)
                self.assertIn("latest_report=gxa_", ctx)
                self.assertIn("hypotheses=H_A", ctx)

                # R15 P0-1 MUST still block raw-input-only SUPPORTED claim!
                blk_raw = s2.gx_publish("Raw only claim", refs=["data/control_c.csv"], claims=["H_B"], verdict="SUPPORTED")
                self.assertFalse(blk_raw["sealed"])

                # R15 P0-2 MUST still block derived output whose ancestor source is retracted atomically via gx_publish(retractions=...)!
                import re as _re
                m_ba = _re.search(r"data/batch_a\.csv->(gxa_[a-z0-9]+)", ctx)
                self.assertIsNotNone(m_ba, ctx)
                batch_a_ref = m_ba.group(1)
                r_bad = s2.gx_exec(
                    "python3 -c 'import json; open(\"out/bad_dep.json\",\"w\").write(json.dumps({\"x\":1}))'",
                    inputs={"bad_dep.json": [batch_a_ref]},
                )
                bad_ref = r_bad["sealed_outputs"][0]["ref"]
                blk_ret = s2.gx_publish(
                    "Trying to endorse H_A on retracted batch_a",
                    refs=[bad_ref],
                    claims=["H_A"],
                    retractions=["batch_a.csv"],
                    verdict="SUPPORTED",
                )
                self.assertFalse(blk_ret["sealed"], blk_ret)
                self.assertTrue(any(b.get("code") == "cited_ref_retracted" for b in blk_ret["blockers"]), blk_ret)
                self.assertEqual(len(blk_ret.get("retractions_applied") or ()), 1)
                # Retraction status now visible directly in continue context too!
                self.assertIn("[RETRACTED]", _format_continue_context(s2, cinfo2))

                # Retrying retraction on publish must NOT duplicate source.retracted events!
                s2.gx_publish("Retry blocked retraction", refs=[bad_ref], claims=["H_A"], retractions=["batch_a.csv"], verdict="SUPPORTED")
                ret_ev_n = int(s2.store.conn.execute("SELECT COUNT(*) FROM events WHERE run_id=? AND kind='source.retracted'", (s2.run_id,)).fetchone()[0])
                self.assertEqual(ret_ev_n, 1)

                # Claim-scoped refs MUST NOT leak into an unscoped claim, and explicit empty refs: [] fails closed!
                out_w2 = s2.work_dir / "out" / "w2_clean.json"
                out_w2.write_text(json.dumps({"hypothesis": "H_B", "clean": True}), encoding="utf-8")
                blk_leak = s2.gx_publish(
                    "Scoped H_B must not leak to unscoped H_unbacked",
                    claims=[{"hypothesis_id": "H_B", "refs": ["out/w2_clean.json"]}, "H_unbacked"],
                    verdict="SUPPORTED",
                )
                self.assertFalse(blk_leak["sealed"], blk_leak)
                self.assertTrue(any(b.get("hypothesis_id") == "H_unbacked" for b in blk_leak["blockers"]), blk_leak)
                blk_empty_scope = s2.gx_publish(
                    "Explicit empty claim refs must fail closed even with global refs",
                    refs=["out/w2_clean.json"],
                    claims=[{"hypothesis_id": "H_empty", "refs": []}],
                    verdict="SUPPORTED",
                )
                self.assertFalse(blk_empty_scope["sealed"], blk_empty_scope)

                # Clean Wave 2 native-bash output in work/out/ seals H_B in ONE gx_publish call with ZERO retroactive gx_send board forms!
                pub2 = s2.gx_publish(
                    "After retracting batch_a, clean reanalysis supports H_B.",
                    refs=["out/w2_clean.json"],
                    claims=["H_B"],
                    verdict="SUPPORTED",
                    final=True,
                )
                self.assertTrue(pub2["sealed"], pub2)
                self.assertEqual(pub2["endorsed_hypotheses"], ["H_B"])
            finally:
                s2.close()
                s2.store.close()

    def test_03_comparison_matrix_prompt_boundary_and_red_lines(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_p17_mat_") as td:
            root = Path(td)
            sess, store = _mk_session(root, load_installed=False)
            try:
                s_a = sess.artifacts.seal(sess.run_id, b"evidence_a", media_type="text/plain").ref
                s_b = sess.artifacts.seal(sess.run_id, b"evidence_b", media_type="text/plain").ref
                sess.record_source("src_a", s_a)
                sess.record_source("src_b", s_b)
                sess.gx_send("board", "H_static", hypothesis_id="H_static", relation="propose")
                sess.gx_send("board", "H_switch", hypothesis_id="H_switch", relation="propose")
                sess.gx_send("board", "Sup static", refs=[s_a], hypothesis_id="H_static", relation="supports", observation={"observation_id": "obs_s1"})
                sess.gx_send("board", "Ref static", refs=[s_b], hypothesis_id="H_static", relation="refutes", observation={"observation_id": "obs_s2"})
                sess.gx_send("board", "Sup switch", refs=[s_b], hypothesis_id="H_switch", relation="supports", observation={"observation_id": "obs_sw1"})
                sess.gx_send("board", "Retract a", retract_ref=s_a, retract_reason="drift")
                bview = sess.gx_find(kind="board")["board"]
                cmat = {row["hypothesis_id"]: row for row in bview.get("comparison_matrix") or ()}
                self.assertEqual(cmat["H_static"]["retracted_supports"], 1)
                self.assertTrue(cmat["H_static"]["contested"])
                self.assertEqual(cmat["H_switch"]["valid_supports"], 1)
                self.assertFalse(cmat["H_switch"]["contested"])
            finally:
                sess.close()
                store.close()

        # Core P1.7 red-line invariants
        self.assertIn("CPU-only offline sandbox", SYSTEM_PROMPT_LEAD)
        lead = resident_tool_schemas(blind=False)
        blind = resident_tool_schemas(blind=True)
        self.assertEqual(len(lead), 7)
        self.assertEqual(len(blind), 3)
        self.assertLessEqual(len(json.dumps(lead, ensure_ascii=False, separators=(",", ":")).encode("utf-8")), 4200)
        v3_dir = _GX_H / "gx_core" / "v3"
        semis = []
        for p in sorted(v3_dir.glob("*.py")):
            with p.open("rb") as fh:
                semis.extend(f"{p.name}:{tok.start[0]}" for tok in tokenize.tokenize(fh.readline) if tok.type == tokenize.OP and tok.string == ";")
        self.assertEqual(semis, [])


if __name__ == "__main__":
    unittest.main()
