"""Track 1 Item 1 tests: concrete formal closeout readings, multi-sample disambiguation,
free prose plans/comparisons, overclaim quarantine, explicit misbinding mismatch details,
and process-material read-receipt reuse."""
import json
from pathlib import Path
import tempfile
import unittest

from gx_core.artifacts import ArtifactService
from gx_core.domain import ids
from gx_core.errors import SchemaInvalid
from gx_core.p0 import research_page, v623_endpoints, v623_endpoint_use
from gx_core.persistence import store


class TestTrack1FormalReadings(unittest.TestCase):
    def _setup_db(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        conn = store.open_store(Path(tmp) / "gx.db")
        self.addCleanup(conn.close)
        rid = "gxr_track1_item1"
        conn.execute(
            "INSERT INTO runs(run_id,project_ref,objective,workflow_id,workflow_version,inputs_json,status,created_at,updated_at) "
            "VALUES(?, 'proj_t1', '比较样本甲与样本乙的得分', 'wf', '1', '{}', 'RUNNING', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
            (rid,),
        )
        return conn, rid, ArtifactService(conn)

    def test_same_source_two_samples_formal_readings_and_counterexamples(self):
        conn, rid, assets = self._setup_db()
        table_ref = assets.put(
            run_id=rid,
            kind="json_report",
            media_type="application/json",
            content=ids.canonical_json({
                "samples": [
                    {"sample_id": "甲", "score": 1.36, "unit": "au"},
                    {"sample_id": "乙", "score": 2.80, "unit": "au"},
                ]
            }),
            origin="JOB_OUTPUT",
            put_by="test",
        ).artifact_ref

        m_a = "metric_" + "a" * 64
        m_b = "metric_" + "b" * 64
        metric_details = {
            m_a: {
                "schema": "gx.verified_metric/1",
                "metric_ref": m_a,
                "artifact_ref": table_ref,
                "metric_id": "score",
                "value": 1.36,
                "display": "1.36 au",
                "unit": "au",
                "scope": {"sample": "甲"},
                "selectors": {"json_pointer": "/samples/0/score"},
                "output_name": "samples.json",
            },
            m_b: {
                "schema": "gx.verified_metric/1",
                "metric_ref": m_b,
                "artifact_ref": table_ref,
                "metric_id": "score",
                "value": 2.80,
                "display": "2.80 au",
                "unit": "au",
                "scope": {"sample": "乙"},
                "selectors": {"json_pointer": "/samples/1/score"},
                "output_name": "samples.json",
            },
        }
        rows = v623_endpoints.compact_rows([metric_details[m_a], metric_details[m_b]], source_ref=table_ref)
        self.assertEqual(rows[0]["object"], "甲")
        self.assertEqual(rows[1]["object"], "乙")
        self.assertNotEqual(rows[0]["key"], rows[1]["key"])

        aliases = {f"{table_ref}#{rows[0]['key']}": m_a, f"{table_ref}#{rows[1]['key']}": m_b}
        inventory = ({table_ref: {m_a, m_b}}, aliases)
        selected_a = {m_a: {"source_ref": table_ref, "event_id": 42}}

        formal = v623_endpoint_use.build_formal_readings(conn, rid, selected_a, metric_details, inventory)
        self.assertEqual(len(formal), 1)
        self.assertEqual(formal[0]["object"], "甲")
        self.assertEqual(formal[0]["metric_id"], "score")
        self.assertEqual(formal[0]["value"], 1.36)
        self.assertEqual(formal[0]["unit"], "au")
        self.assertEqual(formal[0]["cite"], f"{table_ref}#{'a' * 12}")

        # 1) Plan / target prose: "甲实测 1.36，乙下轮目标是 3" -> must pass in 1 shot with NO overclaim!
        dec_plan = {
            "rationale": "甲实测 1.36，乙下轮目标是 3，建议下轮补充乙的条件优化。",
            "evidence_refs": [table_ref],
            "metric_refs": [m_a],
            "ops": [{"op": "close_run", "reason": "甲实测 1.36，乙下轮目标是 3。", "claim_refs": [], "unresolved": []}],
        }
        v623_endpoint_use.verify_cross_candidate_attribution(conn, rid, dec_plan, selected_a, metric_details, inventory)
        audit_plan = v623_endpoint_use.audit_formal_reading_endorsement(
            conn, rid,
            texts=[dec_plan["ops"][0]["reason"], dec_plan["rationale"]],
            formal_readings=formal,
            metric_details=metric_details,
            by_source=inventory[0],
            zh=True,
        )
        self.assertFalse(audit_plan["overclaim_detected"])
        self.assertEqual(audit_plan["endorsed_objects"], ["甲"])
        self.assertEqual(audit_plan["unendorsed_narrative_objects"], [])

        # 2) Joint overclaim: "甲乙均为 1.36" -> B must NOT enter formal results or gain summary endorsement!
        dec_both = {
            "rationale": "甲乙均为 1.36，因此两者都达到该水平。",
            "evidence_refs": [table_ref],
            "metric_refs": [m_a],
            "ops": [{"op": "close_run", "reason": "甲乙均为 1.36。", "claim_refs": [], "unresolved": []}],
        }
        # Does not crash; formal readings stay strictly 甲 and audit catches 乙!
        v623_endpoint_use.verify_cross_candidate_attribution(conn, rid, dec_both, selected_a, metric_details, inventory)
        audit_both = v623_endpoint_use.audit_formal_reading_endorsement(
            conn, rid,
            texts=[dec_both["ops"][0]["reason"], dec_both["rationale"]],
            formal_readings=formal,
            metric_details=metric_details,
            by_source=inventory[0],
            zh=True,
        )
        self.assertTrue(audit_both["overclaim_detected"])
        self.assertEqual(audit_both["endorsed_objects"], ["甲"])
        self.assertEqual(audit_both["unendorsed_narrative_objects"], ["乙"])
        # Verify REPORT.md headline & formal table exclude 乙 from formal results and summary endorsement
        mock_result = {
            "goal": "比较样本甲与样本乙的得分",
            "closure": {"committed_event": 50, "closed_event": 51},
            "final_decision": {
                "decision_ref": "gxa_dec1",
                "rendered": {"reason": "甲乙均为 1.36。", "rationale": "甲乙均为 1.36。", "unresolved": []},
                "used_endpoints": [],
                "formal_readings": formal,
                "evidence_refs": [table_ref],
            },
            "formal_readings": formal,
            "formal_reading_audit": audit_both,
            "jobs": [],
            "materials": [],
            "predictions": [],
            "post_read_actions": [],
            "rejected_decisions": [],
        }
        md = research_page.page(mock_result)
        headline_block = md.split("## 原始结题叙述")[0]
        self.assertNotIn("甲乙均为 1.36", headline_block)
        self.assertIn("## 正式读数", headline_block)
        self.assertIn("| 甲 | score | 1.36 au | au |", headline_block)
        self.assertNotIn("| 乙 |", headline_block)

        # 3) Explicit binding of 甲's row to 乙 inside the SAME source -> MUST fail with concrete mismatch details!
        dec_explicit_row = {
            "rationale": f"乙实测 1.36 ({table_ref}#{'a' * 12})。",
            "evidence_refs": [table_ref],
            "metric_refs": [m_a],
            "ops": [{"op": "close_run", "reason": f"乙得分见 {table_ref}#{'a' * 12}。", "claim_refs": [], "unresolved": []}],
        }
        with self.assertRaises(SchemaInvalid) as exc_row:
            v623_endpoint_use.verify_cross_candidate_attribution(conn, rid, dec_explicit_row, selected_a, metric_details, inventory)
        self.assertEqual(exc_row.exception.details["reason"], "cross_candidate_metric_mismatch")
        mismatches = exc_row.exception.details["mismatches"]
        self.assertEqual(len(mismatches), 1)
        self.assertEqual(mismatches[0]["row_objects"], ["甲"])
        self.assertEqual(mismatches[0]["claimed_objects"], ["乙"])
        self.assertEqual(mismatches[0]["metric_id"], "score")
        self.assertEqual(mismatches[0]["value"], "1.36 au")

        # 4) Explicit structured formal_bindings misbinding 甲's row to 乙 -> concrete mismatch!
        dec_struct_bind = {
            "rationale": "甲实测 1.36。",
            "evidence_refs": [table_ref],
            "metric_refs": [m_a],
            "formal_bindings": [{"object": "乙", "cite": f"{table_ref}#{'a' * 12}"}],
            "ops": [{"op": "close_run", "reason": "结题。", "claim_refs": [], "unresolved": []}],
        }
        with self.assertRaises(SchemaInvalid) as exc_bind:
            v623_endpoint_use.verify_cross_candidate_attribution(conn, rid, dec_struct_bind, selected_a, metric_details, inventory)
        self.assertEqual(exc_bind.exception.details["reason"], "cross_candidate_metric_mismatch")
        self.assertEqual(exc_bind.exception.details["mismatches"][0]["row_objects"], ["甲"])
        self.assertEqual(exc_bind.exception.details["mismatches"][0]["claimed_objects"], ["乙"])

    def test_only_sample_a_exists_in_metrics_still_catches_joint_overclaim_and_allows_plan(self):
        conn, rid, assets = self._setup_db()
        src_a = assets.put(
            run_id=rid,
            kind="json_report",
            media_type="application/json",
            content=ids.canonical_json({"sample": "甲", "score": 1.36}),
            origin="JOB_OUTPUT",
            put_by="test",
        ).artifact_ref
        m_a = "metric_" + "c" * 64
        metric_details = {
            m_a: {
                "schema": "gx.verified_metric/1",
                "metric_ref": m_a,
                "artifact_ref": src_a,
                "metric_id": "score",
                "value": 1.36,
                "display": "1.36",
                "unit": "1",
                "scope": {"sample": "甲"},
                "output_name": "a.json",
            }
        }
        inventory = ({src_a: {m_a}}, {f"{src_a}#{'c' * 12}": m_a})
        selected_a = {m_a: {"source_ref": src_a, "event_id": 10}}
        formal = v623_endpoint_use.build_formal_readings(conn, rid, selected_a, metric_details, inventory)

        # Plan/target -> no overclaim
        audit_ok = v623_endpoint_use.audit_formal_reading_endorsement(
            conn, rid, texts=["甲实测 1.36，乙下轮目标是 3"], formal_readings=formal,
            metric_details=metric_details, by_source=inventory[0], zh=True,
        )
        self.assertFalse(audit_ok["overclaim_detected"])

        # Joint overclaim even when 乙 has zero metrics in DB -> caught!
        audit_bad = v623_endpoint_use.audit_formal_reading_endorsement(
            conn, rid, texts=["甲乙均为 1.36"], formal_readings=formal,
            metric_details=metric_details, by_source=inventory[0], zh=True,
        )
        self.assertTrue(audit_bad["overclaim_detected"])
        self.assertEqual(audit_bad["unendorsed_narrative_objects"], ["乙"])

        # Comparison prose ("甲的 1.36 优于乙") -> allowed freely without overclaim!
        audit_cmp = v623_endpoint_use.audit_formal_reading_endorsement(
            conn, rid, texts=["甲的 1.36 优于乙，建议继续验证。"], formal_readings=formal,
            metric_details=metric_details, by_source=inventory[0], zh=True,
        )
        self.assertFalse(audit_cmp["overclaim_detected"])

        # Decimal value in the same clause must NOT split the subject from the explicit citation,
        # and Chinese/English noun-prefixed misbindings must be rejected when 乙 has no row in DB.
        cite_a = f"{src_a}#{'c' * 12}"
        dec_ok_decimal = {
            "rationale": f"样本甲的实测结果为 1.36 au（见 {cite_a}）。",
            "evidence_refs": [src_a],
            "metric_refs": [m_a],
            "ops": [{"op": "close_run", "reason": f"样本甲的实测结果为 1.36 au（见 {cite_a}）。", "claim_refs": [], "unresolved": []}],
        }
        v623_endpoint_use.verify_cross_candidate_attribution(conn, rid, dec_ok_decimal, selected_a, metric_details, inventory)

        dec_bad_zh_decimal = {
            "rationale": f"样本乙的实测结果为 1.36 au（见 {cite_a}）。",
            "evidence_refs": [src_a],
            "metric_refs": [m_a],
            "ops": [{"op": "close_run", "reason": f"样本乙的实测结果为 1.36 au（见 {cite_a}）。", "claim_refs": [], "unresolved": []}],
        }
        with self.assertRaises(SchemaInvalid) as exc_zh:
            v623_endpoint_use.verify_cross_candidate_attribution(conn, rid, dec_bad_zh_decimal, selected_a, metric_details, inventory)
        self.assertEqual(exc_zh.exception.details["reason"], "cross_candidate_metric_mismatch")
        self.assertEqual(exc_zh.exception.details["mismatches"][0]["row_objects"], ["甲"])
        self.assertEqual(exc_zh.exception.details["mismatches"][0]["claimed_objects"], ["乙"])

        dec_bad_en_decimal = {
            "rationale": f"Sample B measured 1.36 au (see {cite_a}).",
            "evidence_refs": [src_a],
            "metric_refs": [m_a],
            "ops": [{"op": "close_run", "reason": f"Sample B measured 1.36 au (see {cite_a}).", "claim_refs": [], "unresolved": []}],
        }
        with self.assertRaises(SchemaInvalid) as exc_en:
            v623_endpoint_use.verify_cross_candidate_attribution(conn, rid, dec_bad_en_decimal, selected_a, metric_details, inventory)
        self.assertEqual(exc_en.exception.details["reason"], "cross_candidate_metric_mismatch")
        self.assertEqual(exc_en.exception.details["mismatches"][0]["row_objects"], ["甲"])
        self.assertEqual(exc_en.exception.details["mismatches"][0]["claimed_objects"], ["B"])

    def test_process_material_reuses_read_receipt_without_row_retyping_while_unread_stays_blocked(self):
        from unittest.mock import patch
        from gx_core.p0 import v623_exposure
        conn, rid, _ = self._setup_db()
        src_primary = "gxa_primary_src"
        src_proc_read = "gxa_process_read"
        src_proc_unread = "gxa_process_unread"
        m_p = "metric_" + "1" * 64
        m_r = "metric_" + "2" * 64
        m_u = "metric_" + "3" * 64
        inventory = (
            {src_primary: {m_p}, src_proc_read: {m_r}, src_proc_unread: {m_u}},
            {f"{src_primary}#{'1'*12}": m_p, f"{src_proc_read}#{'2'*12}": m_r, f"{src_proc_unread}#{'3'*12}": m_u},
        )
        task = {"task_id": "t1", "goal_version": 1}
        root = {"run_id": rid, "lease_id": "l1", "thread_id": "th1"}
        selected = {m_p: {"source_ref": src_primary, "event_id": 5}}
        deliveries = {(src_primary, m_p): {"source_ref": src_primary, "event_id": 5}}

        # 1) Read process material alongside selected primary reading -> succeeds & records inherited_process_refs!
        dec_ok = {
            "rationale": "Primary metric establishes result; earlier process check was already reviewed.",
            "evidence_refs": [src_primary, src_proc_read],
            "metric_refs": [m_p],
            "ops": [{"op": "close_run", "reason": "Close using primary metric.", "claim_refs": [], "unresolved": []}],
        }
        with patch.object(v623_exposure, "received", return_value=deliveries):
            res = v623_endpoint_use.verify(
                conn, task, root, "turn1", dec_ok, inventory,
                closing=True, selected=selected, read_process_refs={src_proc_read},
            )
        self.assertEqual(res["used_metric_refs"], [m_p])
        self.assertEqual(res["inherited_process_refs"], [src_proc_read])

        # 2) Unread process material in evidence_refs -> STILL blocked with endpoint_use_unspecified!
        dec_bad = {
            "rationale": "Primary metric establishes result.",
            "evidence_refs": [src_primary, src_proc_unread],
            "metric_refs": [m_p],
            "ops": [{"op": "close_run", "reason": "Close.", "claim_refs": [], "unresolved": []}],
        }
        with patch.object(v623_exposure, "received", return_value=deliveries), self.assertRaises(SchemaInvalid) as exc:
            v623_endpoint_use.verify(
                conn, task, root, "turn1", dec_bad, inventory,
                closing=True, selected=selected, read_process_refs={src_proc_read},
            )
        self.assertEqual(exc.exception.details["reason"], "endpoint_use_unspecified")
        self.assertEqual(exc.exception.details["source_refs"], [src_proc_unread])


if __name__ == "__main__":
    unittest.main()
