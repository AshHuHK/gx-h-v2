"""An assistant's own reads and what the deciding Lead receives are different transactions."""
import json
from pathlib import Path
import tempfile
import unittest
from tests import scripted_read_transport
from types import SimpleNamespace

from gx_core.p0 import research_report
from gx_core.persistence import store
from tests.test_wave2_brain_autonomy import _open_wave25_study


class EvidenceDelivery(unittest.TestCase):
    def open_study(self, duplicate=False):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        paragraphs = ["服务公告。", "Bay Street replaces Canal Street only on Sundays.🚏", "The bridge is still open."]
        source = directory / "notice.txt"
        source.write_text("\n\n".join(paragraphs) + "\n", encoding="utf-8")
        inputs = [{"role": "source", "path": str(source)}]
        if duplicate:
            other = directory / "second-notice.txt"
            other.write_bytes(source.read_bytes())
            inputs.append({"role": "source", "path": str(other)})
        study = _open_wave25_study(self, input_files=inputs)
        actor = study.lead
        child = "native-child"
        with store.transaction(study.conn):
            study.conn.execute("""INSERT INTO p0_native_child_meters
                (child_id,run_id,root_id,parent_id,owner_turn,metadata_verified) VALUES(?,?,?,?,?,1)""",
                (child, study.run_id, actor.thread, actor.thread, actor.turn))
        study.roots.active_turns[actor.thread] = actor.turn
        study.roots._child_turns[child] = "native-turn"
        return study, child, paragraphs, directory

    def child_read(self, study, child, tool):
        ref, = study.materials
        args = {"source_ref": ref, "segment_id": "p2"} if tool == "gx_read_source" else {"ref": ref}
        return scripted_read_transport.call(study.roots, {"threadId": child, "turnId": "native-turn",
                                  "callId": tool, "tool": tool, "arguments": args})

    def test_child_read_alone_does_not_supply_a_lead_quotation(self):
        for tool in ("gx_read_source", "gx_read_artifact"):
            with self.subTest(tool=tool):
                study, child, paragraphs, directory = self.open_study()
                ref, = study.materials
                read = self.child_read(study, child, tool)
                self.assertIn(paragraphs[1], read.get("text", read.get("content")))
                study.call(study.lead, "gx_close_run", {"conclusion": "The Sunday route may have changed.",
                           "evidence_refs": [ref], "stop_reason": "SCIENTIFIC_COMPLETION", "unresolved": []}, "close")
                study.advance()
                files = research_report.export(study.conn, study.run_id, directory, {})
                final = json.loads(Path(files["result"]).read_bytes())["final_decision"]
                self.assertFalse(final.get("qualitative_findings"))

    def test_receiving_summary_or_quoted_original_scopes_delivery_to_byte_range(self):
        from gx_core.p0.evidence_delivery import recipient_receipts, source_passages
        from gx_core.p0.v62_sources import head_seq

        for tool in ("gx_read_source", "gx_read_artifact"):
            with self.subTest(tool=tool):
                study, child, paragraphs, directory = self.open_study()
                ref, = study.materials
                lead = study.lead
                self.child_read(study, child, tool)
                cursor = head_seq(study.conn)

                def receipts(recipient="LEAD", at=None):
                    return recipient_receipts(study.conn, study.run_id, at or head_seq(study.conn), recipient, ref)

                self.assertEqual(receipts(), [])
                self.assertEqual(receipts(child)[0]["recipient_seat"], "ASSISTANT")
                msg = f"I reviewed {ref} and suspect a Sunday routing change."
                completed = {"type": "collabAgentToolCall", "tool": "wait", "status": "completed",
                             "id": "return-summary", "senderThreadId": lead.thread, "receiverThreadIds": [child],
                             "agentsStates": {child: {"status": "completed", "message": msg}}}

                def observe(method, item):
                    study.roots._observe(SimpleNamespace(message={"method": method, "params": {
                        "threadId": lead.thread, "turnId": lead.turn, "item": item}}))

                observe("item/completed", completed)
                observe("item/completed", completed)
                self.assertEqual([(r["delivery_kind"], r["text"]) for r in receipts()], [("SUMMARY", msg)])
                self.assertEqual(receipts(at=cursor), [])
                summary_cursor = head_seq(study.conn)
                quoted = {"type": "agent_message", "author": child, "recipient": lead.thread, "id": "return-raw",
                          "content": [{"type": "input_text", "text": f"{ref}\n{paragraphs[1]}"}]}
                observe("rawResponseItem/completed", quoted)
                self.assertEqual(len(receipts(at=summary_cursor)), 1)
                raw, = [r for r in receipts() if r["delivery_kind"] == "RAW_SPAN"]
                self.assertEqual((raw["reader_id"], raw["recipient_id"]), (child, lead.thread))
                passage, = source_passages(study.conn, receipts())
                self.assertEqual(passage["quote"], paragraphs[1])
                first = len((paragraphs[0] + "\n\n").encode())
                self.assertEqual(passage["range_spec"]["original_bytes"], [first, first + len(paragraphs[1].encode())])
                study.call(lead, "gx_close_run", {"conclusion": "The Sunday route may have changed.",
                           "evidence_refs": [ref], "stop_reason": "SCIENTIFIC_COMPLETION", "unresolved": []}, "close")
                study.advance()
                files = research_report.export(study.conn, study.run_id, directory, {})
                view = json.loads(Path(files["result"]).read_bytes())["report_view"]
                delivered = [r for r in view["references"] if r["delivery_kind"] == "RAW_SPAN"]
                self.assertEqual([r["quote"] for r in delivered], [paragraphs[1]])

    def test_default_large_json_confirms_only_the_delivered_span(self):
        from gx_core.p0 import evidence_delivery

        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = directory / "rows.json"
        source.write_text(json.dumps({"rows": list(range(12000))}))
        study = _open_wave25_study(self, input_files=[{"role": "source", "path": str(source)}])
        ref, = study.materials
        page = study.call(study.lead, "gx_read_artifact", {"ref": ref}, "first-json-page")
        self.assertTrue(page["truncated"])
        row = study.conn.execute("SELECT payload_json FROM events WHERE kind=? AND subject_id=? "
                                 "ORDER BY event_id DESC LIMIT 1", (evidence_delivery.EVENT, ref)).fetchone()
        fact = json.loads(row[0])
        self.assertEqual(fact["delivery_kind"], "RAW_SPAN")
        self.assertEqual(fact["range_spec"]["end"], page["metadata"]["next_offset"])

    def test_withdrawal_is_visible_at_both_actual_read_callbacks(self):
        study, child, paragraphs, _ = self.open_study()
        ref, = study.materials
        study.call(study.lead, "gx_read_source", {"source_ref": ref, "segment_id": "p1"}, "registered")
        with store.transaction(study.conn):
            sid, = study.conn.execute("SELECT source_id FROM sources WHERE blob_artifact_ref=?", (ref,)).fetchone()
            store.append_event(study.conn, run_id=study.run_id, kind="source.transition", subject_kind="source",
                               subject_id=sid, new_state="RETRACTED", actor="source-owner")
            study.conn.execute("UPDATE sources SET retraction_status='RETRACTED' WHERE source_id=?", (sid,))
        for thread, turn in ((study.lead.thread, study.lead.turn), (child, "native-turn")):
            for tool in ("gx_read_artifact", "gx_read_source"):
                args = {"ref": ref} if tool == "gx_read_artifact" else {"source_ref": ref, "segment_id": "p2"}
                response = study.roots._callback(SimpleNamespace(message={"method": "item/tool/call", "params": {
                    "threadId": thread, "turnId": turn, "tool": tool, "callId": "read-" + tool, "arguments": args}}))
                self.assertTrue(response["success"], response)
                original, notice = [json.loads(item["text"]) for item in response["contentItems"]]
                self.assertIn(paragraphs[1], original.get("text", original.get("content")))
                self.assertEqual(notice["source_diagnostic"]["source_status"], "INELIGIBLE")
                self.assertEqual(notice["source_diagnostic"]["source_reason"], "SOURCE_RETRACTED")

    def test_read_only_archive_replays_receipts_proven_by_close(self):
        from gx_core.p0 import evidence_delivery, v62_sources
        study, child, paragraphs, _ = self.open_study()
        ref, = study.materials
        self.child_read(study, child, "gx_read_source")
        study.call(study.lead, "gx_read_artifact", {"ref": ref}, "page")
        study.call(study.lead, "gx_read_source", {"source_ref": ref, "segment_id": "p1"}, "lead-source")
        study.call(study.lead, "gx_close_run", {"conclusion": "The route could change.",
                   "evidence_refs": [ref], "stop_reason": "SCIENTIFIC_COMPLETION", "unresolved": []}, "close")
        study.advance()
        head = v62_sources.head_seq(study.conn)
        # A private copy models an older installation with native callback receipts only.
        study.conn.execute("DELETE FROM events WHERE kind IN (?,?)", (evidence_delivery.EVENT, evidence_delivery.PRODUCED))
        study.conn.execute("UPDATE events SET payload_json=json_remove(payload_json,'$.evidence_origin') "
                           "WHERE run_id=? AND subject_id=? AND kind='artifact.published'", (study.run_id, ref))
        study.conn.execute("PRAGMA query_only=ON")
        try:
            # Neither the decision boundary nor the read may scan unrelated, large callback results.
            statements = []
            study.conn.set_trace_callback(statements.append)
            try:
                archived = list(evidence_delivery._archived_reads(study.conn, study.run_id, head, "LEAD", ref))
            finally:
                study.conn.set_trace_callback(None)
            self.assertTrue(archived)
            callback_plans = [list(study.conn.execute("EXPLAIN QUERY PLAN " + sql)) for sql in statements
                              if "p0_root_calls" in sql]
            self.assertEqual(len(callback_plans), 2)
            for plan in callback_plans:
                self.assertTrue(any("p0_root_calls" in r["detail"] and "thread_id=? AND call_id=?" in r["detail"]
                                    for r in plan), [r["detail"] for r in plan])
            receipts = evidence_delivery.recipient_receipts(study.conn, study.run_id, head, "LEAD", ref)
            self.assertEqual({r["reader_id"] for r in receipts}, {study.lead.thread})
            self.assertEqual({r["range_spec"]["unit"] for r in receipts}, {"bytes", "segment"})
            self.assertTrue(all(r.get("sequence_basis") == "received_by_decision" for r in receipts))
            self.assertEqual([r["text"] for r in receipts if r["range_spec"]["unit"] == "segment"], [paragraphs[0]])
            self.assertFalse(evidence_delivery.recipient_receipts(study.conn, study.run_id,
                                                                 receipts[0]["event_seq"] - 1, "LEAD", ref))
        finally:
            study.conn.execute("PRAGMA query_only=OFF")

    def test_identical_files_keep_independent_recipient_ranges(self):
        from gx_core.p0 import evidence_delivery, v62_sources
        study, child, paragraphs, _ = self.open_study(duplicate=True)
        first, second = study.materials
        read = study.call(study.lead, "gx_read_source", {"source_ref": first, "segment_id":"p1"}, "first")
        answer = scripted_read_transport.call(study.roots, {"threadId":child, "turnId":"native-turn", "callId":"second",
                                    "tool":"gx_read_source", "arguments":{"source_ref":second, "segment_id":"p2"}})
        self.assertEqual(read["source_sha256"], answer["source_sha256"])
        head = v62_sources.head_seq(study.conn)
        def received(recipient, ref):
            return [r.get("text") for r in evidence_delivery.recipient_receipts(
                study.conn, study.run_id, head, recipient, ref)]
        self.assertEqual(received("LEAD", first), [paragraphs[0]])
        self.assertEqual(received("LEAD", second), [])
        self.assertEqual(received(child, first), [])
        self.assertEqual(received(child, second), [paragraphs[1]])

    def test_module_handoff_carries_a_summary_without_attachment_wide_exposure(self):
        from acceptance.v62a.interleavings_fixture import draft
        from gx_core.p0 import evidence_delivery, v6_native, v62_sources
        from tests.test_wave2_brain_autonomy import _open_adhoc_module
        study, _, paragraphs, directory = self.open_study()
        source, = study.materials
        module = _open_adhoc_module(study, "route-research", inputs=[source])
        worker = study.next_actor(module["scope"])
        study.call(worker, "gx_read_artifact", {"ref": source}, "read-whole-attachment")
        study.call(study.lead, v6_native.DECIDE, {"decision": draft(
            watches=[{"event": "goal_changed", "subject_ref": "run"}])}, "wait")
        handed = study.report(worker, source, text="The service notice describes a weekend change.")
        lead = study.next_actor("run")
        prior = v62_sources.head_seq(study.conn)
        ref = handed["report_ref"]
        before_open = evidence_delivery.recipient_receipts(study.conn, study.run_id, prior, "LEAD", source)
        self.assertEqual([(r["delivery_kind"], r["via"], r["reader_id"]) for r in before_open],
                         [("SUMMARY", ref, worker.thread)])
        study.call(lead, "gx_read_artifact", {"ref": ref}, "read-module-report")
        reads = evidence_delivery.recipient_receipts(study.conn, study.run_id, v62_sources.head_seq(study.conn), "LEAD", source)
        self.assertEqual(reads, before_open)
        self.assertFalse(any(r["delivery_kind"] == "RAW_SPAN" for r in reads))
        study.call(lead, "gx_close_run", {"conclusion": "Schedules may change.", "evidence_refs": [ref],
                   "stop_reason": "SCIENTIFIC_COMPLETION", "unresolved": []}, "close")
        study.advance()
        paths = research_report.export(study.conn, study.run_id, study.state, {})
        view = json.loads(Path(paths["result"]).read_bytes())["report_view"]
        self.assertTrue(any(r["source_ref"] == source and r["delivery_kind"] == "SUMMARY" for r in view["references"]))
        self.assertFalse(any(r["delivery_kind"] == "RAW_SPAN" for r in view["references"]))

    def test_pdf_read_is_bound_to_sealed_extractor_and_source_parser_version(self):
        from unittest.mock import patch
        from gx_core.p0 import evidence_delivery, v62_sources
        pdf = Path(__file__).parent / "fixtures" / "labelled-source.pdf"
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        other = directory / "same-original.pdf"
        other.write_bytes(pdf.read_bytes())
        study = _open_wave25_study(self, input_files=[{"role":"source", "path":str(p)} for p in (pdf, other)])
        prior, current = study.materials
        with patch.object(v62_sources, "PARSER", v62_sources.LEGACY_PARSER):
            historical = study.call(study.lead, "gx_read_source", {"source_ref":prior, "segment_id":"p1"}, "old")
        recent = study.call(study.lead, "gx_read_source", {"source_ref":current, "segment_id":"p1"}, "current")
        self.assertEqual(historical["source_sha256"], recent["source_sha256"])
        def passages(ref):
            return evidence_delivery.source_passages(study.conn, evidence_delivery.recipient_receipts(
                study.conn, study.run_id, v62_sources.head_seq(study.conn), "LEAD", ref))
        first, = passages(prior)
        second, = passages(current)
        self.assertNotEqual(first["parser_version"], second["parser_version"])
        for item, read in [(first, historical), (second, recent)]:
            self.assertIn(read["parsing"]["extractor"], item["parser_version"])
            self.assertEqual(item["quote"], read["text"])
            self.assertNotIn("original_bytes", item["range_spec"])
        # Even identical text and SHA cannot make a changed parser index certify the old delivery.
        study.conn.execute("""UPDATE sources SET provenance_json=json_set(provenance_json,'$.parsing.extractor',?)
            WHERE source_id=?""", ("pypdf different-version", historical["source_id"]))
        self.assertEqual(passages(prior), [])
        self.assertEqual(passages(current), [second])

    def test_one_partial_page_remains_partial_when_forwarded(self):
        from unittest.mock import patch
        from gx_core import contracts
        from gx_core.p0 import evidence_delivery, v62_sources
        study, child, paragraphs, directory = self.open_study()
        ref, = study.materials
        start = len((paragraphs[0] + "\n\n").encode())
        limits = {**contracts.response_limits(), "max_response_bytes": 18}
        with patch.object(contracts, "response_limits", return_value=limits):
            part = scripted_read_transport.call(study.roots, {"threadId":child, "turnId":"native-turn", "callId":"read-window",
                                     "tool":"gx_read_artifact", "arguments":{"ref":ref, "offset":start}})
        text = part["content"]
        self.assertTrue(text and text != paragraphs[1] and paragraphs[1].startswith(text))
        study.roots._observe(SimpleNamespace(message={"method":"rawResponseItem/completed", "params":{
            "threadId":study.lead.thread, "turnId":study.lead.turn, "item":{"type":"agent_message",
            "recipient":study.lead.thread, "author":child, "id":"partial-handoff",
            "content":[{"type":"input_text", "text":ref+"\n"+text}]}}}))
        rows = evidence_delivery.recipient_receipts(study.conn, study.run_id, v62_sources.head_seq(study.conn), "LEAD", ref)
        passage, = evidence_delivery.source_passages(study.conn, rows)
        self.assertFalse(passage["complete_paragraph"])
        self.assertEqual(passage["range_spec"]["original_bytes"], [start, start + len(text.encode())])
        study.call(study.lead, "gx_close_run", {"conclusion":"A route change was discussed.", "evidence_refs":[ref],
                   "stop_reason":"SCIENTIFIC_COMPLETION", "unresolved":[]}, "close-partial")
        study.advance()
        paths = research_report.export(study.conn, study.run_id, directory, {})
        view = json.loads(Path(paths["result"]).read_bytes())["report_view"]
        raw, = [r for r in view["references"] if r["delivery_kind"] == "RAW_SPAN"]
        self.assertFalse(raw["complete_paragraph"])
        self.assertEqual(raw["quote"], text)
        self.assertNotIn(paragraphs[1], Path(paths["report"]).read_text())
