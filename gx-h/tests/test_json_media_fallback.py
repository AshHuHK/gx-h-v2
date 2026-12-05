"""Archived JSON attachments retain their original native reading and observation semantics."""
import json
from pathlib import Path
import tempfile
import unittest

from gx_core.errors import SchemaInvalid
from gx_core.p0 import v6_goal
from tests.test_wave2_brain_autonomy import _open_wave25_study


class JsonMediaFallback(unittest.TestCase):
    def test_native_reader_and_observation_use_the_same_declaration(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = directory / "archive.JSON"
        document = {"station": "Bay Street", "records": [1, 2]}
        path.write_text(json.dumps(document))
        study = _open_wave25_study(self, input_files=[{"role":"source", "path":str(path)}])
        ref, = study.materials
        for i, declaration in enumerate((None, "", "   ", "; charset=utf-8", "Application/Vnd.GX+Json; charset=utf-8",
                                          "application/octet-stream", "text/plain")):
            # The signed contents stay identical. Historical artifact rows may lack a media type.
            study.conn.execute("UPDATE artifacts SET media_type=? WHERE artifact_ref=?", (declaration, ref))
            explicit_other = declaration in ("application/octet-stream", "text/plain")
            with self.subTest(entry="native reader", declaration=declaration):
                result = study.call(study.lead, "gx_read_artifact", {"ref":ref}, f"read-{i}")
                if explicit_other:
                    self.assertNotEqual(result, document)
                else:
                    self.assertEqual(result, document)
            with self.subTest(entry="record observation", declaration=declaration):
                if explicit_other:
                    with self.assertRaisesRegex(SchemaInvalid, "non-JSON observation"):
                        v6_goal.record_observation(study.conn, study.run_id, ref, source=f"read-{i}", observation=document)
                else:
                    v6_goal.record_observation(study.conn, study.run_id, ref, source=f"read-{i}", observation=document)
