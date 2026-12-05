"""A successor inherits the actual material instance and its as-of history."""
from copy import copy
import json
from pathlib import Path
import tempfile
import unittest

from gx_core.persistence import store
from gx_core.p0.roots import Roots
from gx_core.p0 import research_report

from gx_core.artifacts import ArtifactService
from gx_core.p0 import conversation, conversation_delivery, v62_sources, v621_policy
from tests.test_wave2_brain_autonomy import _open_wave25_study


class EvidenceOriginCustody(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.directory = root
        files = []
        for publisher in ("authority", "operator"):
            paper = root / publisher / "notice.txt"
            paper.parent.mkdir()
            paper.write_text("The temporary bridge is closed.")
            files.append({"role": "source", "path": str(paper)})
        self.study = _open_wave25_study(self, input_files=files)
        self.ref, self.independent = self.study.materials
        self.assertNotEqual(self.ref, self.independent)

    def decision(self, scope, ref, cursor=None):
        conn = self.study.conn
        query = v62_sources.EvidenceQuery(conn, scope, v62_sources.head_seq(conn) if cursor is None else cursor,
                                           v621_policy.pinned(conn, scope), "LEAD")
        return query.source(ref)

    def test_surviving_successor_snapshot_cannot_supply_its_missing_parent_history(self):
        s = self.study
        s.call(s.lead, "gx_read_source", {"source_ref": self.ref, "segment_id": "p1"}, "read")
        s.call(s.lead, "gx_close_run", {"conclusion": "The bridge is closed.", "evidence_refs": [self.ref],
               "stop_reason": "SCIENTIFIC_COMPLETION", "unresolved": []}, "close")
        s.advance()
        # This private fixture simulates a store whose original import and close predate the two receipts.
        s.conn.execute("""UPDATE events SET payload_json=json_remove(payload_json,'$.evidence_origin')
            WHERE kind='artifact.published' AND subject_id=?""", (self.ref,))
        s.conn.execute("""UPDATE events SET payload_json=json_remove(payload_json,'$.retracted_source_refs')
            WHERE kind='v6.run.closed' AND run_id=?""", (s.run_id,))
        mid, text = "reuse-notice", "Revisit the archived notice."
        conversation.send(s.conn, s.run_id, text, mid, successor={"parent_material_refs": [self.ref]})
        options, = s.conn.execute("SELECT successor_json FROM p0_conversation_messages WHERE message_id=?", (mid,)).fetchone()
        child = conversation_delivery.start_successor(s.conn, s.state, s.run_id, mid, text,
                                                      json.loads(options), native_owner=True)["run_id"]
        doc, = s.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (child,)).fetchone()
        ref = json.loads(doc)["files"][0]["artifact_ref"]
        seq = v62_sources.head_seq(s.conn)
        result = self.decision(child, ref, seq)
        self.assertEqual((result.status, result.reason_code), ("UNKNOWN", "HISTORY_INCOMPLETE"))
        self.assertEqual([r["kind"] for r in result.provenance_basis["lineage"]],
                         ["DERIVED_SAME_SOURCE", "PRIMARY_ACQUIRED"])
        self.assertEqual(ArtifactService(s.conn).read_bytes(ref), ArtifactService(s.conn).read_bytes(self.ref))
        s.conn.execute("UPDATE sources SET retraction_status='RETRACTED' WHERE blob_artifact_ref=?", (self.ref,))
        self.assertEqual(self.decision(child, ref, seq).status, "UNKNOWN")
        self.assertEqual(self.decision(child, ref).reason_code, "SOURCE_RETRACTED")

    def test_undated_live_observation_does_not_backdate_withdrawal_on_modern_input(self):
        s = self.study
        s.call(s.lead, "gx_read_source", {"source_ref": self.ref, "segment_id": "p1"}, "read")
        first = v62_sources.head_seq(s.conn)
        self.assertEqual(self.decision(s.run_id, self.ref, first).status, "ELIGIBLE")
        s.conn.execute("UPDATE sources SET retraction_status='RETRACTED' WHERE blob_artifact_ref=?", (self.ref,))
        self.assertEqual(self.decision(s.run_id, self.ref, first).status, "ELIGIBLE")
        self.assertEqual(self.decision(s.run_id, self.ref).status, "INELIGIBLE")

    def test_parent_withdrawal_and_independent_equal_bytes_through_successor_export(self):
        study = self.study
        read = study.call(study.lead, "gx_read_source", {"source_ref": self.ref, "segment_id": "p1"}, "read")
        self.assertEqual(read["text"], "The temporary bridge is closed.")
        with store.transaction(study.conn):
            store.transition(study.conn, machine="source", subject_id=read["source_id"], to_state="RETRACTED",
                             actor="curator", run_id=study.run_id, reason="Issuer withdrew this version.", bump=False)
        objective = "Compare the status of the two archives."
        study.call(study.lead, "gx_close_run", {"conclusion": objective, "evidence_refs": [self.ref],
                   "stop_reason": "SCIENTIFIC_COMPLETION", "unresolved": []}, "close-parent")
        study.advance()
        mid = "compare-independent-archives"
        conversation.send(study.conn, study.run_id, objective, mid, successor={"parent_material_refs": study.materials})
        opts, = study.conn.execute("SELECT successor_json FROM p0_conversation_messages WHERE message_id=?", (mid,)).fetchone()
        child = copy(study)
        child.run_id = conversation_delivery.start_successor(study.conn, study.state, study.run_id,
                                   mid, objective, json.loads(opts), native_owner=True)["run_id"]
        child.roots = Roots(child.conn, run_id=child.run_id, cwd=child.state, token_budget=10)
        child.roots.client = study.roots.client
        child.actors = {}
        lead = child.next_actor("run")
        inputs, = child.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (child.run_id,)).fetchone()
        withdrawn, independent = json.loads(inputs)["files"]
        self.assertEqual(withdrawn["sha256"], independent["sha256"])
        refs = [f["artifact_ref"] for f in (withdrawn, independent)]
        for ref in refs:
            self.assertEqual(child.call(lead, "gx_read_source", {"source_ref": ref, "segment_id": "p1"},
                                        "consult" + ref)["text"], read["text"])
        child.call(lead, "gx_close_run", {"conclusion": read["text"], "evidence_refs": refs,
                   "stop_reason": "SCIENTIFIC_COMPLETION", "unresolved": []}, "close-successor")
        child.advance()
        export = research_report.export(child.conn, child.run_id, self.directory, {})
        result = json.loads(Path(export["result"]).read_bytes())
        self.assertEqual(result["goal_status"], "CLOSED")
        findings = result["final_decision"]["qualitative_findings"]
        self.assertEqual([r["source_ref"] for r in findings], refs[1:])
        review, = result["final_decision"]["source_retraction_review"]
        self.assertEqual((review["source_ref"], review["at_close"]), (refs[0], "RETRACTED"))
        heading = Path(export["report"]).read_text().split("## Analysis")[0]
        self.assertTrue(all(ref in heading for ref in refs))
        self.assertIn(read["text"], heading)

    def test_observed_withdrawal_preserves_the_previous_postclose_cursor(self):
        s = self.study
        s.call(s.lead, "gx_read_source", {"source_ref": self.ref, "segment_id": "p1"}, "read")
        s.call(s.lead, "gx_close_run", {"conclusion": "The notice was inspected.", "evidence_refs": [self.ref],
               "stop_reason": "SCIENTIFIC_COMPLETION", "unresolved": []}, "close")
        s.advance()
        with store.transaction(s.conn):
            cursor = store.append_event(s.conn, run_id=s.run_id, kind="audit.checkpoint", actor="auditor",
                                        subject_kind="run", subject_id=s.run_id, payload={})
        self.assertEqual(self.decision(s.run_id, self.ref, cursor).status, "ELIGIBLE")
        s.conn.execute("UPDATE sources SET retraction_status='RETRACTED' WHERE blob_artifact_ref=?", (self.ref,))
        self.assertEqual(self.decision(s.run_id, self.ref).reason_code, "SOURCE_RETRACTED")
        self.assertEqual(self.decision(s.run_id, self.ref, cursor).status, "ELIGIBLE")
