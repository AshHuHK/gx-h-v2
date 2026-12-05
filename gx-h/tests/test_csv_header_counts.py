"""Read and close on three CSV originals with distinct header declarations."""
import json
from pathlib import Path
import tempfile
import unittest

from gx_core.artifacts import ArtifactService
from gx_core.p0 import research_report
from tests.test_wave2_brain_autonomy import _open_wave25_study


class CsvHeaderCounts(unittest.TestCase):
    def test_same_records_with_present_absent_and_unknown_header(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        records = '1,10\r\n2,20\r\n3,30\r\n'
        with_header = directory / "with-header.csv"
        with_header.write_bytes(("sample,total\r\n" + records).encode())
        plain = directory / "numbers.csv"
        plain.write_bytes(records.encode())
        # The two registrations of identical bytes differ only in their format declaration.
        renamed = directory / "renamed.json"
        renamed.write_bytes('1,"café"\r\n2,"thé\r\nfroid"\r\n3,"eau"\r\n'.encode("iso-8859-1"))
        inputs = [{"role": "material", "path": str(with_header), "media_type": "text/csv; header=present"},
                  {"role": "material", "path": str(plain), "media_type": 'text/csv; charset=utf-8; header="absent"'},
                  {"role": "material", "path": str(plain)},
                  {"role": "material", "path": str(plain), "media_type": "text/csv; header=present; header=absent"},
                  {"role": "material", "path": str(renamed), "media_type": "text/csv; header=absent; charset=iso-8859-1"}]
        study = _open_wave25_study(self, input_files=inputs)
        present, absent, unknown, ambiguous, latin = study.materials
        assets = ArtifactService(study.conn)
        self.assertEqual(assets.describe(absent)["sha256"], assets.describe(unknown)["sha256"])
        for entry, ref in zip(inputs, study.materials):
            self.assertEqual(assets.describe(ref)["media_type"], entry.get("media_type"))
            study.call(study.lead, "gx_read_artifact", {"ref": ref}, "read-" + ref)
        receipt = study.call(study.lead, "gx_close_run", {
            "conclusion": "The originals have been reviewed.", "evidence_refs": study.materials,
            "stop_reason": "SCIENTIFIC_COMPLETION", "unresolved": []}, "close")
        self.assertEqual(receipt["outcome"], "adopted")
        study.advance()
        outputs = research_report.export(study.conn, study.run_id, study.state, {"command": "gx-p0 research"})
        result = json.loads(Path(outputs["result"]).read_bytes())
        self.assertEqual(result["goal_status"], "CLOSED")
        self.assertEqual(result["source_record_counts"], {present: 3, absent: 3, latin: 3})
        formal = result["final_decision"]["formal_summary"]
        self.assertIn(present + " contains 3 records", formal)
        self.assertIn(absent + " contains 3 records", formal)
        self.assertNotIn(unknown, formal)
        self.assertNotIn(ambiguous, formal)
        self.assertNotIn("2 records", formal)
        self.assertIn(formal, Path(outputs["report"]).read_text().partition("## Analysis")[0])
