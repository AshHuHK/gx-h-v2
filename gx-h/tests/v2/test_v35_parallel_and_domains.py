"""Tests for GX v3.5: Trustworthy Reuse, Zero-Bio Core, Parallel Queue/Wait/Variants, Divergence & Non-Bio Pack."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import random
import sys
import tempfile
import unittest

HARNESS_ROOT = Path(__file__).resolve().parents[2]
if str(HARNESS_ROOT) not in sys.path:
    sys.path.insert(0, str(HARNESS_ROOT))

from gx_core.errors import ResourceDenied
from gx_core.v3.catalog import UnifiedCatalog
from gx_core.v3.cli import open_v3_workspace
from gx_core.v3.session import resident_tool_schemas


class TestV35ParallelAndDomains(unittest.TestCase):
    def test_01_zero_bio_leaks_and_schema_budget(self) -> None:
        schemas = resident_tool_schemas(blind=False)
        self.assertEqual(len(schemas), 7)
        raw = json.dumps(schemas, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.assertLessEqual(len(raw), 2910, f"LEAD_TOOLS exceeded 2910 B: {len(raw)}")
        run_desc = next(s["description"] for s in schemas if s["name"] == "gx_run")
        self.assertIn("wait", run_desc)

        v3_dir = HARNESS_ROOT / "gx_core" / "v3"
        forbidden = ("af3-fold", "modelSeeds", "chemical/x-mmcif", "chemical/x-pdb", "bio.structure/1", 'endswith("ase")', "direct_bio_libraries.json")
        for p in sorted(v3_dir.glob("*.py")):
            txt = p.read_text(encoding="utf-8")
            for tok in forbidden:
                self.assertNotIn(tok, txt, f"Bio leak {tok!r} still present in {p.name}")

    def test_02_helper_dependency_hash_invalidates_stale_cache_and_async_writethrough(self) -> None:
        """Reproduces Brain B's 63-vs-64 helper-edit bug AND Brain C's async wait=False global cache miss."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gcache = root / "gcache"
            old_gc = os.environ.get("GX_GLOBAL_CACHE")
            os.environ["GX_GLOBAL_CACHE"] = str(gcache)
            try:
                helper_p = root / "helper_math.py"
                helper_p.write_text("OFFSET = 0\ndef calc(x, s): return x * s + OFFSET\n", encoding="utf-8")
                prim_p = root / "dep_prim.py"
                prim_p.write_text(
                    "import argparse, json\nfrom pathlib import Path\nimport helper_math\n"
                    "GX_METHOD_SPEC = {'id': 'dep-prim@1', 'tier': 'general', 'inputs': [{'role': 'data', 'required': True}], "
                    "'outputs': [{'name': 'out.json'}], 'parameter_defaults': {'scale': 3}, 'reusable': True}\n"
                    "ap = argparse.ArgumentParser(); ap.add_argument('--data', type=Path); ap.add_argument('--scale', type=int); ap.add_argument('--out', type=Path)\n"
                    "a = ap.parse_args(); a.out.mkdir(parents=True, exist_ok=True)\n"
                    "v = helper_math.calc(int(a.data.read_text().strip()), a.scale)\n"
                    "(a.out / 'out.json').write_text(json.dumps({'result': v, 'gx_metrics': {'result': v}}))\n",
                    encoding="utf-8",
                )

                # 1. Run ASYNC (wait=False) in proj1 -> wait via gx_run(method='wait') -> MUST write through to GX_GLOBAL_CACHE!
                s1, rid1 = open_v3_workspace(root / "p1", gpu_slots_db=root / "g1.db")
                try:
                    (s1.work_dir / "x.txt").write_text("21", encoding="utf-8")
                    r_async = s1.gx_run(str(prim_p), inputs=[{"role": "data", "path": str(s1.work_dir / "x.txt")}], params={"scale": 3}, wait=False)
                    self.assertIn(r_async["status"], ("CREATED", "RUNNING", "SUCCEEDED"))
                    w = s1.gx_run("wait", params={"job_ids": [r_async["job_id"]], "mode": "all", "timeout_seconds": 30})
                    self.assertEqual(w["woke_reason"], "completed")
                    self.assertEqual(w["jobs"][r_async["job_id"]]["status"], "SUCCEEDED")
                finally:
                    s1.close(); s1.store.close()

                # 2. Separate proj2 with unchanged helper -> INSTANT global cache HIT (63)!
                s2, rid2 = open_v3_workspace(root / "p2", gpu_slots_db=root / "g2.db")
                try:
                    (s2.work_dir / "x.txt").write_text("21", encoding="utf-8")
                    r_hit = s2.gx_run(str(prim_p), inputs=[{"role": "data", "path": str(s2.work_dir / "x.txt")}], params={"scale": 3}, ops={"reuse": True})
                    self.assertTrue(r_hit.get("reused_from_global_cache"))
                    self.assertEqual(s2.artifacts.read_json(r_hit["outputs"]["out.json"], run_id=rid2)["result"], 63)
                finally:
                    s2.close(); s2.store.close()

                # 3. Edit ONLY helper_math.py (OFFSET=1), entry script UNTOUCHED -> MUST MISS stale cache and return 64!
                helper_p.write_text("OFFSET = 1\ndef calc(x, s): return x * s + OFFSET\n", encoding="utf-8")
                s3, rid3 = open_v3_workspace(root / "p3", gpu_slots_db=root / "g3.db")
                try:
                    (s3.work_dir / "x.txt").write_text("21", encoding="utf-8")
                    r_fresh = s3.gx_run(str(prim_p), inputs=[{"role": "data", "path": str(s3.work_dir / "x.txt")}], params={"scale": 3}, ops={"reuse": True})
                    self.assertFalse(r_fresh.get("reused"))
                    self.assertEqual(s3.artifacts.read_json(r_fresh["outputs"]["out.json"], run_id=rid3)["result"], 64)
                finally:
                    s3.close(); s3.store.close()
            finally:
                if old_gc is None:
                    os.environ.pop("GX_GLOBAL_CACHE", None)
                else:
                    os.environ["GX_GLOBAL_CACHE"] = old_gc

    def test_03_local_queue_variants_board_notes_and_divergence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            s, rid = open_v3_workspace(root / "proj", gpu_slots_db=root / "gpu.db")
            try:
                # 1. Free-form board notes MUST stay visible on gx_find(kind='board')
                s.gx_send("board", "Initial hypothesis comparison: model A vs model B on high-order cluster.")
                brd = s.gx_find(kind="board")["board"]
                self.assertEqual(len(brd.get("board_notes") or []), 1)
                self.assertIn("model A vs model B", brd["board_notes"][0]["text"])

                # 2. ops.variants launches parallel branches & gx_find(kind='board', query='compare=...') surfaces divergence!
                scr = s.work_dir / "pred_model.py"
                scr.write_text(
                    "import argparse, csv\nfrom pathlib import Path\n"
                    "GX_METHOD_SPEC = {'id': 'pred-branch@1', 'inputs': [], 'outputs': [{'name': 'pred.csv'}], "
                    "'parameter_defaults': {'bias': 0.0}}\n"
                    "ap = argparse.ArgumentParser(); ap.add_argument('--bias', type=float, default=0.0); ap.add_argument('--out', type=Path)\n"
                    "a = ap.parse_args(); a.out.mkdir(parents=True, exist_ok=True)\n"
                    "with (a.out / 'pred.csv').open('w', newline='') as f:\n"
                    "    w = csv.writer(f); w.writerow(['variant_id', 'pred_ddg_kcal'])\n"
                    "    w.writerow(['v1', 0.5 + a.bias * 0.1])\n"
                    "    w.writerow(['v2', -1.0 + a.bias * 2.5])\n",
                    encoding="utf-8",
                )
                vres = s.gx_run(
                    str(scr),
                    ops={"variants": [{"label": "m_a", "params": {"bias": 0.0}}, {"label": "m_b", "params": {"bias": 1.0}}]},
                )
                self.assertEqual(vres["kind"], "variants")
                jids = [b["job_id"] for b in vres["branches"]]
                self.assertEqual(len(jids), 2)
                wres = s.gx_run("wait", params={"job_ids": jids, "mode": "all", "timeout_seconds": 30})
                self.assertEqual(wres["woke_reason"], "completed")
                ref_a = wres["jobs"][jids[0]]["outputs"]["pred.csv"]
                ref_b = wres["jobs"][jids[1]]["outputs"]["pred.csv"]
                cmp = s.gx_find(kind="board", query=f"compare=m_a:{ref_a},m_b:{ref_b}")["comparison"]
                self.assertEqual(cmp["n_shared"], 2)
                self.assertEqual(cmp["n_sign_flips"], 1)
                self.assertEqual(cmp["top_divergent"][0]["id"], "v2")
                self.assertAlmostEqual(cmp["top_divergent"][0]["spread"], 2.5, places=3)

                # 3. Local queue: transient gpu_slots_full returns QUEUED cleanly, then wait() pumps & finishes it!
                orig_launch = s._launch_with_cpu_spread
                calls = {"n": 0}

                def _flaky_launch(jid_arg: str, cpu_t: int):
                    calls["n"] += 1
                    if calls["n"] == 1:
                        raise ResourceDenied("GPU busy", details={"rule": "gpu_slots_full"})
                    return orig_launch(jid_arg, cpu_t)

                s._launch_with_cpu_spread = _flaky_launch  # type: ignore[method-assign]
                qres = s.gx_run(str(scr), params={"bias": 0.2}, wait=False)
                self.assertEqual(qres["status"], "QUEUED")
                self.assertEqual(qres["queued_reason"], "gpu_slots_full")
                w_q = s.gx_run("wait", params={"job_ids": [qres["job_id"]], "mode": "all", "timeout_seconds": 30})
                self.assertEqual(w_q["jobs"][qres["job_id"]]["status"], "SUCCEEDED")
            finally:
                s.close(); s.store.close()

    def test_04_non_bio_astro_domain_pack_and_open_world_primitives(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cat = UnifiedCatalog(load_installed=True, work_dir=root)
            cat._ensure_installed()
            for mid in ("lit-search@1", "data-query@1", "astro-periodogram@1"):
                self.assertIn(mid, cat._methods)
                self.assertEqual(cat._methods[mid].tier, "general")
            self.assertFalse(cat._methods["lit-search@1"].reusable)
            self.assertFalse(cat._methods["data-query@1"].reusable)

            # Bilingual non-bio discovery via astro.json
            hits_zh = [it["id"] for it in cat.search(query="光变 周期", limit=8)]
            self.assertIn("astro-periodogram@1", hits_zh[:5])
            hits_lit = [it["id"] for it in cat.search(query="paper literature openalex pubmed", limit=8)]
            self.assertIn("lit-search@1", hits_lit[:5])

            # Real non-bio execution: recover P=3.70 d from noisy light curve with 1-day observing gaps
            s, rid = open_v3_workspace(root / "astro_proj", gpu_slots_db=root / "gpu.db")
            try:
                self.assertEqual(s._resolve_fetch_url("simbad:M31"), "https://simbad.cds.unistra.fr/simbad/sim-id?output.format=ASCII&Ident=M31")
                rng = random.Random(7)
                lines = ["time,flux,flux_err"]
                true_p = 3.70
                for day in range(40):
                    for k in range(4):
                        t = day + 0.05 + 0.08 * k + rng.uniform(-0.01, 0.01)  # nightly cadence -> 1d alias!
                        y = 1.0 + 0.15 * math.sin(2.0 * math.pi * t / true_p) + rng.gauss(0.0, 0.03)
                        lines.append(f"{t:.5f},{y:.5f},0.03")
                lc_p = s.work_dir / "target.lc"
                lc_p.write_text("\n".join(lines) + "\n", encoding="utf-8")
                res = s.gx_run("astro-periodogram@1", inputs=[{"role": "lightcurve", "path": str(lc_p)}], params={"min_period": 0.5, "max_period": 20.0, "n_bootstrap": 40})
                self.assertEqual(res["status"], "SUCCEEDED")
                mp = res.get("metrics_preview") or {}
                self.assertLess(abs(float(mp["best_period"]) - true_p), 0.06, f"period mismatch: {mp}")
                self.assertLess(float(mp["bootstrap_fap"]), 0.05)
                sdoc = s.artifacts.read_json(res["outputs"]["summary.json"], run_id=rid)
                self.assertTrue(any(pk.get("is_alias_of_top") for pk in sdoc["top_peaks"][1:]))
            finally:
                s.close(); s.store.close()

    def test_05_codex_review_closures_real_allocator_queue_pkg_deps_compare_and_nan(self) -> None:
        """Locks down all 11 Codex v3.5 review findings: real SUBMITTING->CREATED requeue, pkg deps+snapshot, MIME sniff, compare units/NaN, wait None/reopen, astro NaN."""
        from gx_core.v3.catalog import load_python_script_spec
        from gx_core.v3.evidence import compare_prediction_tables

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Real Stage-0 SUBMITTING -> ResourceDenied(gpu_slots_full) -> requeue CREATED -> reconcile does NOT fail -> pump SUCCEEDS!
            s, rid = open_v3_workspace(root / "q_proj", gpu_slots_db=root / "gpu.db")
            try:
                scr = s.work_dir / "gpu_stub.py"
                scr.write_text(
                    "import argparse, json\nfrom pathlib import Path\n"
                    "ap = argparse.ArgumentParser(); ap.add_argument('--out', type=Path)\n"
                    "a = ap.parse_args(); a.out.mkdir(parents=True, exist_ok=True)\n"
                    "(a.out / 'ok.json').write_text(json.dumps({'ok': True}))\n",
                    encoding="utf-8",
                )
                orig_acq = s.engine.gpu_allocator.acquire
                acq_calls = {"n": 0}

                def _busy_once(*args, **kwargs):
                    acq_calls["n"] += 1
                    if acq_calls["n"] == 1:
                        raise ResourceDenied("GPU busy", details={"rule": "gpu_slots_full"})
                    return orig_acq(*args, **kwargs)

                s.engine.gpu_allocator.acquire = _busy_once  # type: ignore[method-assign]
                # First call transitions Stage-0 CREATED -> SUBMITTING -> acquire raises ResourceDenied -> requeued to CREATED!
                qres = s.gx_run(str(scr), ops={"gpu_mib": 1024}, wait=False)
                self.assertEqual(qres["status"], "QUEUED")
                jid = qres["job_id"]
                st_after_q = s.store.conn.execute("SELECT status FROM jobs WHERE job_id=?", (jid,)).fetchone()["status"]
                self.assertEqual(st_after_q, "CREATED")
                # Stage-0 reconcile alone must NOT fail the queued job!
                s.engine.reconcile(run_id=rid)
                self.assertEqual(s.store.conn.execute("SELECT status FROM jobs WHERE job_id=?", (jid,)).fetchone()["status"], "CREATED")
                # wait() pumps CREATED -> RUNNING -> SUCCEEDED! Also verify [None, jid] doesn't hang!
                wres = s.gx_run("wait", params={"job_ids": [None, jid], "mode": "all", "timeout_seconds": 30})
                self.assertEqual(wres["woke_reason"], "completed")
                self.assertEqual(wres["jobs"][jid]["status"], "SUCCEEDED")
                s.engine.gpu_allocator.acquire = orig_acq  # type: ignore[method-assign]

                # 2. Text/plain mmCIF blob sniffs as .cif (NOT hijacked to .lc by astro.json!)
                cif_art = s.artifacts.seal(rid, b"data_demo\n#\n", media_type="text/plain")
                bspec = load_python_script_spec(HARNESS_ROOT / "gx_libs" / "methods" / "bio" / "bio_physics_energy.py")
                bcall = bspec.to_bound_call(
                    run_id=rid, op_id="sniff_chk", edges=[{"role": "structure", "ref": cif_art.ref}],
                    params={}, ops={}, artifacts=s.artifacts, store=s.store, budget_ref="default",
                )
                self.assertEqual(bcall.inputs[0].output, "structure.cif")

                # 3. Package helper import (`from helpers.math import VAL`) changes hash AND executes from immutable snapshot!
                pkg = s.work_dir / "helpers"
                pkg.mkdir(parents=True, exist_ok=True)
                (pkg / "__init__.py").write_text("", encoding="utf-8")
                (pkg / "math_mod.py").write_text("VAL = 10\n", encoding="utf-8")
                pscr = s.work_dir / "use_pkg.py"
                pscr.write_text(
                    "import argparse, json\nfrom pathlib import Path\nfrom helpers.math_mod import VAL\n"
                    "GX_METHOD_SPEC = {'id': 'use-pkg@1', 'inputs': [], 'outputs': [{'name': 'o.json'}], 'reusable': True}\n"
                    "ap = argparse.ArgumentParser(); ap.add_argument('--out', type=Path); a = ap.parse_args()\n"
                    "a.out.mkdir(parents=True, exist_ok=True); (a.out / 'o.json').write_text(json.dumps({'v': VAL}))\n",
                    encoding="utf-8",
                )
                sp1 = load_python_script_spec(pscr)
                self.assertIn("helpers/math_mod.py", sp1.local_deps)
                c1 = sp1.to_bound_call(run_id=rid, op_id="pkg1", edges=[], params={}, ops={}, artifacts=s.artifacts, store=s.store, budget_ref="default")
                # Mutate live helper BEFORE running c1's snapshotted entry_script!
                (pkg / "math_mod.py").write_text("VAL = 99\n", encoding="utf-8")
                sp2 = load_python_script_spec(pscr)
                self.assertNotEqual(sp1.code_closure, sp2.code_closure)
                self.assertNotEqual(sp1.package_sha, sp2.package_sha)
                # Executing snapshotted c1 via engine still sees VAL=10!
                j_snap = s.engine.submit(c1)
                s.engine.launch(j_snap["job_id"])
                s.engine.wait(j_snap["job_id"], timeout_seconds=20)
                snap_out = s.artifacts.read_json(s.format_job_summary(j_snap["job_id"])["outputs"]["o.json"], run_id=rid)
                self.assertEqual(snap_out["v"], 10)

                # 4. compare_prediction_tables: missing value omitted (not reading n=120), unit mismatch caught, tiny sign flip preserved!
                c_miss = compare_prediction_tables({
                    "a": [{"id": "x1", "pred": "", "n": 120}, {"id": "x2", "pred": 1e-7, "n": 10}],
                    "b": [{"id": "x1", "pred": -1.0, "n": 120}, {"id": "x2", "pred": -1e-7, "n": 10}],
                })
                self.assertEqual(c_miss["n_shared"], 1)
                self.assertEqual(c_miss["top_divergent"][0]["id"], "x2")
                self.assertTrue(c_miss["top_divergent"][0]["sign_flip"])
                c_unit = compare_prediction_tables({
                    "a": [{"variant_id": "v1", "pred_ddg_kcal": 1.0}],
                    "b": [{"variant_id": "v1", "ddg_bind_reu": 7.0}],
                })
                self.assertTrue(c_unit.get("unit_mismatch"))
                self.assertEqual(c_unit["top_divergent"], [])
                c_metric = compare_prediction_tables({
                    "a": [{"variant_id": "v1", "ddg_bind_reu": 1.0}],
                    "b": [{"variant_id": "v1", "dg_separated": -20.0}],
                })
                self.assertTrue(c_metric.get("unit_mismatch"))
                self.assertEqual(c_metric["top_divergent"], [])
                # Plain (non-spec) script also captures local_deps & executes from immutable snapshot!
                plain_pkg = s.work_dir / "plain_use_pkg.py"
                plain_pkg.write_text(
                    "import json\nfrom pathlib import Path\nimport os\nfrom helpers.math_mod import VAL\n"
                    "(Path(os.environ['GX_OUT_DIR']) / 'o.json').write_text(json.dumps({'v': VAL}))\n",
                    encoding="utf-8",
                )
                psp = load_python_script_spec(plain_pkg)
                self.assertIn("helpers/math_mod.py", psp.local_deps)
                self.assertIn("helpers/math_mod.py", psp.local_dep_bytes)

                # 5. astro-periodogram@1 with NaN flux does NOT fabricate FAP=0.0099!
                bad_lc = s.work_dir / "nan.lc"
                bad_lc.write_text("time,flux,flux_err\n0.0,1.0,0.1\n1.0,nan,0.1\n2.0,1.2,0.1\n", encoding="utf-8")
                r_nan = s.gx_run("astro-periodogram@1", inputs=[{"role": "lightcurve", "path": str(bad_lc)}])
                self.assertEqual(r_nan["status"], "SUCCEEDED")
                s_nan = s.artifacts.read_json(r_nan["outputs"]["summary.json"], run_id=rid)
                self.assertEqual(s_nan["status"], "insufficient_valid_data")
                self.assertEqual(s_nan["n_dropped_nonfinite"], 1)
            finally:
                s.close(); s.store.close()


if __name__ == "__main__":
    unittest.main()
