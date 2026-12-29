"""Step 56A regression & acceptance tests:
- 56A.1 (BUG-1 & BUG-2): Launch-only GPU probe retries outside mutex, unreadable vs mismatch identity split,
  wait_group_gone zombie reporting + 15s runner cleanup window, post-runner observe-only reconcile across
  all started outcomes (with staging integrity check on exit 0), and cancel accounting protection.
- 56A.2 (BUG-3): Confirmed own terminal workspace failure delivery via gx_task_context/gx_run_step,
  retryable same-task reconsideration (unseen_own_workspace_failures), and strict receipt boundaries.
- 56A.3 (BUG-4 & BUG-5): Shared workspace_api=1 module live fetched-source reads + PubMed non-JATS XML hint,
  Run Lead post-cursor released report + workspace_output delegation without cursor shift + blind seat guard,
  object discovery positive limit + byte-budget clamping + gap-free traversal, tool-menu hints (<37.5 KB),
  and proof_only receipt annotations across brief/trigger/delta projections.
"""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from acceptance.v622.test_close import CloseStudy
from adapters.scientific import published_documents
from gx_core import budgets
from gx_core.artifacts import ArtifactService
from gx_core.capabilities import storage
from gx_core.context import Ctx, Principal
from gx_core.domain import ids
from gx_core.errors import SchemaInvalid, ScopeDenied, StaleRevision
from gx_core.jobs import executor, resource_guard, runner as job_runner
from gx_core.jobs.service import FAILED, OUTCOME_UNKNOWN, SUCCEEDED, JobService
from gx_core.p0 import (
    harness_policy,
    object_discovery,
    python_transform,
    roots,
    schema as p0_schema,
    v621_policy,
    v623_exposure,
    v62_modules,
    v62_native,
    v62_rounds,
    v62_sources,
    v62b_handoff,
    v6_goal,
    v6_native,
    workspace_objects,
)
from gx_core.persistence import records, store
from tests.scripted_read_transport import ConfirmedReads


class _ConfirmedStudy(ConfirmedReads, ResearchStudy):
    pass


def _sample_guard_policy(*, expected_gpu=None):
    return resource_guard.policy_for(
        "fixture-grid@1",
        {"cpu_threads": 2, "wall_seconds": 60, "gpu": {"memory_mib": 8192, "scope": "fold_orthogonal"}},
        expected_gpu=expected_gpu,
        gpu_min_free_mib=8192,
    )


