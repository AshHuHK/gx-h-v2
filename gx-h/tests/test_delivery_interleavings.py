"""Bounded native callback traces against a separate recipient/paragraph reference model."""
import json
from pathlib import Path
from types import SimpleNamespace

from hypothesis import settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from gx_core.p0 import evidence_delivery, research_report, v62_sources
from tests import test_evidence_delivery as fixture


class NativeEvidenceHistory(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        self.case = fixture.EvidenceDelivery()
        self.study, self.child, self.paragraphs, self.directory = self.case.open_study()
        self.ref, = self.study.materials
        self.lead = self.study.lead
        self.seen = set()
        self.forwarded = set()
        self.summaries = []
        self.operation = 0

    def key(self):
        self.operation += 1
        return f"native-operation-{self.operation}"

    @rule(source=st.booleans(), paragraph=st.integers(0, 2))
    def assistant_reads(self, source, paragraph):
        args = {"source_ref": self.ref, "segment_id": f"p{paragraph + 1}"} if source else {"ref": self.ref}
        self.study.roots._call({"threadId": self.child, "turnId": "native-turn", "callId": self.key(),
                                "tool": "gx_read_source" if source else "gx_read_artifact", "arguments": args})
        self.seen.update([paragraph] if source else range(len(self.paragraphs)))

    @rule(quote=st.booleans(), paragraph=st.integers(0, 2), wait_response=st.booleans())
    def assistant_returns(self, quote, paragraph, wait_response):
        content = self.paragraphs[paragraph] if quote else "My reading suggests a review of the route."
        text = self.ref + "\n" + content
        self.summaries.append(text)
        if quote and paragraph in self.seen:
            self.forwarded.add(paragraph)
        if wait_response:
            method = "item/completed"
            item = {"type": "collabAgentToolCall", "tool": "wait", "status": "completed", "id": self.key(),
                    "senderThreadId": self.lead.thread, "receiverThreadIds": [self.child],
                    "agentsStates": {self.child: {"status": "completed", "message": text}}}
        else:
            method = "rawResponseItem/completed"
            item = {"type": "agent_message", "author": self.child, "recipient": self.lead.thread, "id": self.key(),
                    "content": [{"type": "input_text", "text": text}]}
        self.study.roots._observe(SimpleNamespace(message={"method": method,
            "params": {"threadId": self.lead.thread, "turnId": self.lead.turn, "item": item}}))

    @invariant()
    def actual_delivery_matches_the_model(self):
        conn = self.study.conn
        cursor = v62_sources.head_seq(conn)
        receipts = evidence_delivery.recipient_receipts(conn, self.study.run_id, cursor, "LEAD", self.ref)
        assert [r["text"] for r in receipts if r["delivery_kind"] == "SUMMARY"] == self.summaries
        raw = evidence_delivery.source_passages(conn, receipts)
        assert {r["quote"] for r in raw} == {self.paragraphs[i] for i in self.forwarded}
        assert all(r["reader_seat"] == "ASSISTANT" and r["recipient_seat"] == "LEAD" for r in receipts)

    def teardown(self):
        try:
            self.study.call(self.lead, "gx_close_run", {"conclusion": "The service may change.",
                            "evidence_refs": [self.ref], "stop_reason": "SCIENTIFIC_COMPLETION",
                            "unresolved": []}, "close")
            self.study.advance()
            paths = research_report.export(self.study.conn, self.study.run_id, self.directory, {})
            result = json.loads(Path(paths["result"]).read_bytes())
            assert result["goal_status"] == "CLOSED"
            displayed = result["report_view"]["references"]
            assert {r["quote"] for r in displayed if r["delivery_kind"] == "RAW_SPAN"} == {
                self.paragraphs[i] for i in self.forwarded}
            assert all(self.paragraphs[i] in Path(paths["report"]).read_text() for i in self.forwarded)
        finally:
            self.case.doCleanups()


TestNativeEvidenceHistory = NativeEvidenceHistory.TestCase
TestNativeEvidenceHistory.settings = settings(max_examples=8, stateful_step_count=6, derandomize=True,
                                            database=None, deadline=None)
