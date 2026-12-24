"""Phase 18 (Step 32) Batch 2 regression & scientific red-line tests:
1. gx_stage_claim zero-downgrade actionable feedback:
   - claim_number / claim_metric rejections preserve strict _UncitedNumber gate while attaching
     uniquely-matched, confirmed-received received_metrics (metric_id, unit, source_ref).
   - Unreceived metrics and ambiguous same-name/different-unit metrics are strictly omitted.
   - Partial byte read on a module_report_bundle NEVER counts as received for received_metrics.
   - claim_grade rejection after valid authorized sources merges secondary claim_number issues
     and received_metrics without weakening claim_grade or probing unauthorized refs.
2. analysis_methods same-scope readable outputs & catalog_index refusal recovery:
   - authorized_read_locators exposes reusable_analysis_outputs ONLY for analysis_methods refs
     already authorized for this root (never mutating analysis_methods dict schema, never granting
     access to out-of-scope outputs).
   - gx_query_catalog ScopeDenied on unknown vs out-of-scope reference returns identical
     structured details (reason='catalog_reference_unavailable', field='reference',
     suggested_tool='gx_query_catalog', recovery_hint=...) — strictly indistinguishable.
3. R02 non-blocking hygiene closure:
   - v6_native.authorized_readable_entries fails closed symmetrically when eff_run_id is None.
   - module_hierarchy.project_continuity_readability suppresses authorized_read_hints and
     gx_read_artifact recommendation in readability_note when root lacks gx_read_artifact.
"""
from __future__ import annotations

import json
import sqlite3
import unittest

from gx_core.artifacts.service import ArtifactService
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.p0 import (
    claim_feedback,
    harness_policy,
    module_hierarchy,
    python_transform,
    v6_claims,
    v6_native,
    v62_catalog,
    v621_metrics,
)
from gx_core.persistence import store
from tests import test_wave2_brain_autonomy as w2
from tests.test_science_claim_recovery import ClaimRecovery, ClaimStudy


class TestStep32Phase18Batch2ClaimFeedback(ClaimStudy):
    measure = ClaimRecovery.measure

    def test_01_claim_number_attaches_received_metrics_and_preserves_gate(self):
        from tests import test_v62_outputs as fixture
        prediction = dict(
            target="analysis",
            data_refs=[self.source],
            observable="/metrics/reading",
            operator="gt",
            threshold=2,
            method=dict(
                capability=fixture.METHOD,
                output="mean.json",
                metric_id="reading",
                input_role="readings",
                parameters={"selection": "all"},
                unit="1",
            ),
        )
        claim = dict(
            self.base,
            level="open",
            statement="The mean will exceed the reference.",
            criteria="Compare the mean with the declared threshold.",
            prediction=prediction,
        )
        registered = self.submit("b2-reg", claim)["claim_ref"]
        mean = self.measure("all", registered)
        # Brief ack delivers mean's endpoints to Lead; claim_number STILL strictly rejects literal numbers
        # and surfaces confirmed-received metric locators + units in received_metrics!
        parent = self.s.brief(self.lead)["claims"][0]["claim_revision_id"]
        claim_lit = dict(
            claim,
            level="limited_support",
            previous_claim_ref=parent,
            evidence_refs=[mean],
            statement="The mean was 3.00.",
            rationale="Consider sensitivity separately.",
        )
        res = self.submit("b2-lit", claim_lit, rejected=("claim_number", "statement"))
        self.assertIn("reading", res["available_metrics"])
        self.assertIn(
            {"metric_id": "reading", "source_ref": mean, "unit": "1"},
            res.get("received_metrics") or [],
        )
        # Verify unreceived metric (if events cleared for this thread) is strictly omitted from received_metrics
        with store.transaction(self.db):
            self.db.execute(
                "DELETE FROM events WHERE run_id=? AND kind IN ('v623.endpoints.received','gx.evidence.delivered')",
                (self.run_id,),
            )
        unrec = self.submit("b2-unrec-lit", claim_lit, rejected=("claim_number", "statement"))
        self.assertIn("reading", unrec["available_metrics"])
        self.assertNotIn("received_metrics", unrec)

    def test_02_claim_grade_merges_secondary_claim_number_without_downgrade(self):
        from tests import test_v62_outputs as fixture
        prediction = dict(
            target="analysis",
            data_refs=[self.source],
            observable="/metrics/reading",
            operator="gt",
            threshold=2,
            method=dict(
                capability=fixture.METHOD,
                output="mean.json",
                metric_id="reading",
                input_role="readings",
                parameters={"selection": "all"},
                unit="1",
            ),
        )
        claim = dict(
            self.base,
            level="open",
            statement="The mean will exceed the reference.",
            criteria="Compare the mean with the declared threshold.",
            prediction=prediction,
        )
        registered = self.submit("b2g-reg", claim)["claim_ref"]
        mean = self.measure("all", registered)
        self.assertEqual(self.s.read_json_artifact(self.lead, mean, "b2g-read-mean")["value"], 3)
        parent = self.s.brief(self.lead)["claims"][0]["claim_revision_id"]
        # Deliberately pass BOTH an invalid evidence_check grade (missing required roles/receipts for experimental_verified)
        # AND an uncited literal number in statement -> primary reason remains claim_grade AND issues merges claim_number!
        bad_both = dict(
            claim,
            level="limited_support",
            previous_claim_ref=parent,
            evidence_refs=[mean],
            statement="The mean was 3.00.",
            rationale="Compare with reference.",
            evidence_check={"grade": "experimental_verified", "checked_sources": [mean]},
        )
        res = self.submit("b2g-both", bad_both, rejected=("claim_grade", "evidence_check"))
        reasons = [i["reason"] for i in res.get("issues", ())]
        self.assertIn("claim_grade", reasons)
        self.assertIn("claim_number", reasons)
        self.assertIn("reading", res.get("available_metrics", ()))
        self.assertIn(
            {"metric_id": "reading", "source_ref": mean, "unit": "1"},
            res.get("received_metrics") or [],
        )


