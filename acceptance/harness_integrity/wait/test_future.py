"""Cold Run continuation with a versioned provider that did not exist at launch."""
import json
import os
from pathlib import Path
import shutil

from acceptance.harness_integrity.wait import test_wait as water
from acceptance.v622.test_close import SurveyedStudy
from gx_core.p0 import capability_views, capability_wait
from gx_core.plugins.catalog import package_digest


class FutureWater(water.WaterStudy):
    def opening_option(self, release, table):
        self.assertEqual(json.loads(table.read_bytes())["plugins"], [])
        return {"method": water.CAP, "provider": water.PROVIDER}

    def install_approved(self):
        # Create the specific output package only after the Run has opened.
        source = self.folder / "new-instrument"
        shutil.copytree(self.fixture, source)
        (source / "build.txt").write_text(f"Municipal gauge build for {self.rid}\n")
        sha = package_digest(source)
        self.cli("plugin", "install", source, "--sha256", sha)
        return sha

    def enable(self, key, *, revision=0, provider=water.PROVIDER, sha=None, codes=(0,)):
        args = ["--enable", water.CAP, "--revision", revision, "--request-id", key]
        if provider is not None:
            args.extend(["--provider", provider])
        if sha is not None:
            args.extend(["--sha256", sha])
        return self.project("capabilities", *args, codes=codes)


class FutureAuthorization(FutureWater):
    def test_install_after_closure_does_not_pin_or_change_the_completed_study(self):
        with SurveyedStudy(self.state.parent, reopen=True) as s:
            lead = s.next_actor("run")
            s.call(lead, "gx_decide_revision", {"decision": {
                "rationale": "Close the gauge study with calibration unresolved.",
                "ops": [{"op": "close_run", "claim_refs": [], "unresolved": ["Gauge calibration"]}]}}, "close")
            self.assertIn(s.rows("SELECT status FROM v6_goals")[0]["status"], ("CLOSING", "CLOSED"))
            before = s.rows("SELECT max(event_id) AS through FROM events WHERE run_id=?", self.rid)
        self.install_approved()
        self.assertEqual(self.project("capabilities", "--refresh")["woken"], [])
        with SurveyedStudy(self.state.parent, reopen=True) as s:
            self.assertEqual(s.rows("SELECT max(event_id) AS through FROM events WHERE run_id=?", self.rid), before)
            self.assertEqual(s.rows("SELECT event_id FROM events WHERE kind=?", capability_views.PINNED), [])

    def test_named_future_package_wakes_once_and_lead_selects_verified_bytes(self):
        route = self.park()
        parked = self.project("status")["waiting_for"]
        self.assertEqual(parked["kind"], "WAITING_CAPABILITY")
        self.assertEqual(parked["intents"][0]["pin"], {"provider": water.PROVIDER})
        self.assertEqual(self.project("capabilities", "--refresh")["woken"], [])
        self.install_other(version="1")
        self.assertEqual(self.project("capabilities", "--refresh")["woken"], [])
        wrong_provider = self.enable("wrong-provider", provider="org.example.instrument-series@1.1.0", codes=(1,))
        idle = self.project("research", "--timeout", "0.15", codes=(75,))
        self.assertEqual(idle["invocation"]["added"], {"jobs":0, "host_turns":0})
        self.assertEqual(idle["waiting_for"]["kind"], "WAITING_CAPABILITY")

        installed_sha = self.install_approved()
        wake, = self.project("capabilities", "--refresh")["woken"]
        self.assertEqual((wake["intent"], wake["provider"], wake["provider_digest"], wake["status"]),
                         (route, water.PROVIDER, installed_sha, "selectable"))
        self.assertRegex(wake["digest"], "^[0-9a-f]{64}$")
        self.assertEqual(self.project("capabilities")["active"], {})
        self.assertEqual(self.project("capabilities", "--refresh")["woken"], [])
        wrong_digest = self.enable("wrong-digest", sha="0"*64, codes=(1,))
        with SurveyedStudy(self.state.parent, reopen=True) as s:
            actor = s.next_actor("run")
            record, = [change for change in s.brief(actor)["trigger"]["changes"] if change["event"] == capability_wait.READY]
            self.assertEqual(record["capability_ready"]["digest"], wake["digest"])
            (pin,) = s.rows("SELECT event_id,payload_json FROM events WHERE run_id=? AND kind=?",
                            self.rid, capability_views.PINNED)
            self.assertLess(pin["event_id"], wake["event_id"])
            self.assertEqual(json.loads(pin["payload_json"]), dict(method=water.CAP, provider=water.PROVIDER,
                                                                  digest=wake["digest"], provider_digest=installed_sha))
            result = s.call(actor, "gx_select_capability", {"action":"enable", "method":water.CAP, "revision":0}, "use-gauge")
            self.assertEqual(result["active"], {water.CAP: wake["digest"]})
            self.assertEqual(s.rows("SELECT job_id FROM jobs"), [])
            self.assertEqual(len(s.rows("SELECT task_id FROM v6_decision_tasks")), 2)
            self.assertEqual(len(s.rows("SELECT event_id FROM events WHERE kind=?", capability_wait.READY)), 1)
        stale = self.enable("stale-revision", revision=0, codes=(1,))
        self.assertIn("STALE_REVISION", stale)
        if target := os.environ.get("GX_FUTURE_WAIT_RECEIPT"):
            Path(target).write_text(json.dumps(dict(run_id=self.rid, opening=self.pin, wait=parked, wake=wake,
                post_install_active_before_selection={}, after_selection=result, idle=idle["invocation"]["added"],
                jobs=0, ready_events=1, lead_tasks=2, first_pin_event=pin["event_id"], wrong_provider=wrong_provider.strip(),
                wrong_digest=wrong_digest.strip(), stale=stale.strip()), indent=2) + "\n")

    def test_explicit_enable_can_bind_and_wake_without_prior_refresh(self):
        self.park()
        self.install_other(version="1")
        sha = self.install_approved()
        bound = self.enable("real-provider", provider=None)
        self.assertIn(water.CAP, bound["active"])
        self.assertEqual(self.enable("real-provider", provider=None), bound)
        self.assertEqual(self.project("capabilities", "--refresh")["woken"], [])
        with SurveyedStudy(self.state.parent, reopen=True) as s:
            actor = s.next_actor("run")
            (wake,) = [c["capability_ready"] for c in s.brief(actor)["trigger"]["changes"] if c["event"] == capability_wait.READY]
            self.assertEqual((wake["provider"], wake["provider_digest"], wake["digest"]),
                             (water.PROVIDER, sha, bound["active"][water.CAP]))
            self.assertEqual(s.rows("SELECT job_id FROM jobs"), [])


class RestrictedFutureAuthorization(FutureWater):
    clause = "Do not use the instrument-series method for this study."
    goal = "Compare the archived water readings. " + clause
    extra_goal_config = {"method_scope_policy": "gx.method_scope/1"}

    def test_matching_installed_package_remains_outside_pi_method_scope(self):
        self.park(clauses=[{"kind":"exclude", "quote":self.clause, "targets":[water.CAP]}])
        self.install_approved()
        self.assertEqual(self.project("capabilities", "--refresh")["woken"], [])
        blocked = self.enable("explicit-but-restricted", codes=(1,))
        self.assertIn("SCOPE_DENIED", blocked)
        self.assertEqual(self.project("capabilities")["active"], {})
        idle = self.project("research", "--timeout", "0.15", codes=(75,))
        self.assertEqual(idle["invocation"]["added"], {"jobs":0, "host_turns":0})
        self.assertEqual(idle["waiting_for"]["kind"], "WAITING_CAPABILITY")
