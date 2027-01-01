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
        self.assertLessEqual(len(raw), 4200, f"LEAD_TOOLS exceeded 4200 B: {len(raw)}")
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

                # 2. Native parallel gx_run(wait=False) + gx_run('wait', mode='all') completes both branches cleanly!
                scr = s.work_dir / "pred_model.py"
                scr.write_text(
                    "import argparse, csv\nfrom pathlib import Path\n"
                    "GX_METHOD_SPEC = {'id': 'pred-branch@1', 'inputs': [], 'outputs': [{'name': 'pred.csv'}], "
                    "'parameter_defaults': {'bias': 0.0}}\n"
                    "ap = argparse.ArgumentParser(); ap.add_argument('--bias', type=float, default=0.0); ap.add_argument('--out', type=Path)\n"
                    "a = ap.parse_args(); a.out.mkdir(parents=True, exist_ok=True)\n"
                    "with (a.out / 'pred.csv').open('w', newline='') as f:\n"
                    "    w = csv.writer(f); w.writerow(['id', 'pred'])\n"
                    "    w.writerow(['v1', 0.5 + a.bias * 0.1])\n"
                    "    w.writerow(['v2', -1.0 + a.bias * 2.5])\n",
                    encoding="utf-8",
                )
                b_a = s.gx_run(str(scr), params={"bias": 0.0}, wait=False)
                b_b = s.gx_run(str(scr), params={"bias": 1.0}, wait=False)
                jids = [b_a["job_id"], b_b["job_id"]]
                wres = s.gx_run("wait", params={"job_ids": jids, "mode": "all", "timeout_seconds": 30})
                self.assertEqual(wres["woke_reason"], "completed")
                self.assertIn("pred.csv", wres["jobs"][jids[0]]["outputs"])
                self.assertIn("pred.csv", wres["jobs"][jids[1]]["outputs"])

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

    def test_04_non_bio_astro_domain_pack_and_fetch_shorthands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cat = UnifiedCatalog(load_installed=True, work_dir=root)
            cat._ensure_library_methods()
            self.assertIn("astro-periodogram@1", cat._methods)
            self.assertEqual(cat._methods["astro-periodogram@1"].tier, "general")
            # Heavy Stage-0 lit-search/data-query job wrappers retired in v3.6 P0 in favor of declarative gx_fetch shorthands!
            self.assertNotIn("lit-search@1", cat._methods)
            self.assertNotIn("data-query@1", cat._methods)

            # Bilingual non-bio discovery via astro.json & GPU-capable general method ranking on 'dock gnina ligand'
            hits_zh = [it["id"] for it in cat.search(query="光变 周期", limit=8)]
            self.assertIn("astro-periodogram@1", hits_zh[:5])
            hits_dock = [it["id"] for it in cat.search(query="dock gnina ligand", limit=5)]
            self.assertEqual(hits_dock[0], "bio-physics-energy@1", f"Expected bio-physics-energy@1 #1, got {hits_dock}")

            # Real non-bio execution: recover P=3.70 d from noisy light curve with 1-day observing gaps + URI shorthands
            s, rid = open_v3_workspace(root / "astro_proj", gpu_slots_db=root / "gpu.db")
            try:
                self.assertEqual(s._resolve_fetch_url("simbad:M31"), "https://simbad.cds.unistra.fr/simbad/sim-id?output.format=ASCII&Ident=M31")
                self.assertIn("europepmc/webservices/rest/search", s._resolve_fetch_url("epmc:ABL1 T315I"))
                self.assertEqual(s._resolve_fetch_url("pmc:PMC6893878"), "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC6893878/fullTextXML")
                self.assertIn("api.openalex.org/works", s._resolve_fetch_url("openalex:imatinib"))
                self.assertIn("chembl/api/data/molecule/search.json", s._resolve_fetch_url("chembl:imatinib"))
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

    def test_05_codex_review_closures_real_allocator_queue_pkg_deps_and_nan(self) -> None:
        """Locks down real SUBMITTING->CREATED requeue, pkg deps+snapshot, MIME sniff, wait None, and astro NaN."""
        from gx_core.v3.catalog import load_python_script_spec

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
                qres = s.gx_run(str(scr), ops={"gpu_mib": 1024}, wait=False)
                self.assertEqual(qres["status"], "QUEUED")
                jid = qres["job_id"]
                st_after_q = s.store.conn.execute("SELECT status FROM jobs WHERE job_id=?", (jid,)).fetchone()["status"]
                self.assertEqual(st_after_q, "CREATED")
                s.engine.reconcile(run_id=rid)
                self.assertEqual(s.store.conn.execute("SELECT status FROM jobs WHERE job_id=?", (jid,)).fetchone()["status"], "CREATED")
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
                (pkg / "math_mod.py").write_text("VAL = 99\n", encoding="utf-8")
                sp2 = load_python_script_spec(pscr)
                self.assertNotEqual(sp1.code_closure, sp2.code_closure)
                self.assertNotEqual(sp1.package_sha, sp2.package_sha)
                j_snap = s.engine.submit(c1)
                s.engine.launch(j_snap["job_id"])
                s.engine.wait(j_snap["job_id"], timeout_seconds=20)
                snap_out = s.artifacts.read_json(s.format_job_summary(j_snap["job_id"])["outputs"]["o.json"], run_id=rid)
                self.assertEqual(snap_out["v"], 10)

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

                # 4. astro-periodogram@1 with NaN flux does NOT fabricate FAP=0.0099!
                bad_lc = s.work_dir / "nan.lc"
                bad_lc.write_text("time,flux,flux_err\n0.0,1.0,0.1\n1.0,nan,0.1\n2.0,1.2,0.1\n", encoding="utf-8")
                r_nan = s.gx_run("astro-periodogram@1", inputs=[{"role": "lightcurve", "path": str(bad_lc)}])
                self.assertEqual(r_nan["status"], "SUCCEEDED")
                s_nan = s.artifacts.read_json(r_nan["outputs"]["summary.json"], run_id=rid)
                self.assertEqual(s_nan["status"], "insufficient_valid_data")
                self.assertEqual(s_nan["n_dropped_nonfinite"], 1)
            finally:
                s.close(); s.store.close()

    def test_06_v36_p0_retraction_resurrection_blind_view_env_unification_and_wait_slice(self) -> None:
        """Locks down all 4 v3.6 P0 Council fixes: cross-project retraction block, persistent blind view, unified Python, MCP <=150s wait slice."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gcache = root / "gcache"
            old_gc = os.environ.get("GX_GLOBAL_CACHE")
            old_sl = os.environ.get("GX_MCP_WAIT_SLICE_SECONDS")
            os.environ["GX_GLOBAL_CACHE"] = str(gcache)
            try:
                # 1. Cross-project retraction resurrection BLOCKED (Brain 1 live repro!)
                prim = root / "calc_p0.py"
                prim.write_text(
                    "import argparse, json\nfrom pathlib import Path\n"
                    "GX_METHOD_SPEC = {'id': 'calc-p0@1', 'inputs': [{'role': 'data', 'required': True}], "
                    "'outputs': [{'name': 'out.json'}], 'parameter_defaults': {'k': 3}, 'reusable': True}\n"
                    "ap = argparse.ArgumentParser(); ap.add_argument('--data', type=Path); ap.add_argument('--k', type=int); ap.add_argument('--out', type=Path)\n"
                    "a = ap.parse_args(); a.out.mkdir(parents=True, exist_ok=True)\n"
                    "v = int(a.data.read_text().strip()) * a.k\n"
                    "(a.out / 'out.json').write_text(json.dumps({'val': v}))\n",
                    encoding="utf-8",
                )
                sA, ridA = open_v3_workspace(root / "projA", gpu_slots_db=root / "gpu.db")
                sB, ridB = open_v3_workspace(root / "projB", gpu_slots_db=root / "gpu.db")
                try:
                    (sA.work_dir / "x.txt").write_text("21\n", encoding="utf-8")
                    (sB.work_dir / "x.txt").write_text("21\n", encoding="utf-8")
                    rA = sA.gx_run(str(prim), inputs=[{"role": "data", "path": "x.txt"}], wait=True)
                    self.assertEqual(rA["status"], "SUCCEEDED")
                    # While Project A is VALID, Project B hits GX_GLOBAL_CACHE cleanly and runs a downstream cached step!
                    rB_ok = sB.gx_run(str(prim), inputs=[{"role": "data", "path": "x.txt"}], ops={"reuse": True}, wait=True)
                    self.assertTrue(rB_ok.get("reused_from_global_cache"), f"Expected valid global cache hit: {rB_ok}")
                    prim2 = root / "calc_p0_down.py"
                    prim2.write_text(
                        "import argparse, json\nfrom pathlib import Path\n"
                        "GX_METHOD_SPEC = {'id': 'calc-p0-down@1', 'inputs': [{'role': 'upstream', 'required': True}], "
                        "'outputs': [{'name': 'out2.json'}], 'reusable': True}\n"
                        "ap = argparse.ArgumentParser(); ap.add_argument('--upstream', type=Path); ap.add_argument('--out', type=Path)\n"
                        "a = ap.parse_args(); a.out.mkdir(parents=True, exist_ok=True)\n"
                        "v = json.loads(a.upstream.read_text())['val'] + 1\n"
                        "(a.out / 'out2.json').write_text(json.dumps({'val2': v}))\n",
                        encoding="utf-8",
                    )
                    rB_down = sB.gx_run(str(prim2), inputs=[{"role": "upstream", "ref": rB_ok["outputs"]["out.json"]}], wait=True)
                    self.assertEqual(rB_down["status"], "SUCCEEDED")
                    # Retract Project A's output -> Project C MUST NOT resurrect EITHER Project A OR Project B's transitive downstream cache!
                    with sA.store.tx():
                        sA.store.append(ridA, "source.retracted", "lead", {"origin_run": ridA, "ref": rA["outputs"]["out.json"], "reason": "corrupt"})
                    sC, ridC = open_v3_workspace(root / "projC", gpu_slots_db=root / "gpu.db")
                    try:
                        (sC.work_dir / "x.txt").write_text("21\n", encoding="utf-8")
                        rC = sC.gx_run(str(prim), inputs=[{"role": "data", "path": "x.txt"}], ops={"reuse": True}, wait=True)
                        self.assertEqual(rC["status"], "SUCCEEDED")
                        self.assertFalse(rC.get("reused"), f"Retracted Project A result resurrected into Project C: {rC}")
                        self.assertIsNotNone(rC["job_id"])
                        rC_down = sC.gx_run(str(prim2), inputs=[{"role": "upstream", "ref": rC["outputs"]["out.json"]}], ops={"reuse": True}, wait=True)
                        self.assertEqual(rC_down["status"], "SUCCEEDED")
                        self.assertFalse(rC_down.get("reused"), f"Transitive downstream of retracted Project A resurrected into Project C: {rC_down}")
                    finally:
                        sC.close(); sC.store.close()

                    # 2. Persistent blind subagent visibility on board AND gx_find(ref=seat_id), plus reopened generation isolation!
                    with sA.store.tx():
                        sA.store.append(ridA, "subagent.spawned", "lead", {"seat_id": "sub_blind1", "blind": True, "parent": "lead", "question": "Check F359 trap", "refs": []})
                        sA.store.append(ridA, "message.sent", "sub_blind1", {"from": "sub_blind1", "to": "lead", "issue": "default", "text": "F359 is >20A yet >650x IC50!", "refs": []})
                        sA.store.append(ridA, "subagent.completed", "sub_blind1", {"seat_id": "sub_blind1", "blind": True, "parent": "lead", "returncode": 0, "error": None, "output_tail": "Done blind review."}, subject_id="sub_blind1")
                    brd = sA.gx_find(kind="board")["board"]
                    self.assertIn("sub_blind1", brd.get("subagents") or {})
                    sb = brd["subagents"]["sub_blind1"]
                    self.assertEqual(sb["status"], "COMPLETED")
                    self.assertTrue(sb["blind"])
                    self.assertIn("F359 is >20A", sb["replies"][0]["text"])
                    seat_det = sA.gx_find(ref="sub_blind1")
                    self.assertEqual(seat_det["kind"], "subagent")
                    self.assertEqual(seat_det["status"], "COMPLETED")
                    self.assertIn("F359 is >20A", seat_det["messages"][0]["text"])
                    # Reopening a module resets status back to RUNNING (never leaks gen-1 completion!)
                    with sA.store.tx():
                        sA.store.append(ridA, "module.opened", "lead", {"module_id": "sub_blind1", "blind": True, "question": "Gen 2 check", "refs": []})
                    brd2 = sA.gx_find(kind="board")["board"]
                    self.assertEqual(brd2["subagents"]["sub_blind1"]["status"], "RUNNING")
                    self.assertEqual(sA.gx_find(ref="sub_blind1")["status"], "RUNNING")

                    # 3. Unified scientific Python: BOTH `python` and `python3` in gx_exec match gx_run('./script.py')!
                    ex_py3 = sA.gx_exec("python3 -c 'import sys; print(sys.executable)'")["stdout"].strip()
                    ex_py = sA.gx_exec("python -c 'import sys; print(sys.executable)'")["stdout"].strip()
                    chk_py = sA.work_dir / "which_py.py"
                    chk_py.write_text("import os, sys\nfrom pathlib import Path\n(Path(os.environ['GX_OUT_DIR'])/'py.txt').write_text(sys.executable)\n", encoding="utf-8")
                    run_py_res = sA.gx_run(str(chk_py), wait=True)
                    self.assertEqual(run_py_res["status"], "SUCCEEDED")
                    run_py = sA.artifacts.blob_path(run_py_res["outputs"]["py.txt"], run_id=ridA).read_text().strip()
                    self.assertEqual(Path(ex_py3).resolve(), Path(run_py).resolve())
                    self.assertEqual(Path(ex_py).resolve(), Path(run_py).resolve())

                    # 4. MCP-safe wait slice returns RUNNING without killing long job, then wait() finishes SUCCEEDED!
                    os.environ["GX_MCP_WAIT_SLICE_SECONDS"] = "1.0"
                    slow = sA.work_dir / "slow_job.py"
                    slow.write_text("import os, time\nfrom pathlib import Path\ntime.sleep(2.5)\n(Path(os.environ['GX_OUT_DIR'])/'done.txt').write_text('ok')\n", encoding="utf-8")
                    r_slice = sA.gx_run(str(slow), wait=True)
                    self.assertEqual(r_slice["status"], "RUNNING")
                    self.assertTrue(r_slice.get("still_running"))
                    os.environ["GX_MCP_WAIT_SLICE_SECONDS"] = "30.0"
                    r_fin = sA.gx_run("wait", params={"job_ids": [r_slice["job_id"]], "mode": "all", "timeout_seconds": 15})
                    self.assertEqual(r_fin["woke_reason"], "completed")
                    self.assertEqual(r_fin["jobs"][r_slice["job_id"]]["status"], "SUCCEEDED")
                finally:
                    sA.close(); sA.store.close()
                    sB.close(); sB.store.close()
            finally:
                if old_gc is None:
                    os.environ.pop("GX_GLOBAL_CACHE", None)
                else:
                    os.environ["GX_GLOBAL_CACHE"] = old_gc
                if old_sl is None:
                    os.environ.pop("GX_MCP_WAIT_SLICE_SECONDS", None)
                else:
                    os.environ["GX_MCP_WAIT_SLICE_SECONDS"] = old_sl


if __name__ == "__main__":
    unittest.main()
