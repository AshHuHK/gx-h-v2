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
        self.study = _open_wave25_study(self, confirm_reads=False, extra_spec={"module_policy": {"brief_bytes": 4096}})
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

    def test_acknowledged_overlapping_pages_cover_only_the_same_deciding_source(self):
        from unittest.mock import patch
        from gx_core import contracts
        from gx_core.artifacts import ArtifactService
        from gx_core.p0 import v623_exposure
        s, a = self.study, self.lead
        text = "corrected instrument response " + "1234567890" * 314 + " — use row 8"
        first, other = self.flag("D17", text), self.flag("E18", text)
        root = s.roots._binding(a.thread)
        real_get = ArtifactService.get
        def small(assets, ref, **kwargs):
            return real_get(assets, ref, **{**kwargs, "max_bytes": 470})
        def read(ref, offset, label):
            args = {"ref": ref} if offset is None else {"ref": ref, "offset": offset}
            page = s.call(a, "gx_read_artifact", args, label)
            saved = s.conn.execute("SELECT result_json FROM p0_root_calls WHERE thread_id=? AND call_id=?",
                                   (a.thread,label)).fetchone()[0]
            return page, dict(type="dynamicToolCall", tool="gx_read_artifact", id=label, status="completed",
                              success=True, arguments=args, contentItems=[dict(type="inputText", text=saved)])
        def received(flag):
            return not v62_reports.undelivered_corrections(s.conn,s.run_id,"run",1,[dict(flag,version=flag["event_id"])])
        with patch.object(ArtifactService, "get", small), patch.object(contracts, "response_limits", return_value={**contracts.response_limits(), "max_response_bytes": 2048}):
            pages, offset = [], 0
            while offset is not None:
                page, item = read(first["flag_ref"],offset if pages else None,f"page-{offset}")
                pages.append(item)
                offset = page["metadata"]["next_offset"]
            missing = len(pages)//2
            mid = pages[missing]["arguments"]["offset"]
            _, wrong_source = read(other["flag_ref"],mid,"wrong-source")
            _, overlap = read(first["flag_ref"],mid+36,"overlap")
        self.assertGreater(len(pages), 3)
        for index in reversed(range(len(pages))):
            if index != missing:
                s.roots.delivery._arrived(a.thread,a.turn,pages[index])
        s.roots.delivery._arrived(a.thread,a.turn,wrong_source)
        s.roots.delivery._arrived(a.thread,a.turn,overlap)
        s.roots.delivery._arrived(a.thread,a.turn,dict(pages[missing],success=False))
        v623_exposure.read_completed(s.conn,dict(root,thread_id="another-seat"),a.turn,pages[missing])
        self.assertFalse(received(first))
        self.assertFalse(received(other))
        s.roots.delivery._arrived(a.thread,a.turn,pages[missing])
        self.assertTrue(received(first))
        self.assertFalse(received(other))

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

    def test_oversized_corrections_reach_the_same_turn_without_another_start(self):
        from unittest.mock import patch
        from .test_p0_root_delivery import Peer
        s, a = self.study, self.lead
        ascii_text = "changed " + "x" * 3182
        self.assertEqual(len(ascii_text.encode()), 3190)
        flags = [self.flag("B4", ascii_text), self.flag("C5", "原始读数" * 760)]
        s.call(a, v6_native.DECIDE, {"decision": {"rationale": "Await the instrument corrections.",
            "evidence_refs": [self.ref], "ops": [],
            "reconsider_when": [{"event": "evidence_added", "subject_ref": "run"}]}}, "await")
        _complete_turn(s.roots, a.thread, a.turn)
        s.advance()
        a = s.next_actor("run")
        root = s.roots._binding(a.thread)
        self.assertLessEqual(len(root["brief"].encode()), 4096)
        peer = Peer(s.conn,s.run_id)
        peer.turns = [{"id":a.turn,"status":"inProgress","items":[]}]
        drop_once = [True]
        def wire(method, params):
            if method == "turn/steer" and drop_once:
                drop_once.pop()
                peer.drop = True
                try:
                    return peer._request(method,params)
                finally:
                    peer.drop = False
            if method == "thread/read":
                return {"thread":{"id":a.thread,"status":{"type":"active"}}}
            return peer._request(method,params)
        with patch.object(s.roots,"_claim",return_value=root), patch.object(s.roots,"_materialize",return_value=a.thread), \
                patch.object(s.roots,"_restore_transport_turn",return_value=dict(root,turn_id=a.turn)), \
                patch.object(s.roots,"_request",side_effect=wire):
            with self.assertRaises(EOFError):
                s.roots.dispatch(a.task_id)
            self.assertFalse(v62_reports.delivered_corrections(s.conn,s.run_id,"run",1))
            s.roots.dispatch(a.task_id)
            before = len(peer.sent)
            s.roots.dispatch(a.task_id)
            self.assertEqual(len(peer.sent), before)
        self.assertGreaterEqual(len(peer.sent), 3)
        bodies = {}
        for method, params in peer.sent:
            self.assertEqual((method, params["expectedTurnId"]), ("turn/steer", a.turn))
            message = params["input"][0]["text"]
            self.assertLessEqual(len(message.encode()), 4096)
            header, fragment = message.split("\n", 1)
            info = json.loads(header)
            bodies.setdefault(info["sha256"], []).append((info["offset"],fragment))
        actual = [json.loads("".join(text for _,text in sorted(parts))) for parts in bodies.values()]
        self.assertEqual({(entry["summary"],entry["affected_object"],tuple(entry["source_refs"])) for entry in actual},
                         {(f["summary"],f["affected_object"],(self.ref,)) for f in flags})
        closed = s.call(a, v6_native.DECIDE, {"decision": close_decision([self.ref])}, "informed-close")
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


