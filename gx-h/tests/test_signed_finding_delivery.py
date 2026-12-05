"""Signed finding delivery through the receiving turn ACK and confirmed report read."""
import tempfile
import unittest
from pathlib import Path

from acceptance.v62a.interleavings_fixture import draft
from gx_core.p0 import evidence_delivery, v6_native, v62_sources
from gx_core.persistence import store
from tests.test_track22_batch2 import _set_run_mode_a
from tests.test_wave2_brain_autonomy import _open_wave25_study


class SignedFindingDelivery(unittest.TestCase):
    def test_cross_pool_ack_then_report_read(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        paths = [directory / (name + ".txt") for name in ("cited", "attachment", "unread")]
        for path in paths:
            path.write_text("An independent notice about " + path.stem + ".\n", encoding="utf-8")
        study = _open_wave25_study(self, input_files=[{"role": "source", "path": str(p)} for p in paths])
        conn, run = study.conn, study.run_id
        _set_run_mode_a(conn, run, study.state)
        cited, attachment, unread = study.materials
        module = study.call(study.lead, "gx_open_module", {
            "question": "Check the notices and report the result.",
            "expected_output": "A finding with its sources.", "input_refs": study.materials,
            "seat_category": "compute_design"}, "cross-pool")
        worker = study.next_actor(module["scope"])
        for ref in (cited, attachment):
            study.call(worker, "gx_read_source", {"source_ref":ref, "segment_id":"p1"}, "inspect-" + ref)
        study.roots._call(dict(threadId=worker.thread, turnId=worker.turn, callId="unconfirmed",
                               tool="gx_read_artifact", arguments={"ref":unread}))
        study.call(study.lead, v6_native.DECIDE, {"decision":draft(
            watches=[{"event":"goal_changed","subject_ref":"run"}])}, "wait")
        report = study.report(worker, cited, findings=[{
            "text":"The notices describe a local change.", "source_refs":[cited, unread]}],
            artifact_refs=[cited, attachment, unread])
        report_ref = report["report_ref"]

        def receipts(ref):
            return evidence_delivery.receipt_metadata(conn, run, v62_sources.head_seq(conn), "LEAD", ref)
        def assert_received():
            only, = receipts(cited)
            self.assertEqual((only["delivery_kind"], only["reader_id"], only["recipient_id"], only["via"]),
                             ("SUMMARY", worker.thread, lead.thread, report_ref))
            self.assertFalse(receipts(attachment))
            self.assertFalse(receipts(unread))
            self.assertFalse(evidence_delivery.original_inspected(conn, run, v62_sources.head_seq(conn), "LEAD", cited))

        self.assertFalse(receipts(cited))  # Signed and published, recipient transport has not acknowledged it.
        lead = study.next_actor("run")
        self.assertNotEqual(study.roots._binding(worker.thread)["pool_id"], study.roots._binding(lead.thread)["pool_id"])
        assert_received()
        first = receipts(cited)
        with store.transaction(conn):
            event, = conn.execute("SELECT event_id FROM p0_root_deliveries WHERE thread_id=? AND turn_id=?",
                                  (lead.thread, lead.turn)).fetchone()
            study.roots.delivery._ack(event, lead.turn)
        study.call(lead, "gx_read_artifact", {"ref":report_ref}, "open-report")
        assert_received()
        self.assertEqual(receipts(cited), first)

