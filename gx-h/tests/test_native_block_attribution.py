"""Real native transport and core-material briefs share the same instance-level attribution."""
import unittest

from gx_core.p0 import evidence_delivery, research_closeout, v6_native, v62_sources
from tests import test_evidence_delivery as delivery
from tests.test_production_agent_delivery import child_read, notify


class NativeBlockAttribution(unittest.TestCase):
    def setUp(self):
        case = delivery.EvidenceDelivery()
        self.addCleanup(case.doCleanups)
        self.study, self.child, self.words, _ = case.open_study(duplicate=True)
        self.a, self.b = self.study.materials
    def nominate(self, *refs):
        for ref in refs:
            self.study.call(self.study.lead, "gx_link_core_material",
                            {"ref": ref, "reason": "Review the local notice."}, "core-" + ref)

    def read(self, ref):
        read = child_read(self.study, self.child, ref, 1)
        self.assertEqual(read["text"], self.words[1])

    def returned(self, key, text):
        s = self.study
        notify(s, self.child, key, text, wait=True)
        self.assertTrue(s.conn.execute("""SELECT 1 FROM events WHERE run_id=? AND kind='gx.native_message.received'
            AND json_extract(payload_json,'$.message_id')=?""", (s.run_id, key)).fetchone())
        return {ref: [r["delivery_kind"] for r in evidence_delivery.receipt_metadata(s.conn, s.run_id,
                     v62_sources.head_seq(s.conn), "LEAD", ref) if r["call_id"] == key]
                for ref in s.materials}

    def states(self, lead=None):
        s = self.study
        inputs = research_closeout._inputs(s.conn, s.run_id)
        brief = s.brief(lead or s.lead)
        research_closeout.attach(s.conn, brief, inputs["files"], inputs["inputs"]["p0_spec"], v62_sources.head_seq(s.conn))
        return {(item["ref"], item.get("segment_id")): item["state"] for item in brief["core_materials"]}

    def first_close(self, lead=None):
        s = self.study
        self.assertFalse(research_closeout.observed_prompt(s.conn, s.run_id))
        return s.call(lead or s.lead, v6_native.CLOSE, {
            "stop_reason": "INSUFFICIENT_DATA", "conclusion": "The notice covers weekend service.",
            "unresolved": ["Weekday service is unclear."], "evidence_refs": [self.a]}, "first-close")

    def original(self, ref, segment=None):
        s = self.study
        return evidence_delivery.original_inspected(s.conn, s.run_id, v62_sources.head_seq(s.conn), "LEAD", ref, segment)

    def test_prose_with_unread_incidental_reference_preserves_unique_exact_original(self):
        a, b = self.a, self.b
        self.read(a)
        self.assertEqual(self.returned("ordinary", f"A later check might use {b}. The notice says {self.words[1]}"),
                         {a: ["RAW_SPAN", "SUMMARY"], b: []})

    def test_unread_blockquote_label_never_credits_another_read_instance(self):
        a, b = self.a, self.b
        self.read(a)
        for index, quote in enumerate((f"> {b}: {self.words[1]}", f"> {b}\n> {self.words[1]}")):
            with self.subTest(quote=quote):
                facts = self.returned(f"wrong-{index}", f"I checked {a}.\n\n{quote}")
                self.assertFalse(any("RAW_SPAN" in kinds for kinds in facts.values()), facts)
                self.assertEqual(facts[b], [])
                correct = self.returned(f"right-{index}", quote.replace(b, a))
                self.assertIn("RAW_SPAN", correct[a])
                self.assertEqual(correct[b], [])

    def test_joint_mention_preserves_both_reminders_on_first_close(self):
        a, b = self.a, self.b
        self.nominate(a, b)
        self.read(a)
        self.read(b)
        unread = {(a, None): "acquired_unread", (b, None): "acquired_unread"}
        self.assertEqual(self.states(), unread)
        self.assertEqual(self.returned("empty-labels", f"{a}\n\n> {b}:"), {a: [], b: []})
        self.assertEqual(self.states(), unread)
        for index, msg in enumerate((f"Compare {a} and {b}: {self.words[1]}",
                                     f"Neither {a} nor {b}: {self.words[1]}",
                                     f"{a} versus {b}: {self.words[1]}")):
            with self.subTest(msg=msg):
                self.assertEqual(self.returned(f"joint-{index}", msg), {a: [], b: []})
                self.assertEqual(self.states(), unread)
        # A broad historical summary remains visible to the reader. It was sealed
        # before block attribution and cannot retrospectively resolve a reminder.
        for ref in (a, b):
            lead = self.study.lead
            conn = self.study.conn
            digest, = conn.execute("SELECT sha256 FROM artifacts WHERE artifact_ref=?", (ref,)).fetchone()
            task, = conn.execute("SELECT task_id FROM p0_roots WHERE thread_id=?", (lead.thread,)).fetchone()
            evidence_delivery._record(conn, self.study.run_id, ref, digest, self.child, lead.thread,
                        task, lead.turn, "historical-report", "SUMMARY", "gx.handoff.message/1",
                        {"unit": "document"}, text=f"Review {a} with {b}.")
        self.assertEqual(self.states(), unread)
        decision = self.first_close()
        self.assertEqual(decision["outcome"], "core_evidence_available")
        self.assertEqual({(m["ref"], m["state"]) for m in decision["materials"]},
                         {(a, "acquired_unread"), (b, "acquired_unread")})

    def test_separate_reports_resolve_both_reminders(self):
        a, b = self.a, self.b
        self.nominate(a, b)
        self.read(a)
        self.read(b)
        summaries = self.returned("separate", f"- {a}: The route changes on Sundays.\n- {b}: The change is temporary.")
        self.assertEqual(summaries, {a: ["SUMMARY"], b: ["SUMMARY"]})
        self.assertEqual(self.states(), {(a, None):"delegated_summary_received", (b, None):"delegated_summary_received"})
        self.assertFalse(self.original(a) or self.original(b))
        self.assertIn("decision_ref", self.first_close())

    def test_native_single_material_answer_closes_on_first_insufficient_data(self):
        self.nominate(self.a)
        self.read(self.a)
        self.assertEqual(self.returned("direct", "Weekday service is unclear."), {self.a: ["SUMMARY"], self.b: []})
        self.assertEqual(self.states()[self.a, None], "delegated_summary_received")
        self.assertFalse(self.original(self.a))
        self.assertIn("decision_ref", self.first_close())

    def test_signed_module_answer_closes_on_first_insufficient_data(self):
        from acceptance.v62a.interleavings_fixture import draft
        from tests.test_wave2_brain_autonomy import _open_adhoc_module

        s, a = self.study, self.a
        self.nominate(a)
        module = _open_adhoc_module(s, "notice-review", inputs=[a])
        worker = s.next_actor(module["scope"])
        s.call(worker, "gx_read_source", {"source_ref":a,"segment_id":"p2"}, "read-notice")
        s.call(s.lead, v6_native.DECIDE, {"decision":draft(watches=[{"event":"goal_changed","subject_ref":"run"}])},
               "await-review")
        sent = s.report(worker, a, text="Weekend service is described, weekday operation remains uncertain.")
        lead = s.next_actor("run")
        s.call(lead, "gx_read_artifact", {"ref":sent["report_ref"]}, "read-report")
        self.assertEqual(self.states(lead)[a,None], "delegated_summary_received")
        self.assertFalse(self.original(a))
        self.assertIn("decision_ref", self.first_close(lead))

    def test_single_original_answer_satisfies_document_review_and_retains_pi_segment_request(self):
        s, a, b = self.study, self.a, self.b
        self.nominate(a, b)
        self.read(a)
        facts = self.returned("single-report", "The new stop applies on Sundays.")
        self.assertEqual(facts, {a: ["SUMMARY"], b: []})
        self.assertEqual(self.states()[a, None], "delegated_summary_received")
        self.assertEqual(self.states()[b, None], "acquired_unread")
        inputs = research_closeout._inputs(s.conn, s.run_id)
        grant = dict(inputs["inputs"]["p0_spec"], closing_terms={"core_materials":[{"role":"source", "segment_id":"p2"}]})
        def designated():
            brief = s.brief(s.lead)
            research_closeout.attach(s.conn, brief, inputs["files"], grant, v62_sources.head_seq(s.conn))
            return {item["ref"]:item["state"] for item in brief["core_materials"] if item.get("segment_id") == "p2"}
        self.assertEqual(designated(), {a:"acquired_unread", b:"acquired_unread"})
        self.returned("verified-p2", self.words[1])
        self.assertEqual(designated(), {a:"inspected", b:"acquired_unread"})
