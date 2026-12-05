"""Closing interpretations, sealed paragraphs and measurements share the same homepage."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from acceptance.v622 import test_reports as fixtures
from acceptance.v622 import test_close as close_fixture
from acceptance.v623 import test_close_metrics as endpoints
from acceptance.v62a.interleavings_fixture import PRODUCT
from gx_core import contracts
from gx_core.artifacts import ArtifactService
from gx_core.p0 import research_report, upgrade_flags, v6_native
from tests.test_wave2_brain_autonomy import _open_wave25_study
from tests.scripted_read_transport import ConfirmedCloseStudy


class ReportParagraphProjection(unittest.TestCase):
    def test_conditional_passage_and_multibyte_byte_window(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = directory / "notice.txt"
        prefix = "线路通告🚏。\r\n\r\n".encode()
        lead_words = "Bay Street replaces Canal Street at 8 a.m."
        paragraph = lead_words + " only if the strike occurs. The strike was canceled. 通告完毕🚏。"
        raw = prefix + paragraph.encode() + b"\r\n"
        source.write_bytes(raw)
        for tool in ("gx_read_source", "gx_read_artifact"):
            with self.subTest(tool=tool):
                study = _open_wave25_study(self, input_files=[{"path": str(source), "role": "source"}])
                ref, = study.materials
                if tool == "gx_read_source":
                    study.call(study.lead, tool, {"source_ref": ref, "segment_id": "p2"}, "read")
                else:
                    offset, windows = len(prefix), []
                    limits = {**contracts.response_limits(), "max_response_bytes": 34}
                    with patch.object(contracts, "response_limits", return_value=limits):
                        while offset is not None:
                            page = study.call(study.lead, tool, {"ref": ref, "offset": offset}, f"read-{offset}")
                            windows.append(page["content"])
                            offset = page["metadata"]["next_offset"]
                    self.assertGreater(len(windows), 1)
                    self.assertEqual("".join(windows), paragraph + "\r\n")
                study.call(study.lead, "gx_close_run", {"conclusion": lead_words, "evidence_refs": [ref],
                           "stop_reason": "SCIENTIFIC_COMPLETION", "unresolved": []}, "close")
                study.advance()
                paths = research_report.export(study.conn, study.run_id, directory, {})
                result = json.loads(Path(paths["result"]).read_bytes())
                finding, = result["final_decision"]["qualitative_findings"]
                self.assertEqual(finding["quote"], paragraph)
                self.assertEqual(result["report_view"]["interpretation"]["conclusion"], lead_words)
                self.assertEqual(result["report_view"]["claims"], [])
                self.assertNotIn("statement", finding)
                self.assertEqual(finding["attribution"], "delivered_original")
                self.assertEqual(finding["source_sha256"], hashlib.sha256(raw).hexdigest())
                if tool == "gx_read_artifact":
                    self.assertEqual(finding["locator"], f"p2 · read bytes [{len(prefix)},{len(raw)})")
                front = Path(paths["report"]).read_text().partition("## Analysis")[0]
                self.assertIn("Lead interpretation", Path(paths["report"]).read_text())
                for text in ("Original passage", paragraph, ref):
                    self.assertIn(text, front)

    def test_joint_closing_citations_keep_each_original_with_its_author(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        papers = ["The city moved the stop to Bay Street.", "The Canal Street sign has been taken down."]
        paths = [directory / f"notice-{n}.txt" for n in range(len(papers))]
        for path, excerpt in zip(paths, papers):
            path.write_text(excerpt)
        study = _open_wave25_study(self, input_files=[{"path": str(path), "role": "source"} for path in paths])
        for i, ref in enumerate(study.materials):
            study.call(study.lead, "gx_read_source", {"source_ref": ref, "segment_id": "p1"}, f"read-{i}")
        interpretation = "Commuters should use the replacement stop."
        study.call(study.lead, "gx_close_run", {"conclusion": interpretation, "evidence_refs": study.materials,
                   "stop_reason": "SCIENTIFIC_COMPLETION", "unresolved": []}, "close")
        study.advance()
        paths = research_report.export(study.conn, study.run_id, directory, {})
        final = json.loads(Path(paths["result"]).read_bytes())["final_decision"]
        self.assertEqual({r["source_ref"]: r["quote"] for r in final["qualitative_findings"]},
                         dict(zip(study.materials, papers)))
        self.assertNotIn(interpretation, final["qualitative_summary"])
        self.assertEqual(final["rendered"]["reason"], interpretation)
        self.assertEqual(json.loads(Path(paths["result"]).read_bytes())["report_view"]["claims"], [])
        self.assertTrue(all(t in Path(paths["report"]).read_text().partition("## Analysis")[0] for t in papers))

    def test_domain_homepages_show_inventory_once_with_or_without_a_qualitative_finding(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        inventory = directory / "records.json"
        inventory.write_text(json.dumps([{}] * 119))
        article = directory / "original.txt"
        excerpt = "The purified preparation was measured at the initial timepoint."
        article.write_text(excerpt)
        inputs = [{"role": "source", "path": str(article)}, {"role": "material", "path": str(inventory)}]
        for enzyme in (False, True):
            for cite_article in (False, True):
                with self.subTest(enzyme=enzyme, cite_article=cite_article):
                    study = _open_wave25_study(self, input_files=inputs, extra_spec={"feature_flags": {
                        upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: not enzyme}})
                    source, data = study.materials
                    read = study.call(study.lead, "gx_read_source", {"source_ref": source, "segment_id": "p1"}, "read")
                    if enzyme:
                        study.call(study.lead, "gx_extract_evidence", {
                            "source_ref": source, "segment_id": "p1", "receipt_id": read["receipt_id"],
                            "quote": excerpt, "claim": "The preparation has a reported initial rate.",
                            "direction": "supports", "applicability": "single_enzyme_initial_rate_kinetics",
                            "confidence_basis": "The archived report names the preparation and timing."}, "extract")
                    else:
                        ArtifactService(study.conn).publish_bytes(
                            namespace=study.run_id, rel_path="cohort.json", run_id=study.run_id, kind="json_report",
                            data=json.dumps({"candidates": [{"candidate_id": "S1", "structure": {"path": "s1.cif"}}]}),
                            actor="test", provenance={})
                    study.call(study.lead, "gx_read_artifact", {"ref": data}, "count")
                    study.call(study.lead, "gx_close_run", {"conclusion": excerpt if cite_article else "Inventory completed.",
                               "evidence_refs": [source, data] if cite_article else [data],
                               "stop_reason": "SCIENTIFIC_COMPLETION", "unresolved": []}, "close")
                    study.advance()
                    paths = research_report.export(study.conn, study.run_id, directory, {})
                    result = json.loads(Path(paths["result"]).read_bytes())
                    decision = result["final_decision"]
                    self.assertEqual("enzyme_formal_summary" in result, enzyme)
                    self.assertEqual(bool(result.get("grounded_presentation", {}).get("grounded_from_evidence_table")), not enzyme)
                    self.assertEqual("qualitative_findings" in decision, cite_article)
                    summary = result["source_inventory_summary"]
                    self.assertEqual(result["source_record_counts"], {data: 119})
                    front = Path(paths["report"]).read_text().split("## ", 1)[0]
                    self.assertEqual(front.count(summary), 1)
                    self.assertEqual(decision.get("homepage_summary", decision["formal_summary"]).count(summary), 1)

    def test_paraphrase_delivered_metric_and_inventory_share_one_homepage(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        records = directory / "records.json"
        records.write_text(json.dumps([{}] * 119))
        notice = directory / "notice.txt"
        paragraph = "The transit authority has moved the stop from Canal Street to the café on Bay Street."
        statement = "The bus now calls at Bay Street instead."
        notice.write_bytes(paragraph.encode("iso-8859-1"))
        inputs = [{"role": "structure_2RE9", "path": str(PRODUCT / "gx-h/adapters/scientific/tl1a_geometry/data/2RE9.cif")},
                  {"role": "material", "path": str(records)}, {"role": "source", "path": str(notice),
                                                      "media_type": "text/plain; charset=iso-8859-1"}]
        with patch("acceptance.v622.test_reports.Scenario", ConfirmedCloseStudy):
            study, _, _, _, output, worker = fixtures.ReportEvidence.measured_output(self, directory, input_files=inputs)
        row, = endpoints.EndpointClose.read_page(self, study, worker, output, 0, "worker-reading")["endpoint_rows"]
        receipt = study.report(worker, output, "measured", findings=[],
                               metric_refs=[{"artifact_ref": output, "metric_id": "coverage"}])
        lead, _, _ = fixtures.ReportEvidence.delivered_report(self, study, receipt)
        _, inventory, source = study.materials
        study.call(lead, "gx_read_artifact", {"ref": inventory}, "read-inventory")
        read = study.call(lead, "gx_read_artifact", {"ref": source}, "read-notice")
        self.assertEqual(read["content"], paragraph)
        endpoints.EndpointClose.read_page(self, study, lead, output, 0, "lead-reading")
        decision = close_fixture.close_decision([source, inventory, output])
        decision["ops"][0]["reason"] = statement
        decision["metric_refs"] = [output + "#" + row["key"]]
        decision["rationale"] = "The preliminary estimate was 120 records."
        self.assertEqual(study.call(lead, v6_native.DECIDE, {"decision": decision}, "close")["outcome"], "adopted")
        study.advance()
        paths = research_report.export(study.conn, study.run_id, directory, {})
        result = json.loads(Path(paths["result"]).read_bytes())
        finding, = result["final_decision"]["qualitative_findings"]
        self.assertEqual((result["report_view"]["interpretation"]["conclusion"], finding["quote"], finding["attribution"]),
                         (statement, paragraph, "delivered_original"))
        self.assertEqual(result["report_view"]["claims"], [])
        self.assertEqual(result["source_record_counts"], {inventory: 119})
        reading, = result["formal_readings"]
        self.assertEqual(reading["metric_id"], "coverage")
        self.assertIn("49/164 (0.299)", reading["display"])
        front = Path(paths["report"]).read_text().partition("## Analysis")[0]
        for headline in (front, result["grounded_presentation"]["summary"]):
            for item in (paragraph, source, reading["display"], result["source_inventory_summary"]):
                self.assertIn(item, headline)
            self.assertNotIn("120 records", headline)
