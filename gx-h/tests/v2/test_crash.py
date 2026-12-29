"""Stage 0 crash-recovery suite: 8 crash points x 10 iterations each (80 crash/reopen cycles)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from gx_core.errors import IllegalTransition
from gx_core.v2.artifacts import ArtifactStore, NamedInputEdge
from gx_core.v2.budgets import BudgetLedger
from gx_core.v2.compute import BoundCall, ComputeEngine
from gx_core.v2.ops_policy import compute_science_key, resolve_policy
from gx_core.v2.store import open_store

ITERATIONS = 10


class _SimulatedCrash(RuntimeError):
    pass


class TestStage0CrashRecovery(unittest.TestCase):
    def _make_stack(self, root: Path):
        store = open_store(root / "proj.db")
        arts = ArtifactStore(store, root / "arts")
        budgets = BudgetLedger(store)
        engine = ComputeEngine(store, arts, budgets, root / "jobs")
        return store, arts, budgets, engine

    def _submit_echo(self, engine: ComputeEngine, store, arts, run_id: str, op_id: str, launch_log: Path, sleep_s: float = 0.0) -> dict:
        in_ref = arts.seal(run_id, f"payload-{op_id}".encode("utf-8"))
        res = resolve_policy("crash-echo@1", base_resources={"cpu_threads": 1, "wall_seconds": 15, "memory_mib": 128})
        code = (
            "import pathlib,sys,time; "
            "p=pathlib.Path(sys.argv[1]); p.parent.mkdir(parents=True,exist_ok=True); "
            "open(p,'a').write(sys.argv[2]+'\\n'); "
            "time.sleep(float(sys.argv[3])); "
            "pathlib.Path(sys.argv[4],'result.txt').write_text('ok:'+sys.argv[2])"
        )
        call = BoundCall(
            run_id=run_id, op_id=op_id, capability_version="crash-echo@1",
            argv_template=["{env.python}", "-c", code, str(launch_log), op_id, str(sleep_s), "{out.dir}"],
            inputs=[NamedInputEdge("inp", in_ref.ref, seq=0)],
            resolved=res, science_key=compute_science_key("crash-echo@1", code_closure="v1", inputs=[{"role": "inp", "seq": 0, "sha256": in_ref.sha256}]),
            budget_ref="b-crash",
        )
        return engine.submit(call)

    def _assert_single_launch_charge_terminal(self, store, job_id: str, launch_log: Path, expected_op: str, expected_status: str = "SUCCEEDED") -> None:
        lines = [ln for ln in launch_log.read_text(encoding="utf-8").splitlines() if ln == expected_op] if launch_log.exists() else []
        self.assertEqual(len(lines), 1, f"duplicate/missing launch for {expected_op}: {lines}")
        ev_cnt = store.conn.execute("SELECT count(*) FROM events WHERE kind='job.terminal' AND subject_id=?", (job_id,)).fetchone()[0]
        ob_cnt = store.conn.execute("SELECT count(*) FROM outbox WHERE idempotency_key=?", (f"job.terminal:{job_id}",)).fetchone()[0]
        res_rows = store.conn.execute("SELECT status FROM budget_reservations WHERE job_id=?", (job_id,)).fetchall()
        self.assertEqual((ev_cnt, ob_cnt, len(res_rows), res_rows[0]["status"]), (1, 1, 1, "SETTLED"))
        self.assertEqual(store.conn.execute("SELECT status FROM jobs WHERE job_id=?", (job_id,)).fetchone()["status"], expected_status)

    def test_point1_crash_post_admit_x10(self) -> None:
        for i in range(ITERATIONS):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                log = root / "launches.log"
                s, a, b, e = self._make_stack(root)
                run = s.create_run("p1")
                b.init_budget("b-crash", {"job_submissions": 5, "cpu_seconds": 500})
                job = self._submit_echo(e, s, a, run["run_id"], f"p1_{i}", log)
                s.close()  # Crash immediately after admit before launch.
                s, a, b, e = self._make_stack(root)
                e.reconcile(run["run_id"])
                self.assertEqual(e.get_job(job["job_id"])["status"], "CREATED")
                e.launch(job["job_id"])
                e.wait(job["job_id"], timeout_seconds=15.0)
                self._assert_single_launch_charge_charge(s, job["job_id"], log, f"p1_{i}")
                s.close()

    def _assert_single_launch_charge_charge(self, store, job_id: str, log: Path, op: str, expected_status: str = "SUCCEEDED") -> None:
        self._assert_single_launch_charge_terminal(store, job_id, log, op, expected_status=expected_status)

    def test_point2_crash_fork_lost_ack_x10(self) -> None:
        for i in range(ITERATIONS):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                log = root / "launches.log"
                s, a, b, e = self._make_stack(root)
                run = s.create_run("p2")
                b.init_budget("b-crash", {"job_submissions": 5, "cpu_seconds": 500})
                job = self._submit_echo(e, s, a, run["run_id"], f"p2_{i}", log, sleep_s=0.1)
                with self.assertRaises(_SimulatedCrash):
                    e.launch(job["job_id"], fault_hooks={"after_fork_drop_ack": lambda *_args: (_ for _ in ()).throw(_SimulatedCrash("lost ack"))})
                self.assertEqual(e.get_job(job["job_id"])["status"], "SUBMITTING")
                s.close()
                s, a, b, e = self._make_stack(root)
                done = e.wait(job["job_id"], timeout_seconds=15.0)
                self.assertEqual(done["status"], "SUCCEEDED")
                self._assert_single_launch_charge_terminal(s, job["job_id"], log, f"p2_{i}")
                comp = a.read_json(done["completion_ref"], run_id=run["run_id"])
                self.assertEqual(a.read_bytes(comp["outputs"]["result.txt"]["artifact_ref"]).decode(), f"ok:p2_{i}")
                s.close()

    def test_point3_crash_while_running_x10(self) -> None:
        for i in range(ITERATIONS):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                log = root / "launches.log"
                s, a, b, e = self._make_stack(root)
                run = s.create_run("p3")
                b.init_budget("b-crash", {"job_submissions": 5, "cpu_seconds": 500})
                job = self._submit_echo(e, s, a, run["run_id"], f"p3_{i}", log, sleep_s=0.15)
                e.launch(job["job_id"])
                s.close()  # Host crashes while detached runner continues.
                s, a, b, e = self._make_stack(root)
                done = e.wait(job["job_id"], timeout_seconds=15.0)
                self.assertEqual(done["status"], "SUCCEEDED")
                self._assert_single_launch_charge_terminal(s, job["job_id"], log, f"p3_{i}")
                s.close()

    def test_point4_crash_post_outcome_unproven_cleanup_x10(self) -> None:
        for i in range(ITERATIONS):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                log = root / "launches.log"
                s, a, b, e = self._make_stack(root)
                run = s.create_run("p4")
                b.init_budget("b-crash", {"job_submissions": 5, "cpu_seconds": 500})
                job = self._submit_echo(e, s, a, run["run_id"], f"p4_{i}", log)
                e.launch(job["job_id"])
                # Wait until runner writes outcome.json (before reconcile), then simulate lingering descendant in its own pgid.
                jdir = e.job_dir(job["job_id"])
                deadline = time.monotonic() + 10.0
                while not (jdir / "outcome.json").exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                lingering = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"], start_new_session=True)
                try:
                    out_doc = json.loads((jdir / "outcome.json").read_text(encoding="utf-8"))
                    out_doc["pgid"] = lingering.pid
                    out_doc["cleanup"] = {"proven_gone": False, "survivors": [{"pid": lingering.pid}], "zombies": [], "had_descendants": True}
                    (jdir / "outcome.json").write_text(json.dumps(out_doc), encoding="utf-8")
                    s.close()

                    # Reopen: unproven cleanup MUST hold OUTCOME_UNKNOWN + budget held (never SUCCEEDED!).
                    s, a, b, e = self._make_stack(root)
                    mid = e.reconcile_job(job["job_id"])
                    self.assertEqual(mid["status"], "OUTCOME_UNKNOWN")
                    self.assertEqual(b.reservation_for_job(job["job_id"])["status"], "ACTIVE")
                    self.assertEqual(b.state("b-crash")["spent"]["job_submissions"], 0)
                finally:
                    os.killpg(lingering.pid, signal.SIGKILL)
                    lingering.wait(timeout=5)

                # Once lingering group is actually gone, reconcile converges to FAILED (never retroactively SUCCEEDED!).
                final = e.reconcile_job(job["job_id"])
                self.assertEqual(final["status"], "FAILED")
                self._assert_single_launch_charge_terminal(s, job["job_id"], log, f"p4_{i}", expected_status="FAILED")
                s.close()

    def test_point5_crash_after_blob_install_before_commit_x10(self) -> None:
        for i in range(ITERATIONS):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                log = root / "launches.log"
                s, a, b, e = self._make_stack(root)
                run = s.create_run("p5")
                b.init_budget("b-crash", {"job_submissions": 5, "cpu_seconds": 500})
                job = self._submit_echo(e, s, a, run["run_id"], f"p5_{i}", log)
                e.launch(job["job_id"])
                jdir = e.job_dir(job["job_id"])
                deadline = time.monotonic() + 10.0
                while not (jdir / "outcome.json").exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue((jdir / "outcome.json").exists(), "runner did not produce outcome.json")
                with self.assertRaises(_SimulatedCrash):
                    e.reconcile_job(job["job_id"], fault_hooks={"after_blob_install": lambda *_args: (_ for _ in ()).throw(_SimulatedCrash("pre-commit"))})
                self.assertEqual(e.get_job(job["job_id"])["status"], "RUNNING")
                s.close()

                s, a, b, e = self._make_stack(root)
                done = e.reconcile_job(job["job_id"])
                self.assertEqual(done["status"], "SUCCEEDED")
                self._assert_single_launch_charge_terminal(s, job["job_id"], log, f"p5_{i}")
                comp = a.read_json(done["completion_ref"], run_id=run["run_id"])
                self.assertEqual(a.read_bytes(comp["outputs"]["result.txt"]["artifact_ref"]).decode(), f"ok:p5_{i}")
                s.close()

    def test_point6_crash_budget_settlement_due_debt_retry_x10(self) -> None:
        for i in range(ITERATIONS):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                log = root / "launches.log"
                s, a, b, e = self._make_stack(root)
                run = s.create_run("p6")
                b.init_budget("b-crash", {"job_submissions": 5, "cpu_seconds": 500})
                job = self._submit_echo(e, s, a, run["run_id"], f"p6_{i}", log)
                e.launch(job["job_id"])
                deadline = time.monotonic() + 10.0
                while not (e.job_dir(job["job_id"]) / "outcome.json").exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue((e.job_dir(job["job_id"]) / "outcome.json").exists(), "runner did not produce outcome.json")
                done = e.reconcile_job(job["job_id"], fault_hooks={"fail_budget_settle": lambda _jid: True})
                self.assertEqual(done["status"], "SUCCEEDED")
                self.assertEqual(b.reservation_for_job(job["job_id"])["status"], "DUE")
                self.assertEqual(b.state("b-crash")["spent"]["job_submissions"], 0)
                self.assertGreater(b.state("b-crash")["reserved"]["job_submissions"], 0)
                s.close()

                # Reopen: reconcile retries DUE settlement ONCE, then repeated reconcile does NOT double-charge.
                s, a, b, e = self._make_stack(root)
                e.reconcile(run["run_id"])
                spent_after_1 = dict(b.state("b-crash")["spent"])
                self.assertEqual(spent_after_1["job_submissions"], 1)
                e.reconcile(run["run_id"])
                self.assertEqual(b.state("b-crash")["spent"], spent_after_1)
                self._assert_single_launch_charge_terminal(s, job["job_id"], log, f"p6_{i}")
                s.close()

    def test_point7_crash_after_commit_unacked_outbox_x10(self) -> None:
        for i in range(ITERATIONS):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                log = root / "launches.log"
                s, a, b, e = self._make_stack(root)
                run = s.create_run("p7")
                b.init_budget("b-crash", {"job_submissions": 5, "cpu_seconds": 500})
                job = self._submit_echo(e, s, a, run["run_id"], f"p7_{i}", log)
                e.launch(job["job_id"])
                deadline = time.monotonic() + 10.0
                while not (e.job_dir(job["job_id"]) / "outcome.json").exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue((e.job_dir(job["job_id"]) / "outcome.json").exists(), "runner did not produce outcome.json")
                with self.assertRaises(_SimulatedCrash):
                    e.reconcile_job(job["job_id"], fault_hooks={"after_terminal_commit": lambda _jid: (_ for _ in ()).throw(_SimulatedCrash("unacked"))})
                s.close()

                s, a, b, e = self._make_stack(root)
                e.reconcile(run["run_id"])
                pending = s.pending_outbox(run["run_id"])
                self.assertEqual(len(pending), 1)
                key = pending[0]["idempotency_key"]
                self.assertEqual(key, f"job.terminal:{job['job_id']}")
                self.assertTrue(s.ack(key))
                self.assertEqual(s.pending_outbox(run["run_id"]), [])
                self._assert_single_launch_charge_terminal(s, job["job_id"], log, f"p7_{i}")
                s.close()

    def test_point8_crash_after_idempotent_seal_before_reply_x10(self) -> None:
        for i in range(ITERATIONS):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                s = open_store(root / "seal.db")
                run = s.create_run("p8")
                req = {"milestone": f"m_{i}", "refs": ["gxa_1"]}
                with self.assertRaises(_SimulatedCrash):
                    s.seal_idempotent(
                        run["run_id"], f"seal_op_{i}", req, actor="lead", kind="milestone.sealed",
                        payload={"m": i}, outbox_key=f"milestone:m_{i}", subject_id=f"m_{i}",
                        after_commit_hook=lambda _r: (_ for _ in ()).throw(_SimulatedCrash("dropped reply")),
                    )
                s.close()

                # Reopen & retry exact same op_id + payload -> cached reply, 0 duplicate event/outbox.
                s = open_store(root / "seal.db")
                replay = s.seal_idempotent(
                    run["run_id"], f"seal_op_{i}", req, actor="lead", kind="milestone.sealed",
                    payload={"m": i}, outbox_key=f"milestone:m_{i}", subject_id=f"m_{i}",
                )
                self.assertTrue(replay["sealed"])
                self.assertEqual(s.conn.execute("SELECT count(*) FROM events WHERE kind='milestone.sealed'").fetchone()[0], 1)
                self.assertEqual(s.conn.execute("SELECT count(*) FROM outbox").fetchone()[0], 1)
                s.close()

    def test_r2_concurrency_nested_tx_and_single_tx_cancel_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            log = root / "launches.log"
            s, a, b, e = self._make_stack(root)
            run = s.create_run("r2-guards")
            b.init_budget("b-crash", {"job_submissions": 10, "cpu_seconds": 500})

            # 1. Nested store.tx() MUST refuse reconcile_job/launch/cancel so staging is never deleted before commit.
            j1 = self._submit_echo(e, s, a, run["run_id"], "nested", log)
            with s.tx():
                with self.assertRaises(IllegalTransition):
                    e.launch(j1["job_id"])
                with self.assertRaises(IllegalTransition):
                    e.reconcile_job(j1["job_id"])
                with self.assertRaises(IllegalTransition):
                    e.cancel(j1["job_id"])

            # 2. Single-TX cancel on CREATED fences launch.claim and blocks any later launch.
            done_c = e.cancel(j1["job_id"], reason="user_stop")
            self.assertEqual(done_c["status"], "CANCELLED")
            self.assertEqual(b.reservation_for_job(j1["job_id"])["status"], "RELEASED")
            self.assertEqual(e.launch(j1["job_id"])["status"], "CANCELLED")
            self.assertFalse(log.exists())

            # 3. Late _mark_unknown cannot overwrite already-SUCCEEDED job or break subsequent reconcile.
            j2 = self._submit_echo(e, s, a, run["run_id"], "late_unk", log)
            e.launch(j2["job_id"])
            fin = e.wait(j2["job_id"], timeout_seconds=15.0)
            self.assertEqual(fin["status"], "SUCCEEDED")
            lease = s.claim_job_lease(j2["job_id"], "host")
            after_unk = e._mark_unknown(j2["job_id"], "host", lease["epoch"], "late_probe")
            self.assertEqual(after_unk["status"], "SUCCEEDED")
            e.reconcile(run["run_id"])
            self.assertEqual(e.get_job(j2["job_id"])["status"], "SUCCEEDED")
            s.close()


if __name__ == "__main__":
    unittest.main()
