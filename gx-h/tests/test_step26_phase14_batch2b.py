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

        # 5) Changed wording -> honestly uncovered
        changed = evidence_audit_closeout.assess_audit_coverage(
            conn, run_id, displayed_text="完全不同的最终结论文本。", evidence_table_digest=et["evidence_table_digest"]
        )
        self.assertEqual(changed["status"], "uncovered")
        self.assertEqual(changed["reason"], "conclusion_text_changed")

        # 6) Changed evidence digest -> honestly uncovered
        changed_ev = evidence_audit_closeout.assess_audit_coverage(
            conn, run_id, displayed_text=draft_text, evidence_table_digest="other_digest"
        )
        self.assertEqual(changed_ev["status"], "uncovered")
        self.assertEqual(changed_ev["reason"], "evidence_table_digest_changed")


if __name__ == "__main__":
    unittest.main()
