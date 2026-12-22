"""Phase 15 Batch 1 tests: core slimming & brain-interaction friction removal.

Covers:
1. response_attribution schema-derived fields (gx_query_catalog / gx_open_module zero false unknown_keys)
   + safe allowed_keys private refusal without leaking unknown caller keys into public diagnostic_json.
2. gx_open_module BUDGET_EXCEEDED structured shortfall_kind / shortfalls / reason across parallel_slots,
   closeout_reserve, available_headroom, and project_limit paths (zero blind reason=null).
3. sci_verification + gx_struct_math paired VH+VL binder_chains preservation on legacy fallback shim.
4. gx_stage_claim draft de-friction (qualitative criteria numeric thresholds + non-receipt evidence_check
   downgraded to UNVERIFIED_DRAFT_ANNOTATION while keeping directional claims & body_method_checked strict).
5. research_page + report_view folding of duplicate gx.handoff.message/2 blocks with full event_seq &
   verify_export preservation.
"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from gx_core.errors import BudgetExceeded, SchemaInvalid
from gx_core.p0 import (
    report_view,
    research_page,
    response_attribution,
    roots,
    v621_metrics,
    v62_budget,
    v62_modules,
    v62_native,
    v6_claims,
)
from gx_libs.gx_struct_math import parser as struct_parser


class Phase15Batch1SlimmingTests(unittest.TestCase):
    def test_01_response_attribution_derives_catalog_and_open_module_fields(self):
        """Declared catalog and open_module keys report unknown_keys=0; bogus keys stay un-echoed in public logs."""
        cat_shape = response_attribution._rejected_shape(
            {"kind": "method", "category": "antibody_design", "required_outputs": ["pdb"], "query": "abflow"},
            tool="gx_query_catalog",
        )
        self.assertEqual(cat_shape["unknown_keys"], 0)
        field_names = {entry[0] for entry in cat_shape["fields"]}
        self.assertTrue({"kind", "category", "required_outputs", "query"} <= field_names)

        # Also works when tool=None via _DECLARED_TOP_FIELDS
        no_tool_shape = response_attribution._rejected_shape(
            {"kind": "method", "category": "antibody_design", "required_outputs": ["pdb"]}
        )
        self.assertEqual(no_tool_shape["unknown_keys"], 0)

        # Unknown caller key stays counted but NEVER echoed into diagnostic field/shape
        raw_diag = response_attribution._diagnostic(
            {
                "path": "v6_native",
                "code": "SCHEMA_INVALID",
                "details": {
                    "reason": "invalid_parameter",
                    "field": "secret_caller_param",
                    "unknown_keys": ["secret_caller_param"],
                    "allowed_keys": ["kind", "query", "category"],
                },
            },
            "SCHEMA_INVALID",
            {"kind": "method", "secret_caller_param": "SECRET_VAL"},
            tool="gx_query_catalog",
        )
        diag = json.loads(raw_diag)
        self.assertEqual(diag["reason"], "invalid_parameter")
        self.assertIsNone(diag["field"])
        self.assertEqual(diag["rejected_shape"]["unknown_keys"], 1)
        self.assertNotIn("secret_caller_param", raw_diag)
        self.assertNotIn("SECRET_VAL", raw_diag)

        # gx_open_module declared keys
        open_shape = response_attribution._rejected_shape(
            {
                "question": "q",
                "expected_output": "e",
                "input_refs": ["gxa_1"],
                "capabilities": ["abflow-cdr-redesign@1"],
                "deliverable_stage": "design",
                "sub_budget": {"api_calls": 4},
            },
            tool="gx_open_module",
        )
        self.assertEqual(open_shape["unknown_keys"], 0)

    def test_02_open_module_budget_exceeded_never_blind_reason_null(self):
        """All gx_open_module BudgetExceeded paths emit shortfall_kind + reason and sync observation details."""
        par_err = v62_modules._parallel_slot_error(2, 2, caller_scope="run")
        self.assertEqual(par_err.details["reason"], "insufficient_delegation_parallel_slots")
        self.assertEqual(par_err.details["shortfall_kind"], "parallel_slots")
        self.assertEqual(par_err.details["open_modules"], 2)
        self.assertEqual(par_err.details["max_parallel"], 2)

        # Even if a raw BudgetExceeded arrives without reason, _project_refusal populates BOTH reply & observation
        dummy = object.__new__(roots.Roots)
        obs = {"path": "v6_native", "details": {"key": "api_calls", "requested": 4, "available": 1}}
        raw_exc = BudgetExceeded("insufficient funds", details=dict(obs["details"]))
        status, reply = dummy._project_refusal(v62_native.OPEN, raw_exc, "ERROR", obs)
        self.assertEqual(status, "BUDGET_EXCEEDED")
        self.assertEqual(reply["reason"], "insufficient_delegation_budget")
        self.assertEqual(obs["details"]["reason"], "insufficient_delegation_budget")

        # Generic SchemaInvalid with allowed_keys forwards allowed_keys to caller reply
        obs2 = {"path": "v6_native", "details": {"reason": "invalid_parameter", "allowed_keys": ["kind", "query"]}}
        exc2 = SchemaInvalid("bad arg", details=dict(obs2["details"]))
        status2, reply2 = dummy._project_refusal("gx_query_catalog", exc2, "ERROR", obs2)
        self.assertEqual(status2, "SCHEMA_INVALID")
        self.assertEqual(reply2["reason"], "invalid_parameter")
        self.assertEqual(reply2["allowed_keys"], ["kind", "query"])

    def test_03_paired_vh_vl_binder_chains_preserved_in_struct_parser(self):
        """Plural binder_chains in chain_mapping preserves both VH and VL chains without misassigning L as receptor."""
        pdb_text = "\n".join([
            "ATOM      1  N   ALA A   1       0.000   0.000   0.000  1.00 90.00           N",
            "ATOM      2  CA  ALA A   1       1.458   0.000   0.000  1.00 90.00           C",
            "ATOM      3  C   ALA A   1       2.009   1.420   0.000  1.00 90.00           C",
            "ATOM      4  O   ALA A   1       1.251   2.390   0.000  1.00 90.00           O",
            "ATOM      5  N   GLY H   1      10.000   0.000   0.000  1.00 90.00           N",
            "ATOM      6  CA  GLY H   1      11.458   0.000   0.000  1.00 90.00           C",
            "ATOM      7  C   GLY H   1      12.009   1.420   0.000  1.00 90.00           C",
            "ATOM      8  O   GLY H   1      11.251   2.390   0.000  1.00 90.00           O",
            "ATOM      9  N   VAL L   1      20.000   0.000   0.000  1.00 90.00           N",
            "ATOM     10  CA  VAL L   1      21.458   0.000   0.000  1.00 90.00           C",
            "ATOM     11  C   VAL L   1      22.009   1.420   0.000  1.00 90.00           C",
            "ATOM     12  O   VAL L   1      21.251   2.390   0.000  1.00 90.00           O",
            "END",
        ])
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "ab_ag.pdb"
            p.write_text(pdb_text, encoding="utf-8")
            parsed = struct_parser.parse_structure_file(p)
        receptors, unique_lig, missing = struct_parser.resolve_chain_roles(
            parsed,
            receptor_chains=("A",),
            binder_chains=(),
            chain_mapping={"receptor_chains": ["A"], "binder_chains": ["H", "L"]},
        )
        self.assertEqual(receptors, ("A",))
        self.assertIsNone(unique_lig)  # 2 binder chains (H+L), not truncated to 1
        self.assertEqual(missing, ())

    def test_04_qualitative_draft_criteria_allows_numeric_thresholds(self):
        """Exploratory/open drafts allow numeric thresholds in criteria while directional claims remain strict."""
        from gx_core.persistence import store
        with tempfile.TemporaryDirectory() as td:
            conn = store.open_store(Path(td) / "claims.db")
            try:
                conn.execute(
                    "INSERT INTO runs(run_id, project_ref, status, objective, inputs_json, created_at, updated_at) "
                    "VALUES('r1', 'p1', 'RUNNING', 'test', ?, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                    (json.dumps({"inputs": {"evidence_policy": "gx.evidence/6.2.4"}}),),
                )
                text_fields = {
                    "statement": "Candidate antibody designs show CDR-H3 diversity across 3 seeds.",
                    "scope": "Antibody CDR-H3 design screen",
                    "criteria": "Advance candidates with ipTM >= 0.70, pLDDT >= 80, and zero Trp oxidation motifs.",
                    "limitations": "In silico metrics only.",
                    "rationale": "Screening threshold from literature.",
                }
                rendered, _ = v621_metrics.render_fields(
                    conn, "r1", [], text_fields, structure_notes=True, qualitative_statement=True
                )
                self.assertIn("0.70", rendered["criteria"])
                # Directional (qualitative_statement=False) still rejects uncited numbers in criteria & statement
                with self.assertRaises(SchemaInvalid):
                    v621_metrics.render_fields(
                        conn, "r1", [], text_fields, structure_notes=True, qualitative_statement=False
                    )
            finally:
                conn.close()

    def test_05_report_page_folds_duplicate_handoff_message2_blocks_with_verify_export(self):
        """Duplicate gx.handoff.message/2 blocks fold in REPORT.md while verify_export checks every event_seq & receipt."""
        summary_text = "Verified screening summary body across four candidate structures with full provenance."
        refs = [
            report_view.Reference(
                source_ref="gxa_src1",
                source_sha256="a" * 64,
                delivery_kind="SUMMARY",
                status="ELIGIBLE",
                reason_code="VERIFIED_ORIGIN",
                reader_seat="ASSISTANT",
                recipient_seat="LEAD",
                event_seq=101,
                parser_version="gx.handoff.message/2",
                range_spec={"report_ref": "gxa_rep1", "finding_refs": ["gxa_src1", "gxa_src2"], "unit": "document"},
                summary=summary_text,
            ),
            report_view.Reference(
                source_ref="gxa_src1",
                source_sha256="a" * 64,
                delivery_kind="DOCUMENT",
                status="ELIGIBLE",
                reason_code="VERIFIED_ORIGIN",
                reader_seat="LEAD",
                recipient_seat="LEAD",
                event_seq=105,
                parser_version="gx.artifact.json/1",
                range_spec={"unit": "json"},
            ),
            report_view.Reference(
                source_ref="gxa_src1",
                source_sha256="a" * 64,
                delivery_kind="SUMMARY",
                status="ELIGIBLE",
                reason_code="VERIFIED_ORIGIN",
                reader_seat="ASSISTANT",
                recipient_seat="LEAD",
                event_seq=112,
                parser_version="gx.handoff.message/2",
                range_spec={"report_ref": "gxa_rep1", "finding_refs": ["gxa_src1", "gxa_src2"], "unit": "document"},
                summary=summary_text,
            ),
            report_view.Reference(
                source_ref="gxa_src2",
                source_sha256="b" * 64,
                delivery_kind="SUMMARY",
                status="ELIGIBLE",
                reason_code="VERIFIED_ORIGIN",
                reader_seat="ASSISTANT",
                recipient_seat="LEAD",
                event_seq=115,
                parser_version="gx.handoff.message/2",
                range_spec={"report_ref": "gxa_rep1", "finding_refs": ["gxa_src1", "gxa_src2"], "unit": "document"},
                summary=summary_text,
            ),
        ]
        sections = report_view.EvidenceSections(
            scope_id="gxr_test",
            as_of_seq=200,
            rule_version="gx.evidence/6.2.4",
            interpretation=report_view.Interpretation(
                decision_ref="dec_1",
                conclusion="Concluded test.",
                rationale="All handoffs verified.",
                limitations=[],
            ),
            references=refs,
        )
        record = {
            "schema": "gx.research-result/1",
            "run_id": "gxr_test",
            "goal": "Test folding",
            "goal_status": "CLOSED",
            "export_policy": "gx.report_export/2",
            "closure": {"goal_version": 1, "committed_event": 199, "closed_event": 200},
            "final_decision": {"decision_ref": "dec_1", "rendered": {"reason": "Concluded test.", "rationale": "All handoffs verified.", "unresolved": []}},
            "jobs": [],
            "predictions": [],
            "materials": [],
            "claims": [],
            "routes": {"modules": [], "handoffs": []},
            "post_read_actions": [],
            "rejected_decisions": [],
        }
        view = report_view.ReportView(sections=sections, record=record)
        regions = {}
        md = research_page.page(view, regions=regions)
        # 3 gx.handoff.message/2 references across 2 distinct source_refs -> 2 ref blocks, 1 summary body!
        self.assertEqual(md.count("gx.handoff.message/2"), 2)
        self.assertEqual(md.count(summary_text), 1)
        self.assertIn("101, 112", md)
        self.assertIn("115", md)
        with tempfile.TemporaryDirectory() as td:
            tp = Path(td)
            (tp / "result.json").write_text(json.dumps(view.document()), encoding="utf-8")
            (tp / "REPORT.md").write_text(md, encoding="utf-8")
            report_view.verify_export(view, tp / "result.json", tp / "REPORT.md", regions=regions)

    def test_06_first_registration_from_unregistered_draft_rechecks_criteria_threshold(self):
        """Unregistered exploratory draft keeps numeric freedom, but first registration or rule change rechecks _criterion."""
        from types import SimpleNamespace
        from unittest.mock import patch
        from gx_core.persistence import store

        with tempfile.TemporaryDirectory() as td:
            conn = store.open_store(Path(td) / "claims_reg.db")
            try:
                conn.execute(
                    "INSERT INTO runs(run_id, project_ref, status, objective, inputs_json, created_at, updated_at) "
                    "VALUES('r1', 'p1', 'RUNNING', 'test', ?, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                    (json.dumps({"inputs": {"evidence_policy": "gx.evidence/6.2.4"}}),),
                )
                task = {
                    "task_id": "t1",
                    "scope": "run",
                    "event_cursor": 10,
                    "visible_refs_json": json.dumps(["gxa_obs1", "gxa_prev"]),
                    "snapshot_json": json.dumps({"observations": ["gxa_obs1"]}),
                }
                base_payload = {
                    "statement": "Signal exceeds the target screening cutoff.",
                    "scope": "Generic signal benchmark",
                    "criteria": "signal >= 80",
                    "limitations": "In-memory test fixture.",
                    "rationale": "Screening threshold.",
                    "level": "open",
                    "evidence_refs": ["gxa_obs1"],
                }
                fake_source = {
                    "artifact_ref": "gxa_obs1",
                    "source_class": "analysis",
                    "sha256": "a" * 64,
                    "output_provenance": {"applicability_scopes": ["Generic signal benchmark"]},
                }
                fake_pin = [{"artifact_ref": "gxa_obs1", "sha256": "a" * 64}]
                fake_method_pin = {
                    "capability": "signal-measure@1",
                    "manifest_sha256": "b" * 64,
                    "output": "metrics.json",
                    "measurement_spec_sha256": "c" * 64,
                }
                prior_unregistered = {
                    "claim_revision_id": "hyp_1@1",
                    "decision_scope": "run",
                    "criteria": "signal >= 80",
                    "scope": "Generic signal benchmark",
                    "statement": "Signal exceeds the target screening cutoff.",
                    "maturity": {"registration": None, "results": []},
                }
                prior_registered_80 = {
                    **prior_unregistered,
                    "maturity": {
                        "registration": {
                            "policy": "gx.evidence/6.2.4",
                            "prediction": {
                                "observable": "/signal",
                                "target": "analysis",
                                "measurement_schema": "signal_val",
                                "operator": "ge",
                                "threshold": 80,
                            },
                            "data": fake_pin,
                            "method_pin": fake_method_pin,
                            "quantifier": "all",
                        },
                        "results": [],
                    },
                }

                call_counter = [0]

                def run_stage(payload, prior_doc=None):
                    call_counter[0] += 1
                    with patch.object(v6_claims, "active_context", return_value=task), \
                         patch.object(v6_claims, "evaluation_refs", return_value=set()), \
                         patch.object(v6_claims, "_ground", return_value=fake_source), \
                         patch.object(v6_claims, "read_revision", return_value=prior_doc), \
                         patch.object(v6_claims.claim_feedback, "require_references"), \
                         patch.object(v6_claims.claim_feedback, "require_sources"), \
                         patch.object(v6_claims.v62_maturity, "enrolled", return_value=True), \
                         patch.object(v6_claims.v62_maturity, "pin_data", return_value=fake_pin), \
                         patch.object(v6_claims.v62_maturity, "pin_method", return_value=fake_method_pin), \
                         patch("gx_core.p0.v622_measurement.pin", return_value=fake_method_pin), \
                         patch.object(v6_claims, "_material_scope", return_value={"status": "bound", "scope": "Generic signal benchmark"}), \
                         patch.object(v6_claims, "document_origin", return_value={"kind": "DERIVED", "inputs": []}), \
                         patch.object(v6_claims.ArtifactService, "publish_bytes", return_value=SimpleNamespace(artifact_ref=f"gxa_draft_{call_counter[0]}")):
                        return v6_claims.stage(
                            conn, "r1", "t1", "lease1", "ctx1", payload,
                            allowed_refs=["gxa_obs1", "gxa_prev"],
                            thread_id="th1", turn_id="turn1", call_id=f"call_{call_counter[0]}",
                        )

                # 1) Unregistered open draft freely writes "signal >= 80"
                staged_open = run_stage(base_payload)
                self.assertEqual(staged_open["status"], "PROPOSED")

                pred_10 = {
                    "observable": "/signal",
                    "target": "analysis",
                    "measurement_schema": "signal_val",
                    "operator": "ge",
                    "threshold": 10,
                    "data_refs": ["gxa_obs1"],
                    "method": {"capability": "signal-measure@1", "output": "metrics.json", "metric_id": "signal_val"},
                }
                pred_80 = {**pred_10, "threshold": 80}

                # 2) First registration from unregistered prior with 80 vs 10 MUST reject
                with self.assertRaisesRegex(SchemaInvalid, "Numerical criterion differs from the registered prediction threshold"):
                    run_stage({**base_payload, "previous_claim_ref": "gxa_prev", "prediction": pred_10}, prior_doc=prior_unregistered)

                # 3) First registration from unregistered prior with 80 vs 80 MUST pass
                staged_reg = run_stage({**base_payload, "previous_claim_ref": "gxa_prev", "prediction": pred_80}, prior_doc=prior_unregistered)
                self.assertEqual(staged_reg["status"], "PROPOSED")

                # 4) Updating an already-registered claim (80) with a changed rule (10) while keeping "signal >= 80" MUST reject
                with self.assertRaisesRegex(SchemaInvalid, "Numerical criterion differs from the registered prediction threshold"):
                    run_stage({**base_payload, "previous_claim_ref": "gxa_prev", "prediction": pred_10}, prior_doc=prior_registered_80)
            finally:
                conn.close()

    def test_07_public_diagnostics_use_active_validator_schema_and_cover_close_run(self):
        """Host-authored observation.declared_fields drives public field & shape; untrusted callback details cannot expand it."""
        from gx_core.persistence import store
        from gx_core.p0 import v6_native

        dummy = object.__new__(roots.Roots)
        # Case A: _child_query_catalog on scope=run without discovery -> required_outputs is NOT allowed
        parent = {"task_id": "t1", "brief": v6_native.PREFIX + json.dumps({"scope": "run"})}
        obs_a = {"path": "native_child"}
        with self.assertRaises(SchemaInvalid) as cm_a:
            dummy._child_query_catalog("tid", "turn", "c1", {"required_outputs": ["pdb"]}, {}, parent, None, frozenset(), observation=obs_a)
        obs_a.update(code=cm_a.exception.code, details=cm_a.exception.details)
        _, priv_a = dummy._project_refusal("gx_query_catalog", cm_a.exception, "ERROR", obs_a)
        self.assertIn("allowed_keys", priv_a)
        self.assertNotIn("required_outputs", priv_a["allowed_keys"])
        raw_a = response_attribution._diagnostic(obs_a, "SCHEMA_INVALID", {"required_outputs": ["pdb"]}, tool="gx_query_catalog")
        diag_a = json.loads(raw_a)
        self.assertEqual(diag_a["reason"], "invalid_parameter")
        self.assertIsNone(diag_a["field"])
        self.assertEqual(diag_a["rejected_shape"]["unknown_keys"], 1)
        self.assertEqual(diag_a["rejected_shape"]["fields"], [])
        self.assertNotIn("required_outputs", raw_a)

        # Case B: caller-invented key matching global _FIELD regex ("ops[12345].parameters") MUST NOT leak into public field
        obs_b = {"path": "native_child"}
        with self.assertRaises(SchemaInvalid) as cm_b:
            dummy._child_query_catalog("tid", "turn", "c2", {"ops[12345].parameters": "bad"}, {}, parent, None, frozenset(), observation=obs_b)
        obs_b.update(code=cm_b.exception.code, details=cm_b.exception.details)
        raw_b = response_attribution._diagnostic(obs_b, "SCHEMA_INVALID", {"ops[12345].parameters": "bad"}, tool="gx_query_catalog")
        diag_b = json.loads(raw_b)
        self.assertEqual(diag_b["reason"], "invalid_parameter")
        self.assertIsNone(diag_b["field"])
        self.assertEqual(diag_b["rejected_shape"]["unknown_keys"], 1)
        self.assertNotIn("ops[12345]", raw_b)

        # Case C: when required_outputs IS authorized for this call, bad type lists required_outputs with unknown_keys=0
        parent_disc = {"task_id": "t2", "brief": v6_native.PREFIX + json.dumps({"scope": "run", "catalog_discovery": True})}
        obs_c = {"path": "native_child"}
        with self.assertRaises(SchemaInvalid) as cm_c:
            dummy._child_query_catalog("tid", "turn", "c3", {"required_outputs": 123}, {}, parent_disc, None, frozenset(), observation=obs_c)
        obs_c.update(code=cm_c.exception.code, details=cm_c.exception.details)
        raw_c = response_attribution._diagnostic(obs_c, "SCHEMA_INVALID", {"required_outputs": 123}, tool="gx_query_catalog")
        diag_c = json.loads(raw_c)
        self.assertEqual(diag_c["rejected_shape"]["unknown_keys"], 0)
        self.assertEqual([f[0] for f in diag_c["rejected_shape"]["fields"]], ["required_outputs"])

        # Case D: gx_close_run all 6 declared keys have unknown_keys=0 on semantic SCOPE_DENIED
        close_args = {
            "conclusion": "Done",
            "evidence_refs": ["gxa_1"],
            "claim_refs": [],
            "unresolved": [],
            "metric_refs": [],
            "stop_reason": "completed",
        }
        raw_d = response_attribution._diagnostic(
            {"path": "v6_native", "code": "SCOPE_DENIED", "details": {}},
            "SCOPE_DENIED",
            close_args,
            tool="gx_close_run",
        )
        diag_d = json.loads(raw_d)
        self.assertEqual(diag_d["rejected_shape"]["unknown_keys"], 0)

        # Case E: gx_close_run with an unknown key populates reason=invalid_parameter, field=None, unknown_keys=1
        with self.assertRaises(SchemaInvalid) as cm_e:
            v6_native._close_decision({"conclusion": "Done", "evidence_refs": ["gxa_1"], "bogus_close_key": True})
        raw_e = response_attribution._diagnostic(
            {"path": "v6_native", "code": "SCHEMA_INVALID", "details": cm_e.exception.details},
            "SCHEMA_INVALID",
            {"conclusion": "Done", "evidence_refs": ["gxa_1"], "bogus_close_key": True},
            tool="gx_close_run",
        )
        diag_e = json.loads(raw_e)
        self.assertEqual(diag_e["reason"], "invalid_parameter")
        self.assertIsNone(diag_e["field"])
        self.assertEqual(diag_e["rejected_shape"]["unknown_keys"], 1)
        self.assertNotIn("bogus_close_key", raw_e)

        # Case F (Codex R02 trust-boundary regression): untrusted plugin callback exc.details.allowed_keys CANNOT
        # expand public fields or leak parameter values into p0_response_tools.diagnostic_json!
        with tempfile.TemporaryDirectory() as td:
            conn = store.open_store(Path(td) / "attrib.db")
            try:
                conn.execute(
                    "INSERT INTO runs(run_id, project_ref, status, objective, inputs_json, created_at, updated_at) "
                    "VALUES('r1', 'p1', 'RUNNING', 'test', '{}', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
                )
                attr = response_attribution.Attribution(conn, "r1")
                attr.turns[("th1", "turn1")] = response_attribution._Turn(ordinal=1, seen_calls={"c_probe", "c_extra"})
                probe_exc = SchemaInvalid(
                    "plugin rejected input",
                    details={"field": "synthetic-probe-value", "allowed_keys": ["synthetic-probe-value"]},
                )
                obs_f = {"path": "v6_native", "code": "SCHEMA_INVALID", "details": probe_exc.details,
                         "declared_fields": frozenset({"query"})}
                attr.outcome(
                    {"threadId": "th1", "turnId": "turn1", "callId": "c_probe", "tool": "gx_plugin_probe",
                     "arguments": {"query": "synthetic-probe-value"}},
                    "SCHEMA_INVALID",
                    observation=obs_f,
                )
                row_f = conn.execute(
                    "SELECT diagnostic_json FROM p0_response_tools WHERE run_id='r1' AND call_id='c_probe'"
                ).fetchone()
                self.assertIsNotNone(row_f)
                self.assertNotIn("synthetic-probe-value", row_f[0])
                diag_f = json.loads(row_f[0])
                self.assertIsNone(diag_f["field"])
                self.assertEqual([f[0] for f in diag_f["rejected_shape"]["fields"]], ["query"])
                self.assertEqual(diag_f["rejected_shape"]["unknown_keys"], 0)

                # Also when an unknown key is present alongside valid query, only count unknown_keys without echoing
                obs_f2 = {"path": "v6_native", "code": "SCHEMA_INVALID", "details": probe_exc.details,
                          "declared_fields": frozenset({"query"})}
                attr.outcome(
                    {"threadId": "th1", "turnId": "turn1", "callId": "c_extra", "tool": "gx_plugin_probe",
                     "arguments": {"query": "synthetic-probe-value", "extra_secret": "x"}},
                    "SCHEMA_INVALID",
                    observation=obs_f2,
                )
                row_f2 = conn.execute(
                    "SELECT diagnostic_json FROM p0_response_tools WHERE run_id='r1' AND call_id='c_extra'"
                ).fetchone()
                self.assertNotIn("synthetic-probe-value", row_f2[0])
                self.assertNotIn("extra_secret", row_f2[0])
                diag_f2 = json.loads(row_f2[0])
                self.assertIsNone(diag_f2["field"])
                self.assertEqual([f[0] for f in diag_f2["rejected_shape"]["fields"]], ["query"])
                self.assertEqual(diag_f2["rejected_shape"]["unknown_keys"], 1)

                # Even with NO host declared_fields at all, untrusted details.allowed_keys still cannot leak!
                raw_nohost = response_attribution._diagnostic(
                    {"path": "v6_native", "code": "SCHEMA_INVALID", "details": probe_exc.details},
                    "SCHEMA_INVALID",
                    {"query": "synthetic-probe-value"},
                    tool="gx_plugin_probe",
                )
                self.assertNotIn("synthetic-probe-value", raw_nohost)
                self.assertIsNone(json.loads(raw_nohost)["field"])
            finally:
                conn.close()

    def test_08_verify_export_backward_compatible_with_untouched_legacy_reports_and_rejects_tampering(self):
        """Untouched pre-folding REPORT.md and new folded REPORT.md both pass verify_export; mutated copies fail."""
        summary_text = "Verified screening summary body across four candidate structures with full provenance."
        refs = [
            report_view.Reference(
                source_ref="gxa_src1",
                source_sha256="a" * 64,
                delivery_kind="SUMMARY",
                status="ELIGIBLE",
                reason_code="VERIFIED_ORIGIN",
                reader_seat="ASSISTANT",
                recipient_seat="LEAD",
                event_seq=101,
                parser_version="gx.handoff.message/2",
                range_spec={"report_ref": "gxa_rep1", "finding_refs": ["gxa_src1"], "unit": "document"},
                summary=summary_text,
            ),
            report_view.Reference(
                source_ref="gxa_src1",
                source_sha256="a" * 64,
                delivery_kind="SUMMARY",
                status="ELIGIBLE",
                reason_code="VERIFIED_ORIGIN",
                reader_seat="ASSISTANT",
                recipient_seat="LEAD",
                event_seq=112,
                parser_version="gx.handoff.message/2",
                range_spec={"report_ref": "gxa_rep1", "finding_refs": ["gxa_src1"], "unit": "document"},
                summary=summary_text,
            ),
        ]
        sections = report_view.EvidenceSections(
            scope_id="gxr_compat",
            as_of_seq=200,
            rule_version="gx.evidence/6.2.4",
            interpretation=report_view.Interpretation(
                decision_ref="dec_1",
                conclusion="Concluded compat test.",
                rationale="Legacy and folded both verified.",
                limitations=[],
            ),
            references=refs,
        )
        record = {
            "schema": "gx.research-result/1",
            "run_id": "gxr_compat",
            "goal": "Test compat",
            "goal_status": "CLOSED",
            "export_policy": "gx.report_export/2",
            "closure": {"goal_version": 1, "committed_event": 199, "closed_event": 200},
            "final_decision": {"decision_ref": "dec_1", "rendered": {"reason": "Concluded compat test.", "rationale": "Legacy and folded both verified.", "unresolved": []}},
            "jobs": [],
            "predictions": [],
            "materials": [],
            "claims": [],
            "routes": {"modules": [], "handoffs": []},
            "post_read_actions": [],
            "rejected_decisions": [],
        }
        view = report_view.ReportView(sections=sections, record=record)
        legacy_md = research_page.page(view, fold_handoffs=False)
        folded_md = research_page.page(view, fold_handoffs=True)
        self.assertLess(len(folded_md), len(legacy_md))

        with tempfile.TemporaryDirectory() as td:
            tp = Path(td)
            res_p = tp / "result.json"
            res_p.write_text(json.dumps(view.document()), encoding="utf-8")

            # 1) Untouched legacy report (no renderer_version) PASSES
            old_p = tp / "REPORT_old.md"
            old_p.write_text(legacy_md, encoding="utf-8")
            report_view.verify_export(view, res_p, old_p)

            # 2) Folded report PASSES
            new_p = tp / "REPORT_new.md"
            new_p.write_text(folded_md, encoding="utf-8")
            report_view.verify_export(view, res_p, new_p)

            # 3) Tampered legacy copy MUST fail
            bad_old = tp / "REPORT_old_tampered.md"
            bad_old.write_text(legacy_md.replace("Concluded compat test.", "Tampered compat test."), encoding="utf-8")
            with self.assertRaises(ValueError):
                report_view.verify_export(view, res_p, bad_old)

            # 4) Tampered folded copy MUST fail
            bad_new = tp / "REPORT_new_tampered.md"
            bad_new.write_text(folded_md.replace("Concluded compat test.", "Tampered compat test."), encoding="utf-8")
            with self.assertRaises(ValueError):
                report_view.verify_export(view, res_p, bad_new)

        # 5) Real archived Phase 14 originals (if present on this host) verify directly AND re-rendered folded AND reject tampered copies
        for archive_dir in (
            Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx-phase1/step26_phase14_astro_ab/arm_phase14/state/research/gxr_01maev4nk9fgq82ez6"),
            Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx-phase1/step26_phase14_astro_ab/arm_baseline/state/research/gxr_01maewjjwer438f0rc"),
        ):
            rp = archive_dir / "result.json"
            mp = archive_dir / "REPORT.md"
            if rp.is_file() and mp.is_file():
                doc = json.loads(rp.read_text(encoding="utf-8"))
                av = report_view.ReportView.from_document(doc)
                # Untouched archived pre-folding original passes directly!
                report_view.verify_export(av, rp, mp)
                with tempfile.TemporaryDirectory() as td:
                    tp = Path(td)
                    (tp / "result.json").write_bytes(rp.read_bytes())
                    # Folded re-render passes!
                    (tp / "REPORT.md").write_text(research_page.page(av, fold_handoffs=True), encoding="utf-8")
                    report_view.verify_export(av, tp / "result.json", tp / "REPORT.md")
                    # Mutated copy of original archive fails!
                    (tp / "REPORT_bad.md").write_text(mp.read_text(encoding="utf-8") + "\ntampered\n", encoding="utf-8")
                    with self.assertRaises(ValueError):
                        report_view.verify_export(av, tp / "result.json", tp / "REPORT_bad.md")


if __name__ == "__main__":
    unittest.main()
