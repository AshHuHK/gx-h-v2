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


if __name__ == "__main__":
    unittest.main()
