"""Exercise module publication, from typed original reads to the signed report."""
from pathlib import Path
import tempfile
import unittest

from gx_core.artifacts import ArtifactService
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.p0 import v621_metrics
from tests.test_wave2_brain_autonomy import _open_adhoc_module, _open_wave25_study


class ReportIdentifiers(unittest.TestCase):
    def study(self, *, confirm_reads=True):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        paths = [work / "paper.txt", work / "second.txt"]
        for path, body in zip(paths, ["arXiv 1710.05832 · DOI 10.1103/PhysRevLett.119.161101. "
                                      "The original study recruited 42 volunteers.\n\n"
                                      "A separate measurement at 3.000 angstroms used 99 labels.",
                                      "A separate study recruited 18 volunteers."]):
            path.write_text(body)
        study = _open_wave25_study(self, confirm_reads=confirm_reads,
                                   input_files=[{"role": "material", "path": str(p)} for p in paths])
        module = _open_adhoc_module(study, "literature", inputs=study.materials)
        return study, study.next_actor(module["scope"])

    def test_identifiers_are_single_lexemes_in_signed_report(self):
        study, worker = self.study()
        source = study.materials[0]
        study.call(worker, "gx_read_source", {"source_ref": source, "segment_id": "p1"}, "read")
        labels = ["1710.05832", "arXiv:1710.05832", "arXiv:2401.12345v2", "EC 3.1.1.74",
                  "9HGD", "6EQE", "1QYS", "v2.1.0", "0.169.0", "P12345"]
        notes = ["Referenced entry " + label + "." for label in labels]
        for note in notes:
            with self.subTest(note=note):
                self.assertEqual(v621_metrics._render(note, []), note)
        notes.append("论文《Binary Neutron Star Inspiral》，arXiv:1710.05832，DOI 10.1103/PhysRevLett.119.161101。")
        receipt = study.report(worker, source, findings=[{"text": text, "source_refs": [source]} for text in notes])
        report = ArtifactService(study.conn).read_json(receipt["report_ref"])
        self.assertEqual([row["text"] for row in report["findings"]], notes)
        self.assertEqual(report["verified_metrics"], [])
        self.assertEqual(report["formal_readings"], [])

    def test_produced_read_alone_does_not_ground_document_paraphrase(self):
        study, worker = self.study(confirm_reads=False)
        paper = study.materials[0]
        study.call(worker, "gx_read_source", {"source_ref": paper, "segment_id": "p1"}, "produced")
        with self.assertRaises(SchemaInvalid):
            study.report(worker, paper, text="The paper enrolled 42 people.")

    def test_inline_quote_and_paraphrase_preserve_separate_attribution(self):
        study, worker = self.study()
        paper = study.materials[0]
        read = study.call(worker, "gx_read_source", {"source_ref": paper, "segment_id": "p1"}, "read")
        study.call(worker, "gx_read_source", {"source_ref": paper, "segment_id": "p2"}, "read-other-paragraph")
        quote = "arXiv 1710.05832"
        extracted = study.call(worker, "gx_extract_evidence", {
            "source_ref": paper, "segment_id": "p1", "receipt_id": read["receipt_id"], "quote": quote,
            "claim": "The document identifies the archive entry.", "direction": "supports",
            "applicability": "Document identity", "confidence_basis": "Identifier in the supplied original.",
        }, "extract")
        note = 'The paper states "' + quote + '". The authors enrolled 42 participants.'
        finding = {"text": note, "source_refs": [paper, extracted["evidence_ref"]]}
        for i, text in enumerate(["GX measured 3.000 angstroms.", note.replace("42", "99")]):
            with self.subTest(text=text), self.assertRaises(SchemaInvalid):
                study.report(worker, paper, "unbound-context-" + str(i), findings=[{**finding, "text": text}])
        with self.assertRaises(SchemaInvalid):
            study.report(worker, paper, "unbound-measurement", text="GX measured 3.000 angstroms.")
        receipt = study.report(worker, paper, findings=[finding])
        bundle = ArtifactService(study.conn).read_json(receipt["report_ref"])
        self.assertEqual(bundle["findings"][0]["text"], note)
        citation, = bundle["source_quotations"]
        self.assertEqual(note[slice(*citation["finding_span"])], quote)
        self.assertEqual(bundle["verified_metrics"], [])

    def test_local_observations_and_document_paraphrases_use_their_own_sources(self):
        study, worker = self.study()
        paper, other = study.materials
        study.call(worker, "gx_read_source", {"source_ref": paper, "segment_id": "p1"}, "read-paper")
        failures = ["RMSD = 1.85 Å", "活性提升 3.2 倍", "结合能 -8.4 kcal/mol", "EC50 = 20 nM",
                    "RMSD = 42 Å", "候选活性提升 42 倍", "候选活性提升 42%", "Activity increased 42 fold."]
        for i, text in enumerate(failures):
            with self.subTest(text=text), self.assertRaises(SchemaInvalid):
                study.report(worker, paper, "unbound-" + str(i), text=text)
        with self.assertRaises(SchemaInvalid):
            study.report(worker, paper, "metric-tag", text="RMSD = {{metric:rmsd}}")
        with self.assertRaises(SchemaInvalid):
            study.report(worker, paper, "metric-selector", findings=[],
                         metric_refs=[{"artifact_ref": paper, "metric_id": "rmsd"}])
        with self.assertRaises(ScopeDenied):
            study.report(worker, other, "grant-only", text="The second paper enrolled 18.")
        study.call(worker, "gx_read_source", {"source_ref": other, "segment_id": "p1"}, "read-other")
        with self.assertRaises(SchemaInvalid):
            study.report(worker, other, "top-level-only", text="This study enrolled 42.",
                         artifact_refs=[other, paper])
        note = "The authors describe a cohort of 42 volunteers."
        receipt = study.report(worker, paper, "paraphrase", text=note)
        report = ArtifactService(study.conn).read_json(receipt["report_ref"])
        self.assertEqual(report["findings"], [{"source_refs": [paper], "text": note,
                                              "evidence_status": "UNVERIFIED"}])
        self.assertEqual(report["verified_metrics"], [])
        self.assertEqual(report["formal_readings"], [])

    def test_identifiers_adjacent_to_a_real_value_only_exempt_the_identifier(self):
        for text in ("9HGD RMSD = 1.85 Å", "arXiv:2401.12345v2 yielded -8.4 kcal/mol",
                     "EC 3.1.1.74 活性提升 3.2 倍", "v2.1.0 EC50 = 20 nM", "RMSD = 1710.05832 Å"):
            with self.subTest(text=text), self.assertRaises(SchemaInvalid):
                v621_metrics._render(text, [])

    def test_named_job_output_cannot_take_a_narrative_value_as_its_metric(self):
        from acceptance.v622.test_reports import ReportEvidence

        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        study, assets, _, _, output, worker = ReportEvidence.measured_output(self, work)
        with self.assertRaises(SchemaInvalid):
            study.report(worker, output, "bad-value", text="Coverage {{metric:coverage|display=1.85 Å}}.")
        with self.assertRaises(SchemaInvalid):
            study.report(worker, output, "bad-unit", text="Coverage {{metric:coverage|unit=nM}}.")
        receipt = study.report(worker, output, "bound-reading", text="Coverage {{metric:coverage}}.")
        bundle = assets.read_json(receipt["report_ref"])
        metric, = bundle["verified_metrics"]
        self.assertEqual((metric["artifact_ref"], metric["metric_id"], metric["display"]),
                         (output, "coverage", "49/164 (0.299)"))
