"""Declared CSV text in the Lead's read receipts and in a successor run."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gx_core import contracts
from gx_core.artifacts import ArtifactService
from gx_core.p0 import conversation, conversation_delivery, research_report
from tests.test_wave2_brain_autonomy import _open_wave25_study


class DeclaredCsvCharset(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.body = "café,10\r\ncafè,20\r\n"
        source = directory / "labels.csv"
        source.write_bytes(self.body.encode("iso-8859-1"))
        self.media = "text/csv; charset=iso-8859-1; header=absent"
        self.entry = {"path": str(source), "role": "observations", "media_type": self.media}
        self.study = _open_wave25_study(self, input_files=[self.entry])
        self.ref, = self.study.materials

    def close_and_export(self):
        s = self.study
        s.call(s.lead, "gx_close_run", {"conclusion": "Reviewed the original table.",
               "evidence_refs": [self.ref], "stop_reason": "SCIENTIFIC_COMPLETION", "unresolved": []}, "close")
        s.advance()
        paths = research_report.export(s.conn, s.run_id, s.state, {"command": "gx-p0 research"})
        result = json.loads(Path(paths["result"]).read_bytes())
        self.assertEqual(result["source_record_counts"], {self.ref: 2})
        self.assertIn(self.ref + " contains 2 records", Path(paths["report"]).read_text())

    def test_whole_and_byte_pages_deliver_declared_characters(self):
        s = self.study
        whole = s.call(s.lead, "gx_read_artifact", {"ref": self.ref}, "whole")
        offset, pages = 0, []
        # Exercise the Lead's regular continuation with a short response envelope.
        limits = {**contracts.response_limits(), "max_response_bytes": 4}
        with patch.object(contracts, "response_limits", return_value=limits):
            while offset is not None:
                page = s.call(s.lead, "gx_read_artifact", {"ref": self.ref, "offset": offset}, f"read-{offset}")
                start = page["metadata"]["offset"]
                end = start + page["metadata"]["returned_bytes"]
                self.assertEqual(start, offset)
                pages.append(page["content"])
                self.assertEqual(page["content"], self.body[start:end])
                offset = page["metadata"]["next_offset"]
                self.assertIn(offset, (None, end))
        self.assertEqual("".join(pages), whole["content"])
        self.assertEqual(whole["content"], self.body)
        self.close_and_export()

    def test_original_byte_continuations_with_bom_and_shifted_text(self):
        assets = ArtifactService(self.study.conn)
        body = "東京,10\r\n大阪,20\r\n"
        for charset in ("utf-16", "iso2022_jp", "utf-8"):
            with self.subTest(charset=charset):
                raw = body.encode(charset)
                artifact = assets.publish_bytes(namespace=self.study.run_id, run_id=self.study.run_id,
                    kind="attachment", rel_path=charset + ".csv", data=raw,
                    media_type=f"text/csv; charset={charset}; header=absent")
                start, pages = 0, []
                while start is not None:
                    page = assets.get(artifact.artifact_ref, offset=start, limit=7)
                    end = start + page["metadata"]["returned_bytes"]
                    self.assertEqual(page["metadata"]["offset"], start)
                    start = page["metadata"]["next_offset"]
                    self.assertEqual(start if start is not None else len(raw), end)
                    pages.append(page["content"])
                self.assertEqual("".join(pages), body)

    def test_followup_pins_new_material_with_declared_media_type(self):
        s = self.study
        s.call(s.lead, "gx_read_artifact", {"ref": self.ref}, "whole")
        self.close_and_export()
        mid, objective = "followup-labels", "Review the additional table."
        conversation.send(s.conn, s.run_id, objective, mid, successor={"input_files": [self.entry]})
        opts, = s.conn.execute("SELECT successor_json FROM p0_conversation_messages WHERE message_id=?", (mid,)).fetchone()
        child = conversation_delivery.start_successor(s.conn, s.state, s.run_id, mid, objective,
                                                     json.loads(opts), native_owner=True)
        spec, = s.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (child["run_id"],)).fetchone()
        material, = json.loads(spec)["files"]
        page = ArtifactService(s.conn).get(material["artifact_ref"])
        self.assertEqual((page["metadata"]["media_type"], page["content"]), (self.media, self.body))
