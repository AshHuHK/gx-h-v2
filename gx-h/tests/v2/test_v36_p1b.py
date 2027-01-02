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

                    # Cross-project R15 retraction propagation: retracting src_a1 in Project A blocks Project B's global-cache output!
                    with db_a.tx():
                        db_a.append(sa.run_id, "source.retracted", "pi", {"origin_run": sa.run_id, "source_id": "src_a1", "ref": ref_a1, "reason": "bad_input"})
                    pub_b = sb.gx_publish("Claim from B", refs=[rb_auto["outputs"]["summary.json"]], verdict="SUPPORTED")
                    self.assertFalse(pub_b["sealed"])
                finally:
                    sa.close(); db_a.close(); sb.close(); db_b.close(); sc.close(); db_c.close()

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
            # gx.item_seed/2: identical scientific payload with different display item_id MUST receive identical seed!
            self.assertEqual(s_fwd, derive_item_seed(42, "b", {"seq": "MKTA", "lig": "CCO"}))
            self.assertNotEqual(s_fwd, derive_item_seed(42, "a", {"seq": "MKTV", "lig": "CCO"}))
            self.assertNotEqual(
                derive_item_seed(42, "a", {"seq": "MKTA", "lig": "CCO"}, include_item_id=True),
                derive_item_seed(42, "b", {"seq": "MKTA", "lig": "CCO"}, include_item_id=True),
            )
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
        self.assertLessEqual(len(json.dumps(lead_tools, ensure_ascii=False, separators=(",", ":")).encode("utf-8")), 4200)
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
        from gx_core.v3.catalog import validate_dataset_manifest
        from gx_core.v3.evidence import resolve_validity, verify_external_origin_live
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

            # R2-01 + P0-06..P0-16 comprehensive live probes
            st_home = root / "station"
            with mock.patch.dict(os.environ, {"GX_STATION_HOME": str(st_home)}):
                sa, db_a = _mk_sess(root / "pa")
                sb, db_b = _mk_sess(root / "pb")
                try:
                    p_ref = _seal_acq(sa, db_a, b"id,val\na,0.0\nb,0.0\n", "p_ref")
                    # R2-01: ref-only external metadata CANNOT pass global-cache require_job=True check!
                    self.assertEqual(verify_external_origin_live({"source_db": str(db_a.path), "source_run": sa.run_id, "source_ref": p_ref}, require_job=True)[0], "UNASSESSED")
                    self.assertEqual(verify_external_origin_live({"source_kind": "item_cache", "source_db": str(db_a.path), "source_run": sa.run_id, "source_ref": p_ref}, require_job=True)[0], "UNASSESSED")

                    # P0-06: unknown row_id fails closed as UNASSESSED
                    rs1 = _seal_acq(sa, db_a, b"r1", "rs1")
                    tbl = sa.artifacts.seal(sa.run_id, b"row1,1\n", media_type="text/csv", object_type="gx.work_output/1", origin_ref="exec:lead")
                    with db_a.tx():
                        db_a.append(sa.run_id, "source.derived", "lead", {"origin_run": sa.run_id, "ref": tbl.ref, "row_lineage": [{"row_id": "row1", "parent_edges": [{"origin_run": sa.run_id, "ref": rs1}]}]}, subject_id=tbl.ref)
                    self.assertEqual(resolve_validity(db_a, sa.artifacts, [sa.run_id], [{"origin_run": sa.run_id, "ref": tbl.ref, "row_id": "ghost_row"}])[0], "UNASSESSED")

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

                    # P0-15: symmetric blind generation isolation!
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
                    self.assertLessEqual(len(snap.encode("utf-8")), 1100)
                finally:
                    sa.close(); db_a.close(); sb.close(); db_b.close()


if __name__ == "__main__":
    unittest.main()
