"""Install a public instrument provider while the ordinary driver owns a parked Run."""
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

from acceptance.harness_integrity.wait import local_responses
from acceptance.harness_integrity.wait.test_future import FutureWater
from acceptance.harness_integrity.wait.test_wait import CAP
from gx_core.artifacts import ArtifactService
from gx_core.jobs.wakeup import PIPE_NAME
from gx_core.p0 import capability_wait, idle, v62_outputs, v6_native


def gauge_response(body, ident):
    """Choose callbacks from the latest model-visible research brief and its tool history."""
    items = body["input"]
    for index in reversed(range(len(items))):
        if items[index].get("role") not in ("user", "developer"):
            continue
        content = items[index].get("content", [])
        texts = [content] if isinstance(content, str) else [part.get("text", "") for part in content]
        text = next((entry for entry in texts if v6_native.PREFIX in entry), None)
        if text is not None:
            brief = json.JSONDecoder().raw_decode(text.split(v6_native.PREFIX, 1)[1].lstrip())[0]
            break
    else:
        raise ValueError("No research brief in the native turn")
    turn = items[index + 1:]
    calls = {item["call_id"]: item["name"] for item in turn if item.get("type") == "function_call"}
    completed = {calls.get(item["call_id"]) for item in turn if item.get("type") == "function_call_output"}
    if "gx_decide_revision" in completed:
        return {"type": "message", "id": ident, "role": "assistant", "content": [
            {"type": "output_text", "text": "Submitted the instrument decision."}]}, {"tool": "finished"}

    route = next(iter(brief.get("research_intents", ())), None)
    if not route and "gx_query_catalog" not in completed:
        name, args = "gx_query_catalog", {"kind": "all", "pi_method_scope": [], "limit": 1}
    elif not route:
        name, args = "gx_decide_revision", {"decision": {
            "rationale": "The station awaits its gauge method.",
            "ops": [{"op": "open_intent", "intent": "local:water", "question": "What is the mean reading?"},
                    {"op": "wait_capability", "intent": "local:water", "revision": 1, "capability": CAP,
                     "reason": "The gauge needs the documented summary."}]}}
    elif not brief["nodes"] and "gx_select_capability" not in completed:
        if route["capability_ready"]["capability"] != CAP:
            raise ValueError("The Lead did not receive the requested gauge capability")
        name, args = "gx_select_capability", {"action": "enable", "method": CAP, "revision": 0}
    elif not brief["nodes"]:
        inputs = [row["artifact_ref"] for row in brief["materials"] if row.get("role") == "readings"]
        name, args = "gx_decide_revision", {"decision": {
            "rationale": "Measure the mean of the submitted readings.",
            "ops": [{"op": "add_node", "node": "local:mean", "capability": CAP, "inputs": inputs,
                     "question": "What is the mean gauge reading?"},
                    {"op": "bind_intent", "intent": route["intent"], "revision": route["revision"],
                     "nodes": ["local:mean"]}]}}
    else:
        outputs = [row["artifact_ref"] for node in brief["nodes"] for row in node.get("outputs", [])
                   if row.get("output_name") == "mean.json"]
        name, args = "gx_decide_revision", {"decision": {
            "rationale": "Assess the measured gauge outputs.", "evidence_refs": outputs,
            "ops": [{"op": "close_run", "claim_refs": [], "unresolved": []}] if outputs else []}}
    return local_responses.tool_call(body, name, args, ident), {"tool": name, "scope": brief["scope"]}


