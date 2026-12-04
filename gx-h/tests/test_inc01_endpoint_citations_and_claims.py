"""Unit & integration tests for INC-01: copyable cite rows, unique source#metric_id auto-binding,
delivered-only disambiguation, claim lineage inheritance, and cross-candidate anti-borrowing."""
import json
from pathlib import Path
import tempfile
import unittest

from acceptance.v622.test_close import actual_packet, close_decision
from gx_core.artifacts import ArtifactService
from gx_core.domain import ids
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.p0 import v6_native, v623_endpoints, v623_endpoint_use


class TestInc01EndpointCitationsAndClaims(unittest.TestCase):
    def test_compact_rows_and_page_attach_copyable_cite_and_legacy_row_matches(self):
        metrics = [
            {"metric_ref": "metric_" + "a" * 64, "metric_id": "rmsd", "display": "1.20 angstrom", "unit": "angstrom"},
            {"metric_ref": "metric_" + "b" * 64, "metric_id": "plddt", "display": "88.5", "unit": "1"},
        ]
        legacy = v623_endpoints.compact_rows(metrics)
        cited = v623_endpoints.compact_rows(metrics, source_ref="gxa_src1")
        self.assertEqual(cited[0]["cite"], f"gxa_src1#{'a' * 12}")
        self.assertEqual(cited[1]["cite"], f"gxa_src1#{'b' * 12}")
        self.assertNotIn("cite", legacy[0])
        self.assertTrue(v623_endpoints.row_matches(cited[0], legacy[0]))
        self.assertTrue(v623_endpoints.row_matches(legacy[0], cited[0]))
        self.assertFalse(v623_endpoints.row_matches(cited[0], cited[1]))

    def test_unique_metric_id_auto_binds_and_ambiguous_lists_delivered_only(self):
        from acceptance.v623.test_close_metrics import EndpointClose
        fixture = EndpointClose()
        fixture._testMethodName = "test_single_display_is_received_before_a_cited_close"
        # 1) Unique delivered source#<metric_id> auto-converts and closes in 1 shot.
        _, (s, assets, _, _, output, worker) = fixture.measured()
        self.addCleanup(s.__exit__, None, None, None)
        ref, report, lead, packet = fixture.report(s, assets, output, worker)
        preview, = [r for r in packet["packet"]["module_reports"] if r["report_ref"] == ref]
        row, = preview["endpoint_rows"]
        self.assertEqual(row["cite"], f"{ref}#{row['key']}")

        decision = close_decision([ref])
        decision["metric_refs"] = [f"{ref}#coverage"]
        closed = s.call(lead, v6_native.DECIDE, {"decision": decision}, "close-by-unique-metric-id")
        self.assertEqual(closed["close_context"]["used_metric_refs"], [report["verified_metrics"][0]["metric_ref"]])

    def test_ambiguous_metric_id_and_unread_pagination_boundary(self):
        from acceptance.v623.test_close_metrics import EndpointClose
        fixture = EndpointClose()
        fixture._testMethodName = "test_deferred_endpoints_need_successful_lead_read_then_replay_same_close"
        _, s, _, lead, nodes, ref, report = fixture.measured_multiple()
        self.addCleanup(s.__exit__, None, None, None)
        packet = actual_packet(s, lead)
        preview, = [r for r in packet["packet"]["module_reports"] if r["report_ref"] == ref]
        # Brief preview delivered < 6 rows; read page 0 (3 rows, all named 'coverage'), leaving page 1 (rows 3..5) UNDELIVERED.
        pg0 = fixture.read_page(s, lead, ref, 0, "inc01-page-0")
        self.assertEqual(len(pg0["endpoint_rows"]), 3)
        for row in pg0["endpoint_rows"]:
            self.assertEqual(row["cite"], f"{ref}#{row['key']}")
        # Pagination boundary: row on unread page 1 must NOT count as delivered.
        all_refs = [m["metric_ref"] for m in report["verified_metrics"]]
        delivered_keys = {r["key"] for r in preview.get("endpoint_rows", ())} | {r["key"] for r in pg0["endpoint_rows"]}
        undelivered = [m for m in report["verified_metrics"]
                       if not any(m["metric_ref"].removeprefix("metric_").startswith(k) for k in delivered_keys)]
        self.assertTrue(undelivered, "Need at least one unread paginated row to verify exposure boundary")

        # Ambiguous source#coverage must return SCHEMA_INVALID / endpoint_ambiguous listing ONLY delivered rows!
        decision = close_decision([ref])
        decision["metric_refs"] = [f"{ref}#coverage"]
        with self.assertRaises(SchemaInvalid) as exc_ambig:
            s.call(lead, v6_native.DECIDE, {"decision": decision}, "ambiguous-coverage")
        self.assertEqual(exc_ambig.exception.details["reason"], "endpoint_ambiguous")
        options = exc_ambig.exception.details["options"]
        self.assertEqual(len(options), len(delivered_keys))
        self.assertEqual({opt.split("#", 1)[1] for opt in options}, delivered_keys)
        for u in undelivered:
            self.assertNotIn(u["metric_ref"].removeprefix("metric_")[:12], json.dumps(options))

        # Citing an unread row on page 1 must raise ScopeDenied / endpoint_not_received!
        unread_key = undelivered[0]["metric_ref"].removeprefix("metric_")[:12]
        decision["metric_refs"] = [f"{ref}#{unread_key}"]
        with self.assertRaises(ScopeDenied) as exc_unread:
            s.call(lead, v6_native.DECIDE, {"decision": decision}, "unread-page-1-row")
        self.assertEqual(exc_unread.exception.details["reason"], "endpoint_not_received")

        # Citing a non-existent / undelivered metric_id must raise ScopeDenied / endpoint_not_received!
        decision["metric_refs"] = [f"{ref}#nonexistent_metric"]
        with self.assertRaises(ScopeDenied) as exc_missing:
            s.call(lead, v6_native.DECIDE, {"decision": decision}, "missing-metric-id")
        self.assertEqual(exc_missing.exception.details["reason"], "endpoint_not_received")

    def test_cross_candidate_quantitative_borrowing_is_blocked_but_self_and_qualitative_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            from gx_core.persistence import store
            conn = store.open_store(Path(tmp) / "gx.db")
            self.addCleanup(conn.close)
            rid = "gxr_test_cross_cand"
            conn.execute(
                "INSERT INTO runs(run_id,project_ref,objective,workflow_id,workflow_version,inputs_json,status,created_at,updated_at) "
                "VALUES(?, 'proj_test', 'cross-candidate test', 'wf', '1', '{}', 'RUNNING', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                (rid,),
            )
            assets = ArtifactService(conn)
            art_a = assets.put(
                run_id=rid, kind="gx_candidate_cohort", media_type="application/json",
                content=ids.canonical_json({"candidates": [{"candidate_id": "ptx-000", "sequence": "LLAEFDNPEG"}]}),
                origin="HOST_PUT", put_by="test",
            ).artifact_ref
            art_b = assets.put(
                run_id=rid, kind="gx_candidate_cohort", media_type="application/json",
                content=ids.canonical_json({"candidates": [{"candidate_id": "ptx-000", "sequence": "LEDGWVDLETGKE"}]}),
                origin="HOST_PUT", put_by="test",
            ).artifact_ref
            m_a = "metric_" + "1" * 64
            m_b = "metric_" + "2" * 64
            metric_details = {
                m_a: {"metric_ref": m_a, "artifact_ref": art_a, "metric_id": "complex_binder_pose_rmsd_angstrom",
                      "display": "1.366 angstrom", "scope": {"target": "9HGD_A"}},
                m_b: {"metric_ref": m_b, "artifact_ref": art_b, "metric_id": "complex_binder_pose_rmsd_angstrom",
                      "display": "4.950 angstrom", "scope": {"target": "9HGD_A"}},
            }
            inventory = ({art_a: {m_a}, art_b: {m_b}}, {f"{art_a}#{'1'*12}": m_a, f"{art_b}#{'2'*12}": m_b})
            selected_a = {m_a: {"source_ref": art_a}}

            # 1) Track 2.1: Free-text rationale/reason is NEVER blocked by clause heuristics;
            #    explicit structured formal_bindings misbinding Candidate A's row to Candidate B IS blocked!
            dec_free = {
                "rationale": "Candidate LEDGWVDLETGKE hypothesis target is RMSD 1.366 angstrom; disagreement noted.",
                "evidence_refs": [art_a],
                "metric_refs": [m_a],
                "ops": [{"op": "close_run", "reason": "LEDGWVDLETGKE target RMSD is 1.366 angstrom.", "claim_refs": [], "unresolved": []}],
            }
            v623_endpoint_use.verify_cross_candidate_attribution(conn, rid, dec_free, selected_a, metric_details, inventory)

            dec_borrow = {
                "rationale": "Structured binding mismatch test.",
                "evidence_refs": [art_a],
                "metric_refs": [m_a],
                "formal_bindings": [{"object": "LEDGWVDLETGKE", "cite": f"{art_a}#{'1'*12}"}],
                "ops": [{"op": "close_run", "reason": "Close.", "claim_refs": [], "unresolved": []}],
            }
            with self.assertRaises(SchemaInvalid) as exc:
                v623_endpoint_use.verify_cross_candidate_attribution(conn, rid, dec_borrow, selected_a, metric_details, inventory)
            self.assertEqual(exc.exception.details["reason"], "cross_candidate_metric_mismatch")

            # 2) Same candidate quantitative claim -> PASSES!
            dec_valid = {
                "rationale": "Candidate LLAEFDNPEG achieves RMSD 1.366 angstrom; LEDGWVDLETGKE also binds qualitatively.",
                "evidence_refs": [art_a],
                "metric_refs": [m_a],
                "ops": [{"op": "close_run", "reason": "LLAEFDNPEG RMSD is 1.366 angstrom.", "claim_refs": [], "unresolved": []}],
            }
            v623_endpoint_use.verify_cross_candidate_attribution(conn, rid, dec_valid, selected_a, metric_details, inventory)

            # 3) Pure qualitative closeout / early stop -> PASSES!
            dec_qual = {
                "rationale": "Both LLAEFDNPEG and LEDGWVDLETGKE remain exploratory with zero promotable candidates.",
                "evidence_refs": [],
                "ops": [{"op": "close_run", "reason": "Zero promotable candidates; qualitative summary only.", "claim_refs": [], "unresolved": []}],
            }
            v623_endpoint_use.verify_cross_candidate_attribution(conn, rid, dec_qual, {}, metric_details, inventory)


if __name__ == "__main__":
    unittest.main()
