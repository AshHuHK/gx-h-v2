"""GX v3.8a acceptance tests: 1-8x GPU gang scheduler, detached native exec, heterogeneous delegate + apply, live PI steer & watch."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tokenize
import unittest
from unittest import mock

_GX_H = Path(__file__).resolve().parents[2]
if str(_GX_H) not in sys.path:
    sys.path.insert(0, str(_GX_H))

from gx_core.errors import ResourceDenied, ScopeDenied
from gx_core.v2.artifacts import ArtifactStore
from gx_core.v2.budgets import BudgetLedger
from gx_core.v2.compute import ComputeEngine
from gx_core.v2.gpu_allocator import GpuAllocator
from gx_core.v2.store import open_store
from gx_core.v3.agent_loop import ResearchAgentLoop
from gx_core.v3.catalog import build_ambient_station_snapshot, v3_limits_provider
from gx_core.v3.cli import _launch_codex_brain, _read_only_watch_snapshot, main as cli_main
from gx_core.v3.mcp_server import resolve_child_route
from gx_core.v3.session import ResearchSession, resident_tool_schemas, sync_steer_inbox


def _fake_devices(n: int = 4, total_mib: int = 81559, free_mib: int = 78000) -> list[dict[str, object]]:
    return [
        {
            "index": i, "uuid": f"GPU-00000000-0000-0000-0000-00000000000{i}",
            "name": "NVIDIA H800 80GB HBM3", "memory_used_mib": total_mib - free_mib,
            "memory_free_mib": free_mib, "memory_total_mib": total_mib, "driver_version": "550.54",
        }
        for i in range(n)
    ]


def _mk_session(root: Path, *, n_gpus: int = 4, load_installed: bool = False) -> tuple[ResearchSession, object, GpuAllocator]:
    root.mkdir(parents=True, exist_ok=True)
    store = open_store(root / "project.db")
    arts = ArtifactStore(store, root / "objects")
    bud = BudgetLedger(store)
    bud.init_budget("b1", {
        "job_submissions": 1000, "cpu_seconds": 10_000_000, "gpu_jobs": 1000,
        "gpu_minutes": 100_000, "gpu_seconds": 6_000_000, "wall_seconds": 10_000_000, "memory_mib": 10_000_000,
    })
    store.create_run("proj:v38a", run_id="run_v38a", pins={})
    devs = _fake_devices(n_gpus)
    alloc = GpuAllocator(
        root / "gpu_slots.db",
        device_probe=lambda _t: {"ok": True, "devices": list(devs)},
        compute_apps_probe=lambda _t: {"ok": True, "apps": []},
    )
    eng = ComputeEngine(store, arts, bud, jobs_root=root / "jobs", gpu_allocator=alloc, limits_provider=v3_limits_provider)
    sess = ResearchSession(
        store, arts, bud, eng, run_id="run_v38a", work_dir=root / "work",
        budget_ref="b1", load_installed_catalog=load_installed,
    )
    return sess, store, alloc


class TestV38aMultiGpuHeteroSteer(unittest.TestCase):
    def test_01_multi_gpu_atomic_gang_backfill_and_legacy_db_migration(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_v38a_gpu_") as td:
            root = Path(td)
            # 1. Create a legacy v3.7 gpu_slots.db with job_id UNIQUE and verify automatic lossless migration!
            gdb = root / "legacy_gpu_slots.db"
            con = sqlite3.connect(str(gdb))
            con.execute(
                "CREATE TABLE gpu_slots(uuid TEXT,slot INTEGER,job_id TEXT NOT NULL UNIQUE,token TEXT NOT NULL,"
                " mib INTEGER NOT NULL,state TEXT NOT NULL,owner_json TEXT NOT NULL,PRIMARY KEY(uuid,slot)) STRICT;"
            )
            con.execute(
                "INSERT INTO gpu_slots VALUES ('GPU-00000000-0000-0000-0000-000000000000', 0, 'old_job', 'tok0', 8192, 'RUNNING', '{\"exclusive\":true}')"
            )
            con.commit()
            con.close()

            devs4 = _fake_devices(4)
            alloc_mig = GpuAllocator(
                gdb,
                device_probe=lambda _t: {"ok": True, "devices": list(devs4)},
                compute_apps_probe=lambda _t: {"ok": True, "apps": []},
            )
            try:
                self.assertEqual(len(alloc_mig.slots_for_job("old_job")), 1)
                # Acquire 2 GPUs atomically on remaining 3 GPUs
                acq2 = alloc_mig.acquire("gang2", 8192, count=2)
                self.assertEqual(len(acq2["uuids"]), 2)
                self.assertEqual(len(alloc_mig.slots_for_job("gang2")), 2)
                self.assertNotIn("GPU-00000000-0000-0000-0000-000000000000", acq2["uuids"])
                # Requesting 2 more when only 1 GPU left must fail atomically with 0 slots reserved!
                with self.assertRaises(ResourceDenied):
                    alloc_mig.acquire("gang_fail", 8192, count=2)
                self.assertEqual(alloc_mig.slots_for_job("gang_fail"), [])
                # Requesting > node GPU count gives permanent gpu_count_exceeds_node rule
                with self.assertRaises(ResourceDenied) as cm_ex:
                    alloc_mig.acquire("gang_huge", 8192, count=8)
                self.assertEqual((cm_ex.exception.details or {}).get("rule"), "gpu_count_exceeds_node")
            finally:
                alloc_mig.close()

            # 2. Full 4-GPU detached execution + CUDA_VISIBLE_DEVICES + anti-starvation gang queue + CPU backfill!
            sess, store, alloc = _mk_session(root / "ws4", n_gpus=4)
            try:
                # Launch a 2-GPU job that sleeps 1.5s and writes its CUDA_VISIBLE_DEVICES to $GX_OUT_DIR
                j2 = sess.gx_exec(
                    "python3 -c \"import os, time; open(os.environ['GX_OUT_DIR'] + '/g2.txt', 'w').write(os.environ.get('CUDA_VISIBLE_DEVICES', '')); time.sleep(1.5)\"",
                    gpus=2, bg=True,
                )
                self.assertEqual(j2["status"], "RUNNING")
                self.assertEqual(len(alloc.slots_for_job(j2["job_id"])), 2)

                # Queue a 4-GPU gang job (only 2 GPUs free -> must queue!)
                j4 = sess.gx_exec(
                    "python3 -c \"import os; open(os.environ['GX_OUT_DIR'] + '/g4.txt', 'w').write(os.environ.get('CUDA_VISIBLE_DEVICES', ''))\"",
                    gpus=4, bg=True,
                )
                self.assertEqual(j4["status"], "QUEUED")
                self.assertEqual(alloc.slots_for_job(j4["job_id"]), [])

                # Submit a 1-GPU job queued BEHIND j4 (CREATED) and verify _reconcile_and_pump does NOT starve j4!
                from gx_core.v2.compute import BoundCall
                from gx_core.v2.ops_policy import compute_science_key, resolve_policy
                res_q1 = resolve_policy("exec.shell@1", base_resources={"cpu_threads": 1, "wall_seconds": 60, "memory_mib": None, "gpu": {"memory_mib": 8192, "scope": "script_gpu"}}, limits=v3_limits_provider(), enforce_time_limits=False)
                bc_q1 = BoundCall(
                    run_id="run_v38a", op_id="op_q1_behind_j4", capability_version="exec.shell@1",
                    science_key=compute_science_key("exec.shell@1", code_closure="q1", inputs=(), params={}),
                    resolved=res_q1, inputs=(), params={},
                    argv_template=("/bin/sh", "-c", 'exec /bin/sh -c "$GX_EXEC_CMD"'),
                    budget_ref="b1", cwd=str(sess.work_dir),
                    launch_env={"GX_EXEC_CMD": "python3 -c \"import os; open(os.environ['GX_OUT_DIR'] + '/g1.txt', 'w').write(os.environ.get('CUDA_VISIBLE_DEVICES', ''))\""},
                )
                j1 = sess.engine.submit(bc_q1)
                sess._reconcile_and_pump()
                # j1 MUST remain CREATED while j4 (older 4-GPU gang job) is blocked on 2 free GPUs!
                self.assertEqual(sess.engine.get_job(j1["job_id"])["status"], "CREATED")

                # Meanwhile a CPU job MUST backfill immediately without waiting for j4!
                jcpu = sess.gx_exec(
                    "python3 -c \"import os; open(os.environ['GX_OUT_DIR'] + '/cpu.txt', 'w').write('CPU_BACKFILL_OK')\"",
                    gpus=0, bg=True,
                )
                self.assertIn(jcpu["status"], ("RUNNING", "SUCCEEDED"))

                # Wait for all jobs to complete cleanly and verify 0 leaked GPU slots
                w_all = sess.gx_run("wait", params={"job_ids": [j2["job_id"], j4["job_id"], j1["job_id"], jcpu["job_id"]], "mode": "all", "timeout_seconds": 30})
                for jid in (j2["job_id"], j4["job_id"], j1["job_id"], jcpu["job_id"]):
                    self.assertEqual(w_all["jobs"][jid]["status"], "SUCCEEDED", w_all["jobs"][jid])
                self.assertEqual(alloc.list_slots(), [])
                g2_txt = Path(w_all["jobs"][j2["job_id"]]["output_paths"]["g2.txt"]).read_text(encoding="utf-8").strip()
                g4_txt = Path(w_all["jobs"][j4["job_id"]]["output_paths"]["g4.txt"]).read_text(encoding="utf-8").strip()
                g1_txt = Path(w_all["jobs"][j1["job_id"]]["output_paths"]["g1.txt"]).read_text(encoding="utf-8").strip()
                cpu_txt = Path(w_all["jobs"][jcpu["job_id"]]["output_paths"]["cpu.txt"]).read_text(encoding="utf-8").strip()
                self.assertEqual(len(g2_txt.split(",")), 2, g2_txt)
                self.assertEqual(len(g4_txt.split(",")), 4, g4_txt)
                self.assertEqual(len(g1_txt.split(",")), 1, g1_txt)
                self.assertEqual(w_all["jobs"][j4["job_id"]]["actual_usage"]["gpu_jobs"], 4)
                self.assertEqual(cpu_txt, "CPU_BACKFILL_OK")
            finally:
                sess.close()
                store.close()

    def test_02_native_script_detached_exec_session_decoupling_and_run_cmd(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_v38a_detach_") as td:
            root = Path(td)
            sess, store, _alloc = _mk_session(root, n_gpus=2)
            # Launch a detached script containing braces `{}` & quotes (must not be mangled by _render_argv!)
            cmd = "python3 -c \"import json, os, time; time.sleep(0.8); open(os.environ['GX_OUT_DIR'] + '/res.json', 'w').write(json.dumps({'val': f'{2+2}'}))\""
            r_bg = sess.gx_exec(cmd, bg=True)
            jid = r_bg["job_id"]
            self.assertEqual(r_bg["status"], "RUNNING")
            # Immediately close session & store to simulate LLM crash / model handoff while job runs!
            sess.close()
            store.close()

            # Reopen fresh session (Model B takeover) and wait via gx_exec('wait:<job_id>')
            store2 = open_store(root / "project.db")
            arts2 = ArtifactStore(store2, root / "objects")
            bud2 = BudgetLedger(store2)
            eng2 = ComputeEngine(store2, arts2, bud2, jobs_root=root / "jobs", limits_provider=v3_limits_provider)
            sess2 = ResearchSession(store2, arts2, bud2, eng2, run_id="run_v38a", work_dir=root / "work", budget_ref="b1", load_installed_catalog=False)
            try:
                w = sess2.gx_exec(f"wait:{jid}")
                self.assertEqual(w["jobs"][jid]["status"], "SUCCEEDED", w)
                self.assertEqual(json.loads(Path(w["jobs"][jid]["output_paths"]["res.json"]).read_text(encoding="utf-8")), {"val": "4"})

                # Verify cancel:<job_id> works cleanly on detached bg job
                r_sl = sess2.gx_exec("python3 -c \"import time; time.sleep(20)\"", bg=True)
                c_res = sess2.gx_exec(f"cancel:{r_sl['job_id']}")
                self.assertEqual(c_res["status"], "CANCELLED")
            finally:
                sess2.close()
                store2.close()

            # Verify CLI `gx-v3 run-cmd` zero-ceremony execution
            ws_cli = root / "cli_ws"
            proc = subprocess.run(
                [
                    sys.executable, "-B", "-m", "gx_core.v3.cli", "run-cmd",
                    "--workspace", str(ws_cli), "--",
                    "python3", "-c", "import os; open(os.environ['GX_OUT_DIR'] + '/cli_ok.txt', 'w').write('CLI_OK')",
                ],
                cwd=str(_GX_H), capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue((ws_cli / "work" / "out" / "cli_ok.txt").is_file())
            self.assertEqual((ws_cli / "work" / "out" / "cli_ok.txt").read_text(encoding="utf-8").strip(), "CLI_OK")

    def test_03_heterogeneous_delegate_gpu_lease_and_conflict_checked_apply(self) -> None:
        # 1. Verify route resolver for GX_MODEL_ROUTES, explicit prefixes, and provider auto-detection
        with mock.patch.dict(os.environ, {"GX_MODEL_ROUTES": json.dumps({"ds": {"backend": "api", "model": "deepseek-reasoner", "base_url": "https://api.deepseek.com/v1", "api_key_env": "DEEPSEEK_API_KEY"}}), "DEEPSEEK_API_KEY": "sk-test"}):
            r1 = resolve_child_route("ds", "high", default_model="gpt-6.3-astra", default_effort="max")
            self.assertEqual((r1["backend"], r1["model"], r1["effort"]), ("api", "deepseek-reasoner", "high"))
            r2 = resolve_child_route("api:kimi-k2", None, default_model="gpt-6.3-astra", default_effort="max")
            self.assertEqual((r2["backend"], r2["model"]), ("api", "kimi-k2"))
            r3 = resolve_child_route("codex:gpt-6.3-astra", "medium", default_model="gpt-6.3-astra", default_effort="max")
            self.assertEqual((r3["backend"], r3["model"], r3["effort"]), ("codex", "gpt-6.3-astra", "medium"))
            r4 = resolve_child_route("deepseek-chat", None, default_model="gpt-6.3-astra", default_effort="max")
            self.assertEqual((r4["backend"], r4["model"]), ("api", "deepseek-chat"))

        with tempfile.TemporaryDirectory(prefix="gx_v38a_hetero_") as td:
            root = Path(td)
            sess, store, alloc = _mk_session(root, n_gpus=4)
            try:
                (sess.work_dir / "model.py").write_text("SCORE = 0.50\n", encoding="utf-8")
                (sess.work_dir / "keep.txt").write_text("untouched\n", encoding="utf-8")

                # Blind seat MUST reject gpus=1
                with self.assertRaises(ScopeDenied):
                    sess.gx_delegate("Blind GPU attempt", blind=True, gpus=1)

                seen_info: dict[str, object] = {}
                def _fake_child(cid: str, _q: str, info: dict[str, object]) -> dict[str, object]:
                    seen_info.update(info)
                    # While child runs, 2 GPU slots must be leased exclusively to this seat!
                    self.assertEqual(len(alloc.list_slots()), 2)
                    wd = Path(str(info["work_dir"]))
                    (wd / "model.py").write_text("SCORE = 0.92\n", encoding="utf-8")
                    (wd / "new_feature.py").write_text("FEAT = True\n", encoding="utf-8")
                    return {"returncode": 0, "output_tail": "done"}

                sess.set_child_runner(_fake_child)
                d_res = sess.gx_delegate("Explore epistasis branch", base=".", model="api:deepseek-reasoner", effort="high", gpus=2)
                self.assertEqual(seen_info.get("model"), "api:deepseek-reasoner")
                self.assertEqual(seen_info.get("effort"), "high")
                self.assertEqual(len(str(seen_info.get("gpu_uuids") or "").split(",")), 2)
                # After child exits, GPU lease MUST be cleanly released (0 slots left)!
                self.assertEqual(alloc.list_slots(), [])
                # Main work_dir still untouched prior to apply
                self.assertEqual((sess.work_dir / "model.py").read_text(encoding="utf-8"), "SCORE = 0.50\n")

                # Apply winning branch via gx_exec("apply:<seat_id>")
                app_ok = sess.gx_exec(f"apply:{d_res['seat_id']}")
                self.assertTrue(app_ok["applied"], app_ok)
                self.assertEqual(app_ok["modified"], ["model.py"])
                self.assertEqual(app_ok["added"], ["new_feature.py"])
                self.assertEqual((sess.work_dir / "model.py").read_text(encoding="utf-8"), "SCORE = 0.92\n")
                self.assertTrue((sess.work_dir / "new_feature.py").is_file())

                # Conflict test: fork another branch, mutate main work_dir concurrently, verify fail-closed!
                def _conflict_child(cid: str, _q: str, info: dict[str, object]) -> dict[str, object]:
                    (Path(str(info["work_dir"])) / "model.py").write_text("SCORE = 0.99\n", encoding="utf-8")
                    return {"returncode": 0, "output_tail": "done"}

                sess.set_child_runner(_conflict_child)
                d2 = sess.gx_delegate("Competing branch", base=".")
                (sess.work_dir / "model.py").write_text("SCORE = 0.77\n", encoding="utf-8")
                app_conf = sess.gx_exec(f"apply:{d2['seat_id']}")
                self.assertFalse(app_conf["applied"])
                self.assertEqual(app_conf["conflicts"], ["model.py"])
                self.assertEqual((sess.work_dir / "model.py").read_text(encoding="utf-8"), "SCORE = 0.77\n")
            finally:
                sess.close()
                store.close()

    def test_04_live_pi_steer_bash_breakout_urgent_cancel_and_ro_watch(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx_v38a_steer_") as td:
            root = Path(td)
            sess, store, _alloc = _mk_session(root, n_gpus=2)
            # 1. Start a detached job; ordinary PI steer MUST NOT kill it!
            bg_j = sess.gx_exec("python3 -c \"import os, time; time.sleep(1.5); open(os.environ['GX_OUT_DIR'] + '/survived.txt', 'w').write('ALIVE')\"", bg=True)
            loop = ResearchAgentLoop(sess, llm=lambda *a, **k: {"content": "ok", "tool_calls": []})
            loop.send_pi_message("Focus on salt bridge contacts")
            inbox_p = sess.work_dir / ".gx_steer.inbox"
            self.assertTrue(inbox_p.is_file())
            self.assertIn("Focus on salt bridge contacts", inbox_p.read_text(encoding="utf-8"))
            # Foreground gx_exec surfaces pi_steer immediately without extra MCP calls
            ex_r = sess.gx_exec("echo hi")
            self.assertTrue(any("salt bridge" in m["text"] for m in ex_r.get("pi_steer") or ()))
            # Detached job must still survive ordinary steering!
            w_j = sess.gx_exec(f"wait:{bg_j['job_id']}")
            self.assertEqual(w_j["jobs"][bg_j["job_id"]]["status"], "SUCCEEDED")
            self.assertEqual(Path(w_j["jobs"][bg_j["job_id"]]["output_paths"]["survived.txt"]).read_text(encoding="utf-8").strip(), "ALIVE")

            # 2. Explicit cancel_jobs=True MUST cancel active jobs cleanly
            bg_c = sess.gx_exec("python3 -c \"import time; time.sleep(20)\"", bg=True)
            loop.send_pi_message("Abort wrong sweep", cancel_jobs=True)
            self.assertEqual(sess.engine.wait(bg_c["job_id"], timeout_seconds=10)["status"], "CANCELLED")

            # 3. Read-only watch snapshot works without write locks
            wsnap = _read_only_watch_snapshot(root, run_id="run_v38a")
            self.assertEqual(wsnap["run_id"], "run_v38a")
            self.assertGreaterEqual(len(wsnap["jobs"]), 2)

            # 4. Live supervisor breaks pure-Bash blind spot via native codex resume while preserving detached job!
            fake_codex = root / "fake_codex.py"
            log_file = root / "fake_codex_calls.jsonl"
            fake_codex.write_text(
                f"#!{sys.executable}\n"
                "import json, sys, time\n"
                f"log_p = {str(log_file)!r}\n"
                "prompt = sys.stdin.read()\n"
                "args = sys.argv[1:]\n"
                "with open(log_p, 'a', encoding='utf-8') as fh:\n"
                "    fh.write(json.dumps({'args': args, 'prompt': prompt}) + '\\n')\n"
                "if 'resume' in args:\n"
                "    time.sleep(0.55)\n"
                "    print('RESUMED_OK', flush=True)\n"
                "    sys.exit(0)\n"
                "print('session id: 11111111-2222-3333-4444-555555555555', flush=True)\n"
                "time.sleep(15)\n",
                encoding="utf-8",
            )
            fake_codex.chmod(fake_codex.stat().st_mode | stat.S_IXUSR)

            # Clear previous unacked steer first
            for ob in store.pending_outbox("run_v38a"):
                store.ack(str(ob["idempotency_key"]))
            sync_steer_inbox(sess.work_dir, store, "run_v38a")

            bg_live = sess.gx_exec("python3 -c \"import os, time; time.sleep(1.2); open(os.environ['GX_OUT_DIR'] + '/intact.txt', 'w').write('INTACT')\"", bg=True)

            def _inject_steer() -> None:
                time.sleep(0.4)
                st_pi = open_store(root / "project.db")
                try:
                    with st_pi.tx():
                        eid_p = st_pi.append("run_v38a", "message.sent", "pi", {"issue": "default", "from": "pi", "to": "lead", "text": "PIVOT_NOW_TO_H2", "refs": []})
                        st_pi.enqueue_outbox(f"pi:run_v38a:lead:{eid_p}", eid_p)
                finally:
                    st_pi.close()

            t_pi = threading.Thread(target=_inject_steer, daemon=True)
            t_pi.start()
            with mock.patch.dict(os.environ, {"GX_CODEX_BIN": str(fake_codex), "GX_STEER_GRACE_SECONDS": "0.3"}):
                rc = _launch_codex_brain(
                    sess, workspace=root, rid="run_v38a", prompt_body="Run analysis",
                    model="gpt-6.3-astra", effort="high", codex_home=None, out_file=None,
                )
            t_pi.join(timeout=5.0)
            self.assertEqual(rc, 0)
            calls = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(calls), 2, calls)
            self.assertIn("resume", calls[1]["args"])
            self.assertIn("11111111-2222-3333-4444-555555555555", calls[1]["args"])
            self.assertIn("PIVOT_NOW_TO_H2", calls[1]["prompt"])

            # Detached job survived Codex supervisor interrupt & resume untouched!
            st_end = open_store(root / "project.db")
            try:
                eng_end = ComputeEngine(st_end, ArtifactStore(st_end, root / "objects"), BudgetLedger(st_end), jobs_root=root / "jobs", limits_provider=v3_limits_provider)
                done_live = eng_end.wait(bg_live["job_id"], timeout_seconds=10)
                self.assertEqual(done_live["status"], "SUCCEEDED")
            finally:
                st_end.close()

    def test_05_v38a_red_lines_schema_bytes_semis_and_lazy_boot(self) -> None:
        lead = resident_tool_schemas(blind=False)
        blind = resident_tool_schemas(blind=True)
        self.assertEqual(len(lead), 7)
        self.assertEqual(len(blind), 3)
        lead_bytes = len(json.dumps(lead, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        self.assertLessEqual(lead_bytes, 2800, f"LEAD_TOOLS exceeded 2800 B: {lead_bytes}")

        semis: list[str] = []
        for sub in ("v2", "v3"):
            for p in sorted((_GX_H / "gx_core" / sub).glob("*.py")):
                with p.open("rb") as fh:
                    semis.extend(f"{sub}/{p.name}:{tok.start[0]}" for tok in tokenize.tokenize(fh.readline) if tok.type == tokenize.OP and tok.string == ";")
        self.assertEqual(semis, [])

        # Boot snapshot must NOT load 224 legacy plugins!
        with tempfile.TemporaryDirectory(prefix="gx_v38a_boot_") as td:
            sess, store, alloc = _mk_session(Path(td), n_gpus=4, load_installed=True)
            try:
                snap = build_ambient_station_snapshot(sess.catalog, gpu_allocator=alloc, task="protein stability")
                self.assertIn("4x H800", snap)
                self.assertTrue(getattr(sess.catalog, "_libs_loaded", False))
                self.assertFalse(hasattr(sess.catalog, "_installed_loaded"))
            finally:
                sess.close()
                store.close()

    def test_06_codex_adversarial_p0_p1_regressions(self) -> None:
        from gx_core.errors import SchemaInvalid
        from gx_core.v3.workspaces import apply_workspace, fork_workspace, snapshot_workspace

        with tempfile.TemporaryDirectory(prefix="gx_v38a_adv_") as td:
            root = Path(td)
            sess, store, alloc = _mk_session(root, n_gpus=4)
            try:
                # 1. P0-01 + R2 P1-01: Live creator RESERVED seat stays active; dead creator RESERVED seat is cleanly released!
                from gx_core.capabilities import procs as _gx_procs
                acq_seat = alloc.acquire(
                    "seat:live_br:1", 8192, count=2,
                    owner_meta={"run_id": "run_v38a", "seat_id": "live_br", "kind": "seat_lease", "creator_pid": os.getpid(), "creator_started": _gx_procs.process_start_ticks(os.getpid(), raise_unreadable=False)},
                )
                rec1 = alloc.reconcile()
                self.assertIn("seat:live_br:1", rec1["active"])
                self.assertEqual(len(alloc.slots_for_job("seat:live_br:1")), 2)
                self.assertTrue(alloc.release_job_slots("seat:live_br:1", acq_seat["slots"], never_started=True))
                alloc.acquire("seat:dead_br:1", 8192, count=2, owner_meta={"run_id": "run_v38a", "seat_id": "dead_br", "kind": "seat_lease", "creator_pid": 999999, "creator_started": "dead"})
                rec_dead = alloc.reconcile()
                self.assertIn("seat:dead_br:1", rec_dead["released"])
                self.assertEqual(alloc.slots_for_job("seat:dead_br:1"), [])

                # 2. P1-10: Duplicate expected_uuid raises SchemaInvalid cleanly
                with self.assertRaises(SchemaInvalid):
                    alloc.acquire("dup_u", 8192, count=2, expected_uuid="GPU-00000000-0000-0000-0000-000000000000,GPU-00000000-0000-0000-0000-000000000000")

                # 3. P1-08: Failed gx_delegate(gpus=8) leaves ZERO ghost seat events or wakeup outbox entries!
                before_ev = store.conn.execute("SELECT COUNT(*) FROM events WHERE run_id='run_v38a' AND kind='subagent.spawned'").fetchone()[0]
                with self.assertRaises(ResourceDenied):
                    sess.gx_delegate("Too many GPUs", gpus=8)
                after_ev = store.conn.execute("SELECT COUNT(*) FROM events WHERE run_id='run_v38a' AND kind='subagent.spawned'").fetchone()[0]
                self.assertEqual(before_ev, after_ev)

                # 4. P1-06: Direct gx_exec(gpus=1, bg=True) MUST NOT bypass an older queued 4-GPU gang job!
                j2 = sess.gx_exec("python3 -c \"import time; time.sleep(1.0)\"", gpus=2, bg=True)
                j4 = sess.gx_exec("python3 -c \"import time; time.sleep(0.2)\"", gpus=4, bg=True)
                self.assertEqual(j4["status"], "QUEUED")
                j1_direct = sess.gx_exec("python3 -c \"import time; time.sleep(0.1)\"", gpus=1, bg=True)
                self.assertEqual(j1_direct["status"], "QUEUED")
                sess.gx_run("wait", params={"job_ids": [j2["job_id"], j4["job_id"], j1_direct["job_id"]], "mode": "all", "timeout_seconds": 30})
                self.assertEqual(alloc.list_slots(), [])

                # 5. P1-11: Explicit gpu_count=1 cleanly overrides a method default gpu.count=4
                (sess.work_dir / "multi_def.py").write_text(
                    "GX_METHOD_SPEC = {'id': 'multi-def@1', 'inputs': [], 'outputs': [], 'resources': {'cpu_threads': 1, 'wall_seconds': 60, 'gpu': {'memory_mib': 8192, 'count': 4, 'scope': 'script_gpu'}}}\n",
                    encoding="utf-8",
                )
                sp_m = sess.catalog.resolve_method("multi_def.py")
                assert sp_m is not None
                bc_1 = sp_m.to_bound_call(run_id="run_v38a", op_id="op_ov1", edges=(), params={}, ops={"gpu_count": 1}, artifacts=sess.artifacts, store=store, budget_ref="b1")
                self.assertIsNotNone(bc_1.resolved.gpu)
                self.assertNotIn("count", bc_1.resolved.gpu)
                self.assertEqual(bc_1.resolved.budget_amounts["gpu_jobs"], 1)

                # 6. P1-02: PI steer addressed to another seat ('reviewer') MUST NOT be stolen by lead!
                loop = ResearchAgentLoop(sess, llm=lambda *a, **k: {"content": "", "tool_calls": []})
                loop.send_pi_message("Reviewer only note", to="reviewer")
                self.assertEqual(sync_steer_inbox(sess.work_dir, store, "run_v38a", target_seat="lead"), [])
                self.assertEqual(len(sync_steer_inbox(sess.work_dir, store, "run_v38a", target_seat="reviewer")), 1)

                # 7. P2-04: Non-integer float gpus rejected cleanly via dispatch()
                with self.assertRaises(SchemaInvalid):
                    sess.dispatch("gx_exec", {"command": "echo hi", "gpus": 1.5})

                # 8. P0-02 + P0-03: apply_workspace protects >max_file_bytes large files AND rolls back on mid-apply I/O error!
                w_base = root / "w_apply"
                w_base.mkdir()
                (w_base / "a.txt").write_text("v0\n", encoding="utf-8")
                (w_base / "b.txt").write_text("b0\n", encoding="utf-8")
                snap = snapshot_workspace(w_base, root / "snaps", max_file_bytes=16)
                br = fork_workspace(Path(snap["path"]), root / "br_apply")
                (w_base / "big.bin").write_bytes(b"X" * 64)  # > max_file_bytes=16 in target!
                (br / "big.bin").write_bytes(b"small")
                res_big = apply_workspace(Path(snap["path"]), br, w_base, max_file_bytes=16)
                self.assertFalse(res_big["applied"])
                self.assertIn("big.bin", res_big["conflicts"])
                self.assertEqual((w_base / "big.bin").read_bytes(), b"X" * 64)
                (br / "big.bin").unlink()
                (br / "a.txt").write_text("v1\n", encoding="utf-8")
                (br / "b.txt").write_text("b1\n", encoding="utf-8")
                orig_replace = os.replace
                calls_n = {"n": 0}
                def _fail_second(src: object, dst: object) -> None:
                    calls_n["n"] += 1
                    if calls_n["n"] == 2:
                        raise OSError("simulated disk full")
                    orig_replace(src, dst)
                with mock.patch("gx_core.v3.workspaces.os.replace", side_effect=_fail_second):
                    with self.assertRaises(OSError):
                        apply_workspace(Path(snap["path"]), br, w_base, max_file_bytes=1024)
                # Both a.txt and b.txt MUST be rolled back to v0 / b0!
                self.assertEqual((w_base / "a.txt").read_text(encoding="utf-8"), "v0\n")
                self.assertEqual((w_base / "b.txt").read_text(encoding="utf-8"), "b0\n")

                # 8b. R2 P0-02: File that grew past max_file_bytes in branch checkpoint MUST report conflict, NOT delete target!
                (br / "a.txt").write_bytes(b"Z" * 64)
                br_snap = snapshot_workspace(br, root / "br_snaps", max_file_bytes=16)
                self.assertIn("a.txt", br_snap["skipped_large"])
                res_grow = apply_workspace(Path(snap["path"]), Path(br_snap["path"]), w_base, max_file_bytes=16)
                self.assertFalse(res_grow["applied"])
                self.assertIn("a.txt", res_grow["conflicts"])
                self.assertEqual((w_base / "a.txt").read_text(encoding="utf-8"), "v0\n")

                # 9. P1-14 + R2 P1-02: apply_branch rejects running branch; detached launch error persists FAILED completion!
                def _boom_det(_cid: str, _q: str, _i: dict[str, object]) -> dict[str, object]:
                    raise RuntimeError("boom_detach")
                _boom_det._supports_detached_bg = True  # type: ignore[attr-defined]
                sess.set_child_runner(_boom_det)
                with self.assertRaises(RuntimeError):
                    sess.gx_delegate("Failing detach", background=True, gpus=1)
                self.assertEqual(alloc.list_slots(), [])
                failed_evs = store.conn.execute("SELECT COUNT(*) FROM events WHERE run_id='run_v38a' AND kind='subagent.completed'").fetchone()[0]
                self.assertGreaterEqual(failed_evs, 1)

                ev_hold = threading.Event()
                sess.set_child_runner(lambda _cid, _q, _i: (ev_hold.wait(timeout=5.0), {"returncode": 0})[1])
                bg_br = sess.gx_delegate("Still running branch", base=".", background=True)
                with self.assertRaises(SchemaInvalid):
                    sess.gx_exec(f"apply:{bg_br['seat_id']}")
                ev_hold.set()
                for t_bg in list(sess._bg_threads.values()):
                    t_bg.join(timeout=5.0)
            finally:
                sess.close()
                store.close()

    def test_07_codex_r3_final_counterexamples(self) -> None:
        from gx_core.v2.compute import BoundCall
        from gx_core.v2.ops_policy import compute_science_key, resolve_policy
        from gx_core.v3.mcp_server import _gpu_lease_op
        from gx_core.v3.workspaces import apply_workspace, fork_workspace, snapshot_workspace

        with tempfile.TemporaryDirectory(prefix="gx_v38a_r3_") as td:
            root = Path(td)
            # 1. R3 P1-04 exact counterexample: GPU A & C free, B busy, older job pinned A+B -> later unpinned 1-GPU job MUST pick GPU C (never steal A!)
            sess, store, alloc = _mk_session(root / "ws3", n_gpus=3)
            try:
                uA, uB, uC = [d["uuid"] for d in _fake_devices(3)]
                # Occupy GPU B exclusively
                jB = alloc.acquire("hold_B", 8192, expected_uuid=uB, exclusive=True)
                # Queue older job pinned to A+B (blocked because B is busy)
                res_ab = resolve_policy(
                    "exec.shell@1",
                    base_resources={"cpu_threads": 1, "wall_seconds": 60, "memory_mib": None, "gpu": {"memory_mib": 8192, "count": 2, "scope": "script_gpu"}},
                    limits=v3_limits_provider(), expected_gpu={"uuid": f"{uA},{uB}", "name": "NVIDIA H800 80GB HBM3", "total_mib": 81559}, enforce_time_limits=False,
                )
                bc_ab = BoundCall(
                    run_id="run_v38a", op_id="op_pin_ab", capability_version="exec.shell@1",
                    science_key=compute_science_key("exec.shell@1", code_closure="ab", inputs=(), params={}),
                    resolved=res_ab, inputs=(), params={}, argv_template=("/bin/sh", "-c", 'exec /bin/sh -c "$GX_EXEC_CMD"'),
                    budget_ref="b1", cwd=str(sess.work_dir), launch_env={"GX_EXEC_CMD": "echo ab"},
                )
                j_ab = sess.engine.submit(bc_ab)
                # Queue later unpinned 1-GPU job; pump MUST give it GPU C and NEVER steal GPU A!
                res_1 = resolve_policy(
                    "exec.shell@1",
                    base_resources={"cpu_threads": 1, "wall_seconds": 60, "memory_mib": None, "gpu": {"memory_mib": 8192, "scope": "script_gpu"}},
                    limits=v3_limits_provider(), enforce_time_limits=False,
                )
                bc_1 = BoundCall(
                    run_id="run_v38a", op_id="op_unpin_1", capability_version="exec.shell@1",
                    science_key=compute_science_key("exec.shell@1", code_closure="u1", inputs=(), params={}),
                    resolved=res_1, inputs=(), params={}, argv_template=("/bin/sh", "-c", 'exec /bin/sh -c "$GX_EXEC_CMD"'),
                    budget_ref="b1", cwd=str(sess.work_dir),
                    launch_env={"GX_EXEC_CMD": "python3 -c \"import os; open(os.environ['GX_OUT_DIR'] + '/u.txt', 'w').write(os.environ.get('CUDA_VISIBLE_DEVICES', ''))\""},
                )
                j_u1 = sess.engine.submit(bc_1)
                launched = sess._reconcile_and_pump()
                self.assertIn(j_u1["job_id"], launched)
                self.assertNotIn(j_ab["job_id"], launched)
                w1 = sess.gx_run("wait", params={"job_ids": [j_u1["job_id"]], "mode": "all", "timeout_seconds": 15})
                picked_u = Path(w1["jobs"][j_u1["job_id"]]["output_paths"]["u.txt"]).read_text(encoding="utf-8").strip()
                self.assertEqual(picked_u, uC, f"Unpinned 1-GPU job stole reserved GPU A ({picked_u}) instead of free GPU C ({uC})!")
                sess.engine.cancel(j_ab["job_id"], owner="host", reason="cleanup")
                alloc.release_job_slots("hold_B", jB["slots"], never_started=True)

                # 2. R3 P1-05: Second slot proof invalidated -> commit_drained_slots deletes ZERO of the 2 slots!
                acq2 = alloc.acquire("atomic_del_2", 8192, count=2)
                p0 = alloc.drain(acq2["slots"][0]["uuid"], acq2["slots"][0]["slot"], "atomic_del_2", acq2["slots"][0]["token"], never_started=True)
                p1 = alloc.drain(acq2["slots"][1]["uuid"], acq2["slots"][1]["slot"], "atomic_del_2", acq2["slots"][1]["token"], never_started=True)
                bad_p1 = {**p1, "proof_token": "tampered_invalid_token"}
                self.assertFalse(alloc.commit_drained_slots("atomic_del_2", [(acq2["slots"][0], p0), (acq2["slots"][1], bad_p1)]))
                self.assertEqual(len(alloc.slots_for_job("atomic_del_2")), 2)
                # Subset (only 1 of 2 slots) also rejected!
                self.assertFalse(alloc.commit_drained_slots("atomic_del_2", [(acq2["slots"][0], p0)]))
                self.assertEqual(len(alloc.slots_for_job("atomic_del_2")), 2)
                # Full valid pair deletes BOTH atomically!
                self.assertTrue(alloc.commit_drained_slots("atomic_del_2", [(acq2["slots"][0], p0), (acq2["slots"][1], p1)]))
                self.assertEqual(alloc.slots_for_job("atomic_del_2"), [])

                # 3. R3/R4 P1-01: Once _gpu_lease_op(..., 'launching') runs before Popen, NO path (sync, bg, or reconcile) can release via never_started=True!
                acq_l = alloc.acquire("seat:pre_popen:1", 8192, count=1, owner_meta={"run_id": "run_v38a", "seat_id": "pre_popen", "kind": "seat_lease", "creator_pid": 999999, "creator_started": "dead"})
                _gpu_lease_op({"db_path": str(alloc.path), "job_id": "seat:pre_popen:1", "slots": acq_l["slots"]}, "launching")
                rec_l = alloc.reconcile()
                self.assertIn("seat:pre_popen:1", rec_l["held_unknown"])
                self.assertFalse(alloc.release_job_slots("seat:pre_popen:1", acq_l["slots"], never_started=True))
                self.assertEqual(len(alloc.slots_for_job("seat:pre_popen:1")), 1)
                # Sync AND bg Popen-succeeds-then-bind-raises counterexamples MUST keep GPU slot held safely!
                for bg_flag in (False, True):
                    def _popen_then_bind_fail(_cid: str, _q: str, info_b: dict[str, object]) -> dict[str, object]:
                        _gpu_lease_op(info_b.get("gpu_lease"), "launching")
                        raise RuntimeError("bind_failed_after_popen")
                    _popen_then_bind_fail._supports_detached_bg = True  # type: ignore[attr-defined]
                    _popen_then_bind_fail._binds_gpu_lease = True  # type: ignore[attr-defined]
                    sess.set_child_runner(_popen_then_bind_fail)
                    before_held = len(alloc.list_slots())
                    with self.assertRaises(RuntimeError):
                        sess.gx_delegate(f"Bind fail bg={bg_flag}", background=bg_flag, gpus=1)
                    self.assertEqual(len(alloc.list_slots()), before_held + 1, f"GPU slot prematurely released on bind fail (bg={bg_flag})!")

                # 4. R3 P1-06: Rollback failure (missing backup or restore OSError) keeps backup directory on disk!
                w_rb = root / "w_rb"
                w_rb.mkdir()
                (w_rb / "x.txt").write_text("x0\n", encoding="utf-8")
                (w_rb / "y.txt").write_text("y0\n", encoding="utf-8")
                sn_rb = snapshot_workspace(w_rb, root / "sn_rb")
                br_rb = fork_workspace(Path(sn_rb["path"]), root / "br_rb")
                (br_rb / "x.txt").write_text("x1\n", encoding="utf-8")
                (br_rb / "y.txt").write_text("y1\n", encoding="utf-8")
                orig_rep = os.replace
                cnt_rep = {"n": 0}
                def _fail_apply_and_rb(src: object, dst: object) -> None:
                    cnt_rep["n"] += 1
                    if cnt_rep["n"] >= 2:
                        raise OSError("persistent disk error")
                    orig_rep(src, dst)
                with mock.patch("gx_core.v3.workspaces.os.replace", side_effect=_fail_apply_and_rb):
                    with self.assertRaises(OSError):
                        apply_workspace(Path(sn_rb["path"]), br_rb, w_rb)
                bak_dirs = list(w_rb.glob(".gx_apply_bak_*"))
                self.assertEqual(len(bak_dirs), 1, "Backup dir must be preserved when rollback fails!")
            finally:
                sess.close()
                store.close()


if __name__ == "__main__":
    unittest.main()
