"""D2. Exercise a real work result, bounded module projection and native closing decision."""
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from acceptance.v6.export import capture
from acceptance.v6.project_window import Capture
from acceptance.v621.test_verified_metrics import METHOD, SOURCE_METADATA
from acceptance.v62a.interleavings_fixture import draft
from acceptance.v622.test_close import CloseStudy, actual_packet, close_decision
from acceptance.v622 import test_reports as report_fixture
from gx_core.artifacts import ArtifactService
from gx_core.domain import ids
from gx_core.errors import GxError, StaleRevision
from gx_core.hostobs.app_server_client import ReceivedMessage
from gx_core.p0 import v6_decisions, v6_goal, v6_jobs, v6_native, v623_endpoint_use


def trace(name, receipt):
    path = os.environ.get("GX_D2_TRACE")
    if path:
        Path(path).mkdir(parents=True, exist_ok=True)
        (Path(path) / (name + ".json")).write_text(
            json.dumps(receipt, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


class EndpointClose(unittest.TestCase):
    def measured(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch("acceptance.v622.test_reports.Scenario", CloseStudy):
            prepared = report_fixture.ReportEvidence.measured_output(
                self, directory, module_policy={"report_bytes": 512, "brief_bytes": 4096})
        return directory, prepared

    def report(self, s, assets, output, worker):
        selected = s.report(worker, output, key="measured", findings=[],
                            metric_refs=[{"artifact_ref": output, "metric_id": "coverage"}],
                            qualitative_notes=[{"text": "The analyst estimates ninety percent／九成。",
                                                "source_refs":[output]}])
        lead, _, _ = report_fixture.ReportEvidence.delivered_report(self, s, selected)
        report = assets.read_json(selected["report_ref"])
        return selected["report_ref"], report, lead, actual_packet(s, lead)

    def read_page(self, s, actor, ref, offset, key, *, acknowledge=True):
        args = {"ref": ref, "endpoint_offset": offset}
        page = s.call(actor, "gx_read_artifact", args, key)
        if acknowledge:
            # This is the successful host tool-completion envelope. A GX callback result
            # on its own cannot establish whether bytes reached the specified actor.
            s.roots.delivery.observe("item/completed", {"threadId": actor.thread, "turnId": actor.turn,
                "item": {"type": "dynamicToolCall", "tool": "gx_read_artifact", "id": key, "arguments": args,
                         "status": "completed", "success": True, "contentItems": [
                             {"type": "inputText", "text": ids.canonical_json(page)}]}})
        return page

    def measured_multiple(self, *, worker_reads=False, opening=None):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = {"research_effort": "deep", "research_modules": ["data_inventory@2"],
                  "plugins": ["org.gx.protein@0.3.0"], "capabilities": [METHOD],
                  "initial_job_limit": 6, "module_policy": {"report_bytes": 512, "brief_bytes": 4096}}
        s = self.enterContext(CloseStudy(directory / "run", spec_updates=config))
        inputs = s.materials[:2]
        for ref, accession in zip(inputs, ("2RE9", "2O0O"), strict=True):
            acquisition = json.loads(SOURCE_METADATA.with_name(accession + ".json").read_bytes())
            v6_goal.record_observation(s.conn, s.run_id, ref, source="archive-" + accession, acquisition=acquisition)
        grant = s.open_args("multi", inputs=inputs, caps=[METHOD],
                            limits={"job_submissions": 6, "cpu_seconds": 220, "api_calls": 8,
                                    "worker_tasks": 8, "tokens": 8000})
        module = s.call(s.lead, "gx_open_module", {**grant, "module_version": "2"}, "commission")
        actor = s.bind(module["task_id"])
        s.call(s.lead, v6_native.DECIDE, {"decision": opening or draft()}, "wait")
        ops = [s.node(actor, f"input-{i}-{mask}", input_ref=ref, capability=METHOD, parameters={"mask": mask})
               for i, ref in enumerate(inputs) for mask in ("common_ca", "common_backbone", "ordered_backbone")]
        plan = draft(*ops, watches=[{"event": "job_settled", "subject_ref": op["node"]} for op in ops])
        s.call(actor, v6_native.DECIDE, {"decision": plan}, "measure")
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            v6_jobs.advance(s.conn, s.run_id)
            nodes = s.rows("SELECT node_id,job_id,result_ref,status FROM v6_nodes ORDER BY node_id")
            if all(n["status"] in v6_jobs.NODE_TERMINAL for n in nodes):
                break
            time.sleep(.03)
        self.assertEqual([n["status"] for n in nodes], ["SUCCEEDED"] * 6, nodes)
        s.advance()
        actor = s.next_actor(module["scope"])
        outputs = [n["result_ref"] for n in nodes]
        if opening:
            mask = opening["comparison_plan"]["method"]["parameters"]["mask"]
            # The matching measurements intentionally arrive last at publication.
            assets = ArtifactService(s.conn)
            outputs.sort(key=lambda ref: assets.read_json(ref)["mask"] == mask)
        if worker_reads:
            for i, ref in enumerate(outputs):
                page = self.read_page(s, actor, ref, 0, f"worker-page-{i}")
                self.assertEqual(len(page["verified_metrics"]), 1)
        selectors = [{"artifact_ref": ref, "metric_id": "coverage"} for ref in outputs]
        submitted = s.report(actor, outputs[0], key="all-readings", findings=[], artifact_refs=outputs,
                             metric_refs=selectors,
                             qualitative_notes=[{"text": "The selections differ.", "source_refs": outputs}])
        lead, _, _ = report_fixture.ReportEvidence.delivered_report(self, s, submitted)
        report = ArtifactService(s.conn).read_json(submitted["report_ref"])
        self.assertEqual(len(report["verified_metrics"]), 6)
        return directory, s, actor, lead, nodes, submitted["report_ref"], report

    def test_report_accepts_a_delivered_source_row_in_prose_and_keeps_named_metric(self):
        _, (s, assets, _, node, output, worker) = self.measured()
        page = self.read_page(s, worker, output, 0, "source-page")
        row, = page["endpoint_rows"]
        citation = output + "#" + row["key"]
        finding = {"text": "The recorded selection is grounded in " + citation + ".", "source_refs": [output]}
        gaps = ["Deposited coverage alone leaves sampling unknown; see " + citation + "."]
        steps = ["Inspect other deposited selections against " + citation + "."]
        receipt = s.report(worker, output, key="cite-deposited-row", findings=[finding], gaps=gaps, next_steps=steps)
        report = assets.read_json(receipt["report_ref"])
        metric, = report["verified_metrics"]
        self.assertEqual((metric["artifact_ref"], metric["display"]), (output, row["value"]))
        self.assertTrue(any(metric["metric_ref"] in f.get("metric_refs", ()) for f in report["findings"]))
        self.assertEqual((report["gaps"], report["next_steps"]), (gaps, steps))
        self.assertEqual(s.report(worker, output, key="cite-deposited-row", findings=[finding], gaps=gaps,
                                  next_steps=steps), receipt)
        lead, _, shown = report_fixture.ReportEvidence.delivered_report(self, s, receipt)
        self.assertEqual(shown["report_ref"], receipt["report_ref"])
        trace("report-prose-row", {"run_id": s.run_id, "worker_turn": worker.turn, "cpu_job": node["job_id"],
                                  "read_call": "source-page", "citation": citation, "metric": metric,
                                  "report_ref": receipt["report_ref"], "lead_turn": lead.turn})

    def test_report_rejects_unreceived_forged_or_misbound_rows(self):
        for case in ("unreceived", "forged", "wrong-source", "foreign-run", "undeclared-finding-source"):
            with self.subTest(case=case):
                _, (s, _, _, _, output, worker) = self.measured()
                page = self.read_page(s, worker, output, 0, "source-page", acknowledge=case != "unreceived")
                row, = page["endpoint_rows"]
                key = row["key"]
                if case == "forged":
                    key = ("e" if key[0] == "f" else "f") + key[1:]
                source = s.materials[0] if case == "wrong-source" else output
                if case == "foreign-run":
                    _, (other, _, _, _, source, outsider) = self.measured()
                    try:
                        foreign = self.read_page(other, outsider, source, 0, "foreign-page")
                        key = foreign["endpoint_rows"][0]["key"]
                        self.assertNotEqual(other.run_id, s.run_id)
                        self.assertNotEqual(source, output)
                    finally:
                        other.__exit__(None, None, None)
                citation = source + "#" + key
                payload = {"findings": [], "gaps": [], "next_steps": []}
                if case in {"wrong-source", "undeclared-finding-source"}:
                    s.call(worker, "gx_read_artifact", {"ref": s.materials[0], "operation_key": "original"}, "original")
                    payload["artifact_refs"] = [output, s.materials[0]]
                if case == "undeclared-finding-source":
                    text = "This reading " + citation + " establishes the reported selection."
                    payload["findings"] = [{"text": text, "source_refs": [s.materials[0]]}]
                elif case == "forged":
                    payload["gaps"] = ["Clarify the source of " + citation + "."]
                else:
                    payload["next_steps"] = ["Recheck the selection in " + citation + "."]
                pointer = ("/findings/0/text" if payload["findings"] else
                           "/gaps/0" if payload["gaps"] else "/next_steps/0")
                # A complete report needs a substantive item independently of its next step.
                payload["metric_refs"] = [{"artifact_ref": output, "metric_id": "coverage"}]
                with self.assertRaises(GxError) as rejection:
                    s.report(worker, output, key="invalid-" + case, **payload)
                self.assertEqual(rejection.exception.details.get("pointer"), pointer)
                self.assertFalse(s.rows("SELECT 1 FROM v62_module_reports WHERE run_id=?", s.run_id))

    def test_unregistered_numbers_remain_author_prose_not_verified_measurements(self):
        for case in ("number-in-step", "number-in-finding"):
            with self.subTest(case=case):
                _, (s, assets, _, _, output, worker) = self.measured()
                page = self.read_page(s, worker, output, 0, "source-page")
                row, = page["endpoint_rows"]
                source, = page["verified_metrics"]
                citation = output + "#" + row["key"]
                self.assertEqual((row["cite"], row["value"]), (citation, "49/164 (0.299)"))
                findings, steps = [], []
                if case == "number-in-finding":
                    text = "This reading " + citation + " establishes the reported selection. Coverage is 149/164."
                    findings.append({"text": text, "source_refs": [output]})
                else:
                    steps.append("Recheck the selection in " + citation + ". Coverage is 149/164.")
                receipt = s.report(worker, output, key=case, findings=findings, next_steps=steps,
                                   metric_refs=[{"artifact_ref": output, "metric_id": "coverage"}])
                report = assets.read_json(receipt["report_ref"])

                # Live science retains the author's wording separately from the named measurement.
                notes = report["qualitative_notes"]
                self.assertEqual(notes["status"], "UNVERIFIED")
                self.assertEqual((notes["findings"], notes["next_steps"]), (findings, steps))
                self.assertEqual(report["next_steps"], steps)
                locations = {key for key, value in report.items() if "149/164" in json.dumps(value)}
                self.assertEqual(locations, {"qualitative_notes", "next_steps"} if steps else {"qualitative_notes"})

                self.assertEqual(report["verified_metrics"], [source])
                self.assertEqual(report["metrics"], [source])
                reading, = report["formal_readings"]
                self.assertEqual((reading["source_ref"], reading["cite"], reading["metric_ref"]),
                                 (output, citation, source["metric_ref"]))
                self.assertEqual((reading["operands"]["numerator"], reading["operands"]["denominator"],
                                  reading["display"]), (49, 164, "49/164 (0.299)"))
                finding, = report["findings"]
                self.assertEqual((finding["metric_refs"], finding["source_refs"], finding["text"]),
                                 ([source["metric_ref"]], [output], "coverage = 49/164 (0.299)."))

                lead, _, shown = report_fixture.ReportEvidence.delivered_report(self, s, receipt)
                published = self.read_page(s, lead, receipt["report_ref"], 0, "read-report")
                expected = {**row, "cite": receipt["report_ref"] + "#" + row["key"]}
                self.assertEqual(shown["endpoint_rows"], [expected])
                self.assertEqual(published["endpoint_rows"], [expected])
                self.assertEqual(published["verified_metrics"], [source])

    def test_registered_mask_leads_in_a_tight_real_report(self):
        from acceptance.v623.test_decision_action import comparison_open
        from gx_core.p0 import v623_endpoints
        opening = comparison_open()
        _, s, _, lead, _, ref, report = self.measured_multiple(opening=opening)
        metrics = report["verified_metrics"]
        keys = {r["key"]:m for r,m in zip(v623_endpoints.compact_rows(metrics), metrics, strict=True)}
        packet = actual_packet(s, lead)
        delivered = next(r for r in packet["packet"]["module_reports"] if r["report_ref"] == ref)
        mask = opening["comparison_plan"]["method"]["parameters"]["mask"]
        order = [keys[r["key"]]["scope"]["mask"] for r in delivered["endpoint_rows"]]
        self.assertEqual([m["scope"]["mask"] for m in metrics][-2:], [mask, mask])
        self.assertTrue(delivered["pending_endpoints"])
        trace("registered-endpoint-priority", {"cpu_jobs":len(metrics), "report_limit_bytes":512,
              "delivered_utf8_bytes":len(ids.canonical_json(delivered).encode()),
              "report_masks":[m["scope"]["mask"] for m in metrics], "delivered_masks":order,
              "registered_mask":mask, "delivery_sha256":packet["text_sha256"], "pending":delivered["pending_endpoints"]})
        self.assertEqual(order[:2], [mask, mask], f"delivered masks {order} from six settled Jobs")
        self.assertEqual(delivered["endpoint_total"], 6)

    def test_registered_endpoint_precedes_newer_direct_job_with_same_name_and_unit(self):
        from acceptance.v623.test_decision_action import comparison_open
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with CloseStudy(directory/"direct", spec_updates={"research_effort":"deep", "research_modules":[],
                "module_policy":{"brief_bytes":4096}, "initial_job_limit":2, "capabilities":[METHOD],
                "plugins":["org.gx.protein@0.3.0"]}) as s:
            opening = comparison_open()
            opening["ops"][0]["budget_limits"] = {"job_submissions":2,"cpu_seconds":120}
            ops = [s.node(s.lead, alias, s.materials[0], branch_id="local:route", capability=METHOD,
                          parameters={"mask":mask}) for alias,mask in (("primary","common_ca"),("later","ordered_backbone"))]
            ops[1]["depends_on"] = ["local:primary"]
            opening["ops"].extend(ops)
            opening["reconsider_when"] = [{"event":"job_settled","subject_ref":"local:later"}]
            admitted = s.call(s.lead, v6_native.DECIDE, {"decision":opening}, "competing-jobs")
            deadline = time.monotonic()+35
            while time.monotonic()<deadline:
                v6_jobs.advance(s.conn,s.run_id)
                nodes = s.rows("SELECT node_id,result_ref,status FROM v6_nodes")
                if len(nodes)==2 and all(n["status"] in v6_jobs.NODE_TERMINAL for n in nodes):
                    break
                time.sleep(.03)
            self.assertEqual([n["status"] for n in nodes], ["SUCCEEDED"]*2)
            expected = {n["result_ref"]:alias for alias,node in admitted["aliases"].items()
                        for n in nodes if n["node_id"]==node}
            lead = s.next_actor("run")
            packet = actual_packet(s,lead)["packet"]
            self.assertIn("full_brief_ref",packet)  # exercise the actual bounded transport
            order = [expected[o["artifact_ref"]] for o in packet["observations"] if o.get("endpoint_rows")]
            self.assertEqual(order,["local:primary","local:later"])

    def exported(self, directory, s, receipt):
        path = directory / "export"
        capture(s.state / "gx.db", s.run_id, path)
        return json.loads(Capture(path).decisions[receipt["decision_ref"]]["receipt_json"])

    def test_report_citation_alone_does_not_prove_use_of_its_measurement(self):
        directory, (s, assets, origin, node, output, worker) = self.measured()
        ref, report, lead, actual = self.report(s, assets, output, worker)
        decision = close_decision([ref])
        decision["rationale"] = "Close on the registered coverage reported by the module."
        try:
            reply = s.call(lead, v6_native.DECIDE, {"decision": decision}, "cites-report-only")
            refused = None
        except GxError as exc:
            reply = None
            refused = {"code": exc.code, "reason": exc.message, "details": exc.details}
        exported = self.exported(directory, s, reply) if reply else None
        readings = report["verified_metrics"]
        trace("report-only", {"run_id": s.run_id, "source": origin, "actual_job_id": node["job_id"],
              "output_ref": output, "report_ref": ref, "report_sha256": assets.describe(ref)["sha256"],
              "actual_lead_delivery": actual, "reported_readings": readings,
              "lead_read_calls": s.rows("SELECT call_id FROM p0_v6_native_calls WHERE thread_id=? AND json_extract(request_json,'$.tool')='gx_read_artifact'",
                                        lead.thread),
              "closing_request": decision, "adopted": reply, "exported": exported, "refused": refused,
              "provider_calls": 0, "transport": "RootDelivery with local scripted transport"})
        self.assertIsNone(reply, "A bare report reference was accepted as the declared basis for closure.")
        self.assertEqual(s.rows("SELECT status FROM v6_goals"), [{"status": "OPEN"}])
        self.assertEqual(s.rows("SELECT job_id FROM jobs"), [{"job_id": node["job_id"]}])

    def test_native_missing_quantitative_citation_identifies_first_caller_slot_on_replay(self):
        _, s, _, lead, nodes, report_ref, report = self.measured_multiple()
        page = self.read_page(s, lead, report_ref, 0, "choose-report-reading")
        chosen = page["endpoint_rows"][0]["key"]
        metrics = report["verified_metrics"]
        covered, = [m for m in metrics if m["metric_ref"].removeprefix("metric_").startswith(chosen)]
        outputs = {n["result_ref"] for n in nodes}
        missing = sorted(outputs - {covered["artifact_ref"]}, reverse=True)[:2]
        self.assertEqual(len(missing), 2)
        decision = close_decision([s.materials[0], report_ref, missing[0], covered["artifact_ref"], missing[1]])
        decision["metric_refs"] = [report_ref + "#" + chosen]
        params = {"tool": v6_native.DECIDE, "namespace": "gx", "callId": "quant-citation-index",
                  "threadId": lead.thread, "turnId": lead.turn, "arguments": {"decision": decision}}
        frame = ReceivedMessage(1, {"method": "item/tool/call", "params": params})
        response = s.roots._callback(frame)
        self.assertFalse(response["success"])
        self.assertEqual(s.roots._callback(frame), response)
        message = json.loads(response["contentItems"][0]["text"])
        self.assertEqual(message["reason"], "endpoint_use_unspecified")
        saved, = s.conn.execute("SELECT result_json FROM p0_root_calls WHERE thread_id=? AND call_id=?",
                                (lead.thread, params["callId"])).fetchone()
        details = json.loads(saved)["decision_refusal"]["details"]
        self.assertEqual(set(details["source_refs"]), set(missing))
        for reference in outputs | set(s.materials) | {report_ref} | {m["metric_ref"] for m in metrics}:
            self.assertNotIn(reference, response["contentItems"][0]["text"])
        self.assertEqual(message.get("field"), "evidence_refs[2]")
        self.assertEqual(details.get("field"), message["field"])

        self.assertEqual(message.get("missing_fields"), ["evidence_refs[2]", "evidence_refs[4]"])
        self.assertNotIn("more_missing_fields", message)
        self.assertEqual(set(message), {"error", "code", "reason", "field", "missing_fields"})
        for metric in metrics:
            self.assertNotIn(metric["display"], message["error"])
        self.assertEqual(s.rows("SELECT status FROM v6_goals"), [{"status": "OPEN"}])

        remaining = [ref for index, ref in enumerate(decision["evidence_refs"])
                     if f"evidence_refs[{index}]" not in message["missing_fields"]]
        corrected = {**decision, "evidence_refs": remaining}
        closed = s.call(lead, v6_native.DECIDE, {"decision": corrected}, "remove-unused-sources")
        self.assertEqual(closed["close_context"]["used_metric_refs"], [covered["metric_ref"]])
        s.advance()
        self.assertEqual(s.rows("SELECT status FROM v6_goals"), [{"status": "CLOSED"}])

    def test_native_missing_citation_field_list_is_bounded_at_sixteen(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        s = self.enterContext(CloseStudy(directory / "run"))
        lead = s.lead
        root = {"run_id": s.run_id, "thread_id": lead.thread, "lease_id": lead.lease_id}
        for count in (16, 18):
            with self.subTest(count=count):
                # Exercise the real citation check and callback formatting with a large synthetic inventory.
                sources = [f"private-source-{index:02d}" for index in reversed(range(count))]
                registered = {ref: {"private-metric-" + ref} for ref in sources}
                decision = close_decision(["qualitative-ground", *sources])
                params = {"tool": v6_native.DECIDE, "namespace": "gx", "callId": f"bounded-{count}",
                          "threadId": lead.thread, "turnId": lead.turn, "arguments": {"decision": decision}}

                def verify(call, *, pool_id=None, observation=None):
                    return v623_endpoint_use.verify(s.conn, {"task_id": lead.task_id}, root, lead.turn,
                        call["arguments"]["decision"], (registered, {}), closing=True)

                with patch.object(s.roots, "_call", side_effect=verify):
                    response = s.roots._callback(ReceivedMessage(1, {"method": "item/tool/call", "params": params}))
                self.assertFalse(response["success"])
                text = response["contentItems"][0]["text"]
                wire = json.loads(text)
                self.assertEqual(wire["reason"], "endpoint_use_unspecified")
                self.assertEqual(wire["field"], "evidence_refs[1]")
                self.assertEqual(wire.get("missing_fields"), [f"evidence_refs[{i}]" for i in range(1, 17)])
                if count == 16:
                    self.assertNotIn("more_missing_fields", wire)
                else:
                    self.assertEqual(wire["more_missing_fields"], count - 16)
                self.assertNotIn("private-source-", text)
                self.assertNotIn("private-metric-", text)

    def test_single_display_is_received_before_a_cited_close(self):
        directory, (s, assets, _, node, output, worker) = self.measured()
        ref, report, lead, packet = self.report(s, assets, output, worker)
        reading, = report["verified_metrics"]
        self.assertEqual(reading["display"], "49/164 (0.299)")
        preview, = [r for r in packet["packet"]["module_reports"] if r["report_ref"] == ref]
        self.assertIn("49/164", json.dumps(preview["endpoint_rows"], ensure_ascii=False))
        self.assertLessEqual(len(ids.canonical_json(preview).encode()), 512)
        decision = close_decision([ref])
        decision["metric_refs"] = [reading["metric_ref"]]
        prior = s.rows("SELECT job_id,reservation_ref FROM jobs")
        closed = s.call(lead, v6_native.DECIDE, {"decision": decision}, "cites-measurement")
        context = closed["close_context"]
        self.assertEqual(context["used_metric_refs"], [reading["metric_ref"]])
        self.assertIn(reading["metric_ref"], context["received_metric_refs"])
        self.assertNotIn(reading["metric_ref"], context["unread_metric_refs"])
        self.assertEqual(closed, self.exported(directory, s, closed))
        self.assertEqual(s.rows("SELECT job_id,reservation_ref FROM jobs"), prior)
        trace("delivered-use", {"run_id": s.run_id, "job_id": node["job_id"], "output_ref": output,
              "report": ref, "actual_delivery": packet, "used": closed, "external_paid_calls": 0})

    def test_deferred_endpoints_need_successful_lead_read_then_replay_same_close(self):
        directory, s, worker, lead, nodes, ref, report = self.measured_multiple(worker_reads=True)
        packet = actual_packet(s, lead)
        preview, = [r for r in packet["packet"]["module_reports"] if r["report_ref"] == ref]
        references = [reading["metric_ref"] for reading in report["verified_metrics"]]
        self.assertTrue(preview["pending_endpoints"])
        self.assertLess(len(preview.get("endpoint_rows", [])), len(references))
        decision = close_decision([ref])
        decision["metric_refs"] = references
        with self.assertRaises(GxError):
            s.call(lead, v6_native.DECIDE, {"decision": decision}, "cannot-use-worker-read")

        # Start with a real callback for every page but omit successful transport receipts.
        offsets, offset, all_refs = [], 0, set()
        while offset is not None:
            self.assertNotIn(offset, offsets)
            offsets.append(offset)
            page = self.read_page(s, lead, ref, offset, f"undelivered-page-{offset}", acknowledge=False)
            for item in page["endpoint_rows"]:
                matched, = [r for r in references if r.removeprefix("metric_").startswith(item["key"])]
                all_refs.add(matched)
            offset = page["next_endpoint_offset"]
        self.assertEqual(all_refs, set(references))
        self.assertGreaterEqual(len(offsets), 2)
        with self.assertRaises(GxError):
            s.call(lead, v6_native.DECIDE, {"decision": decision}, "cannot-use-lost-reply")

        pages = [self.read_page(s, lead, ref, i, f"read-page-{i}") for i in offsets]
        jobs = s.rows("SELECT job_id,reservation_ref FROM jobs ORDER BY job_id")
        s.__exit__(None, None, None)
        with CloseStudy(directory / "run", reopen=True) as resumed:
            recovered = resumed.next_actor("run")
            self.assertEqual((recovered.thread, recovered.turn), (lead.thread, lead.turn))
            # The Lead chooses only one reading, although every page was delivered.
            decision["metric_refs"] = [references[-1]]
            body = {"decision": decision}
            closed = resumed.call(recovered, v6_native.DECIDE, body, "after-page-delivery")
            self.assertEqual(resumed.call(recovered, v6_native.DECIDE, body, "after-page-delivery"), closed)
            context = closed["close_context"]
            self.assertEqual(set(context["received_metric_refs"]) & set(references), set(references))
            self.assertEqual(context["used_metric_refs"], decision["metric_refs"])
            self.assertFalse(set(context["unread_metric_refs"]) & set(references))
            self.assertEqual(jobs, resumed.rows("SELECT job_id,reservation_ref FROM jobs ORDER BY job_id"))
            self.assertEqual(closed, self.exported(directory, resumed, closed))
            trace("read-and-resume", {"run_id": resumed.run_id, "job_records": jobs, "report_ref": ref,
                  "worker": worker.thread, "lead": lead.thread, "actual_delivery": packet,
                  "confirmed_pages": pages, "close": closed, "replay_identical": True, "external_paid_calls": 0})

    def test_late_observation_then_partial_cited_close_preserves_other_unread_results(self):
        directory, s, _, lead, nodes, ref, report = self.measured_multiple()
        old = actual_packet(s, lead)
        preview, = [r for r in old["packet"]["module_reports"] if r["report_ref"] == ref]
        self.assertGreater(len(preview["endpoint_rows"]), 0)
        citation = ref + "#" + preview["endpoint_rows"][0]["key"]
        decision = close_decision([ref])
        decision.update(metric_refs=[citation], rationale="The conclusion concerns only the cited specimen and mask.")
        prepare = v6_decisions.prepare

        def interleave(*args, **kwargs):
            plan = prepare(*args, **kwargs)
            v6_goal.record_observation(s.conn, s.run_id, s.materials[-1], source="late-operator-note")
            return plan

        with patch.object(v6_decisions, "prepare", interleave), self.assertRaises(StaleRevision) as stale:
            s.call(lead, v6_native.DECIDE, {"decision": decision}, "freshness-race")
        self.assertEqual(stale.exception.details["reason"], "close_context_changed")
        successor = s.next_actor("run")
        current = actual_packet(s, successor)
        offered, = [r for r in current["packet"]["module_reports"] if r["report_ref"] == ref]
        row = offered["endpoint_rows"][0]
        decision["metric_refs"] = [ref + "#" + row["key"]]
        closed = s.call(successor, v6_native.DECIDE, {"decision": decision}, "scoped-conclusion")
        concrete, = [r["metric_ref"] for r in report["verified_metrics"]
                     if r["metric_ref"].removeprefix("metric_").startswith(row["key"])]
        endpoints = closed["endpoint_use"]
        refs = {m["metric_ref"] for m in report["verified_metrics"]}
        self.assertEqual(endpoints["used_metric_refs"], [concrete])
        self.assertTrue(set(endpoints["unread_metric_refs"]) & refs)
        self.assertEqual((set(endpoints["received_metric_refs"]) | set(endpoints["unread_metric_refs"])) & refs, refs)
        self.assertFalse(set(endpoints["received_metric_refs"]) & set(endpoints["unread_metric_refs"]))
        self.assertEqual(closed, self.exported(directory, s, closed))
        trace("late-and-partial", {"run_id": s.run_id, "jobs": nodes, "stale_decision": stale.exception.details,
                                  "actual_old_delivery": old, "actual_new_delivery": current,
                                  "adopted": closed, "external_paid_calls": 0})

    def test_explicit_early_stop_preserves_unread_endpoints(self):
        directory, s, _, lead, nodes, ref, report = self.measured_multiple()
        packet = actual_packet(s, lead)
        decision = close_decision([ref])
        decision.update(stop_reason="UNREAD_EVIDENCE", rationale="Stop before interpreting the deferred endpoints.")
        closed = s.call(lead, v6_native.DECIDE, {"decision": decision}, "stop-unread")
        context = closed["close_context"]
        expected = {m["metric_ref"] for m in report["verified_metrics"]}
        received = set(context["received_metric_refs"]) & expected
        self.assertLess(len(received), len(expected))
        self.assertEqual(set(context["unread_metric_refs"]) & expected, expected - received)
        self.assertEqual(context["used_metric_refs"], [])
        self.assertEqual(context["stop_reason"], "UNREAD_EVIDENCE")
        accepted_events = s.rows("SELECT kind,payload_json FROM events WHERE run_id=? AND ("
                                 "kind='v6.run.close_requested' OR event_id=?) ORDER BY event_id",
                                 s.run_id, closed["event_id"])
        self.assertEqual({e["kind"] for e in accepted_events}, {"v6.run.close_requested", "v6.decision.committed"})
        for event in accepted_events:
            payload = json.loads(event["payload_json"])
            self.assertEqual(payload["endpoint_use"], closed["endpoint_use"])
            self.assertEqual(payload["stop_reason"], "UNREAD_EVIDENCE")
        with self.assertRaises(GxError):
            self.read_page(s, lead, ref, 0, "read-after-close")
        self.assertEqual(closed, self.exported(directory, s, closed))
        trace("explicit-unread", {"run_id": s.run_id, "jobs": nodes, "actual_delivery": packet,
              "report": ref, "closed": closed, "reason": decision["stop_reason"], "external_paid_calls": 0})

    def test_superseded_goal_metric_reference_cannot_authorize_the_new_goal(self):
        from acceptance.v621.test_goal_versions import GoalVersions
        directory, (s, assets, _, _, output, worker) = self.measured()
        ref, report, old, old_packet = self.report(s, assets, output, worker)
        metric = report["verified_metrics"][0]["metric_ref"]
        self.assertEqual(old_packet["packet"]["goal_version"], 1)
        self.read_page(s, old, ref, 0, "old-goal-read")
        GoalVersions().change_goal(s)
        lead = s.next_actor("run")
        new_packet = actual_packet(s, lead)
        self.assertEqual(new_packet["packet"]["goal_version"], 2)
        self.assertNotEqual(old.thread, lead.thread)
        decision = close_decision()
        decision["metric_refs"] = [metric]
        with self.assertRaises(GxError):
            s.call(lead, v6_native.DECIDE, {"decision": decision}, "wrong-goal-basis")
        decision = close_decision()
        decision.update(stop_reason="INSUFFICIENT_DATA", rationale="Current scope has no reviewed measurement.")
        closed = s.call(lead, v6_native.DECIDE, {"decision": decision}, "no-current-evidence")
        self.assertNotIn(metric, closed["close_context"]["received_metric_refs"])
        self.assertEqual(closed["close_context"]["used_metric_refs"], [])
        self.assertEqual(closed, self.exported(directory, s, closed))
        trace("old-goal", {"run_id": s.run_id, "official_prior_goal_brief": old_packet,
              "official_new_goal_brief": new_packet, "closed": closed, "external_paid_calls": 0})


if __name__ == "__main__":
    unittest.main()