class TestStep56ABug1And2Runtime(unittest.TestCase):
    def test_01_gpu_read_timeout_structured_and_launch_policy_separation(self):
        pol = _sample_guard_policy()
        self.assertEqual(pol["gpu_read_timeout_seconds"], 1.0)
        self.assertEqual(pol["gpu_launch_read_timeout_seconds"], 5.0)
        self.assertEqual(pol["gpu_launch_read_attempts"], 2)
        self.assertEqual(pol["cleanup_timeout_seconds"], 15.0)
        self.assertEqual(job_runner._launch_gpu_read_policy(pol), (5.0, 2))
        self.assertEqual(job_runner._launch_gpu_read_policy(None), (30.0, 1))
        self.assertEqual(job_runner._launch_gpu_read_policy({}), (30.0, 1))

        with mock.patch.object(
            job_runner.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(cmd=["nvidia-smi"], timeout=5.0),
        ):
            r_mem = job_runner.read_gpu("/usr/bin/nvidia-smi", 0, timeout_seconds=5.0)
            r_id = job_runner.read_gpu_identity("/usr/bin/nvidia-smi", 0, timeout_seconds=5.0)
        self.assertFalse(r_mem["ok"])
        self.assertTrue(r_mem.get("timeout"))
        self.assertFalse(r_id["ok"])
        self.assertTrue(r_id.get("timeout"))

    def test_02_multislot_timeout_unlocks_between_attempts_and_recovers_then_exhausts(self):
        td = Path(self.enterContext(tempfile.TemporaryDirectory()))
        limits_file = td / "limits.json"
        limits_file.write_text(
            json.dumps({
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
            }),
            encoding="utf-8",
        )
        lock_path = str(td / "gx-gpu-device-0.lock")

        def make_runner(job_id: str, fake_pid: int) -> tuple[job_runner.Runner, dict, int]:
            jdir = td / job_id
            jdir.mkdir(parents=True, exist_ok=True)
            gpu = {
                "device": 0, "need_mib": 8192, "scope": "fold_orthogonal",
                "lock_path": lock_path, "min_free_mib": 8192, "max_concurrent": 3,
                "queue_timeout_seconds": 60, "sample_seconds": 2.0, "nvidia_smi": "/bin/true",
            }
            r = object.__new__(job_runner.Runner)
            r.job_dir = str(jdir)
            r.spec = {
                "job_id": job_id, "limits_path": str(limits_file), "hold_scope": "jobs",
                "timeout_seconds": 1200, "gpu": gpu,
                "resource_guard": _sample_guard_policy(),
            }
            r.pid = fake_pid
            r.started = str(fake_pid * 10)
            r._gpu_lease_shared = False
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o666)
            return r, gpu, fd

        good = {"ok": True, "memory_total_mib": 81559, "memory_used_mib": 10000, "memory_free_mib": 71559, "utilization_pct": 5}
        timeout_err = {"ok": False, "timeout": True, "problem": "TimeoutExpired: timed out"}
        format_err = {"ok": False, "problem": "unexpected nvidia-smi output"}

        # 1) Timeout on attempt 1 -> unlocks mutex, returns (False, None, None), then succeeds on attempt 2!
        r1, g1, fd1 = make_runner("j_recover", 2001)
        gp = r1.spec["resource_guard"]
        probe_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o666)
        try:
            with mock.patch.object(job_runner, "start_ticks", side_effect=lambda p: str(p * 10)), \
                 mock.patch.object(job_runner, "read_gpu", side_effect=[dict(timeout_err), dict(good)]):
                ok1, rd1, ref1 = r1._try_acquire_gpu_lease(g1, fd1, gp)
                self.assertEqual((ok1, rd1, ref1), (False, None, None))
                self.assertEqual(r1._gpu_launch_timeouts, 1)
                # Mutex MUST be released after transient timeout!
                fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(probe_fd, fcntl.LOCK_UN)
                ok2, rd2, ref2 = r1._try_acquire_gpu_lease(g1, fd1, gp)
                self.assertTrue(ok2)
                self.assertEqual(rd2["memory_free_mib"], 71559)
                self.assertIsNone(ref2)
                r1._release_gpu_lease(g1, fd1)

            # 2) Exhausted timeouts (2 consecutive) -> refuses on attempt 2 with structured timeout cause!
            r2, g2, fd2 = make_runner("j_exhaust", 2002)
            try:
                with mock.patch.object(job_runner, "start_ticks", side_effect=lambda p: str(p * 10)), \
                     mock.patch.object(job_runner, "read_gpu", side_effect=[dict(timeout_err), dict(timeout_err)]):
                    ok_a, _, ref_a = r2._try_acquire_gpu_lease(g2, fd2, gp)
                    self.assertEqual((ok_a, ref_a), (False, None))
                    ok_b, rd_b, ref_b = r2._try_acquire_gpu_lease(g2, fd2, gp)
                    self.assertFalse(ok_b)
                    self.assertIsNotNone(ref_b)
                    self.assertEqual(ref_b[0], job_runner.RESULT_PREFLIGHT_REFUSED)
                    self.assertTrue(rd_b.get("timeout"))
            finally:
                os.close(fd2)

            # 3) Non-timeout parse failure -> refuses immediately on attempt 1 (no retry)!
            r3, g3, fd3 = make_runner("j_badfmt", 2003)
            try:
                with mock.patch.object(job_runner, "start_ticks", side_effect=lambda p: str(p * 10)), \
                     mock.patch.object(job_runner, "read_gpu", return_value=dict(format_err)):
                    ok_c, _, ref_c = r3._try_acquire_gpu_lease(g3, fd3, gp)
                    self.assertFalse(ok_c)
                    self.assertIsNotNone(ref_c)
                    self.assertEqual(ref_c[0], job_runner.RESULT_PREFLIGHT_REFUSED)
            finally:
                os.close(fd3)
        finally:
            os.close(probe_fd)
            try:
                os.close(fd1)
            except OSError:
                pass

    def test_03_single_slot_retry_and_unreadable_identity_vs_mismatch_split(self):
        td = Path(self.enterContext(tempfile.TemporaryDirectory()))
        limits_file = td / "limits.json"
        limits_file.write_text(
            json.dumps({
                "holds": [],
                "switches": {"gpu_jobs": {"value": True, "scope": ["fold_orthogonal"]}},
                "gpu": {
                    "min_free_mib": 8192, "max_self_memory_mib": 73728,
                    "max_concurrent_gpu_jobs": 1, "queue_max": 4,
                    "max_wall_minutes": 45, "queue_wait_seconds": 3600,
                },
            }),
            encoding="utf-8",
        )
        good_mem = {"ok": True, "memory_total_mib": 81559, "memory_used_mib": 8000, "memory_free_mib": 73559, "utilization_pct": 0}
        timeout_err = {"ok": False, "timeout": True, "problem": "TimeoutExpired"}
        expected_id = {"uuid": "GPU-EXPECTED-1111", "name": "H800", "total_mib": 81559}
        wrong_id = {"ok": True, "uuid": "GPU-OTHER-9999", "name": "H800", "total_mib": 81559}

        def run_case(case_name: str, mem_seq: list[dict], id_seq: list[dict]) -> dict:
            jdir = td / case_name
            out_dir = jdir / "out"
            jdir.mkdir(parents=True, exist_ok=True)
            out_dir.mkdir(parents=True, exist_ok=True)
            spec = {
                "job_id": case_name,
                "argv": ["/bin/true"],
                "cwd": str(jdir),
                "out_dir": str(out_dir),
                "stdout_path": str(jdir / "stdout.log"),
                "stderr_path": str(jdir / "stderr.log"),
                "limits_path": str(limits_file),
                "hold_scope": "jobs",
                "timeout_seconds": 60,
                "env": {},
                "resource_guard": _sample_guard_policy(expected_gpu=expected_id),
                "gpu": {
                    "device": 0, "need_mib": 8192, "scope": "fold_orthogonal",
                    "lock_path": str(jdir / "gpu.lock"), "min_free_mib": 8192,
                    "max_concurrent": 1, "queue_timeout_seconds": 30,
                    "sample_seconds": 2.0, "nvidia_smi": "/bin/true",
                    "expected_identity": expected_id,
                },
            }
            (jdir / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
            r = job_runner.Runner(str(jdir))
            with mock.patch.object(job_runner, "read_gpu", side_effect=mem_seq), \
                 mock.patch.object(job_runner, "read_gpu_identity", side_effect=id_seq), \
                 mock.patch.object(job_runner.time, "sleep", return_value=None):
                r.run()
            return json.loads((jdir / "outcome.json").read_text(encoding="utf-8"))

        # Case A: single-slot memory probe times out once -> retries and succeeds; identity probe times out twice
        # -> reports unreadable identity (NOT physical mismatch) and stores failed observation under gpu.physical_identity!
        oc_unreadable = run_case(
            "case_unreadable_id",
            [dict(timeout_err), dict(good_mem)],
            [dict(timeout_err), dict(timeout_err)],
        )
        self.assertEqual(oc_unreadable["result"], job_runner.RESULT_PREFLIGHT_REFUSED)
        self.assertIn("no usable GPU identity reading at launch", oc_unreadable["reason"])
        self.assertNotIn("differs", oc_unreadable["reason"])
        self.assertEqual(oc_unreadable["gpu"]["physical_identity"]["ok"], False)
        self.assertTrue(oc_unreadable["gpu"]["physical_identity"].get("timeout"))

        # Case B: identity probe succeeds with a different UUID -> reports physical mismatch and preserves physical_identity!
        oc_mismatch = run_case(
            "case_mismatch_id",
            [dict(good_mem)],
            [dict(wrong_id)],
        )
        self.assertEqual(oc_mismatch["result"], job_runner.RESULT_PREFLIGHT_REFUSED)
        self.assertIn("selected physical GPU identity differs", oc_mismatch["reason"])
        self.assertEqual(oc_mismatch["gpu"]["physical_identity"]["uuid"], "GPU-OTHER-9999")

    def test_04_wait_group_gone_reports_zombies_on_timeout(self):
        pol = {**_sample_guard_policy(), "cleanup_timeout_seconds": 0.02}
        zombie_sample = {"members": [], "zombies": [{"pid": 999991, "ppid": 1, "pgid": 888, "state": "Z"}]}
        with mock.patch.object(resource_guard, "group_sample", return_value=zombie_sample), \
             mock.patch.object(resource_guard.os, "waitpid", side_effect=ChildProcessError):
            res = resource_guard.wait_group_gone(888, pol)
        self.assertFalse(res["proven_gone"])
        self.assertEqual(res["survivors"], [])
        self.assertEqual(res["zombies"], zombie_sample["zombies"])

    def test_05_reconcile_observe_only_for_started_outcomes_staging_integrity_and_cancel_protection(self):
        from examples.p01_fixture import activate_grid

        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            db = directory / "gx.db"
            conn = store.open_store(db)
            actor = "step56a-cleanup-test"
            try:
                ctx = Ctx(conn=conn, tool="tests", principal=Principal(subject=actor, scope="operator"))
                activate_grid(ctx)
                budget = budgets.create_root(conn, run_id=None, actor=actor)
                with store.transaction(conn) as tx:
                    run_id = records.create_run(
                        tx, objective="Cleanup reconcile test", project_ref="p56a",
                        actor=actor, budget_ref=budget,
                    )
                    for st in ("AUDITING", "PLANNING", "ACTIVE"):
                        store.transition(tx, machine="run", subject_id=run_id, to_state=st, actor=actor)
                svc = JobService(conn, actor=actor)
                policy = resource_guard.policy_for("fixture-grid@1", {"cpu_threads": 1, "wall_seconds": 60})
                cap_row = conn.execute(
                    "SELECT capability_id, version, manifest_sha256 AS sha256 FROM capabilities WHERE capability_id='fixture-grid' LIMIT 1"
                ).fetchone()

                def reconcile_job(jid: str):
                    jrow = conn.execute("SELECT * FROM jobs WHERE job_id=?", (jid,)).fetchone()
                    return svc._reconcile_one(jrow)

                def seed_started_job(
                    job_id: str,
                    *,
                    result: str,
                    exit_code: int | None = None,
                    prior_survivors: list | None = None,
                    staging_files: dict[str, bytes] | None = None,
                    tool_started_status: str = "5555",
                ) -> tuple[Path, Path]:
                    jpaths = svc._paths(job_id)
                    jpaths.job_dir.mkdir(parents=True, exist_ok=True)
                    staging_rel = f"staging/{job_id}"
                    staging = storage.store_dir(conn) / staging_rel
                    staging.mkdir(parents=True, exist_ok=True)
                    for rel, data in (staging_files or {}).items():
                        p = staging / rel
                        p.parent.mkdir(parents=True, exist_ok=True)
                        p.write_bytes(data)
                    listed, trunc = job_runner.list_files(str(staging))
                    res_ref = budgets.reserve(
                        conn, budget_ref=budget, subject_kind="job", subject_id=job_id,
                        amounts={"job_submissions": 1, "cpu_seconds": 60, "gpu_minutes": 0},
                        actor=actor,
                    )["reservation_ref"]
                    intent = {
                        "capability_version": f"{cap_row['capability_id']}@{cap_row['version']}",
                        "manifest_sha256": cap_row["sha256"],
                        "resource_guard": policy,
                        "staging_path": str(staging),
                    }
                    with store.transaction(conn) as tx:
                        tx.execute(
                            """INSERT INTO jobs(
                                job_id, run_id, capability_id, capability_version, env_id, status,
                                idempotency_key, submit_intent_json, scheduler_kind, input_manifest_ref,
                                resources_json, preflight_json, side_effect_status, timeout_seconds,
                                staging_ref, reservation_ref, runner_pid, runner_started, created_at
                            ) VALUES(?,?,?,?,?,'RUNNING',?,?, 'local','gxa_in', '{}','{}','APPLIED',60, ?,?, 424242,'1111','2026-12-29T00:00:00Z')""",
                            (
                                job_id, run_id, cap_row["capability_id"], cap_row["version"], "env",
                                f"ik_{job_id}", json.dumps(intent), staging_rel, res_ref,
                            ),
                        )
                    status_doc = {
                        "job_id": job_id, "runner_pid": 424242, "runner_started": "1111",
                        "tool_pid": 434343, "tool_pgid": 434343, "tool_started": tool_started_status,
                        "phase": "finished",
                    }
                    outcome_doc = {
                        "job_id": job_id, "result": result, "exit_code": exit_code,
                        "started": True, "started_at": "2026-12-29T00:00:00Z", "finished_at": "2026-12-29T00:01:00Z",
                        "wall_seconds": 60.0, "timeout_seconds": 60,
                        "runner_pid": 424242, "runner_started": "1111",
                        "tool_pid": 434343, "tool_started": "5555",
                        "files": listed, "files_truncated": trunc,
                        "resource_guard": {
                            "schema": resource_guard.SCHEMA,
                            "tool_pid": 434343,
                            "cleanup": {
                                "proven_gone": False,
                                "survivors": list(prior_survivors or []),
                                "zombies": [{"pid": 434344, "state": "Z"}],
                                "reaped": [],
                                "had_descendants": True,
                            },
                        },
                    }
                    (jpaths.job_dir / "status.json").write_text(json.dumps(status_doc), encoding="utf-8")
                    (jpaths.job_dir / "outcome.json").write_text(json.dumps(outcome_doc), encoding="utf-8")
                    (jpaths.job_dir / "heartbeat").write_text("2026-12-29T00:01:00Z", encoding="utf-8")
                    (jpaths.job_dir / "stdout.log").write_text("", encoding="utf-8")
                    (jpaths.job_dir / "stderr.log").write_text("", encoding="utf-8")
                    return jpaths.job_dir, staging

                # 1) Started timed_out: zombie still present -> stays OUTCOME_UNKNOWN, end_orphans NEVER called;
                #    cancel() sees _awaiting_cleanup_proof and NEVER falls into _cancel_unreadable;
                #    once group_sample proves gone -> settles ONCE to FAILED with original_cleanup preserved!
                seed_started_job("gxj_56a_to", result=job_runner.RESULT_TIMED_OUT)
                with mock.patch.object(executor, "end_orphans", side_effect=AssertionError("must not signal on observe_only")), \
                     mock.patch.object(resource_guard, "group_sample", return_value={"members": [], "zombies": [{"pid": 434344, "state": "Z"}]}):
                    obs1 = reconcile_job("gxj_56a_to")
                    self.assertEqual(obs1["state"], executor.UNKNOWN)
                    row1 = conn.execute("SELECT status, reservation_ref FROM jobs WHERE job_id='gxj_56a_to'").fetchone()
                    self.assertEqual(row1["status"], OUTCOME_UNKNOWN)
                    # Cancel MUST NOT wipe started=None via _cancel_unreadable!
                    canc = svc.cancel("gxj_56a_to", reason="closeout cancel")
                    self.assertEqual(canc["status"], OUTCOME_UNKNOWN)
                    row_after_c = conn.execute("SELECT status, outcome_json FROM jobs WHERE job_id='gxj_56a_to'").fetchone()
                    self.assertEqual(row_after_c["status"], OUTCOME_UNKNOWN)

                with mock.patch.object(executor, "end_orphans", side_effect=AssertionError("must not signal on observe_only")), \
                     mock.patch.object(resource_guard, "group_sample", return_value={"members": [], "zombies": []}):
                    reconcile_job("gxj_56a_to")
                    # Repeat reconcile (simulating coordinator restart) -> idempotent, zero duplicate settle!
                    reconcile_job("gxj_56a_to")
                row2 = conn.execute("SELECT status, outcome_json FROM jobs WHERE job_id='gxj_56a_to'").fetchone()
                self.assertEqual(row2["status"], FAILED)
                oc2 = json.loads(row2["outcome_json"])
                self.assertEqual(oc2["result"], job_runner.RESULT_TIMED_OUT)
                self.assertTrue(oc2["resource_guard"]["cleanup"]["proven_gone"])
                self.assertEqual(oc2["resource_guard"]["cleanup"]["recovered_by"], "service_reconcile_observe")
                self.assertEqual(oc2["resource_guard"]["cleanup"]["original_cleanup"]["proven_gone"], False)
                term_evs = conn.execute(
                    "SELECT count(*) FROM events WHERE subject_id='gxj_56a_to' AND kind='job.transition' "
                    "AND new_state='FAILED'"
                ).fetchone()[0]
                self.assertEqual(term_evs, 1)
                res_row = conn.execute(
                    "SELECT status FROM budget_reservations WHERE subject_id='gxj_56a_to'"
                ).fetchone()
                self.assertEqual(res_row["status"], "SETTLED")

                # 2) Started exit 0 with mutated staging byte after runner exit -> MUST refuse SUCCEEDED!
                _, stg_mut = seed_started_job(
                    "gxj_56a_ex0_mut",
                    result=job_runner.RESULT_EXITED,
                    exit_code=0,
                    staging_files={"result.json": b'{"v":1}'},
                )
                # Flip 1 byte (same size!) after runner wrote outcome.json
                (stg_mut / "result.json").write_bytes(b'{"v":2}')
                with mock.patch.object(resource_guard, "group_sample", return_value={"members": [], "zombies": []}):
                    reconcile_job("gxj_56a_ex0_mut")
                row_mut = conn.execute("SELECT status, outcome_json FROM jobs WHERE job_id='gxj_56a_ex0_mut'").fetchone()
                self.assertEqual(row_mut["status"], FAILED)
                self.assertIn("staging outputs changed", json.loads(row_mut["outcome_json"]).get("reason", ""))

                # 3) Started exit 0 with non-empty prior_cleanup.survivors -> MUST refuse SUCCEEDED!
                seed_started_job(
                    "gxj_56a_ex0_surv",
                    result=job_runner.RESULT_EXITED,
                    exit_code=0,
                    prior_survivors=[{"pid": 434345, "state": "R"}],
                    staging_files={"result.json": b'{"v":1}'},
                )
                with mock.patch.object(resource_guard, "group_sample", return_value={"members": [], "zombies": []}):
                    reconcile_job("gxj_56a_ex0_surv")
                row_surv = conn.execute("SELECT status, outcome_json FROM jobs WHERE job_id='gxj_56a_ex0_surv'").fetchone()
                self.assertEqual(row_surv["status"], FAILED)
                self.assertIn("live descendants survived", json.loads(row_surv["outcome_json"]).get("reason", ""))

                # 4) Mismatched tool_started between status.json and outcome.json -> stays OUTCOME_UNKNOWN!
                seed_started_job("gxj_56a_badtick", result=job_runner.RESULT_TIMED_OUT, tool_started_status="9999")
                with mock.patch.object(resource_guard, "group_sample", return_value={"members": [], "zombies": []}):
                    reconcile_job("gxj_56a_badtick")
                row_bt = conn.execute("SELECT status FROM jobs WHERE job_id='gxj_56a_badtick'").fetchone()
                self.assertEqual(row_bt["status"], OUTCOME_UNKNOWN)

                # 5) Started cancelled & terminated also settle via observe_only once proven gone!
                for jid_k, res_k, exp_st in (
                    ("gxj_56a_canc", job_runner.RESULT_CANCELLED, "CANCELLED"),
                    ("gxj_56a_term", job_runner.RESULT_TERMINATED, FAILED),
                ):
                    seed_started_job(jid_k, result=res_k)
                    with mock.patch.object(executor, "end_orphans", side_effect=AssertionError("observe_only")), \
                         mock.patch.object(resource_guard, "group_sample", return_value={"members": [], "zombies": []}):
                        reconcile_job(jid_k)
                    self.assertEqual(
                        conn.execute("SELECT status FROM jobs WHERE job_id=?", (jid_k,)).fetchone()["status"],
                        exp_st,
                    )
            finally:
                conn.close()


class TestStep56ABug3CloseAndWorkspace(unittest.TestCase):
    def _seed_ws_failure(self, conn, run_id: str, actor: str, node_id: str, status: str = "FAILED") -> int:
        svc = ArtifactService(conn)
        with store.transaction(conn):
            act = svc.publish_bytes(
                namespace=f"{run_id}/ws", rel_path=f"act_{node_id}.json",
                kind="workspace_activity", media_type="application/json",
                data=b"{}", run_id=run_id, actor=actor, origin="HOST_PUT", provenance={},
            )
            ws_info = conn.execute("PRAGMA table_info(workspace_steps)").fetchall()
            row_vals = {
                "op_id": f"op_{node_id}", "run_id": run_id, "node_id": node_id,
                "method": "af3-fold@3", "capability": "af3-fold@3",
                "request_sha": ids.sha256_of_obj([run_id, node_id]),
                "activity_ref": act.artifact_ref, "created_at": "2026-12-29T00:00:00Z",
            }
            cols = [r[1] for r in ws_info if r[1] in row_vals]
            marks = ",".join("?" for _ in cols)
            conn.execute(
                f"INSERT OR IGNORE INTO workspace_steps({','.join(cols)}) VALUES({marks})",
                tuple(row_vals[c] for c in cols),
            )
            return store.append_event(
                conn, run_id=run_id, kind="v6.node.settled", actor="gx:job",
                subject_kind="node", subject_id=node_id,
                payload={"node_id": node_id, "status": status, "result_ref": None, "reason": "wall timeout"},
            )

    def _confirm_ws_status(self, study, root_row: dict, turn_id: str, call_id: str, tool: str, args: dict, body: dict, *, thread_id=None, pool_id=None):
        with store.transaction(study.conn, transaction_owner="Test", operation="confirm_ws_status", run_id=study.run_id):
            v623_exposure.workspace_status_completed(
                study.conn,
                root_row,
                turn_id,
                {
                    "type": "dynamicToolCall",
                    "tool": tool,
                    "status": "completed",
                    "success": True,
                    "id": call_id,
                    "arguments": args,
                    "contentItems": [{"type": "inputText", "text": ids.canonical_json(body)}],
                },
                thread_id=thread_id or root_row["thread_id"],
                pool_id=pool_id or root_row.get("pool_id") or "oauth",
            )

    def test_06_own_async_workspace_failure_reconsideration_and_strict_receipt_boundaries(self):
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            note = work / "obs.txt"
            note.write_text("North gauge read 18.6 cm at noon.\n", encoding="utf-8")
            with _ConfirmedStudy(
                work / "study_bug3",
                spec_updates={
                    "workspace_api": 1,
                    "workspace": {"objective_scope": "run"},
                    "input_files": [{"path": str(note), "role": "material"}],
                },
            ) as s:
                orig = s.materials[0]
                rd = s.call(s.lead, "gx_read_source", {"source_ref": orig, "segment_id": "p1"}, "rd-1")
                ext = s.call(
                    s.lead, "gx_extract_evidence",
                    {
                        "source_ref": orig, "segment_id": "p1", "receipt_id": rd["receipt_id"],
                        "quote": rd["text"], "claim": rd["text"], "direction": "supports",
                        "applicability": "North gauge noon reading.", "confidence_basis": "Direct note.",
                    },
                    "ext-1",
                )
                ev_id1 = self._seed_ws_failure(s.conn, s.run_id, s.lead.thread, "wsn_fail_1", "FAILED")

                # 1) First close raises retryable SchemaInvalid (unseen_own_workspace_failures), NOT StaleRevision!
                close_args = {
                    "conclusion": rd["text"],
                    "evidence_refs": [orig, ext["evidence_ref"]],
                    "stop_reason": "SCIENTIFIC_COMPLETION",
                    "unresolved": [],
                }
                with self.assertRaises(SchemaInvalid) as err1:
                    s.call(s.lead, "gx_close_run", close_args, "close-1")
                self.assertEqual(err1.exception.details.get("reason"), "unseen_own_workspace_failures")
                self.assertTrue(getattr(err1.exception, "retryable", False))
                self.assertEqual(err1.exception.details["unseen_own_failures"][0]["event_id"], ev_id1)

                # 2) objects query does NOT record status delivery or unblock close!
                obj_page = s.call(s.lead, "gx_task_context", {"objects": {"limit": 5}}, "ctx-obj")
                self.assertNotIn("own_terminal_workspace_steps", obj_page)
                lead_row = dict(s.conn.execute("SELECT * FROM p0_roots WHERE thread_id=?", (s.lead.thread,)).fetchone())
                self._confirm_ws_status(s, lead_row, s.lead.turn, "ctx-obj", "gx_task_context", {"objects": {"limit": 5}}, obj_page)
                with self.assertRaises(SchemaInvalid):
                    s.call(s.lead, "gx_close_run", close_args, "close-after-obj")

                # 3) Normal gx_task_context() projects own_terminal_workspace_steps,
                #    but BEFORE confirmed arrival (_arrived), close STILL blocks!
                ctx_raw = s.roots._call({
                    "threadId": s.lead.thread, "turnId": s.lead.turn, "callId": "ctx-unconfirmed",
                    "tool": "gx_task_context", "arguments": {},
                })
                self.assertEqual(len(ctx_raw.get("own_terminal_workspace_steps") or []), 1)
                self.assertEqual(ctx_raw["own_terminal_workspace_steps"][0]["node_id"], "wsn_fail_1")
                with self.assertRaises(SchemaInvalid):
                    s.call(s.lead, "gx_close_run", close_args, "close-before-confirm")

                # 4) Wrong thread (child call) / wrong pool NEVER records delivery!
                self._confirm_ws_status(
                    s, lead_row, s.lead.turn, "ctx-unconfirmed", "gx_task_context", {}, ctx_raw,
                    thread_id="child-thread-not-lead",
                )
                self._confirm_ws_status(
                    s, lead_row, s.lead.turn, "ctx-unconfirmed", "gx_task_context", {}, ctx_raw,
                    pool_id="wrong-pool",
                )
                self.assertEqual(
                    s.conn.execute(
                        "SELECT count(*) FROM events WHERE run_id=? AND kind=?",
                        (s.run_id, v623_exposure.EVENT_WS_STATUS_DELIVERED),
                    ).fetchone()[0],
                    0,
                )

                # 5) Real confirmed arrival records 1 idempotent delivery event!
                self._confirm_ws_status(s, lead_row, s.lead.turn, "ctx-unconfirmed", "gx_task_context", {}, ctx_raw)
                self._confirm_ws_status(s, lead_row, s.lead.turn, "ctx-unconfirmed", "gx_task_context", {}, ctx_raw)
                self.assertEqual(
                    s.conn.execute(
                        "SELECT count(*) FROM events WHERE run_id=? AND kind=?",
                        (s.run_id, v623_exposure.EVENT_WS_STATUS_DELIVERED),
                    ).fetchone()[0],
                    1,
                )

                # Conservative check: callers lacking closing_task_id / closing_turn_id STILL see ev_id1 as late!
                self.assertEqual(
                    v62_rounds.late_evidence(s.conn, s.run_id, 0, closing_actor=s.lead.thread, visible_refs=[]),
                    ev_id1,
                )

                # 6) Second unseen failure behind the seen first one STILL blocks close!
                ev_id2 = self._seed_ws_failure(s.conn, s.run_id, s.lead.thread, "wsn_fail_2", "CANCELLED")
                with self.assertRaises(SchemaInvalid) as err2:
                    s.call(s.lead, "gx_close_run", close_args, "close-second-fail")
                self.assertEqual(err2.exception.details.get("reason"), "unseen_own_workspace_failures")
                self.assertEqual([x["event_id"] for x in err2.exception.details["unseen_own_failures"]], [ev_id2])

                # Deliver second failure via gx_task_context() + confirmed arrival -> SAME-TASK close SUCCEEDS!
                ctx2 = s.roots._call({
                    "threadId": s.lead.thread, "turnId": s.lead.turn, "callId": "ctx-confirm-2",
                    "tool": "gx_task_context", "arguments": {},
                })
                self.assertEqual([x["node_id"] for x in ctx2.get("own_terminal_workspace_steps") or []], ["wsn_fail_2"])
                self._confirm_ws_status(s, lead_row, s.lead.turn, "ctx-confirm-2", "gx_task_context", {}, ctx2)

                closed = s.call(s.lead, "gx_close_run", close_args, "close-final")
                self.assertEqual(closed["outcome"], "adopted")

    def test_06b_external_late_event_still_takes_stale_revision(self):
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            note = work / "obs.txt"
            note.write_text("North gauge read 18.6 cm at noon.\n", encoding="utf-8")
            with _ConfirmedStudy(
                work / "study_bug3_ext",
                spec_updates={
                    "workspace_api": 1,
                    "workspace": {"objective_scope": "run"},
                    "input_files": [{"path": str(note), "role": "material"}],
                },
            ) as s:
                orig = s.materials[0]
                rd = s.call(s.lead, "gx_read_source", {"source_ref": orig, "segment_id": "p1"}, "rd-1")
                ext = s.call(
                    s.lead, "gx_extract_evidence",
                    {
                        "source_ref": orig, "segment_id": "p1", "receipt_id": rd["receipt_id"],
                        "quote": rd["text"], "claim": rd["text"], "direction": "supports",
                        "applicability": "North gauge noon reading.", "confidence_basis": "Direct note.",
                    },
                    "ext-1",
                )
                # External actor's failure MUST still trigger StaleRevision("close_context_changed"), not retryable!
                self._seed_ws_failure(s.conn, s.run_id, "other-actor-thread", "wsn_ext_1", "FAILED")
                with self.assertRaises(StaleRevision) as err:
                    s.call(
                        s.lead, "gx_close_run",
                        {
                            "conclusion": rd["text"],
                            "evidence_refs": [orig, ext["evidence_ref"]],
                            "stop_reason": "SCIENTIFIC_COMPLETION",
                            "unresolved": [],
                        },
                        "close-ext",
                    )
                self.assertEqual(err.exception.details.get("reason"), "close_context_changed")


class TestStep56ABug4And5WorkspaceDiscoveryAndGuidance(unittest.TestCase):
    def test_07_4a_shared_module_live_fetched_source_and_pubmed_xml_hint(self):
        # 1) Direct non-JATS XML hint check
        with self.assertRaises(SchemaInvalid) as xml_err:
            published_documents.jats_article(b"<PubmedArticleSet><PubmedArticle/></PubmedArticleSet>")
        self.assertIn("Offline XML must be a JATS article", str(xml_err.exception))
        self.assertIn("PubmedArticleSet", str(xml_err.exception))
        self.assertIn("gx_read_artifact", str(xml_err.exception))
        self.assertEqual(xml_err.exception.details.get("reason"), "unsupported_source_format")
        self.assertEqual(xml_err.exception.details.get("xml_root"), "PubmedArticleSet")

        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            obs = work / "obs.txt"
            obs.write_text("Baseline measurement 10.0 uM.\n", encoding="utf-8")
            with _ConfirmedStudy(
                work / "study_4a",
                spec_updates={
                    "workspace_api": 1,
                    "workspace": {"objective_scope": "run"},
                    "research_effort": "deep",
                    "research_modules": ["ad_hoc@1"],
                    "input_files": [{"path": str(obs), "role": "material"}],
                },
            ) as s:
                svc = ArtifactService(s.conn)
                # Same-run published fetched plain text + PubMed XML
                with store.transaction(s.conn):
                    txt_fetch = svc.publish_bytes(
                        namespace=f"{s.run_id}/fetch", rel_path="fetched_note.txt",
                        kind="fetched_material", media_type="text/plain",
                        data=b"Fetched literature paragraph: affinity improved 3-fold.\n",
                        run_id=s.run_id, actor="workstation", origin="INGEST", provenance={},
                    )
                    xml_fetch = svc.publish_bytes(
                        namespace=f"{s.run_id}/fetch", rel_path="pubmed_record.xml",
                        kind="fetched_material", media_type="application/xml",
                        data=b"<PubmedArticleSet><PubmedArticle><MedlineCitation/></PubmedArticle></PubmedArticleSet>",
                        run_id=s.run_id, actor="workstation", origin="INGEST", provenance={},
                    )
                    # Cross-run fetched material in another run of the same project
                    other_run = records.create_run(
                        s.conn, objective="other", project_ref="other-proj", actor="test",
                    )
                    other_fetch = svc.publish_bytes(
                        namespace=f"{other_run}/fetch", rel_path="other.txt",
                        kind="fetched_material", media_type="text/plain",
                        data=b"Other run secret.\n", run_id=other_run, actor="workstation",
                        origin="INGEST", provenance={},
                    )

                # Open non-blind shared module vs isolated/blind module
                shared_open = s.call(
                    s.lead, "gx_open_module",
                    {
                        "question": "Check fetched evidence",
                        "expected_output": "Summary of fetched evidence",
                        "input_refs": [s.materials[0]],
                        "communication": "shared",
                        "seat_category": "research_worker",
                    },
                    "open-shared-4a",
                )
                shared_mod = s.next_actor(shared_open["scope"])

                iso_open = s.call(
                    s.lead, "gx_open_module",
                    {
                        "question": "Blind check",
                        "expected_output": "Independent audit",
                        "input_refs": [s.materials[0]],
                        "communication": "isolated",
                    },
                    "open-iso-4a",
                )
                iso_mod = s.next_actor(iso_open["scope"])

                # Shared module reads same-run fetched text via gx_read_source -> SUCCEEDS!
                rd_ok = s.call(shared_mod, "gx_read_source", {"source_ref": txt_fetch.artifact_ref, "segment_id": "p1"}, "mod-rd-txt")
                self.assertIn("affinity improved 3-fold", rd_ok["text"])

                # Shared module reads same-run PubMed XML -> gets format hint (NOT source_not_visible)!
                with self.assertRaises(SchemaInvalid) as pubmed_err:
                    s.call(shared_mod, "gx_read_source", {"source_ref": xml_fetch.artifact_ref}, "mod-rd-xml")
                self.assertEqual(pubmed_err.exception.details.get("reason"), "unsupported_source_format")
                self.assertIn("gx_read_artifact", str(pubmed_err.exception))

                # Isolated/blind seat reading same-run fetched text -> DENIED!
                with self.assertRaises(ScopeDenied) as iso_err:
                    s.call(iso_mod, "gx_read_source", {"source_ref": txt_fetch.artifact_ref}, "iso-rd-txt")
                self.assertEqual(iso_err.exception.details.get("reason"), "source_not_visible")

                # Cross-run fetched text -> DENIED even for shared module!
                with self.assertRaises(ScopeDenied) as xrun_err:
                    s.call(shared_mod, "gx_read_source", {"source_ref": other_fetch.artifact_ref}, "mod-rd-xrun")
                self.assertEqual(xrun_err.exception.details.get("reason"), "source_not_visible")

                # Non-gxa_ identifier -> source_not_visible with gxa_... recovery hint!
                with self.assertRaises(ScopeDenied) as doi_err:
                    s.call(iso_mod, "gx_read_source", {"source_ref": "doi:10.1038/nsb1197-947"}, "iso-rd-doi")
                self.assertEqual(doi_err.exception.details.get("reason"), "source_not_visible")
                self.assertIn("gxa_", doi_err.exception.details.get("recovery_hint", ""))

    def test_08_4b_lead_delegates_post_cursor_report_workspace_output_and_blind_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            obs = work / "obs.txt"
            obs.write_text("Initial assay reading: 12.5 nM.\n", encoding="utf-8")
            with _ConfirmedStudy(
                work / "study_4b",
                spec_updates={
                    "workspace_api": 1,
                    "workspace": {"objective_scope": "run"},
                    "research_effort": "deep",
                    "research_modules": ["ad_hoc@1"],
                    "input_files": [{"path": str(obs), "role": "material"}],
                },
            ) as s:
                lead_task_before = s.conn.execute(
                    "SELECT rc.event_cursor FROM v6_decision_tasks dt "
                    "JOIN research_contexts rc ON rc.context_ref=dt.context_ref AND rc.run_id=dt.run_id "
                    "WHERE dt.run_id=? AND dt.task_id=?",
                    (s.run_id, s.lead.task_id),
                ).fetchone()["event_cursor"]

                # Open Module 1 and have it release a report AFTER Lead's frozen brief cursor!
                m1_open = s.call(
                    s.lead, "gx_open_module",
                    {
                        "question": "Analyze assay reading",
                        "expected_output": "Assay report",
                        "input_refs": [s.materials[0]],
                        "communication": "shared",
                        "seat_category": "research_worker",
                    },
                    "open-m1",
                )
                m1 = s.next_actor(m1_open["scope"])
                m1_rd = s.call(m1, "gx_read_source", {"source_ref": s.materials[0], "segment_id": "p1"}, "m1-rd")
                m1_rep = s.report(
                    m1, s.materials[0], "m1-rep-1",
                    text=m1_rd["text"],
                )
                rep_ref = m1_rep["report_ref"]

                # Publish same-run HOST_PUT/workspace_output, unpublished fake report, and proof-only receipt
                svc = ArtifactService(s.conn)
                with store.transaction(s.conn):
                    ws_out = svc.publish_bytes(
                        namespace=f"{s.run_id}/ws", rel_path="panel_table.csv",
                        kind="workspace_output", media_type="text/csv",
                        data=b"candidate,score\nA,0.91\n", run_id=s.run_id,
                        actor=s.lead.thread, origin="HOST_PUT", provenance={},
                    )
                    unpub_rep = svc.publish_bytes(
                        namespace=f"{s.run_id}/ws", rel_path="fake_report.json",
                        kind="module_report_bundle", media_type="application/json",
                        data=b'{"fake":true}', run_id=s.run_id,
                        actor=s.lead.thread, origin="HOST_PUT", provenance={},
                    )
                    proof_rcpt = svc.publish_bytes(
                        namespace=f"{s.run_id}/ver", rel_path="rcpt.json",
                        kind="sci_verification_receipt", media_type="application/json",
                        data=b'{"overall_scientific_verdict":"VERIFIED"}', run_id=s.run_id,
                        actor="gx", origin="BACKEND", provenance={},
                    )
                    s.conn.execute(
                        "INSERT INTO p0_sci_verification_receipts(job_id,run_id,capability,receipt_artifact_ref,"
                        "receipt_sha256,overall_scientific_verdict,operator_version,summary_json,recorded_at) "
                        "VALUES('gxj_fake_4b',?,'cap@1',?,?,'VERIFIED','v1','{}','2026-12-29T00:00:00Z')",
                        (s.run_id, proof_rcpt.artifact_ref, proof_rcpt.sha256),
                    )

                # 1) Non-blind Run Lead delegates [rep_ref, ws_out] to shared research_worker WITHOUT cursor shift!
                m2_open = s.call(
                    s.lead, "gx_open_module",
                    {
                        "question": "Synthesize prior report and panel table",
                        "expected_output": "Synthesis",
                        "input_refs": [rep_ref, ws_out.artifact_ref],
                        "communication": "shared",
                        "seat_category": "research_worker",
                    },
                    "open-m2-shared",
                )
                m2_mod_row = s.conn.execute(
                    "SELECT grant_json FROM v62_modules WHERE run_id=? AND module_instance_id=?",
                    (s.run_id, m2_open["module_instance_id"]),
                ).fetchone()
                m2_grant = json.loads(m2_mod_row["grant_json"])
                self.assertIn(rep_ref, m2_grant["input_refs"])
                self.assertIn(ws_out.artifact_ref, m2_grant["input_refs"])
                lead_task_after = s.conn.execute(
                    "SELECT rc.event_cursor FROM v6_decision_tasks dt "
                    "JOIN research_contexts rc ON rc.context_ref=dt.context_ref AND rc.run_id=dt.run_id "
                    "WHERE dt.run_id=? AND dt.task_id=?",
                    (s.run_id, s.lead.task_id),
                ).fetchone()["event_cursor"]
                self.assertEqual(lead_task_after, lead_task_before)

                # 2) Delegating post-cursor report to independent evidence_audit / isolated seat -> DENIED!
                with self.assertRaises(ScopeDenied) as blind_err:
                    s.call(
                        s.lead, "gx_open_module",
                        {
                            "question": "Independent audit of prior report",
                            "expected_output": "Audit verdict",
                            "input_refs": [rep_ref, ws_out.artifact_ref],
                            "communication": "isolated",
                        },
                        "open-m3-blind",
                    )
                self.assertEqual(blind_err.exception.details.get("reason"), "blind_isolation_violation")

                # 3) Delegating unpublished report or proof-only receipt -> DENIED!
                for bad_ref, call_k in ((unpub_rep.artifact_ref, "open-unpub"), (proof_rcpt.artifact_ref, "open-proof")):
                    with self.assertRaises(ScopeDenied):
                        s.call(
                            s.lead, "gx_open_module",
                            {
                                "question": "Use bad artifact",
                                "expected_output": "Nope",
                                "input_refs": [bad_ref],
                                "communication": "shared",
                                "seat_category": "research_worker",
                            },
                            call_k,
                        )

                # 4) Retracting ws_out between prepare_open and commit_open fails closed at commit!
                lead_row = dict(s.conn.execute("SELECT * FROM p0_roots WHERE thread_id=?", (s.lead.thread,)).fetchone())
                plan = v62_modules.prepare_open(
                    s.conn,
                    run_id=s.run_id,
                    task_id=s.lead.task_id,
                    lease_id=lead_row["lease_id"],
                    thread_id=s.lead.thread,
                    turn_id=s.lead.turn,
                    call_id="open-retract-race",
                    payload={
                        "question": "Race check",
                        "expected_output": "Race out",
                        "input_refs": [ws_out.artifact_ref],
                        "communication": "shared",
                        "seat_category": "research_worker",
                    },
                )
                with store.transaction(s.conn):
                    s.conn.execute("UPDATE artifacts SET published=0 WHERE run_id=? AND artifact_ref=?", (s.run_id, ws_out.artifact_ref))
                with self.assertRaises(StaleRevision):
                    v62_modules.commit_open(s.conn, plan)

    def test_09_4c_object_discovery_limit_40_100_byte_budget_and_traversal(self):
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            obs = work / "obs.txt"
            obs.write_text("Seed.\n", encoding="utf-8")
            with _ConfirmedStudy(
                work / "study_4c",
                spec_updates={
                    "workspace_api": 1,
                    "workspace": {"objective_scope": "run"},
                    "input_files": [{"path": str(obs), "role": "material"}],
                },
            ) as s:
                svc = ArtifactService(s.conn)
                created_refs: set[str] = set()
                with store.transaction(s.conn):
                    for i in range(55):
                        art = svc.publish_bytes(
                            namespace=f"{s.run_id}/batch",
                            rel_path=f"candidate_{i:03d}_分析_table.json",
                            kind="workspace_output",
                            media_type="application/json",
                            data=json.dumps({"idx": i}).encode("utf-8"),
                            run_id=s.run_id,
                            actor=s.lead.thread,
                            origin="HOST_PUT",
                            provenance={
                                "object_type": "stats.summary_table/1",
                                "canonical_object_key": f"cand-{i:03d}-" + ("x" * 180),
                            },
                        )
                        created_refs.add(art.artifact_ref)
                    # Insert a new immutable research_contexts row at head cursor so discovery sees all 55 objects
                    head = v62_sources.head_seq(s.conn)
                    dt_row = s.conn.execute(
                        "SELECT dt.context_ref, dt.visible_refs_json, rc.version, rc.snapshot_json, rc.sha256, rc.created_at "
                        "FROM v6_decision_tasks dt JOIN research_contexts rc "
                        "ON rc.context_ref=dt.context_ref AND rc.run_id=dt.run_id "
                        "WHERE dt.run_id=? AND dt.task_id=?",
                        (s.run_id, s.lead.task_id),
                    ).fetchone()
                    vis = sorted(set(json.loads(dt_row["visible_refs_json"])) | created_refs)
                    new_ctx_ref = f"{dt_row['context_ref']}_56a"
                    s.conn.execute(
                        "INSERT INTO research_contexts(context_ref,run_id,version,previous_context_ref,"
                        "snapshot_json,sha256,event_cursor,created_by,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                        (
                            new_ctx_ref, s.run_id, int(dt_row["version"]) + 50, dt_row["context_ref"],
                            dt_row["snapshot_json"], dt_row["sha256"], head, "test", dt_row["created_at"],
                        ),
                    )
                    s.conn.execute(
                        "UPDATE v6_decision_tasks SET context_ref=?, visible_refs_json=? WHERE run_id=? AND task_id=?",
                        (new_ctx_ref, json.dumps(vis), s.run_id, s.lead.task_id),
                    )
                    lead_rk = s.conn.execute(
                        "SELECT root_key FROM p0_roots WHERE thread_id=?", (s.lead.thread,)
                    ).fetchone()["root_key"]
                    s.roots._allow_refs(lead_rk, vis)

                # limit=40, limit=100, limit=250 ALL succeed and fit <= 24,000 B!
                for req_lim in (40, 100, 250):
                    seen: list[str] = []
                    cursor = None
                    pages = 0
                    while True:
                        q = {"object_type": "stats.summary_table/1", "limit": req_lim}
                        if cursor is not None:
                            q["cursor"] = cursor
                        page = s.call(s.lead, "gx_task_context", {"objects": q}, f"obj-{req_lim}-{pages}")
                        wire_bytes = len(ids.canonical_json(page).encode("utf-8"))
                        self.assertLessEqual(wire_bytes, 24000, f"page exceeded 24KB ({wire_bytes} B)")
                        self.assertGreater(len(page["items"]), 0)
                        seen.extend(it["artifact_ref"] for it in page["items"])
                        cursor = page["next_cursor"]
                        pages += 1
                        if cursor is None:
                            break
                        self.assertLess(pages, 20)
                    # Zero gaps and zero duplicates across full traversal!
                    self.assertEqual(len(seen), len(set(seen)))
                    self.assertEqual(set(seen), created_refs)

                # Invalid non-positive limit still rejected
                with self.assertRaises(SchemaInvalid) as bad_lim:
                    object_discovery.validate_objects_query({"limit": 0})
                self.assertEqual(bad_lim.exception.details.get("reason"), "invalid_pagination")

                # Single oversized entry exceeding byte budget raises actionable SchemaInvalid (no empty loop!)
                lead_row = dict(s.conn.execute("SELECT * FROM p0_roots WHERE thread_id=?", (s.lead.thread,)).fetchone())
                with mock.patch("gx_core.contracts.response_limits", return_value={"max_response_bytes": 200}):
                    with self.assertRaises(SchemaInvalid) as over_err:
                        object_discovery.query_authorized_objects(
                            s.conn, lead_row, {"object_type": "stats.summary_table/1", "limit": 5},
                        )
                self.assertEqual(over_err.exception.details.get("reason"), "invalid_pagination")

    def test_10_4d_and_5_tool_hints_budget_and_proof_only_receipt_annotations(self):
        brief = {
            "scope": "run",
            "harness_policy": harness_policy.VERSION,
            "evidence_policy": v621_policy.VERSION,
            "research_evidence_version": "6.2",
            "working_plan_policy": "gx.working_plan/1",
            "catalog_policy": "gx.catalog/1",
            "catalog_discovery": True,
            "research_effort": "medium",
            "module_catalog_available": True,
            "ad_hoc_delegation": True,
            "explicit_module_calls": True,
            "pi_method_scope": {"policy": "gx.working_plan/1"},
            "pi_quantity_scope": True,
            "workspace_api": 1,
            "module_templates": ["data_inventory@1", "hypothesis_space@1", "discriminating_experiment@1"],
            "source_tools": list(v62_native.SOURCE_TOOLS),
        }
        specs = v6_native.tool_specs(roots.WORKER_TOOLS, brief)
        raw_bytes = len(json.dumps(specs, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        self.assertEqual(len(specs), 21)
        self.assertLess(raw_bytes, 37_500)
        by_name = {s["name"]: s for s in specs}
        self.assertIn("send each concept once", by_name["gx_open_module"]["description"])
        self.assertIn("{question, expected_output, input_refs}", by_name["gx_open_module"]["description"])
        self.assertIn(
            "<namespace>.<name>/<major>",
            by_name["gx_python_transform"]["inputSchema"]["properties"]["output_object_type"]["description"],
        )

        # Adverse verification decision_delta carries proof_only read_descriptor!
        delta = v62_rounds.decision_delta(
            {
                "trigger": {
                    "through_cursor": 10,
                    "changes": [{
                        "event": "v6.verification.adverse",
                        "event_id": 9,
                        "job_id": "gxj_1",
                        "node_id": "n1",
                        "branch_id": "b1",
                        "receipt_ref": "gxa_rcpt1",
                        "overall_verdict": "REJECTED",
                        "evidence_refs": ["gxa_ev1"],
                    }],
                },
                "nodes": [{"node_id": "n1", "job_id": "gxj_1", "branch_id": "b1", "status": "SUCCEEDED", "result_ref": "gxa_ev1"}],
                "visible_refs": ["gxa_ev1"],
            },
            since_cursor=0,
        )
        adv_items = [x for x in delta["changed_items"] if x["kind"] == "adverse_verification"]
        self.assertEqual(len(adv_items), 1)
        self.assertEqual(adv_items[0].get("read_with"), "proof_only")


class TestStep56AR2CodexFindings(unittest.TestCase):
    def test_11_r2_p0_predecessor_inherited_audit_seat_and_padded_seat_block_live_report(self):
        """Codex R1 P0-1: predecessor inheriting evidence_audit & space-padded seat_category MUST block live report."""
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            obs = work / "obs.txt"
            obs.write_text("North gauge 12.5 cm.\n", encoding="utf-8")
            with _ConfirmedStudy(
                work / "study_r2_p0",
                spec_updates={
                    "workspace_api": 1,
                    "workspace": {"objective_scope": "run"},
                    "research_effort": "deep",
                    "research_modules": ["ad_hoc@1"],
                    "input_files": [{"path": str(obs), "role": "material"}],
                },
            ) as s:
                orig = s.materials[0]
                # 1) Open shared A with review tools (no decision tools) -> routes to evidence_audit!
                open_a = s.call(
                    s.lead, "gx_open_module",
                    {
                        "question": "Audit original reading",
                        "expected_output": "Independent audit report",
                        "input_refs": [orig],
                        "communication": "shared",
                        "tools": ["gx_read_source", "gx_review_evidence", "gx_submit_module_report", "gx_read_artifact"],
                        "capabilities": [],
                    },
                    "open-a-audit",
                )
                seat_a = s.conn.execute(
                    "SELECT seat_category FROM p0_scope_seats WHERE run_id=? AND scope=?",
                    (s.run_id, open_a["scope"]),
                ).fetchone()
                self.assertEqual(seat_a["seat_category"], "evidence_audit")
                mod_a = s.next_actor(open_a["scope"])
                rd_a = s.call(mod_a, "gx_read_source", {"source_ref": orig, "segment_id": "p1"}, "rd-a")
                s.report(mod_a, orig, "rep-a", text=rd_a["text"])

                # 2) Adopt empty revision -> next Lead task has A's report in frozen visibility!
                s.call(s.lead, v6_native.DECIDE, {"decision": {"rationale": "Ack A", "ops": []}}, "ack-a")
                lead2 = s.next_actor("run")

                # 3) Open shared B after lead2's cursor and submit B's post-cursor report
                open_b = s.call(
                    lead2, "gx_open_module",
                    {
                        "question": "Analyze gauge",
                        "expected_output": "Analysis report",
                        "input_refs": [orig],
                        "communication": "shared",
                        "seat_category": "research_worker",
                    },
                    "open-b",
                )
                mod_b = s.next_actor(open_b["scope"])
                rd_b = s.call(mod_b, "gx_read_source", {"source_ref": orig, "segment_id": "p1"}, "rd-b")
                rep_b = s.report(mod_b, orig, "rep-b", text=rd_b["text"])["report_ref"]

                # 4) C inherits evidence_audit from predecessor A -> MUST block B's post-cursor report!
                with self.assertRaises(ScopeDenied) as pred_err:
                    s.call(
                        lead2, "gx_open_module",
                        {
                            "question": "Follow up on A",
                            "expected_output": "Follow-up audit",
                            "input_refs": [rep_b],
                            "communication": "shared",
                            "predecessor_module_instance_id": open_a["module_instance_id"],
                        },
                        "open-c-pred-audit",
                    )
                self.assertEqual(pred_err.exception.details.get("reason"), "blind_isolation_violation")

                # 5) Space-padded ' evidence_audit ' -> MUST ALSO block B's post-cursor report!
                with self.assertRaises(ScopeDenied) as pad_err:
                    s.call(
                        lead2, "gx_open_module",
                        {
                            "question": "Padded audit",
                            "expected_output": "Audit",
                            "input_refs": [rep_b],
                            "communication": "shared",
                            "seat_category": " evidence_audit ",
                        },
                        "open-c-padded-audit",
                    )
                self.assertEqual(pad_err.exception.details.get("reason"), "blind_isolation_violation")

                # 6) Ordinary shared non-audit C without audit predecessor -> SUCCEEDS!
                open_ok = s.call(
                    lead2, "gx_open_module",
                    {
                        "question": "Synthesize B",
                        "expected_output": "Synthesis",
                        "input_refs": [rep_b],
                        "communication": "shared",
                        "seat_category": "research_worker",
                    },
                    "open-c-ok",
                )
                m_ok = json.loads(
                    s.conn.execute(
                        "SELECT grant_json FROM v62_modules WHERE run_id=? AND module_instance_id=?",
                        (s.run_id, open_ok["module_instance_id"]),
                    ).fetchone()["grant_json"]
                )
                self.assertIn(rep_b, m_ok["input_refs"])

    def test_12_r2_p1_consultation_rejects_off_cursor_transform_while_stage_lead_mixed_transfer_succeeds(self):
        """Codex R1 P1-2: consultation worker MUST NOT bypass off-cursor transform restriction; Stage Lead mixed transfer works."""
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            raw = work / "data.json"
            raw.write_text(json.dumps({"note": "test note", "value": 42}), encoding="utf-8")
            with _ConfirmedStudy(
                work / "study_r2_p1_2",
                spec_updates={
                    "workspace_api": 1,
                    "workspace": {"objective_scope": "run"},
                    "research_effort": "deep",
                    "research_modules": ["ad_hoc@1"],
                    "input_files": [{"path": str(raw), "role": "material"}],
                },
            ) as s:
                orig = s.materials[0]
                tx_res = s.call(
                    s.lead, "gx_python_transform",
                    {
                        "inputs": [orig],
                        "code": "import json; d = json.loads(open(INPUTS[0]['path']).read()); open(OUTPUT_PATH, 'w').write(json.dumps({'note': d['note']}))",
                        "output_filename": "derived.json",
                        "description": "Extract note",
                    },
                    "tx-1",
                )
                tx_ref = tx_res["artifact_ref"]
                # Confirm full read of transform by Lead
                s.call(s.lead, "gx_read_artifact", {"ref": tx_ref}, "rd-tx")

                # 1) Consultation worker MUST reject off-cursor derived_transform!
                with self.assertRaises(ScopeDenied) as cons_err:
                    s.call(
                        s.lead, "gx_open_module",
                        {
                            "question": "Consult on transform",
                            "expected_output": "Consultation note",
                            "input_refs": [tx_ref],
                            "communication": "shared",
                            "consultation_kind": "consultation",
                            "tools": ["gx_read_artifact", "gx_submit_module_report"],
                            "capabilities": [],
                        },
                        "open-cons-tx",
                    )
                self.assertEqual(cons_err.exception.details.get("reason"), "input_outside_parent_visibility")

                # 2) Ordinary Stage Lead with mixed [post-cursor workspace_output, owned derived_transform] SUCCEEDS!
                svc = ArtifactService(s.conn)
                with store.transaction(s.conn):
                    ws_out = svc.publish_bytes(
                        namespace=f"{s.run_id}/ws", rel_path="mixed_ws.csv",
                        kind="workspace_output", media_type="text/csv",
                        data=b"k,v\na,1\n", run_id=s.run_id,
                        actor=s.lead.thread, origin="HOST_PUT", provenance={},
                    )
                stage_open = s.call(
                    s.lead, "gx_open_module",
                    {
                        "question": "Stage work on mixed outputs",
                        "expected_output": "Mixed report",
                        "input_refs": [ws_out.artifact_ref, tx_ref],
                        "communication": "shared",
                        "seat_category": "research_worker",
                    },
                    "open-stage-mixed",
                )
                g_stage = json.loads(
                    s.conn.execute(
                        "SELECT grant_json FROM v62_modules WHERE run_id=? AND module_instance_id=?",
                        (s.run_id, stage_open["module_instance_id"]),
                    ).fetchone()["grant_json"]
                )
                self.assertIn(ws_out.artifact_ref, g_stage["input_refs"])
                self.assertIn(tx_ref, g_stage["input_refs"])

    def test_13_r2_p1_real_same_turn_job_output_delegates_without_cursor_shift(self):
        """Codex R1 P1-3: fresh same-turn real job output passes BOTH manifest and classification without cursor shift."""
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            raw_p = work / "raw.json"
            window = {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T02:00:00Z"}
            raw_p.write_text(
                json.dumps({
                    "site_id": "site_alpha",
                    "unit": "kWh",
                    "window": window,
                    "expected_channels": ["hvac", "lab"],
                    "reported_loss_kwh": 0.0,
                    "intervals": [
                        {"ts": "2026-01-01T00:00:00Z", "main_kwh": 100.0, "submeters": {"hvac": 60.0, "lab": 38.0}},
                        {"ts": "2026-01-01T01:00:00Z", "main_kwh": 100.0, "submeters": {"hvac": 60.0, "lab": 38.0}},
                    ],
                }),
                encoding="utf-8",
            )
            with _ConfirmedStudy(
                work / "study_r2_p1_3",
                spec_updates={
                    "workspace_api": 1,
                    "workspace": {"objective_scope": "run"},
                    "research_effort": "deep",
                    "capabilities": ["meter-telemetry-ingest@3"],
                    "research_modules": ["ad_hoc@1"],
                    "input_files": [{"path": str(raw_p), "role": "raw_telemetry"}],
                },
            ) as s:
                cursor_before = s.conn.execute(
                    "SELECT rc.event_cursor FROM v6_decision_tasks dt "
                    "JOIN research_contexts rc ON rc.context_ref=dt.context_ref AND rc.run_id=dt.run_id "
                    "WHERE dt.run_id=? AND dt.task_id=?",
                    (s.run_id, s.lead.task_id),
                ).fetchone()["event_cursor"]

                step_res = s.call(
                    s.lead, "gx_run_step",
                    {
                        "capability": "meter-telemetry-ingest@3",
                        "inputs": {"raw_telemetry": s.materials[0]},
                        "wait": True,
                        "timeout_s": 30,
                    },
                    "run-meter-step",
                )
                self.assertIn(step_res["status"], ("SUCCEEDED", "REUSED"), step_res)
                job_out_ref = step_res["result_ref"]
                self.assertTrue(job_out_ref)

                # Delegate the fresh post-cursor job output WITHOUT refreshing Lead's brief cursor!
                opened = s.call(
                    s.lead, "gx_open_module",
                    {
                        "question": "Inspect telemetry series",
                        "expected_output": "Telemetry check",
                        "input_refs": [job_out_ref],
                        "communication": "shared",
                        "seat_category": "research_worker",
                    },
                    "open-with-fresh-job-out",
                )
                g_mod = json.loads(
                    s.conn.execute(
                        "SELECT grant_json FROM v62_modules WHERE run_id=? AND module_instance_id=?",
                        (s.run_id, opened["module_instance_id"]),
                    ).fetchone()["grant_json"]
                )
                self.assertIn(job_out_ref, g_mod["input_refs"])
                cursor_after = s.conn.execute(
                    "SELECT rc.event_cursor FROM v6_decision_tasks dt "
                    "JOIN research_contexts rc ON rc.context_ref=dt.context_ref AND rc.run_id=dt.run_id "
                    "WHERE dt.run_id=? AND dt.task_id=?",
                    (s.run_id, s.lead.task_id),
                ).fetchone()["event_cursor"]
                self.assertEqual(cursor_after, cursor_before)

    def test_14_r2_p1_post_compaction_full_body_read_clears_late_evidence_and_blocks_old_call(self):
        """Codex R1 P1-4: post-compaction confirmed full read uses event_seq + call rowid cutoff cleanly."""
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            note = work / "obs.txt"
            note.write_text("North gauge 18.6 cm.\n", encoding="utf-8")
            with _ConfirmedStudy(
                work / "study_r2_p1_4",
                spec_updates={
                    "workspace_api": 1,
                    "workspace": {"objective_scope": "run"},
                    "input_files": [{"path": str(note), "role": "material"}],
                },
            ) as s:
                orig = s.materials[0]
                rd = s.call(s.lead, "gx_read_source", {"source_ref": orig, "segment_id": "p1"}, "rd-orig")
                ext = s.call(
                    s.lead, "gx_extract_evidence",
                    {
                        "source_ref": orig, "segment_id": "p1", "receipt_id": rd["receipt_id"],
                        "quote": rd["text"], "claim": rd["text"], "direction": "supports",
                        "applicability": "North gauge.", "confidence_basis": "Direct note.",
                    },
                    "ext-orig",
                )
                svc = ArtifactService(s.conn)
                with store.transaction(s.conn):
                    act = svc.publish_bytes(
                        namespace=f"{s.run_id}/ws", rel_path="ch_act.json",
                        kind="workspace_activity", media_type="application/json",
                        data=b"{}", run_id=s.run_id, actor="child-actor-c", origin="HOST_PUT", provenance={},
                    )
                    res_art = svc.publish_bytes(
                        namespace=f"{s.run_id}/ws", rel_path="ch_res.json",
                        kind="job_result", media_type="application/json",
                        data=b'{"ok":true}', run_id=s.run_id, actor="child-actor-c", origin="JOB_OUTPUT", provenance={},
                    )
                    ws_info = s.conn.execute("PRAGMA table_info(workspace_steps)").fetchall()
                    row_vals = {
                        "op_id": "op_comp_1", "run_id": s.run_id, "node_id": "node_comp_1",
                        "method": "cap@1", "capability": "cap@1",
                        "request_sha": "b" * 64, "activity_ref": act.artifact_ref,
                        "created_at": "2026-12-29T00:00:00Z",
                    }
                    cols = [r[1] for r in ws_info if r[1] in row_vals]
                    s.conn.execute(
                        f"INSERT INTO workspace_steps({','.join(cols)}) VALUES({','.join('?' for _ in cols)})",
                        tuple(row_vals[c] for c in cols),
                    )
                    store.append_event(
                        s.conn, run_id=s.run_id, kind="v6.node.settled", actor="gx:job",
                        subject_kind="node", subject_id="node_comp_1",
                        payload={"node_id": "node_comp_1", "status": "SUCCEEDED", "result_ref": res_art.artifact_ref},
                    )
                    lead_rk = s.conn.execute(
                        "SELECT root_key FROM p0_roots WHERE thread_id=?", (s.lead.thread,)
                    ).fetchone()["root_key"]
                    s.roots._allow_refs(lead_rk, [res_art.artifact_ref])

                # Execute a pre-compaction raw read call (NOT yet confirmed)
                pre_call_body = s.roots._call({
                    "threadId": s.lead.thread, "turnId": s.lead.turn, "callId": "rd-pre-comp",
                    "tool": "gx_read_artifact", "arguments": {"ref": res_art.artifact_ref},
                })
                # Record real compaction boundary via root_delivery event!
                last_call_rowid = s.conn.execute(
                    "SELECT coalesce(max(rowid), 0) FROM p0_root_calls WHERE thread_id=?",
                    (s.lead.thread,),
                ).fetchone()[0]
                with store.transaction(s.conn):
                    store.append_event(
                        s.conn, run_id=s.run_id, kind="p0.thread.compacted", actor=s.lead.thread,
                        subject_kind="thread", subject_id=s.lead.thread,
                        payload={"method": "thread/compacted", "turn_id": s.lead.turn, "last_call_rowid": int(last_call_rowid)},
                    )

                # Delayed confirmation of PRE-compaction call MUST NOT clear late_evidence!
                lead_row = dict(s.conn.execute("SELECT * FROM p0_roots WHERE thread_id=?", (s.lead.thread,)).fetchone())
                with store.transaction(s.conn):
                    v623_exposure.read_completed(
                        s.conn, lead_row, s.lead.turn,
                        {
                            "type": "dynamicToolCall", "tool": "gx_read_artifact", "status": "completed",
                            "success": True, "id": "rd-pre-comp", "arguments": {"ref": res_art.artifact_ref},
                            "contentItems": [{"type": "inputText", "text": ids.canonical_json(pre_call_body)}],
                        },
                        thread_id=s.lead.thread, pool_id=lead_row.get("pool_id") or "oauth",
                    )
                close_args = {
                    "conclusion": rd["text"],
                    "evidence_refs": [orig, ext["evidence_ref"]],
                    "stop_reason": "SCIENTIFIC_COMPLETION",
                    "unresolved": [],
                }
                self.assertIsNotNone(
                    v62_rounds.late_evidence(
                        s.conn, s.run_id, 0, closing_actor=s.lead.thread,
                        closing_task_id=s.lead.task_id, closing_lease_id=lead_row["lease_id"],
                        closing_turn_id=s.lead.turn,
                    )
                )

                # Fresh POST-compaction confirmed full read -> clears late_evidence and ADOPTS close!
                s.call(s.lead, "gx_read_artifact", {"ref": res_art.artifact_ref}, "rd-post-comp")
                closed = s.call(s.lead, "gx_close_run", close_args, "close-post-comp")
                self.assertEqual(closed["outcome"], "adopted")

    def test_15_r2_p1_lease_reissue_blocks_old_lease_receipt_and_stale_callback(self):
        """Codex R1 P1-5: status delivery MUST NOT cross a lease replacement (neither pre-reissue nor delayed callback)."""
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            note = work / "obs.txt"
            note.write_text("Gauge reading 18.6 cm.\n", encoding="utf-8")
            with _ConfirmedStudy(
                work / "study_r2_p1_5",
                spec_updates={
                    "workspace_api": 1,
                    "workspace": {"objective_scope": "run"},
                    "input_files": [{"path": str(note), "role": "material"}],
                },
            ) as s:
                orig = s.materials[0]
                rd = s.call(s.lead, "gx_read_source", {"source_ref": orig, "segment_id": "p1"}, "rd-1")
                ext = s.call(
                    s.lead, "gx_extract_evidence",
                    {
                        "source_ref": orig, "segment_id": "p1", "receipt_id": rd["receipt_id"],
                        "quote": rd["text"], "claim": rd["text"], "direction": "supports",
                        "applicability": "Gauge.", "confidence_basis": "Direct.",
                    },
                    "ext-1",
                )
                ev_id = TestStep56ABug3CloseAndWorkspace._seed_ws_failure(
                    self, s.conn, s.run_id, s.lead.thread, "wsn_lease_1", "FAILED"
                )
                old_root = dict(s.conn.execute("SELECT * FROM p0_roots WHERE thread_id=?", (s.lead.thread,)).fetchone())
                old_lease = old_root["lease_id"]

                # Call gx_task_context under old_lease (produced under old_lease, two calls: one confirmed before reissue,
                # one left unconfirmed to simulate delayed callback arriving AFTER reissue!)
                ctx_old_confirmed = s.roots._call({
                    "threadId": s.lead.thread, "turnId": s.lead.turn, "callId": "ctx-old-conf",
                    "tool": "gx_task_context", "arguments": {},
                })
                ctx_old_delayed = s.roots._call({
                    "threadId": s.lead.thread, "turnId": s.lead.turn, "callId": "ctx-old-delay",
                    "tool": "gx_task_context", "arguments": {"full": True},
                })
                TestStep56ABug3CloseAndWorkspace._confirm_ws_status(
                    self, s, old_root, s.lead.turn, "ctx-old-conf", "gx_task_context", {}, ctx_old_confirmed
                )

                # Simulate real transport lease reissue on the SAME task & thread (mirrors roots.py:3048-3058)!
                with store.transaction(s.conn):
                    old_l = store.validate_lease(s.conn, old_lease, task_id=old_root["task_id"])
                    store.release_lease(s.conn, old_l["lease_id"])
                    reissued = store.issue_lease(
                        s.conn, task_id=old_root["task_id"], owner=old_l["owner"],
                        principal=s.lead.thread, worker_role=old_l["worker_role"],
                        attempt=old_l["attempt"], seconds=600,
                    )
                    new_lease = reissued["lease_id"]
                    s.conn.execute(
                        "UPDATE tasks SET lease_id=? WHERE task_id=? AND lease_id=?",
                        (new_lease, old_root["task_id"], old_l["lease_id"]),
                    )
                    s.conn.execute(
                        "UPDATE p0_roots SET lease_id=? WHERE root_key=?",
                        (new_lease, old_root["root_key"]),
                    )
                new_root = dict(s.conn.execute("SELECT * FROM p0_roots WHERE thread_id=?", (s.lead.thread,)).fetchone())
                self.assertEqual(new_root["lease_id"], new_lease)

                # 1) Stale callback for ctx-old-delay arriving AFTER reissue MUST NOT record delivery on new_lease!
                TestStep56ABug3CloseAndWorkspace._confirm_ws_status(
                    self, s, new_root, s.lead.turn, "ctx-old-delay", "gx_task_context", {"full": True}, ctx_old_delayed
                )
                new_lease_evs = s.conn.execute(
                    "SELECT count(*) FROM events WHERE run_id=? AND kind=? AND json_extract(payload_json,'$.lease_id')=?",
                    (s.run_id, v623_exposure.EVENT_WS_STATUS_DELIVERED, new_lease),
                ).fetchone()[0]
                self.assertEqual(new_lease_evs, 0)

                # 2) Close on new_lease STILL sees ev_id as unseen_own_workspace_failures (old_lease receipt doesn't cross!)
                close_args = {
                    "conclusion": rd["text"],
                    "evidence_refs": [orig, ext["evidence_ref"]],
                    "stop_reason": "SCIENTIFIC_COMPLETION",
                    "unresolved": [],
                }
                with self.assertRaises(SchemaInvalid) as err_new:
                    s.call(s.lead, "gx_close_run", close_args, "close-on-new-lease")
                self.assertEqual(err_new.exception.details.get("reason"), "unseen_own_workspace_failures")
                self.assertEqual(err_new.exception.details["unseen_own_failures"][0]["event_id"], ev_id)

                # 3) Fresh gx_task_context() + confirmation on new_lease DOES clear it and adopts close!
                ctx_new = s.roots._call({
                    "threadId": s.lead.thread, "turnId": s.lead.turn, "callId": "ctx-new-lease",
                    "tool": "gx_task_context", "arguments": {},
                })
                self.assertEqual([x["event_id"] for x in ctx_new.get("own_terminal_workspace_steps") or []], [ev_id])
                TestStep56ABug3CloseAndWorkspace._confirm_ws_status(
                    self, s, new_root, s.lead.turn, "ctx-new-lease", "gx_task_context", {}, ctx_new
                )
                closed = s.call(s.lead, "gx_close_run", close_args, "close-new-lease-ok")
                self.assertEqual(closed["outcome"], "adopted")

    def test_16_r2_p2_direct_run_step_exact_settlement_id_and_failure_summary(self):
        """Codex R1 P2-6 & P2-7: direct gx_run_step binds exact settlement_event_id; grouped failure surfaces real cause."""
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            note = work / "obs.txt"
            note.write_text("Gauge reading 18.6 cm.\n", encoding="utf-8")
            with _ConfirmedStudy(
                work / "study_r2_p2",
                spec_updates={
                    "workspace_api": 1,
                    "workspace": {"objective_scope": "run"},
                    "input_files": [{"path": str(note), "role": "material"}],
                },
            ) as s:
                svc = ArtifactService(s.conn)
                with store.transaction(s.conn):
                    act = svc.publish_bytes(
                        namespace=f"{s.run_id}/ws", rel_path="act_p2.json",
                        kind="workspace_activity", media_type="application/json",
                        data=b"{}", run_id=s.run_id, actor=s.lead.thread, origin="HOST_PUT", provenance={},
                    )
                    ws_info = s.conn.execute("PRAGMA table_info(workspace_steps)").fetchall()
                    row_vals = {
                        "op_id": "op_p2_1", "run_id": s.run_id, "node_id": "wsn_p2_1",
                        "method": "meter-telemetry-ingest@3", "capability": "meter-telemetry-ingest@3",
                        "request_sha": "c" * 64, "activity_ref": act.artifact_ref,
                        "created_at": "2026-12-29T00:00:00Z",
                    }
                    cols = [r[1] for r in ws_info if r[1] in row_vals]
                    s.conn.execute(
                        f"INSERT INTO workspace_steps({','.join(cols)}) VALUES({','.join('?' for _ in cols)})",
                        tuple(row_vals[c] for c in cols),
                    )
                    # Job row with outcome.failure.summary (no top-level reason)
                    s.conn.execute(
                        """INSERT INTO jobs(
                            job_id, run_id, capability_id, capability_version, env_id, status,
                            idempotency_key, submit_intent_json, scheduler_kind, input_manifest_ref,
                            resources_json, preflight_json, side_effect_status, timeout_seconds,
                            staging_ref, outcome_json, created_at
                        ) VALUES('gxj_p2_fail', ?, 'meter-telemetry-ingest', '3', 'env', 'FAILED',
                                 'ik_p2', '{}', 'local', 'gxa_in', '{}', '{}', 'APPLIED', 60,
                                 'stg', ?, '2026-12-29T00:00:00Z')""",
                        (
                            s.run_id,
                            json.dumps({
                                "result": "exited", "exit_code": 1,
                                "failure": {"summary": "the tool ended with exit code 1"},
                            }),
                        ),
                    )
                    ev1 = store.append_event(
                        s.conn, run_id=s.run_id, kind="v6.node.settled", actor="gx:job",
                        subject_kind="node", subject_id="wsn_p2_1",
                        payload={"node_id": "wsn_p2_1", "status": "FAILED", "job_id": "gxj_p2_fail", "result_ref": None},
                    )
                    # Second jobless BLOCKED node whose ONLY cause is in events.reason column!
                    act2 = svc.publish_bytes(
                        namespace=f"{s.run_id}/ws", rel_path="act_p2_blk.json",
                        kind="workspace_activity", media_type="application/json",
                        data=b"{}", run_id=s.run_id, actor=s.lead.thread, origin="HOST_PUT", provenance={},
                    )
                    row_vals2 = {**row_vals, "op_id": "op_p2_blk", "node_id": "wsn_p2_blk", "activity_ref": act2.artifact_ref}
                    s.conn.execute(
                        f"INSERT INTO workspace_steps({','.join(cols)}) VALUES({','.join('?' for _ in cols)})",
                        tuple(row_vals2[c] for c in cols),
                    )
                    store.append_event(
                        s.conn, run_id=s.run_id, kind="v6.node.settled", actor="gx:job",
                        subject_kind="node", subject_id="wsn_p2_blk",
                        reason="missing prerequisite input artifact",
                        payload={"node_id": "wsn_p2_blk", "status": "BLOCKED", "result_ref": None},
                    )

                # P2-7: grouped summary surfaces failure.summary AND events.reason (never generic 'exited'!)
                lead_row = dict(s.conn.execute("SELECT * FROM p0_roots WHERE thread_id=?", (s.lead.thread,)).fetchone())
                fails = v62_rounds.own_terminal_workspace_failures(
                    s.conn, s.run_id, 0,
                    closing_actor=s.lead.thread,
                    closing_task_id=s.lead.task_id,
                    closing_lease_id=lead_row["lease_id"],
                    closing_turn_id=s.lead.turn,
                )
                by_nid = {x["node_id"]: x for x in fails}
                self.assertEqual(by_nid["wsn_p2_1"]["reason"], "the tool ended with exit code 1")
                self.assertEqual(by_nid["wsn_p2_blk"]["reason"], "missing prerequisite input artifact")

                # P2-6: delayed direct gx_run_step bound to settlement_event_id=ev1 MUST NOT ack a later ev2 on same node!
                body_ev1 = {"node_id": "wsn_p2_1", "status": "FAILED", "settlement_event_id": ev1}
                with store.transaction(s.conn):
                    v6_native.record_call(
                        s.conn,
                        {"threadId": s.lead.thread, "turnId": s.lead.turn, "callId": "rs-ev1",
                         "tool": "gx_run_step", "arguments": {"capability": "meter-telemetry-ingest@3"}},
                        task_id=lead_row["task_id"], lease_id=lead_row["lease_id"],
                    )
                    s.conn.execute(
                        "INSERT INTO p0_root_calls VALUES(?,?,?,?,?)",
                        (s.lead.thread, "rs-ev1", s.lead.turn, "sha", ids.canonical_json(body_ev1)),
                    )
                    ev2 = store.append_event(
                        s.conn, run_id=s.run_id, kind="v6.node.settled", actor="gx:job",
                        subject_kind="node", subject_id="wsn_p2_1",
                        payload={"node_id": "wsn_p2_1", "status": "FAILED", "job_id": "gxj_p2_fail_2", "result_ref": None},
                    )
                TestStep56ABug3CloseAndWorkspace._confirm_ws_status(
                    self, s, lead_row, s.lead.turn, "rs-ev1", "gx_run_step",
                    {"capability": "meter-telemetry-ingest@3"}, body_ev1,
                )
                delivered = v62_rounds._delivered_own_workspace_statuses(
                    s.conn, s.run_id, 0,
                    closing_actor=s.lead.thread, closing_task_id=s.lead.task_id,
                    closing_lease_id=lead_row["lease_id"], closing_turn_id=s.lead.turn,
                )
                self.assertIn((ev1, "wsn_p2_1", "FAILED"), delivered)
                self.assertNotIn((ev2, "wsn_p2_1", "FAILED"), delivered)


class TestStep56AR3CodexFindings(unittest.TestCase):
    """Targeted regression tests for every Codex R2 finding (P1 A, B, C; P2 D, E)."""

    @staticmethod
    def _reissue_lead_lease(s):
        old_root = dict(s.conn.execute("SELECT * FROM p0_roots WHERE thread_id=?", (s.lead.thread,)).fetchone())
        old_lease = old_root["lease_id"]
        with store.transaction(s.conn):
            old_l = store.validate_lease(s.conn, old_lease, task_id=old_root["task_id"])
            store.release_lease(s.conn, old_l["lease_id"])
            reissued = store.issue_lease(
                s.conn, task_id=old_root["task_id"], owner=old_l["owner"],
                principal=s.lead.thread, worker_role=old_l["worker_role"],
                attempt=old_l["attempt"], seconds=600,
            )
            new_lease = reissued["lease_id"]
            s.conn.execute(
                "UPDATE tasks SET lease_id=? WHERE task_id=? AND lease_id=?",
                (new_lease, old_root["task_id"], old_l["lease_id"]),
            )
            s.conn.execute(
                "UPDATE p0_roots SET lease_id=? WHERE root_key=?",
                (new_lease, old_root["root_key"]),
            )
        return old_root, dict(s.conn.execute("SELECT * FROM p0_roots WHERE thread_id=?", (s.lead.thread,)).fetchone())

    @staticmethod
    def _valid_meter_payload():
        window = {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T02:00:00Z"}
        return {
            "site_id": "site_alpha",
            "unit": "kWh",
            "window": window,
            "expected_channels": ["hvac", "lab"],
            "reported_loss_kwh": 0.0,
            "intervals": [
                {"ts": "2026-01-01T00:00:00Z", "main_kwh": 100.0, "submeters": {"hvac": 60.0, "lab": 38.0}},
                {"ts": "2026-01-01T01:00:00Z", "main_kwh": 100.0, "submeters": {"hvac": 60.0, "lab": 38.0}},
            ],
        }

    def test_17_r3_p1a_own_hidden_success_read_bound_to_deciding_lease_no_cross_or_split_lease(self):
        """Codex R2 P1-A: old-lease reads (before or delayed after reissue) & split-lease pages stay late; deciding-lease read adopts."""
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            note = work / "obs.txt"
            note.write_text("North gauge reading 21.4 cm.\n", encoding="utf-8")
            raw_p = work / "raw.json"
            raw_p.write_text(json.dumps(self._valid_meter_payload()), encoding="utf-8")
            with _ConfirmedStudy(
                work / "study_r3_p1a",
                spec_updates={
                    "workspace_api": 1,
                    "workspace": {"objective_scope": "run"},
                    "research_effort": "deep",
                    "capabilities": ["meter-telemetry-ingest@3"],
                    "research_modules": ["ad_hoc@1"],
                    "input_files": [
                        {"path": str(note), "role": "material"},
                        {"path": str(raw_p), "role": "raw_telemetry"},
                    ],
                },
            ) as s:
                note_ref, raw_ref = s.materials[0], s.materials[1]
                # Submit real meter step asynchronously so result_ref is NOT in Lead's frozen visible_refs_json!
                sub = s.call(
                    s.lead, "gx_run_step",
                    {"capability": "meter-telemetry-ingest@3", "inputs": {"raw_telemetry": raw_ref}, "wait": False},
                    "run-meter-async",
                )
                self.assertEqual(sub["status"], "RUNNING")
                settled = s.settle(sub["node_id"])
                res_ref = settled["result_ref"]
                vis = set(json.loads(
                    s.conn.execute(
                        "SELECT visible_refs_json FROM v6_decision_tasks WHERE task_id=?", (s.lead.task_id,)
                    ).fetchone()["visible_refs_json"]
                ))
                self.assertNotIn(res_ref, vis)

                # 1) Confirmed full read on lease_1 BEFORE reissue + second unconfirmed read on lease_1 (delayed)
                s.call(s.lead, "gx_read_artifact", {"ref": res_ref}, "rd-lease1-confirmed")
                delayed_body = s.roots._call({
                    "threadId": s.lead.thread, "turnId": s.lead.turn, "callId": "rd-lease1-delayed",
                    "tool": "gx_read_artifact", "arguments": {"ref": res_ref},
                })
                _, root2 = self._reissue_lead_lease(s)

                # Deliver delayed confirmation for lease_1 call AFTER reissue to lease_2
                with store.transaction(s.conn):
                    v623_exposure.read_completed(
                        s.conn, root2, s.lead.turn,
                        {
                            "type": "dynamicToolCall", "tool": "gx_read_artifact", "status": "completed",
                            "success": True, "id": "rd-lease1-delayed", "arguments": {"ref": res_ref},
                            "contentItems": [{"type": "inputText", "text": ids.canonical_json(delayed_body)}],
                        },
                        thread_id=s.lead.thread, pool_id=root2.get("pool_id") or "oauth",
                    )

                # Fresh deciding-lease evidence on obs.txt for otherwise valid close
                rd_note = s.call(s.lead, "gx_read_source", {"source_ref": note_ref, "segment_id": "p1"}, "rd-note-l2")
                ext_note = s.call(
                    s.lead, "gx_extract_evidence",
                    {
                        "source_ref": note_ref, "segment_id": "p1", "receipt_id": rd_note["receipt_id"],
                        "quote": rd_note["text"], "claim": rd_note["text"], "direction": "supports",
                        "applicability": "North gauge.", "confidence_basis": "Direct note.",
                    },
                    "ext-note-l2",
                )
                close_args = {
                    "conclusion": rd_note["text"],
                    "evidence_refs": [note_ref, ext_note["evidence_ref"]],
                    "stop_reason": "SCIENTIFIC_COMPLETION",
                    "unresolved": [],
                }
                # 2) Seed 43,012-byte Lead-owned result for split-lease test BEFORE triggering close_context_changed handoff!
                svc = ArtifactService(s.conn)
                big_payload = ("A" * 43012).encode("utf-8")
                with store.transaction(s.conn):
                    act_big = svc.publish_bytes(
                        namespace=f"{s.run_id}/ws", rel_path="big_act.json",
                        kind="workspace_activity", media_type="application/json",
                        data=b"{}", run_id=s.run_id, actor=s.lead.thread, origin="HOST_PUT", provenance={},
                    )
                    res_big = svc.publish_bytes(
                        namespace=f"{s.run_id}/ws", rel_path="big_res.txt",
                        kind="job_result", media_type="text/plain",
                        data=big_payload, run_id=s.run_id, actor=s.lead.thread, origin="JOB_OUTPUT", provenance={},
                    )
                    ws_info = s.conn.execute("PRAGMA table_info(workspace_steps)").fetchall()
                    rv = {
                        "op_id": "op_split_1", "run_id": s.run_id, "node_id": "wsn_split_1",
                        "method": "cap@1", "capability": "cap@1", "request_sha": "d" * 64,
                        "activity_ref": act_big.artifact_ref, "created_at": "2026-12-29T00:00:00Z",
                    }
                    cols = [r[1] for r in ws_info if r[1] in rv]
                    s.conn.execute(
                        f"INSERT INTO workspace_steps({','.join(cols)}) VALUES({','.join('?' for _ in cols)})",
                        tuple(rv[c] for c in cols),
                    )
                    store.append_event(
                        s.conn, run_id=s.run_id, kind="v6.node.settled", actor="gx:job",
                        subject_kind="node", subject_id="wsn_split_1",
                        payload={"node_id": "wsn_split_1", "status": "SUCCEEDED", "result_ref": res_big.artifact_ref},
                    )
                    s.roots._allow_refs(root2["root_key"], [res_big.artifact_ref])

                # Both pre-reissue and delayed old-lease reads of res_ref MUST NOT clear lease_2!
                self.assertIsNotNone(
                    v62_rounds.late_evidence(
                        s.conn, s.run_id, 0,
                        closing_actor=s.lead.thread, visible_refs=list(vis),
                        closing_task_id=s.lead.task_id, closing_lease_id=root2["lease_id"],
                        closing_turn_id=s.lead.turn,
                    )
                )
                # Page 1 of big_res confirmed on lease_2
                p1 = s.call(s.lead, "gx_read_artifact", {"ref": res_big.artifact_ref, "offset": 0}, "big-p1-l2")
                off2 = p1["metadata"]["next_offset"]
                self.assertIsNotNone(off2)
                # Reissue to lease_3, read full meter result on lease_3, and read ONLY pages 2+3 of big_res on lease_3
                _, root3 = self._reissue_lead_lease(s)
                s.call(s.lead, "gx_read_artifact", {"ref": res_ref}, "rd-meter-l3")
                off = off2
                idx = 2
                while off is not None:
                    pg = s.call(s.lead, "gx_read_artifact", {"ref": res_big.artifact_ref, "offset": off}, f"big-p{idx}-l3")
                    off = pg["metadata"]["next_offset"]
                    idx += 1
                # Split across lease_2 (page 1) + lease_3 (pages 2+3) MUST remain late!
                self.assertIsNotNone(
                    v62_rounds.late_evidence(
                        s.conn, s.run_id, 0,
                        closing_actor=s.lead.thread, visible_refs=list(vis),
                        closing_task_id=s.lead.task_id, closing_lease_id=root3["lease_id"],
                        closing_turn_id=s.lead.turn,
                    )
                )
                # Missing lease binding also fails closed
                self.assertIsNotNone(
                    v62_rounds.late_evidence(
                        s.conn, s.run_id, 0,
                        closing_actor=s.lead.thread, visible_refs=list(vis),
                        closing_task_id=s.lead.task_id, closing_lease_id=None,
                        closing_turn_id=s.lead.turn,
                    )
                )
                # Re-reading page 1 on lease_3 completes full coverage on lease_3 -> close ADOPTS without recomputing!
                s.call(s.lead, "gx_read_artifact", {"ref": res_big.artifact_ref, "offset": 0}, "big-p1-l3")
                closed = s.call(s.lead, "gx_close_run", close_args, "close-l3-ok")
                self.assertEqual(closed["outcome"], "adopted")

            # Separate Run verifying real gx_close_run raises StaleRevision(close_context_changed) when ONLY old-lease reads exist!
            with _ConfirmedStudy(
                work / "study_r3_p1a_close_refusal",
                spec_updates={
                    "workspace_api": 1,
                    "workspace": {"objective_scope": "run"},
                    "research_effort": "deep",
                    "capabilities": ["meter-telemetry-ingest@3"],
                    "research_modules": ["ad_hoc@1"],
                    "input_files": [
                        {"path": str(note), "role": "material"},
                        {"path": str(raw_p), "role": "raw_telemetry"},
                    ],
                },
            ) as s2:
                note2, raw2 = s2.materials[0], s2.materials[1]
                sub2 = s2.call(
                    s2.lead, "gx_run_step",
                    {"capability": "meter-telemetry-ingest@3", "inputs": {"raw_telemetry": raw2}, "wait": False},
                    "run-meter-async-2",
                )
                settled2 = s2.settle(sub2["node_id"])
                res2 = settled2["result_ref"]
                # Confirm full read on old lease, reissue to replacement lease, attempt gx_close_run -> MUST refuse!
                s2.call(s2.lead, "gx_read_artifact", {"ref": res2}, "rd-old-full")
                self._reissue_lead_lease(s2)
                rd_n2 = s2.call(s2.lead, "gx_read_source", {"source_ref": note2, "segment_id": "p1"}, "rd-n2")
                ext_n2 = s2.call(
                    s2.lead, "gx_extract_evidence",
                    {
                        "source_ref": note2, "segment_id": "p1", "receipt_id": rd_n2["receipt_id"],
                        "quote": rd_n2["text"], "claim": rd_n2["text"], "direction": "supports",
                        "applicability": "North gauge.", "confidence_basis": "Direct note.",
                    },
                    "ext-n2",
                )
                with self.assertRaises(StaleRevision) as err_stale:
                    s2.call(
                        s2.lead, "gx_close_run",
                        {
                            "conclusion": rd_n2["text"],
                            "evidence_refs": [note2, ext_n2["evidence_ref"]],
                            "stop_reason": "SCIENTIFIC_COMPLETION",
                            "unresolved": [],
                        },
                        "close-old-lease-must-refuse",
                    )
                self.assertEqual(err_stale.exception.details.get("reason"), "close_context_changed")

    def test_18_r3_p1b_report_expansion_blocks_off_cursor_transform_for_consultation(self):
        """Codex R2 P1-B: consultation refuses off-cursor derived_transform via report expansion [R] identically to [T] and [R,T]."""
        from gx_core.p0 import v62_reports
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            raw = work / "data.json"
            raw.write_text(json.dumps({"note": "test note", "value": 42}), encoding="utf-8")
            with _ConfirmedStudy(
                work / "study_r3_p1b",
                spec_updates={
                    "workspace_api": 1,
                    "workspace": {"objective_scope": "run"},
                    "research_effort": "deep",
                    "research_modules": ["ad_hoc@1"],
                    "input_files": [{"path": str(raw), "role": "material"}],
                },
            ) as s:
                orig = s.materials[0]
                tx = s.call(
                    s.lead, "gx_python_transform",
                    {
                        "inputs": [orig],
                        "code": "import json; d = json.loads(open(INPUTS[0]['path']).read()); open(OUTPUT_PATH, 'w').write(json.dumps({'note': d['note']}))",
                        "output_filename": "derived.json",
                        "description": "Extract note",
                    },
                    "tx-p1b",
                )
                tx_ref = tx["artifact_ref"]
                # Delegate T to an ordinary Stage Lead, which reads T and submits released report R citing T.
                m1_open = s.call(
                    s.lead, "gx_open_module",
                    {
                        "question": "Inspect derived note",
                        "expected_output": "Note report",
                        "input_refs": [tx_ref],
                        "communication": "shared",
                        "seat_category": "research_worker",
                    },
                    "open-m1-tx",
                )
                m1_scope = m1_open["scope"]
                m1 = s.next_actor(m1_scope)
                s.call(m1, "gx_read_artifact", {"ref": tx_ref}, "m1-rd-tx")
                rep_res = s.report(m1, tx_ref, key="m1-rep-tx", text="Derived note verified.")
                rep_ref = rep_res["report_ref"]
                released = {r["report_ref"] for r in v62_reports._released_rows(s.conn, s.run_id, v62_sources.head_seq(s.conn))}
                self.assertIn(rep_ref, released)
                lead_vis = set(json.loads(
                    s.conn.execute(
                        "SELECT visible_refs_json FROM v6_decision_tasks WHERE task_id=?", (s.lead.task_id,)
                    ).fetchone()["visible_refs_json"]
                ))
                self.assertNotIn(rep_ref, lead_vis)
                self.assertNotIn(tx_ref, lead_vis)

                mod_count_before = s.conn.execute(
                    "SELECT count(*) FROM v62_modules WHERE run_id=?", (s.run_id,)
                ).fetchone()[0]
                # Test report-only [R] FIRST, then [T], [R,T], [T,R] — all MUST fail identically!
                for idx, inp in enumerate(([rep_ref], [tx_ref], [rep_ref, tx_ref], [tx_ref, rep_ref])):
                    with self.assertRaises(ScopeDenied) as err:
                        s.call(
                            s.lead, "gx_open_module",
                            {
                                "question": f"Consult spelling {idx}",
                                "expected_output": "Consultation note",
                                "input_refs": list(inp),
                                "communication": "shared",
                                "consultation_kind": "consultation",
                                "tools": ["gx_read_artifact", "gx_submit_module_report"],
                                "capabilities": [],
                            },
                            f"open-cons-{idx}",
                        )
                    self.assertEqual(err.exception.details.get("reason"), "input_outside_parent_visibility")
                    self.assertIn(tx_ref, err.exception.details.get("missing_refs") or [])

                mod_count_after = s.conn.execute(
                    "SELECT count(*) FROM v62_modules WHERE run_id=?", (s.run_id,)
                ).fetchone()[0]
                self.assertEqual(mod_count_after, mod_count_before)

                # Control 1: Ordinary Stage Lead CAN open [R] (expands R + Lead-owned T).
                stage_ok = s.call(
                    s.lead, "gx_open_module",
                    {
                        "question": "Follow-up stage on report R",
                        "expected_output": "Stage follow-up",
                        "input_refs": [rep_ref],
                        "communication": "shared",
                        "seat_category": "research_worker",
                    },
                    "open-stage-rep",
                )
                g_stage = json.loads(
                    s.conn.execute(
                        "SELECT grant_json FROM v62_modules WHERE run_id=? AND module_instance_id=?",
                        (s.run_id, stage_ok["module_instance_id"]),
                    ).fetchone()["grant_json"]
                )
                self.assertIn(rep_ref, g_stage["input_refs"])
                self.assertIn(tx_ref, g_stage["input_refs"])

    def test_19_r3_p1c_frozen_running_job_delegates_after_completion_without_cursor_shift(self):
        """Codex R2 P1-C: a job frozen as RUNNING in Lead's brief delegates cleanly once settled, with or without replay."""
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            note = work / "obs.txt"
            note.write_text("Auxiliary note.\n", encoding="utf-8")
            raw_p = work / "raw.json"
            raw_p.write_text(json.dumps(self._valid_meter_payload()), encoding="utf-8")
            with _ConfirmedStudy(
                work / "study_r3_p1c",
                spec_updates={
                    "workspace_api": 1,
                    "workspace": {"objective_scope": "run"},
                    "research_effort": "deep",
                    "capabilities": ["meter-telemetry-ingest@3"],
                    "research_modules": ["ad_hoc@1"],
                    "input_files": [
                        {"path": str(note), "role": "material"},
                        {"path": str(raw_p), "role": "raw_telemetry"},
                    ],
                },
            ) as s:
                note_ref, raw_ref = s.materials[0], s.materials[1]
                # 1) Submit meter job asynchronously -> RUNNING
                sub = s.call(
                    s.lead, "gx_run_step",
                    {
                        "capability": "meter-telemetry-ingest@3",
                        "inputs": {"raw_telemetry": raw_ref},
                        "op_id": "op_frozen_running_1",
                        "wait": False,
                    },
                    "submit-async-meter",
                )
                self.assertEqual(sub["status"], "RUNNING")
                node_id = sub["node_id"]

                # 2) Trigger a new Lead decision brief WHILE node_id is still RUNNING (so frozen["nodes"] has status=RUNNING!)
                v6_goal.record_observation(s.conn, s.run_id, note_ref, source="operator-note")
                s.call(
                    s.lead, "gx_decide_revision",
                    {"decision": {"ops": [], "rationale": "Advance brief while async step runs."}},
                    "rev-empty",
                )
                lead2 = s.next_actor("run")
                brief2 = s.brief(lead2)
                frozen_node = next((n for n in brief2.get("nodes", ()) if n.get("node_id") == node_id), None)
                self.assertIsNotNone(frozen_node)
                self.assertEqual(frozen_node["status"], "RUNNING")
                cursor_before = s.conn.execute(
                    "SELECT rc.event_cursor FROM v6_decision_tasks dt "
                    "JOIN research_contexts rc ON rc.context_ref=dt.context_ref AND rc.run_id=dt.run_id "
                    "WHERE dt.run_id=? AND dt.task_id=?",
                    (s.run_id, lead2.task_id),
                ).fetchone()["event_cursor"]

                # 3) Advance the real scheduler until node_id settles SUCCEEDED
                settled = s.settle(node_id)
                job_out_ref = settled["result_ref"]
                jobs_before = s.conn.execute("SELECT count(*) FROM jobs WHERE run_id=?", (s.run_id,)).fetchone()[0]

                # 4) Delegate WITHOUT explicit replay -> succeeds at unchanged cursor!
                m_noreplay = s.call(
                    lead2, "gx_open_module",
                    {
                        "question": "Check settled output without replay",
                        "expected_output": "Verification note",
                        "input_refs": [job_out_ref],
                        "communication": "shared",
                        "seat_category": "research_worker",
                    },
                    "open-frozen-running-no-replay",
                )
                w1 = s.next_actor(m_noreplay["scope"])
                rd1 = s.call(w1, "gx_read_artifact", {"ref": job_out_ref}, "w1-rd-out")
                self.assertIn("site_alpha", json.dumps(rd1))

                # 5) Explicit replay with same op_id and wait=true -> same job, STILL delegates at unchanged cursor!
                rep = s.call(
                    lead2, "gx_run_step",
                    {
                        "capability": "meter-telemetry-ingest@3",
                        "inputs": {"raw_telemetry": raw_ref},
                        "op_id": "op_frozen_running_1",
                        "wait": True,
                        "timeout_s": 30,
                    },
                    "replay-meter-sync",
                )
                self.assertEqual(rep["job_id"], settled["job_id"])
                m_replay = s.call(
                    lead2, "gx_open_module",
                    {
                        "question": "Check settled output after replay",
                        "expected_output": "Verification note 2",
                        "input_refs": [job_out_ref],
                        "communication": "shared",
                        "seat_category": "research_worker",
                    },
                    "open-frozen-running-after-replay",
                )
                w2 = s.next_actor(m_replay["scope"])
                rd2 = s.call(w2, "gx_read_artifact", {"ref": job_out_ref}, "w2-rd-out")
                self.assertIn("site_alpha", json.dumps(rd2))

                jobs_after = s.conn.execute("SELECT count(*) FROM jobs WHERE run_id=?", (s.run_id,)).fetchone()[0]
                self.assertEqual(jobs_after, jobs_before)
                cursor_after = s.conn.execute(
                    "SELECT rc.event_cursor FROM v6_decision_tasks dt "
                    "JOIN research_contexts rc ON rc.context_ref=dt.context_ref AND rc.run_id=dt.run_id "
                    "WHERE dt.run_id=? AND dt.task_id=?",
                    (s.run_id, lead2.task_id),
                ).fetchone()["event_cursor"]
                self.assertEqual(cursor_after, cursor_before)

    def test_20_r3_p2d_and_p2e_settlement_summary_location_and_wire_close_refusal_recovery(self):
        """Codex R2 P2-D & P2-E: summary_location survives on delivered settlement receipts; wire close refusal forwards retryable/suggested_recovery."""
        from types import SimpleNamespace
        from gx_core.p0 import design_charter

        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            note = work / "obs.txt"
            note.write_text("Gauge reading 22.0 cm.\n", encoding="utf-8")
            raw_p = work / "raw.json"
            raw_p.write_text(json.dumps(self._valid_meter_payload()), encoding="utf-8")
            with _ConfirmedStudy(
                work / "study_r3_p2de",
                spec_updates={
                    "workspace_api": 1,
                    "workspace": {"objective_scope": "run"},
                    "research_effort": "deep",
                    "capabilities": ["meter-telemetry-ingest@3"],
                    "input_files": [
                        {"path": str(note), "role": "material"},
                        {"path": str(raw_p), "role": "raw_telemetry"},
                    ],
                },
            ) as s:
                note_ref, raw_ref = s.materials[0], s.materials[1]
                # --- P2-D: Real completed job + verification receipt + settlement_view fixture ---
                step_res = s.call(
                    s.lead, "gx_run_step",
                    {"capability": "meter-telemetry-ingest@3", "inputs": {"raw_telemetry": raw_ref}, "wait": True, "timeout_s": 30},
                    "run-meter-p2d",
                )
                jid = step_res["job_id"]
                svc = ArtifactService(s.conn)
                with store.transaction(s.conn):
                    rcpt_art = svc.publish_bytes(
                        namespace=f"{s.run_id}/verif", rel_path="proof_p2d.json",
                        kind="sci_verification_receipt", media_type="application/json",
                        data=b'{"verdict":"UNASSESSED"}', run_id=s.run_id,
                        actor="gx:verifier", origin="BACKEND", provenance={},
                    )
                    s.conn.execute(
                        """INSERT INTO p0_sci_verification_receipts(
                            job_id, run_id, capability, receipt_artifact_ref, receipt_sha256,
                            overall_scientific_verdict, schema_valid, chiral_inversion_count,
                            receptor_mutation_count, operator_version, summary_json, recorded_at
                        ) VALUES(?, ?, 'meter-telemetry-ingest@3', ?, ?, 'UNASSESSED', 1, 0, 0,
                                 'verifier@1', ?, '2026-12-29T00:00:00Z')""",
                        (jid, s.run_id, rcpt_art.artifact_ref, rcpt_art.sha256, json.dumps({"overall_verdict": "UNASSESSED"})),
                    )
                orig_settlement_view = design_charter.settlement_view

                def _wrapped_settlement_view(conn, rid, cursor, job_ids=None):
                    rows = list(orig_settlement_view(conn, rid, cursor, job_ids=job_ids) or ())
                    if jid in (job_ids or ()):
                        rows.append({
                            "job_id": jid,
                            "status": "settled",
                            "receipt": {"artifact_ref": rcpt_art.artifact_ref},
                        })
                    return rows

                v6_goal.record_observation(s.conn, s.run_id, note_ref, source="operator-note-p2d")
                with mock.patch.object(design_charter, "settlement_view", side_effect=_wrapped_settlement_view):
                    s.call(
                        s.lead, "gx_decide_revision",
                        {"decision": {"ops": [], "rationale": "Refresh brief for verification receipt."}},
                        "rev-p2d",
                    )
                    lead2 = s.next_actor("run")
                brief2 = s.brief(lead2)
                settl_brief = next(x for x in brief2["scientific_settlements"] if x.get("job_id") == jid)
                self.assertEqual(settl_brief["receipt"].get("read_with"), "proof_only")
                self.assertEqual(settl_brief["receipt"].get("summary_location"), "brief.nodes[].verification")

                ctx_full = s.call(lead2, "gx_task_context", {"full": True}, "ctx-p2d-full")
                settl_ctx = next(x for x in ctx_full["scientific_settlements"] if x.get("job_id") == jid)
                self.assertEqual(settl_ctx["receipt"].get("read_with"), "proof_only")
                self.assertEqual(settl_ctx["receipt"].get("summary_location"), "brief.nodes[].verification")

                # Tight/omitted-node delivery copy MUST drop summary_location even on a pre-annotated brief!
                stripped = v6_native.annotate_settlement_receipts_for_delivery(
                    s.conn, s.run_id, {**brief2, "nodes": []}, include_summary_location=True
                )
                settl_stripped = next(x for x in stripped["scientific_settlements"] if x.get("job_id") == jid)
                self.assertEqual(settl_stripped["receipt"].get("read_with"), "proof_only")
                self.assertNotIn("summary_location", settl_stripped["receipt"])
                # And restoring summary_location on a pre-marked receipt when nodes[].verification IS present works too!
                restored = v6_native.annotate_settlement_receipts_for_delivery(
                    s.conn, s.run_id, {**stripped, "nodes": brief2["nodes"]}, include_summary_location=True
                )
                settl_restored = next(x for x in restored["scientific_settlements"] if x.get("job_id") == jid)
                self.assertEqual(settl_restored["receipt"].get("summary_location"), "brief.nodes[].verification")

                # --- P2-E: Wire callback _callback for unseen_own_workspace_failures forwards retryable & suggested_recovery ---
                rd2 = s.call(lead2, "gx_read_source", {"source_ref": note_ref, "segment_id": "p1"}, "rd-p2e")
                ext2 = s.call(
                    lead2, "gx_extract_evidence",
                    {
                        "source_ref": note_ref, "segment_id": "p1", "receipt_id": rd2["receipt_id"],
                        "quote": rd2["text"], "claim": rd2["text"], "direction": "supports",
                        "applicability": "Gauge.", "confidence_basis": "Direct.",
                    },
                    "ext-p2e",
                )
                TestStep56ABug3CloseAndWorkspace._seed_ws_failure(
                    self, s.conn, s.run_id, lead2.thread, "wsn_p2e_fail", "FAILED"
                )
                wire_params = {
                    "threadId": lead2.thread,
                    "turnId": lead2.turn,
                    "callId": "wire-close-p2e",
                    "tool": "gx_close_run",
                    "namespace": "gx",
                    "arguments": {
                        "conclusion": rd2["text"],
                        "evidence_refs": [note_ref, ext2["evidence_ref"]],
                        "stop_reason": "SCIENTIFIC_COMPLETION",
                        "unresolved": [],
                    },
                }
                wire_resp = s.roots._callback(SimpleNamespace(message={"method": "item/tool/call", "params": wire_params}))
                self.assertIs(wire_resp["success"], False)
                wire_body = json.loads(wire_resp["contentItems"][0]["text"])
                self.assertEqual(wire_body.get("code"), "SCHEMA_INVALID")
                self.assertEqual(wire_body.get("reason"), "unseen_own_workspace_failures")
                self.assertIs(wire_body.get("retryable"), True)
                self.assertIn("gx_task_context()", str(wire_body.get("suggested_recovery") or ""))


if __name__ == "__main__":
    unittest.main()
