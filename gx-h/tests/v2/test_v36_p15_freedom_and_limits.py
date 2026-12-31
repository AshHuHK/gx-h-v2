"""GX v3.6 P1.5 acceptance tests: native freedom, unlimited runtime, 4 live workstation fixes & anti-minification."""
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

from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.v2.artifacts import ArtifactStore
from gx_core.v2.budgets import BudgetLedger
from gx_core.v2.compute import ComputeEngine
from gx_core.v2.ops_policy import resolve_policy
from gx_core.v2.store import open_store, strict_json_loads
from gx_core.v3.agent_loop import SYSTEM_PROMPT_LEAD
from gx_core.v3.catalog import build_ambient_station_snapshot, v3_limits_provider
from gx_core.v3.evidence import resolve_validity
from gx_core.v3.mcp_server import _parse_codex_tokens
from gx_core.v3.memory import _compute_metric
from gx_core.v3.session import ResearchSession, persist_subagent_completion, resident_tool_schemas


def _mk_session(root: Path, *, load_installed: bool = False, fetch_map: dict[str, tuple[bytes, str]] | None = None) -> tuple[ResearchSession, object]:
    root.mkdir(parents=True, exist_ok=True)
    store = open_store(root / "project.db")
    artifacts = ArtifactStore(store, root / "objects")
    budgets = BudgetLedger(store)
    budgets.init_budget("b1", {
        "job_submissions": 500, "cpu_seconds": 3_600_000, "gpu_jobs": 200,
        "gpu_minutes": 10_000, "gpu_seconds": 600_000, "wall_seconds": 3_600_000, "memory_mib": 1_000_000,
    })
    store.create_run("proj:p15", run_id="run_p15", pins={})
    engine = ComputeEngine(store, artifacts, budgets, jobs_root=root / "jobs", limits_provider=v3_limits_provider)

    def _fetch(url: str) -> tuple[bytes, str]:
        if fetch_map and url in fetch_map:
            return fetch_map[url]
        raise SchemaInvalid(f"unexpected fetch: {url}")

    sess = ResearchSession(
        store, artifacts, budgets, engine,
        run_id="run_p15", work_dir=root / "work", budget_ref="b1",
        load_installed_catalog=load_installed, fetch_transport=_fetch,
    )
    return sess, store


