"""Phase 14 Batch 3a (4B) domain-agnostic synthetic multi-core CPU capacity, affinity & RSS verification."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from gx_core import config
from gx_core.errors import ResourceDenied
from gx_core.jobs import capacity, executor, limits as job_limits, resource_guard, runner
from gx_core.persistence import store


class Phase14Batch3aCpuCapacityTests(unittest.TestCase):
    def _limits_doc(self, *, max_pool_workers=None, max_quota_fraction=0.5):
        doc = config._read("limits.json")
        doc["cpu"] = {
            "max_quota_fraction": max_quota_fraction,
            "max_pool_workers": max_pool_workers,
        }
        return doc

    def test_01_effective_cpu_pool_limit_cases_and_validation(self):
        # Explicit 8 cap on 224-core host
        lim, rule = capacity.effective_cpu_pool_limit(
            {"max_pool_workers": 8, "max_quota_fraction": 0.5},
            cpu={"cgroup_quota_cpus": 224, "logical_cpus": 224, "affinity_cpus": 224},
        )
        self.assertEqual(lim, 8)
        self.assertIn("cpu.max_pool_workers=8", rule)

        # Default null -> host-aware fraction x quota (112 on 224 cores)
        lim_null, rule_null = capacity.effective_cpu_pool_limit(
            {"max_pool_workers": None, "max_quota_fraction": 0.5},
            cpu={"cgroup_quota_cpus": 224, "logical_cpus": 224, "affinity_cpus": 224},
        )
        self.assertEqual(lim_null, 112)
        self.assertNotIn("max_pool_workers", rule_null)

        # Narrow affinity (4 < 112) MUST bound allowed
        lim_aff, _ = capacity.effective_cpu_pool_limit(
            {"max_pool_workers": None, "max_quota_fraction": 0.5},
            cpu={"cgroup_quota_cpus": 224, "logical_cpus": 224, "affinity_cpus": 4},
        )
        self.assertEqual(lim_aff, 4)

        # Fractional quota (0.25 x 16 = 4) & floor at 1
        lim_frac, _ = capacity.effective_cpu_pool_limit(
            {"max_pool_workers": None, "max_quota_fraction": 0.25},
            cpu={"cgroup_quota_cpus": 16, "logical_cpus": 16, "affinity_cpus": 16},
        )
        self.assertEqual(lim_frac, 4)
        lim_min1, _ = capacity.effective_cpu_pool_limit(
            {"max_pool_workers": None, "max_quota_fraction": 0.01},
            cpu={"cgroup_quota_cpus": 2, "logical_cpus": 2, "affinity_cpus": 2},
        )
        self.assertEqual(lim_min1, 1)

        # Invalid cap values raise ValueError cleanly (never silent bool/zero/negative)
        for bad in (0, -4, True, "8"):
            with self.assertRaises(ValueError):
                capacity.effective_cpu_pool_limit({"max_pool_workers": bad, "max_quota_fraction": 0.5})

    def test_02_null_max_pool_workers_shared_across_room_limits_and_snapshot_zero_typeerror(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        conn = self.enterContext(closing(store.open_store(work / "gx.db")))
        doc_null = self._limits_doc(max_pool_workers=None, max_quota_fraction=0.5)
        fake_cpu = {"cgroup_quota_cpus": 32, "logical_cpus": 32, "affinity_cpus": 24}

        with mock.patch("gx_core.jobs.capacity.cpu_state", return_value=fake_cpu), mock.patch(
            "gx_core.config.limits", return_value=doc_null
        ):
            room = capacity.cpu_room(conn, limits=doc_null, cpu=fake_cpu)
            self.assertEqual(room["allowed"], 16)  # min(0.5 * 32, 24)

            # Exceeding total effective capacity (17 > 16) -> ResourceDenied (never queues forever!)
            findings_over = job_limits.limit_findings({"cpu_threads": 17, "wall_seconds": 60, "gpu": None}, limits=doc_null)
            self.assertEqual(len(findings_over), 1)
            self.assertIsInstance(findings_over[0], ResourceDenied)
            self.assertEqual(findings_over[0].details["limit"], 16)

            # Within effective capacity (12 <= 16) -> passes static limit_findings
            findings_ok = job_limits.limit_findings({"cpu_threads": 12, "wall_seconds": 60, "gpu": None}, limits=doc_null)
            self.assertEqual(findings_ok, [])

            # Snapshot reports matching integer max_threads_per_job == allowed == 16 without TypeError
            snap = capacity.snapshot(conn)
            self.assertEqual(snap["cpu"]["threads_allowed_for_jobs"], 16)
            self.assertEqual(snap["cpu"]["max_threads_per_job"], 16)

            # Temporarily occupied (10 held of 16 -> 6 free): job needing 12 is busy (not_now), NOT static never
            busy = job_limits.cpu_threads_finding(12, free=6, allowed=16, held=10)
            self.assertIsNotNone(busy)

    def test_03_real_non_deterministic_host_config_resolves_true_host_quota(self):
        # Bypass config.py:36 deterministic_test_resources (which forces max_pool_workers=2)
        with mock.patch("gx_core.config.deterministic_test_resources", return_value=False):
            doc = self._limits_doc(max_pool_workers=None, max_quota_fraction=0.5)
            cpu = capacity.cpu_state()
            quota = cpu["cgroup_quota_cpus"] or cpu["logical_cpus"] or 1
            affinity = cpu.get("affinity_cpus", cpu["logical_cpus"]) or 1
            expected = max(1, min(int(quota * 0.5), affinity))
            allowed, _ = capacity.effective_cpu_pool_limit(doc["cpu"], cpu=cpu)
            self.assertEqual(allowed, expected)
            # On multi-core hosts (>16 CPUs), null unlocks beyond the old flat 8 constant
            if expected > 8:
                self.assertGreater(allowed, 8)

    def test_04_synthetic_multicore_affinity_slicing_thread_conservation_and_rss_guard(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        conn = self.enterContext(closing(store.open_store(work / "gx.db")))
        available_cpus = sorted(os.sched_getaffinity(0))
        if len(available_cpus) < 4:
            self.skipTest("Need >= 4 affinity CPUs for multi-core non-overlapping slice verification")

        # Simulate admission_room claiming two concurrent 4-thread CPU jobs (or 2-thread if <8 CPUs)
        per_job = 4 if len(available_cpus) >= 8 else 2
        doc_null = self._limits_doc(max_pool_workers=None, max_quota_fraction=0.5)
        with mock.patch("gx_core.config.limits", return_value=doc_null):
            sample1 = capacity.sample_admission(conn)
            room1 = capacity.admission_room(conn, sample1)
            slice1 = room1["unclaimed_cpus"][:per_job]
            self.assertEqual(len(slice1), per_job)
            # Insert job 1 as RUNNING holding slice1
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute(
                "INSERT INTO jobs(job_id, run_id, path_id, task_id, capability_id, capability_version, env_id, "
                "status, idempotency_key, submit_intent_json, scheduler_kind, input_manifest_ref, resources_json, "
                "side_effect_status, timeout_seconds, created_at) "
                "VALUES('j1','r1','p1','t1','syn','1','e1','RUNNING','k1',?,'local','m1',?,'NONE',60,datetime('now'))",
                (json.dumps({"cpu_affinity": slice1}), json.dumps({"cpu_threads": per_job, "wall_seconds": 60, "gpu": None})),
            )
            sample2 = (room1["allowed"], 300, {("j1", "RUNNING"): True})
            room2 = capacity.admission_room(conn, sample2)
            slice2 = room2["unclaimed_cpus"][:per_job]
            self.assertEqual(room2["held"], per_job)
            self.assertEqual(set(slice1) & set(slice2), set())  # strictly non-overlapping!

            # Insert job 2 as RUNNING holding slice2 -> held == 2 * per_job
            conn.execute(
                "INSERT INTO jobs(job_id, run_id, path_id, task_id, capability_id, capability_version, env_id, "
                "status, idempotency_key, submit_intent_json, scheduler_kind, input_manifest_ref, resources_json, "
                "side_effect_status, timeout_seconds, created_at) "
                "VALUES('j2','r1','p1','t1','syn','1','e1','RUNNING','k2',?,'local','m1',?,'NONE',60,datetime('now'))",
                (json.dumps({"cpu_affinity": slice2}), json.dumps({"cpu_threads": per_job, "wall_seconds": 60, "gpu": None})),
            )
            sample3 = (room1["allowed"], 300, {("j1", "RUNNING"): True, ("j2", "RUNNING"): True})
            room3 = capacity.admission_room(conn, sample3)
            self.assertEqual(room3["held"], per_job * 2)

            # Release both jobs -> held returns to 0
            conn.execute("UPDATE jobs SET status='SUCCEEDED' WHERE job_id IN ('j1','j2')")
            room4 = capacity.admission_room(conn, (room1["allowed"], 300, {}))
            self.assertEqual(room4["held"], 0)

        # Real detached runner execution verifies CPU affinity pinning + RSS memory guard enforcement!
        job_ok = executor.paths(work, "syn-affinity")
        job_ok.create()
        (job_ok.work_dir / "out").mkdir()
        lim_file = job_ok.job_dir / "limits.json"
        lim_file.write_text(json.dumps({"holds": [], "switches": {}}))
        policy_ok = resource_guard.policy_for(
            "syn-affinity@1", {"cpu_threads": per_job, "wall_seconds": 10, "memory_mib": 256}, expected_gpu=None
        )
        executor.write_spec(job_ok, {
            "schema": runner.SCHEMA,
            "job_id": job_ok.job_dir.name,
            "argv": [sys.executable, "-I", "-S", "-B", "-c", "import os; print(sorted(os.sched_getaffinity(0)))"],
            "cwd": str(job_ok.work_dir),
            "env": {"HOME": str(job_ok.home_dir), "TMPDIR": str(job_ok.tmp_dir), **policy_ok["required_env"]},
            "cpu_affinity": slice1,
            "timeout_seconds": 10,
            "stdout_path": str(job_ok.stdout), "stderr_path": str(job_ok.stderr),
            "out_dir": str(job_ok.work_dir / "out"), "limits_path": str(lim_file),
            "resource_guard": policy_ok, "kill_grace_seconds": 0.05, "heartbeat_seconds": 0.05,
        })
        executor.launch(job_ok.job_dir)
        deadline = time.monotonic() + 15
        outcome_ok = None
        while time.monotonic() < deadline:
            seen = executor.observe(job_ok.job_dir)
            if seen["state"] == executor.FINISHED:
                outcome_ok = seen["outcome"]
                break
            time.sleep(0.05)
        self.assertIsNotNone(outcome_ok)
        self.assertEqual(outcome_ok["result"], runner.RESULT_EXITED)
        self.assertEqual(json.loads(job_ok.stdout.read_text().strip()), slice1)

        # RSS memory guard aborts an over-allocating synthetic CPU job cleanly
        job_mem = executor.paths(work, "syn-rss")
        job_mem.create()
        (job_mem.work_dir / "out").mkdir()
        lim_mem = job_mem.job_dir / "limits.json"
        lim_mem.write_text(json.dumps({"holds": [], "switches": {}}))
        policy_mem = resource_guard.policy_for(
            "syn-rss@1", {"cpu_threads": 1, "wall_seconds": 10, "memory_mib": 32}, expected_gpu=None
        )
        executor.write_spec(job_mem, {
            "schema": runner.SCHEMA,
            "job_id": job_mem.job_dir.name,
            "argv": [sys.executable, "-I", "-S", "-B", "-c", "import time; buf = bytearray(128 * 1024 * 1024); time.sleep(5)"],
            "cwd": str(job_mem.work_dir),
            "env": {"HOME": str(job_mem.home_dir), "TMPDIR": str(job_mem.tmp_dir), **policy_mem["required_env"]},
            "cpu_affinity": slice2[:1],
            "timeout_seconds": 10,
            "stdout_path": str(job_mem.stdout), "stderr_path": str(job_mem.stderr),
            "out_dir": str(job_mem.work_dir / "out"), "limits_path": str(lim_mem),
            "resource_guard": policy_mem, "kill_grace_seconds": 0.05, "heartbeat_seconds": 0.05,
        })
        executor.launch(job_mem.job_dir)
        deadline = time.monotonic() + 15
        outcome_mem = None
        while time.monotonic() < deadline:
            seen = executor.observe(job_mem.job_dir)
            if seen["state"] == executor.FINISHED:
                outcome_mem = seen["outcome"]
                break
            time.sleep(0.05)
        self.assertIsNotNone(outcome_mem)
        self.assertNotEqual(outcome_mem["result"], runner.RESULT_EXITED)
        self.assertTrue(outcome_mem["resource_guard"]["cleanup"]["proven_gone"])


if __name__ == "__main__":
    unittest.main()
