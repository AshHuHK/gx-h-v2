"""Phase 14 Batch 3d tests: expanded CPU/worker pool freedom & VRAM-budgeted multi-slot GPU lease."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from gx_core import config as gx_config
from gx_core.jobs import capacity, executor, limits as job_limits, resource_guard, runner as job_runner


class TestPhase14Batch3dCpuGpuFreedom(unittest.TestCase):
    def test_01_live_limits_json_expands_cpu_gpu_and_worker_freedom(self):
        doc = gx_config.limits()
        self.assertEqual(doc["cpu"]["max_quota_fraction"], 0.85)
        self.assertIsNone(doc["cpu"]["max_pool_workers"])
        allowed, _ = capacity.effective_cpu_pool_limit(
            doc["cpu"],
            cpu={"cgroup_quota_cpus": 24.0, "logical_cpus": 224, "affinity_cpus": 224},
        )
        self.assertEqual(allowed, 20)
        self.assertEqual(doc["gpu"]["max_concurrent_gpu_jobs"], 3)
        self.assertEqual(doc["gpu"]["queue_max"], 12)
        self.assertEqual(doc["gpu"]["min_free_mib"], 8192)
        self.assertEqual(doc["gpu"]["max_self_memory_mib"], 73728)
        self.assertEqual(doc["gpu"]["max_wall_minutes"], 45)
        self.assertEqual(doc["gpu"]["queue_wait_seconds"], 3600)
        self.assertEqual(doc["run_budget"]["max_parallel_workers"], 16)
        self.assertEqual(doc["host_pool"]["max_slots"], 20)
        self.assertEqual(doc["research_budget"]["max_concurrent_active_paths"], 4)

    def test_02_parallel_gpu_queue_drain_and_queue_max(self):
        ahead3 = [{"job_id": f"j{i}", "wall_seconds": 1200, "tool_started_at": None} for i in range(3)]
        # With 3 concurrent slots, 3 jobs of 1200s drain in 1200s (not 3600s); <3 jobs ahead -> 0s!
        self.assertEqual(job_limits.gpu_queue_seconds_ahead(ahead3[:2], max_concurrent=3), 0)
        self.assertEqual(job_limits.gpu_queue_seconds_ahead(ahead3, max_concurrent=3), 1200)
        self.assertEqual(job_limits.gpu_queue_seconds_ahead(ahead3, max_concurrent=1), 3600)
        self.assertEqual(job_limits.gpu_queue_max({"gpu": {"queue_max": 12}}), 12)
        self.assertEqual(job_limits.gpu_queue_max({"gpu": {}}), 4)
        self.assertIsNone(
            job_limits.gpu_queue_finding(
                ahead3,
                limits={"gpu": {"max_concurrent_gpu_jobs": 3, "queue_wait_seconds": 1800}},
            )
        )
        self.assertIsNotNone(
            job_limits.gpu_queue_finding(
                ahead3,
                limits={"gpu": {"max_concurrent_gpu_jobs": 1, "queue_wait_seconds": 1800}},
            )
        )

    def test_03_vram_budgeted_multislot_gpu_lease_exclusive_jax_and_dead_pid_reap(self):
        td = Path(self.enterContext(tempfile.TemporaryDirectory()))
        limits_file = td / "limits.json"
        limits_doc = {
            "holds": [],
            "switches": {"gpu_jobs": {"value": True, "scope": ["fold_orthogonal", "generative_protein_design"]}},
            "gpu": {
                "min_free_mib": 8192,
                "max_self_memory_mib": 73728,
                "max_concurrent_gpu_jobs": 3,
                "queue_max": 12,
                "max_wall_minutes": 45,
                "queue_wait_seconds": 3600,
            },
        }
        limits_file.write_text(json.dumps(limits_doc), encoding="utf-8")
        lock_path = str(td / "gx-gpu-device-0.lock")

        def make_runner(job_id: str, need_mib: int, fake_pid: int, fake_started: str) -> tuple[job_runner.Runner, dict, int]:
            jdir = td / job_id
            jdir.mkdir(parents=True, exist_ok=True)
            gpu = {
                "device": 0, "need_mib": need_mib, "scope": "fold_orthogonal",
                "lock_path": lock_path, "min_free_mib": 8192, "max_concurrent": 3,
                "queue_timeout_seconds": 60, "sample_seconds": 2.0, "nvidia_smi": "/bin/true",
            }
            spec = {
                "job_id": job_id, "limits_path": str(limits_file), "hold_scope": "jobs",
                "timeout_seconds": 1200, "gpu": gpu,
            }
            r = object.__new__(job_runner.Runner)
            r.job_dir = str(jdir)
            r.spec = spec
            r.pid = fake_pid
            r.started = fake_started
            r._gpu_lease_shared = False
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o666)
            return r, gpu, fd

        live_procs = {1001: "11", 1002: "22", 1003: "33", 1004: "44", 1005: "55"}
        fake_reading = {"ok": True, "memory_total_mib": 81559, "memory_used_mib": 12000, "memory_free_mib": 69559, "utilization_pct": 10}

        with mock.patch.object(job_runner, "start_ticks", side_effect=lambda pid: live_procs.get(pid)), \
             mock.patch.object(job_runner, "read_gpu", side_effect=lambda *a, **kw: dict(fake_reading)):
            # 1) Three 8 GiB jobs acquire slots concurrently!
            r1, g1, fd1 = make_runner("j1", 8192, 1001, "11")
            r2, g2, fd2 = make_runner("j2", 8192, 1002, "22")
            r3, g3, fd3 = make_runner("j3", 8192, 1003, "33")
            r4, g4, fd4 = make_runner("j4", 8192, 1004, "44")
            try:
                ok1, _, ref1 = r1._try_acquire_gpu_lease(g1, fd1, None)
                ok2, _, ref2 = r2._try_acquire_gpu_lease(g2, fd2, None)
                ok3, _, ref3 = r3._try_acquire_gpu_lease(g3, fd3, None)
                ok4, _, ref4 = r4._try_acquire_gpu_lease(g4, fd4, None)
                self.assertEqual((ok1, ok2, ok3, ok4), (True, True, True, False))
                self.assertEqual((ref1, ref2, ref3, ref4), (None, None, None, None))
                self.assertEqual(len(job_runner.Runner._live_gpu_holders(g1)), 3)

                # Release j2 -> j4 now acquires immediately!
                r2._release_gpu_lease(g2, fd2); fd2 = None
                ok4_after, _, _ = r4._try_acquire_gpu_lease(g4, fd4, None)
                self.assertTrue(ok4_after)

                # Simulate crash of j1 (dead PID) + release j3, j4 -> dead PID auto-pruned!
                live_procs.pop(1001)
                r3._release_gpu_lease(g3, fd3); fd3 = None
                r4._release_gpu_lease(g4, fd4); fd4 = None
                self.assertEqual(job_runner.Runner._live_gpu_holders(g1), [])

                # 2) Heavy 64 GiB JAX job acquires EXCLUSIVELY on a clean 80 GiB card (free >= 63488 + 8192 = 71680)
                #    and blocks an 8 GiB job while running!
                fake_reading_clean = {"ok": True, "memory_total_mib": 81559, "memory_used_mib": 4000, "memory_free_mib": 77559, "utilization_pct": 0}
                with mock.patch.object(job_runner, "read_gpu", side_effect=lambda *a, **kw: dict(fake_reading_clean)):
                    r_jax, g_jax, fd_jax = make_runner("jax", 63488, 1005, "55")
                    r_small, g_small, fd_small = make_runner("small", 8192, 1002, "22")
                    try:
                        ok_jax, _, ref_jax = r_jax._try_acquire_gpu_lease(g_jax, fd_jax, None)
                        self.assertTrue(ok_jax, ref_jax)
                        holders = job_runner.Runner._live_gpu_holders(g_jax)
                        self.assertEqual(len(holders), 1)
                        self.assertTrue(holders[0]["exclusive"])
                        # 8 GiB job MUST NOT co-reside with exclusive 64 GiB JAX job!
                        ok_small, _, _ = r_small._try_acquire_gpu_lease(g_small, fd_small, None)
                        self.assertFalse(ok_small)

                        # Release JAX -> 8 GiB acquires, then JAX MUST wait while 8 GiB runs!
                        r_jax._release_gpu_lease(g_jax, fd_jax); fd_jax = None
                        ok_small2, _, _ = r_small._try_acquire_gpu_lease(g_small, fd_small, None)
                        self.assertTrue(ok_small2)
                        r_jax2, g_jax2, fd_jax2 = make_runner("jax2", 63488, 1005, "55")
                        try:
                            ok_jax2, _, _ = r_jax2._try_acquire_gpu_lease(g_jax2, fd_jax2, None)
                            self.assertFalse(ok_jax2)
                        finally:
                            r_jax2._release_gpu_lease(g_jax2, fd_jax2)
                    finally:
                        r_small._release_gpu_lease(g_small, fd_small)
                        if fd_jax is not None:
                            r_jax._release_gpu_lease(g_jax, fd_jax)

                # 3) Legacy max_concurrent_gpu_jobs=1 uses exclusive flock
                limits_doc["gpu"]["max_concurrent_gpu_jobs"] = 1
                limits_file.write_text(json.dumps(limits_doc), encoding="utf-8")
                rl1, gl1, fdl1 = make_runner("leg1", 8192, 1002, "22")
                rl2, gl2, fdl2 = make_runner("leg2", 8192, 1003, "33")
                try:
                    self.assertTrue(rl1._try_acquire_gpu_lease(gl1, fdl1, None)[0])
                    self.assertFalse(rl1._gpu_lease_shared)
                    self.assertFalse(rl2._try_acquire_gpu_lease(gl2, fdl2, None)[0])
                finally:
                    rl1._release_gpu_lease(gl1, fdl1)
                    rl2._release_gpu_lease(gl2, fdl2)
            finally:
                for rr, gg, ff in ((r1, g1, fd1), (r2, g2, fd2), (r3, g3, fd3), (r4, g4, fd4)):
                    if ff is not None:
                        rr._release_gpu_lease(gg, ff)

    def test_04_resource_guard_shared_budget_preserves_oom_free_floor(self):
        pol = resource_guard.policy_for(
            "macrocycle-boltz2-cofold-eval@9",
            {"cpu_threads": 4, "wall_seconds": 1200, "gpu": {"memory_mib": 8192, "scope": "generative_protein_design"}},
            gpu_min_free_mib=8192,
        )
        # Co-resident second 8 GiB job raises device delta to 14000 MiB (> single 8192, <= shared 16384), free=55000 -> OK!
        reading_ok = {"ok": True, "memory_total_mib": 81559, "memory_used_mib": 26559, "memory_free_mib": 55000}
        self.assertEqual(resource_guard.gpu_problem(reading_ok, 12559, pol), "shared_gpu_growth_limit")
        self.assertIsNone(resource_guard.gpu_problem(reading_ok, 12559, pol, shared_budget_mib=16384))
        # Hard free-floor OOM shield (< 8192 MiB free) ALWAYS triggers even with shared_budget_mib!
        reading_oom = {"ok": True, "memory_total_mib": 81559, "memory_used_mib": 75000, "memory_free_mib": 6559}
        self.assertEqual(resource_guard.gpu_problem(reading_oom, 65000, pol, shared_budget_mib=24576), "shared_gpu_free_floor")

    def test_05_jobs_tools_gpu_condition_executes_multislot_limits_and_queue_cap(self):
        import ast
        import builtins
        from gx_core import budgets
        from gx_core.context import Ctx
        from gx_core.jobs import tools as job_tools
        from gx_core.persistence import store

        # 1) Static undefined-name check across every gx_core/jobs/*.py module (prevents missing imports like limits_mod)
        jobs_dir = Path(job_tools.__file__).resolve().parent
        builtin_names = set(dir(builtins)) | {"__file__", "__name__", "__package__", "__doc__", "__spec__"}
        for py_path in sorted(jobs_dir.glob("*.py")):
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
            defined = set(builtin_names)
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    defined.add(node.name)
                elif isinstance(node, ast.Import):
                    for a in node.names:
                        defined.add((a.asname or a.name).split(".")[0])
                elif isinstance(node, ast.ImportFrom):
                    for a in node.names:
                        defined.add(a.asname or a.name)
                elif isinstance(node, ast.arg):
                    defined.add(node.arg)
                elif isinstance(node, ast.ExceptHandler) and node.name:
                    defined.add(node.name)
                elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                    defined.add(node.id)
            missing = sorted({
                node.id for node in ast.walk(tree)
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id not in defined
            })
            self.assertEqual(missing, [], f"Undefined names in {py_path.name}: {missing}")

        # 2) Direct execution of gpu_job_within_limits() against a real SQLite store + JobService + budget hold
        from gx_core.context import Principal
        from gx_core.persistence import records
        from gx_core.registry import Subject as RegSubject

        td = Path(self.enterContext(tempfile.TemporaryDirectory()))
        conn = store.open_store(td / "gx.db")
        self.addCleanup(conn.close)
        ctx = Ctx(conn=conn, principal=Principal(subject="test-actor", scope="operator"), tool="tests")
        budget_ref = budgets.create_root(conn, run_id=None, actor="test")
        with store.transaction(conn) as tx:
            run_id = records.create_run(tx, objective="Test GPU approval", project_ref="test-proj", actor="test", budget_ref=budget_ref)
        res_ref = budgets.reserve(
            conn,
            budget_ref=budget_ref,
            subject_kind="job",
            subject_id="gxj_test_gpu_1",
            amounts={"gpu_jobs": 1, "gpu_minutes": 20},
            actor="test",
        )["reservation_ref"]
        req_sha = "a" * 64
        man_sha = "b" * 64
        fake_manifest = {
            "id": "demo-gpu-cap",
            "version": 1,
            "resources": {"cpu_threads": 2, "wall_seconds": 1200, "gpu": {"memory_mib": 8192, "scope": "fold_orthogonal"}},
        }
        with store.transaction(conn):
            conn.execute(
                "INSERT INTO jobs(job_id, run_id, task_id, capability_id, capability_version, status, "
                "idempotency_key, submit_intent_json, input_manifest_ref, reservation_ref, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "gxj_test_gpu_1",
                    run_id,
                    None,
                    "demo-gpu-cap",
                    "demo-gpu-cap@1",
                    "CREATED",
                    "idem-gpu-1",
                    json.dumps({
                        "request_sha256": req_sha,
                        "capability_version": "demo-gpu-cap@1",
                        "manifest_sha256": man_sha,
                        "tighten": None,
                    }),
                    "gxa_fake_manifest",
                    res_ref,
                    "2026-12-22T00:00:00Z",
                ),
            )
        fake_preflight = {
            "observed_at": "2026-12-22T00:00:00Z",
            "selected_device": {"index": 0, "memory_free_mib": 64000, "utilization_pct": 5},
        }
        subj = RegSubject(kind="job", id="gxj_test_gpu_1", sha256=req_sha)
        with mock.patch.object(job_tools.registry, "candidate", return_value={"manifest_sha256": man_sha, "manifest": fake_manifest}), \
             mock.patch.object(job_tools.manifest_mod, "effective_resources", return_value=fake_manifest["resources"]), \
             mock.patch.object(job_tools.probe, "gpu_preflight", return_value=fake_preflight), \
             mock.patch.object(job_tools.probe, "assert_preflight_fresh", return_value=None):
            # 4 active GPU jobs (< queue_max=12) MUST PASS (previously rejected at old cap=4!)
            with mock.patch.object(job_tools.JobService, "active_gpu_jobs", return_value=[{"job_id": f"a{i}"} for i in range(4)]):
                res_ok = job_tools.gpu_job_within_limits(ctx, subject=subj, request={}, rule={})
                self.assertTrue(res_ok.ok, f"Expected pass under queue_max=12, got reasons={res_ok.reasons}")
                self.assertIn("at most 3 concurrent job(s)", res_ok.facts["concurrency"])
            # 12 active GPU jobs (== queue_max=12) MUST REFUSE cleanly!
            with mock.patch.object(job_tools.JobService, "active_gpu_jobs", return_value=[{"job_id": f"a{i}"} for i in range(12)]):
                res_full = job_tools.gpu_job_within_limits(ctx, subject=subj, request={}, rule={})
                self.assertFalse(res_full.ok)
                self.assertTrue(any("at most 12" in r for r in res_full.reasons), res_full.reasons)

    def test_06_launch_gate_transient_refusal_never_starts_tool_without_lease(self):
        """Codex R02 #1: transient launch_gate refusal inside queue MUST NOT run tool without lease (both 1-slot & 3-slot)."""
        for max_conc in (1, 3):
            td = Path(self.enterContext(tempfile.TemporaryDirectory()))
            lock_path = str(td / f"gpu-{max_conc}.lock")
            jdir = td / f"job-{max_conc}"
            jdir.mkdir(parents=True, exist_ok=True)
            spec = {
                "job_id": f"j-{max_conc}",
                "limits_path": str(td / "limits.json"),
                "hold_scope": "jobs",
                "timeout_seconds": 1200,
                "gpu": {
                    "device": 0, "need_mib": 8192, "scope": "fold_orthogonal",
                    "lock_path": lock_path, "min_free_mib": 8192, "max_concurrent": max_conc,
                    "queue_timeout_seconds": 60, "sample_seconds": 2.0, "nvidia_smi": "/bin/true",
                },
            }
            r = object.__new__(job_runner.Runner)
            r.job_dir = str(jdir)
            r.spec = spec
            r.pid = 2001
            r.started = "77"
            r.state = {}
            r.terminate_requested = False
            r._gpu_lease_shared = False
            r._notify = None
            r.last_heartbeat = 0.0

            ok_limits = {"holds": [], "gpu": {"max_concurrent_gpu_jobs": max_conc, "min_free_mib": 8192}}
            # Exact Codex R02 #1 sequence: OK -> transient refusal -> OK
            gate_seq = [(None, ok_limits), ("limits file briefly unreadable", {}), (None, ok_limits)]
            flock_calls = []
            run_tool_calls = []
            with mock.patch.object(job_runner, "launch_gate", side_effect=gate_seq), \
                 mock.patch.object(job_runner.fcntl, "flock", side_effect=lambda *a: flock_calls.append(a)), \
                 mock.patch.object(r, "run_tool", side_effect=lambda *a: run_tool_calls.append(a) or {"started": True}):
                outcome, lock_fd = r.execute()
                if lock_fd is not None:
                    r._release_gpu_lease(spec["gpu"], lock_fd)
            self.assertEqual(outcome["result"], job_runner.RESULT_REFUSED)
            self.assertFalse(outcome.get("started"))
            self.assertEqual(len(run_tool_calls), 0, f"run_tool called without lease for max_conc={max_conc}!")
            self.assertEqual(len(flock_calls), 0, f"flock called despite launch_gate refusal for max_conc={max_conc}!")
            self.assertFalse(Path(lock_path + ".leases.json").exists())

    def test_07_vram_oversubscription_single_job_headroom_and_exclusive_fifo_queue(self):
        """Codex R02 #2 + Architect R02 #1: zero unmaterialized oversubscription, single-job headroom, exclusive FIFO wait."""
        td = Path(self.enterContext(tempfile.TemporaryDirectory()))
        limits_file = td / "limits.json"
        limits_doc = {
            "holds": [],
            "switches": {"gpu_jobs": {"value": True, "scope": ["fold_orthogonal"]}},
            "gpu": {
                "min_free_mib": 8192,
                "max_self_memory_mib": 73728,
                "max_concurrent_gpu_jobs": 3,
                "queue_max": 12,
                "max_wall_minutes": 45,
                "queue_wait_seconds": 3600,
            },
        }
        limits_file.write_text(json.dumps(limits_doc), encoding="utf-8")
        lock_path = str(td / "gx-gpu-device-0.lock")

        def make_runner(job_id: str, need_mib: int, fake_pid: int, fake_started: str):
            jdir = td / job_id
            jdir.mkdir(parents=True, exist_ok=True)
            gpu = {
                "device": 0, "need_mib": need_mib, "scope": "fold_orthogonal",
                "lock_path": lock_path, "min_free_mib": 8192, "max_concurrent": 3,
                "queue_timeout_seconds": 60, "sample_seconds": 2.0, "nvidia_smi": "/bin/true",
            }
            spec = {"job_id": job_id, "limits_path": str(limits_file), "hold_scope": "jobs", "timeout_seconds": 1200, "gpu": gpu}
            r = object.__new__(job_runner.Runner)
            r.job_dir = str(jdir); r.spec = spec; r.pid = fake_pid; r.started = fake_started; r._gpu_lease_shared = False
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o666)
            return r, gpu, fd

        live_procs = {3001: "11", 3002: "22", 3003: "33"}
        # 1) Codex/Architect counterexample: 81920 total, 40960 external, 40960 free, min_free=8192, two 24576 MiB jobs
        reading_half = {"ok": True, "memory_total_mib": 81920, "memory_used_mib": 40960, "memory_free_mib": 40960, "utilization_pct": 10}
        with mock.patch.object(job_runner, "start_ticks", side_effect=lambda pid: live_procs.get(pid)), \
             mock.patch.object(job_runner, "read_gpu", side_effect=lambda *a, **kw: dict(reading_half)):
            r1, g1, fd1 = make_runner("oversub1", 24576, 3001, "11")
            r2, g2, fd2 = make_runner("oversub2", 24576, 3002, "22")
            try:
                ok1, _, ref1 = r1._try_acquire_gpu_lease(g1, fd1, None)
                self.assertTrue(ok1)
                self.assertIsNone(ref1)
                # Job 1 has NOT allocated yet (free still 40960): Job 2 MUST WAIT (24576+24576+8192=57344 > 40960)!
                ok2, _, ref2 = r2._try_acquire_gpu_lease(g2, fd2, None)
                self.assertFalse(ok2)
                self.assertIsNone(ref2)
                self.assertEqual(len(executor.gpu_leases(lock_path)), 1)
            finally:
                r1._release_gpu_lease(g1, fd1)
                r2._release_gpu_lease(g2, fd2)

        # 2) Architect single-job counterexample: free=24576, need=20480, min_free=8192 -> MUST REFUSE (28672 > 24576)!
        reading_tight = {"ok": True, "memory_total_mib": 81559, "memory_used_mib": 56983, "memory_free_mib": 24576, "utilization_pct": 10}
        with mock.patch.object(job_runner, "start_ticks", side_effect=lambda pid: live_procs.get(pid)), \
             mock.patch.object(job_runner, "read_gpu", side_effect=lambda *a, **kw: dict(reading_tight)):
            r3, g3, fd3 = make_runner("tight1", 20480, 3003, "33")
            try:
                ok3, _, ref3 = r3._try_acquire_gpu_lease(g3, fd3, None)
                self.assertFalse(ok3)
                self.assertIsNotNone(ref3)
                self.assertEqual(ref3[0], job_runner.RESULT_PREFLIGHT_REFUSED)
                self.assertEqual(executor.gpu_leases(lock_path), [])
            finally:
                r3._release_gpu_lease(g3, fd3)

        # 3) Codex FIFO exclusive queue estimate: 2 exclusive 2700s jobs on 3 slots -> 5400s (> 3600s -> refused!)
        two_excl = [
            {"job_id": "ex1", "wall_seconds": 2700, "memory_mib": 63488, "tool_started_at": None},
            {"job_id": "ex2", "wall_seconds": 2700, "memory_mib": 63488, "tool_started_at": None},
        ]
        self.assertEqual(
            job_limits.gpu_queue_seconds_ahead(two_excl, max_concurrent=3, exclusive_threshold_mib=36864),
            5400,
        )
        finding = job_limits.gpu_queue_finding(two_excl, limits=limits_doc)
        self.assertIsNotNone(finding)
        self.assertEqual(finding.details["ahead_seconds"], 5400)

    def test_08_unreadable_leases_file_never_overwrites_live_holders(self):
        """Codex + Architect R03: transient EIO reading .leases.json MUST NOT clobber live holders on acquire or release."""
        import builtins
        td = Path(self.enterContext(tempfile.TemporaryDirectory()))
        limits_file = td / "limits.json"
        limits_doc = {
            "holds": [],
            "switches": {"gpu_jobs": {"value": True, "scope": ["fold_orthogonal"]}},
            "gpu": {"min_free_mib": 8192, "max_self_memory_mib": 73728, "max_concurrent_gpu_jobs": 3, "max_wall_minutes": 45},
        }
        limits_file.write_text(json.dumps(limits_doc), encoding="utf-8")
        lock_path = str(td / "gx-gpu-device-0.lock")
        leases_path = lock_path + ".leases.json"

        def make_runner(job_id: str, need_mib: int, fake_pid: int, fake_started: str):
            jdir = td / job_id
            jdir.mkdir(parents=True, exist_ok=True)
            gpu = {
                "device": 0, "need_mib": need_mib, "scope": "fold_orthogonal",
                "lock_path": lock_path, "min_free_mib": 8192, "max_concurrent": 3,
                "queue_timeout_seconds": 60, "sample_seconds": 2.0, "nvidia_smi": "/bin/true",
            }
            spec = {"job_id": job_id, "limits_path": str(limits_file), "hold_scope": "jobs", "timeout_seconds": 1200, "gpu": gpu}
            r = object.__new__(job_runner.Runner)
            r.job_dir = str(jdir); r.spec = spec; r.pid = fake_pid; r.started = fake_started; r._gpu_lease_shared = False
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o666)
            return r, gpu, fd

        live_procs = {4001: "11", 4002: "22"}
        reading_half = {"ok": True, "memory_total_mib": 81920, "memory_used_mib": 40960, "memory_free_mib": 40960, "utilization_pct": 10}
        real_open = builtins.open

        with mock.patch.object(job_runner, "start_ticks", side_effect=lambda pid: live_procs.get(pid)), \
             mock.patch.object(job_runner, "read_gpu", side_effect=lambda *a, **kw: dict(reading_half)):
            # 1) Acquire EIO: A holds 24576, B hits EIO reading .leases.json -> B waits, A stays intact!
            r1, g1, fd1 = make_runner("a", 24576, 4001, "11")
            r2, g2, fd2 = make_runner("b", 24576, 4002, "22")
            try:
                self.assertTrue(r1._try_acquire_gpu_lease(g1, fd1, None)[0])
                fail_once = [True]
                def flaky_open(path, *a, **kw):
                    if str(path) == leases_path and fail_once[0]:
                        fail_once[0] = False
                        raise OSError(5, "EIO")
                    return real_open(path, *a, **kw)
                with mock.patch("builtins.open", side_effect=flaky_open):
                    ok2, _, ref2 = r2._try_acquire_gpu_lease(g2, fd2, None)
                self.assertFalse(ok2)
                self.assertIsNone(ref2)
                self.assertEqual([h["job_id"] for h in executor.gpu_leases(lock_path)], ["a"])
            finally:
                r1._release_gpu_lease(g1, fd1)
                r2._release_gpu_lease(g2, fd2)

            # 2) Release EIO: A & B both hold 8192; A releases during EIO -> skips overwrite, B stays intact!
            ra, ga, fda = make_runner("sa", 8192, 4001, "11")
            rb, gb, fdb = make_runner("sb", 8192, 4002, "22")
            try:
                self.assertTrue(ra._try_acquire_gpu_lease(ga, fda, None)[0])
                self.assertTrue(rb._try_acquire_gpu_lease(gb, fdb, None)[0])
                fail_rel = [True]
                def flaky_open_rel(path, *a, **kw):
                    if str(path) == leases_path and fail_rel[0]:
                        fail_rel[0] = False
                        raise OSError(5, "EIO")
                    return real_open(path, *a, **kw)
                with mock.patch("builtins.open", side_effect=flaky_open_rel):
                    ra._release_gpu_lease(ga, fda); fda = None
                # After EIO clears, B is STILL present in .leases.json!
                self.assertIn("sb", [h["job_id"] for h in executor.gpu_leases(lock_path)])
            finally:
                if fda is not None:
                    ra._release_gpu_lease(ga, fda)
                rb._release_gpu_lease(gb, fdb)


if __name__ == "__main__":
    unittest.main()
