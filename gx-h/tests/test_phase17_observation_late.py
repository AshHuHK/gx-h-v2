"""G-010.2. A late counterexample changes a relation, not either observed value."""
import json
import unittest

from gx_core.domain import ids
from gx_core.errors import SchemaInvalid
from gx_core.p0 import manifest, module_guidance, observation_equivalence, v6_decisions, v6_goal, v6_native, v62_lead
from tests import test_phase17_equivalence as fixture


class LateReference(unittest.TestCase):
    def setUp(self):
        self.case = c = fixture.Observable()
        self.addCleanup(c.doCleanups)
        # B promises 3600 but uses 86400. C actually measures 3600 and finishes first.
        c.start(old=fixture.angle(), window=86400)
        c.reconsider()
        c.decide(*c.replacement())
        c.settle("C", "E2", "F")
        self.assertEqual(c.state("B")["status"], "RUNNING")
        self.assertEqual(c.state("C")["status"], "SUCCEEDED")
        self.assertEqual(c.state("E2")["status"], "SUCCEEDED")
        self.assertEqual(c.assets.read_json(c.state("C")["result_ref"])["window_s"], 3600)
        self.original = self.published()
        self.before = self.cursor()

    def published(self):
        c = self.case
        return [(tuple(c.state(n)), c.settlement(n), c.assets.read_json(c.state(n)["result_ref"]))
                for n in ("C", "E2")]

    def cursor(self):
        c = self.case
        return c.db.execute("SELECT max(event_id) FROM events WHERE run_id=?", (c.run,)).fetchone()[0]

    def release(self):
        c = self.case
        c.gate.touch()
        c.settle("B")
        self.assertEqual(c.state("B")["status"], "SUCCEEDED")
        self.assertEqual(c.assets.read_json(c.state("B")["result_ref"])["window_s"], 86400)
        self.assertEqual(self.published(), self.original)
        return self.cursor()

    def current(self, node, cursor=None):
        c = self.case
        return observation_equivalence.current_equivalence(c.db, c.run, c.ids[node], cursor=cursor)

    def assert_relation(self, row, node, baseline, status, reason=None):
        self.assertEqual(row["node_id"], self.case.ids[node])
        self.assertEqual(row["equivalent_to"], self.case.ids[baseline])
        self.assertEqual(row["settled_status"], "confirmed")
        self.assertEqual(row["current_status"], status)
        self.assertIs(row["candidate_self_valid"], True)
        self.assertEqual(row["reason"], reason)

    def brief(self, label):
        c = self.case
        ref = c.assets.put(run_id=c.run, content=json.dumps({"review": label}), kind="observation",
                           media_type="application/json", put_by="test", origin="INGEST").artifact_ref
        v6_goal.record_observation(c.db, c.run, ref, source=label)
        self.assertIsNotNone(v6_goal.ensure_task(c.db, c.run))
        c.bind()
        return v6_native.brief(c.roots._binding(c.call["threadId"]))

    def test_late_conflict_is_visible_only_at_and_after_the_new_cursor(self):
        then = self.current("C")
        self.assert_relation(then, "C", "B", "confirmed")
        self.assertEqual(self.cursor(), self.before)
        prior = self.brief("waiting-for-b")
        thread = self.case.call["threadId"]
        self.assertEqual(prior["observation_equivalences"], [then])
        self.case.decide(call_id="retain-current")
        after = self.release()
        self.assertGreater(after, self.before)
        now = self.current("C")
        self.assert_relation(now, "C", "B", "baseline_refuted", "observation_scope_conflict")
        settled, = self.case.db.execute(
            "SELECT event_id FROM events WHERE subject_id=? AND kind='v6.node.settled'",
            (self.case.ids["C"],)).fetchone()
        completed, = self.case.db.execute(
            "SELECT event_id FROM events WHERE subject_id=? AND kind='job.transition' AND new_state='SUCCEEDED'",
            (self.case.state("B")["job_id"],)).fetchone()
        self.assertIsNone(self.current("C", settled - 1))
        self.assertEqual(self.current("C", completed - 1), then)
        self.assertEqual(self.current("C", completed), now)
        self.assertEqual(self.current("C", self.before), then)
        self.assertEqual(self.current("C", prior["trigger"]["through_cursor"]), then)
        self.assertEqual(self.current("C", after), now)
        self.assertEqual(self.cursor(), after)
        self.assertEqual(self.published(), self.original)
        self.assertEqual(self.brief("late-review")["observation_equivalences"], [now])
        self.assertEqual(v6_native.brief(self.case.roots._binding(thread)), prior)

    def test_next_claim_checks_c_itself_without_inheriting_its_relation_to_b(self):
        c = self.case
        self.release()
        first = self.brief("late-review")
        d = c.add("D", "sample@1", None)
        d["inputs"][0]["role"] = "signal"
        d["equivalent_to"] = c.ids["B"]
        head = v6_decisions.head(c.db, c.run)
        with self.assertRaises(SchemaInvalid) as err:
            c.decide(d, call_id="compare-b")
        self.assertEqual(err.exception.details["field"], "ops[0].equivalent_to")
        self.assertIn(err.exception.details["reason"], ("observation_unknown", "observation_incompatible"))
        self.assertEqual(v6_decisions.head(c.db, c.run), head)
        d["equivalent_to"] = c.ids["C"]
        c.decide(d, c.add("read-again", "report@1", "C"), call_id="compare-c")
        c.settle("D", "read-again")
        self.assertEqual(c.state("D")["status"], "SUCCEEDED")
        self.assertEqual(c.assets.read_json(c.state("D")["result_ref"])["window_s"], 3600)
        consumer = c.state("read-again")
        self.assertIn(consumer["status"], ("SUCCEEDED", "REUSED"))
        source, = manifest.read_manifest(c.db, consumer["job_id"])["admission"]["inputs"]
        self.assertEqual(source["artifact_ref"], c.state("C")["result_ref"])
        self.assertEqual(self.published(), self.original)
        self.assertEqual(first["observation_equivalences"], [self.current("C")])
        self.assert_relation(self.current("C"), "C", "B", "baseline_refuted", "observation_scope_conflict")
        self.assert_relation(self.current("D"), "D", "C", "confirmed")
        latest = self.brief("direct-review")
        checks = latest["observation_equivalences"]
        self.assertCountEqual(checks, [self.current("C"), self.current("D")])
        # The older adverse relation must outrank the newer positive one on a short first page.
        for limit in (4096, 8192):
            with self.subTest(limit=limit):
                full, packet = v62_lead.deliver(c.db, latest, limit)
                self.assertLessEqual(len((v6_native.PREFIX + ids.canonical_json(packet)).encode()), limit)
                self.assertEqual(packet["observation_equivalences"][0], self.current("C"))
                self.assertEqual(full["observation_equivalences"], checks)
                frozen = c.assets.read_json(packet["full_brief_ref"])
                self.assertEqual(frozen["observation_equivalences"], checks)

    def test_crowded_minimum_page_keeps_the_original_brief_reachable(self):
        c = self.case
        self.release()
        brief = self.brief("verify-clock")
        correction = dict(summary="A different instrument window changed the interpretation. " * 16,
                          affected_object=c.ids["B"], version=1, fingerprint="f" * 64, source_refs=[c.raw])
        guidance = dict(guidance_id="guidance-1", module_instance_id="sample-seat",
                        module_id="sensor", module_version="1", scope="module:sample-seat",
                        round=1, round_index=1, focus="measurement", options=[], artifact_refs=[c.raw],
                        requester_thread_id="thread-1", requester_pool_id="oauth", request_event_id=10,
                        created_at="2026-12-12T00:00:00Z", reply_tool=module_guidance.REPLY_TOOL)
        # One legal request can fill the page even before the adverse relation is added.
        for size, options in ((2500, []), (4000, []), (4000, [str(i) * 500 for i in range(8)])):
            request = dict(guidance, reason=("Which calibration window? " * 160)[:size], options=options)
            for include_check in (False, True):
                with self.subTest(size=size, options=len(options), include_check=include_check):
                    original = dict(brief, pending_guidance_requests=[request],
                                    substantive_counterevidence=[correction])
                    if not include_check:
                        original.pop("observation_equivalences")
                    full, packet = v62_lead.deliver(c.db, original, 4096)
                    self.assertEqual(packet["full_brief_ref"], full["full_brief_ref"])
                    self.assertIn(packet["full_brief_ref"], packet["evidence_refs"])
                    self.assertEqual(c.assets.read_json(packet["full_brief_ref"]), original)
                    self.assertEqual(full["substantive_counterevidence"], [correction])
                    if include_check:
                        self.assertEqual(full["observation_equivalences"], [self.current("C")])
                    if packet.get("observation_equivalences"):
                        self.assertEqual(packet["observation_equivalences"], [self.current("C")])
                    elif include_check:
                        # A final header reduction can free enough room for the adverse result again.
                        restored = dict(packet, observation_equivalences=full["observation_equivalences"])
                        self.assertGreater(len((v6_native.PREFIX + ids.canonical_json(restored)).encode()), 4096)
                    wire = v6_native.PREFIX + ids.canonical_json(packet)
                    self.assertLessEqual(len(wire.encode()), 4096)
