"""Observe one public synthetic grid through a real driver crash and cold reconciliation.

From the release root, run with its Python and PYTHONPATH=.:gx-h:gx-h/tests:acceptance/v62a.
The single argument is a fresh trial directory outside the checkout.
"""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import time
from unittest.mock import patch

from acceptance.harness_final.jobs.test_shared_jobs import driver_process
from acceptance.v622.test_close import SurveyedStudy
from acceptance.v62a.interleavings_fixture import PRODUCT
from gx_core.artifacts import ArtifactService
from gx_core.jobs import executor, runner
from gx_core.native_release import native_state
from gx_core.p0 import v6_jobs
from gx_core.persistence import store


def clock():
    return datetime.now(timezone.utc).isoformat()


def save(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def load(path):
    return json.loads(path.read_bytes())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def process_state(directory):
    status = load(directory / "status.json")
    observed = {key: status.get(key) for key in (
        "at", "state", "job_id", "runner_pid", "runner_started", "tool_pid", "tool_started")}
    for prefix in ("runner", "tool"):
        pid = observed[prefix + "_pid"]
        observed[prefix + "_proc_start_ticks"] = runner.start_ticks(pid) if pid else None
    observed["observed_utc"] = clock()
    return observed


def in_flight(row):
    return row["state"] == "running" and all(
        row[prefix + "_started"] and row[prefix + "_started"] == row[prefix + "_proc_start_ticks"]
        for prefix in ("runner", "tool")
    )


def crashed_driver(trial, run_id, node_id):
    launch = executor.launch

    def observe_launch(directory):
        receipt = launch(directory)
        with (trial / "launches.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps({"driver_pid": os.getpid(), **receipt}) + "\n")
        end = time.monotonic() + 15
        while time.monotonic() < end:
            if (directory / "status.json").is_file():
                row = process_state(directory)
                if in_flight(row) and row["runner_pid"] == receipt["runner_pid"]:
                    save(trial / "before-kill.json", {
                        "driver_pid": os.getpid(), "job_dir": str(directory.relative_to(trial)), **row})
                    return receipt
            time.sleep(0.015)
        raise RuntimeError("The CPU command did not reach its running state")

    # The existing field fault adapter sends SIGKILL only to its own process.
    with patch.object(executor, "launch", observe_launch):
        driver_process("--die-after-launch", trial / "state", run_id, node_id, node_id)


def cold_driver(trial, run_id, node_id):
    state = trial / "state"
    attempts = []
    before = load(trial / "before-kill.json")
    directory = trial / before["job_dir"]

    def reject_duplicate(job_dir):
        attempts.append(str(job_dir))
        raise AssertionError("Cold reconciliation attempted another physical launch")

    with native_state(state), closing(store.open_store(state / "gx.db")) as db:
        arrival = process_state(directory)
        if not in_flight(arrival):
            raise AssertionError("The cold driver missed the in-flight process")
        if any(before[k] != arrival[k] for k in ("job_id", "runner_pid", "runner_started", "tool_pid", "tool_started")):
            raise AssertionError("Original process identity changed")
        with patch.object(executor, "launch", reject_duplicate):
            end = time.monotonic() + 30
            while time.monotonic() < end:
                v6_jobs.advance(db, run_id)
                node = dict(v6_jobs._node(db, run_id, node_id))
                if node["status"] in v6_jobs.NODE_TERMINAL:
                    break
                time.sleep(0.04)
            else:
                raise TimeoutError("Cold driver did not recover the job")
        assert node["status"] == "SUCCEEDED" and not attempts
        assert node["job_id"] == before["job_id"] and node["result_ref"]
        assets = ArtifactService(db)
        assert assets.verify(node["result_ref"])["ok"]
        grid = assets.read_json(node["result_ref"])
        assert [x["score"] for x in grid["observations"]] == [-0.25, 0.0, -0.25]
        settled = db.execute("SELECT COUNT(*) FROM budget_reservations WHERE subject_kind='job' AND status='SETTLED'").fetchone()[0]
        physical_jobs = db.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (run_id,)).fetchone()[0]
        assert settled == physical_jobs == 1
        outcome = load(directory / "outcome.json")
        assert outcome["runner_pid"] == before["runner_pid"] and outcome["runner_started"] == before["runner_started"]
        finished = process_state(directory)
        assert finished["state"] == "finished" and finished["tool_pid"] == before["tool_pid"]
        save(trial / "cold.json", {
            "driver_pid": os.getpid(), "at_cold_open": arrival,
            "cold_provider_launch_attempts": len(attempts), "accepted_job_rows": physical_jobs,
            "settled_job_reservations": settled, "final_node_status": node["status"],
            "settled_job_id": node["job_id"], "artifact_id": node["result_ref"],
            "artifact_sha256": assets.describe(node["result_ref"])["sha256"],
            "first_job_artifact": grid, "outcome_runner_pid": outcome["runner_pid"],
            "outcome_runner_start_ticks": outcome["runner_started"],
            "outcome_result": outcome["result"], "outcome_sha256": sha(directory / "outcome.json"),
            "final_recorded_tool_pid": finished["tool_pid"], "final_recorded_tool_start_ticks": finished["tool_started"]})


def main(trial):
    if trial.is_relative_to(PRODUCT):
        raise ValueError("Use a fresh external field directory")
    trial.mkdir(parents=True, exist_ok=False)
    begin = clock()
    source = PRODUCT / "gx-h/examples/p01_data/path_a.input.json"
    grid = load(source)
    grid["delay_seconds"] = 5
    save(trial / "grid.json", grid)
    resources = {"cpu_seconds": 300, "api_calls": 16, "tokens": 24000, "worker_tasks": 10,
                 "job_submissions": 2, "gpu_minutes": 0, "gpu_jobs": 0, "wall_hours": 1}
    save(trial / "goal.json", {
        "project": "public-grid-driver-recovery", "research_effort": "deep",
        "research_modules": ["ad_hoc@1"], "capabilities": ["fixture-grid@1"], "plugins": [],
        "input_files": [{"role": "grid", "path": str(trial / "grid.json"), "sha256": sha(trial / "grid.json")}],
        "turn_token_budget": 1000, "run_budget": resources, "workspace_budget": resources})
    state = trial / "state"
    args = [sys.executable, "-B", str(PRODUCT / "bin/gx-p0"), "research", "--state", str(state),
            "--run-key", "public-grid-crash", "--goal", "Measure the three supplied public synthetic grid points.",
            "--goal-config", str(trial / "goal.json"), "--timeout", ".001"]
    env = {**os.environ, "GX_CODEX_OFFLINE":"1", "PYTHONDONTWRITEBYTECODE":"1"}
    opened = subprocess.run(args, env=env, capture_output=True, text=True, cwd=PRODUCT, timeout=40)
    assert opened.returncode == 75, opened.stderr + opened.stdout
    with SurveyedStudy(trial, reopen=True) as scene:
        run_id = scene.run_id
        lead = scene.next_actor("run")
        args = scene.open_args("grid-one", inputs=scene.materials[:1], caps=["fixture-grid@1"])
        args.update(module_id="ad_hoc", focus="data", expected_delivery="Report the three synthetic scores.")
        mod = scene.call(lead, "gx_open_module", args, "open-one")
        worker = scene.next_actor(mod["scope"])
        scene.submit_node(worker, "observe", scene.materials[0], capability="fixture-grid@1",
                          parameters={"operation":"public-grid-recovery"})
        node_id, = scene.conn.execute("SELECT node_id FROM v6_nodes WHERE branch_id=?", (mod["branch_id"],)).fetchone()

    def invoke(phase):
        return subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), phase,
                               str(trial), run_id, node_id], cwd=PRODUCT, env=env,
                              capture_output=True, text=True, timeout=45)

    killed = invoke("--interrupt")
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    with closing(sqlite3.connect((state / "gx.db").as_uri() + "?mode=ro", uri=True)) as db:
        status_after_crash, = db.execute("SELECT status FROM jobs WHERE run_id=?", (run_id,)).fetchone()
        held = db.execute("SELECT COUNT(*) FROM budget_reservations WHERE subject_kind='job' AND status='HELD'").fetchone()[0]
    assert status_after_crash == "SUBMITTING" and held == 1
    recovered = invoke("--cold")
    assert recovered.returncode == 0, recovered.stderr
    first = load(trial / "before-kill.json")
    cold = load(trial / "cold.json")
    launches = [json.loads(s) for s in (trial / "launches.jsonl").read_text().splitlines()]
    assert len(launches) == 1 and first["driver_pid"] != cold["driver_pid"]
    save(trial / "receipt.json", {
        "classification": "Scripted native decisions, normal GX admission, real local CPU provider and real SIGKILL",
        "scientific_domain": "Public synthetic arithmetic control", "method": "fixture-grid@1",
        "started_utc": begin, "finished_utc": clock(), "product_source_commit_at_capture": subprocess.check_output(
            ["git","rev-parse","HEAD"], cwd=PRODUCT, text=True).strip(),
        "source_fixture": str(source.relative_to(PRODUCT)), "source_fixture_sha256": sha(source),
        "input_adjustment": {"delay_seconds":5}, "final_input_sha256": sha(trial / "grid.json"),
        "fault_placement": "The retired driver killed only itself after the runner and tool both matched live /proc start ticks.",
        "run_id": run_id, "node_id": node_id, "job_id": first["job_id"], "state_owner": "state/gx.db",
        "exit_after_kill": killed.returncode, "cold_exit": recovered.returncode,
        "job_state_after_kill": status_after_crash, "held_job_reservations_after_kill": held,
        "provider": {"accepted_before_crash":len(launches), "executions_accepted_total":len(launches),
                     "launch_attempts_in_cold_driver":cold["cold_provider_launch_attempts"],
                     "model_inference_calls":0, "GPU_jobs":0},
        "before_kill":first, "after_cold_recovery":cold})


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] in {"--interrupt", "--cold"}:
        phase = crashed_driver if sys.argv[1] == "--interrupt" else cold_driver
        phase(Path(sys.argv[2]), *sys.argv[3:])
    elif len(sys.argv) == 2:
        main(Path(sys.argv[1]).resolve())
    else:
        raise SystemExit(__doc__)