class RunningGauge(FutureWater):
    def setUp(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.peer = self.enterContext(local_responses.responses(gauge_response))
        # Resolved by the single owner, which never reads PATH: a machine-wide npm install
        # of another version used to become the binary under test here, and the host
        # upgrading it mid-session surfaced as the station's own version guard refusing a
        # server nobody had chosen to start.
        from gx_core.p0 import codex_runtime
        binary = codex_runtime.resolve()
        self.env = local_responses.environment(work, self.peer, binary)
        self.enterContext(patch.dict(os.environ, self.env))
        super().setUp()

    def counters(self, db):
        return {"jobs": db.execute("SELECT count(*) FROM jobs").fetchone()[0],
                "turns": db.execute("SELECT count(*) FROM p0_root_deliveries WHERE method='turn/start'").fetchone()[0],
                "tokens": db.execute("SELECT coalesce(sum(total_tokens),0) FROM p0_root_turn_usage").fetchone()[0],
                "requests": len(self.peer.rows)}

    def test_install_wakes_the_running_driver_and_dispatches_one_cpu_job(self):
        command = [sys.executable, "-B", str(self.cli_path), "research", "--state", str(self.state),
                   "--run-id", self.rid, "--timeout"]
        initial = subprocess.run([*command, "7"], env=self.env, capture_output=True, text=True, timeout=24)
        self.assertEqual(initial.returncode, 75, initial.stderr)
        parked = json.loads(initial.stdout)
        self.assertEqual(parked.get("waiting_for", {}).get("kind"), "WAITING_CAPABILITY",
                         str(self.peer.rows)[-650:] + str(parked)[-950:])
        route = parked["waiting_for"]["intents"][0]["intent"]
        with closing(sqlite3.connect((self.state / "gx.db").as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            before = self.counters(db)
            with subprocess.Popen([*command, "60"], env=self.env, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True) as driver:
                try:
                    deadline = time.monotonic() + 20
                    while driver.poll() is None and time.monotonic() < deadline:
                        if any(fd.resolve() == self.state / PIPE_NAME for fd in Path(f"/proc/{driver.pid}/fd").iterdir()):
                            break
                        time.sleep(.03)
                    else:
                        self.fail("Research process never held its workspace listener")
                    # Span at least one full idle poll of the normal research owner.
                    started = time.monotonic()
                    time.sleep(idle.MAX_SECONDS + .25)
                    waiting = self.counters(db)
                    idle_seconds = time.monotonic() - started
                    self.assertEqual(waiting, before)
                    self.assertIsNone(driver.poll())
                    installed_digest = self.install_approved()
                    stdout, stderr = driver.communicate(timeout=65)
                finally:
                    if driver.poll() is None:
                        driver.terminate()
            self.assertEqual(driver.returncode, 0, stderr + stdout[-800:])
            output = json.loads(stdout)
            self.assertEqual(output["run_id"], self.rid)
            wakes = db.execute("SELECT payload_json FROM events WHERE run_id=? AND kind=?",
                               (self.rid, capability_wait.READY)).fetchall()
            self.assertEqual(len(wakes), 1)
            wake = json.loads(wakes[0][0])
            self.assertEqual((wake["intent"], wake["provider_digest"]), (route, installed_digest))
            jobs = db.execute("SELECT job_id,status FROM jobs WHERE run_id=?", (self.rid,)).fetchall()
            self.assertEqual([job["status"] for job in jobs], ["SUCCEEDED"], str(self.peer.rows)[-1200:])
            outputs = v62_outputs.published_outputs(db, self.rid, jobs[0]["job_id"])
            mean, = (row for row in outputs if row["output_name"] == "mean.json")
            measured = ArtifactService(db).read_json(mean["artifact_ref"])
            self.assertEqual(measured, {"schema": "mean/1", "value": 4})
            self.assertFalse(any("error" in row for row in self.peer.rows), self.peer.rows)
            if dest := os.environ.get("GX_RUNNING_GAUGE_RECEIPT"):
                receipt = {"run_id": self.rid, "driver_pid": driver.pid, "driver_timeout_seconds": 60,
                           "parked": parked["waiting_for"], "waiting_seconds_observed": round(idle_seconds, 3),
                           "before_wait": before, "before_install": waiting,
                           "idle_delta": {k: waiting[k] - v for k, v in before.items()},
                           "after": self.counters(db), "wake": wake, "ready_events": len(wakes),
                           "job": dict(jobs[0]), "result": measured, "output": mean, "exit_code": driver.returncode,
                           "transport": "ordinary CLI, official Codex App Server, scripted loopback Responses",
                           "external_model_requests": 0}
                Path(dest).write_text(json.dumps(receipt, indent=2) + "\n")
