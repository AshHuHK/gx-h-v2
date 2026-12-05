"""Paired production reads, native Codex notifications, acknowledged turns and report export."""
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from tests import scripted_read_transport
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.p0 import evidence_delivery, research_closeout, research_report, v62_reports, v62_sources, v6_native
from . import test_evidence_delivery as fixtures
from . import test_track23_counterevidence as corrections
from .test_track22_batch1 import _complete_turn


def notify(study, child, key, body, *, wait=False):
    lead = study.lead
    if wait:
        method = "item/completed"
        # This fixture submits a distinct child answer per key. A V1 wait only observes
        # it; emitting the native work operation keeps repeated waits separate from new work.
        study.roots._observe(SimpleNamespace(message={"method":method, "params":{
            "threadId":lead.thread, "turnId":lead.turn, "item":{
                "type":"collabAgentToolCall", "tool":"sendInput", "status":"completed",
                "id":f"child-work-{key}", "senderThreadId":lead.thread, "receiverThreadIds":[child]}}}))
        item = {"type": "collabAgentToolCall", "tool": "wait", "status": "completed", "id": key,
                "senderThreadId": lead.thread, "receiverThreadIds": [child],
                "agentsStates": {child: {"status": "completed", "message": body}}}
    else:
        method = "rawResponseItem/completed"
        item = {"type": "agent_message", "author": child, "recipient": lead.thread,
                "content": [{"type": "input_text", "text": body}]}
        if key is not None:
            item["id"] = key
    study.roots._observe(SimpleNamespace(message={"method": method, "params": {
        "threadId": lead.thread, "turnId": lead.turn, "item": item}}))


def child_read(study, child, ref, which, *, page=False, call=None):
    args = {"ref": ref} if page else {"source_ref": ref, "segment_id": f"p{which+1}"}
    return scripted_read_transport.call(study.roots, {"threadId": child, "turnId": "native-turn", "callId": call or f"read-{ref}-{which}",
                              "tool": "gx_read_artifact" if page else "gx_read_source", "arguments": args})