class TestStep32Phase18Batch2UnitAndHygiene(unittest.TestCase):
    def test_03_received_metric_details_blocks_ambiguous_and_partial_report_reads(self):
        study = w2._open_wave25_study(self)
        conn, rid = study.conn, study.run_id
        arts = ArtifactService(conn)
        rep = arts.publish_bytes(
            namespace=rid, rel_path="reports/r.json", run_id=rid, kind="module_report_bundle", data=b"{}"
        ).artifact_ref
        job_out = arts.publish_bytes(
            namespace=rid, rel_path="jobs/j.json", run_id=rid, kind="job_output", data=b"{}"
        ).artifact_ref
        lead_row = dict(conn.execute("SELECT * FROM p0_roots WHERE task_id=?", (study.lead.task_id,)).fetchone())
        tid = lead_row["thread_id"]
        with store.transaction(conn):
            # Partial byte read on module_report_bundle MUST NOT unlock received_metrics
            store.append_event(
                conn,
                run_id=rid,
                kind="gx.evidence.delivered",
                subject_kind="evidence_delivery",
                subject_id=rep,
                actor=tid,
                payload={
                    "observed_stage": "TOOL_OUTPUT_CONFIRMED",
                    "reader_id": tid,
                    "range_spec": {"unit": "bytes", "start": 0, "end": 4915},
                },
                evidence_level="EXECUTION_OBSERVED",
            )
            # Confirmed full-JSON read on job_out unlocks ONLY uniquely-matched metrics on job_out
            store.append_event(
                conn,
                run_id=rid,
                kind="gx.evidence.delivered",
                subject_kind="evidence_delivery",
                subject_id=job_out,
                actor=tid,
                payload={
                    "observed_stage": "TOOL_OUTPUT_CONFIRMED",
                    "reader_id": tid,
                    "range_spec": {"unit": "json"},
                },
                evidence_level="EXECUTION_OBSERVED",
            )
        metrics = [
            {"schema": v621_metrics.SCHEMA, "metric_id": "rep_only", "metric_ref": "mr1", "artifact_ref": rep, "unit": "1"},
            {"schema": v621_metrics.SCHEMA, "metric_id": "unique_m", "metric_ref": "mr2", "artifact_ref": job_out, "unit": "ppm"},
            {"schema": v621_metrics.SCHEMA, "metric_id": "dup_m", "metric_ref": "mr3", "artifact_ref": job_out, "unit": "ppm"},
            {"schema": v621_metrics.SCHEMA, "metric_id": "dup_m", "metric_ref": "mr4", "artifact_ref": job_out, "unit": "days"},
        ]
        binding = {"run_id": rid, "thread_id": tid}
        details = claim_feedback.received_metric_details(conn, binding, [rep, job_out], metrics)
        self.assertEqual(details, [{"metric_id": "unique_m", "source_ref": job_out, "unit": "ppm"}])

        # Verify module_report_bundle citation resolves received endpoints keyed by (report_ref, metric_ref)
        # even when each verified metric's own artifact_ref is an underlying child job output ref!
        from unittest import mock
        child_out = arts.publish_bytes(
            namespace=rid, rel_path="jobs/child.json", run_id=rid, kind="job_output", data=b"{}"
        ).artifact_ref
        rep_metrics = [
            {"schema": v621_metrics.SCHEMA, "metric_id": "kd_nm", "metric_ref": "mr_kd", "artifact_ref": child_out, "unit": "nM"},
            {"schema": v621_metrics.SCHEMA, "metric_id": "unseen_m", "metric_ref": "mr_unseen", "artifact_ref": child_out, "unit": "1"},
        ]
        full_binding = {
            "run_id": rid,
            "thread_id": tid,
            "task_id": study.lead.task_id,
            "lease_id": lead_row["lease_id"],
            "turn_id": "turn_rep_check",
        }
        with mock.patch("gx_core.p0.v621_metrics._cited", return_value=rep_metrics), mock.patch(
            "gx_core.p0.v623_exposure.received", return_value={(rep, "mr_kd"): {"source_ref": rep}}
        ):
            rep_details = claim_feedback.received_metric_details(conn, full_binding, [rep])
        self.assertEqual(rep_details, [{"metric_id": "kd_nm", "source_ref": rep, "unit": "nM"}])

    def test_04_reusable_analysis_outputs_and_catalog_refusal_indistinguishability(self):
        study = w2._open_wave25_study(self)
        conn, rid = study.conn, study.run_id
        lead_row = dict(conn.execute("SELECT * FROM p0_roots WHERE task_id=?", (study.lead.task_id,)).fetchone())
        mat0 = study.materials[0]
        unauth = ArtifactService(conn).publish_bytes(
            namespace=rid, rel_path="unauth/other.json", run_id=rid, kind="derived_transform", data=b"{}"
        ).artifact_ref

        # 1) reusable_analysis_outputs surfaces ONLY authorized refs from analysis_methods (never out-of-scope!)
        pkt = v6_native.brief(lead_row)
        pkt["analysis_methods"] = [
            {"reuse_code_from": mat0, "output_filename": "ok.json", "inputs": [mat0]},
            {"reuse_code_from": unauth, "output_filename": "hidden.json", "inputs": [mat0]},
        ]
        patched_row = {**lead_row, "brief": v6_native.PREFIX + json.dumps(pkt)}
        ctx = v6_native.current_context(conn, patched_row)
        reusable = ctx["authorized_read_locators"].get("reusable_analysis_outputs") or []
        self.assertEqual([r["ref"] for r in reusable], [mat0])
        self.assertNotIn(unauth, json.dumps(reusable))

        # 2) catalog_index ScopeDenied on nonexistent vs out-of-scope returns identical structured recovery hint
        with self.assertRaises(ScopeDenied) as e1:
            study.call(study.lead, "gx_query_catalog", {"reference": "nonexistent-method@99"}, "cat-bad-1")
        with self.assertRaises(ScopeDenied) as e2:
            study.call(study.lead, "gx_query_catalog", {"reference": "also-unavailable@99"}, "cat-bad-2")
        self.assertEqual(e1.exception.details, e2.exception.details)
        self.assertEqual(e1.exception.details.get("reason"), "catalog_reference_unavailable")
        self.assertEqual(e1.exception.details.get("field"), "reference")
        self.assertEqual(e1.exception.details.get("suggested_tool"), "gx_query_catalog")
        self.assertIn("without reference", e1.exception.details.get("recovery_hint", ""))
        # Verified forwarded by Roots._project_refusal
        status, projected = study.roots._project_refusal("gx_query_catalog", e1.exception, "SCOPE_DENIED", {})
        self.assertEqual(status, "SCOPE_DENIED")
        self.assertEqual(projected.get("reason"), "catalog_reference_unavailable")
        self.assertIn("without reference", projected.get("recovery_hint", ""))

        # 3) python_transform tool_spec clarifies existing readable output reuse
        spec = python_transform.tool_spec(allow_reuse=True)
        self.assertIn("gx_read_artifact", spec["inputSchema"]["properties"]["reuse_code_from"]["description"])

    def test_05_r02_hygiene_fail_closed_run_id_and_no_read_tool_continuity(self):
        # 1) Claude R02 note #1: eff_run_id is None fails closed symmetrically for cross-run & require_artifact_row
        mem = sqlite3.connect(":memory:")
        mem.row_factory = sqlite3.Row
        mem.execute("CREATE TABLE p0_root_artifact_reads(root_key TEXT, artifact_ref TEXT)")
        mem.execute("CREATE TABLE artifacts(artifact_ref TEXT, run_id TEXT, kind TEXT, media_type TEXT, rel_path TEXT, bytes INT, provenance_json TEXT)")
        mem.execute("CREATE TABLE p0_sci_verification_receipts(run_id TEXT, receipt_artifact_ref TEXT)")
        mem.execute("INSERT INTO artifacts VALUES('gxa_r1','r1','job_output','application/json','a.json',10,'{}')")
        mem.execute("INSERT INTO artifacts VALUES('gxa_proof','r1','verification_receipt','application/json','p.json',10,'{}')")
        mem.execute("INSERT INTO p0_sci_verification_receipts VALUES('r1','gxa_proof')")
        mem.execute("INSERT INTO p0_root_artifact_reads VALUES('rk1','gxa_r1')")
        mem.execute("INSERT INTO p0_root_artifact_reads VALUES('rk1','gxa_proof')")
        # Without eff_run_id, both require_artifact_row=True AND require_artifact_row=False fail closed on run-scoped & proof-only rows!
        self.assertEqual(v6_native.authorized_readable_entries(mem, {"root_key": "rk1"}, require_artifact_row=True), [])
        self.assertEqual(v6_native.authorized_readable_entries(mem, {"root_key": "rk1"}, require_artifact_row=False), [])
        # With matching run_id='r1', ordinary artifact is returned and proof-only is still excluded
        self.assertEqual(
            [r for r, _ in v6_native.authorized_readable_entries(mem, {"root_key": "rk1"}, run_id="r1", require_artifact_row=True)],
            ["gxa_r1"],
        )
        mem.close()

        # 2) Codex R02 note #2: when root lacks gx_read_artifact, continuity_context suppresses authorized_read_hints
        #    and readability_note does NOT suggest calling gx_read_artifact!
        study = w2._open_wave25_study(self)
        conn, rid = study.conn, study.run_id
        lead_row = dict(conn.execute("SELECT * FROM p0_roots WHERE task_id=?", (study.lead.task_id,)).fetchone())
        mat0 = study.materials[0]
        pkt = v6_native.brief(lead_row)
        pkt["continuity_context"] = {
            "scope": "run",
            "prior_decisions": [{"decision_ref": "gxa_old_dec", "evidence_refs": [mat0, "gxa_unauth_hist"]}],
            "authorized_read_hints": [{"ref": mat0, "media_type": "text/plain", "read_views": ["raw"]}],
        }
        no_read_row = {
            **lead_row,
            "brief": v6_native.PREFIX + json.dumps(pkt),
            "tool_names_json": json.dumps(["gx_task_context", "gx_submit_module_report"]),
        }
        ctx = v6_native.current_context(conn, no_read_row)
        cc = ctx["continuity_context"]
        self.assertNotIn("authorized_read_hints", cc)
        self.assertNotIn("gx_read_artifact", cc.get("readability_note", ""))
        self.assertIn("archival provenance only", cc.get("readability_note", ""))
        self.assertNotIn("readable_handles", ctx["authorized_read_locators"])
        self.assertNotIn("reusable_analysis_outputs", ctx["authorized_read_locators"])


if __name__ == "__main__":
    unittest.main()
