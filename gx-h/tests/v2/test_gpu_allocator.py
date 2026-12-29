"""Stage 0 node-shared GPU allocator tests: real H800 multi-DB contention + fault injections."""
from __future__ import annotations

import json
from pathlib import Path
import signal
import tempfile
import threading
import time
import unittest

from gx_core import config
from gx_core.errors import OutcomeUnknown, ResourceDenied, StaleRevision
from gx_core.v2.artifacts import ArtifactStore, NamedInputEdge
from gx_core.v2.budgets import BudgetLedger
from gx_core.v2.compute import BoundCall, ComputeEngine
from gx_core.v2.gpu_allocator import GpuAllocator, default_device_probe
from gx_core.v2.ops_policy import compute_science_key, resolve_policy
from gx_core.v2.store import open_store


class TestStage0GpuAllocator(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_real_gpu_two_project_dbs_contention_and_shared_concurrency(self) -> None:
        probe = default_device_probe(timeout=5.0)
        if not probe.get("ok") or not probe.get("devices"):
            self.skipTest(f"no live GPU available: {probe}")
        dev = probe["devices"][0]
        free_mib = int(dev["memory_free_mib"])
        if free_mib < 16384:
            self.skipTest(f"insufficient live free VRAM ({free_mib} MiB) for real H800 contention test")

        node_db = self.root / "node_gpu.db"
        alloc_a = GpuAllocator(node_db)
        alloc_b = GpuAllocator(node_db)
        st_a, st_b = open_store(self.root / "projA.db"), open_store(self.root / "projB.db")
        try:
            # Project A and Project B share the real H800 up to max_slots=2 with 4096 MiB each.
            slot_a = alloc_a.acquire("job-A1", 4096, max_slots=2, min_free_mib=4096, owner_meta={"project_db": str(st_a.path)})
            slot_b = alloc_b.acquire("job-B1", 4096, max_slots=2, min_free_mib=4096, owner_meta={"project_db": str(st_b.path)})
            self.assertEqual(slot_a["uuid"], dev["uuid"])
            self.assertEqual(slot_b["uuid"], dev["uuid"])
            self.assertNotEqual(slot_a["slot"], slot_b["slot"])

            # Third concurrent acquisition across either project MUST be refused (no oversubscription!).
            with self.assertRaises(ResourceDenied) as ctx:
                alloc_a.acquire("job-A2", 4096, max_slots=2, min_free_mib=4096)
            self.assertEqual(ctx.exception.details.get("rule"), "gpu_slots_full")

            # Stale token refusal on bind_owner/release + unbound drain_proof refusal.
            with self.assertRaises(StaleRevision):
                alloc_a.bind_owner(slot_a["uuid"], slot_a["slot"], "job-A1", "wrong-token", {"x": 1})
            with self.assertRaises(OutcomeUnknown):
                alloc_a.release(slot_a["uuid"], slot_a["slot"], "job-A1", slot_a["token"], drain_proof={"proven_gone": True, "context_clear": True})

            # Real subprocess launched via ComputeEngine on Project A receives CUDA_VISIBLE_DEVICES=real UUID while Project B holds slot 1 untouched.
            arts_a = ArtifactStore(st_a, self.root / "artsA")
            bud_a = BudgetLedger(st_a)
            eng_a = ComputeEngine(st_a, arts_a, bud_a, self.root / "jobsA", gpu_allocator=alloc_a)
            run_a = st_a.create_run("proj-A")
            bud_a.init_budget("bA", {"job_submissions": 5, "cpu_seconds": 500, "gpu_jobs": 5, "gpu_minutes": 60})
            # Release slot_a cleanly (never started); wrong token with valid proof_a raises StaleRevision!
            proof_a = alloc_a.drain(slot_a["uuid"], slot_a["slot"], "job-A1", slot_a["token"], never_started=True)
            with self.assertRaises(StaleRevision):
                alloc_a.release(slot_a["uuid"], slot_a["slot"], "job-A1", "wrong-token", drain_proof=proof_a)
            alloc_a.release(slot_a["uuid"], slot_a["slot"], "job-A1", slot_a["token"], drain_proof=proof_a)

            lim = config.limits()
            lim["cpu"]["max_pool_workers"] = 8
            res = resolve_policy(
                "gpu-probe@1",
                base_resources={"cpu_threads": 1, "wall_seconds": 30, "memory_mib": 256, "gpu": {"memory_mib": 4096, "scope": "fold_orthogonal"}},
                limits=lim,
            )
            call = BoundCall(
                run_id=run_a["run_id"], op_id="gpu-op", capability_version="gpu-probe@1",
                argv_template=["{env.python}", "-c", "import json,os,pathlib,sys; pathlib.Path(sys.argv[1],'gpu.json').write_text(json.dumps({'cuda':os.environ.get('CUDA_VISIBLE_DEVICES')}))", "{out.dir}"],
                inputs=[], resolved=res, science_key=compute_science_key("gpu-probe@1", code_closure="g1", inputs=[]), budget_ref="bA",
            )
            j = eng_a.submit(call)
            eng_a.launch(j["job_id"], gpu_opts={"max_slots": 2, "min_free_mib": 4096})
            done = eng_a.wait(j["job_id"], timeout_seconds=15.0)
            self.assertEqual(done["status"], "SUCCEEDED")
            comp = arts_a.read_json(done["completion_ref"], run_id=run_a["run_id"])
            out_doc = arts_a.read_json(comp["outputs"]["gpu.json"]["artifact_ref"], run_id=run_a["run_id"])
            self.assertEqual(out_doc["cuda"], dev["uuid"])
            # Sibling slot_b on the same GPU is still intact and untouched!
            self.assertIsNotNone(alloc_b.slot_for_job("job-B1"))
            self.assertIsNone(alloc_a.slot_for_job(j["job_id"]))

            # Clean up slot_b.
            proof_b = alloc_b.drain(slot_b["uuid"], slot_b["slot"], "job-B1", slot_b["token"], never_started=True)
            alloc_b.release(slot_b["uuid"], slot_b["slot"], "job-B1", slot_b["token"], drain_proof=proof_b)
            self.assertEqual(alloc_a.list_slots(), [])
        finally:
            st_a.close()
            st_b.close()
            alloc_a.close()
            alloc_b.close()

    def test_lock_free_probe_retry_exhaustion_and_uuid_mismatch(self) -> None:
        node_db = self.root / "probe.db"
        calls = {"n": 0}
        probe_entered = threading.Event()
        allow_probe_finish = threading.Event()
        dev = {"index": 0, "uuid": "GPU-aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "name": "H800", "memory_used_mib": 1000, "memory_free_mib": 79000, "memory_total_mib": 80000}

        def flaky_probe(_t: float) -> dict:
            calls["n"] += 1
            if calls["n"] == 1:
                probe_entered.set()
                allow_probe_finish.wait(timeout=2.0)
                return {"ok": False, "reason": "timeout", "devices": []}
            return {"ok": True, "devices": [dev]}

        alloc1 = GpuAllocator(node_db, device_probe=flaky_probe, compute_apps_probe=lambda _t: {"ok": True, "apps": []}, sleep_fn=lambda _s: None)
        alloc2 = GpuAllocator(node_db, device_probe=lambda _t: {"ok": True, "devices": [dev]}, compute_apps_probe=lambda _t: {"ok": True, "apps": []})
        try:
            # Prove probe runs OUTSIDE SQLite lock: alloc2 writes while alloc1 is blocked inside probe!
            holder: dict = {}
            t = threading.Thread(target=lambda: holder.setdefault("slot", alloc1.acquire("j-retry", 4096, probe_attempts=2)))
            t.start()
            self.assertTrue(probe_entered.wait(timeout=2.0))
            s2 = alloc2.acquire("j-peer", 4096)
            self.assertEqual(s2["slot"], 0)
            allow_probe_finish.set()
            t.join(timeout=5.0)
            self.assertEqual(holder["slot"]["slot"], 1)
            self.assertEqual(calls["n"], 2)

            # UUID mismatch distinguished cleanly from unreadable probe.
            with self.assertRaises(ResourceDenied) as mctx:
                alloc2.acquire("j-bad-uuid", 4096, expected_uuid="GPU-99999999-9999-9999-9999-999999999999")
            self.assertEqual(mctx.exception.details.get("rule"), "gpu_uuid_mismatch")

            # Exhausted probe fails cleanly with gpu_probe_unavailable.
            dead_alloc = GpuAllocator(node_db, device_probe=lambda _t: {"ok": False, "reason": "timeout", "devices": []}, sleep_fn=lambda _s: None)
            try:
                with self.assertRaises(ResourceDenied) as ectx:
                    dead_alloc.acquire("j-dead-probe", 4096, probe_attempts=2)
                self.assertEqual(ectx.exception.details.get("rule"), "gpu_probe_unavailable")
            finally:
                dead_alloc.close()
        finally:
            alloc1.close()
            alloc2.close()

    def test_pid_reuse_zombies_delayed_context_crash_post_acquire_and_tamper(self) -> None:
        node_db = self.root / "faults.db"
        dev = {"index": 0, "uuid": "GPU-bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb", "name": "H800", "memory_used_mib": 1000, "memory_free_mib": 79000, "memory_total_mib": 80000}
        state = {
            "group_members": [],
            "group_zombies": [{"pid": 7777, "start_ticks": "100"}],
            "apps": [{"uuid": dev["uuid"], "pid": 7777, "used_mib": 2048}],
            "live_ticks": {7777: "999999"},  # PID 7777 reused by unrelated process!
            "signals_sent": [],
        }
        alloc = GpuAllocator(
            node_db,
            device_probe=lambda _t: {"ok": True, "devices": [dev]},
            compute_apps_probe=lambda _t: {"ok": True, "apps": list(state["apps"])},
            group_probe=lambda _pgid: {"members": list(state["group_members"]), "zombies": list(state["group_zombies"])},
            pid_start_fn=lambda pid: state["live_ticks"].get(pid),
            signal_pg_fn=lambda pgid, sig: state["signals_sent"].append((pgid, sig)),
            sleep_fn=lambda _s: None,
        )
        try:
            # 1. PID reuse + zombie + delayed GPU context:
            #    - NEVER signals reused PID!
            #    - Zombie holds slot (proven_gone=False -> release raises OutcomeUnknown)!
            #    - Delayed GPU context holds slot even after zombie gone (context_clear=False)!
            #    - Only once BOTH zombie AND context clear can token-gated release succeed!
            s = alloc.acquire("j-fault", 8192)
            alloc.bind_owner(s["uuid"], s["slot"], "j-fault", s["token"], {"pgid": 7777, "tool_pid": 7777, "tool_started": "100"}, state="RUNNING")

            p1 = alloc.drain(s["uuid"], s["slot"], "j-fault", s["token"], terminate=True, cleanup_timeout_s=0.0)
            self.assertEqual(state["signals_sent"], [], "must NEVER signal a reused PID")
            self.assertFalse(p1["proven_gone"])
            self.assertEqual(p1["gone_reason"], "zombies_remaining")
            self.assertFalse(p1["context_clear"])
            with self.assertRaises(OutcomeUnknown):
                alloc.release(s["uuid"], s["slot"], "j-fault", s["token"], drain_proof=p1)
            self.assertIsNotNone(alloc.slot_for_job("j-fault"))

            # Clear zombie, keep residual GPU context -> still MUST refuse release!
            state["group_zombies"] = []
            p2 = alloc.drain(s["uuid"], s["slot"], "j-fault", s["token"], terminate=False, cleanup_timeout_s=0.0)
            self.assertTrue(p2["proven_gone"])
            self.assertFalse(p2["context_clear"])
            with self.assertRaises(OutcomeUnknown):
                alloc.release(s["uuid"], s["slot"], "j-fault", s["token"], drain_proof=p2)
            self.assertIsNotNone(alloc.slot_for_job("j-fault"))

            # Clear residual GPU context -> now release succeeds!
            state["apps"] = []
            p3 = alloc.drain(s["uuid"], s["slot"], "j-fault", s["token"], terminate=False, cleanup_timeout_s=0.0)
            self.assertTrue(p3["ready_to_release"])
            self.assertTrue(alloc.release(s["uuid"], s["slot"], "j-fault", s["token"], drain_proof=p3))
            self.assertIsNone(alloc.slot_for_job("j-fault"))

            # 2. Crash post-acquire BEFORE fork -> reconcile fences launch & releases slot!
            st = open_store(self.root / "projC.db")
            arts = ArtifactStore(st, self.root / "artsC")
            bud = BudgetLedger(st)
            eng = ComputeEngine(st, arts, bud, self.root / "jobsC", gpu_allocator=alloc)
            run = st.create_run("proj-C")
            bud.init_budget("bC", {"job_submissions": 5, "cpu_seconds": 500, "gpu_jobs": 5, "gpu_minutes": 60})
            lim = config.limits()
            lim["cpu"]["max_pool_workers"] = 8
            res = resolve_policy(
                "gpu-crash@1",
                base_resources={"cpu_threads": 1, "wall_seconds": 30, "memory_mib": 256, "gpu": {"memory_mib": 4096, "scope": "fold_orthogonal"}},
                limits=lim,
            )
            call = BoundCall(
                run_id=run["run_id"], op_id="post-acq", capability_version="gpu-crash@1",
                argv_template=["{env.python}", "-c", "import pathlib,sys; pathlib.Path(sys.argv[1],'o.txt').write_text('ABCD')", "{out.dir}"],
                inputs=[], resolved=res, science_key=compute_science_key("gpu-crash@1", code_closure="c1", inputs=[]), budget_ref="bC",
            )
            j_crash = eng.submit(call)
            with self.assertRaises(RuntimeError):
                eng.launch(j_crash["job_id"], fault_hooks={"after_gpu_acquire": lambda *_a: (_ for _ in ()).throw(RuntimeError("crash"))})
            self.assertIsNotNone(alloc.slot_for_job(j_crash["job_id"]))
            rec_gpu = alloc.reconcile({str(st.path): st})
            self.assertIn(j_crash["job_id"], rec_gpu["released"])
            self.assertIsNone(alloc.slot_for_job(j_crash["job_id"]))
            claim_doc = json.loads((eng.job_dir(j_crash["job_id"]) / "launch.claim").read_text(encoding="utf-8"))
            self.assertEqual(claim_doc["mode"], "FENCED")
            st_done = eng.reconcile_job(j_crash["job_id"])
            self.assertEqual(st_done["status"], "FAILED")
            self.assertEqual(bud.reservation_for_job(j_crash["job_id"])["status"], "RELEASED")

            # 3. Same-length byte tampering of staged output -> FAILED (never SUCCEEDED!), GPU slot cleanly released!
            state["apps"] = []
            call2 = BoundCall(
                run_id=run["run_id"], op_id="tamper-op", capability_version="gpu-crash@1",
                argv_template=["{env.python}", "-c", "import pathlib,sys; pathlib.Path(sys.argv[1],'o.txt').write_text('ABCD')", "{out.dir}"],
                inputs=[], resolved=res, science_key=compute_science_key("gpu-crash@1", code_closure="c2", inputs=[]), budget_ref="bC",
            )
            j_tamp = eng.submit(call2)
            eng.launch(j_tamp["job_id"])
            jdir = eng.job_dir(j_tamp["job_id"])
            deadline = time.monotonic() + 10.0
            while not (jdir / "outcome.json").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue((jdir / "outcome.json").exists(), "runner did not produce outcome.json")
            # Same-length byte tamper: 'ABCD' -> 'WXYZ'
            (jdir / "out" / "o.txt").write_text("WXYZ", encoding="utf-8")
            done_tamp = eng.reconcile_job(j_tamp["job_id"])
            self.assertEqual(done_tamp["status"], "FAILED")
            self.assertIsNone(alloc.slot_for_job(j_tamp["job_id"]))

            # 4. Delayed GPU context on ComputeEngine -> OUTCOME_UNKNOWN holds slot & budget -> clears -> converges in same Run!
            state["group_members"] = []
            state["group_zombies"] = []
            call3 = BoundCall(
                run_id=run["run_id"], op_id="delayed-ctx", capability_version="gpu-crash@1",
                argv_template=["{env.python}", "-c", "import pathlib,sys; pathlib.Path(sys.argv[1],'ok.txt').write_text('DONE')", "{out.dir}"],
                inputs=[], resolved=res, science_key=compute_science_key("gpu-crash@1", code_closure="c3", inputs=[]), budget_ref="bC",
            )
            j_ctx = eng.submit(call3)
            state["apps"] = [{"uuid": dev["uuid"], "job_id": j_ctx["job_id"], "pid": 424242, "used_mib": 1024}]
            eng.launch(j_ctx["job_id"])
            jdir3 = eng.job_dir(j_ctx["job_id"])
            deadline = time.monotonic() + 10.0
            while not (jdir3 / "outcome.json").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            mid_ctx = eng.reconcile_job(j_ctx["job_id"])
            self.assertEqual(mid_ctx["status"], "OUTCOME_UNKNOWN")
            self.assertIsNotNone(alloc.slot_for_job(j_ctx["job_id"]))
            self.assertEqual(bud.reservation_for_job(j_ctx["job_id"])["status"], "ACTIVE")
            # Context clears -> same Run converges to SUCCEEDED, settles budget once, releases GPU slot!
            state["apps"] = []
            fin_ctx = eng.reconcile_job(j_ctx["job_id"])
            self.assertEqual(fin_ctx["status"], "SUCCEEDED")
            self.assertIsNone(alloc.slot_for_job(j_ctx["job_id"]))
            self.assertEqual(bud.reservation_for_job(j_ctx["job_id"])["status"], "SETTLED")

            # 5. Dead runner (LOST) does NOT release slot; timeout-then-cancel preserves started/wall/cost!
            res_short = resolve_policy(
                "gpu-short@1",
                base_resources={"cpu_threads": 1, "wall_seconds": 1, "memory_mib": 256, "gpu": {"memory_mib": 4096, "scope": "fold_orthogonal"}},
                limits=lim,
            )
            call_to = BoundCall(
                run_id=run["run_id"], op_id="timeout-cancel", capability_version="gpu-short@1",
                argv_template=["{env.python}", "-c", "import time; time.sleep(5)"],
                inputs=[], resolved=res_short, science_key=compute_science_key("gpu-short@1", code_closure="c4", inputs=[]), budget_ref="bC",
            )
            j_to = eng.submit(call_to)
            eng.launch(j_to["job_id"])
            jdir_to = eng.job_dir(j_to["job_id"])
            deadline = time.monotonic() + 10.0
            while not (jdir_to / "outcome.json").exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue((jdir_to / "outcome.json").exists())
            # Cancel AFTER timeout outcome already written -> observes FAILED (timed_out), preserves started=True & wall_seconds=1 & cost!
            after_cancel = eng.cancel(j_to["job_id"], reason="late_cancel")
            self.assertEqual(after_cancel["status"], "FAILED")
            self.assertEqual(after_cancel["resources"]["wall_seconds"], 1)
            comp_to = arts.read_json(after_cancel["completion_ref"], run_id=run["run_id"])
            self.assertTrue(comp_to["started"])
            self.assertTrue(comp_to["timed_out"])
            self.assertGreater(comp_to["actual_usage"]["cpu_seconds"], 0)
            self.assertIsNone(alloc.slot_for_job(j_to["job_id"]))

            # Runner death (LOST) with unproven active process -> slot stays HELD_UNKNOWN, NEVER released!
            s_lost = alloc.acquire("j-runner-dead", 4096, owner_meta={"project_db": str(st.path)})
            alloc.bind_owner(s_lost["uuid"], s_lost["slot"], "j-runner-dead", s_lost["token"], {"runner_pid": 999998, "runner_started": "1", "pgid": 999997}, state="RUNNING")
            state["group_members"] = [{"pid": 999997, "start_ticks": "55"}]
            rec_lost = alloc.reconcile({str(st.path): st})
            self.assertIn("j-runner-dead", rec_lost["held_unknown"])
            self.assertIsNotNone(alloc.slot_for_job("j-runner-dead"))
            state["group_members"] = []
            rec_lost2 = alloc.reconcile({str(st.path): st})
            self.assertIn("j-runner-dead", rec_lost2["released"])
            self.assertIsNone(alloc.slot_for_job("j-runner-dead"))

            # 6. Cross-job proof & obsolete proof MUST be refused, and runner_pid NEVER authorizes signalling another pgid!
            state["group_members"] = [{"pid": 8888, "start_ticks": "900"}]
            state["live_ticks"] = {8888: "900", 5555: "123"}
            state["signals_sent"].clear()
            sa = alloc.acquire("j-cross-a", 4096)
            sb = alloc.acquire("j-cross-b", 4096)
            alloc.bind_owner(sb["uuid"], sb["slot"], "j-cross-b", sb["token"], {"pgid": 8888, "runner_pid": 5555, "runner_started": "123"}, state="RUNNING")
            pa = alloc.drain(sa["uuid"], sa["slot"], "j-cross-a", sa["token"], never_started=True)
            pb_bad = alloc.drain(sb["uuid"], sb["slot"], "j-cross-b", sb["token"], terminate=True, cleanup_timeout_s=0.0)
            self.assertEqual(state["signals_sent"], [], "runner_pid must NEVER authorize signalling a different pgid")
            self.assertFalse(pb_bad["ready_to_release"])
            with self.assertRaises(OutcomeUnknown):
                alloc.release(sb["uuid"], sb["slot"], "j-cross-b", sb["token"], drain_proof=pa)
            self.assertIsNotNone(alloc.slot_for_job("j-cross-b"))
            # Obsolete proof superseded by HELD_UNKNOWN MUST also be refused!
            state["group_members"] = []
            pb_ok_old = alloc.drain(sb["uuid"], sb["slot"], "j-cross-b", sb["token"], terminate=False, cleanup_timeout_s=0.0)
            self.assertTrue(pb_ok_old["ready_to_release"])
            state["apps"] = [{"uuid": dev["uuid"], "pid": 8888, "used_mib": 1024}]
            pb_new_bad = alloc.drain(sb["uuid"], sb["slot"], "j-cross-b", sb["token"], terminate=False, cleanup_timeout_s=0.0)
            self.assertFalse(pb_new_bad["ready_to_release"])
            with self.assertRaises(OutcomeUnknown):
                alloc.release(sb["uuid"], sb["slot"], "j-cross-b", sb["token"], drain_proof=pb_ok_old)
            self.assertIsNotNone(alloc.slot_for_job("j-cross-b"))
            state["apps"] = []
            pb_final = alloc.drain(sb["uuid"], sb["slot"], "j-cross-b", sb["token"], terminate=False, cleanup_timeout_s=0.0)
            alloc.release(sb["uuid"], sb["slot"], "j-cross-b", sb["token"], drain_proof=pb_final)
            alloc.release(sa["uuid"], sa["slot"], "j-cross-a", sa["token"], drain_proof=pa)

            # 7. Descendant (including detached start_new_session child) PID still holding GPU context keeps slot held!
            desc_code = (
                "import pathlib,subprocess,sys; "
                "p=subprocess.Popen(['/bin/sleep','1.0'],start_new_session=True); "
                "pathlib.Path(sys.argv[1],'pid.txt').write_text(str(p.pid))"
            )
            call_desc = BoundCall(
                run_id=run["run_id"], op_id="desc-ctx", capability_version="gpu-crash@1",
                argv_template=["{env.python}", "-c", desc_code, "{out.dir}"],
                inputs=[], resolved=res, science_key=compute_science_key("gpu-crash@1", code_closure="c5", inputs=[]), budget_ref="bC",
            )
            j_desc = eng.submit(call_desc)
            eng.launch(j_desc["job_id"])
            jd = eng.job_dir(j_desc["job_id"])
            deadline = time.monotonic() + 10.0
            while not (jd / "outcome.json").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            out_desc = json.loads((jd / "outcome.json").read_text(encoding="utf-8"))
            child_pid = int((jd / "out" / "pid.txt").read_text(encoding="utf-8"))
            self.assertIn(child_pid, out_desc["observed_pids"])
            self.assertTrue(out_desc["cleanup"]["had_descendants"])
            state["apps"] = [{"uuid": dev["uuid"], "pid": child_pid, "used_mib": 512}]
            mid_desc = eng.reconcile_job(j_desc["job_id"])
            self.assertEqual(mid_desc["status"], "OUTCOME_UNKNOWN")
            self.assertIsNotNone(alloc.slot_for_job(j_desc["job_id"]))
            state["apps"] = []
            fin_desc = eng.reconcile_job(j_desc["job_id"])
            self.assertEqual(fin_desc["status"], "FAILED")
            self.assertIsNone(alloc.slot_for_job(j_desc["job_id"]))

            # 8. Concurrent overlapping drain(): earlier probe returning empty AFTER newer HELD_UNKNOWN MUST be superseded!
            a_entered, a_resume = threading.Event(), threading.Event()
            apps_b = [{"uuid": dev["uuid"], "pid": 8888, "used_mib": 512}]
            alloc_a2 = GpuAllocator(
                node_db,
                device_probe=lambda _t: {"ok": True, "devices": [dev]},
                compute_apps_probe=lambda _t: (a_entered.set(), a_resume.wait(timeout=3.0), {"ok": True, "apps": []})[2],
                group_probe=lambda _pg: {"members": [], "zombies": []},
                sleep_fn=lambda _s: None,
            )
            alloc_b2 = GpuAllocator(
                node_db,
                device_probe=lambda _t: {"ok": True, "devices": [dev]},
                compute_apps_probe=lambda _t: {"ok": True, "apps": list(apps_b)},
                group_probe=lambda _pg: {"members": [], "zombies": []},
                sleep_fn=lambda _s: None,
            )
            try:
                so = alloc_b2.acquire("j-overlap", 4096)
                alloc_b2.bind_owner(so["uuid"], so["slot"], "j-overlap", so["token"], {"pgid": 8888, "tool_pid": 8888, "tool_started": "50"}, state="RUNNING")
                res_a: dict = {}
                ta = threading.Thread(target=lambda: res_a.setdefault("p", alloc_a2.drain(so["uuid"], so["slot"], "j-overlap", so["token"], terminate=False, cleanup_timeout_s=0.0)))
                ta.start()
                self.assertTrue(a_entered.wait(timeout=3.0))
                pb_new = alloc_b2.drain(so["uuid"], so["slot"], "j-overlap", so["token"], terminate=False, cleanup_timeout_s=0.0)
                self.assertFalse(pb_new["ready_to_release"])
                a_resume.set()
                ta.join(timeout=5.0)
                self.assertFalse(res_a["p"]["ready_to_release"])
                self.assertEqual(res_a["p"]["context_reason"], "drain_superseded")
                self.assertEqual(alloc_b2.slot_for_job("j-overlap")["state"], "HELD_UNKNOWN")
                with self.assertRaises(OutcomeUnknown):
                    alloc_a2.release(so["uuid"], so["slot"], "j-overlap", so["token"], drain_proof=res_a["p"])
                apps_b.clear()
                pf = alloc_b2.drain(so["uuid"], so["slot"], "j-overlap", so["token"], terminate=False, cleanup_timeout_s=0.0)
                alloc_b2.release(so["uuid"], so["slot"], "j-overlap", so["token"], drain_proof=pf)
            finally:
                alloc_a2.close()
                alloc_b2.close()
            st.close()
        finally:
            alloc.close()


if __name__ == "__main__":
    unittest.main()
