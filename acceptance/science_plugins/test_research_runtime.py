"""Drive ordinary research while another Codex executable is available on PATH.

Install this release's locked runtime before running. Set GX_ACCEPTANCE_OTHER_CODEX to
an installed 0.172.0 CLI for the real-version comparison. The default uses a local
decoy. Set GX_RESEARCH_RUNTIME_RECEIPTS to a directory to retain the observations.
Inference uses scripted loopback Responses.
"""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "gx-h")]

from acceptance.harness_integrity.wait import local_responses
from acceptance.harness_integrity.wait.test_running_driver import gauge_response
from acceptance.harness_integrity.wait.test_wait import CAP, PROVIDER
from acceptance.release_runtime import CONTROL_PLANE_PACKAGES, provision_runtime
from gx_core.artifacts import ArtifactService
from gx_core.p0 import v62_outputs
from gx_core.plugins.catalog import package_digest


READINGS = [2, 3, 7]
QUESTION = "Calculate the arithmetic mean of these gauge readings: "
MESSAGE = QUESTION + json.dumps(READINGS)

# Record argv at the Python process boundary, including fast --version probes.
# The peer independently reads the running server's executable through Linux /proc.
AUDIT = """\
import json
import os
import sys

def record(event, executable="", argv=()):
    row = {"pid": os.getpid(), "event": event, "executable": executable,
           "server": "app-server" in argv, "version": "--version" in argv}
    with open(os.environ["GX_ACCEPTANCE_PROCESS_LOG"], "a") as stream:
        print(json.dumps(row), file=stream)

def observe(event, arguments):
    if event == "subprocess.Popen":
        record(event, os.fsdecode(arguments[0]), arguments[1])

sys.addaudithook(observe)
record("observer_ready")
"""


def version(binary, env):
    result = subprocess.run([binary, "--version"], env=env, text=True, capture_output=True,
                            timeout=15, check=True)
    return result.stdout.strip()