class PublishedReportInputTests(unittest.TestCase):
    def test_archived_packet_counts_only_the_correction_visible_in_the_report_preview(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from acceptance.v62a.interleavings_fixture import Scenario, draft
        from gx_core.p0 import v62_lead

        for clipped in (True, False):
            with self.subTest(clipped=clipped), tempfile.TemporaryDirectory() as tmp, Scenario(Path(tmp)) as s:
                source = s.materials[0]
                writer = s.bind(s.open("reader", inputs=[source], wake_on=["counterevidence"])["task_id"])
                s.call(writer, "gx_read_artifact", {"ref": source}, "read")
                correction = "The records disagree for the second sample."
                original = v62_lead.deliver

                def historical_wire(db, brief, limit):
                    full, actual = original(db, brief, limit)
                    encoded = json.dumps(actual)
                    if clipped:
                        encoded = encoded.replace(correction, "The records disagree…")
                    packet = json.loads(encoded)
                    packet.pop("substantive_counterevidence", None)
                    historical = dict(full)
                    historical.pop("substantive_counterevidence", None)
                    return historical, packet

                with patch.object(v62_lead, "deliver", historical_wire):
                    report = s.report(writer, source, findings=[
                        {"kind": "counterevidence", "text": correction, "source_refs": [source]}])
                    close = {"op":"close_run", "reason":"Close the inventory.", "claim_refs":[],
                             "unresolved":["The source records disagree."]}
                    with self.assertRaises(StaleRevision):
                        s.call(s.lead, v6_native.DECIDE, {"decision":draft(close)}, "unpublished-close")
                    lead = s.next_actor("run")
                actual, _ = v6_native.acknowledged_brief(s.conn, s.roots._binding(lead.thread), lead.turn)
                self.assertNotIn("substantive_counterevidence", actual)
                self.assertEqual(correction in json.dumps(actual), not clipped)
                args = {"decision":draft(close, evidence=[report["report_ref"]])}
                if clipped:
                    with self.assertRaises(StaleRevision) as denied:
                        s.call(lead,v6_native.DECIDE,args,"clipped-close")
                    self.assertEqual(denied.exception.details["reason"], "unseen_counterevidence")
                    s.call(lead, v6_native.DECIDE, {"decision": draft()}, "wait-for-full-report")
                    _complete_turn(s.roots, lead.thread, lead.turn)
                    s.advance()
                    later = s.next_actor("run")
                    wire, _ = v6_native.acknowledged_brief(s.conn, s.roots._binding(later.thread), later.turn)
                    self.assertIn(correction, [r["summary"] for r in wire["substantive_counterevidence"]])
                    self.assertEqual(s.call(later, v6_native.DECIDE, args, "complete-close")["outcome"], "adopted")
                else:
                    self.assertEqual(s.call(lead,v6_native.DECIDE,args,"informed-close")["outcome"],"adopted")
