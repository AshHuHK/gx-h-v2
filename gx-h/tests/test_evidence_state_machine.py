"""Random fact histories through GX's SQLite store, checked against independent graph semantics.

The raw facts use the production event schema. Dispatch, receipt creation, native returns,
successor admission, measurement settlement and close/export have paired integration tests.
"""
from pathlib import Path
import hashlib
import os
import tempfile
import unittest
from unittest.mock import patch

from hypothesis import settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule

from gx_core.artifacts.tabular import TableFormat, table_view
from gx_core.domain import ids
from gx_core.p0 import evidence_delivery, v621_policy, v62_sources
from gx_core.persistence import store
from tests.evidence_reference_model import EvidenceHistory
from tests.test_phase1_commit1c import _open_temp_db, _seed_run


class EvidenceMachine(RuleBasedStateMachine):
    scope = "gxr_state_parent"
    child = "gxr_state_child"
    text = "The bridge is closed.\n\nAccès sur demande."
    choices = st.integers(min_value=0, max_value=63)

    def __init__(self):
        super().__init__()
        self.temp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ)
        self.env.start()
        self.conn, self.assets = _open_temp_db(Path(self.temp.name))
        for scope in (self.scope, self.child):
            _seed_run(self.conn, scope)
        self.refs, self.closes, self.sources, self.scopes = [], [], {}, {}
        self.oracle = EvidenceHistory()

    def seq(self):
        return v62_sources.head_seq(self.conn)

    def publish(self, parents=(), *, scope=None, complete=True, requested=None, corrected=False):
        scope = scope or self.scope
        ref = requested or ids.new_id("artifact")
        activity = None if parents else "activity-" + ref
        fact = ({"kind": "DERIVED_SAME_SOURCE", "parents": list(parents)} if parents else
                {"kind": "DERIVED_NEW_EVALUATION" if corrected else "PRIMARY_ACQUIRED",
                 "activity_id": activity, "history_complete": complete})
        with patch.object(ids, "new_id", return_value=ref):
            out = self.assets.publish_bytes(namespace=scope, run_id=scope, rel_path=ref + ".txt", kind="attachment",
                    data=self.text, media_type="text/plain", evidence_origin=fact)
        raw = self.text.encode()
        self.sources[ref] = v62_sources.persist_index(self.conn, scope, ref, out.sha256, ref, "text", len(raw), {},
                                                      v62_sources.document_index(raw, "text"))
        self.scopes[ref] = scope
        self.refs.append(ref)
        self.oracle.add(self.seq(), "publish", ref, parents, activity, complete)
        return ref

    @initialize()
    def first_root(self):
        self.publish()

    @rule(complete=st.booleans())
    def acquire(self, complete):
        self.publish(complete=complete)

    @rule(i=choices, operation=st.sampled_from(("indent", "note", "recompute", "followup", "rebind")))
    def derive(self, i, operation):
        ref = self.refs[i % len(self.refs)]
        self.publish(() if operation == "rebind" else (ref,), corrected=operation == "rebind",
                     scope=self.child if operation == "followup" else self.scopes[ref])

    @rule(anchor=st.booleans(), i=choices)
    def cycle(self, anchor, i):
        left, right = ids.new_id("artifact"), ids.new_id("artifact")
        parents = (right, self.refs[i % len(self.refs)]) if anchor else (right,)
        self.publish(parents, requested=left)
        self.publish((left,), requested=right)

    @rule(i=choices)
    def withdraw(self, i):
        ref = self.refs[i % len(self.refs)]
        store.append_event(self.conn, run_id=self.scopes[ref], kind="source.transition", actor="observer",
                           subject_kind="source", subject_id=self.sources[ref], new_state="RETRACTED", payload={})
        self.oracle.add(self.seq(), "withdraw", ref)

    @rule(i=choices, channel=st.sampled_from(("gx_read_source", "gx_read_artifact")),
          relay=st.sampled_from(("none", "summary", "raw")), paragraph=st.integers(0, 1))
    def assistant_reads(self, i, channel, relay, paragraph):
        ref = self.refs[i % len(self.refs)]
        raw = self.text.encode()
        parts = raw.split(b"\n\n")
        start = 0 if paragraph == 0 else len(parts[0]) + 2
        end = start + len(parts[paragraph])
        sha = hashlib.sha256(raw).hexdigest()
        locator = dict(unit="bytes", start=start, end=end, text_sha256=hashlib.sha256(parts[paragraph]).hexdigest())
        def receive(recipient, kind):
            fact = dict(scope_id=self.scopes[ref], artifact_ref=ref, sha256=sha, reader_seat="ASSISTANT",
                        reader_id="child", recipient_id=recipient, recipient_seat=recipient, via=channel,
                        parser_version=evidence_delivery.BYTE_VIEW, delivery_kind=kind,
                        range_spec=locator if kind == "RAW_SPAN" else {"unit": "document"})
            if kind == "SUMMARY":
                fact["text"] = "Assistant's interpretation."
            store.append_event(self.conn, run_id=self.scopes[ref], kind=evidence_delivery.EVENT, actor=recipient,
                               subject_kind=evidence_delivery.SUBJECT, subject_id=ref, payload=fact)
            self.oracle.add(self.seq(), "receive", ref, recipient, kind,
                            start if kind == "RAW_SPAN" else None, end if kind == "RAW_SPAN" else None)
        receive("ASSISTANT", "RAW_SPAN")
        if relay != "none":
            receive("LEAD", "SUMMARY" if relay == "summary" else "RAW_SPAN")

    @rule()
    def close(self):
        for scope in (self.scope, self.child):
            revoked = [values[0] for _, kind, values in self.oracle.events
                       if kind == "withdraw" and self.scopes[values[0]] == scope]
            store.append_event(self.conn, run_id=scope, kind="v6.run.closed", actor="lead",
                               subject_kind="run", subject_id=scope, payload={"retracted_source_refs": revoked})
        self.closes.append(self.seq())

    @rule(bom=st.booleans(), declared=st.sampled_from(("", "UTF-8", "utf8", "latin-1", "iso-8859-1")),
          header=st.sampled_from(("present", "absent", "unknown")))
    def interpret_csv(self, bom, declared, header):
        encoding = declared or "utf-8"
        text = ('name,n\r\n' if header == "present" else '') + '"café\nboîte",10\r\ncafè,20\r\n'
        raw = text.encode(encoding)
        if bom and encoding.lower() in ("utf8", "utf-8"):
            raw = b"\xef\xbb\xbf" + raw
        media = "text/csv" + ("; charset=" + declared if declared else "")
        fmt = TableFormat.for_artifact(media + ("; header=" + header if header != "unknown" else ""), "x.csv")
        view = table_view(raw, fmt)
        assert len(view.rows) == (3 if header == "present" else 2)
        assert view.rows[-2][0] == "café\nboîte"
        assert view.observation_count == (None if header == "unknown" else 2)

    @invariant()
    def agrees_at_live_and_frozen_cursors(self):
        for seq in {self.seq(), *self.closes}:
            for ref in self.refs:
                scope = self.scopes[ref]
                for seat in ("LEAD", "ASSISTANT"):
                    status, endorse, activities, deliveries = self.oracle.at(seq, ref, seat)
                    query = v62_sources.EvidenceQuery(self.conn, scope, seq, v621_policy.pinned(self.conn, scope), seat)
                    decision = query.assess(ref, "ENDORSE_QUALITATIVE")
                    assert (decision.provenance_basis["source_status"], decision.status) == (status, endorse)
                    basis = decision.provenance_basis["lineage"]
                    assert {r["activity_id"] for r in basis if r.get("kind") in
                            ("PRIMARY_ACQUIRED", "DERIVED_NEW_EVALUATION")} == activities
                    if basis:
                        assert query.assess(ref, "READ_OR_DIAGNOSE").status == "ELIGIBLE"
                    if status == "ELIGIBLE":
                        receipts = decision.provenance_basis.get("receipts", ())
                        assert {(r["delivery_kind"], r["range_spec"].get("start"), r["range_spec"].get("end"))
                                for r in receipts} == deliveries
                        wrong = v62_sources.EvidenceQuery(self.conn, scope, seq, "unrelated-rule-version", seat)
                        assert wrong.assess(ref, "ENDORSE_QUALITATIVE").status == "UNKNOWN"

    def teardown(self):
        self.conn.close()
        self.env.stop()
        self.temp.cleanup()


TestEvidenceHistory = EvidenceMachine.TestCase
TestEvidenceHistory.settings = settings(max_examples=40, stateful_step_count=18, derandomize=True,
                                       database=None, deadline=None)



class GraphControls(unittest.TestCase):
    def test_cycle_with_a_root_and_cycle_without_a_root(self):
        model = EvidenceMachine()
        self.addCleanup(model.teardown)
        model.first_root()
        model.cycle(False, 0)
        model.cycle(True, 0)
        model.agrees_at_live_and_frozen_cursors()
        statuses = [v62_sources.EvidenceQuery.current(model.conn, model.scope, "LEAD").source(ref).status
                    for ref in model.refs]
        self.assertEqual(statuses, ["ELIGIBLE", "UNKNOWN", "UNKNOWN", "ELIGIBLE", "ELIGIBLE"])
        model.close()
        model.withdraw(0)
        model.agrees_at_live_and_frozen_cursors()
