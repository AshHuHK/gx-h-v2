import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid

from acceptance.harness_refactor.closing.test_closeout import Study
from acceptance.v62a.interleavings_fixture import PRODUCT
from gx_core.orchestration import service
from gx_core.p0 import cli, meter_limits, v6_goal


def summary(state, *args):
    proc = subprocess.run([sys.executable, "-B", str(PRODUCT / "bin/gx-p0"), "status",
                           "--state", str(state), "--summary", *args],
                          capture_output=True, text=True, check=True)
    return json.loads(proc.stdout)


class OperatorSummary(unittest.TestCase):
    def test_manually_paused_goal_keeps_its_scientific_state_and_events(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "gauge"
        self.assertEqual(summary(path / "state"), {"status": "not_started"})
        with Study(path) as study:
            active = summary(study.state, "--run-id", study.run_id)
            self.assertEqual((active["status"], active["goal_status"]), ("ACTIVE", "OPEN"))
            self.assertEqual(active.get("waiting_for"), v6_goal.waiting_for(study.conn, study.run_id))
            service.run_control(cli.context(study.conn), {
                "run_id": study.run_id, "action": "pause", "reason": "Pause for review",
                "idempotency_key": str(uuid.uuid4())})
            before = study.rows("SELECT event_id FROM events ORDER BY event_id")
            paused = summary(study.state)
            self.assertEqual(paused, summary(study.state, "--run-id", study.run_id))
            self.assertEqual((paused["status"], paused["goal_status"]), ("PAUSED", "OPEN"))
            self.assertIsNone(paused["stop_decision_ref"])
            self.assertEqual(paused["pause"]["reason"], "Pause for review")
            self.assertNotIn("token_budget", paused["pause"])
            self.assertEqual(paused["modules"]["reports_published"], 0)
            self.assertEqual(paused["jobs"], {})
            self.assertEqual(study.rows("SELECT event_id FROM events ORDER BY event_id"), before)

    def test_fully_allocated_workspace_is_distinct_from_a_spent_run(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "gauge"
        with Study(path) as study:
            # The pause records a past event. Show today's funding position separately.
            service.run_control(cli.context(study.conn), {
                "run_id": study.run_id, "action": "pause",
                "reason": "budget_exhausted: " + meter_limits.HARD_TOKEN_REASON,
                "idempotency_key": str(uuid.uuid4())})
            status = summary(study.state)
            budget = status["pause"]["token_budget"]
            scopes = {row["scope"]: row for row in budget["scopes"]}
            self.assertEqual(budget["workspace_unallocated_tokens"], 0)
            for name in ("run", "workspace"):
                self.assertGreater(scopes[name]["hard_limit_remaining"], 0)
                self.assertEqual(scopes[name]["hard_limit_remaining"],
                                 scopes[name]["limit"] - scopes[name]["observed_plus_settled"])
                self.assertEqual(scopes[name]["unfunded_closed_thread_tokens"], 0)
