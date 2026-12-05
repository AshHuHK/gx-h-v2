"""Native reply generation, typed transport confirmation, and the actual reader are distinct facts."""
import os
import time
import unittest

from gx_core.domain import ids
from gx_core.hostobs.app_server_client import AppServerClient, AppServerDisconnected, ReceivedMessage
from gx_core.p0 import evidence_delivery, v623_exposure, v62_sources
from tests import test_evidence_delivery as fixture_module


class BrokenReply:
    """Write to a real pipe with no remaining reader."""
    def __init__(self):
        reader, self.writer = os.pipe()
        os.close(reader)
        self.written = 0

    def write_line(self, data, timeout):
        self.written += os.write(self.writer, data)

    def close(self):
        os.close(self.writer)


class ConfirmedOriginals(unittest.TestCase):
    def setUp(self):
        fixture = fixture_module.EvidenceDelivery()
        self.addCleanup(fixture.doCleanups)
        self.study, self.child, self.words, _ = fixture.open_study(duplicate=True)
        self.lead = self.study.lead
        self.a, self.b = self.study.materials

    def arguments(self, tool, ref):
        return {"source_ref":ref, "segment_id":"p2"} if tool == "gx_read_source" else {"ref":ref}

    def request(self, tool, args, call, *, child=False):
        return dict(tool=tool, arguments=args, callId=call,
                    threadId=self.child if child else self.lead.thread,
                    turnId="native-turn" if child else self.lead.turn)

    def observed(self, request, body, *, pool=None, **changes):
        s = self.study
        item = dict(type="dynamicToolCall", id=request["callId"], tool=request["tool"],
                    arguments=request["arguments"], status="completed", success=True,
                    contentItems=[dict(type="inputText", text=ids.canonical_json(body))])
        item.update(changes)
        bound = s.roots._binding(self.lead.thread)
        v623_exposure.read_completed(s.conn, bound, request["turnId"], item,
            thread_id=request["threadId"], pool_id=pool or s.roots._pool_for_row(bound))

    def facts(self, who, ref):
        s = self.study
        cursor = v62_sources.head_seq(s.conn)
        return (evidence_delivery.receipt_metadata(s.conn,s.run_id,cursor,who,ref),
                evidence_delivery.original_inspected(s.conn,s.run_id,cursor,who,ref))

    def test_real_server_reply_zero_bytes_keeps_only_production_for_both_tools(self):
        s = self.study
        for tool in ("gx_read_source", "gx_read_artifact"):
            with self.subTest(tool=tool):
                req = self.request(tool, self.arguments(tool,self.a), "broken-"+tool)
                pipe = BrokenReply()
                client = AppServerClient(transport=pipe, on_server_request=s.roots._callback)
                client.start()
                with self.assertRaises(AppServerDisconnected):
                    client._deliver_callback(ReceivedMessage(1,dict(id=1,method="item/tool/call",params=req)),
                                             time.monotonic()+5)
                self.assertEqual(pipe.written,0)
                self.assertEqual(self.facts("LEAD",self.a), ([], False))
                produced, = s.conn.execute("""SELECT json_extract(payload_json,'$.observed_stage')
                    FROM events WHERE kind='gx.evidence.tool_result_produced'
                    AND json_extract(payload_json,'$.call_id')=?""", (req["callId"],)).fetchone()
                self.assertEqual(produced, "TOOL_RESULT_PRODUCED")
                self.assertEqual(s.conn.execute("SELECT count(*) FROM source_reads").fetchone()[0],0)

    def test_both_tools_confirm_only_successful_exact_result_on_own_pool_and_thread(self):
        for tool, ref in zip(("gx_read_source","gx_read_artifact"), (self.a,self.b)):
            with self.subTest(tool=tool):
                args = self.arguments(tool,ref)
                if tool == "gx_read_artifact":
                    args["offset"] = 0
                req = self.request(tool,args,"native-"+tool)
                reply = self.study.roots._call(req)
                self.assertFalse(self.facts("LEAD",ref)[0])
                self.observed(req, reply, status="failed", success=False)
                self.observed(req, reply, contentItems=[dict(type="inputText",text="clipped")])
                self.observed(req, reply, arguments={})
                actual = self.study.roots._pool_for_row(self.study.roots._binding(self.lead.thread))
                self.observed(req, reply, pool="oauth" if actual=="kimi" else "kimi")
                self.observed(dict(req, threadId=self.child), reply)
                self.assertEqual(self.facts("LEAD",ref), ([], False))
                self.observed(req, reply)
                self.observed(req, reply)
                facts, inspected = self.facts("LEAD",ref)
                self.assertTrue(inspected)
                self.assertEqual([(r["delivery_kind"], r["observed_stage"]) for r in facts],
                                 [("RAW_SPAN","TOOL_OUTPUT_CONFIRMED")])

    def test_late_typed_confirmation_keeps_original_task_and_reader_seat(self):
        from tests.test_wave2_brain_autonomy import _open_adhoc_module
        s = self.study
        req = self.request("gx_read_source", self.arguments("gx_read_source", self.a), "late")
        reply = s.roots._call(req)
        next_task = _open_adhoc_module(s, "later-review", inputs=[self.a])["task_id"]
        s.conn.execute("UPDATE p0_roots SET task_id=? WHERE run_id=? AND thread_id=?",
                       (next_task, s.run_id, self.lead.thread))
        self.observed(req, reply)
        row, = self.facts("LEAD", self.a)[0]
        self.assertEqual((row["task_id"], row["recipient_seat"], row["reader_id"]),
                         (self.lead.task_id, "LEAD", self.lead.thread))
        self.assertNotEqual(row["task_id"], next_task)

    def test_module_cached_operation_confirms_the_call_that_received_it(self):
        from tests.test_wave2_brain_autonomy import _open_adhoc_module
        s = self.study
        opened = _open_adhoc_module(s,"module-review",inputs=[self.a])
        actor = s.next_actor(opened["scope"])
        args = {"ref":self.a,"operation_key":"reread-original"}
        def request(key):
            return dict(tool="gx_read_artifact", arguments=args, callId=key, turnId=actor.turn, threadId=actor.thread)
        first = s.roots._call(request("lost-first"))
        replay = s.roots._call(request("received-second"))
        self.assertEqual(first, replay)
        self.assertFalse(self.facts(actor.thread,self.a)[0])
        item = dict(type="dynamicToolCall",id="received-second", tool="gx_read_artifact", arguments=args,
                    status="completed",success=True,contentItems=[dict(type="inputText",text=ids.canonical_json(replay))])
        v623_exposure.read_completed(s.conn,s.roots._binding(actor.thread),actor.turn,item)
        rows, inspected = self.facts(actor.thread,self.a)
        self.assertTrue(inspected)
        self.assertEqual([row["call_id"] for row in rows], ["received-second"])

    def test_large_nonzero_byte_page_preserves_range_and_role_independent_of_endpoint_rules(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from tests.test_wave2_brain_autonomy import _open_wave25_study
        work = Path(self.enterContext(TemporaryDirectory()))
        path = work / "notes.txt"
        path.write_text("Short preface.\n\n" + ("Extended field observation. " * 1500))
        s = _open_wave25_study(self, input_files=[{"path":str(path),"role":"source"}])
        ref, = s.materials
        root = s.roots._binding(s.lead.thread)
        args = {"ref":ref,"offset":16}
        req = dict(threadId=s.lead.thread, turnId=s.lead.turn, callId="large", tool="gx_read_artifact", arguments=args)
        reply = s.roots._call(req)
        text = ids.canonical_json(reply)
        self.assertGreater(len(text.encode()), 2 * v623_exposure.endpoints.PAGE_BYTES)
        item = dict(id=req["callId"], type="dynamicToolCall", tool=req["tool"], arguments=args,
                    status="completed", success=True, contentItems=[dict(type="inputText",text=text)])
        self.assertIn(s.lead.turn, v623_exposure.pending_reads(s.conn,s.run_id,s.lead.thread))
        v623_exposure.read_completed(s.conn,root,s.lead.turn,item)
        cursor = v62_sources.head_seq(s.conn)
        fact, = evidence_delivery.receipt_metadata(s.conn,s.run_id,cursor,"LEAD",ref)
        bounds = fact["range_spec"]
        self.assertEqual((bounds["start"], bounds["end"]), (16,16 + reply["metadata"]["returned_bytes"]))
        self.assertNotIn(s.lead.turn, v623_exposure.pending_reads(s.conn,s.run_id,s.lead.thread))
        self.assertFalse(evidence_delivery.original_inspected(s.conn,s.run_id,cursor,"LEAD",ref,"p1"))

    def test_forwarded_original_keeps_reader_and_recipient_separate_and_respects_wrapped_labels(self):
        s = self.study
        req = self.request("gx_read_source",self.arguments("gx_read_source",self.a),"child-read",child=True)
        self.observed(req,s.roots._call(req))
        root = s.roots._binding(self.lead.thread)
        for i, wrap in enumerate(("**","_","`")):
            evidence_delivery.record_message(s.conn,root,self.lead.turn,"wrong-"+str(i),self.child,
                f"> {wrap}{self.b}{wrap}: {self.words[1]}")
        self.assertEqual(self.facts("LEAD",self.a), ([],False))
        self.assertEqual(self.facts("LEAD",self.b), ([],False))
        evidence_delivery.record_message(s.conn,root,self.lead.turn,"forwarded",self.child,
                                         f"**{self.a}**: {self.words[1]}")
        rows, inspected = self.facts("LEAD",self.a)
        self.assertFalse(inspected)
        self.assertTrue(self.facts(self.child,self.a)[1])
        raw, = (r for r in rows if r["delivery_kind"]=="RAW_SPAN")
        self.assertEqual((raw["reader_id"],raw["recipient_id"]), (self.child,self.lead.thread))
        passages = evidence_delivery.source_passages(s.conn,
            evidence_delivery.recipient_receipts(s.conn,s.run_id,v62_sources.head_seq(s.conn),"LEAD",self.a))
        self.assertEqual([p["quote"] for p in passages],[self.words[1]])


if __name__ == "__main__":
    unittest.main()
