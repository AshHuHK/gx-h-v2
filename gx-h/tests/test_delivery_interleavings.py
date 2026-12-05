"""Native production reads and message transport against the independent event/recipient oracle."""
import json
from pathlib import Path

from hypothesis import settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule

from gx_core.p0 import evidence_delivery, research_closeout, research_report, v621_policy, v62_sources
from .evidence_reference_model import EvidenceHistory
from . import test_evidence_delivery as fixture
from .test_production_agent_delivery import child_read, notify


class NativeEvidenceHistory(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        self.case = fixture.EvidenceDelivery()
        self.study, self.child, self.paragraphs, self.directory = self.case.open_study(duplicate=True)
        self.refs = self.study.materials
        self.oracle = EvidenceHistory()
        self.messages = []
        self.step = 0
        for ref in self.refs:
            # These named PI paragraphs must have an index for byte-to-segment comparison.
            v62_sources._source(self.study.conn, self.study.run_id, ref)
            self.oracle.add(self.cursor(), "publish", ref, [], ref, True)

    def cursor(self):
        return v62_sources.head_seq(self.study.conn)

    def key(self):
        self.step += 1
        return f"native-operation-{self.step}"

    def received(self, ref, recipient):
        return self.oracle.at(self.cursor(), ref, recipient)[3]

    @rule(index=st.integers(0, 1), paragraph=st.integers(0, 2), page=st.booleans())
    def assistant_reads(self, index, paragraph, page):
        ref = self.refs[index]
        child_read(self.study, self.child, ref, paragraph, page=page, call=self.key())
        for i in range(3) if page else [paragraph]:
            self.oracle.add(self.cursor(), "receive", ref, self.child, "RAW_SPAN", self.paragraphs[i])

    @rule(index=st.integers(0,1), paragraph=st.integers(0,2),
          attribution=st.sampled_from(("single_label", "plain", "joint_mention")),
          quote=st.booleans(), wait=st.booleans())
    def assistant_returns(self, index, paragraph, attribution, quote, wait):
        ref = self.refs[index]
        words = self.paragraphs[paragraph] if quote else "I recommend reviewing the route."
        read = {r for r in self.refs if self.received(r, self.child)}
        if attribution == "single_label":
            text, candidates = ref + "\n" + words, read & {ref}
        elif attribution == "joint_mention":
            text, candidates = f"Re {self.refs[0]} and {self.refs[1]}: {words}", read
        else:
            text, candidates = words, read
        key = self.key()
        eligible = {r for r in candidates if ("RAW_SPAN", words) in self.received(r, self.child)}
        summarized = candidates.copy() if len(candidates) == 1 and attribution != "joint_mention" else set()
        notify(self.study, self.child, key, text, wait=wait)
        if len(eligible) == 1:
            (target,) = eligible
            summarized.add(target)
            self.oracle.add(self.cursor(),"receive",target,"LEAD","RAW_SPAN",words)
        for target in summarized:
            self.oracle.add(self.cursor(),"receive",target,"LEAD","SUMMARY",text)
        self.messages.append((key,text,wait))

    @precondition(lambda self: self.messages)
    @rule(oldest=st.booleans())
    def replay(self, oldest):
        key,text,wait = self.messages[0 if oldest else -1]
        def keys():
            return list(self.study.conn.execute("SELECT event_id,subject_id FROM events WHERE kind=? ORDER BY event_id",
                                                (evidence_delivery.EVENT,)))
        before = keys()
        notify(self.study,self.child,key,text,wait=wait)
        assert before == keys()

    @invariant()
    def closeout_and_evidence_query_match_the_recipient_model(self):
        s = self.study
        for ref in self.refs:
            _, expected, _, receipts = self.oracle.at(self.cursor(),ref,"LEAD")
            with v62_sources.evidence_read(s.conn):
                query = v62_sources.EvidenceQuery(s.conn,s.run_id,self.cursor(),v621_policy.pinned(s.conn,s.run_id),"LEAD")
                assert query.assess(ref,"ENDORSE_QUALITATIVE").status == expected
            rows = evidence_delivery.recipient_receipts(s.conn,s.run_id,self.cursor(),"LEAD",ref)
            actual = {(r["delivery_kind"],r["text"]) for r in rows if r["delivery_kind"]=="SUMMARY"}
            actual.update(("RAW_SPAN",r["quote"]) for r in evidence_delivery.source_passages(s.conn,rows))
            assert actual == receipts
            assert all(r["reader_seat"]=="ASSISTANT" and r["recipient_seat"]=="LEAD" for r in rows)
            assert research_closeout._reads(s.conn,s.run_id,"run",ref,None,set(self.refs)) == any(
                kind=="RAW_SPAN" for kind,_ in receipts)
            task = {"run_id": s.run_id, "scope": "run"}
            state = research_closeout._state(s.conn, task, {"ref": ref}, self.refs)
            assert state == (None if receipts else ("acquired_unread", ref))
            for i, text in enumerate(self.paragraphs, 1):
                state = research_closeout._state(s.conn, task, {"ref": ref, "segment_id": f"p{i}"}, self.refs)
                assert state == (None if ("RAW_SPAN", text) in receipts else ("acquired_unread", ref))

    def teardown(self):
        s = self.study
        try:
            s.call(s.lead,"gx_close_run",{"conclusion":"The service may change.","evidence_refs":self.refs,
                   "stop_reason":"SCIENTIFIC_COMPLETION","unresolved":[]},"close")
            s.advance()
            paths = research_report.export(s.conn,s.run_id,self.directory,{})
            result = json.loads(Path(paths["result"]).read_bytes())
            assert result["goal_status"] == "CLOSED"
            expected = {(ref,words) for ref in self.refs for kind,words in self.received(ref,"LEAD") if kind=="RAW_SPAN"}
            shown = {(row["source_ref"],row["quote"]) for row in result["report_view"]["references"]
                     if row["delivery_kind"]=="RAW_SPAN"}
            assert shown == expected
            report = Path(paths["report"]).read_text()
            assert all(words in report for _,words in expected)
        finally:
            self.case.doCleanups()


TestNativeEvidenceHistory = NativeEvidenceHistory.TestCase
TestNativeEvidenceHistory.settings = settings(max_examples=8, stateful_step_count=6, derandomize=True,
                                            database=None, deadline=None)
