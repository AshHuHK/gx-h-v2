"""Native receipt identities and independent work results at the production evidence boundary."""
import json
from types import SimpleNamespace
import unittest

from gx_core.p0 import codex_message_adapter, evidence_delivery as delivery, v62_modules, v62_sources
from gx_core.persistence import store
from tests import test_evidence_delivery as fixtures
from tests.test_production_agent_delivery import child_read


class NativeObservationIdentity(unittest.TestCase):
    def setUp(self):
        case = fixtures.EvidenceDelivery()
        self.addCleanup(case.doCleanups)
        self.study,self.child,self.words,_ = case.open_study(duplicate=True)
        self.conn,self.run,self.parent = self.study.conn,self.study.run_id,self.study.lead
        self.root = dict(self.study.roots._binding(self.parent.thread))
        self.pool = self.root.get("pool_id") or "oauth"
        self.a,self.b = self.study.materials
        child_read(self.study,self.child,self.a,1)

    def facts(self, ref):
        return delivery.receipt_metadata(self.conn,self.run,v62_sources.head_seq(self.conn),"LEAD",ref)

    def native(self, key, parts, *, author=None):
        item = dict(type="agent_message",id=key,recipient="/root",author=author or self.child,content=parts)
        self.study.roots._observe(SimpleNamespace(message={"method":"rawResponseItem/completed","params":{
            "threadId":self.parent.thread,"turnId":self.parent.turn,"item":item}}))
        return item

    def frame(self, phase, payload, *, sender=None):
        return dict(type="input_text", text=f"Message Type: {phase}\nTask name: /root\nSender: {sender or self.child}\nPayload:\n{payload}")

    def complete(self, text, *, tid="native-turn"):
        delivery.record_child_turn(self.conn,self.run,self.pool,self.child,
            {"id":tid,"status":"completed","items":[{"type":"agentMessage","id":"reply-"+tid,
                "phase":"final_answer","text":text}]})

    def test_progress_opaque_empty_and_unsuccessful_child_have_no_summary(self):
        progress=self.frame("MESSAGE","I will report later.")
        self.native("amsg-progress",[progress])
        self.native("amsg-opaque",[self.frame("FINAL_ANSWER","A useful-looking headline."),{"type":"encrypted_content","encrypted_content":"opaque"}])
        self.native("amsg-empty",[self.frame("FINAL_ANSWER","")])
        # Native lifecycle and payload agreement decide attribution; the text is deliberately ordinary.
        delivery.record_child_turn(self.conn,self.run,self.pool,self.child,{"id":"native-turn","status":"failed","items":[]})
        self.native("amsg-terminal",[self.frame("FINAL_ANSWER","The result is unavailable.")])
        self.assertEqual(self.facts(self.a),[])
        self.assertIsNone(delivery.material_review(self.conn,self.run,v62_sources.head_seq(self.conn),"LEAD",self.a,None))
        received = [json.loads(r[0]) for r in self.conn.execute("SELECT payload_json FROM events WHERE kind=?", (delivery.NATIVE_RECEIVED,))]
        self.assertEqual(len(received),4)
        opaque=next(r for r in received if r["native_item_id"]=="amsg-opaque")
        self.assertEqual((opaque["content_visibility"],opaque["text"]),("opaque",None))
        self.native("amsg-counterevidence",[self.frame("MESSAGE",self.words[1])])
        self.assertEqual([r["delivery_kind"] for r in self.facts(self.a)],["RAW_SPAN"])

    def test_multipart_final_is_one_complete_message_and_replay_freezes_reads(self):
        payload="Sunday services changed.\nHoliday services continue."
        self.complete(payload)
        parts=[self.frame("FINAL_ANSWER","Sunday services changed."),{"type":"input_text","text":"Holiday services continue."}]
        item=self.native("amsg-study",parts)
        original=self.facts(self.a)
        self.assertEqual([r["delivery_kind"] for r in original],["SUMMARY"])
        self.assertEqual(original[0]["call_id"],"amsg-study")
        child_read(self.study,self.child,self.b,1)
        with store.transaction(self.conn):
            delivery.record_native_message(self.conn,{**self.root,"task_id":"later-task"},"new-parent-turn",item,pool_id=self.pool)
        self.assertEqual((self.facts(self.a),self.facts(self.b)),(original,[]))
        count=self.conn.execute("SELECT count(*) FROM events WHERE kind=?", (delivery.NATIVE_RECEIVED,)).fetchone()[0]
        self.assertEqual(count,1)
        _,r=self.conn.execute("SELECT event_id,payload_json FROM events WHERE kind=?", (delivery.NATIVE_RECEIVED,)).fetchone()
        self.assertEqual(json.loads(r)["text"],"\n".join(p["text"] for p in parts))

    def test_named_child_rebuilt_and_verification_arriving_after_the_parent_item(self):
        alias="/root/literature_reader"
        old="older-reader"
        self.conn.execute("""INSERT INTO p0_native_child_meters(child_id,run_id,root_id,parent_id,owner_turn,metadata_verified)
            VALUES(?,?,?,?,?,1)""",(old,self.run,self.parent.thread,self.parent.thread,self.parent.turn))
        for i,child in enumerate([old,self.child]):
            store.append_event(self.conn,run_id=self.run,kind=v62_modules.NATIVE_COMMISSION,actor=self.parent.thread,
                subject_kind="native_consultation",subject_id=f"child-{i}",payload=dict(child=child,task_name="literature_reader",
                    pool_id=self.pool,turn=self.parent.turn,activity_call_id=f"spawn-{i}"))
        self.complete("The Sunday schedule changed.")
        self.conn.execute("UPDATE p0_native_child_meters SET metadata_verified=0 WHERE child_id=?",(self.child,))
        self.native("amsg-late-bind",[self.frame("FINAL_ANSWER","The Sunday schedule changed.",sender=alias)],author=alias)
        self.assertEqual(self.facts(self.a),[])
        self.conn.execute("UPDATE p0_native_child_meters SET metadata_verified=1 WHERE child_id=?",(self.child,))
        child_read(self.study,self.child,self.b,1)
        delivery.resolve_native_messages(self.conn,self.run,self.pool,self.parent.thread)
        self.assertEqual([(r["delivery_kind"],r["reader_id"]) for r in self.facts(self.a)],[("SUMMARY",self.child)])
        self.assertEqual(self.facts(self.b),[])

    def test_late_child_binding_requires_the_original_native_call(self):
        alias = "/root/reader"
        def observe(method, item):
            self.study.roots._observe(SimpleNamespace(message={"method":method,"params":{
                "threadId":self.parent.thread,"turnId":self.parent.turn,"item":item}}))
        observe("rawResponseItem/completed", {"type":"function_call","namespace":"collaboration",
            "name":"spawn_agent","call_id":"original","arguments":json.dumps({"task_name":"reader"})})
        self.native("amsg-late-work", [self.frame("MESSAGE", self.words[1], sender=alias)], author=alias)
        for key, expected in (("replacement", []), ("original", ["RAW_SPAN"])):
            observe("item/completed", {"type":"subAgentActivity","kind":"started","agentPath":alias,
                                       "id":key,"agentThreadId":self.child})
            delivery.resolve_native_messages(self.conn,self.run,self.pool,self.parent.thread)
            self.assertEqual([r["delivery_kind"] for r in self.facts(self.a)], expected)

    def test_mixed_wait_and_repeated_observations_do_not_duplicate_work(self):
        other="failed-child"
        for key in ("wait-1","wait-2"):
            item=dict(type="collabAgentToolCall",tool="wait",status="failed",id=key,senderThreadId=self.parent.thread,
                      receiverThreadIds=[self.child,other],agentsStates={self.child:dict(status="completed",message="Reviewed the Sunday revision."),
                                                                    other:dict(status="errored",message="No source was available.")})
            self.study.roots._observe(SimpleNamespace(message={"method":"item/completed","params":{
                "threadId":self.parent.thread,"turnId":self.parent.turn,"item":item}}))
        self.assertEqual([r["delivery_kind"] for r in self.facts(self.a)],["SUMMARY"])
        count=self.conn.execute("SELECT count(*) FROM events WHERE kind=?",(delivery.NATIVE_RECEIVED,)).fetchone()[0]
        self.assertEqual(count,4)

    def test_new_assignment_to_same_child_has_new_work_identity(self):
        from tests.test_production_agent_delivery import notify
        for key in ("first", "followup"):
            notify(self.study, self.child, key, "The schedule changed.", wait=True)
        facts = self.facts(self.a)
        self.assertEqual([r["call_id"] for r in facts], ["first", "followup"])
        work = [r[0] for r in self.conn.execute("""
            SELECT json_extract(payload_json,'$.work_identity') FROM events WHERE kind=?
            ORDER BY event_id""", (delivery.NATIVE_ATTRIBUTED,))]
        self.assertEqual(len(set(work)), 2)

    def test_shutdown_or_missing_agent_do_not_claim_an_answer(self):
        self.complete("This was the child's actual answer.")
        for i, text in enumerate(("Agent shut down.", "Agent was not found.")):
            self.native(f"amsg-envelope-{i}", [self.frame("FINAL_ANSWER", text)])
        self.assertEqual(self.facts(self.a), [])

    def test_unframed_message_needs_corresponding_terminal_for_summary(self):
        text = "Weekend revisions remain provisional."
        # The public turn identity can arrive before the final item / completion.
        delivery.record_child_turn(self.conn, self.run, self.pool, self.child,
                                   {"id":"native-turn", "status":"inProgress"})
        self.native("amsg-unframed", [{"type":"input_text","text":text}])
        self.assertEqual(self.facts(self.a), [])
        self.complete(text)
        self.assertEqual([r["delivery_kind"] for r in self.facts(self.a)], ["SUMMARY"])

    def test_same_text_from_two_children_keeps_both_instances(self):
        other="native-child-b"
        self.conn.execute("""INSERT INTO p0_native_child_meters(child_id,run_id,root_id,parent_id,owner_turn,metadata_verified)
            VALUES(?,?,?,?,?,1)""",(other,self.run,self.parent.thread,self.parent.thread,self.parent.turn))
        self.study.roots._child_turns[other]="native-turn"
        child_read(self.study,other,self.a,1)
        text="The revised date is provisional."
        for i,child in enumerate((self.child,other)):
            delivery.record_child_turn(self.conn,self.run,self.pool,child,{"id":"native-turn","status":"completed",
                "items":[{"id":f"answer-{i}","type":"agentMessage","text":text}]})
            self.native(f"amsg-{i}",[self.frame("FINAL_ANSWER",text,sender=child)],author=child)
        self.assertEqual([r["reader_id"] for r in self.facts(self.a)],[self.child,other])
