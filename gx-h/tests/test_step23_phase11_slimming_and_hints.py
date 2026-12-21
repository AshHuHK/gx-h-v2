"""Step 23 (Phase 11) deterministic tests for E1 (delivery-only claim slimming) and E3 (attribution & typed draft hints)."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from acceptance.v62a.interleavings_fixture import branch as decision_branch, draft as decision_draft
from gx_core.domain import ids
from gx_core.native_release import native_state
from gx_core.p0 import (
    capability_views,
    harness_policy,
    manifest,
    research_report,
    v6_claims,
    v6_goal,
    v6_native,
    v62_maturity,
    v62b_handoff,
)
from gx_core.persistence import store
from tests import test_v62_outputs as outputs_fixture
from tests.scripted_read_transport import ConfirmedCloseStudy
from tests.test_v6_prospective_jobs import instrument_package


def _make_source(
    ref: str,
    *,
    source_class: str = "input",
    record_nature: str = "analysis",
    job_status: str | None = None,
    alias: str | None = None,
    prov: dict | None = None,
    extra: dict | None = None,
) -> dict:
    rec = {
        "ref": alias or ref,
        "artifact_ref": ref,
        "sha256": "a" * 64,
        "kind": "derived_transform" if source_class == "input" else "job_output",
        "source_class": source_class,
        "record_nature": record_nature,
        "output_provenance": prov
        if prov is not None
        else {
            "applicability_scopes": [],
            "artifact_ref": ref,
            "data_refs": [],
            "dependencies": {
                "acquisition": [],
                "data": [],
                "processing": [],
                "publication": [],
                "sample": [],
                "sampling": [],
                "source": [],
            },
            "original_inputs_grounded": False,
            "nature": record_nature,
            "upstream_natures": [record_nature],
        },
    }
    if job_status is not None:
        rec["job_status"] = job_status
    if extra:
        rec.update(extra)
    return rec


def _make_metric(ref: str, metric_id: str = "reading") -> dict:
    return {
        "schema": "gx.verified_metric/1",
        "artifact_ref": ref,
        "metric_id": metric_id,
        "metric_ref": "metric_" + ("b" * 64),
        "display": "14824/14838 (0.999)",
        "value": 0.999056,
        "raw_value": "0.99905647661409893516646448308397358134519477018466",
        "unit": "1",
        "admission_sha256": "c" * 64,
        "manifest_sha256": "d" * 64,
    }


class TestStep23Phase11E1DeliveryClaimSlimming(unittest.TestCase):
    def test_01_e1_shared_is_registered_claim_and_projection_guards(self):
        # 1) Single shared predicate v6_claims.is_registered_claim covers staging & delivery forms
        self.assertTrue(v6_claims.is_registered_claim({"prediction": {"target": "analysis"}}))
        self.assertTrue(v6_claims.is_registered_claim({"prediction": None}))
        self.assertTrue(v6_claims.is_registered_claim({"maturity": {"registration": {"event_id": 7}}}))
        self.assertTrue(v6_claims.is_registered_claim({"statement": "x"}, prior={"maturity": {"registration": {"event_id": 7}}}))
        self.assertFalse(v6_claims.is_registered_claim({"statement": "x", "maturity": {"registration": None}}))
        self.assertFalse(v6_claims.is_registered_claim(None))

        # 2) Positive: safe unregistered claim (input + SUCCEEDED computed_result + identical non-empty metrics)
        s_in = _make_source("gxa_01_input", source_class="input", record_nature="analysis")
        s_job = _make_source("gxa_02_job", source_class="computed_result", record_nature="analysis", job_status="SUCCEEDED")
        metric = _make_metric("gxa_02_job")
        base_claim = {
            "claim_revision_id": "gxh_01@1",
            "hypothesis_id": "gxh_01",
            "statement": "reading = 14824/14838 (0.999).",
            "scope": "Nov 1-10, 2024 UTC",
            "level": "insufficient",
            "qualitative_notes": {"status": "UNVERIFIED", "statement": "Author explanation."},
            "decision_delivery": {"event_id": 42},
            "source_records": [s_in, s_job],
            "metrics": [metric],
            "verified_metrics": [dict(metric)],
        }
        slimmed = v6_native.slim_delivery_claims([base_claim])
        self.assertEqual(len(slimmed), 1)
        c_out = slimmed[0]
        # Original claim dict MUST NOT be mutated in place
        self.assertIsInstance(base_claim["source_records"], list)
        self.assertIn("metrics", base_claim)
        # Delivery copy is slimmed with refs + per-item source_class/record_nature
        sr_out = c_out["source_records"]
        self.assertIsInstance(sr_out, dict)
        self.assertEqual(sr_out["total_count"], 2)
        self.assertEqual(sr_out["omitted_count"], 0)
        self.assertEqual(sr_out["refs"], ["gxa_01_input", "gxa_02_job"])
        self.assertEqual(
            sr_out["items"],
            [
                {"artifact_ref": "gxa_01_input", "source_class": "input", "record_nature": "analysis"},
                {"artifact_ref": "gxa_02_job", "source_class": "computed_result", "record_nature": "analysis"},
            ],
        )
        self.assertLess(
            len(ids.canonical_json(sr_out).encode("utf-8")),
            len(ids.canonical_json(base_claim["source_records"]).encode("utf-8")),
        )
        # Duplicate metrics omitted; verified_metrics & decision_delivery & qualitative_notes preserved verbatim
        self.assertNotIn("metrics", c_out)
        self.assertEqual(c_out["verified_metrics"], [metric])
        self.assertEqual(c_out["decision_delivery"], {"event_id": 42})
        self.assertEqual(c_out["qualitative_notes"], base_claim["qualitative_notes"])
        # Idempotent
        self.assertEqual(v6_native.slim_delivery_claims(slimmed), slimmed)

        # 3) Rollback via GX_STAGE62_CONTEXT_SLIM=0 disables both claim and brief slimming
        with patch.dict(os.environ, {"GX_STAGE62_CONTEXT_SLIM": "0"}):
            self.assertEqual(v6_native.slim_delivery_claims([base_claim]), [base_claim])
            brief_orig = {"claims": [base_claim], "scope": "run"}
            self.assertIs(v6_native.slim_delivery_brief(brief_orig), brief_orig)

        # 4) Registered claim exemption (both prediction key and maturity.registration skip BOTH transforms!)
        reg_pred = {**base_claim, "prediction": {"target": "analysis"}}
        reg_mat = {**base_claim, "maturity": {"registration": {"event_id": 11}}}
        for reg_c in (reg_pred, reg_mat):
            res = v6_native.slim_delivery_claims([reg_c])[0]
            self.assertEqual(res, reg_c)
            self.assertIsInstance(res["source_records"], list)
            self.assertIn("metrics", res)

        # 5) Safe-source negative controls: EVERY unsafe source keeps source_records verbatim!
        unsafe_sources = [
            _make_source("gxa_exec", source_class="execution_record", job_status="SUCCEEDED"),
            _make_source("gxa_failed_job", source_class="computed_result", job_status="FAILED"),
            _make_source("gxa_no_status_job", source_class="computed_result", job_status=None),
            _make_source("gxa_input_with_job", source_class="input", job_status="SUCCEEDED"),
            _make_source("gxa_review", source_class="reviewed_source_evidence", extra={"verdict": "SUPPORTED", "direction": "supports", "claim": "x"}),
            _make_source("gxa_retro", source_class="retrospective_evaluation", extra={"measurements": [{"v": 1}]}),
            _make_source("gxa_alias", source_class="input", alias="alias_name"),
            _make_source("gxa_prose", source_class="input", extra={"claim": "prose"}),
            _make_source("gxa_scoped", source_class="input", prov={"applicability_scopes": ["Nov 1-10"], "original_inputs_grounded": False, "upstream_natures": ["analysis"]}),
            _make_source("gxa_grounded", source_class="input", prov={"applicability_scopes": [], "original_inputs_grounded": True, "upstream_natures": ["analysis"]}),
            _make_source("gxa_model_pred", source_class="computed_result", job_status="SUCCEEDED", prov={"applicability_scopes": [], "original_inputs_grounded": False, "upstream_natures": ["model_prediction"]}),
        ]
        for bad_sr in unsafe_sources:
            c_unsafe = {**base_claim, "source_records": [s_in, bad_sr]}
            res = v6_native.slim_delivery_claims([c_unsafe])[0]
            self.assertIsInstance(res["source_records"], list, msg=f"Should NOT summarize unsafe source: {bad_sr}")

        # >16 sources kept verbatim (never silently drop refs)
        many_sources = [_make_source(f"gxa_{i:02d}", source_class="input") for i in range(17)]
        res_many = v6_native.slim_delivery_claims([{**base_claim, "source_records": many_sources}])[0]
        self.assertIsInstance(res_many["source_records"], list)

        # Unequal, subset, or empty metrics/verified_metrics MUST NOT drop metrics
        m2 = _make_metric("gxa_02_job", metric_id="other")
        for m_val, vm_val in (([], []), ([metric, m2], [metric]), ([metric], [m2]), ([metric], [])):
            c_m = {**base_claim, "metrics": m_val, "verified_metrics": vm_val}
            res_m = v6_native.slim_delivery_claims([c_m])[0]
            self.assertIn("metrics", res_m)
            self.assertEqual(res_m["metrics"], m_val)
            self.assertEqual(res_m["verified_metrics"], vm_val)

    def test_02_e1_unregistered_delivery_vs_storage_discriminating_and_holdout_digest_integrity(self):
        """Claude's discriminating test + fresh/resumed delivery sha256 == text_sha256 blind-holdout check."""
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(outputs_fixture, "FIXTURE", instrument_package(work, False)))
        state = work / "state"
        with native_state(state), closing(store.open_store(state / "gx.db")) as conn:
            rid, src = outputs_fixture.start_series_goal(
                self,
                conn,
                work,
                effort="medium",
                extra_spec=dict(
                    objective="Open-ended series check for E1 delivery-only claim slimming.",
                    discovery_policy=capability_views.DISCOVERY_POLICY,
                    harness_policy=harness_policy.VERSION,
                ),
            )
        study = self.enterContext(ConfirmedCloseStudy(work, reopen=True))
        db = study.conn
        lead = study.next_actor("run")
        study.roots.delivery.attribution.start(lead.thread, lead.turn)
        pending = study.brief(lead).get("pi_method_scope", {}).get("status") == "pending"
        study.call(lead, "gx_query_catalog", {"kind": "all", **({"pi_method_scope": []} if pending else {})}, "cat-e1")
        study.read_json_artifact(lead, src, "read-src-e1")

        # Produce a verified SUCCEEDED computed_result (mean.json) and a transform (analysis)
        br = dict(
            decision_branch("all"),
            hypothesis="Mean exceeds reference.",
            alternative="Mean is at or below reference.",
            method_family="Series",
            discriminating_observation="Mean of readings.",
            budget_limits=dict(job_submissions=1, cpu_seconds=60),
        )
        node = dict(
            op="add_node",
            branch="local:all",
            node="local:sample",
            capability=outputs_fixture.METHOD,
            inputs=[src],
            parameters={"selection": "all"},
            depends_on=[],
            question="Compute open-ended series mean.",
        )
        res = study.call(lead, "gx_decide_revision", {"decision": dict(mode="amend", evidence_refs=[src], ops=[br, node], rationale="Compute mean.")}, "e1-mean")
        job = study.settle(res["aliases"]["local:sample"])
        study.advance()
        lead = study.next_actor("run")
        study.roots.delivery.attribution.start(lead.thread, lead.turn)
        mean_ref = next(o["artifact_ref"] for o in manifest.read_manifest(db, job["job_id"])["completion"]["outputs"] if o["output_name"] == "mean.json")
        study.read_json_artifact(lead, mean_ref, "read-mean-e1")
        tr_ref = study.call(
            lead,
            "gx_python_transform",
            dict(
                inputs=[src],
                code="import json\nfrom pathlib import Path\nPath(OUTPUT_PATH).write_text(json.dumps({'ok': 1}))\n",
                output_filename="tr.json",
            ),
            "tr-e1",
        )["artifact_ref"]
        study.read_json_artifact(lead, tr_ref, "read-tr-e1")

        # Stage & adopt an unregistered claim citing BOTH transform analysis and SUCCEEDED mean.json with metric tag
        stmt_v1 = "Observed shift matches measured {{metric:reading}}."
        staged = study.call(
            lead,
            "gx_stage_claim",
            dict(
                level="limited_support",
                scope="November 1-10, 2024 UTC; solar zenith <= 80 degrees",
                statement=stmt_v1,
                criteria="Independent observations under the same conditions.",
                limitations="No independent replication.",
                rationale="A transient drift would also fit.",
                evidence_refs=[tr_ref, mean_ref],
            ),
            "e1-stage-v1",
        )
        self.assertEqual(staged["status"], "PROPOSED")
        study.call(lead, "gx_decide_revision", {"decision": decision_draft(evidence=[tr_ref, mean_ref, staged["claim_ref"]])}, "e1-adopt-v1")
        stored_before = v6_claims.read_revision(db, rid, staged["claim_ref"])
        self.assertIsInstance(stored_before["source_records"], list)
        self.assertGreater(len(json.dumps(stored_before["source_records"])), 512)
        self.assertIn("verified_metrics", stored_before)
        self.assertEqual(stored_before["qualitative_notes"]["statement"], stmt_v1)

        def _assert_delivered_slim_and_digest_matches(actor, ctx_call_key: str) -> tuple[dict, dict]:
            # Check p0_roots.brief AND p0_root_deliveries.text_sha256 match at delivery time (Claude blind-holdout invariant)
            root_row = db.execute("SELECT brief, task_id FROM p0_roots WHERE thread_id=?", (actor.thread,)).fetchone()
            deliv_row = db.execute(
                "SELECT text_sha256 FROM p0_root_deliveries WHERE thread_id=? AND turn_id=? AND method='turn/start' ORDER BY rowid DESC LIMIT 1",
                (actor.thread, actor.turn),
            ).fetchone()
            self.assertIsNotNone(deliv_row)
            delivered_text = root_row["brief"]
            self.assertEqual(hashlib.sha256(delivered_text.encode("utf-8")).hexdigest(), deliv_row["text_sha256"])

            brief_doc = json.loads(delivered_text[len(v6_native.PREFIX):])
            c_deliv = next(c for c in brief_doc["claims"] if c["claim_revision_id"] == stored_before["claim_revision_id"])
            # Delivered claim IS slimmed (delivery != storage)
            self.assertIsInstance(c_deliv["source_records"], dict)
            self.assertEqual(c_deliv["source_records"]["refs"], [tr_ref, mean_ref])
            self.assertEqual(
                c_deliv["source_records"]["items"],
                [
                    {"artifact_ref": tr_ref, "source_class": "input", "record_nature": "analysis"},
                    {"artifact_ref": mean_ref, "source_class": "computed_result", "record_nature": "analysis"},
                ],
            )
            self.assertIn("verified_metrics", c_deliv)
            self.assertNotIn("metrics", c_deliv)
            self.assertLess(
                len(ids.canonical_json(c_deliv).encode("utf-8")),
                len(ids.canonical_json(stored_before).encode("utf-8")),
            )

            # gx_task_context returns the exact same slimmed claim view
            ctx_doc = study.call(actor, "gx_task_context", {}, ctx_call_key)
            c_ctx = next(c for c in ctx_doc["claims"] if c["claim_revision_id"] == stored_before["claim_revision_id"])
            self.assertEqual(c_ctx, c_deliv)

            # Authoritative research_contexts.snapshot_json keeps FULL unslimmed claim (so v62b_handoff.select_claims succeeds!)
            task_row = db.execute(
                "SELECT t.*, c.event_cursor, c.snapshot_json FROM v6_decision_tasks t JOIN research_contexts c USING(context_ref) WHERE t.task_id=?",
                (root_row["task_id"],),
            ).fetchone()
            snap_doc = json.loads(task_row["snapshot_json"])
            c_snap = next(c for c in snap_doc["claims"] if c["claim_revision_id"] == stored_before["claim_revision_id"])
            self.assertIsInstance(c_snap["source_records"], list)
            selected_for_handoff = v62b_handoff.select_claims(db, task_row, snap_doc, [stored_before["claim_revision_id"]])
            self.assertEqual(len(selected_for_handoff), 1)
            return c_deliv, snap_doc

        # 1) Fresh/next Lead wake turn with the adopted unregistered claim
        v6_goal.record_observation(db, rid, src, source="e1-wake-1")
        study.advance()
        lead2 = study.next_actor("run")
        study.roots.delivery.attribution.start(lead2.thread, lead2.turn)
        _assert_delivered_slim_and_digest_matches(lead2, "ctx-e1-turn-1")

        # 2) Stage a follow-up revision of the unregistered claim and verify stored prior revision is UNMUTATED
        staged_v2 = study.call(
            lead2,
            "gx_stage_claim",
            dict(
                level="limited_support",
                previous_claim_ref=stored_before["claim_revision_id"],
                scope="November 1-10, 2024 UTC; solar zenith <= 80 degrees",
                statement="Alternative explanation matching {{metric:reading}}.",
                criteria="Independent observations under the same conditions.",
                limitations="No independent replication.",
                rationale="Revising interpretation while verifying storage immutability.",
                evidence_refs=[tr_ref, mean_ref],
            ),
            "e1-stage-v2",
        )
        self.assertEqual(staged_v2["status"], "PROPOSED")
        stored_after_stage = v6_claims.read_revision(db, rid, stored_before["claim_revision_id"])
        self.assertEqual(stored_after_stage, stored_before)

        # Adopt v2 and wake again (exercises resumed Lead turn when same-thread rebind runs!)
        study.call(lead2, "gx_decide_revision", {"decision": decision_draft(evidence=[tr_ref, mean_ref, staged_v2["claim_ref"]])}, "e1-adopt-v2")
        self.assertEqual(v6_claims.read_revision(db, rid, stored_before["claim_revision_id"]), stored_before)

        v6_goal.record_observation(db, rid, src, source="e1-wake-2")
        study.advance()
        lead3 = study.next_actor("run")
        study.roots.delivery.attribution.start(lead3.thread, lead3.turn)
        # Verify digest match and slimmed delivery on resumed/second wake turn as well
        root3 = db.execute("SELECT brief FROM p0_roots WHERE thread_id=?", (lead3.thread,)).fetchone()
        deliv3 = db.execute(
            "SELECT text_sha256 FROM p0_root_deliveries WHERE thread_id=? AND turn_id=? AND method='turn/start' ORDER BY rowid DESC LIMIT 1",
            (lead3.thread, lead3.turn),
        ).fetchone()
        self.assertEqual(hashlib.sha256(root3["brief"].encode("utf-8")).hexdigest(), deliv3["text_sha256"])
        brief3 = json.loads(root3["brief"][len(v6_native.PREFIX):])
        self.assertIsInstance(brief3["claims"][0]["source_records"], dict)
        self.assertNotIn("metrics", brief3["claims"][0])
        self.assertIn("verified_metrics", brief3["claims"][0])

        # 3) Rollback under GX_STAGE62_CONTEXT_SLIM=0: existing frozen task keeps frozen text,
        #    while a NEW delivery created with GX_STAGE62_CONTEXT_SLIM=0 emits full list & metrics on BOTH paths!
        with patch.dict(os.environ, {"GX_STAGE62_CONTEXT_SLIM": "0"}):
            # Old task lead3 retains its already-frozen brief text
            ctx_old = study.call(lead3, "gx_task_context", {}, "ctx-e1-old-frozen")
            self.assertIsInstance(ctx_old["claims"][0]["source_records"], dict)
            # Trigger a new Lead delivery under GX_STAGE62_CONTEXT_SLIM=0
            study.call(lead3, "gx_decide_revision", {"decision": decision_draft(evidence=[tr_ref, mean_ref])}, "e1-dec-before-off")
            v6_goal.record_observation(db, rid, src, source="e1-wake-slim-off")
            study.advance()
            lead4 = study.next_actor("run")
            study.roots.delivery.attribution.start(lead4.thread, lead4.turn)
            root4 = db.execute("SELECT brief FROM p0_roots WHERE thread_id=?", (lead4.thread,)).fetchone()
            brief4 = json.loads(root4["brief"][len(v6_native.PREFIX):])
            self.assertIsInstance(brief4["claims"][0]["source_records"], list)
            self.assertIn("metrics", brief4["claims"][0])
            ctx_off = study.call(lead4, "gx_task_context", {}, "ctx-e1-slim-off")
            self.assertIsInstance(ctx_off["claims"][0]["source_records"], list)
            self.assertIn("metrics", ctx_off["claims"][0])

        # 4) Close and verify research_report.export & v62_maturity remain intact
        close = study.call(
            lead4,
            "gx_close_run",
            dict(
                conclusion="Closing E1 verification study.",
                evidence_refs=[src, tr_ref, mean_ref],
                claim_refs=[],
                stop_reason="SCIENTIFIC_COMPLETION",
                unresolved=[],
            ),
            "close-e1",
        )
        self.assertEqual(close["outcome"], "adopted")
        study.advance()
        exp = research_report.export(db, rid, state, {"source": "test_e1"})
        res_doc = json.loads(Path(exp["result"]).read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(res_doc["exploratory_claims"]), 1)
        self.assertEqual(res_doc["exploratory_claims"][0]["author_statement"]["status"], "UNVERIFIED")


if __name__ == "__main__":
    unittest.main()