class ProductionDelivery(unittest.TestCase):
    def open(self):
        case = fixtures.EvidenceDelivery()
        self.addCleanup(case.doCleanups)
        return case.open_study(duplicate=True)

    def test_single_reply_preserves_two_verified_ranges_and_replay_is_idempotent(self):
        s, child, paragraphs, directory = self.open()
        a, b = s.materials
        def facts(recipient, ref):
            return evidence_delivery.receipt_metadata(s.conn, s.run_id, v62_sources.head_seq(s.conn), recipient, ref)
        def raw(ref):
            rows = evidence_delivery.recipient_receipts(s.conn, s.run_id, v62_sources.head_seq(s.conn), "LEAD", ref)
            return [r["quote"] for r in evidence_delivery.source_passages(s.conn, rows)]
        # Same bytes, same previously read text, separate authorized source instances.
        for ref in (a,b):
            self.assertIn(paragraphs[1], child_read(s, child, ref, 1, page=True)["content"])
        self.assertTrue(facts(child, a) and facts(child, b))
        with patch.object(ArtifactService, "get", side_effect=AssertionError("original read inside receipt")), \
             patch.object(ArtifactService, "read_bytes", side_effect=AssertionError("blob read inside receipt")):
            notify(s, child, "ambiguous-wait", paragraphs[1], wait=True)
            self.assertEqual(facts("LEAD",a) + facts("LEAD",b), [])
            delivered, = s.conn.execute("SELECT payload_json FROM events WHERE kind='gx.native_message.received'")
            self.assertEqual(json.loads(delivered[0])["observed_stage"], "PARENT_RECEIVED")
            notify(s, child, None, a + "\n" + paragraphs[1])
        self.assertEqual(raw(a), [paragraphs[1]])
        self.assertEqual(raw(b), [])
        self.assertFalse(research_closeout._reads(s.conn,s.run_id,"run",b,None,set(s.materials)))
        text = f"{a}: {paragraphs[0]}\n{b}: {paragraphs[2]}"
        notify(s, child, "both", text)
        first = facts("LEAD", a) + facts("LEAD", b)
        self.assertEqual({(r["artifact_ref"],r["range_spec"]["start"]) for r in first
                          if r["delivery_kind"] == "RAW_SPAN" and r["call_id"] == "both"},
                         {(a,0), (b,len(("\n\n".join(paragraphs[:2])+"\n\n").encode()))})
        notify(s, child, "both", text)
        self.assertEqual(facts("LEAD", a) + facts("LEAD", b), first)
        self.assertEqual(set(raw(a)), set(paragraphs[:2]))
        self.assertEqual(raw(b), [paragraphs[2]])
        s.call(s.lead, "gx_close_run", {"conclusion":"The regional notices describe the route.",
               "evidence_refs":[a,b], "stop_reason":"SCIENTIFIC_COMPLETION","unresolved":[]}, "close")
        s.advance()
        paths = research_report.export(s.conn, s.run_id, directory, {})
        doc = json.loads(Path(paths["result"]).read_bytes())
        self.assertEqual(doc["goal_status"], "CLOSED")
        shown = {(e["source_ref"],e["quote"]) for e in doc["report_view"]["references"] if e["delivery_kind"]=="RAW_SPAN"}
        self.assertEqual(shown, {(a,paragraphs[0]),(a,paragraphs[1]),(b,paragraphs[2])})

    def test_message_replay_uses_reads_at_receipt_and_only_credited_author(self):
        s, child, p, directory = self.open()
        a,b = s.materials
        def rows(ref):
            return evidence_delivery.receipt_metadata(s.conn,s.run_id,v62_sources.head_seq(s.conn),"LEAD",ref)
        notify(s,child,"before",f"{a}\n{p[0]}")
        self.assertEqual(rows(a), [])
        child_read(s,child,a,0)
        notify(s,child,"before",f"{a}\n{p[0]}")
        notify(s,child,"wrong-source",f"{b}\n{p[0]}")
        self.assertEqual(rows(a) + rows(b), [])
        notify(s,child,"later",p[0])
        received, = [r for r in rows(a) if r["delivery_kind"] == "RAW_SPAN"]
        self.assertEqual(received["range_spec"]["id"], "p1")
        self.assertEqual(rows(b), [])

    def test_acknowledged_turn_aborted_before_request_preserves_exact_stage(self):
        case = corrections.DecidingInputTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        s,a = case.study, case.lead
        flag = case.flag("D8", "Replace D8 with the corrected instrument reading")
        s.call(a, v6_native.DECIDE, {"decision":{"rationale":"Consider the instrument amendment.",
               "evidence_refs":[case.ref],"ops":[],"reconsider_when":[{"event":"evidence_added","subject_ref":"run"}]}}, "wait")
        _complete_turn(s.roots, a.thread, a.turn)
        s.advance()
        next_actor = s.next_actor("run")
        s.roots._observe(SimpleNamespace(message={"method":"turn/completed","params":{
            "threadId":next_actor.thread, "turn":{"id":next_actor.turn, "status":"interrupted","items":[]}}}))
        actual = [json.loads(r[0]) for r in s.conn.execute("SELECT payload_json FROM events WHERE kind=? AND actor=?",
                  (v62_reports.COUNTEREVIDENCE_RECEIVED,next_actor.thread))]
        at_turn = [row for row in actual if row["turn_id"]==next_actor.turn
                   and any(c["version"]==flag["event_id"] for c in row["corrections"])]
        self.assertTrue(at_turn)
        self.assertEqual({(r["observed_stage"],r["model_input_status"]) for r in at_turn},
                         {("TURN_ACKNOWLEDGED","UNOBSERVED")})

    def test_module_proofs_follow_each_delivered_finding_and_exact_position(self):
        import hashlib
        import tempfile
        from gx_core.p0 import v623_exposure
        from . import test_v62_modules_publication as publications

        owner = publications.ModulePublications()
        self.addCleanup(owner.doCleanups)
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        same = "The instrument measured 12.54 percent change."
        repeated = "The second instrument measured 5.64 percent change."
        originals = [work / "first.txt", work / "second.txt"]
        for path in originals:
            path.write_text("\n\n".join([same, repeated, repeated]) + "\n")
        s = owner.scenario("deep", [publications.LITERATURE], input_files=[
            {"role": "test_fixture", "path": str(path)} for path in originals])
        a, b = s.materials
        reader = owner.open_module(s, publications.LITERATURE, "Read the two field reports.", [a,b])
        owner.wait_for_reports(s)
        for ref, seg in [(a,"p1"), (a,"p2"), (a,"p3"), (b,"p1")]:
            s.call(reader, "gx_read_source", {"source_ref":ref, "segment_id":seg}, f"read-{ref}-{seg}")
        findings = [{"text":same, "source_refs":[a]}, {"text":same, "source_refs":[b]},
                    {"text":repeated, "source_refs":[a]}]
        submitted = s.report(reader, a, findings=findings, artifact_refs=[a,b])
        lead = s.next_actor("run")
        ref = submitted["report_ref"]
        bundle = s.call(lead, "gx_read_artifact", {"ref":ref}, "complete-report")
        self.assertEqual([q["finding_index"] for q in bundle["source_quotations"]], [0,1,2])

        def received(key):
            facts = [fact for source in (a,b) for fact in evidence_delivery.receipt_metadata(
                s.conn,s.run_id,v62_sources.head_seq(s.conn),"LEAD",source) if fact["call_id"]==key]
            return {(f["artifact_ref"],f["range_spec"]["id"]) for f in facts if f["delivery_kind"]=="RAW_SPAN"}

        self.assertEqual(received("complete-report"), {(a,"p1"),(b,"p1")})
        def ack(key, delivered):
            received_report = {"report_ref":ref, "source_quotations":bundle["source_quotations"], **delivered}
            packet = {"goal_version":1, "scope":"run", "module_reports":[received_report]}
            brief = v6_native.PREFIX + json.dumps(packet)
            binding = dict(s.roots._binding(lead.thread), brief=brief)
            v623_exposure.brief_ack(s.conn,binding,{"method":"turn/start","turn_id":lead.turn,"event_id":key,
                                      "text_sha256":hashlib.sha256(brief.encode()).hexdigest()})
            return received(key)

        self.assertEqual(ack("only-first", {"findings": findings[:1]}), {(a,"p1")})
        self.assertEqual(ack("both-findings", {"findings": findings[:2]}), {(a,"p1"),(b,"p1")})
        self.assertEqual(ack("multi-source-finding", {"findings":[{"text":same,"source_refs":[a,b]}]}), set())
        self.assertEqual(ack("ambiguous-summary", {"short_answer":{"answer":same,"source_refs":[a,b]}}), set())
        self.assertEqual(ack("duplicate-position", {"short_answer":{"answer":repeated,"source_refs":[a]}}), set())
