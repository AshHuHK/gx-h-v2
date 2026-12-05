"""The homepage shows each cited qualitative conclusion with its own source."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from gx_core.p0 import research_report, upgrade_flags
from tests.test_wave2_brain_autonomy import _open_wave25_study


class SourcedQualitativeConclusions(unittest.TestCase):
    def exercise(self, text, tool, evidence_table):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = directory / "改线通知.txt"
        source.write_text("服务公告。\n\n" + text + " 下一次改线另行公布。\n", encoding="utf-8")
        other = directory / "意见.txt"
        other.write_text("West Street 成为终点。", encoding="utf-8")
        study = _open_wave25_study(self, input_files=[{"path": str(p), "role": "source"} for p in (source, other)],
                                   extra_spec={"feature_flags": {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: evidence_table}})
        ref, uncited = study.materials
        if tool == "gx_read_source":
            read = study.call(study.lead, tool, {"source_ref": ref, "segment_id": "p2"}, "read")
            self.assertIn(text, read["text"])
        else:
            read = study.call(study.lead, tool, {"ref": ref}, "read")
            self.assertIn(text, read["content"])
        study.call(study.lead, "gx_read_source", {"source_ref": uncited, "segment_id": "p1"}, "read-other")
        # A later Lead seat closes on the original already read within this Goal version.
        from gx_core.p0 import v6_goal
        from tests.test_v62_modules_publication import draft
        first_thread = study.lead.thread
        study.call(study.lead, "gx_decide_revision", {"decision": draft(evidence=[ref])}, "publish")
        v6_goal.record_observation(study.conn, study.run_id, ref, source="next-decision")
        study.next_actor("run")
        self.assertNotEqual(first_thread, study.lead.thread)
        misleading = "West Street 成为终点。"
        unsupported = "输入含 120 条记录。"
        conclusion = text + misleading + unsupported
        receipt = study.call(study.lead, "gx_close_run", {
            "conclusion": conclusion, "evidence_refs": [ref], "stop_reason": "SCIENTIFIC_COMPLETION",
            "unresolved": []}, "close")
        self.assertEqual(receipt["outcome"], "adopted")
        self.assertEqual(receipt["closeout_evidence_record"]["evidence_support"]["support_class"],
                         "literature_or_qualitative_supported")
        study.advance()
        exports = research_report.export(study.conn, study.run_id, directory, {"command": "gx-p0 research"})
        result = json.loads(Path(exports["result"]).read_bytes())
        self.assertEqual(result["goal_status"], "CLOSED")
        decision = result["final_decision"]
        self.assertEqual((decision["formal_summary"], decision["formal_readings"]), ("", []))
        finding, = [r for r in decision["qualitative_findings"] if text in r["quote"]]
        self.assertEqual((finding["source_ref"], finding["source_sha256"]),
                         (ref, hashlib.sha256(source.read_bytes()).hexdigest()))
        self.assertNotIn("statement", finding)
        self.assertEqual(result["report_view"]["claims"], [])
        self.assertEqual(result["report_view"]["interpretation"]["conclusion"], conclusion)
        self.assertTrue(finding["locator"])
        headline = decision["qualitative_summary"]
        self.assertIn(text, headline)
        self.assertIn(ref, headline)
        self.assertEqual(result["grounded_presentation"]["summary"], headline)
        self.assertEqual(result["grounded_presentation"]["core_conclusion"], headline)
        self.assertEqual("evidence_table" in result, evidence_table)
        first, section, analysis = Path(exports["report"]).read_text().partition("## Analysis")
        self.assertTrue(section)
        self.assertIn(finding["quote"], first)
        for note in (misleading, unsupported):
            self.assertNotIn(note, first)
            self.assertIn(note, analysis)

    def test_located_source_passage_on_homepage(self):
        self.exercise("Bay Street 取代 Canal Street。", "gx_read_source", True)

    def test_numbered_name_in_text_attachment_on_homepage(self):
        self.exercise("公交 2 号线改停 Bay Street。", "gx_read_artifact", False)

    def test_previously_reviewed_interpretation_links_its_original_words(self):
        from gx_core.p0 import v6_goal
        from tests.test_v62_modules_publication import Scenario, draft

        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = directory / "route.txt"
        source.write_text("The service now stops at Bay Street instead of Canal Street.", encoding="utf-8")
        statement = "Bay Street 取代 Canal Street。"
        study = self.enterContext(Scenario(directory / "run", spec_updates={
            "research_effort": "deep", "research_modules": ["scholarly_investigation@1"],
            "plugins": ["org.gx.scholarly-sources@1.0.0"], "capabilities": [],
            "evidence_policy": "gx.evidence/6.2.4", "input_files": [{"path": str(source), "role": "literature"}]}))
        ref, = study.materials
        segment = {"source_ref": ref, "segment_id": "p1"}
        read = study.call(study.lead, "gx_read_source", segment, "read")
        extraction = study.call(study.lead, "gx_extract_evidence", dict(
            segment, receipt_id=read["receipt_id"], claim=statement, quote=read["text"],
            direction="supports", applicability="The rerouted bus service.",
            confidence_basis="The transit authority names both stops."), "extract")
        study.call(study.lead, "gx_decide_revision",
                   {"decision": draft(evidence=[extraction["evidence_ref"]])}, "publish")
        v6_goal.record_observation(study.conn, study.run_id, ref, source="review-request")
        lead = study.next_actor("run")
        reread = study.call(lead, "gx_read_source", segment, "reread")
        review = study.call(lead, "gx_review_evidence", {
            "evidence_ref": extraction["evidence_ref"], "receipt_id": reread["receipt_id"],
            "quote_sha256_seen": extraction["quote_sha256"], "verdict": "SUPPORTED",
            "note": "The notice identifies the replacement stop."}, "review")
        self.assertTrue(review["accepted"])
        from acceptance.v622.test_close import close_decision
        decision = close_decision([review["review_ref"]])
        decision["ops"][0]["reason"] = statement
        closed = study.call(lead, "gx_decide_revision", {"decision": decision}, "close")
        self.assertEqual(closed["outcome"], "adopted")
        study.advance()
        exports = research_report.export(study.conn, study.run_id, directory, {"command": "gx-p0 research"})
        view = json.loads(Path(exports["result"]).read_bytes())["report_view"]
        link, = view["claims"]
        self.assertEqual((link["claim"], link["source_ref"], link["record_ref"]),
                         (statement, ref, review["review_ref"]))
        self.assertEqual({entry["quote"] for entry in view["references"]}, {read["text"]})
        self.assertIn(ref, Path(exports["report"]).read_text().partition("## Analysis")[0])

    def test_partial_text_page_and_partial_source_segment_keep_qualifiers(self):
        from gx_core.p0 import v62_sources

        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = directory / "notice.txt"
        fragment = "Bay Street replaces Canal Street."
        # p1.2 and the attachment byte window both start inside the same sentence.
        prefix = "x" * (v62_sources.SEGMENT_BYTES - len(" no evidence that ")) + " no evidence that "
        note = prefix + fragment
        source.write_text(note)
        study = _open_wave25_study(self, input_files=[{"path": str(source), "role": "source"}])
        ref, = study.materials
        seg = study.call(study.lead, "gx_read_source", {"source_ref": ref, "segment_id": "p1.2"}, "read-segment")
        page = study.call(study.lead, "gx_read_artifact", {"ref": ref, "offset": len(prefix)}, "read-page")
        self.assertEqual((seg["text"], page["content"]), (fragment, fragment))
        study.call(study.lead, "gx_close_run", {"conclusion": fragment, "evidence_refs": [ref],
                   "stop_reason": "SCIENTIFIC_COMPLETION", "unresolved": []}, "close")
        study.advance()
        exports = research_report.export(study.conn, study.run_id, directory, {})
        result = json.loads(Path(exports["result"]).read_bytes())
        view = result["report_view"]
        self.assertEqual(view["claims"], [])
        partial = [r for r in view["references"] if r["quote"]]
        self.assertTrue(partial)
        self.assertTrue(all(r["quote"] == fragment and not r["complete_paragraph"] for r in partial))
        self.assertTrue(all(r["range_spec"] for r in partial))
        self.assertIn(fragment, Path(exports["report"]).read_text())
