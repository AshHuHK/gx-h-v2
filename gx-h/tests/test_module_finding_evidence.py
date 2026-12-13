"""Keep numerical prose as authored and escalate incorrect formal measurement bindings."""
import json
from functools import partial
from pathlib import Path
import tempfile
import unittest

from acceptance.v622 import test_report_retries as retries, test_reports
from acceptance.v622.test_close import close_decision
from acceptance.v62a.interleavings_fixture import Scenario, draft
from gx_core.artifacts import ArtifactService
from gx_core.p0 import research_report, v621_metrics, v621_policy, v62_lead, v62_reports


class ModuleFindingEvidence(unittest.TestCase):
    def test_unverified_numbers_and_proposed_conditions_are_free_prose(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # Suffix conversion belongs to template /1. test_atomic_metric_slots covers /2.
        policy = v621_policy.V623
        study, assets, _, _, output, worker = test_reports.ReportEvidence.measured_output(
            self, work, evidence_policy=policy, historical_replay=True)
        self.assertEqual(v621_metrics.writing_renderer(policy), v621_metrics.SUFFIX_TEMPLATE)
        plan = "下次拟测 1.23 nM"
        prose = "Measured binding 99.7% at 1.23 nM with 42.5 kcal/mol."
        from gx_core.errors import SchemaInvalid
        for suffix in ("nM", "nm", "nm²"):
            with self.subTest(suffix=suffix), self.assertRaisesRegex(SchemaInvalid, "different unit"):
                study.report(worker, output, "bad-" + suffix, text="Coverage {{metric:coverage}} " + suffix)
        receipt = study.report(worker, output, findings=[{"text": prose, "source_refs": [output]},
            {"text": "Coverage {{metric:coverage}}. " + plan, "source_refs": [output]}], gaps=[prose],
            next_steps=[plan])
        record = assets.read_json(receipt["report_ref"])
        metric, = record["verified_metrics"]
        self.assertEqual((metric["artifact_ref"], metric["unit"], metric["display"]),
                         (output, "1", "49/164 (0.299)"))
        self.assertEqual(record["qualitative_notes"]["status"], "UNVERIFIED")
        self.assertIn(prose, [row["text"] for row in record["qualitative_notes"]["findings"]])
        self.assertIn(plan, record["next_steps"])
        self.assertNotIn("99.7", json.dumps(record["findings"]))
        render = partial(v621_metrics.render_accepted_text, policy=policy)
        for text in (" in the cohort", " at baseline", " as reported"):
            self.assertEqual(render("{{metric:coverage}}" + text, [metric]),
                             metric["display"] + text)
        length = {**metric, "metric_id":"length", "unit":"nm", "raw_value":"1", "display":"1 nm"}
        self.assertIn("Unresolved metric", render("{{metric:length}} nm²", [length]))
        self.assertEqual(render("{{metric:length}} nm", [length]), "1 nm")
        self.assertIn("Unresolved metric", render("{{metric:coverage}} nanomolar.", [metric]))
        self.assertEqual(render("{{metric:length}} centimeter.", [length]),
                         "0.0000001 centimeter.")
        self.assertFalse(study.rows("SELECT 1 FROM p0_product_repairs"))

    def test_misbound_finding_retries_then_delivers_sanitized_partial_and_closes(self):
        scope, ref = retries.ReportRetries.study(self)
        payload = retries.ReportRetries.good(ref)
        assertion = "{{metric:coverage|display=99.7 nM}}"
        payload["findings"][0]["text"] = "Coverage: " + assertion
        with Scenario(self.path, reopen=True) as s:
            worker = s.next_actor(scope)
            attempts, = s.conn.execute("SELECT max_attempts FROM tasks WHERE task_id=?", (worker.task_id,)).fetchone()
            for attempt in range(attempts):
                if attempt:
                    worker = s.next_actor(scope)
                reply = retries.send(s, worker, "bad-finding", payload)
                self.assertEqual((reply["failure_count"], reply["category"], reply["pointer"]),
                                 (1, "module_report_structure", "/findings/0/text"))
                self.assertIn(assertion, reply["error"])
                self.assertEqual(retries.send(s, worker, "bad-finding", payload), reply)
                self.assertIsNone(retries.send(s, worker, "last", payload))
        with Scenario(self.path, reopen=True) as s:
            s.advance()
            s.advance()
            receipt = json.loads(s.rows("SELECT receipt_json FROM v62_module_reports")[0]["receipt_json"])
            self.assertEqual(receipt["status"], "PARTIAL")
            self.assertIn(ref, receipt["source_refs"])
            self.assertEqual(len(s.rows("SELECT job_id FROM jobs")), 1)
            report_ref = receipt["report_ref"]
            report = ArtifactService(s.conn).read_json(report_ref)
            rejected = report["partial_handoff"]["rejection_escalation"]["rejections"]
            self.assertEqual(len(rejected), 2 * attempts)
            for item in rejected:
                _, row_id, thread, turn, call = item["raw_attempt_receipt_ref"].split(":", 4)
                raw, = s.rows("SELECT response_json FROM p0_product_repairs WHERE rowid=? AND thread_id=? "
                              "AND turn_id=? AND call_id=?", int(row_id), thread, turn, call)
                self.assertIn(assertion, json.loads(raw["response_json"])["error"])
                self.assertNotIn("error", item)
            actor = s.next_actor("run")
            brief = s.brief(actor)
            if report_ref not in brief["evidence_refs"]:
                s.call(actor, "gx_decide_revision", {"decision": draft()}, "await-handback")
                actor = s.next_actor("run")
                brief = s.brief(actor)
            self.assertTrue({ref, report_ref} <= set(brief["evidence_refs"]))
            _, compact = v62_lead.deliver(s.conn, brief, limit=2048)
            for obj in (report, v62_reports.subagent_rejection_escalations(s.conn, s.run_id), brief, compact):
                self.assertNotIn("99.7", json.dumps(obj))
            decision = close_decision([report_ref, ref])
            decision.update(stop_reason="INSUFFICIENT_DATA", rationale="The retained coverage does not measure binding.")
            closed = s.call(actor, "gx_decide_revision", {"decision": decision}, "close")
            self.assertTrue(closed["decision_ref"])
            s.advance()
            self.assertEqual(s.rows("SELECT status FROM v6_goals WHERE run_id=?", s.run_id)[0]["status"], "CLOSED")
            self.assertEqual(s.rows("SELECT status FROM runs WHERE run_id=?", s.run_id)[0]["status"], "STOPPED")
            paths = research_report.export(s.conn, s.run_id, s.state, {})
            result = json.loads(Path(paths["result"]).read_bytes())
            markdown = Path(paths["report"]).read_text()
            self.assertIn("report_view", result)
            self.assertIn(report_ref, json.dumps(result))
            self.assertIn(report_ref, markdown)
            self.assertNotIn("99.7 nM", markdown)
            self.assertNotIn("99.7 nM", json.dumps(result["report_view"]))
