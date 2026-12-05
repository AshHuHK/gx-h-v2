"""Verified length of an ordinary source is descriptive context in native claims and reports."""
import csv
import json
from pathlib import Path
import tempfile
import unittest

from acceptance.v62a.interleavings_fixture import draft
from gx_core.artifacts import ArtifactService
from gx_core.errors import SchemaInvalid
from gx_core.p0 import v6_native
from tests.test_wave2_brain_autonomy import _open_adhoc_module, _open_wave25_study


class SourcedRecordCounts(unittest.TestCase):
    def test_inventory_of_sealed_json_and_table_sources(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        data = directory / "sample.json"
        data.write_text(json.dumps({"records": [{"sample": index} for index in range(119)]}))
        table = directory / "sample.csv"
        with table.open("w", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerows([["sample", "note"], ["one", "A\nB"], ["two", "C"]])
        study = _open_wave25_study(self, input_files=[{"path": str(path), "role": "material"}
                                                       for path in (data, table)])
        assets = ArtifactService(study.conn)
        raw_json, raw_csv = study.materials
        claim = {"level": "open", "statement": "输入含 119 条记录。", "scope": "The cited original",
                 "criteria": "A separate measurement", "limitations": "Source inventory only",
                 "rationale": "The input contains 119 records.", "evidence_refs": [raw_json]}
        for i, change in enumerate([{"statement": "输入含 120 条记录。"},
                                    {"evidence_refs": [raw_csv]},
                                    {"statement": "输入含 119 条记录，结果为 8.1。"},
                                    {"criteria": "The input contains 119 records."},
                                    {"level": "limited_support"}]):
            with self.subTest(change=change), self.assertRaises(SchemaInvalid):
                study.call(study.lead, "gx_stage_claim", {**claim, **change}, f"uncited-{i}")
        accepted = study.call(study.lead, "gx_stage_claim", claim, "sourced")
        report = assets.read_json(accepted["claim_ref"])
        self.assertEqual(report["qualitative_notes"]["statement"], claim["statement"])
        self.assertEqual(report["verified_metrics"], [])

        module = _open_adhoc_module(study, "original-record-counts", inputs=[raw_json, raw_csv])
        worker = study.next_actor(module["scope"])
        for source in (raw_csv, raw_json):
            study.call(worker, "gx_read_artifact", {"ref": source}, "original-" + source)
        study.call(study.lead, v6_native.DECIDE, {"decision": draft(
            watches=[{"event": "goal_changed", "subject_ref": "run"}])}, "wait")
        with self.assertRaises(SchemaInvalid):
            study.report(worker, raw_csv, "wrong-source", text=claim["statement"])
        with self.assertRaises(SchemaInvalid):
            study.report(worker, raw_csv, "unrelated-quantity", text="The table contains 2 rows. Response was 8.1.")
        text = "The table contains 2 rows."
        receipt = study.report(worker, raw_csv, "inventory", text=text, gaps=["数据表有 2 条记录。"])
        exported = assets.read_json(receipt["report_ref"])
        self.assertEqual(exported["findings"][0]["text"], text)
        self.assertEqual(exported["findings"][0]["evidence_status"], "UNVERIFIED")
        self.assertEqual(exported["formal_readings"], [])
        self.assertEqual(study.rows("SELECT job_id FROM jobs"), [])
