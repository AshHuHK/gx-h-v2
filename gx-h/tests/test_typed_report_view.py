"""One typed, independently attributed view reaches both exported files."""
import json
from pathlib import Path
import tempfile
import unittest

from gx_core.p0 import research_report
from tests.test_wave2_brain_autonomy import _open_wave25_study


class TypedReportExport(unittest.TestCase):
    def export_notice(self, conclusion, notice):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        original = work / "notice.txt"
        original.write_text(notice)
        study = _open_wave25_study(self, input_files=[{"path": str(original), "role": "source"}])
        ref, = study.materials
        study.call(study.lead, "gx_read_source", {"source_ref": ref, "segment_id": "p1"}, "read")
        receipt = study.call(study.lead, "gx_close_run", {"conclusion": conclusion,
            "evidence_refs": [ref], "stop_reason": "SCIENTIFIC_COMPLETION", "unresolved": []}, "close")
        self.assertEqual(receipt["outcome"], "adopted")
        study.advance()
        paths = research_report.export(study.conn, study.run_id, work, {})
        return Path(paths["result"]), Path(paths["report"]), ref

    def test_interpretation_and_background_have_no_implicit_claim_links(self):
        original = "The bridge is closed."
        conclusion = "The bridge is closed. About 120 passengers are affected. The estimate covers weekends only."
        output, report, ref = self.export_notice(conclusion, original)
        data = json.loads(output.read_bytes())
        view = data["report_view"]
        self.assertEqual(view["interpretation"]["conclusion"], conclusion)
        self.assertEqual(view["claims"], [])
        self.assertFalse(view["metrics"])
        self.assertFalse(view["material_counts"])
        source, = view["references"]
        self.assertEqual((source["source_ref"], source["quote"]), (ref, original))
        text = report.read_text()
        self.assertIn(conclusion, text)
        self.assertIn(source["source_sha256"], text)
        self.assertNotIn("120 passengers", text.partition("## Analysis")[0])

    def test_validate_files_detects_visible_qualifier_loss(self):
        notice = "The price fell. The discount applies only on weekends."
        output, report, _ = self.export_notice("A discount was announced.", notice)
        from gx_core.p0.report_view import ReportView, verify_export
        view = ReportView.from_document(json.loads(output.read_bytes()))
        report.write_text(report.read_text().replace("The discount applies only on weekends.", ""))
        with self.assertRaises(ValueError):
            verify_export(view, output, report)

    def test_quoted_and_paraphrased_notices_keep_both_authors_and_all_qualifiers(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        notices = ["The bridge is closed.", "Buses stop at Bay Street on weekends only."]
        for index, text in enumerate(notices):
            (work / f"notice-{index}.txt").write_text(text)
        study = _open_wave25_study(self, input_files=[
            {"path": str(work / f"notice-{index}.txt"), "role": "source"}
            for index in range(len(notices))])
        for index, ref in enumerate(study.materials):
            study.call(study.lead, "gx_read_source", {"source_ref": ref, "segment_id": "p1"}, f"read-{index}")
        conclusion = "The bridge is closed. Only weekend services divert to Bay Street."
        close = study.call(study.lead, "gx_close_run", {"conclusion": conclusion,
            "evidence_refs": study.materials, "stop_reason": "SCIENTIFIC_COMPLETION", "unresolved": []}, "close")
        self.assertEqual(close["outcome"], "adopted")
        study.advance()
        paths = research_report.export(study.conn, study.run_id, work, {})
        view = json.loads(Path(paths["result"]).read_bytes())["report_view"]
        self.assertEqual(view["interpretation"]["conclusion"], conclusion)
        self.assertEqual(view["claims"], [])
        self.assertEqual({r["source_ref"]: r["quote"] for r in view["references"]}, dict(zip(study.materials, notices)))
        report = Path(paths["report"]).read_text()
        from gx_core.p0.research_page import page
        regions = {}
        self.assertEqual(page(json.loads(Path(paths["result"]).read_bytes()), regions=regions), report)
        self.assertIn(conclusion, report[slice(*regions["lead"])])
        sources = report[slice(*regions["sources"])]
        self.assertTrue(all(text in sources for text in notices))
        self.assertNotIn("Only weekend services divert", sources)

    def test_verified_files_detect_missing_chain_status_or_source_on_the_observation_row(self):
        from .test_host_closure_chain_identity import HostClosureChainIdentity
        from gx_core.p0.report_view import ReportView, verify_export
        fixture = HostClosureChainIdentity()
        self.addCleanup(fixture.doCleanups)
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        study, output, _, _ = fixture.settled_measurement(work, "A", "Z")
        result, original = fixture.close_measurement(study, work, output, study.next_actor("run"))
        view = ReportView.from_document(result)
        directory = work / "research" / study.run_id
        report = directory / "REPORT.md"
        line, = (r for r in original.splitlines() if "| closure_distance_angstrom |" in r)
        for term in ("**UNASSESSED**", output["artifact_ref"], "label_asym_id=Z"):
            with self.subTest(term=term):
                self.assertIn(term, line)
                report.write_text(original.replace(line, line.replace(term, "")))
                with self.assertRaisesRegex(ValueError, "Measurement closure_distance_angstrom"):
                    verify_export(view, directory / "result.json", report)

    def test_fixed_close_cursor_replays_identical_files_after_a_withdrawal(self):
        from tests.test_source_retraction_at_close import SourceRetractionAtClose
        fixture = SourceRetractionAtClose()
        self.addCleanup(fixture.doCleanups)
        study, directory, ref = fixture.open_notice()
        fixture.close(study, ref)
        close = research_report.completed_close(study.conn, study.run_id)["closed_event"]
        def rendered(destination, **kwargs):
            outputs = research_report.export(study.conn, study.run_id, destination, {}, **kwargs)
            return {f: Path(outputs[f]).read_bytes() for f in ("result", "report")}
        frozen = rendered(directory / "before", as_of_seq=close)
        fixture.transition(study, ref)
        fixture.mark_withdrawn(study, ref)
        self.assertEqual(rendered(directory / "fresh", as_of_seq=close), frozen)
        self.assertEqual(rendered(directory / "before", as_of_seq=close), frozen)
        review = rendered(directory / "fresh")
        decision = json.loads(review["result"])["final_decision"]
        self.assertEqual(decision["source_retraction_review"][0]["current"], "RETRACTED")
        self.assertFalse(decision.get("qualitative_findings"))

    def test_changed_sealed_markdown_preserves_both_archive_and_prior_review(self):
        from tests.test_source_retraction_at_close import SourceRetractionAtClose
        fixture = SourceRetractionAtClose()
        self.addCleanup(fixture.doCleanups)
        study, directory, ref = fixture.open_notice()
        fixture.close(study, ref)
        seq = research_report.completed_close(study.conn, study.run_id)["closed_event"]
        def export():
            files = research_report.export(study.conn, study.run_id, directory, {}, as_of_seq=seq)
            return Path(files["report"]), Path(files["result"]).read_bytes()
        first, original_data = export()
        expected = first.read_bytes()
        first.write_bytes(b"Archived template from the original renderer.\n")
        review, same_data = export()
        self.assertEqual(same_data, original_data)
        self.assertEqual(review.read_bytes(), expected)
        review.write_bytes(b"A different archived template.\n")
        later, same_data = export()
        self.assertEqual(same_data, original_data)
        self.assertEqual(len({first, review, later}), 3)
        self.assertEqual(later.read_bytes(), expected)
        self.assertEqual(first.read_bytes(), b"Archived template from the original renderer.\n")
        self.assertEqual(review.read_bytes(), b"A different archived template.\n")
        self.assertEqual(export()[0], later)

    def test_persisted_measurement_binds_candidate_cutoff_and_original_on_the_same_row(self):
        from gx_core.p0.report_view import ReportView, verify_export
        from .test_track26_optional_pose import FrozenPoseTests, POSE

        fixture = FrozenPoseTests()
        self.addCleanup(fixture.doCleanups)
        data, original_page, _ = fixture.study("verify frozen report columns", True)
        view = ReportView.from_document(data)
        subject = "above"
        row, = [r for r in data["evidence_table"]["rows"] if r["candidate"] == subject and r["metric_id"] == POSE]
        lines = original_page.splitlines()
        idx, = [i for i, line in enumerate(lines) if line.startswith(f"| {subject} |") and f"| {POSE} |" in line]
        cells = lines[idx][2:-2].split(" | ")
        self.assertEqual(len(cells), 8)
        self.assertEqual(cells[0], subject)
        self.assertIn(f"{row['operator']} {row['threshold']} ", cells[5])
        self.assertIn(row["source_artifact_ref"], cells[7])
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        result, report = directory / "result.json", directory / "REPORT.md"
        result.write_text(json.dumps(data, ensure_ascii=False))
        report.write_text(original_page)
        verify_export(view, result, report)
        for column, wrong in ((0, "unrelated-entity"), (5, f"{row['operator']} 999 {row['unit']}"),
                              (7, "another-original")):
            with self.subTest(column=column):
                altered = list(cells)
                altered[column] = wrong
                report.write_text(original_page.replace(lines[idx], "| " + " | ".join(altered) + " |", 1))
                with self.assertRaisesRegex(ValueError, "Measurement " + POSE):
                    verify_export(view, result, report)
        report.write_text(original_page)
        verify_export(view, result, report)

    def test_adopted_module_report_retains_its_numeric_publication_event(self):
        from acceptance.v62a.interleavings_fixture import draft
        from gx_core.p0 import v6_goal, v6_native
        from tests.test_wave2_brain_autonomy import _open_adhoc_module

        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = work / "notice.txt"
        source.write_text("The bridge reopened.")
        study = _open_wave25_study(self, input_files=[{"path": str(source), "role": "source"}])
        ref, = study.materials
        module = _open_adhoc_module(study, "review", inputs=[ref])
        worker = study.next_actor(module["scope"])
        study.call(worker, "gx_read_artifact", {"ref": ref}, "read")
        study.call(study.lead, v6_native.DECIDE, {"decision": draft()}, "wait")
        report_ref = study.report(worker, ref, "report", text="The notice was reviewed.")["report_ref"]
        lead = study.next_actor("run")
        study.call(lead, "gx_read_artifact", {"ref": report_ref}, "receive-report")
        adoption = study.call(lead, v6_native.DECIDE, {"decision": draft(evidence=[report_ref])}, "cite-report")
        v6_goal.record_observation(study.conn, study.run_id, ref, source="recheck")
        lead = study.next_actor("run")
        study.call(lead, "gx_close_run", {"conclusion": "Review complete.", "evidence_refs": [ref],
                                          "stop_reason": "SCIENTIFIC_COMPLETION", "unresolved": []}, "close")
        study.advance()
        files = research_report.export(study.conn, study.run_id, study.state, {})
        result = json.loads(Path(files["result"]).read_bytes())
        action, = [a for a in result["post_read_actions"] if a["decision_ref"] == adoption["decision_ref"]]
        handoff, = [h for h in result["routes"]["handoffs"] if h.get("decision_ref") == adoption["decision_ref"]]
        event = handoff["published_event"]
        self.assertIs(type(event), int)
        self.assertEqual(action["report_events"], [event])
        self.assertEqual(action["report_statuses"], {str(event): handoff["status"]})
        self.assertIn(str(event), Path(files["report"]).read_text())
