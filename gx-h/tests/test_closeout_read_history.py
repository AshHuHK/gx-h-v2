"""Compare actual core-material receipts after each reading tool call with the independent oracle."""
import json
import unittest

from hypothesis import settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from gx_core.p0 import research_closeout, research_report, v62_sources
from tests.evidence_reference_model import EvidenceHistory
from tests import test_closeout_custody as fixture


class CoreMaterialHistory(RuleBasedStateMachine):
    def __init__(self):
        super().__init__()
        self.case = fixture.CloseoutCustody()
        self.study = self.case.study()
        self.history = EvidenceHistory()
        self.boundaries = (0, len(b"First paragraph."), len(b"First paragraph.\n\n"),
                           len(b"First paragraph.\n\nFinal paragraph."), len(b"First paragraph.\n\nFinal paragraph.\n"))
        self.start = self.cursor()
        for ref in self.study.materials:
            self.history.add(self.start, "publish", ref, (), ref, True)
        self.n = 0

    def cursor(self):
        return v62_sources.head_seq(self.study.conn)

    @rule(index=st.integers(0, 1), segment=st.integers(0, 1), native_source=st.booleans())
    def read(self, index, segment, native_source):
        ref = self.study.materials[index]
        self.n += 1
        tool = "gx_read_source" if native_source else "gx_read_artifact"
        args = {"source_ref": ref, "segment_id": "p"+str(segment+1)} if native_source else {"ref": ref}
        self.study.call(self.study.lead, tool, args, "read-"+str(self.n))
        begin, end = self.boundaries[2*segment:2*segment+2] if native_source else (0, self.boundaries[-1])
        self.history.add(self.cursor(), "receive", ref, "LEAD", "RAW_SPAN", begin, end)

    @invariant()
    def core_checks_follow_the_same_recipient_ranges_at_the_same_cursor(self):
        for ref in self.study.materials:
            for cursor in (self.start, self.cursor()):
                _, _, _, receipts = self.history.at(cursor, ref, "LEAD")
                for ix in (0, 1):
                    start, end = self.boundaries[ix*2:ix*2+2]
                    expected = any(l <= start and r >= end for _, l, r in receipts)
                    actual = research_closeout._reads(self.study.conn, self.study.run_id, "run", ref,
                                "p"+str(ix+1), self.study.materials, as_of_seq=cursor)
                    assert actual == expected

    def teardown(self):
        try:
            self.study.call(self.study.lead, "gx_close_run", {"conclusion":"Inventory recorded.",
                "evidence_refs":list(self.study.materials),"unresolved":[],"stop_reason":"SCIENTIFIC_COMPLETION"}, "close")
            self.study.advance()
            out = research_report.export(self.study.conn, self.study.run_id, self.study.state, {})
            with open(out["result"], encoding="utf-8") as result:
                assert json.load(result)["goal_status"] == "CLOSED"
        finally:
            self.case.doCleanups()


TestCoreMaterialHistory = CoreMaterialHistory.TestCase
TestCoreMaterialHistory.settings = settings(max_examples=6, stateful_step_count=5, deadline=None,
                                           database=None, derandomize=True)
