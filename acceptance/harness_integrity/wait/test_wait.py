"""A local public water-gauge method becomes selectable while a Run is parked."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from acceptance.release_runtime import provision_runtime
from acceptance.v622.test_close import CloseStudy, SurveyedStudy, actual_packet
from gx_core import config, contracts
from gx_core.capabilities import manifest
from gx_core.p0 import capability_wait, catalog_index, v6_goal
from gx_core.persistence import store
from gx_core.plugins.catalog import package_digest

ROOT = Path(__file__).resolve().parents[3]
CAP = "instrument-series@1"
PROVIDER = "org.example.instrument-series@1.0.0"


class WaterStudy(unittest.TestCase):
    goal = "Compare the average of the archived water gauge readings."

    def cli(self, *args, codes=(0,)):
        proc = subprocess.run([sys.executable, "-B", str(self.cli_path), *map(str, args)],
                              env={**os.environ, "GX_CODEX_OFFLINE": "1"}, capture_output=True, text=True, timeout=25)
        self.assertIn(proc.returncode, codes, proc.stdout + proc.stderr)
        return proc.stderr if proc.returncode == 1 else json.loads(proc.stdout)

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        release = self.folder / "product/gx-h"
        release.mkdir(parents=True)
        provision_runtime(ROOT, release.parent)
        for name in ("contracts", "adapters", "runtime", "workflows"):
            (release / name).symlink_to(config.HARNESS_ROOT / name, target_is_directory=True)
        shutil.copytree(config.HARNESS_ROOT / "gx_core", release / "gx_core", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(config.CONFIG_DIR, release / "config")
        self.cli_path = release.parent / "bin/gx-p0"
        self.cli_path.parent.mkdir()
        shutil.copy2(ROOT / "bin/gx-p0", self.cli_path)
        table = release / "config/workflow_packages.json"
        table.write_text(json.dumps({**json.loads(table.read_bytes()), "plugins": []}))
        self.fixture = ROOT / "gx-h/tests/fixtures/v62_output"
        for owner, key, value in [(config, "HARNESS_ROOT", release), (config, "CONFIG_DIR", release / "config"),
                                  (contracts, "HARNESS_ROOT", release), (manifest, "HARNESS_ROOT", release)]:
            self.enterContext(patch.object(owner, key, value))
        self.pin = self.opening_option(release, table)
        material = self.folder / "water-gauge.json"
        material.write_text(json.dumps({"readings": [2, 3, 7]}))
        goal_config = self.folder / "config.json"
        goal_config.write_text(json.dumps(dict(research_effort="quick", research_modules=[], capabilities=[],
            capability_options=[self.pin], input_files=[dict(role="readings", path=str(material))],
            **getattr(self, "extra_goal_config", {}))))
        self.state = self.folder / "study/state"
        initial = self.cli("research", "--state", self.state, "--run-key", "water-gauge",
                           "--goal", self.goal,
                           "--goal-config", goal_config, "--timeout", "0.000001", codes=(75,))
        self.rid = initial["run_id"]

    def opening_option(self, release, table):
        self.pkg_sha = package_digest(self.fixture)
        # Inspect the known public instrument package to prepare the PI's immutable optional pin.
        self.cli("plugin", "install", self.fixture, "--sha256", self.pkg_sha)
        card, = [r for r in catalog_index.installed_methods() if r.get("provider") == PROVIDER]
        pin = dict(method=CAP, provider=PROVIDER, provider_digest=self.pkg_sha, digest=card["portable_sha256"])
        shutil.rmtree(release / "plugins/installed/org.example.instrument-series")
        table.write_text(json.dumps({**json.loads(table.read_bytes()), "plugins": []}))
        return pin

    def park(self, clauses=None):
        host = SurveyedStudy if clauses is None else CloseStudy
        with host(self.state.parent, reopen=True) as s:
            actor = s.next_actor("run")
            if clauses is not None:
                s.call(actor, "gx_query_catalog", {"kind":"all", "pi_method_scope":clauses}, "operator-scope")
            result = s.call(actor, "gx_decide_revision", {"decision": {
                "rationale": "The authorized gauge summary method is awaiting installation.",
                "ops": [{"op": "open_intent", "intent": "local:water", "question": "What is the mean reading?"},
                        {"op": "wait_capability", "intent": "local:water", "revision": 1,
                         "capability": CAP, "reason": "Need the versioned gauge summary."}]}}, "park")
            return result["aliases"]["local:water"]

    def project(self, command, *opts, codes=(0,)):
        return self.cli(command, "--state", self.state, "--run-id", self.rid, *opts, codes=codes)

    def install_other(self, *, version):
        # A second public instrument package can be present without satisfying the frozen pin.
        source = self.folder / "other-provider"
        shutil.copytree(self.fixture, source)
        plugin = source / "gx_plugin.json"
        data = json.loads(plugin.read_bytes())
        data["version"] = "1.1.0"
        plugin.write_text(json.dumps(data))
        method = source / "series.json"
        body = json.loads(method.read_bytes())
        body["manifest"]["version"] = version
        body["manifest"]["source"]["path"] = body["manifest"]["source"]["path"].replace("1.0.0", "1.1.0")
        method.write_text(json.dumps(body))
        return self.cli("plugin", "install", source, "--sha256", package_digest(source))


class WaterWait(WaterStudy):
    def test_wait_install_cold_resume(self):
        route = self.park()
        parked = self.project("status")
        self.assertEqual(parked["waiting_for"]["kind"], "WAITING_CAPABILITY")
        self.assertEqual(parked["waiting_for"]["intents"][0]["intent"], route)
        self.assertEqual(parked["waiting_for"]["intents"][0]["pin"]["digest"], self.pin["digest"])
        self.install_other(version="2")
        deltas = []
        for _ in range(2):
            refreshed = self.project("capabilities", "--refresh")
            self.assertEqual(refreshed["woken"], [])
            idle = self.project("research", "--timeout", "0.16", codes=(75,))
            self.assertEqual(idle["invocation"]["added"], {"host_turns": 0, "jobs": 0})
            self.assertEqual(idle["waiting_for"]["kind"], "WAITING_CAPABILITY")
            deltas.append(idle["invocation"]["added"])
        self.cli("plugin", "install", self.fixture, "--sha256", self.pkg_sha)
        with ThreadPoolExecutor(max_workers=3) as pool:
            receipts = list(pool.map(lambda _: self.project("capabilities", "--refresh"), range(3)))
        wake, = [r for reply in receipts for r in reply["woken"]]
        self.assertEqual(wake["intent"], route)
        self.assertEqual(wake["revision"], 2)
        self.assertEqual(wake["capability"], CAP)
        self.assertEqual(wake["provider_digest"], self.pkg_sha)
        self.assertEqual(wake["status"], "selectable")
        self.assertEqual(self.project("capabilities", "--refresh")["woken"], [])
        with SurveyedStudy(self.state.parent, reopen=True) as s:
            actor = s.next_actor("run")
            packet = s.brief(actor)
            delivered = actual_packet(s, actor)
            self.assertIn(CAP, json.dumps(delivered["packet"]))
            self.assertEqual(len([c for c in packet["trigger"]["changes"] if c["event"] == "research.capability.ready"]), 1)
            self.assertEqual(packet["research_intents"][0]["revision"], 2)
            self.assertEqual(s.rows("SELECT job_id FROM jobs"), [])
            self.assertEqual(len(s.rows("SELECT task_id FROM v6_decision_tasks")), 2)
            self.assertEqual(packet["research_intents"][0]["capability_ready"], wake)
            self.assertEqual(packet["research_intents"][0]["binding_state"], "CAPABILITY_AVAILABLE")
            s.call(actor, "gx_decide_revision", {"decision":{"rationale":"The range remains open for a separate study.",
                   "ops":[{"op":"resolve_intent","intent":route,"revision":2,"evidence_refs":s.materials}],
                   "evidence_refs":s.materials}}, "assess")
            self.assertIsNone(v6_goal.ensure_task(s.conn, self.rid))
            if target := os.environ.get("GX_WAIT_RECEIPT"):
                events = s.rows("SELECT event_id,kind,subject_id FROM events WHERE run_id=? AND kind IN "
                                "('v6.route.revised','research.catalog.updated','research.capability.ready') ORDER BY event_id",
                                self.rid)
                records = dict(run_id=self.rid, route=route, wait=parked["waiting_for"], idle_invocations=deltas,
                               concurrent_refresh_counts=[len(r["woken"]) for r in receipts], delivery=wake,
                               lead_task=actor.task_id, lead_packet_sha256=delivered["text_sha256"],
                               lead_task_count=2, jobs=0, authorized_active_methods={},
                               transport="scripted native responses, local CLI and package installer", events=events)
                Path(target).write_text(json.dumps(records, indent=2) + "\n")
        self.assertEqual(self.project("capabilities", "--refresh")["woken"], [])
        self.assertEqual(self.project("capabilities")["active"], {})

    def test_cold_driver_recovers_after_interrupted_matching_refresh(self):
        self.park()
        # Same requested name/version under a different provider digest cannot release this wait.
        self.install_other(version="1")
        self.assertEqual(self.project("capabilities", "--refresh")["woken"], [])
        self.assertEqual(self.project("status")["waiting_for"]["kind"], "WAITING_CAPABILITY")
        self.cli("plugin", "install", self.fixture, "--sha256", self.pkg_sha)
        with SurveyedStudy(self.state.parent, reopen=True) as s:
            last, = s.conn.execute("SELECT max(event_id) FROM events").fetchone()
            append = store.append_event
            def interrupt(*args, **kwargs):
                if kwargs.get("kind") == capability_wait.READY:
                    raise RuntimeError("interrupted during matching refresh")
                return append(*args, **kwargs)
            with patch.object(store, "append_event", interrupt), self.assertRaisesRegex(RuntimeError, "interrupted"):
                v6_goal.ensure_task(s.conn, self.rid)
            self.assertEqual(s.rows("SELECT kind FROM events WHERE event_id>? "
                                    "AND kind IN ('research.catalog.updated', 'research.capability.ready')", last), [])
        # A new owner reaches the normal research advancement path without a manual refresh.
        with SurveyedStudy(self.state.parent, reopen=True) as s:
            actor = s.next_actor("run")
            change, = [v for v in s.brief(actor)["trigger"]["changes"] if v["event"] == capability_wait.READY]
            self.assertEqual(change["capability_ready"]["provider_digest"], self.pkg_sha)
            self.assertIsNone(v6_goal.ensure_task(s.conn, self.rid))
            self.assertEqual(s.rows("SELECT kind FROM events WHERE kind=?", capability_wait.READY),
                             [{"kind":capability_wait.READY}])
            self.assertEqual(len(s.rows("SELECT task_id FROM v6_decision_tasks")), 2)
            self.assertEqual(s.rows("SELECT job_id FROM jobs"), [])

if __name__ == "__main__":
    unittest.main()
