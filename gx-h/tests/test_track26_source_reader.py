"""Recovery for ordinary attachments through the native source and artifact tools."""
import json
from pathlib import Path
import tempfile
import unittest

from gx_core.artifacts import ArtifactService
from gx_core.errors import ArtifactHashMismatch, SchemaInvalid, ScopeDenied
from gx_core.hostobs.app_server_client import ReceivedMessage
from tests.test_v62_modules_publication import Scenario


class SourceReaderRecovery(unittest.TestCase):
    def setUp(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        inputs = []
        for name, data in (
            ("rows.json", b'{"content":null,"rows":[3]}'),
            ("rows.tsv", b"name\tcount\ngauge\t3\n"),
            ("note.txt", b"The north gauge rose.\n"),
            ("plot.png", b"\x89PNG\r\n\x1a\n"),
            ("broken.json", b"{unclosed"),
            ("surrogate.json", br'{"name":"\ud800"}'),
        ):
            path = work / name
            path.write_bytes(data)
            inputs.append({"path": str(path), "role": "literature"})
        self.study = self.enterContext(Scenario(work / "study", spec_updates={
            "research_effort": "deep", "research_modules": ["scholarly_investigation@1"],
            "plugins": ["org.gx.scholarly-sources@1.0.0"], "capabilities": [],
            "evidence_policy": "gx.evidence/6.2.4", "input_files": inputs}))
        self.refs = {m["name"]: m["artifact_ref"] for m in self.study.brief(self.study.lead)["materials"]}

    def reader(self, name, inputs):
        study = self.study
        opening = dict(study.open_args(name, inputs=inputs, caps=[]),
                       module_id="scholarly_investigation", focus="literature",
                       expected_delivery="Review the assigned originals.")
        return study.next_actor(study.call(study.lead, "gx_open_module", opening, name)["scope"])

    def test_scoped_lead_and_module_can_follow_the_exact_hint(self):
        study = self.study
        selected = [self.refs["rows.json"], self.refs["rows.tsv"]]
        module = self.reader("tables", selected)
        for actor in (study.lead, module):
            for i, ref in enumerate(selected):
                with self.subTest(seat=actor.scope, ref=ref):
                    payload = {"threadId": actor.thread, "turnId": actor.turn, "callId": f"source-{i}",
                               "tool": "gx_read_source", "arguments": {"source_ref": ref}}
                    error = study.roots._callback(ReceivedMessage(1, {"method": "item/tool/call", "params": payload}))
                    self.assertFalse(error["success"])
                    message = json.loads(error["contentItems"][0]["text"])["error"]
                    self.assertTrue(message.startswith("SCHEMA_INVALID: "))
                    action = 'gx_read_artifact(' + json.dumps({"ref": ref}, separators=(",", ":")) + ')'
                    self.assertIn(action, message)
                    self.assertFalse(study.rows("SELECT 1 FROM p0_root_calls WHERE thread_id=? AND call_id=?",
                                                actor.thread, payload["callId"]))
                    reply = study.call(actor, "gx_read_artifact", {"ref": ref}, f"attachment-{i}")
                    if i == 0:
                        self.assertEqual(reply, {"content": None, "rows": [3]})
                    else:
                        self.assertEqual(reply["content"], "name\tcount\ngauge\t3\n")
        self.assertEqual(study.conn.execute("SELECT count(*) FROM source_reads").fetchone()[0], 0)

    def test_source_path_and_other_seat_scope_are_preserved(self):
        study, note, table = self.study, self.refs["note.txt"], self.refs["rows.json"]
        module = self.reader("notes", [note])
        result = study.call(module, "gx_read_source", {"source_ref": note, "segment_id": "p1"}, "passage")
        self.assertEqual(result["text"], "The north gauge rose.")
        self.assertTrue(result["receipt_id"])
        with self.assertRaises(SchemaInvalid) as locator:
            study.call(module, "gx_read_source", {"source_ref": note, "segment_id": "p8"}, "bad-locator")
        self.assertEqual(locator.exception.message, "The source version has no such paragraph locator")
        for tool, field in (("gx_read_source", "source_ref"), ("gx_read_artifact", "ref")):
            with self.assertRaises(ScopeDenied) as hidden:
                study.call(module, tool, {field: table}, "denied-" + tool)
            self.assertNotIn("gx_read_artifact", hidden.exception.message)
            self.assertNotIn(table, hidden.exception.message)

    def test_metadata_only_invalid_json_and_damaged_blob_keep_original_error(self):
        study = self.study
        ref = self.refs["rows.tsv"]
        assets = ArtifactService(study.conn)
        metadata = assets.describe(ref)
        assets.resolve_path(metadata["namespace"], metadata["rel_path"]).write_bytes(b"changed")
        cases = [
            ("plot.png", "This registered file has no paragraph or record reader"),
            ("rows.tsv", "This registered file has no paragraph or record reader"),
            ("broken.json", "JSON record reads require a registered database original"),
            ("surrogate.json", "JSON record reads require a registered database original"),
        ]
        for name, reason in cases:
            with self.subTest(name=name), self.assertRaises(SchemaInvalid) as original:
                study.call(study.lead, "gx_read_source", {"source_ref": self.refs[name]}, name)
            self.assertEqual(original.exception.message, reason)
        only_metadata = study.call(study.lead, "gx_read_artifact", {"ref": self.refs["plot.png"]}, "metadata")
        self.assertIsNone(only_metadata["content"])
        with self.assertRaises(SchemaInvalid):
            study.call(study.lead, "gx_read_artifact", {"ref": self.refs["broken.json"]}, "invalid")
        with self.assertRaises(UnicodeEncodeError):
            study.call(study.lead, "gx_read_artifact", {"ref": self.refs["surrogate.json"]}, "unencodable")
        with self.assertRaises(ArtifactHashMismatch):
            study.call(study.lead, "gx_read_artifact", {"ref": ref}, "damaged")

    def test_source_visibility_alone_cannot_grant_the_artifact_tool(self):
        study, ref = self.study, self.refs["rows.json"]
        root = study.roots._binding(study.lead.thread)
        study.conn.execute("DELETE FROM p0_root_artifact_reads WHERE root_key=? AND artifact_ref=?",
                           (root["root_key"], ref))
        with self.assertRaises(SchemaInvalid) as original:
            study.call(study.lead, "gx_read_source", {"source_ref": ref}, "source-only")
        self.assertEqual(original.exception.message, "JSON record reads require a registered database original")
        with self.assertRaises(ScopeDenied):
            study.call(study.lead, "gx_read_artifact", {"ref": ref}, "no-artifact-access")


class NativeChildReaderRecovery(unittest.TestCase):
    def test_verified_child_can_follow_hint_and_unknown_child_gets_no_hint(self):
        from tests.test_wave2_brain_autonomy import _open_wave25_study
        table = Path(self.enterContext(tempfile.TemporaryDirectory())) / "numbers.tsv"
        table.write_text("value\n42\n")
        study = _open_wave25_study(self, input_files=[{"path": str(table), "role": "material"}])
        ref, = study.materials
        payload = {"threadId": "reader", "turnId": "turn", "callId": "list",
                   "tool": "gx_read_source", "arguments": {"source_ref": ref}}
        with self.assertRaises(ScopeDenied) as unknown:
            study.roots._call(payload)
        self.assertNotIn("gx_read_artifact", unknown.exception.message)
        lead = study.lead
        study.conn.execute("INSERT INTO p0_native_child_meters"
                           "(child_id,run_id,root_id,parent_id,owner_turn,metadata_verified) VALUES(?,?,?,?,?,1)",
                           ("reader", study.run_id, lead.thread, lead.thread, lead.turn))
        study.roots._child_turns["reader"] = "turn"
        with self.assertRaises(SchemaInvalid) as original:
            study.roots._call(payload)
        self.assertIn('gx_read_artifact({"ref":"' + ref + '"})', original.exception.message)
        body = study.roots._call(dict(payload, tool="gx_read_artifact", arguments={"ref": ref}, callId="open"))
        self.assertEqual(body["content"], "value\n42\n")
