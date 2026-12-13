"""The author owns the narrative. GX counts each sealed source and supplies formal readings."""
import csv
import json
from pathlib import Path
import tempfile
import unittest

from acceptance.v62a.interleavings_fixture import PRODUCT, draft
from gx_core.artifacts import ArtifactService
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.p0 import research_report, v6_native
from tests.test_wave2_brain_autonomy import _open_wave25_study


class SourcedRecordCounts(unittest.TestCase):
    def test_inventory_of_sealed_json_and_table_sources(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        data = directory / "sample.json"
        data.write_text(json.dumps({"records": [{"sample": index} for index in range(119)]}))
        table = directory / "sample.csv"
        with table.open("w", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerows([["sample", "note"], ["one", "A\nB"], ["two", "C"]])
        study = _open_wave25_study(self, input_files=[
            {"path": str(data), "role": "material"},
            {"path": str(table), "role": "material", "media_type": "text/csv; header=present"},
        ])
        assets = ArtifactService(study.conn)
        raw_json, raw_csv = study.materials
        claim = {"level": "open", "statement": "输入含 119 条记录。", "scope": "The cited original",
                 "criteria": "A separate measurement", "limitations": "Source inventory only",
                 "rationale": "The input contains 119 records.", "evidence_refs": [raw_json]}
        for i, change in enumerate([{"criteria": "The input contains 119 records."},
                                    {"level": "limited_support"},
                                    {"statement": "The table gives {{metric:" + raw_csv + ":coverage}}."}]):
            with self.subTest(change=change), self.assertRaises(SchemaInvalid):
                study.call(study.lead, "gx_stage_claim", {**claim, **change}, f"unsupported-{i}")

        phrases = ["输入含 119 条记录。", "本次共读入 119 条记录。", "输入含 120 条记录。"]
        for index, text in enumerate(phrases):
            with self.subTest(text=text):
                accepted = study.call(study.lead, "gx_stage_claim", {**claim, "statement": text}, f"stage-{index}")
                staged = assets.read_json(accepted["claim_ref"])
                self.assertEqual(staged["qualitative_notes"]["statement"], text)
                self.assertEqual(staged["source_record_counts"], {raw_json: 119})
                self.assertEqual(staged["verified_metrics"], [])

                # The previous report seals its round. Let GX assign the next open round.
                module = study.call(study.lead, "gx_open_module", {
                    "input_refs": [raw_json, raw_csv], "question": f"Check source inventory {index}",
                    "expected_output": "Report the counts with source references.", "capabilities": [],
                    "sub_budget": {"api_calls": 10, "worker_tasks": 10},
                }, f"inventory-{index}")
                worker = study.next_actor(module["scope"])
                study.call(worker, "gx_read_artifact", {"ref": raw_json}, "read-json")
                with self.assertRaises(ScopeDenied):
                    study.report(worker, raw_csv, "wrong-source", text=text)
                study.call(worker, "gx_read_artifact", {"ref": raw_csv}, "read-csv")
                with self.assertRaises(SchemaInvalid):
                    study.report(worker, raw_csv, "misbound", text=raw_json + "#abcdef123456")
                study.call(study.lead, v6_native.DECIDE, {"decision": draft(
                    watches=[{"event": "goal_changed", "subject_ref": "run"}])}, f"wait-{index}")
                receipt = study.report(worker, raw_json, "report", text=text, gaps=[text],
                                       artifact_refs=[raw_csv, raw_json])
                bundle = assets.read_json(receipt["report_ref"])
                self.assertEqual(bundle["qualitative_notes"]["findings"][0]["text"], text)
                self.assertEqual(bundle["findings"][0]["evidence_status"], "UNVERIFIED")
                self.assertEqual(bundle["formal_readings"], [])
                self.assertEqual(bundle["source_record_counts"], {raw_csv: 2, raw_json: 119})
                study.next_actor("run")
        self.assertEqual(study.rows("SELECT job_id FROM jobs"), [])
        study.call(study.lead, "gx_read_artifact", {"ref": receipt["report_ref"]}, "read-handoff")
        close = study.call(study.lead, "gx_close_run", {"conclusion": phrases[-1], "evidence_refs": [receipt["report_ref"]],
                           "stop_reason": "SCIENTIFIC_COMPLETION", "unresolved": []}, "close")
        self.assertEqual(close["outcome"], "adopted")
        study.advance()
        paths = research_report.export(study.conn, study.run_id, study.state, {"command": "gx-p0 research"})
        result = json.loads(Path(paths["result"]).read_text())
        self.assertEqual(result["goal_status"], "CLOSED")
        self.assertEqual(result["source_record_counts"], {raw_csv: 2, raw_json: 119})
        self.assertIn("119", result["source_inventory_summary"])
        self.assertNotIn("120 records", result["source_inventory_summary"])
        self.assertEqual(result.get("formal_readings", []), [])
        self.assertEqual(result["final_decision"]["reason"], phrases[-1])
        page = Path(paths["report"]).read_text()
        summary, heading, analysis = page.partition("## Analysis")
        self.assertTrue(heading)
        self.assertIn(result["source_inventory_summary"], summary)
        self.assertNotIn(phrases[-1], summary)
        self.assertIn(phrases[-1], analysis)

    def test_unmeasured_background_stays_in_analysis_with_no_countable_original(self):
        from gx_core.p0 import upgrade_flags

        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        data = directory / "note.json"
        data.write_text(json.dumps({"note": "no tabular data"}))
        study = _open_wave25_study(self, input_files=[{"path": str(data), "role": "material"}],
                                   extra_spec={"feature_flags": {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True}})
        source, = study.materials
        text = "This preliminary inventory suggests 120 records."
        study.call(study.lead, "gx_read_artifact", {"ref": source}, "read")
        closed = study.call(study.lead, "gx_close_run", {"conclusion": text, "evidence_refs": [source],
                            "stop_reason": "SCIENTIFIC_COMPLETION", "unresolved": []}, "close")
        self.assertEqual(closed["outcome"], "adopted")
        study.advance()
        paths = research_report.export(study.conn, study.run_id, study.state, {"command": "gx-p0 research"})
        result = json.loads(Path(paths["result"]).read_text())
        page = Path(paths["report"]).read_text()
        self.assertEqual(result["final_decision"]["formal_summary"], "")
        self.assertEqual(result["grounded_presentation"]["summary"], "")
        self.assertEqual(result["final_decision"]["reason"], text)
        self.assertNotIn(text, page.partition("## Analysis")[0])
        self.assertIn(text, page.partition("## Analysis")[2])

    def test_delivered_endpoint_precedes_inventory_in_the_formal_summary(self):
        from unittest.mock import patch

        from acceptance.v622 import test_reports as report_fixture
        from acceptance.v622.test_close import close_decision
        from acceptance.v623.test_close_metrics import EndpointClose
        from tests.scripted_read_transport import ConfirmedCloseStudy

        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        original = directory / "records.json"
        original.write_text(json.dumps([{}] * 119))
        inputs = [{"role": "structure_2RE9", "path": str(PRODUCT / "gx-h/adapters/scientific/tl1a_geometry/data/2RE9.cif")},
                  {"role": "material", "path": str(original)}]
        with patch("acceptance.v622.test_reports.Scenario", ConfirmedCloseStudy):
            study, assets, _, _, output, worker = report_fixture.ReportEvidence.measured_output(
                self, directory, input_files=inputs)
        page = EndpointClose.read_page(self, study, worker, output, 0, "worker-reading")
        row, = page["endpoint_rows"]
        receipt = study.report(worker, output, "measured", findings=[],
                               metric_refs=[{"artifact_ref": output, "metric_id": "coverage"}])
        lead, _, _ = report_fixture.ReportEvidence.delivered_report(self, study, receipt)
        source = study.materials[1]
        study.call(lead, "gx_read_artifact", {"ref": source}, "source-count")
        EndpointClose.read_page(self, study, lead, output, 0, "lead-reading")
        decision = close_decision([source, output])
        decision["metric_refs"] = [output + "#" + row["key"]]
        decision["rationale"] = "Background estimate of 120 records."
        closed = study.call(lead, v6_native.DECIDE, {"decision": decision}, "close-with-metric")
        self.assertEqual(closed["outcome"], "adopted")
        study.advance()
        paths = research_report.export(study.conn, study.run_id, study.state, {"command": "gx-p0 research"})
        result = json.loads(Path(paths["result"]).read_text())
        page = Path(paths["report"]).read_text()
        reading, = result["formal_readings"]
        self.assertEqual(reading["metric_id"], "coverage")
        self.assertEqual(reading["source_ref"], output)
        self.assertTrue(reading["delivery_event_id"])
        self.assertEqual(result["source_record_counts"], {source: 119})
        summary = result["final_decision"]["formal_summary"]
        self.assertLess(summary.index(reading["display"]), summary.index(result["source_inventory_summary"]))
        self.assertNotIn(decision["rationale"], summary)
        self.assertIn(reading["display"], page.partition("## Analysis")[0])
        self.assertIn(decision["rationale"], page.partition("## Analysis")[2])

    def test_v623_replay_exports_the_same_sourced_count(self):
        from acceptance.v622.test_close import CloseStudy, close_decision

        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        data = directory / "records.json"
        data.write_text(json.dumps({"records": [{}] * 119}))
        study = self.enterContext(CloseStudy(directory / "study", spec_updates={
            "historical_replay": True, "evidence_policy": "gx.evidence/6.2.3",
            "input_files": [{"path": str(data), "role": "material"}]}))
        source, = study.materials
        text = "本次共读入 120 条记录。"
        claim = {"level": "open", "statement": text, "scope": "The cited original",
                 "criteria": "A separate measurement", "limitations": "Source inventory only",
                 "rationale": text, "evidence_refs": [source]}
        staged = study.call(study.lead, "gx_stage_claim", claim, "stage-background")
        self.assertEqual(ArtifactService(study.conn).read_json(staged["claim_ref"])["source_record_counts"], {source: 119})
        decision = close_decision([source])
        decision["rationale"] = text
        closed = study.call(study.lead, v6_native.DECIDE, {"decision": decision}, "close")
        self.assertEqual(closed["outcome"], "adopted")
        study.advance()
        paths = research_report.export(study.conn, study.run_id, study.state, {"command": "gx-p0 research"})
        result = json.loads(Path(paths["result"]).read_text())
        self.assertEqual(result["source_record_counts"], {source: 119})
        self.assertNotIn(text, result["final_decision"]["formal_summary"])
        front, _, analysis = Path(paths["report"]).read_text().partition("## Analysis")
        self.assertIn(result["source_inventory_summary"], front)
        self.assertNotIn(text, front)
        self.assertIn(text, analysis)
