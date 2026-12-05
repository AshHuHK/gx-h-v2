"""Exercise the deciding seat's actual reads and the close transaction boundary."""
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
import tempfile
import unittest

from gx_core.artifacts import ArtifactService
from gx_core.p0 import evidence_audit_closeout as audit, research_closeout, v62_sources
from gx_core.persistence import store
from tests.test_wave2_brain_autonomy import _open_wave25_study


class CloseoutCustody(unittest.TestCase):
    def test_material_suggestions_and_chronology_use_the_declared_mime_type(self):
        from gx_core.p0 import prerequisites, v623_chronology
        profile = {"expects_json": True, "expects_structure": False, "expects_sequence": False,
                   "expects_literature": False}
        card = {"inputs": ["request"], "method": {"objective": "read a JSON request"}}
        for declaration, expected in (("application/json; charset=utf-8", True),
                                      ("application/ld+json; charset=UTF-8", True),
                                      ('text/plain; name="example.json"', False)):
            with self.subTest(declaration=declaration):
                record = {"artifact_ref": "example", "rel_path": "original.dat", "media_type": declaration}
                self.assertEqual(v623_chronology._observation_json(record), expected)
                self.assertEqual(prerequisites._method_accepts_material(card, record), expected)
                score, _ = prerequisites._relevance_score(record, profile)
                self.assertEqual(score < 0, expected)

    def study(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        files = [path / "notice-a.txt", path / "notice-b.txt"]
        for name in files:
            name.write_text("First paragraph.\n\nFinal paragraph.\n")
        return _open_wave25_study(self, input_files=[{"role":"source", "path":str(name)} for name in files])

    def test_equal_bytes_do_not_transfer_read_status(self):
        for tool in ("gx_read_source", "gx_read_artifact"):
            with self.subTest(tool=tool):
                study = self.study()
                a, b = study.materials
                args = {"source_ref":a, "segment_id":"p2"} if tool == "gx_read_source" else {"ref":a}
                study.call(study.lead, tool, args, "read-only-a")
                with store.transaction(study.conn), ExitStack() as checks:
                    for method in ("get", "read_json", "read_bytes"):
                        checks.enter_context(patch.object(ArtifactService, method, side_effect=AssertionError("disk read")))
                    self.assertTrue(research_closeout._reads(study.conn, study.run_id, "run", a, None, {a,b}))
                    self.assertFalse(research_closeout._reads(study.conn, study.run_id, "run", b, None, {a,b}))

    def test_extraction_and_close_inherit_the_cited_source_instances(self):
        study = self.study()
        conn, run = study.conn, study.run_id
        source, independent = study.materials
        read = study.call(study.lead, "gx_read_source", {"source_ref": source, "segment_id": "p1"}, "read")
        extracted = study.call(study.lead, "gx_extract_evidence", {
            "source_ref": source, "segment_id": "p1", "receipt_id": read["receipt_id"], "quote": read["text"],
            "claim": read["text"], "direction": "supports", "applicability": "This notice.",
            "confidence_basis": "The quoted paragraph is present in this edition."}, "extract")
        record = extracted["evidence_ref"]
        closed = study.call(study.lead, "gx_close_run", {"conclusion": read["text"], "evidence_refs": [record],
                           "stop_reason": "SCIENTIFIC_COMPLETION", "unresolved": []}, "close")
        study.advance()
        decision = closed["decision_ref"]
        at_close = v62_sources.EvidenceQuery.current(conn, run, "LEAD")
        for ref, parent in ((decision, record), (record, source)):
            verdict = at_close.source(ref)
            self.assertEqual(verdict.status, "ELIGIBLE")
            self.assertEqual(verdict.provenance_basis["lineage"][0]["parents"], [parent])
        conn.execute("UPDATE sources SET status='RETRACTED' WHERE namespace=? AND blob_artifact_ref=?", (run, source))
        review = v62_sources.EvidenceQuery.current(conn, run, "LEAD")
        self.assertEqual(review.source(decision).reason_code, "SOURCE_RETRACTED")
        self.assertEqual(review.source(independent).status, "ELIGIBLE")
        self.assertEqual(at_close.source(decision).status, "ELIGIBLE")

    def test_unproven_backend_publication_gains_origin_only_at_its_settlement(self):
        study = self.study()
        conn, run = study.conn, study.run_id
        ref = ArtifactService(conn).publish_bytes(run_id=run, namespace=run, rel_path="result.json",
                kind="evaluation", data='{"value": 1}', media_type="application/json").artifact_ref
        publication = v62_sources.head_seq(conn)
        def settle(status):
            return store.append_event(conn, run_id=run, kind="v6.node.settled", actor="gx",
                    subject_kind="node", subject_id="measure", payload={"node_id": "measure",
                    "status": status, "result_ref": ref})
        failed = settle("FAILED")
        succeeded = settle("SUCCEEDED")
        version = v62_sources.v621_policy.pinned(conn, run)
        for seq, expected in ((publication, "UNKNOWN"), (failed, "UNKNOWN"), (succeeded, "ELIGIBLE")):
            with self.subTest(seq=seq):
                verdict = v62_sources.EvidenceQuery(conn, run, seq, version, "LEAD").source(ref)
                self.assertEqual(verdict.status, expected)
                if seq == succeeded:
                    self.assertEqual(verdict.provenance_basis["lineage"][0]["activity_id"], f"settlement:{seq}")

    def test_write_lock_rejects_even_a_supplied_query_and_close_prepares_reads(self):
        study = self.study()
        conn, rid = study.conn, study.run_id
        query = v62_sources.EvidenceQuery.current(conn, rid, "LEAD")
        conn.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaisesRegex(RuntimeError, "write transaction"):
                audit.build_evidence_table(conn, rid, evidence_query=query)
        finally:
            conn.rollback()
        with v62_sources.evidence_read(conn):
            self.assertIsInstance(audit.build_evidence_table(conn, rid, evidence_query=query), dict)
        calls = []
        original = audit._extract_criteria_index
        def measured(connection, *args, **kwargs):
            calls.append(connection.in_transaction)
            self.assertFalse(connection.in_transaction and not connection.execute("PRAGMA query_only").fetchone()[0])
            return original(connection, *args, **kwargs)
        with patch.object(audit, "_extract_criteria_index", side_effect=measured), patch.object(
                audit.upgrade_flags, "evidence_table_and_async_audit", return_value=True):
            study.call(study.lead, "gx_close_run", {"conclusion":"Both notices are inventoried.",
                       "evidence_refs":list(study.materials), "unresolved":[], "stop_reason":"SCIENTIFIC_COMPLETION"}, "close")
            study.advance()
        self.assertTrue(calls)
        self.assertEqual(conn.execute("SELECT status FROM v6_goals WHERE run_id=?", (rid,)).fetchone()[0], "CLOSED")