class ResearchRuntime(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="gx-owned-codex-")))
        self.release = self.work / "release"
        self.cli = self.release / "bin/gx-p0"
        self.cli.parent.mkdir(parents=True)
        shutil.copy2(ROOT / "bin/gx-p0", self.cli)
        for name in (*CONTROL_PLANE_PACKAGES, "contracts", "adapters", "runtime", "workflows", "config"):
            shutil.copytree(ROOT / "gx-h" / name, self.release / "gx-h" / name,
                            ignore=shutil.ignore_patterns("__pycache__", "node_modules"))
        table = self.release / "gx-h/config/workflow_packages.json"
        table.write_text(json.dumps({**json.loads(table.read_bytes()), "plugins": []}))
        lock = Path("release-assets/lock.json")
        (self.release / lock.parent).mkdir()
        shutil.copy2(ROOT / lock, self.release / lock)
        pin = json.loads((ROOT / lock).read_bytes())
        relative = Path("vendor/codex-runtime/package") / pin["linux_x64"]["binary"]
        self.bundled, self.outside = self.release / relative, ROOT / relative
        self.live_servers = []
        self.peer = self.enterContext(local_responses.responses(self.respond))
        self.env = local_responses.environment(self.work, self.peer)
        with self.outside.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        self.assertEqual(digest, pin["linux_x64"]["binary_sha256"])
        outside_version = version(self.outside, self.env)
        self.assertEqual(outside_version, "codex-cli " + pin["codex_version"])
        if host := os.environ.get("GX_ACCEPTANCE_OTHER_CODEX"):
            self.host, host_kind = Path(host).absolute(), "installed CLI"
        else:
            self.host, host_kind = self.work / "external-bin/codex", "synthetic PATH control"
            self.host.parent.mkdir()
            self.host.write_text('#!/bin/sh\n[ "$1" = "--version" ] || exit 93\necho "codex-cli 0.172.0"\n')
            self.host.chmod(0o755)
        self.assertEqual(self.host.name, self.outside.name)
        host_version = version(self.host, self.env)
        self.assertEqual(host_version, "codex-cli 0.172.0")
        self.controls = {"global": str(self.host), "global_kind": host_kind,
                         "global_version": host_version, "model_peer": "scripted loopback Responses",
                         "outside_pinned": str(self.outside), "pinned_version": outside_version,
                         "pinned_sha256": digest, "expected_owned_path": str(self.bundled)}
        self.env["PATH"] = str(self.host.parent) + os.pathsep + self.env["PATH"]
        self.log = self.work / "processes.jsonl"
        observer = self.work / "observer"
        observer.mkdir()
        (observer / "sitecustomize.py").write_text(AUDIT)
        self.env.update(PYTHONPATH=str(observer), GX_ACCEPTANCE_PROCESS_LOG=str(self.log))
        readings = self.work / "gauge.json"
        readings.write_text(json.dumps({"readings": READINGS}))
        self.goal_config = self.work / "goal.json"
        self.goal_config.write_text(json.dumps({
            "research_effort": "quick", "research_modules": [], "capabilities": [],
            "capability_options": [{"method": CAP, "provider": PROVIDER}],
            "input_files": [{"role": "readings", "path": str(readings)}],
        }))

    def respond(self, body, ident):
        process_dir = Path("/proc") / str(self.driver_pid)
        children = (process_dir / "task" / str(self.driver_pid) / "children").read_text().split()
        for pid in children:
            proc = Path("/proc") / pid
            try:
                if b"app-server" in (proc / "cmdline").read_bytes().split(b"\0"):
                    self.live_servers.append({"pid": int(pid), "exe": os.readlink(proc / "exe")})
            except FileNotFoundError:
                continue
        for item in reversed(body["input"]):
            if item.get("role") != "user":
                continue
            content = item["content"]
            texts = [content] if isinstance(content, str) else [part.get("text", "") for part in content]
            for text in texts:
                if text == MESSAGE:
                    values = json.loads(text.removeprefix(QUESTION))
                    answer = f"The mean gauge reading is {sum(values) / len(values):g}."
                    return {"type": "message", "id": ident, "role": "assistant",
                            "content": [{"type": "output_text", "text": answer}]}, {"answer": answer}
        return gauge_response(body, ident)

    def command(self, *args):
        with subprocess.Popen([self.cli, *map(str, args)], env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
            self.driver_pid = process.pid
            try:
                stdout, stderr = process.communicate(timeout=60)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                raise
        return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)

    def start(self, state, timeout):
        return self.command("research", "--state", state, "--run-key", "gauge",
                            "--goal", "Compare the average of the archived water gauge readings.",
                            "--goal-config", self.goal_config, "--timeout", timeout)

    def processes(self):
        rows = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertTrue(any(row["event"] == "observer_ready" for row in rows))
        return [row for row in rows if row["event"] == "subprocess.Popen"]

    def receipt(self, name, **result):
        if directory := os.environ.get("GX_RESEARCH_RUNTIME_RECEIPTS"):
            dest = Path(directory)
            dest.mkdir(parents=True, exist_ok=True)
            (dest / (name + ".json")).write_text(json.dumps({
                **self.controls, **result, "subprocesses": self.processes(),
                "live_servers": self.live_servers, "loopback_requests": self.peer.rows,
            }, indent=2) + "\n")

    def test_internal_host_serves_a_completed_turn_and_measured_job(self):
        provision_runtime(ROOT, self.release)
        self.env["GX_P0_CODEX"] = str(self.outside)
        with self.bundled.open("rb") as stream:
            self.assertEqual(hashlib.file_digest(stream, "sha256").hexdigest(), self.controls["pinned_sha256"])
        self.assertEqual(version(self.bundled, self.env), self.controls["pinned_version"])
        state = self.work / "state"
        started = self.start(state, "0.000001")
        self.assertEqual(started.returncode, 75, started.stderr)
        rid = json.loads(started.stdout)["run_id"]
        queued = self.command("message", "--state", state, "--run-id", rid, "--queue-only",
                              "--message-id", "gauge-mean", "--text", MESSAGE)
        self.assertEqual(queued.returncode, 0, queued.stderr)
        resume = ("research", "--state", state, "--run-id", rid, "--timeout")
        parked = self.command(*resume, "10")
        self.assertEqual(parked.returncode, 75, parked.stderr)
        self.assertEqual(json.loads(parked.stdout).get("waiting_for", {}).get("kind"), "WAITING_CAPABILITY",
                         self.peer.rows)
        plugin = ROOT / "gx-h/tests/fixtures/v62_output"
        installed = self.command("plugin", "install", plugin, "--sha256", package_digest(plugin))
        self.assertEqual(installed.returncode, 0, installed.stderr)
        finished = self.command(*resume, "40")
        self.assertEqual(finished.returncode, 0, finished.stderr + finished.stdout[-600:])
        self.assertEqual(json.loads(finished.stdout)["goal_status"], "CLOSED")
        with closing(sqlite3.connect((state / "gx.db").as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            reply = db.execute(
                """SELECT d.thread_id, d.turn_id, u.terminal_status, r.response FROM p0_main_replies r
                   JOIN p0_root_deliveries d ON d.turn_id=r.turn_id AND d.event_id='human:'||r.message_id
                   JOIN p0_root_turn_usage u USING(thread_id,turn_id)
                   WHERE d.run_id=? AND r.message_id='gauge-mean' AND d.state='acknowledged'""",
                (rid,)).fetchone()
            self.assertIsNotNone(reply, self.peer.rows)
            self.assertEqual((reply["terminal_status"], reply["response"]),
                             ("completed", "The mean gauge reading is 4."))
            job, = db.execute("SELECT job_id,status FROM jobs WHERE run_id=?", (rid,))
            self.assertEqual(job["status"], "SUCCEEDED")
            outputs = v62_outputs.published_outputs(db, rid, job["job_id"])
            mean, = (row for row in outputs if row["output_name"] == "mean.json")
            measured = ArtifactService(db).read_json(mean["artifact_ref"])
            self.assertEqual(measured, {"schema": "mean/1", "value": 4})
        self.receipt("present", run_id=rid, completed_turn=dict(reply), job=dict(job), measured=measured,
                     output=mean, goal_status="CLOSED", exit_code=finished.returncode)
        self.assertTrue(self.live_servers, "No process was observed serving the loopback requests")
        self.assertEqual({row["exe"] for row in self.live_servers}, {str(self.bundled)})
        launches = [row for row in self.processes()
                    if row["server"] or Path(row["executable"]).name == self.bundled.name]
        self.assertTrue(any(row["server"] for row in launches))
        self.assertEqual({row["executable"] for row in launches}, {str(self.bundled)})
        self.assertFalse(any("error" in row for row in self.peer.rows), self.peer.rows)

    def test_missing_executable_refuses_each_external_source_before_launch(self):
        provision_runtime(ROOT, self.release)
        self.bundled.unlink()
        for case, first_on_path, override in (("global-path", self.host, None),
                                              ("pinned-path", self.outside, None),
                                              ("pinned-override", self.host, self.outside)):
            with self.subTest(case=case):
                self.log.write_text("")
                self.live_servers.clear()
                self.peer.rows.clear()
                self.env["PATH"] = str(first_on_path.parent) + os.pathsep + os.environ["PATH"]
                self.env.pop("GX_P0_CODEX", None)
                if override:
                    self.env["GX_P0_CODEX"] = str(override)
                state = self.work / case
                result = self.start(state, "5")
                counts = {"runs": 0, "p0_root_deliveries": 0, "p0_root_turn_usage": 0}
                dbfile = state / "gx.db"
                if dbfile.exists():
                    with closing(sqlite3.connect(dbfile.as_uri() + "?mode=ro", uri=True)) as db:
                        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                        for table in counts.keys() & tables:
                            counts[table] = db.execute("SELECT count(*) FROM " + table).fetchone()[0]
                self.receipt("absent-" + case, path_control=str(first_on_path), override=str(override) if override else None,
                             counts=counts, exit_code=result.returncode, diagnostic=result.stderr.strip())
                self.assertEqual(result.returncode, 1, result.stderr + result.stdout[-450:])
                self.assertIn("bundled Codex App Server", result.stderr)
                self.assertIn(str(self.bundled), result.stderr)
                self.assertEqual(self.processes(), [])
                self.assertEqual(self.peer.rows, [])
                self.assertEqual(set(counts.values()), {0})


if __name__ == "__main__":
    unittest.main()
