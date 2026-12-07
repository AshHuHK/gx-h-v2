"""A published endpoint can be withdrawn independently of the Lead's closing citations."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.p0 import research_report, v62_sources
from gx_core.persistence import store
from tests import test_frozen_contract_adjudication as fixture


class RequiredClaimReportReview(unittest.TestCase):
    def test_reexport_after_withdrawing_the_measured_output(self):
        claims = {"no_leak": {"metric_id": "leakage_detected", "expected": False, "output_name": "mean.json"}}
        with patch.object(research_report, "export", wraps=research_report.export) as exported:
            old, _, _ = fixture.FrozenClaims.dispatch(self, claims)
        conn, rid, work, invocation = exported.call_args.args
        old_row, = [row for row in old["evidence_table"]["rows"] if row["dimension"] == "no_leak"]
        self.assertEqual(old_row["status"], "MET")
        ref = old_row["source_artifact_ref"]
        self.assertNotIn(ref, old["final_decision"]["evidence_refs"])
        assets = ArtifactService(conn)
        raw = assets.read_bytes(ref)
        sid = v62_sources.persist_index(conn, rid, ref, assets.describe(ref)["sha256"], "mean.json", "json",
                                        len(raw), {}, v62_sources.document_index(raw, "json"))
        store.transition(conn, machine="source", subject_id=sid, to_state="RETRACTED", actor="review")
        latest = research_report.export(conn, rid, work, invocation)
        review = json.loads(Path(latest["result"]).read_bytes())
        row, = [r for r in review["evidence_table"]["rows"] if r["dimension"] == "no_leak"]
        self.assertEqual(row["status"], "UNASSESSED")
        self.assertIn("SOURCE_RETRACTED", row["missing_reasons"])
        self.assertGreater(review["report_view"]["as_of_seq"], old["report_view"]["as_of_seq"])
        self.assertTrue(any("leakage_detected" in line and "UNASSESSED" in line
                            for line in Path(latest["report"]).read_text().splitlines()))
