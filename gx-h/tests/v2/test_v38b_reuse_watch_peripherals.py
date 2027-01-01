"""Tests for GX v3.8a.1 surgical fixes + GX v3.8b (default CLI/MCP reuse, passive R15 lessons, reclaimable hot-weights service, peripheral lit-evidence)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from gx_core.v2.gpu_allocator import GpuAllocator
from gx_core.v3.catalog import UnifiedCatalog, build_ambient_station_snapshot
from gx_core.v3.cli import (
    _format_continue_context,
    _ingest_data_files,
    _read_only_watch_snapshot,
    continue_v3_run,
    open_v3_workspace,
)
from gx_core.v3.mcp_server import build_codex_exec_cmd
from gx_core.v3.memory import query_passive_negative_lessons
from gx_libs.methods.general import lit_evidence
from gx_libs.services.hot_weights import HotWeightsClient


def _mock_probe_1gpu(uuid: str = "GPU-HOT-0", free_mib: int = 70000, total_mib: int = 80000):
    def _probe(_t: float):
        return {"ok": True, "devices": [{"uuid": uuid, "index": 0, "name": "NVIDIA H800", "memory_total_mib": total_mib, "memory_free_mib": free_mib}]}
    return _probe


class TestV38bReuseWatchPeripherals(unittest.TestCase):
    def test_watch_reads_global_gpu_lock_db_fallback_and_workspace_override(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "ws"
            ext_gpu_db = root / "shared_gpu_slots.db"
            alloc = GpuAllocator(ext_gpu_db, device_probe=_mock_probe_1gpu("GPU-SHARED-0"))
            try:
                alloc.acquire("gxj_live_1", 8192, owner_meta={"kind": "compute"})
            finally:
                alloc.close()
            sess, _rid = open_v3_workspace(ws, gpu_slots_db=ext_gpu_db)
            sess.close(); sess.store.close()
            with mock.patch.dict(os.environ, {"GX_GPU_LOCK_DB": str(ext_gpu_db)}):
                snap = _read_only_watch_snapshot(ws)
            self.assertEqual(len(snap["gpu_slots"]), 1)
            self.assertEqual(snap["gpu_slots"][0]["uuid"], "GPU-SHARED-0")
            self.assertEqual(snap["gpu_slots"][0]["job_id"], "gxj_live_1")
            self.assertEqual(snap.get("gpu_slots_db"), str(ext_gpu_db))

            # Explicit workspace-local gpu_slots.db takes precedence over GX_GPU_LOCK_DB
            ws_gpu_db = ws / "gpu_slots.db"
            alloc_local = GpuAllocator(ws_gpu_db, device_probe=_mock_probe_1gpu("GPU-LOCAL-0"))
            try:
                alloc_local.acquire("gxj_local_1", 4096)
            finally:
                alloc_local.close()
            with mock.patch.dict(os.environ, {"GX_GPU_LOCK_DB": str(ext_gpu_db)}):
                snap2 = _read_only_watch_snapshot(ws)
            self.assertEqual(snap2["gpu_slots"][0]["uuid"], "GPU-LOCAL-0")

    def test_continue_materializes_r15_valid_parent_outputs_and_cleans_on_retraction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "ws"
            f_bad = root / "batch_alpha.csv"
            f_ok = root / "batch_beta.csv"
            f_bad.write_text("x,y\n1,99\n", encoding="utf-8")
            f_ok.write_text("x,y\n1,2\n", encoding="utf-8")

            sess, rid1 = open_v3_workspace(ws)
            try:
                ing = _ingest_data_files(sess, [f_bad, f_ok])
                ref_bad = next(x["ref"] for x in ing if x["name"] == "batch_alpha.csv")
                ref_ok = next(x["ref"] for x in ing if x["name"] == "batch_beta.csv")
                # Produce one output derived from bad source and one from valid source
                sess.gx_exec(
                    "python3 -c \"from pathlib import Path; Path('out/bad_summary.json').write_text('{\\\"bad\\\":true}')\"",
                    inputs={"bad_summary.json": [ref_bad]},
                )
                sess.gx_exec(
                    "python3 -c \"from pathlib import Path; Path('out/wave2_summary.json').write_text('{\\\"clean\\\":42}')\"",
                    inputs={"wave2_summary.json": [ref_ok]},
                )
                # Publish final milestone while retracting batch_alpha
                sess.gx_publish("Wave 2 clean audit", refs=[ref_ok], retractions=[ref_bad], final=True)
            finally:
                sess.close(); sess.store.close()

            # Linked child run must materialize ONLY valid wave2_summary.json (never bad_summary.json!)
            sess2, rid2, cinfo2 = continue_v3_run(ws, from_run_id=rid1)
            try:
                self.assertNotEqual(rid2, rid1)
                good_p = sess2.work_dir / "prior_data" / "out" / "wave2_summary.json"
                bad_p = sess2.work_dir / "prior_data" / "out" / "bad_summary.json"
                self.assertTrue(good_p.is_file(), "R15-VALID parent out/ file must materialize into prior_data/out/")
                self.assertEqual(json.loads(good_p.read_text(encoding="utf-8")), {"clean": 42})
                self.assertFalse(bad_p.exists(), "Poisoned parent out/ file must NEVER materialize!")
                ctx = _format_continue_context(sess2, cinfo2)
                self.assertIn("prior_data/out/wave2_summary.json->", ctx)
                # Retracting batch_beta in child run MUST unlink prior_data/out/wave2_summary.json on resume!
                sess2.gx_send("board", "Retracting batch_beta due to late QC", retract_ref=[ref_ok], retract_reason="late_qc")
            finally:
                sess2.close(); sess2.store.close()

            sess3, rid3, _cinfo3 = continue_v3_run(ws, from_run_id=rid2)
            try:
                self.assertEqual(rid3, rid2)
                self.assertFalse((sess3.work_dir / "prior_data" / "out" / "wave2_summary.json").exists())
            finally:
                sess3.close(); sess3.store.close()

    def test_v38b_default_cli_mcp_auto_reuse_and_passive_r15_negative_lessons(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            st_home = root / "station"
            st_home.mkdir()
            # 1. Verify MCP command builder defaults GX_AUTO_REUSE="1" when GX_STATION_HOME is set, and honors "0"
            env_on = {k: v for k, v in os.environ.items() if k not in ("GX_AUTO_REUSE", "GX_GLOBAL_CACHE")}
            env_on["GX_STATION_HOME"] = str(st_home)
            with mock.patch.dict(os.environ, env_on, clear=True):
                cmd_on, _ = build_codex_exec_cmd(
                    codex_bin="/bin/true", workspace=root / "ws1", run_id="gxr_1", seat_id="lead",
                    cwd=root / "ws1", model="gpt-6.3-astra", effort="low",
                )
                self.assertIn('mcp_servers.gx_v3.env.GX_AUTO_REUSE="1"', cmd_on)
            env_off = {**env_on, "GX_AUTO_REUSE": "0"}
            with mock.patch.dict(os.environ, env_off, clear=True):
                cmd_off, _ = build_codex_exec_cmd(
                    codex_bin="/bin/true", workspace=root / "ws1", run_id="gxr_1", seat_id="lead",
                    cwd=root / "ws1", model="gpt-6.3-astra", effort="low",
                )
                self.assertIn('mcp_servers.gx_v3.env.GX_AUTO_REUSE="0"', cmd_off)

            # 2. Passive R15 negative-boundary recall across projects (<=600 B, filters infra & retracted!)
            script_src = (
                "import argparse, json\nfrom pathlib import Path\n"
                "GX_METHOD_SPEC = {'id': 'epistasis-fit@1', 'reusable': True, 'inputs': ['data'], "
                "'outputs': ['summary.json'], 'args': ['--data', '{in.data}', '--out', '{out.dir}']}\n"
                "ap = argparse.ArgumentParser()\nap.add_argument('--data', required=True)\nap.add_argument('--out', required=True)\n"
                "a = ap.parse_args(); out = Path(a.out); out.mkdir(parents=True, exist_ok=True)\n"
                "(out / 'summary.json').write_text(json.dumps({'ok': True}))\n"
            )
            adhoc_src = (
                "import argparse, json\nfrom pathlib import Path\n"
                "ap = argparse.ArgumentParser()\nap.add_argument('--data', required=True)\nap.add_argument('--out', required=True)\n"
                "a = ap.parse_args(); out = Path(a.out); out.mkdir(parents=True, exist_ok=True)\n"
                "(out / 'summary.json').write_text(json.dumps({'adhoc': True}))\n"
            )
            with mock.patch.dict(os.environ, {"GX_STATION_HOME": str(st_home), "GX_AUTO_REUSE": "1"}):
                s1, _r1 = open_v3_workspace(root / "proj1")
                s2, _r2 = open_v3_workspace(root / "proj2")
                try:
                    for sx in (s1, s2):
                        (sx.work_dir / "epistasis_fit.py").write_text(script_src, encoding="utf-8")
                        (sx.work_dir / "adhoc_script.py").write_text(adhoc_src, encoding="utf-8")
                    d1 = root / "in1.csv"; d1.write_text("a,b\n1,2\n", encoding="utf-8")
                    d2 = root / "in2.csv"; d2.write_text("a,b\n1,2\n", encoding="utf-8")
                    ref1 = _ingest_data_files(s1, [d1])[0]["ref"]
                    ref_retr = _ingest_data_files(s1, [d2])[0]["ref"]
                    r_p1 = s1.gx_run("epistasis_fit.py", inputs=[{"role": "data", "ref": ref1}])
                    self.assertEqual(r_p1["status"], "SUCCEEDED")
                    # Cross-project automatic reuse in proj2 with zero forms!
                    ref2 = _ingest_data_files(s2, [d1])[0]["ref"]
                    r_p2 = s2.gx_run("epistasis_fit.py", inputs=[{"role": "data", "ref": ref2}])
                    self.assertTrue(r_p2.get("reused_from_global_cache"))
                    # Arbitrary undeclared scripts must NOT cross-project auto-reuse
                    s1.gx_run("adhoc_script.py", inputs=[{"role": "data", "ref": ref1}])
                    r_adhoc2 = s2.gx_run("adhoc_script.py", inputs=[{"role": "data", "ref": ref2}])
                    self.assertFalse(r_adhoc2.get("reused_from_global_cache", False))

                    # Log 3 negative entries in proj1: valid scientific negative, infra error, and retracted-source lesson
                    s1.gx_send(
                        "board",
                        "Additive epistasis-fit fails on double-salt-bridge variants",
                        hypothesis_id="H_additive", relation="falsified", refs=[ref1],
                        observation={"lesson": "epistasis-fit additive model underpredicts buried salt-bridge coupling", "failure_kind": "scientific_negative"},
                    )
                    s1.gx_send(
                        "board",
                        "CUDA OOM crash",
                        hypothesis_id="H_oom", relation="dead_end",
                        observation={"lesson": "CUDA OOM out of memory on batch 128", "failure_kind": "infra_error"},
                    )
                    s1.gx_send(
                        "board",
                        "Poisoned channel lesson",
                        hypothesis_id="H_poison", relation="falsified", refs=[ref_retr],
                        observation={"lesson": "epistasis-fit inverted sign on poisoned channel", "failure_kind": "scientific_negative"},
                    )
                    s1.gx_send("board", "Retract d2", retract_ref=[ref_retr], retract_reason="instrument_fault")

                    lessons = query_passive_negative_lessons(st_home, method_ids=("epistasis-fit@1",), query="epistasis-fit", exclude_db=s2.store.path)
                    hids = {x["hypothesis_id"] for x in lessons}
                    self.assertEqual(hids, {"H_additive"}, f"expected only R15-valid scientific negative, got {lessons}")
                    self.assertLessEqual(len(json.dumps(lessons).encode("utf-8")), 600)

                    # Method card in proj2 passively surfaces prior_negative_lessons (and respects GX_PASSIVE_LESSONS=0)
                    card = s2.gx_find(ref="epistasis_fit.py", kind="method")
                    self.assertEqual([x["hypothesis_id"] for x in (card.get("prior_negative_lessons") or ())], ["H_additive"])
                    with mock.patch.dict(os.environ, {"GX_PASSIVE_LESSONS": "0"}):
                        card_off = s2.gx_find(ref="epistasis_fit.py", kind="method")
                        self.assertNotIn("prior_negative_lessons", card_off)
                finally:
                    s1.close(); s1.store.close()
                    s2.close(); s2.store.close()

    def test_v38b_hot_weights_reclaimable_gpu_service_and_idle_shutdown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gpu_db = root / "gpu_slots.db"
            sock_p = root / "hot.sock"
            # 1. Start real Unix-socket HotWeightsServer on CPU mode to verify warm RPC + idle auto-shutdown
            client_idle = HotWeightsClient(sock_p, service_name="demo_idle", handler="echo", idle_seconds=0.5, use_gpu=False)
            st0 = client_idle.ensure_started(startup_timeout=10.0)
            self.assertTrue(st0["ok"])
            self.assertEqual(stat.S_IMODE(sock_p.stat().st_mode), 0o600)
            r1 = client_idle.infer({"x": 1})
            r2 = client_idle.infer({"x": 2})
            self.assertEqual(r1["result"]["pid"], r2["result"]["pid"])
            self.assertEqual(r2["result"]["echo"], {"x": 2})
            # Wait past idle_seconds -> daemon must auto-exit cleanly!
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and client_idle.is_alive():
                time.sleep(0.1)
            self.assertFalse(client_idle.is_alive(), "HotWeightsServer should auto-shutdown when idle")
            client_idle.shutdown()

            # 2. Verify high-priority GPU job automatically preempts a live reclaimable HotWeightsServer subprocess!
            sock_gpu = root / "hot_gpu.sock"
            # Run a REAL HotWeightsServer subprocess with mocked device probe so it works identically with or without physical GPUs
            svc_code = (
                "from gx_core.v2.gpu_allocator import GpuAllocator\n"
                "from gx_libs.services.hot_weights.server import HotWeightsServer\n"
                "probe = lambda _t: {'ok': True, 'devices': [{'uuid': 'GPU-PREEMPT-0', 'index': 0, 'name': 'NVIDIA H800', 'memory_total_mib': 80000, 'memory_free_mib': 70000}]}\n"
                f"alloc = GpuAllocator({str(gpu_db)!r}, device_probe=probe, compute_apps_probe=lambda _t: {{'ok': True, 'apps': []}})\n"
                f"srv = HotWeightsServer({str(sock_gpu)!r}, service_name='warm_esm', handler=lambda p: {{'ok': p}}, idle_seconds=60.0, need_mib=48000, use_gpu=True, allocator=alloc)\n"
                "raise SystemExit(srv.serve_forever())\n"
            )
            env_sub = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(Path(__file__).resolve().parents[2])}
            p_svc = subprocess.Popen([sys.executable, "-B", "-c", svc_code], env=env_sub, start_new_session=True)
            try:
                cli_gpu = HotWeightsClient(sock_gpu, use_gpu=False)
                deadline_s = time.monotonic() + 10.0
                while time.monotonic() < deadline_s and not cli_gpu.is_alive():
                    time.sleep(0.05)
                self.assertTrue(cli_gpu.is_alive(), "HotWeightsServer GPU daemon failed to come up")
                self.assertEqual(cli_gpu.infer({"seq": "ACDE"})["result"], {"ok": {"seq": "ACDE"}})

                alloc = GpuAllocator(
                    gpu_db,
                    device_probe=_mock_probe_1gpu("GPU-PREEMPT-0", free_mib=70000, total_mib=80000),
                    compute_apps_probe=lambda _t: {"ok": True, "apps": []},
                )
                try:
                    self.assertEqual(len(alloc.list_slots("GPU-PREEMPT-0")), 1)
                    # Higher-priority compute job requests exclusive GPU -> preempts HotWeightsServer cleanly!
                    c_lease = alloc.acquire("gxj_hi_prio", 32768, exclusive=True, owner_meta={"kind": "compute"})
                    self.assertEqual(c_lease["uuid"], "GPU-PREEMPT-0")
                    self.assertEqual(p_svc.wait(timeout=5.0), 0)
                    self.assertFalse(cli_gpu.is_alive())
                    self.assertEqual([s["job_id"] for s in alloc.list_slots("GPU-PREEMPT-0")], ["gxj_hi_prio"])
                finally:
                    alloc.close()
            finally:
                if p_svc.poll() is None:
                    p_svc.kill()
                    p_svc.wait(timeout=3.0)

    def test_v38b_peripheral_lit_evidence_discovery_boot_exclusion_and_proxy_enforcement(self) -> None:
        cat = UnifiedCatalog()
        # 1. Discoverable via gx_find / catalog.search, AND strictly EXCLUDED from boot ambient snapshot!
        hits = cat.search(query="literature openalex arxiv doi", kind="method", limit=10, include_legacy=False)
        self.assertIn("lit-evidence@1", [h["id"] for h in hits])
        snap = build_ambient_station_snapshot(cat, task="literature paper openalex arxiv doi evidence")
        self.assertNotIn("lit-evidence@1", snap, "peripheral lit-evidence must NEVER enter boot snapshot (zero tool anchoring!)")

        # 2. Strict proxy fail-closed (never direct internet!)
        clean_env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}
        with mock.patch.dict(os.environ, clean_env, clear=True):
            with self.assertRaises(RuntimeError):
                lit_evidence.search_literature("protein epistasis")

        # 3. Deterministic multi-source parsing, DOI dedup, gx_fetch_uri provenance & Markdown output
        def _fake_fetch(url: str) -> bytes:
            if "api.openalex.org" in url:
                return json.dumps({"results": [{
                    "title": "Epistasis in TEM-1 Beta-Lactamase", "publication_year": 2024, "doi": "https://doi.org/10.1000/epistasis.1",
                    "cited_by_count": 42, "authorships": [{"author": {"display_name": "A. Researcher"}}],
                    "open_access": {"oa_url": "https://oa.example/epistasis.pdf"},
                    "abstract_inverted_index": {"Binding": [0], "epistasis": [1], "matters.": [2]},
                }]}).encode("utf-8")
            if "europepmc" in url:
                return json.dumps({"resultList": {"result": [{
                    "title": "Epistasis in TEM-1 Beta-Lactamase", "pubYear": "2024", "doi": "10.1000/epistasis.1",
                    "pmcid": "PMC123456", "pmid": "99999", "citedByCount": 45, "abstractText": "Longer verified full abstract text for TEM-1 epistasis.",
                }]}}).encode("utf-8")
            if "export.arxiv.org" in url:
                return (
                    '<feed xmlns="http://www.w3.org/2005/Atom">'
                    '<entry><id>http://arxiv.org/abs/2501.01234v1</id><title>Neural Epistasis Models</title>'
                    '<published>2025-01-05T00:00:00Z</published><summary>Arxiv summary.</summary>'
                    '<author><name>B. Scientist</name></author></entry></feed>'
                ).encode("utf-8")
            return json.dumps({"data": []}).encode("utf-8")

        bundle = lit_evidence.search_literature("TEM-1 epistasis", fetch_fn=_fake_fetch)
        self.assertEqual(bundle["n_papers"], 2)
        p_doi = next(p for p in bundle["papers"] if p["doi"] == "10.1000/epistasis.1")
        self.assertEqual(set(p_doi["sources"]), {"openalex", "europepmc"})
        self.assertEqual(p_doi["pmcid"], "PMC123456")
        self.assertEqual(p_doi["gx_fetch_uri"], "doi:10.1000/epistasis.1")
        p_arx = next(p for p in bundle["papers"] if p["arxiv_id"] == "2501.01234v1")
        self.assertEqual(p_arx["gx_fetch_uri"], "arxiv:2501.01234v1")
        md = lit_evidence.render_markdown(bundle)
        self.assertIn("DOI:10.1000/epistasis.1", md)
        self.assertIn("arXiv:2501.01234v1", md)

        # 4. Complete upstream failure MUST fail closed (non-zero / RuntimeError); partial failure preserves surviving source
        with self.assertRaises(RuntimeError):
            lit_evidence.search_literature("TEM-1", sources=("openalex", "arxiv"), fetch_fn=lambda _u: (_ for _ in ()).throw(OSError("net_down")))
        part = lit_evidence.search_literature(
            "TEM-1", sources=("openalex", "arxiv"),
            fetch_fn=lambda u: (_ for _ in ()).throw(OSError("openalex_down")) if "openalex" in u else _fake_fetch(u),
        )
        self.assertEqual(part["n_papers"], 1)
        self.assertIn("openalex", part["source_errors"])

    def test_v38b_r1_codex_hardening_regressions(self) -> None:
        import socket
        import threading
        from gx_core.v3.memory import register_station_project
        from gx_libs.services.hot_weights.server import HotWeightsServer

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # A. Handler factory runs strictly AFTER GPU acquisition & CUDA_VISIBLE_DEVICES; startup failure releases GPU slot!
            gpu_db = root / "gpu_order.db"
            seen_order: list[tuple[str, str | None]] = []
            alloc_ord = GpuAllocator(gpu_db, device_probe=_mock_probe_1gpu("GPU-ORD-0"), compute_apps_probe=lambda _t: {"ok": True, "apps": []})
            try:
                def _failing_factory():
                    seen_order.append(("factory", os.environ.get("CUDA_VISIBLE_DEVICES")))
                    raise RuntimeError("boom_in_model_init")

                srv_fail = HotWeightsServer(root / "ord.sock", service_name="ord_svc", handler_factory=_failing_factory, use_gpu=True, allocator=alloc_ord)
                with mock.patch.dict(os.environ, {"CUDA_VISIBLE_DEVICES": "UNSET"}):
                    with self.assertRaisesRegex(RuntimeError, "boom_in_model_init"):
                        srv_fail.serve_forever()
                self.assertEqual(seen_order, [("factory", "GPU-ORD-0")], "handler_factory must see assigned CUDA_VISIBLE_DEVICES")
                self.assertEqual(alloc_ord.list_slots("GPU-ORD-0"), [], "GPU slot MUST be released on handler_factory startup failure")
            finally:
                alloc_ord.close()

            # B. Client disconnect, non-JSON handler output, and concurrent ensure_started during long inference!
            sock_res = root / "resilient.sock"
            def _resilient_handler(payload: dict):
                if payload.get("bad_json"):
                    return {"unserializable": object()}
                if payload.get("sleep"):
                    time.sleep(float(payload["sleep"]))
                return {"ok": payload.get("id", 0), "pid": os.getpid()}

            srv_res = HotWeightsServer(sock_res, service_name="res_svc", handler=_resilient_handler, idle_seconds=30.0, use_gpu=False)
            t_srv = threading.Thread(target=srv_res.serve_forever, daemon=True)
            t_srv.start()
            cli = HotWeightsClient(sock_res, service_name="res_svc", use_gpu=False)
            try:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not sock_res.exists():
                    time.sleep(0.05)
                # 1. Abrupt client disconnect before sending data -> server survives
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as raw_s:
                    raw_s.connect(str(sock_res))
                # 2. Non-JSON handler return -> server returns structured error and stays alive
                r_bad = cli.infer({"bad_json": True})
                self.assertFalse(r_bad["ok"])
                self.assertIn("response_encode_error", r_bad["error"])
                # 3. Long inference (>2.5s) while concurrent ensure_started runs -> zero duplicate daemon!
                res_box: list[dict] = []
                t_slow = threading.Thread(target=lambda: res_box.append(cli.infer({"sleep": 2.4, "id": 7}, timeout=10.0)))
                t_slow.start()
                time.sleep(0.2)
                st_concurrent = cli.ensure_started(startup_timeout=1.0)
                self.assertTrue(st_concurrent["ok"])
                t_slow.join(timeout=10.0)
                self.assertEqual(res_box[0]["result"]["ok"], 7)
                self.assertEqual(cli.infer({"id": 8})["result"]["ok"], 8)
            finally:
                cli.shutdown()
                t_srv.join(timeout=5.0)

            # C. Reclaim race (service disappears between list_slots and slots_for_job) + max_gpus=1 spares second GPU!
            gpu_db2 = root / "gpu_2card.db"
            def _probe_2gpu(_t: float):
                return {"ok": True, "devices": [
                    {"uuid": "GPU-A", "index": 0, "name": "NVIDIA H800", "memory_total_mib": 80000, "memory_free_mib": 70000},
                    {"uuid": "GPU-B", "index": 1, "name": "NVIDIA H800", "memory_total_mib": 80000, "memory_free_mib": 70000},
                ]}
            alloc2 = GpuAllocator(gpu_db2, device_probe=_probe_2gpu, compute_apps_probe=lambda _t: {"ok": True, "apps": []})
            try:
                alloc2.acquire("svc:gone:1", 48000, expected_uuid="GPU-A", owner_meta={"kind": "service_lease", "reclaimable": True})
                orig_sfj = alloc2.slots_for_job
                called_once = [False]
                def _vanish_sfj(jid: str):
                    if jid == "svc:gone:1" and not called_once[0]:
                        called_once[0] = True
                        with alloc2._tx():
                            alloc2.conn.execute("DELETE FROM gpu_slots WHERE job_id=?", (jid,))
                        return []
                    return orig_sfj(jid)
                with mock.patch.object(alloc2, "slots_for_job", side_effect=_vanish_sfj):
                    self.assertTrue(alloc2._reclaim_service_slots(["GPU-A"], exclude_job_id="gxj_new"))

                # Put reclaimable services on BOTH GPU-A and GPU-B; a 1-GPU acquire must preempt ONLY 1 GPU!
                alloc2.acquire("svc:a", 48000, expected_uuid="GPU-A", owner_meta={"kind": "service_lease", "reclaimable": True, "never_started": True})
                alloc2.acquire("svc:b", 48000, expected_uuid="GPU-B", owner_meta={"kind": "service_lease", "reclaimable": True, "never_started": True})
                # Mark service slots gone via group_probe so release_job_slots succeeds cleanly
                with mock.patch.object(alloc2, "_group_probe", return_value={"members": [], "zombies": []}):
                    l_one = alloc2.acquire("gxj_one", 48000, exclusive=True)
                self.assertIn(l_one["uuid"], ("GPU-A", "GPU-B"))
                remaining_svcs = [s["job_id"] for s in alloc2.list_slots() if s["job_id"].startswith("svc:")]
                self.assertEqual(len(remaining_svcs), 1, f"1-GPU acquire should leave the other service intact, got {remaining_svcs}")
            finally:
                alloc2.close()

            # D. Crash-consistent R15 cleanup on interrupted materialization (file on disk WITHOUT event!) + identical content under 2 paths
            ws_cr = root / "ws_crash"
            d_src = root / "clean.csv"; d_src.write_text("x\n1\n", encoding="utf-8")
            s_cr1, r_cr1 = open_v3_workspace(ws_cr)
            try:
                ref_c = _ingest_data_files(s_cr1, [d_src])[0]["ref"]
                s_cr1.gx_exec(
                    "python3 -c \"from pathlib import Path; Path('out/a.txt').write_text('SAME'); Path('out/b.txt').write_text('SAME')\"",
                    inputs={"*": [ref_c]},
                )
                s_cr1.gx_publish("done", refs=[ref_c], final=True)
            finally:
                s_cr1.close(); s_cr1.store.close()
            s_cr2, r_cr2, _ = continue_v3_run(ws_cr, from_run_id=r_cr1)
            try:
                self.assertTrue((s_cr2.work_dir / "prior_data" / "out" / "a.txt").is_file())
                self.assertTrue((s_cr2.work_dir / "prior_data" / "out" / "b.txt").is_file())
                s_cr2.gx_send("board", "retract clean", retract_ref=[ref_c], retract_reason="late_fault")
            finally:
                s_cr2.close(); s_cr2.store.close()
            # Also plant an orphan interrupted-materialization copy matching a parent SHA (with NO source.materialized event!)
            s_cr2b, _ = open_v3_workspace(ws_cr, run_id=r_cr2)
            try:
                (s_cr2b.work_dir / "prior_data" / "out" / "a.txt").write_text("SAME", encoding="utf-8")
            finally:
                s_cr2b.close(); s_cr2b.store.close()
            # Re-running continue_v3_run MUST unlink both retracted outputs (including orphan copy)!
            s_cr3, _r_cr3, _ = continue_v3_run(ws_cr, from_run_id=r_cr2)
            try:
                self.assertFalse((s_cr3.work_dir / "prior_data" / "out" / "a.txt").exists())
                self.assertFalse((s_cr3.work_dir / "prior_data" / "out" / "b.txt").exists())
            finally:
                s_cr3.close(); s_cr3.store.close()

            # E. Concurrent register_station_project preserves all 8 distinct registrations under flock!
            st_conc = root / "station_conc"
            ths = [threading.Thread(target=register_station_project, args=(st_conc, root / f"p{i}.db", f"run_{i}")) for i in range(8)]
            for t in ths:
                t.start()
            for t in ths:
                t.join(timeout=5.0)
            recs = json.loads((st_conc / "station_memory" / "projects.json").read_text(encoding="utf-8"))
            self.assertEqual(len(recs), 8)

    def test_v38b_r2_codex_four_blocker_closures(self) -> None:
        from gx_libs.services.hot_weights.server import HotWeightsServer

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. P1-R2-01 + P1-R2-04: Socket-unlink OSError during cleanup STILL disposes real resource-owning handler
            #    (and clears factory ref) BEFORE releasing GPU slot & lock; failed disposal PRESERVES GPU slot!
            events_seq: list[str] = []
            gpu_db = root / "gpu_r2.db"
            alloc = GpuAllocator(gpu_db, device_probe=_mock_probe_1gpu("GPU-R2-0"), compute_apps_probe=lambda _t: {"ok": True, "apps": []})
            try:
                live_weights = {"allocated": True}
                class _ModelHandler:
                    def __init__(self, fail_unload: bool = False) -> None:
                        self.weights = live_weights
                        self.fail_unload = fail_unload
                    def __call__(self, payload: dict) -> dict:
                        return {"ok": payload}
                    def unload(self) -> None:
                        events_seq.append(f"unload:slots={len(alloc.list_slots('GPU-R2-0'))}")
                        if self.fail_unload:
                            raise RuntimeError("gpu_teardown_stuck")
                        self.weights["allocated"] = False
                        self.weights = None

                sock_p = root / "r2.sock"
                srv = HotWeightsServer(sock_p, service_name="r2_svc", handler_factory=lambda: _ModelHandler(False), idle_seconds=0.25, use_gpu=True, allocator=alloc)
                orig_unlink = Path.unlink
                def _boom_unlink(self_p: Path, *a, **kw):
                    if self_p == sock_p and self_p.exists():
                        events_seq.append("unlink_failed")
                        raise OSError("simulated_unlink_permission_error")
                    return orig_unlink(self_p, *a, **kw)
                with mock.patch.object(Path, "unlink", _boom_unlink):
                    self.assertEqual(srv.serve_forever(), 0)
                self.assertIn("unlink_failed", events_seq)
                self.assertIn("unload:slots=1", events_seq, "model unload MUST precede GPU slot deletion!")
                self.assertFalse(live_weights["allocated"], "model resource must actually be disposed before release")
                self.assertIsNone(srv.handler, "server must drop handler reference on teardown")
                self.assertIsNone(srv._handler_factory, "server must clear factory closure reference on teardown")
                self.assertEqual(alloc.list_slots("GPU-R2-0"), [], "GPU slot MUST be released even after socket unlink OSError")
                self.assertFalse(HotWeightsClient(sock_p, use_gpu=False)._daemon_lock_held())

                # Failed model disposal MUST preserve GPU slot ownership (never advertise freed GPU while weights stuck!)
                sock_fail = root / "r2_fail.sock"
                srv_stuck = HotWeightsServer(sock_fail, service_name="r2_stuck", handler_factory=lambda: _ModelHandler(True), idle_seconds=0.25, use_gpu=True, allocator=alloc)
                self.assertEqual(srv_stuck.serve_forever(), 0)
                self.assertEqual(len(alloc.list_slots("GPU-R2-0")), 1, "GPU slot MUST stay held when model disposal fails!")
                self.assertFalse(HotWeightsClient(sock_fail, use_gpu=False)._daemon_lock_held())
            finally:
                alloc.close()

            # 2. P1-R2-02: Service disappears BEFORE _reclaim_service_slots enters -> acquire retries and succeeds!
            gpu_db2 = root / "gpu_r2_race.db"
            alloc2 = GpuAllocator(gpu_db2, device_probe=_mock_probe_1gpu("GPU-R2-RACE"), compute_apps_probe=lambda _t: {"ok": True, "apps": []})
            try:
                alloc2.acquire("svc:vanish_before", 48000, exclusive=True, owner_meta={"kind": "service_lease", "reclaimable": True})
                orig_reclaim = alloc2._reclaim_service_slots
                def _vanish_then_reclaim(uuids, **kw):
                    with alloc2._tx():
                        alloc2.conn.execute("DELETE FROM gpu_slots WHERE job_id='svc:vanish_before'")
                    return orig_reclaim(uuids, **kw)
                with mock.patch.object(alloc2, "_reclaim_service_slots", side_effect=_vanish_then_reclaim):
                    got = alloc2.acquire("gxj_after_vanish", 48000, exclusive=True)
                self.assertEqual(got["uuid"], "GPU-R2-RACE")
            finally:
                alloc2.close()

            # 3. P1-R2-03: Parseable upstream error/malformed/empty-item responses fail; valid empty succeeds; partial succeeds with warning!
            with self.assertRaises(RuntimeError):
                lit_evidence.search_literature(
                    "TEM-1", sources=("openalex", "europepmc", "arxiv", "s2"),
                    fetch_fn=lambda u: b'{"error":"rate_limited"}' if "arxiv" not in u else b'<error>down</error>',
                )
            with self.assertRaises(RuntimeError):
                lit_evidence.search_literature(
                    "TEM-1", sources=("openalex", "europepmc", "s2"),
                    fetch_fn=lambda u: b'{"results":[{},"bad"]}' if "openalex" in u else (b'{"resultList":{"result":[{}]}}' if "europepmc" in u else b'{"data":[123,{}]}'),
                )
            with self.assertRaises(RuntimeError):
                lit_evidence.search_literature(
                    "TEM-1", sources=("openalex", "europepmc", "s2"),
                    fetch_fn=lambda u: (
                        b'{"results":[{"title":{"error":"invalid"},"doi":["bad"]}]}' if "openalex" in u else (
                            b'{"resultList":{"result":[{"title":12345,"doi":{"bad":true}}]}}' if "europepmc" in u else
                            b'{"data":[{"title":["bad"],"externalIds":{"DOI":999,"ArXiv":{}}}]}'
                        )
                    ),
                )
            empty_ok = lit_evidence.search_literature(
                "nonexistent_xyz", sources=("openalex",),
                fetch_fn=lambda _u: b'{"results": []}',
            )
            self.assertEqual(empty_ok["n_papers"], 0)
            self.assertEqual(empty_ok["source_errors"], {})
            partial_ok = lit_evidence.search_literature(
                "TEM-1", sources=("openalex", "s2"),
                fetch_fn=lambda u: b'{"message":"bad_gateway"}' if "openalex" in u else b'{"data": []}',
            )
            self.assertEqual(partial_ok["n_papers"], 0)
            self.assertIn("openalex", partial_ok["source_errors"])

            # 4. Genuine interrupted materialization (file written to child prior_data/out/ with ZERO source.materialized event ever recorded!)
            ws_int = root / "ws_genuine_interrupt"
            f_in = root / "in.csv"; f_in.write_text("v\n1\n", encoding="utf-8")
            s1, r1 = open_v3_workspace(ws_int)
            try:
                ref_in = _ingest_data_files(s1, [f_in])[0]["ref"]
                s1.gx_exec("python3 -c \"from pathlib import Path; Path('out/res.json').write_text('{\\\"k\\\":1}')\"", inputs={"*": [ref_in]})
                s1.gx_publish("sealed", refs=[ref_in], final=True)
            finally:
                s1.close(); s1.store.close()
            # Retract in a fresh child BEFORE materialization completes, planting orphan file with ZERO source.materialized rows!
            s2, r2, _ = continue_v3_run(ws_int, from_run_id=r1)
            try:
                s2.gx_send("board", "retract", retract_ref=[ref_in], retract_reason="late_qc")
                # Start a fresh sibling child run with zero source.materialized events, plant orphan file matching parent SHA
                s3_child_id = s2.store.create_run("gx-v3-research", pins={"continued_from": r1, "work_subdir": "work_runs/child_orphan"})["run_id"]
            finally:
                s2.close(); s2.store.close()
            orphan_p = ws_int / "work_runs" / "child_orphan" / "prior_data" / "out" / "res.json"
            orphan_p.parent.mkdir(parents=True, exist_ok=True)
            orphan_p.write_text('{"k":1}', encoding="utf-8")
            # Retract ref_in directly in child_orphan (never had a source.materialized event!) -> continue_v3_run must clean it!
            s_orp, _ = open_v3_workspace(ws_int, run_id=s3_child_id)
            try:
                s_orp.gx_send("board", "retract_orphan", retract_ref=[ref_in], retract_reason="late_qc")
                self.assertEqual(s_orp.store.conn.execute("SELECT COUNT(*) FROM events WHERE run_id=? AND kind='source.materialized'", (s3_child_id,)).fetchone()[0], 0)
            finally:
                s_orp.close(); s_orp.store.close()
            s_orp2, _, _ = continue_v3_run(ws_int, from_run_id=s3_child_id)
            try:
                self.assertFalse(orphan_p.exists(), "orphan invalidated parent output must be unlinked even with ZERO source.materialized events!")
            finally:
                s_orp2.close(); s_orp2.store.close()


if __name__ == "__main__":
    unittest.main()
