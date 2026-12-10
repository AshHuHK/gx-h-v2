"""A withdrawal affects endorsement at close; the original remains available to explain it."""
import json
from pathlib import Path
import tempfile
import unittest

from gx_core.p0 import research_report
from gx_core.persistence import store
from tests.test_wave2_brain_autonomy import _open_wave25_study


class SourceRetractionAtClose(unittest.TestCase):
    statement = "Bay Street replaces Canal Street."
    explanation = "The notice was withdrawn due to a scheduling error."

    def open_notice(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        notice = directory / "notice.txt"
        notice.write_text(f"{self.statement}\n\n{self.explanation}\n", encoding="utf-8")
        study = _open_wave25_study(self, input_files=[{"path": str(notice), "role": "source"}])
        ref, = study.materials
        read = study.call(study.lead, "gx_read_source", {"source_ref": ref, "segment_id": "p1"}, "index")
        self.assertEqual(read["text"], self.statement)
        return study, directory, ref

    def close(self, study, *refs):
        receipt = study.call(study.lead, "gx_close_run", {
            "conclusion": self.statement, "evidence_refs": list(refs), "stop_reason": "SCIENTIFIC_COMPLETION",
            "unresolved": []}, "close")
        self.assertEqual(receipt["outcome"], "adopted")
        study.advance()

    def export(self, study, directory):
        paths = research_report.export(study.conn, study.run_id, directory, {"command": "gx-p0 research"})
        report = Path(paths["report"])
        result = Path(paths["result"])
        body = json.loads(result.read_bytes())
        self.assertEqual(body["goal_status"], "CLOSED")
        return body["final_decision"], report.read_text().partition("## Analysis")[0], (report, result)

    def mark_withdrawn(self, study, ref):
        study.conn.execute("UPDATE sources SET retraction_status='RETRACTED' WHERE blob_artifact_ref=?", (ref,))

    def legacy_close(self, study):
        # Simulate an older closed-event payload solely in this private fixture.
        study.conn.execute("""UPDATE events SET payload_json=json_remove(payload_json,'$.retracted_source_refs')
            WHERE kind='v6.run.closed' AND run_id=?""", (study.run_id,))

    def transition(self, study, ref):
        source_id, = study.conn.execute("SELECT source_id FROM sources WHERE blob_artifact_ref=?", (ref,)).fetchone()
        with store.transaction(study.conn):
            store.transition(study.conn, machine="source", subject_id=source_id, to_state="RETRACTED",
                             actor="curator", run_id=study.run_id, reason=self.explanation, bump=False)

    def assert_review(self, decision, heading, ref, at_close, *, at_head=False):
        review, = decision["source_retraction_review"]
        self.assertEqual((review["source_ref"], review["at_close"], review["current"]),
                         (ref, at_close, "RETRACTED"))
        findings = decision.get("qualitative_findings", [])
        self.assertIs(review["eligible"], at_close == "NOT_RETRACTED")
        eligible = at_close == "NOT_RETRACTED" and not at_head
        self.assertEqual([r["source_ref"] for r in findings], [ref] if eligible else [])
        if eligible:
            self.assertIn(self.statement, heading)
        else:
            self.assertNotIn(self.statement, heading)
        self.assertIn(ref, heading)
        self.assertIn("retract", heading.lower())

    def test_preclose_withdrawal_source_only_and_with_attachment(self):
        for add_attachment in (False, True):
            with self.subTest(add_attachment=add_attachment):
                study, directory, ref = self.open_notice()
                self.mark_withdrawn(study, ref)
                read = study.call(study.lead, "gx_read_source", {"source_ref": ref, "segment_id": "p2"}, "explain")
                self.assertEqual((read["text"], read["retraction_status"]), (self.explanation, "RETRACTED"))
                if add_attachment:
                    page = study.call(study.lead, "gx_read_artifact", {"ref": ref}, "attachment")
                    self.assertIn(self.explanation, page["content"])
                self.close(study, ref)
                decision, heading, _ = self.export(study, directory)
                self.assert_review(decision, heading, ref, "RETRACTED")

    def test_postclose_withdrawal_preserves_sealed_export_and_reports_current_status(self):
        study, directory, ref = self.open_notice()
        self.close(study, ref)
        original, _, archives = self.export(study, directory)
        self.assertEqual(original["qualitative_findings"][0]["source_ref"], ref)
        sealed = [path.read_bytes() for path in archives]
        self.mark_withdrawn(study, ref)
        decision, heading, reviewed = self.export(study, directory)
        self.assert_review(decision, heading, ref, "NOT_RETRACTED", at_head=True)
        self.assertNotEqual(reviewed, archives)
        self.assertEqual([path.read_bytes() for path in archives], sealed)
        before = [(path.read_bytes(), path.stat().st_mtime_ns) for path in reviewed]
        _, _, repeated = self.export(study, directory)
        self.assertEqual(repeated, reviewed)
        self.assertEqual([(path.read_bytes(), path.stat().st_mtime_ns) for path in repeated], before)

    def test_same_bytes_at_a_different_source_keep_their_own_status(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        inputs = []
        for name in ("authority.txt", "operator.txt"):
            notice = directory / name
            notice.write_text(self.statement, encoding="utf-8")
            inputs.append({"path": str(notice), "role": "source"})
        study = _open_wave25_study(self, input_files=inputs)
        first, second = study.materials
        self.assertNotEqual(first, second)
        reads = [study.call(study.lead, "gx_read_source", {"source_ref": ref, "segment_id": "p1"}, "read" + ref)
                 for ref in study.materials]
        self.assertEqual(reads[0]["source_sha256"], reads[1]["source_sha256"])
        self.mark_withdrawn(study, first)
        self.close(study, first, second)
        final, heading, _ = self.export(study, directory)
        self.assertEqual([r["source_ref"] for r in final["qualitative_findings"]], [second])
        self.assertEqual([r["source_ref"] for r in final["source_retraction_review"]], [first])
        for ref in (first, second):
            self.assertIn(ref, heading)

    def test_enzyme_extraction_and_its_review_share_source_endorsement(self):
        from acceptance.v622.test_close import close_decision
        from gx_core.artifacts import ArtifactService
        from gx_core.p0 import v6_goal
        from tests.test_v62_modules_publication import Scenario, draft

        paragraph = "The reported value is an initial-rate measurement of the purified enzyme."
        for withdrawn in (False, True):
            with self.subTest(withdrawn=withdrawn):
                directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
                paper = directory / "paper.txt"
                paper.write_text(paragraph, encoding="utf-8")
                study = self.enterContext(Scenario(directory / "run", spec_updates={
                    "research_effort": "deep", "research_modules": ["scholarly_investigation@1"],
                    "plugins": ["org.gx.scholarly-sources@1.0.0"], "capabilities": [],
                    "evidence_policy": "gx.evidence/6.2.4", "input_files": [{"path": str(paper), "role": "literature"}]}))
                ref, = study.materials
                segment = {"source_ref": ref, "segment_id": "p1"}
                read = study.call(study.lead, "gx_read_source", segment, "read")
                extraction = study.call(study.lead, "gx_extract_evidence", dict(
                    segment, receipt_id=read["receipt_id"], claim=paragraph, quote=paragraph, direction="supports",
                    applicability="single_enzyme_initial_rate_kinetics", confidence_basis="The original identifies the assay."),
                    "extract")["evidence_ref"]
                study.call(study.lead, "gx_decide_revision", {"decision": draft(evidence=[extraction])}, "publish")
                v6_goal.record_observation(study.conn, study.run_id, ref, source="review")
                lead = study.next_actor("run")
                reread = study.call(lead, "gx_read_source", segment, "reread")
                review = study.call(lead, "gx_review_evidence", {
                    "evidence_ref": extraction, "receipt_id": reread["receipt_id"], "quote_sha256_seen": read["text_sha256"],
                    "verdict": "SUPPORTED", "note": "The paragraph identifies the preparation and timing."}, "review")["review_ref"]
                decision = close_decision([ref, review])
                decision["ops"][0]["reason"] = paragraph
                receipt = study.call(lead, "gx_decide_revision", {"decision": decision}, "close")
                self.assertEqual(receipt["outcome"], "adopted")
                if withdrawn:
                    self.mark_withdrawn(study, ref)
                study.advance()
                _, heading, (_, result) = self.export(study, directory)
                summary = json.loads(result.read_bytes()).get("enzyme_formal_summary", {})
                credited = {row["evidence_ref"] for row in summary.get("literature_attributions", [])}
                self.assertEqual(credited, set() if withdrawn else {extraction, review})
                self.assertEqual("single-enzyme attribution(s)" in heading, not withdrawn)
                for evidence in (extraction, review):
                    self.assertEqual(ArtifactService(study.conn).read_json(evidence)["source_ref"], ref)

    def test_legacy_current_withdrawal_without_a_date_does_not_backdate_it(self):
        study, directory, ref = self.open_notice()
        self.close(study, ref)
        self.legacy_close(study)
        self.mark_withdrawn(study, ref)
        study.conn.execute("UPDATE sources SET retraction_checked_at=? WHERE blob_artifact_ref=?",
                           ("2000-01-01T00:00:00Z", ref))
        decision, heading, _ = self.export(study, directory)
        self.assert_review(decision, heading, ref, "UNKNOWN")
        self.assertIn("status at close cannot be determined", heading.lower())

    def test_legacy_source_lifecycle_event_dates_withdrawal_on_both_sides(self):
        for when in ("before", "after"):
            with self.subTest(when=when):
                study, directory, ref = self.open_notice()
                if when == "before":
                    self.transition(study, ref)
                self.close(study, ref)
                self.legacy_close(study)
                if when == "after":
                    self.transition(study, ref)
                self.mark_withdrawn(study, ref)
                decision, heading, _ = self.export(study, directory)
                self.assert_review(decision, heading, ref, "RETRACTED" if when == "before" else "NOT_RETRACTED",
                                   at_head=when == "after")

    def test_source_endorsement_reuses_supplied_queries_identically(self):
        from unittest.mock import patch
        from gx_core.p0 import v621_policy, v62_sources

        study, directory, ref = self.open_notice()
        self.close(study, ref)
        close = research_report.completed_close(study.conn, study.run_id)
        version = v621_policy.pinned(study.conn, study.run_id)
        self.mark_withdrawn(study, ref)
        head_seq = v62_sources.head_seq(study.conn)

        baseline = v62_sources.source_endorsement(study.conn, study.run_id, close["closed_event"], ref, as_of_seq=head_seq)
        at_close_q = v62_sources.EvidenceQuery(study.conn, study.run_id, close["closed_event"], version, "LEAD")
        head_q = v62_sources.EvidenceQuery(study.conn, study.run_id, head_seq, version, "LEAD")
        reused = v62_sources.source_endorsement(
            study.conn, study.run_id, close["closed_event"], ref, as_of_seq=head_seq,
            at_close_query=at_close_q, current_query=head_q,
        )
        self.assertEqual(reused, baseline)
        self.assertIn(ref, at_close_q._nodes)
        self.assertIn(ref, head_q._nodes)

        real_cls = v62_sources.EvidenceQuery
        created = []
        def tracking_query(*args, **kwargs):
            q = real_cls(*args, **kwargs)
            created.append(q)
            return q

        with patch.object(v62_sources, "EvidenceQuery", side_effect=tracking_query):
            self.export(study, directory)
        # Export creates head + close queries once, rather than per-source inside source_endorsement loops.
        self.assertLessEqual(len(created), 4)
