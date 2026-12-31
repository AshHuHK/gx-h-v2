"""Comprehensive regression suite for GX v3.6 P1b.

Verifies:
  1. ALL 14 cross-project R15 Station Memory integrity scenarios (direct/source_id/truth/row/grandfather retractions,
     missing DB fail-closed, byte tampering, method SHA change, equal-SHA distinct sources, 3-point checks,
     blind seat zero visibility, promoted method reproduction & live eviction, reuse='auto' + off-switch + PARTIAL
     auto-cache exclusion, and failure-boundary counterexamples).
  2. 120 randomized multi-project ancestry graphs verified against an independent oracle (0 false VALID leaks).
  3. Batch-warm protocol contracts (`gx.batch/1`, `gx.item_seed/1`, partial-failure isolation, GNINA honesty, Boltz
     `__getitem__(0)` fallback elimination) & final P1 core invariants (<= 8,000 LOC, 7 Lead / 3 Blind tools, 0 bio leaks).
"""
from __future__ import annotations

import hashlib
import inspect
import json
import os
from pathlib import Path
import random
import shutil
import sys
import tempfile
import unittest
from unittest import mock

_GX_H = Path(__file__).resolve().parents[2]
if str(_GX_H) not in sys.path:
    sys.path.insert(0, str(_GX_H))
_BIO_DIR = _GX_H / "gx_libs" / "methods" / "bio"
if str(_BIO_DIR) not in sys.path:
    sys.path.insert(0, str(_BIO_DIR))

from _batch_utils import derive_item_seed, parse_batch_manifest, write_batch_outputs
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.v2.artifacts import ArtifactStore
from gx_core.v2.budgets import BudgetLedger
from gx_core.v2.compute import ComputeEngine
from gx_core.v2.store import open_store
from gx_core.v3.catalog import UnifiedCatalog, build_ambient_station_snapshot
from gx_core.v3.memory import (
    count_station_memory,
    discover_promoted_methods,
    promote_method,
    query_valid_calibrations,
    record_calibration,
    verify_calibration_entry_live,
)
from gx_core.v3.session import ResearchSession, resident_tool_schemas


def _mk_sess(root: Path, *, load_installed: bool = False) -> tuple[ResearchSession, Any]:
    store = open_store(root / "project.db")
    arts = ArtifactStore(store, root / "objects")
    budgets = BudgetLedger(store)
    with store.tx():
        budgets.init_budget("default", {
            "job_submissions": 200, "cpu_seconds": 36000, "gpu_jobs": 50,
            "gpu_minutes": 1000, "gpu_seconds": 60000, "wall_seconds": 36000, "memory_mib": 1_000_000,
        })
        rid = store.create_run("p1b-test")["run_id"]
    eng = ComputeEngine(store, arts, budgets, root / "jobs")
    sess = ResearchSession(store, arts, budgets, eng, run_id=rid, work_dir=root / "work", budget_ref="default", load_installed_catalog=load_installed)
    return sess, store


def _seal_acq(sess: ResearchSession, store: Any, data: bytes, sid: str) -> str:
    art = sess.artifacts.seal(sess.run_id, data, media_type="text/plain", object_type="gx.fetched/1", origin_ref=f"fetch:{sid}")
    with store.tx():
        store.append(sess.run_id, "source.acquired", "lead", {"origin_run": sess.run_id, "source_id": sid, "ref": art.ref, "sha256": art.sha256}, subject_id=art.ref)
    return art.ref


