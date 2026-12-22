"""Phase 14 Batch 2b (3B) tests: closeout audit de-squatting, actionable_comment wiring & visible audit_coverage."""
from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from gx_core.p0 import evidence_audit_closeout, schema as p0_schema, upgrade_flags, v62_reports, v6_decisions
from gx_core.persistence import records, store


class Phase14Batch2bTests(unittest.TestCase):
    def _setup(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        conn = self.enterContext(closing(store.open_store(work / "gx.db")))
        p0_schema.install(conn)
        run_id = records.create_run(conn, objective="Audit test", project_ref="audit", actor="test")
        return conn, run_id

    def test_passive_early_triggers_are_removed(self):
        self.assertFalse(hasattr(v62_reports, "observe_report_recommendation"))
        self.assertFalse(hasattr(v6_decisions, "observe_convergence_draft"))

    def test_content_digest_coverage_separates_covered_commented_adopted_and_second_close(self):
        conn, run_id = self._setup()
        flags = {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True}
        et = evidence_audit_closeout.build_evidence_table(conn, run_id, explicit_observations=[])

        # 1) Unclaimed run honestly reports uncovered
        unc = evidence_audit_closeout.assess_audit_coverage(
            conn, run_id, displayed_text="Final conclusion.", evidence_table_digest=et["evidence_table_digest"]
        )
        self.assertEqual(unc["status"], "uncovered")
        self.assertFalse(unc["covered"])
        self.assertEqual(unc["reason"], "no_independent_audit_claimed")

        # 2) Template-only trigger does NOT block subsequent real candidate conclusion
        tpl = evidence_audit_closeout.trigger_async_closeout_audit(
            conn, run_id, trigger_kind="candidate", trigger_event_id=1,
            draft_text="RMSD = 2.1 A.", draft_version="v0", evidence_table=et, flag_overrides=flags,
        )
        self.assertFalse(tpl["claimed"])

        draft_text = "建议优先对候选 A 开展独立验证实验，目前尚无实测值。"
        claimed = evidence_audit_closeout.trigger_async_closeout_audit(
            conn, run_id, trigger_kind="candidate_conclusion", trigger_event_id=2,
            draft_text=draft_text, draft_version="v_tx_1", evidence_table=et, flag_overrides=flags,
        )
        self.assertTrue(claimed["claimed"])

        # Complete with valid structured actionable_comment
        evidence_audit_closeout.complete_async_closeout_audit(
            conn, run_id,
            audit_id=claimed["audit_id"],
            draft_version="v_tx_1",
            evidence_table_digest=et["evidence_table_digest"],
            actionable_comment={
                "sentence": draft_text,
                "source_ref": "gxa_ev1",
                "narrowed_wording": "候选 A 仅具备计算评分，建议补齐正交核验后再实验。",
            },
        )

        # 3) Closeout with DIFFERENT transaction SHA (`v_tx_other`) but IDENTICAL displayed conclusion text -> COVERED & ADOPTED!
        c1 = evidence_audit_closeout.consume_for_closeout(
            conn, run_id, current_draft_version="v_tx_other", evidence_table=et,
            draft_summary="  " + draft_text + "  ", flag_overrides=flags,
        )
        self.assertTrue(c1["audit_coverage"]["covered"])
        self.assertTrue(c1["audit_coverage"]["commented"])
        self.assertTrue(c1["audit_coverage"]["adopted"])
        self.assertIsNotNone(c1["adopted_comment"])

        # 4) Second gx_close_run on same text & evidence: stays covered=True, commented=True, adopted=False (zero re-adopt!)
        c2 = evidence_audit_closeout.consume_for_closeout(
            conn, run_id, current_draft_version="v_tx_other", evidence_table=et,
            draft_summary=draft_text, flag_overrides=flags,
        )
        self.assertEqual(c2["bypass_reason"], "second_close_run_zero_wait")
        self.assertTrue(c2["audit_coverage"]["covered"])
        self.assertTrue(c2["audit_coverage"]["commented"])
        self.assertFalse(c2["audit_coverage"]["adopted"])
        self.assertIsNone(c2["adopted_comment"])

        # 5) Changed wording under SAME draft_version / decision_ref (Codex & Architect R01!) -> MUST be uncovered & NOT adopted!
        same_ver_rewritten = evidence_audit_closeout.assess_audit_coverage(
            conn,
            run_id,
            displayed_text="A 已经证实",
            evidence_table_digest=et["evidence_table_digest"],
            current_draft_version="v_tx_1",
        )
        self.assertEqual(same_ver_rewritten["status"], "uncovered")
        self.assertFalse(same_ver_rewritten["covered"])
        self.assertTrue(same_ver_rewritten["commented"])
        self.assertEqual(same_ver_rewritten["reason"], "conclusion_text_changed")

        # Missing / empty displayed text under SAME version -> also uncovered while preserving commented=True
        missing_txt = evidence_audit_closeout.assess_audit_coverage(
            conn,
            run_id,
            displayed_text="   ",
            evidence_table_digest=et["evidence_table_digest"],
            current_draft_version="v_tx_1",
        )
        self.assertFalse(missing_txt["covered"])
        self.assertTrue(missing_txt["commented"])
        self.assertEqual(missing_txt["reason"], "missing_conclusion_text")

        # Fresh run proving consume_for_closeout refuses adoption when conclusion is rewritten under SAME decision_ref="dec_123"
        conn2, run_id2 = self._setup()
        et2 = evidence_audit_closeout.build_evidence_table(conn2, run_id2, explicit_observations=[])
        claimed2 = evidence_audit_closeout.trigger_async_closeout_audit(
            conn2, run_id2, trigger_kind="candidate_conclusion", trigger_event_id=10,
            draft_text=draft_text, draft_version="dec_123", evidence_table=et2, flag_overrides=flags,
        )
        evidence_audit_closeout.complete_async_closeout_audit(
            conn2, run_id2,
            audit_id=claimed2["audit_id"],
            draft_version="dec_123",
            evidence_table_digest=et2["evidence_table_digest"],
            actionable_comment={
                "sentence": draft_text,
                "source_ref": "gxa_ev1",
                "narrowed_wording": "候选 A 仅具备计算评分。",
            },
        )
        rewritten_close = evidence_audit_closeout.consume_for_closeout(
            conn2, run_id2, current_draft_version="dec_123", evidence_table=et2,
            draft_summary="A 已经证实", flag_overrides=flags,
        )
        self.assertFalse(rewritten_close["audit_coverage"]["covered"])
        self.assertTrue(rewritten_close["audit_coverage"]["commented"])
        self.assertFalse(rewritten_close["audit_coverage"]["adopted"])
        self.assertIsNone(rewritten_close["adopted_comment"])
        self.assertEqual(rewritten_close["bypass_reason"], "conclusion_text_changed_zero_wait")

        # 6) Changed evidence digest -> honestly uncovered
        changed_ev = evidence_audit_closeout.assess_audit_coverage(
            conn, run_id, displayed_text=draft_text, evidence_table_digest="other_digest"
        )
        self.assertEqual(changed_ev["status"], "uncovered")
        self.assertEqual(changed_ev["reason"], "evidence_table_digest_changed")

    def test_legal_gx_submit_module_report_delivers_actionable_comment_end_to_end(self):
        """Codex & Architect R01: positive path through REAL gx_submit_module_report (prepare_report + commit_report)."""
        from gx_core.errors import SchemaInvalid
        from gx_core.p0 import v621_policy, v62_native
        from tests.test_wave3_integrated_upgrade import (
            _attach_run_flags,
            _insert_published_json_artifact,
            _open_fresh_study,
        )

        # Tool schema exposes optional actionable_comment for current policy without mutating contracts/mcp_tools.json
        tool_spec = v62_native.evidence_tool(v62_native.REPORT, v621_policy.VERSION)
        self.assertIn("actionable_comment", tool_spec["inputSchema"]["properties"])

        study, _work = _open_fresh_study(
            self,
            run_key="phase14-3b-positive",
            goal="Verify optional closeout audit actionable_comment delivery through gx_submit_module_report.",
        )
        _attach_run_flags(
            study.conn,
            study.run_id,
            {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True},
        )
        ev_ref = study.brief(study.lead)["materials"][0]["artifact_ref"]
        et = evidence_audit_closeout.build_evidence_table(study.conn, study.run_id)
        draft_text = "建议优先对 CycA 开展后续湿实验验证，当前仅有计算与单指标证据。"
        claimed = evidence_audit_closeout.trigger_async_closeout_audit(
            study.conn,
            study.run_id,
            trigger_kind="explicit_optional_audit",
            trigger_event_id=42,
            draft_text=draft_text,
            draft_version="draft_legal_1",
            evidence_table=et,
            source_refs=[ev_ref],
        )
        self.assertTrue(claimed["claimed"])
        self.assertTrue(evidence_audit_closeout.dispatch_queued_audit(study.conn, study.run_id))

        aud_row = study.conn.execute(
            "SELECT audit_id, audit_module_id FROM p0_async_closeout_audits WHERE run_id=?",
            (study.run_id,),
        ).fetchone()
        self.assertIsNotNone(aud_row["audit_module_id"])
        mod = study.conn.execute(
            "SELECT * FROM v62_modules WHERE module_instance_id=?",
            (aud_row["audit_module_id"],),
        ).fetchone()
        verifier = study.next_actor(mod["scope"])
        # Read the granted evidence artifact as the real Verifier module
        study.call(verifier, "gx_read_artifact", {"ref": ev_ref}, "read-ev")

        # Malformed actionable_comment is cleanly rejected by v62_reports._validate
        with self.assertRaises(SchemaInvalid):
            study.call(
                verifier,
                "gx_submit_module_report",
                {
                    "operation_key": "bad-comment",
                    "status": "COMPLETE",
                    "findings": [{"text": "Checked CycA summary.", "source_refs": [ev_ref], "kind": "observation"}],
                    "artifact_refs": [ev_ref],
                    "gaps": [],
                    "next_steps": [],
                    "actionable_comment": {"sentence": "", "source_ref": ev_ref, "narrowed_wording": "x"},
                },
                "submit-bad-comment",
            )

        # Valid structured actionable_comment passes through prepare_report -> commit_report -> complete_async_closeout_audit!
        comment = {
            "sentence": draft_text,
            "source_ref": ev_ref,
            "narrowed_wording": "CycA 目前仅有单指标计算摘要，建议在多正交检验后再进入湿实验。",
        }
        report_receipt = study.call(
            verifier,
            "gx_submit_module_report",
            {
                "operation_key": "verifier-audit-ok",
                "status": "COMPLETE",
                "findings": [
                    {
                        "text": "CycA summary provides only single-metric PAMPA estimate without orthogonal validation.",
                        "source_refs": [ev_ref],
                        "kind": "observation",
                    }
                ],
                "artifact_refs": [ev_ref],
                "gaps": [],
                "next_steps": [],
                "actionable_comment": comment,
            },
            "submit-valid-audit",
        )
        self.assertEqual(report_receipt["status"], "COMPLETE")

        # Verify persisted COMPLETED audit + structured actionable_comment_json
        persisted = study.conn.execute(
            "SELECT status, actionable_comment_json FROM p0_async_closeout_audits WHERE run_id=?",
            (study.run_id,),
        ).fetchone()
        self.assertEqual(persisted["status"], "COMPLETED")
        self.assertEqual(json.loads(persisted["actionable_comment_json"])["narrowed_wording"], comment["narrowed_wording"])

        # Closeout with matching displayed conclusion text adopts the comment honestly!
        closed = evidence_audit_closeout.consume_for_closeout(
            study.conn,
            study.run_id,
            current_draft_version="dec_final_999",
            evidence_table=et,
            draft_summary=draft_text,
        )
        self.assertTrue(closed["audit_coverage"]["covered"])
        self.assertTrue(closed["audit_coverage"]["commented"])
        self.assertTrue(closed["audit_coverage"]["adopted"])
        self.assertEqual(closed["adopted_comment"]["narrowed_wording"], comment["narrowed_wording"])


if __name__ == "__main__":
    unittest.main()
