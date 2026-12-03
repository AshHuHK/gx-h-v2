"""Track 1 Item 2 tests: counterevidence projection from full module report findings,
scoped ordinary-dispatch lineage, consistent-read precompute + short write tx freshness,
unrelated updates committing cleanly, auto-recompute on supporting drift, and refresh on
late substantive counterevidence arrival."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.domain import ids
from gx_core.errors import ScopeDenied, StaleRevision
from gx_core.p0 import v6_claims, v6_decisions, v62_reports, v623_endpoint_use
from gx_core.persistence import store


class TestTrack1CounterevidenceAndShortTx(unittest.TestCase):
    def _setup(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        conn = store.open_store(Path(tmp) / "gx.db")
        self.addCleanup(conn.close)
        rid = "gxr_track1_item2"
        conn.execute(
            "INSERT INTO runs(run_id,project_ref,objective,workflow_id,workflow_version,inputs_json,status,created_at,updated_at) "
            "VALUES(?, 'proj_t1', 'test counterevidence', 'wf', '1', '{}', 'RUNNING', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
            (rid,),
        )
        return conn, rid, ArtifactService(conn)

    def _put_module_report(self, conn, rid, assets, *, module_id="mod_inst_1", scope="module:mod_inst_1",
                           goal_version=1, findings=None, verified_metrics=None):
        bundle = {
            "schema": "gx.v623.module_report_bundle.1",
            "module_instance_id": module_id,
            "module_id": "ad_hoc",
            "module_version": "1",
            "round": 1,
            "version": 1,
            "goal_version": goal_version,
            "scope": scope,
            "status": "SUCCEEDED",
            "findings": findings or [],
            "gaps": [],
            "next_steps": [],
            "artifact_refs": [],
            "verified_metrics": verified_metrics or [],
        }
        ref = assets.put(
            run_id=rid,
            kind="module_report_bundle",
            media_type="application/json",
            content=ids.canonical_json(bundle),
            origin="HOST_PUT",
            put_by="test",
        ).artifact_ref
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            conn.execute(
                "INSERT OR IGNORE INTO v62_modules(module_instance_id,run_id,scope,branch_id,module_id,module_version,"
                "goal_version,round,focus,expected_delivery,status,parent_task_id,parent_context_ref,open_key,"
                "request_sha256,receipt_json,grant_json,budget_ref,budget_json,snapshot_json,wake_json) "
                "VALUES(?,?,?,'br1','ad_hoc','1',?,1,'focus','out','COMPLETED','t_parent','ctx1',?,"
                "'sha_req','{}','{}','bref','{}','{}','[]')",
                (module_id, rid, scope, goal_version, f"open_{module_id}"),
            )
            # Note: receipt_json intentionally has NO 'counterevidence' key (matching real production receipts!).
            conn.execute(
                "INSERT INTO v62_module_reports(module_instance_id,run_id,report_ref,operation_key,request_sha256,receipt_json) "
                "VALUES(?,?,?,?,?,?)",
                (module_id, rid, ref, f"rep_{module_id}", "sha_rep", ids.canonical_json({"report_ref": ref, "source_refs": []})),
            )
        finally:
            conn.execute("PRAGMA foreign_keys = ON")
        return ref, bundle

    def _insert_hypothesis(self, conn, rid, hid, rev, doc):
        conn.execute(
            "INSERT OR REPLACE INTO hypotheses(hypothesis_id,run_id,head_revision,created_by,created_at) "
            "VALUES(?,?,?, 'lead', '2026-01-01T00:00:00Z')",
            (hid, rid, rev),
        )
        conn.execute(
            "INSERT INTO hypothesis_revisions(hypothesis_id,revision,parent_revision,document_json,sha256,"
            "author_principal,author_task_id,proposal_id,created_at) VALUES(?,?,?,?,?,'lead','t1','p1','2026-01-01T00:00:00Z')",
            (hid, rev, rev - 1 if rev > 1 else None, ids.canonical_json(doc), ids.sha256_of_obj(doc)),
        )

    def test_counterevidence_projected_from_full_findings_preserving_status_and_visibility(self):
        conn, rid, assets = self._setup()
        vis_src = "gxa_visible_counter_src"
        priv_src = "gxa_private_module_src"
        report_ref, bundle = self._put_module_report(
            conn, rid, assets,
            findings=[
                {
                    "kind": "counterevidence",
                    "text": "Replicate 2 contradicts binding hypothesis.",
                    "source_refs": [vis_src, priv_src],
                    "evidence_status": "VERIFIED",
                },
                {
                    "kind": "finding",
                    "text": "Supporting observation.",
                    "source_refs": ["gxa_support_only"],
                },
            ],
        )
        # Reuse of v62_reports.project_counterevidence preserves original refs, evidence_status, visibility scope
        proj_scoped = v62_reports.project_counterevidence(
            bundle, report_ref=report_ref, scope="module:mod_inst_1",
            visible_refs={report_ref, vis_src}, include_metadata=True,
        )
        self.assertEqual(len(proj_scoped), 1)
        self.assertEqual(proj_scoped[0]["source_refs"], [vis_src])
        self.assertEqual(proj_scoped[0]["evidence_status"], "VERIFIED")
        self.assertEqual(proj_scoped[0]["visibility_scope"]["scope"], "module:mod_inst_1")
        self.assertEqual(proj_scoped[0]["visibility_scope"]["redacted_out_of_scope_refs"], 1)

        # v6_claims.collect_lineage inherits counterevidence from full findings even though receipt_json has none!
        decision = {"evidence_refs": [report_ref], "ops": []}
        lineage = v6_claims.collect_lineage(
            conn, rid, "t1", "l1", "ctx1", decision,
            goal_version=1, include_goal_claims=False, visible_refs={report_ref, vis_src},
        )
        self.assertIn(report_ref, lineage["inherited_counterevidence_refs"])
        self.assertIn(vis_src, lineage["inherited_counterevidence_refs"])
        self.assertNotIn(priv_src, lineage["inherited_counterevidence_refs"])
        self.assertEqual(len(lineage["counterevidence_records"]), 1)
        self.assertEqual(lineage["counterevidence_records"][0]["evidence_status"], "VERIFIED")

    def test_ordinary_dispatch_skips_unrelated_goal_claims_and_commits_on_unrelated_updates(self):
        conn, rid, assets = self._setup()
        # Insert an unrelated adopted claim in the same run
        self._insert_hypothesis(conn, rid, "hyp_unrelated", 1, {
            "schema": v6_claims.SCHEMA,
            "hypothesis_id": "hyp_unrelated",
            "revision": 1,
            "claim_revision_id": "hyp_unrelated@1",
            "evidence_refs": ["gxa_unrelated_ev"],
            "inherited_evidence_refs": ["gxa_unrelated_ev"],
            "inherited_counterevidence_refs": [],
        })
        decision = {"evidence_refs": ["gxa_current_ev"], "ops": [{"op": "add_node", "node": "n1"}]}
        lineage, snap = v6_claims.prepare_lineage(
            conn, rid, "t1", "l1", "ctx1", decision, goal_version=1, closing=False
        )
        # Ordinary dispatch must NOT scan unrelated goal_version hypotheses!
        self.assertEqual(snap["hypothesis_heads"], {})
        self.assertNotIn("gxa_unrelated_ev", lineage["covered_evidence_refs"])

        # Unrelated update lands after prepare(): new unrelated hypothesis & unrelated event
        self._insert_hypothesis(conn, rid, "hyp_other_branch", 1, {
            "schema": v6_claims.SCHEMA,
            "hypothesis_id": "hyp_other_branch",
            "revision": 1,
            "claim_revision_id": "hyp_other_branch@1",
            "evidence_refs": ["gxa_other_ev"],
        })
        freshness = v6_claims.check_lineage_freshness(conn, rid, snap)
        self.assertEqual(freshness["status"], "fresh")

    def test_closeout_freshness_distinguishes_recompute_vs_substantive_counterevidence(self):
        conn, rid, assets = self._setup()
        decision = {"evidence_refs": [], "ops": [{"op": "close_run", "reason": "Close"}]}
        lineage, snap = v6_claims.prepare_lineage(
            conn, rid, "t1", "l1", "ctx1", decision, goal_version=1, closing=True
        )
        self.assertEqual(v6_claims.check_lineage_freshness(conn, rid, snap)["status"], "fresh")

        # Case 1: Supporting-only hypothesis arrives after prepare() -> auto-recomputable ("recompute" -> GraphAdvanced)
        self._insert_hypothesis(conn, rid, "hyp_support", 1, {
            "schema": v6_claims.SCHEMA,
            "hypothesis_id": "hyp_support",
            "revision": 1,
            "claim_revision_id": "hyp_support@1",
            "evidence_refs": ["gxa_supp_1"],
            "level": "open",
            "publication": {"direction": "supported", "opposing_refs": []},
        })
        f_recomp = v6_claims.check_lineage_freshness(conn, rid, snap)
        self.assertEqual(f_recomp["status"], "recompute")

        # Re-prepare on updated snapshot
        lineage2, snap2 = v6_claims.prepare_lineage(
            conn, rid, "t1", "l1", "ctx1", decision, goal_version=1, closing=True
        )
        self.assertIn("gxa_supp_1", lineage2["covered_evidence_refs"])

        # Case 2: Substantive new counterevidence module report arrives after prepare() -> new_counterevidence!
        rep_ref, _ = self._put_module_report(
            conn, rid, assets, module_id="mod_late_ce", scope="module:mod_late_ce",
            findings=[{
                "kind": "counterevidence",
                "text": "Late orthogonal test disproved the hypothesis.",
                "source_refs": ["gxa_late_ce_src"],
                "evidence_status": "VERIFIED",
            }],
        )
        f_ce = v6_claims.check_lineage_freshness(conn, rid, snap2)
        self.assertEqual(f_ce["status"], "new_counterevidence")
        self.assertIn(rep_ref, f_ce["counterevidence_reports"])
        self.assertIn("gxa_late_ce_src", f_ce["counterevidence_refs"])

        # Case 3: Inherited counterevidence ref still obeys original metric delivery rules (undelivered metric rejected)
        m_ce = "metric_" + "9" * 64
        inventory = ({rep_ref: {m_ce}}, {f"{rep_ref}#{'9'*12}": m_ce})
        dec_undeliv = {
            "rationale": "Cite undelivered metric from inherited report.",
            "evidence_refs": [rep_ref],
            "metric_refs": [f"{rep_ref}#{'9'*12}"],
            "ops": [{"op": "close_run", "reason": "Close"}],
        }
        with self.assertRaises(ScopeDenied) as exc_sd:
            v623_endpoint_use.verify(
                conn, {"task_id": "t1", "goal_version": 1},
                {"run_id": rid, "lease_id": "l1", "thread_id": "th1"},
                "turn1", dec_undeliv, inventory, closing=True,
                claim_covered_refs=[rep_ref, "gxa_late_ce_src"],
            )
        self.assertEqual(exc_sd.exception.details["reason"], "endpoint_not_received")

    def test_live_close_interleaved_substantive_counterevidence_refreshes_lead_then_closes(self):
        from acceptance.v622.test_close import CloseStudy, close_decision
        from gx_core.p0 import v6_native

        tmp = self.enterContext(tempfile.TemporaryDirectory())
        with CloseStudy(Path(tmp) / "run") as s:
            lead = s.lead
            decision = close_decision([])
            decision["stop_reason"] = "INSUFFICIENT_DATA"
            decision["rationale"] = "Closing on current preliminary evidence."

            orig_prepare = v6_decisions.prepare
            injected = {"done": False}

            def interleave_counterevidence(*args, **kwargs):
                plan = orig_prepare(*args, **kwargs)
                if not injected["done"]:
                    injected["done"] = True
                    # Substantive new counterevidence arrives strictly AFTER prepare() and BEFORE commit()!
                    self._insert_hypothesis(s.conn, s.run_id, "hyp_concurrent_ce", 1, {
                        "schema": v6_claims.SCHEMA,
                        "hypothesis_id": "hyp_concurrent_ce",
                        "revision": 1,
                        "claim_revision_id": "hyp_concurrent_ce@1",
                        "claim_ref": "gxa_late_counter_claim",
                        "evidence_refs": ["gxa_late_counter_ev"],
                        "level": "contested",
                        "publication": {"direction": "opposed", "opposing_refs": ["gxa_late_counter_ev"]},
                    })
                return plan

            with patch.object(v6_decisions, "prepare", interleave_counterevidence):
                with self.assertRaises(StaleRevision) as stale:
                    s.call(lead, v6_native.DECIDE, {"decision": decision}, "close-race-ce")
            self.assertEqual(stale.exception.details["reason"], "new_counterevidence_arrived")
            self.assertIn("gxa_late_counter_ev", stale.exception.details["counterevidence_refs"])
            # Lead task was superseded so scheduler immediately spawns a refreshed Lead to judge the new counterevidence!
            refreshed_lead = s.next_actor("run")
            self.assertNotEqual(refreshed_lead.task_id, lead.task_id)
            updated_dec = close_decision([])
            updated_dec["stop_reason"] = "INSUFFICIENT_DATA"
            updated_dec["rationale"] = "Evaluated late counterevidence; closing with updated judgment."
            closed = s.call(refreshed_lead, v6_native.DECIDE, {"decision": updated_dec}, "close-after-ce")
            self.assertIn("gxa_late_counter_ev", closed.get("inherited_claim_counterevidence_refs", []))
            s.advance()
            self.assertEqual(s.rows("SELECT status FROM v6_goals"), [{"status": "CLOSED"}])


if __name__ == "__main__":
    unittest.main()
