"""Exact watched claims remain live across accepted revisions and reassessments."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from acceptance.v621 import test_claim_publication as publication
from acceptance.v62a.interleavings_fixture import branch, draft
from gx_core.errors import SchemaInvalid
from gx_core.p0 import v6_decisions, v6_goal, v62_lead, v621_goal_scope


def watches(*refs):
    return [{"event": "claim_changed", "subject_ref": ref} for ref in refs]


class ClaimWatches(unittest.TestCase):
    def setUp(self):
        self.fixture = publication.ClaimPublication()
        self.addCleanup(self.fixture.doCleanups)

    def research(self, **extra):
        f = self.fixture
        f.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        spec = dict(research_effort="deep", capabilities=[], plugins=[], **extra)
        f.gx = self.enterContext(ResearchStudy(f.folder / "goal", spec_updates=spec))
        return f.gx

    def wait(self, lead, requested, key):
        reply = self.fixture.gx.call(lead, "gx_decide_revision",
                                     {"decision": draft(watches=requested)}, key)
        self.assertEqual(reply["reconsider_when"], requested)

    def changed(self, requested, kind):
        s = self.fixture.gx
        brief = s.brief(s.next_actor("run"))
        change, = [c for c in brief["trigger"]["changes"] if c["event"] == kind]
        self.assertEqual(change["matched_watches"], requested)
        self.assertEqual(brief["previous_decision"]["reconsider_when"], requested)
        self.assertEqual([c["revision"] for c in brief["claims"]], [2])
        self.assertNotIn("_claim_versions", json.dumps(brief))
        return change

    def test_private_branch_filter_follows_legacy_scope_recovery_and_public_adoption_wakes(self):
        f = self.fixture
        s = self.research(research_modules=[], branch_delegation=True)
        op = dict(branch("station"), hypothesis="Clock records can be compared.",
                  alternative="The timing metadata differs.", method_family="Read timestamps.",
                  discriminating_observation="Check the time zone.")
        accepted = s.call(s.lead, "gx_decide_revision", {"decision": draft(op)}, "station")
        bid = accepted["aliases"]["local:station"]
        f.observe("schedule", {"message": "Station records ready."}, data=[])

        def delegate(key, requested):
            lead = s.next_actor("run")
            task = s.call(lead, "gx_delegate_branch",
                          dict(branch_id=bid, question="Compare station reporting intervals."), key)
            worker = s.bind(task["task_id"])
            self.wait(lead, requested, "wait-" + key)
            return worker

        fields = dict(scope="Station timeline.", criteria="Read the record.", limitations="One record only.")
        claim = f.adopt(delegate("first", watches("run")), "record", s.materials, "open",
                        statement="The time zone is unreported.", **fields)
        requested = watches(claim["claim_revision_id"], claim["claim_ref"])
        revision = f.adopt(delegate("second", requested), "revised", s.materials, "open",
                           statement="The station time zone is missing.",
                           previous_claim_ref=claim["claim_revision_id"], **fields)
        change = self.changed(requested, "v6.claim.adopted")
        self.assertEqual(change["scope"], "branch:" + bid)
        after = change["event_id"] - 1
        with patch.object(v62_lead, "branch_ids", return_value={bid}):
            self.assertNotIn(change["event_id"], [r["event_id"] for r in v6_goal._events(s.conn, s.run_id, after)])
            self.assertFalse(v6_goal.visible_claim_successors(s.conn, s.run_id, {revision["claim_revision_id"]}))
        with patch.object(v621_goal_scope, "active", return_value=2):
            self.assertNotIn(change["event_id"], [r["event_id"] for r in v6_goal._events(s.conn, s.run_id, after)])

    def test_reassessment_matches_older_aliases_only_on_later_versions(self):
        f = self.fixture
        f.start()
        s = f.gx
        f.observe("schedule", {"message": "The station will report soon."}, data=[])
        requested = watches(f.initial["claim_revision_id"], f.initial["claim_ref"])
        self.wait(s.next_actor("run"), requested, "wait")
        f.reading("warm", 14)
        self.changed(requested, "v62.claim.reassessed")
        f.reading("cold", 7)
        s.advance()
        with patch.object(v6_goal, "_claim_versions", wraps=v6_goal._claim_versions) as history:
            changes = [r for r in v6_goal._events(s.conn, s.run_id, 0) if r["kind"] == "v62.claim.reassessed"]
        history.assert_called_once()
        self.assertEqual([r["new_revision"] for r in changes], [2, 3])
        hid = f.initial["hypothesis_id"]
        self.assertFalse(v6_goal._claim_versions(s.conn, "another-run", set(), {hid: 3}))
        self.assertFalse(v6_goal._claim_versions(s.conn, s.run_id, set(), {hid: 1}))
        for watch in requested:
            self.assertTrue(v6_goal._matches(changes[1], [watch], s.run_id))
        latest = json.loads(changes[1]["payload_json"])["claim_revision_id"]
        self.assertFalse(v6_goal._matches(changes[0], watches(latest), s.run_id))
        self.assertFalse(v6_goal._matches(changes[1], watches("gxa_unknown"), s.run_id))
        self.assertFalse(v6_goal._matches(changes[1], [dict(requested[0], event="evidence_added")], s.run_id))

        # The database is at @3. A task frozen at @2 must still resume at @2.
        middle = json.loads(changes[0]["payload_json"])["claim_revision_id"]
        for visible, target in (({middle}, middle), ({middle, latest}, latest)):
            successors = v6_goal.visible_claim_successors(s.conn, s.run_id, visible)
            self.assertEqual([successors[w["subject_ref"]] for w in requested], [target, target])

    def open_station(self, alias):
        f = self.fixture
        s = self.research()
        rule = dict(data_refs=s.materials, observable="/measurement/value", operator="gt", threshold=10,
                    target="experimental_observation", measurement_schema=publication.METRIC)
        claim = f.adopt(s.lead, "initial", s.materials, "open", prediction=rule)
        f.observe("schedule", {"message": "Station will report."}, data=[])
        watch, = watches(claim[alias])
        route = dict(op="open_intent", intent="local:station", question="Does the thermometer agree?",
                     wake_condition=watch)
        opened = s.call(s.next_actor("run"), "gx_decide_revision", {"decision": draft(route)}, "open-station")
        self.assertIn(watch, opened["reconsider_when"])
        return s, opened["aliases"]["local:station"], watch, f.reading("warm", 14)

    def test_only_inherited_watch_follows_claim_when_binding_and_parking(self):
        s, intent, old, _ = self.open_station("claim_revision_id")
        lead = s.next_actor("run")
        current = watches(s.brief(lead)["claims"][0]["claim_revision_id"])
        fresh = dict(op="open_intent", intent="local:bad", question="Another line?", wake_condition=old)
        for key, body in (("manual", draft(watches=[old])), ("new", draft(fresh))):
            with self.assertRaises(SchemaInvalid) as error:
                s.call(lead, "gx_decide_revision", {"decision": body}, key)
            self.assertEqual(error.exception.details["reason"], "invalid_watch_subject")
        grant = dict(s.open_args("station", caps=[]), module_id="ad_hoc", module_version="1", focus="research",
                     route_intent=intent, expected_delivery="Check discrepancies in station readings.",
                     sub_budget={"worker_tasks": 1, "api_calls": 1})
        module = s.call(lead, "gx_open_module", grant, "commission")
        bind = dict(op="bind_intent", intent=intent, revision=1, module_instance_id=module["module_instance_id"])
        park = dict(op="wait_capability", intent=intent, revision=2, capability="station-clock@1",
                    reason="Check clock drift.")
        accepted = s.call(lead, "gx_decide_revision", {"decision": draft(bind, park, watches=current)}, "wait")
        self.assertEqual(accepted["reconsider_when"], current)
        graph = json.loads(s.rows("SELECT graph_json FROM v6_graph_versions ORDER BY version DESC LIMIT 1")[0]["graph_json"])
        self.assertEqual(graph["intents"][intent]["wake_condition"], old)

    def test_reopen_follows_proposal_only_with_new_basis_and_visible_successor(self):
        s, intent, old, reading = self.open_station("claim_ref")
        lead = s.next_actor("run")
        end = dict(op="resolve_intent", intent=intent, revision=1, evidence_refs=[reading])
        reopen = dict(op="reopen_intent", intent=intent, revision=2, evidence_refs=[reading])
        with self.assertRaisesRegex(SchemaInvalid, "after its settled revision"):
            s.call(lead, "gx_decide_revision", {"decision": draft(end, reopen, evidence=[reading])}, "same")
        s.call(lead, "gx_decide_revision", {"decision": draft(end, evidence=[reading])}, "settle")
        source = self.fixture.observe("log", {"message": "Independent handwritten record."}, data=[])
        actor = s.next_actor("run")
        current = s.brief(actor)["claims"][0]["claim_revision_id"]
        decision = draft(dict(reopen, evidence_refs=[source]), evidence=[source])
        del decision["reconsider_when"]
        granted = v6_decisions._input_refs
        with patch.object(v6_decisions, "_input_refs", side_effect=lambda c, t: granted(c, t) - {current}):
            with self.assertRaises(SchemaInvalid) as error:
                s.call(actor, "gx_decide_revision", {"decision": decision}, "unavailable")
            self.assertEqual(error.exception.details["intent"], intent)
            self.assertNotIn("Omit reconsider_when", str(error.exception))
        saved = s.call(actor, "gx_decide_revision", {"decision": decision}, "reopen")["reconsider_when"]
        self.assertIn(watches(current)[0], saved)
        self.assertNotIn(old, saved)
