"""A recommendation schedules the existing read-only verifier; the deciding Lead can close immediately."""
import json
import unittest

from gx_core.p0 import evidence_audit_closeout, seat_routing, v62_modules, v62_reports
from .test_track22_batch2 import _set_run_mode_a
from .test_wave2_brain_autonomy import _open_adhoc_module, _open_wave25_study


class AsyncVerifierDelivery(unittest.TestCase):
    def draft(self):
        study = _open_wave25_study(self, extra_spec={
            "feature_flags": {"enable_evidence_table_and_async_audit": True}})
        _set_run_mode_a(study.conn, study.run_id, study.state)
        ref = study.materials[1]
        opened = _open_adhoc_module(study, "draft-author", inputs=[ref])
        worker = study.next_actor(opened["scope"])
        study.call(study.lead, "gx_decide_revision", {"decision": {"rationale": "Collect the commissioned review.",
                   "ops": [], "reconsider_when": [{"event": "evidence_added", "subject_ref": opened["module_instance_id"]}]}}, "wait-for-author")
        draft = "I recommend reviewing the archived table against the original note."
        study.call(worker, "gx_read_artifact", {"ref": ref}, "author-read")
        study.report(worker, ref, text=draft)
        row = study.conn.execute("SELECT status, audit_module_id FROM p0_async_closeout_audits "
                                 "WHERE run_id=?", (study.run_id,)).fetchone()
        self.assertEqual(row["status"], "QUEUED")
        # The ordinary scheduler (including after a restart) claims the durable draft.
        v62_modules.advance(study.conn, study.run_id)
        mid, = study.conn.execute("SELECT audit_module_id FROM p0_async_closeout_audits "
                                  "WHERE run_id=?", (study.run_id,)).fetchone()
        self.assertIsNotNone(mid)
        self.assertFalse(evidence_audit_closeout.dispatch_queued_audit(study.conn, study.run_id))
        return study, ref, "module:" + mid, draft

    def test_verifier_scheduled_once_and_its_sourced_reply_reaches_lead(self):
        study, ref, scope, draft = self.draft()
        seat = seat_routing.load_scope_seat(study.conn, study.run_id, scope)
        self.assertEqual((seat["pool_id"], seat["seat_category"]), ("oauth", "evidence_audit"))
        verifier = study.next_actor(scope)
        self.assertIn(draft, json.dumps(study.brief(verifier)))
        finding = "The archived record contains a sequence and supplies no calibration units."
        study.call(verifier, "gx_read_artifact", {"ref": ref}, "verifier-read")
        received = study.report(verifier, ref, key="review", text=finding)
        self.assertTrue(received["wake_event_id"])
        state = study.conn.execute("SELECT status FROM p0_async_closeout_audits WHERE run_id=?",
                                   (study.run_id,)).fetchone()[0]
        self.assertEqual(state, "COMPLETED")
        views = v62_reports.report_views(study.conn, study.run_id, lead_refs=[ref])
        self.assertIn(received["report_ref"], json.dumps(views))
        self.assertIn(finding, json.dumps(views))
        self.assertEqual(study.conn.execute("SELECT count(*) FROM v62_modules WHERE run_id=? AND "
                         "json_extract(grant_json,'$.closeout_audit.audit_id') IS NOT NULL", (study.run_id,)
                         ).fetchone()[0], 1)

    def test_lead_can_close_with_verifier_still_pending(self):
        study, ref, scope, draft = self.draft()
        reports = [r[0] for r in study.conn.execute("SELECT report_ref FROM v62_module_reports WHERE run_id=?",
                                                     (study.run_id,))]
        receipt = study.call(study.next_actor("run"), "gx_close_run", dict(conclusion="The supplied recommendation is tentative.",
                             evidence_refs=[ref, *reports], unresolved=["Independent review pending."],
                             stop_reason="SCIENTIFIC_COMPLETION"), "close")
        self.assertEqual(receipt["closeout_audit"]["wait_ms"], 0)
        study.advance()
        self.assertEqual(study.conn.execute("SELECT status FROM v6_goals WHERE run_id=?",
                          (study.run_id,)).fetchone()[0], "CLOSED")