class TestV36P15FreedomAndLimits(unittest.TestCase):
    def test_01_unlimited_runtime_default_and_explicit_timeout(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_p15_rt_") as td:
            root = Path(td)
            sess, store = _mk_session(root)
            try:
                # 1. Script with tiny scheduling estimate (wall_seconds=1) running 2.2s MUST succeed without timeout/RLIMIT_CPU kill!
                (sess.work_dir / "long_est.py").write_text(
                    "import os, time\n"
                    "from pathlib import Path\n"
                    "GX_METHOD_SPEC = {'id': 'long-est@1', 'inputs': [], 'outputs': ['done.txt'], "
                    "'resources': {'cpu_threads': 1, 'wall_seconds': 1, 'memory_mib': None}}\n"
                    "time.sleep(2.2)\n"
                    "(Path(os.environ['GX_OUT_DIR']) / 'done.txt').write_text('OK_AFTER_ESTIMATE', encoding='utf-8')\n",
                    encoding="utf-8",
                )
                r_ok = sess.gx_run("long_est.py", wait=True)
                self.assertEqual(r_ok["status"], "SUCCEEDED", r_ok)
                jdir = Path(sess.engine.get_job(r_ok["job_id"])["exec"]["job_dir"])
                spec_doc = strict_json_loads((jdir / "spec.json").read_bytes(), require_object=True)
                self.assertIsNone(spec_doc["timeout_seconds"])
                self.assertFalse(spec_doc["guard_policy"]["enforce_time_limits"])

                # 1b. ops={"timeout_seconds": None} MUST NOT re-enable implicit deadline enforcement
                r_null_to = sess.gx_run("long_est.py", ops={"timeout_seconds": None}, wait=True)
                self.assertEqual(r_null_to["status"], "SUCCEEDED", r_null_to)
                jdir_nt = Path(sess.engine.get_job(r_null_to["job_id"])["exec"]["job_dir"])
                spec_nt = strict_json_loads((jdir_nt / "spec.json").read_bytes(), require_object=True)
                self.assertIsNone(spec_nt["timeout_seconds"])
                self.assertFalse(spec_nt["guard_policy"]["enforce_time_limits"])

                # 2. Explicit caller timeout via ops.timeout_seconds MUST still enforce deadline cleanly
                (sess.work_dir / "sleepy.py").write_text(
                    "import time\n"
                    "GX_METHOD_SPEC = {'id': 'sleepy@1', 'inputs': [], 'outputs': []}\n"
                    "time.sleep(8.0)\n",
                    encoding="utf-8",
                )
                r_to = sess.gx_run("sleepy.py", ops={"timeout_seconds": 1}, wait=True)
                self.assertEqual(r_to["status"], "FAILED", r_to)
                jdir_to = Path(sess.engine.get_job(r_to["job_id"])["exec"]["job_dir"])
                spec_to = strict_json_loads((jdir_to / "spec.json").read_bytes(), require_object=True)
                outcome_to = strict_json_loads((jdir_to / "outcome.json").read_bytes(), require_object=True)
                self.assertEqual(spec_to["timeout_seconds"], 1)
                self.assertTrue(spec_to["guard_policy"]["enforce_time_limits"])
                self.assertTrue(outcome_to["timed_out"])

                # 3. Cancel still terminates an unlimited background job cleanly
                r_bg = sess.gx_run("sleepy.py", wait=False)
                r_can = sess.gx_run("cancel", params={"job_id": r_bg["job_id"]})
                self.assertEqual(r_can["status"], "CANCELLED", r_can)

                # 4. GPU scheduling estimate above gpu.max_wall_minutes is allowed when enforce_time_limits=False
                res_gpu = resolve_policy(
                    "long-gpu@1",
                    base_resources={"cpu_threads": 1, "wall_seconds": 7200, "memory_mib": 1024, "gpu": {"memory_mib": 8192, "scope": "fold_orthogonal"}},
                    limits=v3_limits_provider(),
                    enforce_time_limits=False,
                )
                self.assertFalse(res_gpu.guard_policy["enforce_time_limits"])
            finally:
                sess.close()
                store.close()

    def test_02_data_path_parity_and_log_preservation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_p15_data_") as td:
            root = Path(td)
            fmap = {"https://example.org/sensor_trace.csv": (b"t,x,y\n0,1.0,2.0\n1,1.5,2.5\n", "text/csv")}
            sess, store = _mk_session(root, fetch_map=fmap)
            try:
                f_res = sess.gx_fetch("https://example.org/sensor_trace.csv", output="data/sensor_trace.csv")
                (sess.work_dir / "read_data.py").write_text(
                    "import json, os\n"
                    "from pathlib import Path\n"
                    "raw = Path('data/sensor_trace.csv').read_text(encoding='utf-8').strip().splitlines()\n"
                    "(Path(os.environ['GX_OUT_DIR']) / 'rows.json').write_text(json.dumps({'n': len(raw) - 1}), encoding='utf-8')\n",
                    encoding="utf-8",
                )
                # (a) Zero-arg gx_run discovers work/data/sensor_trace.csv cleanly
                r1 = sess.gx_run("read_data.py", wait=True)
                self.assertEqual(r1["status"], "SUCCEEDED", r1)
                self.assertEqual(sess.artifacts.read_json(r1["outputs"]["rows.json"], run_id=sess.run_id)["n"], 2)

                # (b) Explicit local path input preserves data/sensor_trace.csv relative path
                r2 = sess.gx_run("read_data.py", inputs=[{"role": "data", "path": "data/sensor_trace.csv"}], wait=True)
                self.assertEqual(r2["status"], "SUCCEEDED", r2)

                # (c) Explicit fetched artifact ref preserves data/sensor_trace.csv relative path
                r3 = sess.gx_run("read_data.py", inputs=[{"role": "data", "ref": f_res["ref"]}], wait=True)
                self.assertEqual(r3["status"], "SUCCEEDED", r3)

                # (c2) Deep nested data/results/2026/01/trace.csv is NOT excluded by root-only 'results' rule
                deep_dir = sess.work_dir / "data" / "results" / "2026" / "01"
                deep_dir.mkdir(parents=True, exist_ok=True)
                (deep_dir / "trace.csv").write_text("k,v\na,9\n", encoding="utf-8")
                (sess.work_dir / "read_deep.py").write_text(
                    "import os\nfrom pathlib import Path\n"
                    "txt = Path('data/results/2026/01/trace.csv').read_text(encoding='utf-8')\n"
                    "(Path(os.environ['GX_OUT_DIR']) / 'deep.txt').write_text(txt, encoding='utf-8')\n",
                    encoding="utf-8",
                )
                r_deep = sess.gx_run("read_deep.py", wait=True)
                self.assertEqual(r_deep["status"], "SUCCEEDED", r_deep)

                # (d) Truncated gx_exec stdout preserves full log file on disk
                ex_big = sess.gx_exec("python3 -c \"print('X' * 12000)\"")
                self.assertEqual(ex_big["returncode"], 0)
                self.assertTrue(ex_big.get("stdout_truncated"))
                log_p = Path(str(ex_big.get("stdout_log_path") or ""))
                self.assertTrue(log_p.is_file(), ex_big)
                self.assertGreaterEqual(len(log_p.read_text(encoding="utf-8").strip()), 12000)
            finally:
                sess.close()
                store.close()

    def test_03_gpu_probe_dict_and_non_bio_boot_snapshot(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_p15_snap_") as td:
            root = Path(td)
            st_home = root / "station"
            with mock.patch.dict(os.environ, {"GX_STATION_HOME": str(st_home)}):
                sess, store = _mk_session(root, load_installed=True)
                try:
                    # Promote a non-bio domain method
                    pcode = (
                        "import json, sys\nfrom pathlib import Path\n"
                        "GX_METHOD_SPEC = {'id': 'bivar-regime-audit@1', 'description': 'Audit bivariate VAR(1) regime shift and drift', "
                        "'inputs': [], 'outputs': ['audit.json'], 'args': ['--out', '{out.dir}']}\n"
                        "out = Path(sys.argv[sys.argv.index('--out') + 1]); out.mkdir(parents=True, exist_ok=True)\n"
                        "(out / 'audit.json').write_text(json.dumps({'ok': True}), encoding='utf-8')\n"
                    ).encode("utf-8")
                    sess.promote_station_method(
                        method_id="bivar-regime-audit@1",
                        code_bytes=pcode,
                        reproduction_receipt={"passed": True, "exit_code": 0},
                    )

                    # 1. Real GpuAllocator dict format {'ok': True, 'devices': [{'name': 'NVIDIA H800', 'memory_free_mib': 68004}]}
                    class _RealShapeAlloc:
                        def _device_probe(self, _t: float) -> dict:
                            return {"ok": True, "devices": [{"uuid": "GPU-1", "name": "NVIDIA H800", "memory_free_mib": 68004, "memory_total_mib": 81559}]}

                    snap_var = build_ambient_station_snapshot(
                        sess.catalog,
                        gpu_allocator=_RealShapeAlloc(),
                        task="Analyze a bivariate sensor time series for VAR(1) drift and regime shift changepoint.",
                    )
                    self.assertIn("1x H800 free 66 GiB", snap_var)
                    self.assertIn("bivar-regime-audit@1", snap_var)
                    self.assertNotIn("bio-fold@1", snap_var)
                    self.assertNotIn("bio-physics-energy@1", snap_var)
                    self.assertLessEqual(len(snap_var.encode("utf-8")), 384)
                    self.assertLessEqual(len(snap_var.splitlines()), 5)

                    # 2b. Multibyte Chinese descriptions never truncate promoted footer out of 384-byte budget
                    pcode_zh = (
                        "import json, sys\nfrom pathlib import Path\n"
                        "GX_METHOD_SPEC = {'id': 'zh-long-method@1', 'description': '中文超长科学分析描述测试多字节截断保护机制防止页脚丢失' * 2, "
                        "'inputs': [], 'outputs': ['o.json'], 'args': ['--out', '{out.dir}']}\n"
                        "out = Path(sys.argv[sys.argv.index('--out') + 1]); out.mkdir(parents=True, exist_ok=True)\n"
                        "(out / 'o.json').write_text(json.dumps({'ok': True}), encoding='utf-8')\n"
                    ).encode("utf-8")
                    sess.promote_station_method(method_id="zh-long-method@1", code_bytes=pcode_zh, reproduction_receipt={"passed": True, "exit_code": 0})
                    snap_zh = build_ambient_station_snapshot(sess.catalog, gpu_allocator=_RealShapeAlloc(), task="中文科学分析")
                    self.assertLessEqual(len(snap_zh.encode("utf-8")), 384)
                    self.assertIn("promoted ", snap_zh)
                    self.assertIn("cal ", snap_zh)

                    # 2. Failed probe reports error honestly (NEVER lies CPU-only)
                    class _FailAlloc:
                        def _device_probe(self, _t: float) -> dict:
                            return {"ok": False, "error": "nvidia-smi_timeout", "devices": []}

                    snap_err = build_ambient_station_snapshot(sess.catalog, gpu_allocator=_FailAlloc(), task="time series")
                    self.assertIn("GPU probe error", snap_err)
                    self.assertNotIn("CPU-only", snap_err)
                finally:
                    sess.close()
                    store.close()

    def test_04_retract_ref_lazy_seal_inline_cal_tokens_and_clean_code(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_p15_end_") as td:
            root = Path(td)
            st_home = root / "station"
            fmap = {"https://example.org/batch_A.csv": (b"id,val\na,1.0\nb,2.0\n", "text/csv")}
            with mock.patch.dict(os.environ, {"GX_STATION_HOME": str(st_home)}):
                sess, store = _mk_session(root, load_installed=True, fetch_map=fmap)
                try:
                    # 1. gx_send(retract_ref=...) by filename & by ref logs formal source.retracted & triggers R15 block
                    fa = sess.gx_fetch("https://example.org/batch_A.csv", output="batch_A.csv")
                    ex_d = sess.gx_exec("cp batch_A.csv out/derived_A.csv", inputs={"derived_A.csv": [fa["ref"]]})
                    d_ref = ex_d["sealed_outputs"][0]["ref"]
                    ret_res = sess.dispatch("gx_send", {
                        "to": "board", "text": "Batch A recalled due to reagent lot contamination",
                        "retract_ref": "batch_A.csv", "retract_reason": "contaminated_reagent",
                    })
                    self.assertEqual(len(ret_res.get("retracted") or ()), 1, ret_res)
                    self.assertEqual(ret_res["retracted"][0]["ref"], fa["ref"])
                    st_d, _, _ = resolve_validity(store, sess.artifacts, [sess.run_id], [{"origin_run": sess.run_id, "ref": d_ref}])
                    self.assertEqual(st_d, "RETRACTED")
                    self.assertFalse(sess.gx_publish("Claim from retracted batch A", refs=[d_ref], verdict="SUPPORTED")["sealed"])

                    # Ambiguous basename across distinct subdirs raises SchemaInvalid instead of retracting unrelated evidence!
                    f_sub1 = sess.gx_fetch("https://example.org/batch_A.csv", output="sub1/dup.csv")
                    f_sub2 = sess.gx_fetch("https://example.org/batch_A.csv", output="sub2/dup.csv")
                    with self.assertRaises(SchemaInvalid):
                        sess.gx_send("board", "Ambiguous basename", retract_ref="dup.csv")
                    # Exact relative path resolves unambiguously to only sub1/dup.csv
                    ret_sub1 = sess.gx_send("board", "Retract sub1 only", retract_ref="sub1/dup.csv")
                    self.assertEqual([r["ref"] for r in ret_sub1["retracted"]], [f_sub1["ref"]])
                    st_sub2, _, _ = resolve_validity(store, sess.artifacts, [sess.run_id], [{"origin_run": sess.run_id, "ref": f_sub2["ref"]}])
                    self.assertEqual(st_sub2, "VALID")

                    # Blind seat cannot retract project sources
                    bl = sess.gx_delegate("Blind check", refs=[], blind=True)
                    with self.assertRaises(ScopeDenied):
                        sess.gx_send("lead", "Try retract", retract_ref=fa["ref"], seat_id=bl["seat_id"])

                    # 2. Native-bash file (not written via gx_exec) lazily seals on gx_send & gx_publish
                    native_p = sess.work_dir / "out" / "native_pred.csv"
                    native_p.write_text("id,pred\nv1,1.2\n", encoding="utf-8")
                    snd_nat = sess.gx_send("board", "Native bash result", refs=["out/native_pred.csv"])
                    self.assertTrue(snd_nat["refs"][0].startswith("gxa_"), snd_nat)
                    pub_nat = sess.gx_publish("Native report", refs=["out/native_pred.csv"])
                    self.assertTrue(pub_nat["sealed"])

                    # 3. Inline cal summary on gx_find search (live-verified valid cal shown, retracted poison blocked!)
                    sp_pe = sess.catalog.resolve_method("bio-physics-energy@1")
                    self.assertIsNotNone(sp_pe)
                    p_good = sess.artifacts.seal(sess.run_id, b"id,score\na,1\nb,2\nc,3\n", media_type="text/csv").ref
                    t_good = sess.artifacts.seal(sess.run_id, b"id,truth\na,1\nb,2\nc,3\n", media_type="text/csv").ref
                    p_bad = sess.artifacts.seal(sess.run_id, b"id,score\na,1\nb,2\nc,3\n", media_type="text/csv").ref
                    t_bad = sess.artifacts.seal(sess.run_id, b"id,truth\na,3\nb,2\nc,1\n", media_type="text/csv").ref
                    sess.record_source("g_p", p_good)
                    sess.record_source("g_t", t_good)
                    sess.record_source("b_p", p_bad)
                    sess.record_source("b_t", t_bad)
                    sess.record_station_calibration(
                        method_id="bio-physics-energy@1", method_sha=sp_pe.package_sha,
                        scope="1BRS_A_D", metric="spearman_r", prediction_ref=p_good, truth_ref=t_good,
                    )
                    sess.record_station_calibration(
                        method_id="bio-physics-energy@1", method_sha=sp_pe.package_sha,
                        scope="POISON_SCOPE", metric="spearman_r", prediction_ref=p_bad, truth_ref=t_bad,
                    )
                    sess.gx_send("board", "Retract poison calibration source", retract_ref=p_bad, retract_reason="poison_cal")
                    found = sess.gx_find(query="physics energy")
                    pe_hit = next(it for it in found["items"] if it["id"] == "bio-physics-energy@1")
                    self.assertIn("1BRS_A_D", pe_hit.get("cal") or "")
                    self.assertNotIn("POISON_SCOPE", pe_hit.get("cal") or "")

                    # 4. Whole-system child token parsing & persistence (never double-counts across stdout+stderr!)
                    self.assertEqual(_parse_codex_tokens("foo\ntokens used\n12,345\n", ""), 12345)
                    self.assertEqual(_parse_codex_tokens("", "tokens used\n4,000\n"), 4000)
                    self.assertEqual(_parse_codex_tokens("tokens used\n1,234\n", "tokens used\n1,234\n"), 1234)
                    self.assertEqual(_parse_codex_tokens("quoted: tokens used\n9,999\n", "tokens used\n2,500\n"), 2500)
                    sess.set_child_runner(lambda cid, q, info: {"returncode": 0, "output_tail": "ok", "tokens_used": 7777})
                    d_tok = sess.gx_delegate("Count tokens", blind=False, background=False)
                    row_ev = store.conn.execute(
                        "SELECT payload_json FROM events WHERE run_id=? AND kind='subagent.completed' AND subject_id=? ORDER BY event_id DESC LIMIT 1",
                        (sess.run_id, d_tok["seat_id"]),
                    ).fetchone()
                    self.assertEqual(strict_json_loads(row_ev["payload_json"], require_object=True).get("tokens_used"), 7777)
                    persist_subagent_completion(
                        store.path, sess.run_id, seat_id="bg_tok_1", parent="lead", issue="default",
                        blind=True, rc=0, out_tail="done", tokens_used=9999,
                    )
                    row_bg = store.conn.execute(
                        "SELECT payload_json FROM events WHERE run_id=? AND kind='subagent.completed' AND subject_id='bg_tok_1' ORDER BY event_id DESC LIMIT 1",
                        (sess.run_id,),
                    ).fetchone()
                    self.assertEqual(strict_json_loads(row_bg["payload_json"], require_object=True).get("tokens_used"), 9999)
                finally:
                    sess.close()
                    store.close()

        # 5. Prompt freedom + scipy correlation semantics + schema budget + 0 semicolon-packed lines
        self.assertIn("Use native shell and editing freely", SYSTEM_PROMPT_LEAD)
        self.assertIn("relevant validation supports the weighting", SYSTEM_PROMPT_LEAD)
        self.assertAlmostEqual(_compute_metric("spearman_r", [(1.0, 10.0), (2.0, 20.0), (2.0, 20.0), (4.0, 40.0)]), 1.0, places=5)
        self.assertEqual(_compute_metric("pearson_r", [(1.0, 5.0), (1.0, 5.0)]), 0.0)
        self.assertIsNone(_compute_metric("spearman_r", [(1.0, 1.0)]))
        lead_tools = resident_tool_schemas(blind=False)
        self.assertEqual(len(lead_tools), 7)
        self.assertLessEqual(len(json.dumps(lead_tools, ensure_ascii=False, separators=(",", ":")).encode("utf-8")), 2800)
        v3_dir = _GX_H / "gx_core" / "v3"
        semis = []
        for p in sorted(v3_dir.glob("*.py")):
            with p.open("rb") as fh:
                semis.extend(f"{p.name}:{tok.start[0]}" for tok in tokenize.tokenize(fh.readline) if tok.type == tokenize.OP and tok.string == ";")
        self.assertEqual(semis, [])


if __name__ == "__main__":
    unittest.main()
