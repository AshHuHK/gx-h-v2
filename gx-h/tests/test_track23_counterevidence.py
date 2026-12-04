import json
import unittest

from acceptance.v622.test_close import close_decision
from gx_core.errors import StaleRevision
from gx_core.p0 import v6_native, v62_reports
from gx_core.persistence import store
from .test_track22_batch1 import _complete_turn
from .test_wave2_brain_autonomy import _open_wave25_study


class DecidingInputTests(unittest.TestCase):
    def setUp(self):
        self.study = _open_wave25_study(self, extra_spec={"module_policy": {"brief_bytes": 4096}})
        s = self.study
        self.lead = s.lead
        self.ref = s.materials[0]
        with store.transaction(s.conn):
            s.conn.execute("INSERT INTO p0_native_child_meters(child_id,run_id,root_id,parent_id,owner_turn,"
                           "metadata_verified) VALUES('reader',?,?,?,?,1)",
                           (s.run_id, self.lead.thread, self.lead.thread, self.lead.turn))
        s.roots._child_turns["reader"] = "reader-turn"
        s.roots.active_turns[self.lead.thread] = self.lead.turn

    def flag(self, obj, text="Corrected lookup value is 21"):
        return self.study.roots._call(dict(threadId="reader", turnId="reader-turn", callId="flag-"+obj,
            tool="gx_flag_counterevidence", arguments=dict(summary=text, source_refs=[self.ref], affected_object=obj)))

    def test_independent_cells_survive_same_source_and_wording(self):
        receipts = [self.flag(obj) for obj in ("D17", "E18")]
        view = v62_reports.substantive_counterevidence(self.study.conn, self.study.run_id)
        self.assertEqual({(r["affected_object"], r["version"], r["fingerprint"]) for r in view},
                         {(r["affected_object"], r["event_id"], r["fingerprint"]) for r in receipts})

    def test_journaled_read_with_lost_reply_requires_delivery_before_close(self):
        s, a = self.study, self.lead
        flag = self.flag("E18")
        args = {"ref": flag["flag_ref"]}
        read = s.call(a, "gx_read_artifact", args, "read-flag")
        self.assertEqual(read["summary"], flag["summary"])
        with self.assertRaises(StaleRevision) as stale:
            s.call(a, v6_native.DECIDE, {"decision": close_decision([self.ref])}, "lost-reply-close")
        self.assertEqual(stale.exception.details["reason"], "unseen_counterevidence")
        s.call(a, v6_native.DECIDE, {"decision": {"rationale": "Wait for the corrected reading.",
            "evidence_refs": [self.ref], "ops": [],
            "reconsider_when": [{"event": "evidence_added", "subject_ref": "run"}]}}, "wait")
        _complete_turn(s.roots, a.thread, a.turn)
        s.advance()
        next_actor = s.next_actor("run")
        packet, _ = v6_native.acknowledged_brief(s.conn, s.roots._binding(next_actor.thread), next_actor.turn)
        self.assertIn((flag["summary"], "E18", flag["event_id"]), [
            (r["summary"], r["affected_object"], r["version"]) for r in packet["substantive_counterevidence"]])
        closed = s.call(next_actor, v6_native.DECIDE, {"decision": close_decision([self.ref])}, "free-close")
        self.assertEqual(closed["task_status"], "ACCEPTED")

    def test_exact_official_read_unblocks_deciding_seat(self):
        s, a = self.study, self.lead
        flag = self.flag("D17")
        args = {"ref": flag["flag_ref"]}
        s.call(a, "gx_read_artifact", args, "read-echo")
        result = s.conn.execute("SELECT result_json FROM p0_root_calls WHERE thread_id=? AND call_id='read-echo'",
                                (a.thread,)).fetchone()[0]
        item = dict(type="dynamicToolCall", tool="gx_read_artifact", id="read-echo", status="completed",
                    success=True, arguments=args, contentItems=[dict(type="inputText", text="clipped")])
        s.roots.delivery._arrived(a.thread, a.turn, item)
        with self.assertRaises(StaleRevision):
            s.call(a, v6_native.DECIDE, {"decision": close_decision([self.ref])}, "clipped-close")
        item["contentItems"][0]["text"] = result
        s.roots.delivery._arrived(a.thread, a.turn, item)
        closed = s.call(a, v6_native.DECIDE, {"decision": close_decision([self.ref])}, "received-close")
        self.assertEqual(closed["task_status"], "ACCEPTED")

    def test_fourth_clipped_correction_is_automatically_delivered_in_full(self):
        s, a = self.study, self.lead
        flag_rows = [self.flag(obj, "Original calibration annotation: " + "complete observation " * 42 +
                               "corrected reading is 21.") for obj in ("A1", "B2", "D17", "E18")]
        expected = {(r["summary"],r["affected_object"],r["event_id"]) for r in flag_rows}
        seen = set()
        for i in range(1 + len(flag_rows)):
            s.call(a, v6_native.DECIDE, {"decision": {"rationale": "Wait for calibration.",
                "evidence_refs": [self.ref], "ops": [],
                "reconsider_when": [{"event": "evidence_added", "subject_ref": "run"}]}}, f"wait-{i}")
            _complete_turn(s.roots, a.thread, a.turn)
            s.advance()
            a = s.next_actor("run")
            packet, _ = v6_native.acknowledged_brief(s.conn, s.roots._binding(a.thread), a.turn)
            self.assertLessEqual(len(s.roots._binding(a.thread)["brief"].encode()), 4096)
            current = {(r["summary"],r.get("affected_object"),r.get("version"))
                       for r in packet.get("substantive_counterevidence", [])}
            self.assertTrue(expected.issuperset(current))
            seen.update(current)
            if seen == expected:
                self.assertGreater(i, 0)
                break
            with self.assertRaises(StaleRevision) as blocked:
                s.call(a,v6_native.DECIDE,{"decision":close_decision([self.ref])},f"undelivered-{i}")
            self.assertEqual(blocked.exception.details["reason"],"unseen_counterevidence")
        self.assertEqual(seen, expected)
        result = s.call(a,v6_native.DECIDE,{"decision":close_decision([self.ref])},"all-seen-close")
        self.assertEqual(result["task_status"],"ACCEPTED")

    def test_reconnect_must_ack_exact_recovered_result_for_same_thread(self):
        import hashlib
        from gx_core.domain import ids
        from gx_core.p0 import v623_exposure
        s, a = self.study, self.lead
        flag = self.flag("E18")
        read = s.call(a, "gx_read_artifact", {"ref":flag["flag_ref"]}, "lost-read")
        row = dict(run_id=s.run_id, thread_id=a.thread, turn_id=a.turn, state="sending", method="turn/steer")
        text = "GX recovered this task on its original thread.\n" + ids.canonical_json([{"call_id":"lost-read","result":read}])
        row["text_sha256"] = hashlib.sha256(text.encode()).hexdigest()
        root = s.roots._binding(a.thread)
        for invalid in (dict(row), dict(row,state="acknowledged",thread_id="other")):
            v623_exposure.recovered_reads(s.conn,root,invalid,a.turn,["lost-read"],text)
            self.assertFalse(v62_reports.delivered_corrections(s.conn,s.run_id,"run",1))
        row["state"] = "acknowledged"
        v623_exposure.recovered_reads(s.conn,root,row,a.turn,["lost-read"],text)
        reply = s.call(a,v6_native.DECIDE,{"decision":close_decision([self.ref])},"received-recovery")
        self.assertEqual(reply["task_status"],"ACCEPTED")