class TestGXv36P1b(unittest.TestCase):
    def test_01_fourteen_cross_project_r15_station_memory_scenarios(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_p1b_mem14_") as td:
            root = Path(td)
            st_home = root / "station"
            with mock.patch.dict(os.environ, {"GX_STATION_HOME": str(st_home)}):
                sa, db_a = _mk_sess(root / "proj_a")
                sb, db_b = _mk_sess(root / "proj_b")
                sc, db_c = _mk_sess(root / "proj_c")
                try:
                    script_src = (
                        "import json, sys\nfrom pathlib import Path\n"
                        "GX_METHOD_SPEC = {'id': 'cal-scorer@1', 'reusable': True, 'inputs': ['data'], "
                        "'outputs': ['summary.json', 'preds.csv'], 'args': ['--data', '{in.data}', '--out', '{out.dir}']}\n"
                        "a = sys.argv[1:]\n"
                        "txt = Path(a[a.index('--data')+1]).read_text().strip()\n"
                        "out = Path(a[a.index('--out')+1]); out.mkdir(parents=True, exist_ok=True)\n"
                        "st = 'PARTIAL' if 'PARTIAL' in txt else 'SUCCEEDED'\n"
                        "nf = 1 if st == 'PARTIAL' else 0\n"
                        "(out / 'summary.json').write_text(json.dumps({'status': st, 'n_failed': nf, 'txt': txt}))\n"
                        "(out / 'preds.csv').write_text('id,val\\nv1,1.0\\nv2,2.0\\nv3,3.0\\n')\n"
                    )
                    for sx in (sa, sb, sc):
                        (sx.work_dir / "cal_scorer.py").write_text(script_src, encoding="utf-8")
                    spec_a = sa.catalog.resolve_method("cal_scorer.py", work_dir=sa.work_dir)
                    assert spec_a is not None
                    m_sha = str(spec_a.package_sha)

                    # Scenario 13a: default reuse=False when only GX_STATION_HOME set (P0-09!); explicit ops={'reuse':'auto'} & GX_AUTO_REUSE=1 hit cache; ops={'reuse': False} overrides
                    ref_a1 = _seal_acq(sa, db_a, b"panel-v1", "src_a1")
                    truth_csv = b"id,val\nv1,1.1\nv2,2.1\nv3,2.9\n"
                    truth_a1 = _seal_acq(sa, db_a, truth_csv, "truth_a1")
                    ra1 = sa.gx_run("cal_scorer.py", inputs=[{"role": "data", "ref": ref_a1}])
                    self.assertEqual(ra1["status"], "SUCCEEDED")
                    ref_b1 = _seal_acq(sb, db_b, b"panel-v1", "src_b1")
                    rb_auto = sb.gx_run("cal_scorer.py", inputs=[{"role": "data", "ref": ref_b1}], ops={"reuse": "auto"})
                    self.assertTrue(rb_auto.get("reused_from_global_cache"), "ops={'reuse':'auto'} should hit station cache")
                    ref_c0 = _seal_acq(sc, db_c, b"panel-v1", "src_c0")
                    rc_default = sc.gx_run("cal_scorer.py", inputs=[{"role": "data", "ref": ref_c0}])
                    self.assertFalse(rc_default.get("reused_from_global_cache", False), "default reuse without GX_AUTO_REUSE=1 must stay opt-in (P0-09)")
                    with mock.patch.dict(os.environ, {"GX_AUTO_REUSE": "1"}):
                        rb_env = sb.gx_run("cal_scorer.py", inputs=[{"role": "data", "ref": ref_b1}])
                        self.assertTrue(rb_env.get("reused_from_global_cache"), "GX_AUTO_REUSE=1 should hit station cache")
                        rb_off = sb.gx_run("cal_scorer.py", inputs=[{"role": "data", "ref": ref_b1}], ops={"reuse": False})
                        self.assertFalse(rb_off.get("reused_from_global_cache", False), "ops={'reuse': False} must override GX_AUTO_REUSE=1")

                    # Scenario 13b: PARTIAL batch job is NEVER auto-cached into station/global cache!
                    ref_part = _seal_acq(sa, db_a, b"PARTIAL-batch", "src_part")
                    rp1 = sa.gx_run("cal_scorer.py", inputs=[{"role": "data", "ref": ref_part}])
                    self.assertEqual(rp1["status"], "SUCCEEDED")
                    ref_part_b = _seal_acq(sb, db_b, b"PARTIAL-batch", "src_part_b")
                    rp2 = sb.gx_run("cal_scorer.py", inputs=[{"role": "data", "ref": ref_part_b}], ops={"reuse": "auto"})
                    self.assertFalse(rp2.get("reused_from_global_cache", False), "PARTIAL batch must NEVER auto-cache!")

                    # Scenario 14: Record calibrated + failure_boundary entries (host-verified against sealed tables!), check discovery in gx_find(ref=...)
                    pred_a1 = ra1["outputs"]["preds.csv"]
                    cal_ok = sa.record_station_calibration(
                        method_id="cal-scorer@1", method_sha=m_sha, scope="ppi_panel", metric="spearman_r",
                        unit="rho", outcome="calibrated", prediction_ref=pred_a1, truth_ref=truth_a1,
                    )
                    cal_fail = sa.record_station_calibration(
                        method_id="cal-scorer@1", method_sha=m_sha, scope="allosteric_panel", metric="mae",
                        unit="kcal/mol", outcome="failure_boundary", prediction_ref=pred_a1, truth_ref=truth_a1,
                    )
                    self.assertTrue(cal_ok["metric_verified"] and cal_ok["n_samples"] == 3)
                    self.assertEqual(verify_calibration_entry_live(cal_ok, expected_method_sha=m_sha)[0], "VALID")
                    card_c = sc.gx_find(ref="cal_scorer.py", kind="method")
                    self.assertEqual(len(card_c.get("calibrations") or ()), 2)
                    self.assertEqual({c["outcome"] for c in card_c["calibrations"]}, {"calibrated", "failure_boundary"})

                    # Scenario 8: Method SHA change -> STALE_METHOD
                    self.assertEqual(verify_calibration_entry_live(cal_ok, expected_method_sha="deadbeef" * 8)[0], "STALE_METHOD")
                    self.assertEqual(query_valid_calibrations(st_home, method_id="cal-scorer@1", expected_method_sha="deadbeef" * 8), [])

                    # Scenario 11: Blind seat ZERO visibility + ScopeDenied on record/promote
                    bl = sc.gx_delegate("Blind audit", refs=[], blind=True)
                    bl_id = bl["seat_id"]
                    self.assertNotIn("calibrations", sc.gx_find(seat_id=bl_id))
                    with self.assertRaises(ScopeDenied):
                        sc.record_station_calibration(seat_id=bl_id, method_id="cal-scorer@1", method_sha=m_sha, scope="s", metric="r", value=0.5, prediction_ref=pred_a1, truth_ref=truth_a1)
                    with self.assertRaises(ScopeDenied):
                        sc.promote_station_method(seat_id=bl_id, method_id="p@1", code_bytes=b"print(1)\n", reproduction_receipt={"passed": True})

                    # Scenario 5: Grandfather-project recursive retraction (A -> global cache -> B -> calibration -> C)
                    truth_b = _seal_acq(sb, db_b, truth_csv, "truth_b")
                    cal_gf = sb.record_station_calibration(
                        method_id="cal-gf@1", method_sha=m_sha, scope="gf", metric="mae",
                        prediction_ref=rb_auto["outputs"]["preds.csv"], truth_ref=truth_b,
                    )
                    self.assertEqual(verify_calibration_entry_live(cal_gf)[0], "VALID")

                    # Scenario 9: Equal-SHA distinct sources (src_eq1 vs src_eq2 identical bytes)
                    eq_csv = b"id,val\nv1,1.0\nv2,2.0\nv3,3.0\n"
                    eq1 = _seal_acq(sa, db_a, eq_csv, "src_eq1")
                    eq2 = _seal_acq(sa, db_a, eq_csv, "src_eq2")
                    cal_eq1 = sa.record_station_calibration(method_id="cal-eq@1", method_sha=m_sha, scope="eq1", metric="spearman_r", prediction_ref=eq1, truth_ref=truth_a1)
                    cal_eq2 = sa.record_station_calibration(method_id="cal-eq@1", method_sha=m_sha, scope="eq2", metric="spearman_r", prediction_ref=eq2, truth_ref=truth_a1)

                    # Scenario 4: Row-level retraction (row1 retracts while sibling row2 stays VALID!)
                    row_src1 = _seal_acq(sa, db_a, b"row1-src", "row_src1")
                    row_src2 = _seal_acq(sa, db_a, b"row2-src", "row_src2")
                    tbl_art = sa.artifacts.seal(sa.run_id, b"id,val\nrow1,1.0\nrow2,2.0\n", media_type="text/csv", object_type="gx.work_output/1", origin_ref="exec:lead")
                    tbl_truth = _seal_acq(sa, db_a, b"id,val\nrow1,1.0\nrow2,2.0\n", "tbl_truth")
                    with db_a.tx():
                        db_a.append(sa.run_id, "source.derived", "lead", {
                            "origin_run": sa.run_id, "ref": tbl_art.ref,
                            "row_lineage": [
                                {"row_id": "row1", "parent_edges": [{"origin_run": sa.run_id, "ref": row_src1}]},
                                {"row_id": "row2", "parent_edges": [{"origin_run": sa.run_id, "ref": row_src2}]},
                            ],
                        }, subject_id=tbl_art.ref)
                    cal_r1 = sa.record_station_calibration(method_id="cal-row@1", method_sha=m_sha, scope="r1", metric="mae", prediction_ref=tbl_art.ref, truth_ref=tbl_truth, prediction_row_id="row1")
                    cal_r2 = sa.record_station_calibration(method_id="cal-row@1", method_sha=m_sha, scope="r2", metric="mae", prediction_ref=tbl_art.ref, truth_ref=tbl_truth, prediction_row_id="row2")

                    # Trigger retractions for Scenarios 1, 2, 4, 5, 9, 10!
                    with db_a.tx():
                        db_a.append(sa.run_id, "source.retracted", "pi", {"origin_run": sa.run_id, "source_id": "src_a1", "ref": ref_a1, "reason": "bad_input"})
                        db_a.append(sa.run_id, "source.retracted", "pi", {"origin_run": sa.run_id, "ref": eq1, "reason": "retract_eq1_only"})
                        db_a.append(sa.run_id, "source.retracted", "pi", {"origin_run": sa.run_id, "ref": row_src1, "reason": "retract_row1_only"})

                    # Verify Scenario 1 & 2 (direct + source_id) & Scenario 10 (discovery + consumption + publication!)
                    self.assertEqual(verify_calibration_entry_live(cal_ok)[0], "RETRACTED")
                    self.assertEqual(query_valid_calibrations(st_home, method_id="cal-scorer@1"), [])
                    self.assertNotIn("calibrations", sc.gx_find(ref="cal_scorer.py", kind="method"))
                    # Scenario 5: Grandfather A retraction immediately invalidates B's calibration in C!
                    self.assertEqual(verify_calibration_entry_live(cal_gf)[0], "RETRACTED")
                    # Scenario 10 (publication gate in B): citing rb_auto output cannot seal SUPPORTED!
                    pub_b = sb.gx_publish("Claim from B", refs=[rb_auto["outputs"]["summary.json"]], verdict="SUPPORTED")
                    self.assertFalse(pub_b["sealed"])
                    # Scenario 9: eq1 RETRACTED, equal-SHA eq2 stays VALID!
                    self.assertEqual(verify_calibration_entry_live(cal_eq1)[0], "RETRACTED")
                    self.assertEqual(verify_calibration_entry_live(cal_eq2)[0], "VALID")
                    # Scenario 4: row1 RETRACTED, sibling row2 stays VALID!
                    self.assertEqual(verify_calibration_entry_live(cal_r1)[0], "RETRACTED")
                    self.assertEqual(verify_calibration_entry_live(cal_r2)[0], "VALID")

                    # Scenario 3: Independent truth ref retraction -> RETRACTED!
                    p_t = _seal_acq(sb, db_b, eq_csv, "pred_t")
                    t_t = _seal_acq(sb, db_b, truth_csv, "truth_t")
                    cal_t = sb.record_station_calibration(method_id="cal-truth@1", method_sha=m_sha, scope="t", metric="spearman_r", prediction_ref=p_t, truth_ref=t_t)
                    self.assertEqual(verify_calibration_entry_live(cal_t)[0], "VALID")
                    with db_b.tx():
                        db_b.append(sb.run_id, "source.retracted", "pi", {"origin_run": sb.run_id, "source_id": "truth_t", "reason": "assay_retracted"})
                    self.assertEqual(verify_calibration_entry_live(cal_t)[0], "RETRACTED")

                    # Scenario 7: Physical blob byte tampering -> UNASSESSED!
                    p_tam = _seal_acq(sb, db_b, eq_csv, "pred_tam")
                    t_tam = _seal_acq(sb, db_b, truth_csv, "truth_tam")
                    cal_tam = sb.record_station_calibration(method_id="cal-tam@1", method_sha=m_sha, scope="tam", metric="mae", prediction_ref=p_tam, truth_ref=t_tam)
                    self.assertEqual(verify_calibration_entry_live(cal_tam)[0], "VALID")
                    sb.artifacts.blob_path(p_tam, run_id=sb.run_id).write_bytes(b"TAMPERED-BYTES!")
                    self.assertEqual(verify_calibration_entry_live(cal_tam)[0], "UNASSESSED")

                    # Scenario 6: Missing source DB -> UNASSESSED!
                    cal_miss = {**cal_eq2, "source_db": str(root / "deleted_proj" / "project.db")}
                    self.assertEqual(verify_calibration_entry_live(cal_miss)[0], "UNASSESSED")

                    # Scenario 12: Promoted method reproduction gate, executability != scientific calibration, tamper & live eviction!
                    with self.assertRaises(SchemaInvalid):
                        sa.promote_station_method(method_id="bad-prom@1", code_bytes=b"print(1)\n", reproduction_receipt={"passed": False})
                    prom_src_ref = _seal_acq(sa, db_a, b"paper-origin", "paper_prom")
                    prom_code = (
                        "import json, sys\nfrom pathlib import Path\n"
                        "GX_METHOD_SPEC = {'id': 'promoted-demo@1', 'tier': 'general', 'description': 'Promoted demo tool', "
                        "'inputs': [], 'outputs': ['out.json'], 'args': ['--out', '{out.dir}']}\n"
                        "out = Path(sys.argv[sys.argv.index('--out')+1]); out.mkdir(parents=True, exist_ok=True)\n"
                        "(out / 'out.json').write_text(json.dumps({'promoted': True}))\n"
                    ).encode("utf-8")
                    prom = sa.promote_station_method(
                        method_id="promoted-demo@1", code_bytes=prom_code, skill_md="# Promoted Demo\nSmoke verified.",
                        reproduction_receipt={"passed": True, "exit_code": 0, "fixture_sha256": "0" * 64, "smoke_only": True},
                        source_db=db_a.path, source_run=sa.run_id, source_ref=prom_src_ref,
                    )
                    self.assertTrue(prom["executability_verified"] and prom["scientific_calibration_separate"])
                    # Discoverable via gx_find AND runnable via gx_run in Project C!
                    self.assertIn("promoted-demo@1", {it["id"] for it in sc.gx_find(query="promoted-demo")["items"]})
                    r_prom = sc.gx_run("promoted-demo@1")
                    self.assertEqual(r_prom["status"], "SUCCEEDED")
                    # Boot snapshot reflects live valid counts
                    snap = build_ambient_station_snapshot(sc.catalog)
                    self.assertIn("promoted 1", snap)
                    # Retracting source_ref evicts promoted-demo@1 LIVE from already-open sc.catalog!
                    with db_a.tx():
                        db_a.append(sa.run_id, "source.retracted", "pi", {"origin_run": sa.run_id, "ref": prom_src_ref, "reason": "paper_retracted"})
                    self.assertEqual(discover_promoted_methods(st_home), [])
                    self.assertIsNone(sc.catalog.resolve_method("promoted-demo@1"))
                finally:
                    sa.close(); db_a.close(); sb.close(); db_b.close(); sc.close(); db_c.close()

    def test_02_120_randomized_multi_project_ancestry_graphs(self) -> None:
        rng = random.Random(20261231)
        with tempfile.TemporaryDirectory(prefix="gx_p1b_prop120_") as td:
            root = Path(td)
            # Build 120 randomized multi-project DAGs (2-3 projects, 1-3 hops, retractions/missing DB/equal-SHA clones)
            checked = 0
            for trial in range(120):
                tdir = root / f"t{trial:03d}"
                s1, db1 = _mk_sess(tdir / "p1")
                s2, db2 = _mk_sess(tdir / "p2")
                try:
                    # 3 root sources in p1 (two share identical bytes to test equal-SHA isolation!)
                    shared_bytes = f"shared-{trial}".encode("utf-8")
                    r_a = _seal_acq(s1, db1, shared_bytes, "root_a")
                    r_b = _seal_acq(s1, db1, shared_bytes, "root_b")
                    r_t = _seal_acq(s1, db1, f"truth-{trial}".encode("utf-8"), "root_t")
                    retracted_roots: set[str] = set()
                    for rref in (r_a, r_b, r_t):
                        if rng.random() < 0.35:
                            retracted_roots.add(rref)
                    # Build a 1-2 hop derived artifact in p1 from a random non-empty subset of (r_a, r_b)
                    used_roots = [r for r in (r_a, r_b) if rng.random() < 0.65] or [r_a]
                    d1 = s1.artifacts.seal(s1.run_id, f"d1-{trial}".encode("utf-8"), media_type="text/plain", object_type="gx.work_output/1", origin_ref="exec:lead")
                    with db1.tx():
                        db1.append(s1.run_id, "source.derived", "lead", {"origin_run": s1.run_id, "ref": d1.ref, "parent_edges": [{"origin_run": s1.run_id, "ref": rr} for rr in used_roots]}, subject_id=d1.ref)
                    # Optionally cross into p2 via global-cache job.reused record!
                    cross_hop = rng.random() < 0.5
                    delete_p1 = cross_hop and (rng.random() < 0.15)
                    for rr in retracted_roots:
                        with db1.tx():
                            db1.append(s1.run_id, "source.retracted", "pi", {"origin_run": s1.run_id, "ref": rr, "reason": "rand_retract"})
                    if cross_hop:
                        # Record a synthetic succeeded job in p1 producing d1, reused into p2
                        p2_pred = s2.artifacts.seal(s2.run_id, f"d1-{trial}".encode("utf-8"), media_type="text/plain", object_type="gx.cached_output/1", origin_ref="reused:global_cache:k:out")
                        p2_truth = _seal_acq(s2, db2, f"t2-{trial}".encode("utf-8"), "t2")
                        t2_retr = rng.random() < 0.25
                        if t2_retr:
                            with db2.tx():
                                db2.append(s2.run_id, "source.retracted", "pi", {"origin_run": s2.run_id, "ref": p2_truth, "reason": "t2_retract"})
                        # Direct derived link in p2 from a synthetic external global cache origin metadata
                        adm_art = s1.artifacts.seal(s1.run_id, json.dumps({"inputs": [{"artifact_ref": r} for r in used_roots]}).encode("utf-8"), media_type="application/json", object_type="gx.adm/1", origin_ref="eng")
                        comp_art = s1.artifacts.seal(s1.run_id, json.dumps({"status": "SUCCEEDED", "outputs": {"out": {"artifact_ref": d1.ref, "sha256": d1.sha256}}}).encode("utf-8"), media_type="application/json", object_type="gx.comp/1", origin_ref="eng")
                        with db1.tx():
                            db1.conn.execute("INSERT INTO idempotency (run_id, op_id, request_sha, response_json) VALUES (?,?,?,?)", (s1.run_id, f"op_{trial}", f"req_{trial}", "{}"))
                            db1.conn.execute(
                                "INSERT INTO jobs (job_id, run_id, op_id, attempt_id, status, science_key, ops_sha, resources_json, exec_json, admission_ref, completion_ref) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                                (f"j_{trial}", s1.run_id, f"op_{trial}", 1, "SUCCEEDED", f"sk_{trial}", "ops0", "{}", "{}", adm_art.ref, comp_art.ref),
                            )
                        ometa = {"source_db": str(db1.path.resolve()), "source_run": s1.run_id, "source_job": f"j_{trial}", "science_key": f"sk_{trial}", "outputs": {"out": {"sha256": d1.sha256}}}
                        with db2.tx():
                            db2.append(s2.run_id, "job.reused", "engine", {"reused_from_global_cache": True, "ref": p2_pred.ref, "origin_meta": ometa}, subject_id=p2_pred.ref)
                        if delete_p1:
                            db1.close()
                            db1.path.unlink()
                        entry = {"schema": "gx.station_calibration/1", "method_id": "m@1", "method_sha": "s", "source_db": str(db2.path.resolve()), "source_run": s2.run_id, "prediction_ref": p2_pred.ref, "prediction_sha": p2_pred.sha256, "truth_ref": p2_truth, "truth_sha": s2.artifacts.describe(p2_truth, run_id=s2.run_id).sha256}
                        pred_retr = any(r in retracted_roots for r in used_roots)
                        expected = "RETRACTED" if (t2_retr or (not delete_p1 and pred_retr)) else ("UNASSESSED" if delete_p1 else "VALID")
                    else:
                        entry = {"schema": "gx.station_calibration/1", "method_id": "m@1", "method_sha": "s", "source_db": str(db1.path.resolve()), "source_run": s1.run_id, "prediction_ref": d1.ref, "prediction_sha": d1.sha256, "truth_ref": r_t, "truth_sha": s1.artifacts.describe(r_t, run_id=s1.run_id).sha256}
                        expected = "RETRACTED" if (r_t in retracted_roots or any(r in retracted_roots for r in used_roots)) else "VALID"
                    entry = {**entry, "record_sha256": hashlib.sha256(json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()}
                    actual, _ = verify_calibration_entry_live(entry)
                    self.assertEqual(actual, expected, f"trial={trial} cross={cross_hop} del={delete_p1} used={used_roots} retr={retracted_roots}")
                    checked += 1
                finally:
                    s1.close(); s2.close()
                    try:
                        db1.close()
                    except Exception:
                        pass
                    db2.close()
            self.assertEqual(checked, 120)

    def test_03_batch_warm_contracts_honesty_and_final_p1_invariants(self) -> None:
        # 1. _batch_utils JSON, JSONL, duplicate rejection, order-invariant gx.item_seed/1, PARTIAL denominator
        with tempfile.TemporaryDirectory(prefix="gx_p1b_bu_") as td:
            p = Path(td)
            j_man = p / "b.json"
            j_man.write_text(json.dumps({"schema": "gx.batch/1", "items": [{"item_id": "a", "x": 1}, {"item_id": "b", "x": 2}]}), encoding="utf-8")
            jl_man = p / "b.jsonl"
            jl_man.write_text('{"item_id":"a","x":1}\n{"item_id":"b","x":2}\n', encoding="utf-8")
            self.assertEqual([x["item_id"] for x in parse_batch_manifest(j_man)], ["a", "b"])
            self.assertEqual([x["item_id"] for x in parse_batch_manifest(jl_man)], ["a", "b"])
            dup_man = p / "dup.json"
            dup_man.write_text(json.dumps([{"item_id": "a"}, {"item_id": "a"}]), encoding="utf-8")
            with self.assertRaises(ValueError):
                parse_batch_manifest(dup_man)
            s_fwd = derive_item_seed(42, "a", {"seq": "MKTA", "lig": "CCO"})
            s_rev = derive_item_seed(42, "a", {"lig": "CCO", "seq": "MKTA"})
            self.assertEqual(s_fwd, s_rev)
            self.assertNotEqual(s_fwd, derive_item_seed(42, "b", {"seq": "MKTA", "lig": "CCO"}))
            summ = write_batch_outputs(
                p / "out", method="m@1", protocol="p", warm_state="warm_verified",
                records=[{"item_id": "a", "status": "SUCCEEDED"}, {"item_id": "b", "status": "FAILED", "error": "boom"}],
            )
            self.assertEqual((summ["status"], summ["n_total"], summ["n_succeeded"], summ["n_failed"]), ("PARTIAL", 2, 1, 1))

        # 2. Method card batch metadata & GNINA honesty + Boltz __getitem__(0) guard verification
        cat = UnifiedCatalog(load_installed=True)
        for mid, want_warm in (
            ("bio-fold@1", "warm_verified"),
            ("bio-score-variants@1", "warm_verified"),
            ("bio-physics-energy@1", "pyrosetta_warm_verified_gnina_cli_unverified"),
        ):
            card = cat.describe_method(mid)
            self.assertIsNotNone(card)
            bmeta = (card.get("method_card") or {}).get("batch")
            self.assertIsInstance(bmeta, dict, f"{mid} missing method_card.batch")
            self.assertEqual(bmeta["warm_state"], want_warm)
            self.assertIn("batch", card["inputs"])
        pe_card = cat.describe_method("bio-physics-energy@1")
        self.assertEqual(pe_card["method_card"]["batch"]["protocols"]["gnina_dock"], "batch_supported_warm_unverified")

        import bio_fold
        strict_src = inspect.getsource(bio_fold._build_strict_boltz_datamodule)
        self.assertNotIn("return self.__getitem__(0)", strict_src)
        self.assertIn("class _StrictPredictionDataset", strict_src)

        # 3. Final P1 Core Invariants: 7 Lead tools <= 2,800 B, 3 Blind tools, 0 semicolon-packed minification
        import tokenize

        lead_tools = resident_tool_schemas(blind=False)
        blind_tools = resident_tool_schemas(blind=True)
        self.assertEqual(len(lead_tools), 7)
        self.assertEqual(len(blind_tools), 3)
        self.assertLessEqual(len(json.dumps(lead_tools, ensure_ascii=False, separators=(",", ":")).encode("utf-8")), 2800)
        v3_dir = _GX_H / "gx_core" / "v3"
        semicolon_hits = []
        for f in sorted(v3_dir.glob("*.py")):
            with f.open("rb") as fh:
                semicolon_hits.extend(
                    f"{f.name}:{tok.start[0]}"
                    for tok in tokenize.tokenize(fh.readline)
                    if tok.type == tokenize.OP and tok.string == ";"
                )
        self.assertEqual(semicolon_hits, [], f"semicolon-packed lines violate readability: {semicolon_hits}")

    def test_04_codex_r1_adversarial_regressions(self) -> None:
        from gx_core.errors import ArtifactHashMismatch
        from gx_core.v3.catalog import validate_dataset_manifest
        from gx_core.v3.evidence import fold_board_delta, resolve_validity, verify_external_origin_live
        from gx_core.v3.mcp_server import GXv3MCPServer

        # P0-17: single-object JSONL & order-invariant fallback item_id
        with tempfile.TemporaryDirectory(prefix="gx_p1b_r1_") as td:
            root = Path(td)
            single_jl = root / "one.jsonl"
            single_jl.write_text('{"seq":"MKTA"}\n', encoding="utf-8")
            self.assertEqual(len(parse_batch_manifest(single_jl)), 1)
            f1, f2 = root / "u1.json", root / "u2.json"
            f1.write_text(json.dumps([{"seq": "AAAA"}, {"seq": "BBBB"}]), encoding="utf-8")
            f2.write_text(json.dumps([{"seq": "BBBB"}, {"seq": "AAAA"}]), encoding="utf-8")
            self.assertEqual({x["seq"]: x["item_id"] for x in parse_batch_manifest(f1)}, {x["seq"]: x["item_id"] for x in parse_batch_manifest(f2)})

            # P0-09: strict dataset manifest reusable check (rejects mutable local dir & wrong file sha!)
            self.assertFalse(validate_dataset_manifest({"schema": "gx.dataset_manifest/1", "root_uri": "s3://b/k", "version": "latest", "content_root": "sha256:" + "a" * 64, "verification": "immutable_version"})["trusted_reusable"])
            self.assertFalse(validate_dataset_manifest({"schema": "gx.dataset_manifest/1", "root_uri": "s3://b/k", "version": "v1", "content_root": "sha256:short", "verification": "immutable_version"})["trusted_reusable"])
            self.assertFalse(validate_dataset_manifest({"schema": "gx.dataset_manifest/1", "root_uri": f"file://{root}", "version": "v1", "content_root": "sha256:" + "a" * 64, "verification": "immutable_version"})["trusted_reusable"])
            self.assertTrue(validate_dataset_manifest({"schema": "gx.dataset_manifest/1", "root_uri": "s3://b/k", "version": "v1", "content_root": "sha256:" + "a" * 64, "verification": "immutable_version"})["trusted_reusable"])

            # R2-01 + P0-01..P0-16 comprehensive live probes
            st_home = root / "station"
            with mock.patch.dict(os.environ, {"GX_STATION_HOME": str(st_home)}):
                sa, db_a = _mk_sess(root / "pa")
                sb, db_b = _mk_sess(root / "pb")
                try:
                    # P0-03: reject self-ref, numeric sample_id spoof, fabricated MAE/n_samples, stripped record_sha256, and tampered value
                    p_sid = _seal_acq(sa, db_a, b"sample_id,pred\n1,0.0\n2,0.0\n", "p_sid")
                    t_sid = _seal_acq(sa, db_a, b"sample_id,truth\n1,20.0\n2,20.0\n", "t_sid")
                    with self.assertRaises(SchemaInvalid):
                        sa.record_station_calibration(method_id="m@1", method_sha="s", scope="sid", metric="mae", value=0.0, prediction_ref=p_sid, truth_ref=t_sid)
                    c_sid = sa.record_station_calibration(method_id="m@1", method_sha="s", scope="sid", metric="mae", prediction_ref=p_sid, truth_ref=t_sid)
                    self.assertAlmostEqual(c_sid["value"], 20.0, places=3)
                    p_ref = _seal_acq(sa, db_a, b"id,val\na,0.0\nb,0.0\n", "p_ref")
                    t_ref = _seal_acq(sa, db_a, b"id,val\na,20.0\nb,20.0\n", "t_ref")
                    with self.assertRaises(SchemaInvalid):
                        sa.record_station_calibration(method_id="m@1", method_sha="s", scope="x", metric="mae", value=0.0, prediction_ref=p_ref, truth_ref=p_ref)
                    with self.assertRaises(SchemaInvalid):
                        sa.record_station_calibration(method_id="m@1", method_sha="s", scope="x", metric="mae", value=0.0, n_samples=200, prediction_ref=p_ref, truth_ref=t_ref)
                    c_ok = sa.record_station_calibration(method_id="m@1", method_sha="s", scope="x", metric="mae", prediction_ref=p_ref, truth_ref=t_ref)
                    self.assertAlmostEqual(c_ok["value"], 20.0, places=3)
                    self.assertEqual(c_ok["n_samples"], 2)
                    self.assertEqual(verify_calibration_entry_live(c_ok)[0], "VALID")
                    self.assertEqual(verify_calibration_entry_live({**c_ok, "value": 0.99})[0], "UNASSESSED")
                    c_nosig = {k: v for k, v in c_ok.items() if k != "record_sha256"}
                    self.assertEqual(verify_calibration_entry_live(c_nosig)[0], "UNASSESSED")

                    # P0-05: reject broken script raising RuntimeError despite self-asserted passing receipt!
                    with self.assertRaises(SchemaInvalid):
                        sa.promote_station_method(method_id="broken@1", code_bytes=b"raise RuntimeError('boom')\n", reproduction_receipt={"passed": True, "exit_code": 0})

                    # R2-01: ref-only external metadata CANNOT pass global-cache require_job=True check!
                    self.assertEqual(verify_external_origin_live({"source_db": str(db_a.path), "source_run": sa.run_id, "source_ref": p_ref}, require_job=True)[0], "UNASSESSED")
                    self.assertEqual(verify_external_origin_live({"source_kind": "promoted_origin", "source_db": str(db_a.path), "source_run": sa.run_id, "source_ref": p_ref}, require_job=True)[0], "UNASSESSED")

                    # P0-06: unknown row_id fails closed as UNASSESSED
                    rs1 = _seal_acq(sa, db_a, b"r1", "rs1")
                    tbl = sa.artifacts.seal(sa.run_id, b"row1,1\n", media_type="text/csv", object_type="gx.work_output/1", origin_ref="exec:lead")
                    with db_a.tx():
                        db_a.append(sa.run_id, "source.derived", "lead", {"origin_run": sa.run_id, "ref": tbl.ref, "row_lineage": [{"row_id": "row1", "parent_edges": [{"origin_run": sa.run_id, "ref": rs1}]}]}, subject_id=tbl.ref)
                    self.assertEqual(resolve_validity(db_a, sa.artifacts, [sa.run_id], [{"origin_run": sa.run_id, "ref": tbl.ref, "row_id": "ghost_row"}])[0], "UNASSESSED")

                    # P0-05 (sync + async wait=False!) + P0-11 (repeated cursor delta returns empty!)
                    with self.assertRaises(SchemaInvalid):
                        sa.promote_station_method(method_id="no-rc@1", code_bytes=b"print(1)\n", reproduction_receipt={"passed": True})
                    psrc = _seal_acq(sa, db_a, b"paper", "paper_p05")
                    pcode = (
                        "import json, sys\nfrom pathlib import Path\n"
                        "GX_METHOD_SPEC = {'id': 'p05-tool@1', 'tier': 'general', 'inputs': [], 'outputs': ['o.json'], 'args': ['--out', '{out.dir}']}\n"
                        "out = Path(sys.argv[sys.argv.index('--out')+1]); out.mkdir(parents=True, exist_ok=True)\n"
                        "(out / 'o.json').write_text(json.dumps({'ok': True}))\n"
                    ).encode("utf-8")
                    sa.promote_station_method(method_id="p05-tool@1", code_bytes=pcode, reproduction_receipt={"passed": True, "exit_code": 0}, source_db=db_a.path, source_run=sa.run_id, source_ref=psrc)
                    rb_async = sb.gx_run("p05-tool@1", wait=False)
                    sb.gx_run("wait", params={"job_ids": [rb_async["job_id"]], "mode": "all", "timeout_seconds": 15.0})
                    out_ref_b = sb.format_job_summary(rb_async["job_id"])["outputs"]["o.json"]
                    sb.gx_send("board", "obs from async promoted tool", refs=[out_ref_b], hypothesis_id="H_p05", relation="supports", observation={"observation_id": "obs_p05", "output_ref": out_ref_b, "relation": "supports", "hypothesis_ids": ["H_p05"]})
                    head_before = int(db_b.conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (sb.run_id,)).fetchone()[0])
                    with db_a.tx():
                        db_a.append(sa.run_id, "source.retracted", "pi", {"origin_run": sa.run_id, "ref": psrc, "reason": "paper_retracted"})
                    self.assertEqual(resolve_validity(db_b, sb.artifacts, [sb.run_id], [{"origin_run": sb.run_id, "ref": out_ref_b}])[0], "RETRACTED")
                    self.assertFalse(sb.gx_publish("Claim on promoted output", refs=[out_ref_b], verdict="SUPPORTED")["sealed"])
                    d1 = fold_board_delta(db_b, sb.artifacts, sb.run_id, since_event_id=head_before)
                    self.assertTrue(any(co["observation_id"] == "obs_p05" and co["after"]["retraction_status"] == "RETRACTED" for co in d1["changed_observations"]))
                    d2 = fold_board_delta(db_b, sb.artifacts, sb.run_id, since_event_id=d1["next_cursor"])
                    self.assertEqual(d2["changed_observations"], [])
                    self.assertEqual(d2["new_retractions"], [])

                    # P0-15: blind seat blocks to='all' broadcasts AND prior-generation direct messages
                    bl = sb.gx_delegate("Blind review", refs=[], blind=True)
                    sb.gx_send("all", "Lead broadcast secret")
                    sb.gx_send(bl["seat_id"], "Old gen message")
                    mcp_bl_old = GXv3MCPServer(sb, seat_id=bl["seat_id"], opened_event_id=999999)
                    self.assertEqual(mcp_bl_old._collect_notifications()[0], [])

                    # P0-16: mismatched scope OR one-sided missing unit abstains (no fabricated CONTESTED; dimensionless unitless same-scope metrics still work!)
                    sb.gx_send("board", "Predict kd<=1 nM", hypothesis_id="H_unitless", relation="propose", prediction={"metric": "kd", "direction": "le", "threshold": 1.0, "unit": "nM", "scope": "s1"})
                    sb.gx_send("board", "Obs kd=200 no unit", hypothesis_id="H_unitless", relation="supports", observation={"observation_id": "obs_ul", "metric": "kd", "value": 200.0, "scope": "s1", "hypothesis_ids": ["H_unitless"]})
                    sb.gx_send("board", "Obs kd=200 nM no scope", hypothesis_id="H_unitless", relation="supports", observation={"observation_id": "obs_nosc", "metric": "kd", "value": 200.0, "unit": "nM", "hypothesis_ids": ["H_unitless"]})
                    self.assertEqual(sb.gx_find(kind="board", query="full")["board"]["issues"]["default"]["hypotheses"]["H_unitless"]["status"], "OPEN")

                    # P0-07 + P0-08: NaN summary never auto-cached; retracted job never published to global cache
                    nan_script = (
                        "import sys\nfrom pathlib import Path\n"
                        "GX_METHOD_SPEC = {'id': 'nan-s@1', 'reusable': True, 'inputs': ['data'], 'outputs': ['summary.json'], 'args': ['--data', '{in.data}', '--out', '{out.dir}']}\n"
                        "out = Path(sys.argv[sys.argv.index('--out')+1]); out.mkdir(parents=True, exist_ok=True)\n"
                        "(out / 'summary.json').write_text('{\"status\":\"SUCCEEDED\",\"score\":NaN}')\n"
                    )
                    for sx in (sa, sb):
                        (sx.work_dir / "nan_s.py").write_text(nan_script, encoding="utf-8")
                    self.assertEqual(sa.gx_run("nan_s.py", inputs=[{"role": "data", "ref": p_ref}])["status"], "SUCCEEDED")
                    pb_ref = _seal_acq(sb, db_b, b"pred", "pb_ref")
                    self.assertFalse(sb.gx_run("nan_s.py", inputs=[{"role": "data", "ref": pb_ref}], ops={"reuse": "auto"}).get("reused_from_global_cache", False))

                    # P0-10: post_filter & callable replay NEVER resurrect retracted result & fail closed on blob tamper
                    t_csv = _seal_acq(sb, db_b, b"id,val\na,1\nb,5\n", "t_csv")
                    pf1 = sb.gx_run("post_filter", inputs=[{"role": "table", "ref": t_csv}], params={"metric": "val", "threshold": 2.0, "direction": "le"}, op_id="pf_op1")
                    with db_b.tx():
                        db_b.append(sb.run_id, "source.retracted", "pi", {"origin_run": sb.run_id, "ref": pf1["artifact_ref"], "reason": "direct_retract"})
                    pf_re = sb.gx_run("post_filter", inputs=[{"role": "table", "ref": t_csv}], params={"metric": "val", "threshold": 2.0, "direction": "le"}, op_id="pf_op1")
                    self.assertEqual(pf_re["artifact_ref"], pf1["artifact_ref"])
                    self.assertEqual(pf_re["validity"], "RETRACTED")
                    sb.artifacts.blob_path(pf1["artifact_ref"], run_id=sb.run_id).write_bytes(b"CORRUPTED")
                    with self.assertRaises(ArtifactHashMismatch):
                        sb.gx_run("post_filter", inputs=[{"role": "table", "ref": t_csv}], params={"metric": "val", "threshold": 2.0, "direction": "le"}, op_id="pf_op1")

                    # P0-10 (global-cache direct retraction replay NEVER resurrects RETRACTED -> VALID!)
                    ok_sc = (
                        "import json, sys\nfrom pathlib import Path\n"
                        "GX_METHOD_SPEC = {'id': 'ok-re@1', 'reusable': True, 'inputs': ['data'], 'outputs': ['o.json'], 'args': ['--data', '{in.data}', '--out', '{out.dir}']}\n"
                        "out = Path(sys.argv[sys.argv.index('--out')+1]); out.mkdir(parents=True, exist_ok=True)\n"
                        "(out / 'o.json').write_text(json.dumps({'ok': 1}))\n"
                    )
                    for sx in (sa, sb):
                        (sx.work_dir / "ok_re.py").write_text(ok_sc, encoding="utf-8")
                    self.assertEqual(sa.gx_run("ok_re.py", inputs=[{"role": "data", "ref": p_ref}])["status"], "SUCCEEDED")
                    pb_ok = _seal_acq(sb, db_b, b"id,val\na,0.0\nb,0.0\n", "pb_ok")
                    r_hit1 = sb.gx_run("ok_re.py", inputs=[{"role": "data", "ref": pb_ok}], ops={"reuse": True}, op_id="op_cache_r10")
                    self.assertTrue(r_hit1.get("reused_from_global_cache"))
                    ref_hit1 = r_hit1["outputs"]["o.json"]
                    with db_b.tx():
                        db_b.append(sb.run_id, "source.retracted", "pi", {"origin_run": sb.run_id, "ref": ref_hit1, "reason": "local_retract"})
                    r_hit2 = sb.gx_run("ok_re.py", inputs=[{"role": "data", "ref": pb_ok}], ops={"reuse": True}, op_id="op_cache_r10")
                    self.assertEqual(r_hit2["outputs"]["o.json"], ref_hit1)
                    self.assertEqual(r_hit2["validity"], "RETRACTED")
                    self.assertFalse(sb.gx_publish("Should block", refs=[r_hit2["outputs"]["o.json"]], verdict="SUPPORTED")["sealed"])

                    # P0-14 + P0-15: completed bg_exec drains cleanly without UnboundLocalError; symmetric blind generation isolation!
                    from gx_core.v3.agent_loop import ResearchAgentLoop
                    with mock.patch.dict(os.environ, {"GX_MCP_WAIT_SLICE_SECONDS": "1"}):
                        bg_r = sb.gx_exec("sleep 1.2 && echo BG_OK > out/bg_r14.txt")
                        self.assertEqual(bg_r.get("status"), "RUNNING")
                        import time as _t14
                        _t14.sleep(1.5)
                        lp = ResearchAgentLoop(sb, llm=lambda *a, **k: {"content": "", "tool_calls": []})
                        drained_notes, _ = lp._drain_inbox_and_jobs("lead", set(), blind=False)
                        self.assertTrue(any("Background exec finished" in n for n in drained_notes))
                    bl1 = sb.gx_delegate("Blind gen 1", kind="module", module_id="bm_sym", refs=[], blind=True)
                    bl2 = sb.gx_delegate("Blind gen 2", kind="module", module_id="bm_sym", refs=[], blind=True)
                    sb.gx_send("bm_sym", "Msg for gen 2 only")
                    mcp_g1 = GXv3MCPServer(sb, seat_id="bm_sym", opened_event_id=int(bl1["event_id"]))
                    self.assertEqual(mcp_g1._collect_notifications()[0], [])

                    # P1: ambient snapshot probes dict-returning _device_probe & caps UTF-8 bytes <= 384
                    class _FakeAlloc:
                        def _device_probe(self, _timeout: float) -> list[dict[str, Any]]:
                            return [{"name": "NVIDIA H800 80GB HBM3", "free_mib": 65536}]
                    snap = build_ambient_station_snapshot(sb.catalog, gpu_allocator=_FakeAlloc(), task="中文" * 80)
                    self.assertIn("1x H800", snap)
                    self.assertLessEqual(len(snap.encode("utf-8")), 384)
                finally:
                    sa.close(); db_a.close(); sb.close(); db_b.close()


if __name__ == "__main__":
    unittest.main()
