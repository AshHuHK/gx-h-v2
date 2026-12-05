"""Consumer-level checks for native terminal items, turn-scoped reading and Web inbox recovery."""
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gx_core import project_messages
from gx_core.p0 import driver, research_report, research_routes, v6_native
from gx_core.persistence import store
from . import test_evidence_delivery as fixture
from .test_wave2_brain_autonomy import _open_adhoc_module
from acceptance.v62a.interleavings_fixture import draft


class WebBatchRecovery(unittest.TestCase):
    def test_original_client_id_recovers_whole_batch_after_twelve_later_turns(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ids = ("first", "second")
        for key in ids:
            project_messages.enqueue(state, key, "The same wording")
        batch = project_messages.take_for_turn(state, "root")
        params = project_messages.turn_input({}, [], batch)
        client = params["clientUserMessageId"]
        turns = [{"id":f"t{i}", "status":"completed"} for i in range(12,-1,-1)]
        visited = []
        def list_turns(params):
            pos = int(params.get("cursor",0))
            return {"data":turns[pos:pos+4], "nextCursor":str(pos+4) if pos+4 < len(turns) else None}
        def list_items(params):
            tid = params["turnId"]
            visited.append(tid)
            # A copy of the submitted input in a different turn cannot acknowledge the batch.
            item = {"type":"userMessage", "clientId":client if tid=="t0" else "another-client",
                    "content":params_copy if tid!="t0" else [{"type":"text","text":"no textual bookkeeping"}]}
            return {"data":[{"turnId":tid,"item":item}]}
        params_copy = params["input"]
        project_messages.reconcile(state, "root", list_turns, list_items)
        self.assertEqual(visited[-1],"t0")
        self.assertCountEqual([(r["id"], r["status"], r["turn"]) for r in project_messages.deliveries(state)],
                         [(k, "turn_completed", "t0") for k in ids])


class PortableReportHistory(unittest.TestCase):
    def test_same_thread_id_resolves_only_in_its_pool_archive(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for pool in ("kimi", "oauth"):
            folder = state / ("codex_home_"+pool) / "sessions"
            folder.mkdir(parents=True)
            (folder/"rollout-date-shared.jsonl").write_text(pool)
        for pool in ("oauth", "kimi"):
            path = research_routes._find_rollout(state, "shared", pool)
            self.assertEqual(path.read_text(), pool)


class PerTurnConsumer(unittest.TestCase):
    def setUp(self):
        case = fixture.EvidenceDelivery()
        self.addCleanup(case.doCleanups)
        self.study, _, _, _ = case.open_study()

    def test_main_uses_public_terminal_item_and_same_cold_selection_without_phase(self):
        s = self.study
        native = s.roots
        owner = driver.Driver(s.conn, s.state, s.run_id)
        owner._native = native
        messages = [{"type":"agentMessage","id":"initial","text":"Preliminary evidence supports A."},
                    {"type":"agentMessage","id":"final","text":"After review, evidence is insufficient."}]
        on_disk = {}
        for idx in range(2):
            mid, tid = f"msg{idx}", f"human-turn{idx}"
            driver.enqueue(s.conn, s.run_id, {"kind":"text"}, "What does the evidence say?", mid)
            s.conn.execute("""INSERT INTO p0_root_deliveries(run_id,event_id,thread_id,client_id,text_sha256,
                human,interrupt,state,method,turn_id) VALUES(?,?,?,?,?,1,0,'acknowledged','turn/start',?)""",
                (s.run_id,"human:"+mid,s.lead.thread,mid,"test-hash",tid))
            turn = {"id":tid,"status":"completed","items":messages[-1:] if idx==0 else []}
            native.delivery.observe("turn/completed", {"threadId":s.lead.thread,"turn":turn})
            if idx == 0:
                with patch.object(owner,"_native_call",side_effect=AssertionError("terminal already observed")):
                    owner.finish_main(mid,wait=0,local_only=True)
            else:
                on_disk[tid] = turn
                with patch.object(owner, "_native_call", side_effect=lambda kind,ref,read: read(native)), \
                     patch.object(native.delivery, "_pages", return_value=iter(on_disk.values())) as pages, \
                     patch.object(native.delivery, "_turn_items", return_value=({"item":m} for m in messages)) as items:
                    owner.finish_main(mid, wait=0)
                self.assertEqual(pages.call_args.args[1]["itemsView"], "notLoaded")
                self.assertEqual(pages.call_args.kwargs["pool_id"], native.pool_for_thread(s.lead.thread))
                items.assert_called_once_with(s.lead.thread, tid, native.pool_for_thread(s.lead.thread))
            reply = s.conn.execute("SELECT response FROM p0_main_replies WHERE message_id=?", (mid,)).fetchone()
            self.assertEqual(reply[0], messages[-1]["text"])

    def test_later_report_read_cannot_relabel_the_earlier_summary(self):
        s, ref = self.study, self.study.materials[0]
        module = _open_adhoc_module(s, "notice-review", inputs=[ref])
        worker = s.next_actor(module["scope"])
        s.call(worker, "gx_read_source", {"source_ref":ref,"segment_id":"p2"}, "read-notice")
        s.call(s.lead, v6_native.DECIDE, {"decision":draft(watches=[{"event":"goal_changed","subject_ref":"run"}])},
               "await-review")
        report = s.report(worker, ref, text="Sunday operation changed.")["report_ref"]
        first = s.next_actor("run")
        def flags():
            routes = research_routes.routes(s.conn,s.run_id,s.state)
            return {r["turn_id"]:r for r in routes["handoffs"] if r.get("report_ref")==report and r.get("receiver_scope")=="run"}
        initial = flags()[first.turn]
        self.assertTrue(initial["summary_delivered"])
        self.assertFalse(initial["explicit_body_read"])
        later = replace(first, turn=first.turn+"-followup")
        from .test_track22_batch1 import _complete_turn
        _complete_turn(s.roots, first.thread, first.turn)
        packet = s.roots._binding(first.thread)["brief"]
        s.roots.delivery._prepare(first.thread, packet, "review-followup", False, False, "review-followup", None)
        with store.transaction(s.conn):
            s.roots.delivery._ack("review-followup", later.turn)
        s.roots.active_turns[first.thread] = later.turn
        s.call(later, "gx_read_artifact", {"ref":report}, "inspect-report")
        final = flags()
        self.assertFalse(final[first.turn]["explicit_body_read"])
        self.assertTrue(final[later.turn]["lead_explicit_body_read"])
        s.call(later, v6_native.CLOSE, {"conclusion":"Sunday operation changed.", "evidence_refs":[report],
               "stop_reason":"SCIENTIFIC_COMPLETION","unresolved":[]}, "close")
        s.advance()
        files = research_report.export(s.conn, s.run_id, s.state, {})
        ledger = json.loads(Path(files["result"]).read_bytes())
        rows = {r["turn_id"]:r for r in ledger["routes"]["handoffs"] if r.get("report_ref")==report}
        self.assertFalse(rows[first.turn]["explicit_body_read"])
        self.assertTrue(rows[later.turn]["lead_explicit_body_read"])
        markdown = Path(files["report"]).read_text()
        self.assertIn(f"Turn `{first.turn}` · summary received\n", markdown)
        self.assertIn(f"Turn `{later.turn}` · summary received, Lead opened the report", markdown)
