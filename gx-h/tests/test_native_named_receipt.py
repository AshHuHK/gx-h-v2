"""Codex V2 returns the native child's path while GX reads are keyed by child thread."""
import json
from pathlib import Path
from types import SimpleNamespace
import unittest

from gx_core.p0 import evidence_delivery, research_closeout, research_report, v62_modules, v62_sources
from . import test_evidence_delivery as fixtures
from .test_production_agent_delivery import child_read


class NativeNamedReceipt(unittest.TestCase):
    def test_v2_spawn_intent_binding_and_parent_final_message(self):
        owner = fixtures.EvidenceDelivery()
        self.addCleanup(owner.doCleanups)
        study, child, _, work = owner.open_study(duplicate=True)
        parent = study.lead
        first, second = study.materials
        alias = "/root/notice_reader"
        task = {"run_id": study.run_id, "scope": "run"}

        def observe(method, item):
            study.roots._observe(SimpleNamespace(message={"method": method, "params": {
                "threadId": parent.thread, "turnId": parent.turn, "item": item}}))

        def facts(ref):
            return evidence_delivery.receipt_metadata(study.conn, study.run_id,
                v62_sources.head_seq(study.conn), "LEAD", ref)

        def material(ref):
            return research_closeout._material_state(study.conn, task, {"ref": ref}, set(study.materials))

        observe("rawResponseItem/completed", {"type": "function_call", "namespace": "collaboration",
                "name": "spawn_agent", "call_id": "spawn-reader", "arguments": json.dumps({
                    "task_name": "notice_reader", "message": "Read the first notice and briefly summarize it."})})
        observe("item/completed", {"id": "reader-started", "type": "subAgentActivity", "kind": "started",
                                   "agentPath": alias, "agentThreadId": child})
        bindings = study.conn.execute("""SELECT json_extract(payload_json,'$.child') FROM events
            WHERE run_id=? AND actor=? AND kind=? AND json_extract(payload_json,'$.task_name')=?
            ORDER BY event_id""", (study.run_id, parent.thread, v62_modules.NATIVE_COMMISSION, "notice_reader"))
        self.assertEqual([r[0] for r in bindings], [None, child])
        child_read(study, child, first, 1)
        self.assertEqual(material(first), ("acquired_unread", first))
        body = f"Message Type: FINAL_ANSWER\nTask name: /root\nSender: {alias}\nPayload:\nThe route changes on Sundays."
        item = {"type": "agent_message", "id": "amsg-final", "author": alias, "recipient": "/root",
                "content": [{"type": "input_text", "text": body}],
                "internal_chat_message_metadata_passthrough": {"turn_id": parent.turn,
                    "content_item_metadata": [{"provenance": {"type": "tool", "namespace": "collaboration"}}]}}
        child_turn = {"id":"native-turn", "status":"completed", "items":[
            {"type":"agentMessage", "id":"returned-answer", "phase":"final_answer", "text":"The route changes on Sundays."}]}
        study.roots._observe(SimpleNamespace(message={"method":"turn/completed",
            "params":{"threadId":child, "turn":child_turn}}))
        observe("rawResponseItem/completed", item)
        result = facts(first)
        self.assertEqual([(r["delivery_kind"], r["reader_id"], r["recipient_id"]) for r in result],
                         [("SUMMARY", child, parent.thread)])
        self.assertEqual(material(first), ("delegated_summary_received", first))
        self.assertFalse(research_closeout._reads(study.conn, study.run_id, "run", first, None, set(study.materials)))
        study.roots._observe(SimpleNamespace(message={"method":"turn/started", "params":{
            "threadId":child, "turn":{"id":"second-native-turn", "rootTurnId":parent.turn, "status":"inProgress"}}}))
        study.roots._call({"threadId":child, "turnId":"second-native-turn", "callId":"read-second",
                           "tool":"gx_read_source", "arguments":{"source_ref":second, "segment_id":"p2"}})
        observe("rawResponseItem/completed", item)
        self.assertEqual(facts(first), result)
        self.assertEqual(facts(second), [])
        self.assertEqual(material(second), ("acquired_unread", second))
        study.call(parent, "gx_close_run", {"conclusion": "Sunday service changes.",
            "evidence_refs": [first], "stop_reason": "SCIENTIFIC_COMPLETION", "unresolved": []}, "close")
        study.advance()
        paths = research_report.export(study.conn, study.run_id, work, {})
        self.assertEqual(json.loads(Path(paths["result"]).read_bytes())["goal_status"], "CLOSED")
