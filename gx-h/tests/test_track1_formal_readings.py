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

        # 3) Track 2.1: Free-text prose in rationale/reason NEVER blocks close_run, even with explicit
        #    cross-object text or hypotheses/disagreements; formal readings remain strictly backed by selected rows
        #    and audit_formal_reading_endorsement isolates any unendorsed object in REPORT.md!
        dec_explicit_row = {
            "rationale": f"乙实测 1.36 ({table_ref}#{'a' * 12})。",
            "evidence_refs": [table_ref],
            "metric_refs": [m_a],
            "ops": [{"op": "close_run", "reason": f"乙得分见 {table_ref}#{'a' * 12}。", "claim_refs": [], "unresolved": []}],
        }
        v623_endpoint_use.verify_cross_candidate_attribution(conn, rid, dec_explicit_row, selected_a, metric_details, inventory)

        # 4) Explicit structured formal_bindings misbinding 甲's row to 乙 -> STILL raises concrete mismatch!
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

        # Track 2.1: Free prose in rationale/reason NEVER blocks close_run; explicit structured
        # formal_bindings misbinding STILL raises cross_candidate_metric_mismatch.
        cite_a = f"{src_a}#{'c' * 12}"
        dec_ok_decimal = {
            "rationale": f"样本甲的实测结果为 1.36 au（见 {cite_a}）。",
            "evidence_refs": [src_a],
            "metric_refs": [m_a],
            "ops": [{"op": "close_run", "reason": f"样本甲的实测结果为 1.36 au（见 {cite_a}）。", "claim_refs": [], "unresolved": []}],
        }
        v623_endpoint_use.verify_cross_candidate_attribution(conn, rid, dec_ok_decimal, selected_a, metric_details, inventory)

        dec_free_zh = {
            "rationale": f"样本乙的假说目标或分歧记录为 1.36 au（对比 {cite_a}）。",
            "evidence_refs": [src_a],
            "metric_refs": [m_a],
            "ops": [{"op": "close_run", "reason": f"样本乙的对比说明（参考 {cite_a}）。", "claim_refs": [], "unresolved": []}],
        }
        v623_endpoint_use.verify_cross_candidate_attribution(conn, rid, dec_free_zh, selected_a, metric_details, inventory)

        dec_bad_struct_en = {
            "rationale": f"Sample A measured 1.36 au (see {cite_a}).",
            "evidence_refs": [src_a],
            "metric_refs": [m_a],
            "formal_bindings": [{"object": "Sample B", "cite": cite_a}],
            "ops": [{"op": "close_run", "reason": "Close.", "claim_refs": [], "unresolved": []}],
        }
        with self.assertRaises(SchemaInvalid) as exc_en:
            v623_endpoint_use.verify_cross_candidate_attribution(conn, rid, dec_bad_struct_en, selected_a, metric_details, inventory)
        self.assertEqual(exc_en.exception.details["reason"], "cross_candidate_metric_mismatch")
        self.assertEqual(exc_en.exception.details["mismatches"][0]["row_objects"], ["甲"])
        self.assertEqual(exc_en.exception.details["mismatches"][0]["claimed_objects"], ["Sample B"])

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

    def test_json_pointer_binds_own_container_never_crosses_sibling_arrays_track11_item4(self):
        """Track 1.1 Item 4: /samples/0/score in a JSON containing both `candidates` and `samples`
        MUST bind to Sample-B (samples[0]) and NEVER cross over to candidates[0] (Control-X)."""
        conn, rid, assets = self._setup_db()
        mixed_ref = assets.put(
            run_id=rid,
            kind="json_report",
            media_type="application/json",
            content=ids.canonical_json({
                "candidates": [{"name": "Control-X", "score": 1.10}],
                "samples": [{"sample_id": "Sample-B", "score": 2.80}],
                "summary": {"mean_score": 1.95},
            }),
            origin="JOB_OUTPUT",
            put_by="test",
        ).artifact_ref

        m_sample_b = "metric_" + "d" * 64
        m_control_x = "metric_" + "e" * 64
        m_summary = "metric_" + "f" * 64
        metric_details = {
            m_sample_b: {
                "schema": "gx.verified_metric/1",
                "metric_ref": m_sample_b,
                "artifact_ref": mixed_ref,
                "metric_id": "score",
                "value": 2.80,
                "display": "2.80",
                "unit": "au",
                "selectors": {"json_pointer": "/samples/0/score"},
                "output_name": "mixed.json",
            },
            m_control_x: {
                "schema": "gx.verified_metric/1",
                "metric_ref": m_control_x,
                "artifact_ref": mixed_ref,
                "metric_id": "score",
                "value": 1.10,
                "display": "1.10",
                "unit": "au",
                "selectors": {"json_pointer": "/candidates/0/score"},
                "output_name": "mixed.json",
            },
            m_summary: {
                "schema": "gx.verified_metric/1",
                "metric_ref": m_summary,
                "artifact_ref": mixed_ref,
                "metric_id": "mean_score",
                "value": 1.95,
                "display": "1.95",
                "unit": "au",
                "selectors": {"json_pointer": "/summary/mean_score"},
                "output_name": "mixed.json",
            },
        }
        aliases = {
            f"{mixed_ref}#{'d' * 12}": m_sample_b,
            f"{mixed_ref}#{'e' * 12}": m_control_x,
            f"{mixed_ref}#{'f' * 12}": m_summary,
        }
        inventory = ({mixed_ref: {m_sample_b, m_control_x, m_summary}}, aliases)

        # /samples/0/score MUST attribute strictly to Sample-B, NEVER Control-X!
        formal_b = v623_endpoint_use.build_formal_readings(
            conn, rid, {m_sample_b: {"source_ref": mixed_ref, "event_id": 7}}, metric_details, inventory
        )
        self.assertEqual(len(formal_b), 1)
        self.assertEqual(formal_b[0]["object"], "Sample-B")
        self.assertEqual(formal_b[0]["value"], 2.80)

        # /candidates/0/score attributes strictly to Control-X!
        formal_x = v623_endpoint_use.build_formal_readings(
            conn, rid, {m_control_x: {"source_ref": mixed_ref, "event_id": 8}}, metric_details, inventory
        )
        self.assertEqual(formal_x[0]["object"], "Control-X")
        self.assertEqual(formal_x[0]["value"], 1.10)

        # /summary/mean_score has NO object identity -> stays None (never falls back to Control-X!)
        formal_s = v623_endpoint_use.build_formal_readings(
            conn, rid, {m_summary: {"source_ref": mixed_ref, "event_id": 9}}, metric_details, inventory
        )
        self.assertIsNone(formal_s[0]["object"])

        # Structured binding of Sample-B's /samples/0/score row to Control-X MUST raise cross_candidate_metric_mismatch,
        # while free-text rationale/reason prose is never intercepted!
        dec_free = {
            "rationale": f"Comparing Control-X against Sample-B's 2.80 ({mixed_ref}#{'d' * 12}) for next-round planning.",
            "evidence_refs": [mixed_ref],
            "metric_refs": [m_sample_b],
            "ops": [{"op": "close_run", "reason": f"Control-X next target > 2.80 (ref {mixed_ref}#{'d' * 12}).", "claim_refs": [], "unresolved": []}],
        }
        v623_endpoint_use.verify_cross_candidate_attribution(
            conn, rid, dec_free, {m_sample_b: {"source_ref": mixed_ref, "event_id": 7}}, metric_details, inventory
        )
        dec_misbind = {
            "rationale": "Structured binding test.",
            "evidence_refs": [mixed_ref],
            "metric_refs": [m_sample_b],
            "formal_bindings": [{"object": "Control-X", "cite": f"{mixed_ref}#{'d' * 12}"}],
            "ops": [{"op": "close_run", "reason": "Close.", "claim_refs": [], "unresolved": []}],
        }
        with self.assertRaises(SchemaInvalid) as exc:
            v623_endpoint_use.verify_cross_candidate_attribution(
                conn, rid, dec_misbind, {m_sample_b: {"source_ref": mixed_ref, "event_id": 7}}, metric_details, inventory
            )
        self.assertEqual(exc.exception.details["reason"], "cross_candidate_metric_mismatch")
        self.assertEqual(exc.exception.details["mismatches"][0]["row_objects"], ["Sample-B"])
        self.assertEqual(exc.exception.details["mismatches"][0]["claimed_objects"], ["Control-X"])

    def test_target_keyword_never_skips_achieved_overclaim_while_allowing_future_plan_track11_item4(self):
        """Track 1.1 Item 4: '甲乙均达到目标值 1.36' MUST isolate unbacked 乙 instead of skipping on '目标',
        while genuine future plan '甲实测 1.36，乙下轮目标是 3' continues to pass cleanly."""
        conn, rid, assets = self._setup_db()
        src_ref = assets.put(
            run_id=rid,
            kind="json_report",
            media_type="application/json",
            content=ids.canonical_json({
                "samples": [
                    {"sample_id": "甲", "score": 1.36},
                    {"sample_id": "乙", "score": 2.80},
                ]
            }),
            origin="JOB_OUTPUT",
            put_by="test",
        ).artifact_ref
        m_a = "metric_" + "9" * 64
        metric_details = {
            m_a: {
                "schema": "gx.verified_metric/1",
                "metric_ref": m_a,
                "artifact_ref": src_ref,
                "metric_id": "score",
                "value": 1.36,
                "display": "1.36",
                "unit": "au",
                "selectors": {"json_pointer": "/samples/0/score"},
                "output_name": "res.json",
            }
        }
        inventory = ({src_ref: {m_a}}, {f"{src_ref}#{'9' * 12}": m_a})
        formal = v623_endpoint_use.build_formal_readings(
            conn, rid, {m_a: {"source_ref": src_ref, "event_id": 11}}, metric_details, inventory
        )
        self.assertEqual(formal[0]["object"], "甲")

        # 1) Counterexample: '甲乙均达到目标值 1.36' -> MUST detect overclaim on 乙!
        for bad_prose in (
            "甲乙均达到目标值 1.36",
            "甲乙均达到目标值 3",
            "甲、乙均已满足阈值 1.36",
            "乙已达到目标值 1.36",
        ):
            audit = v623_endpoint_use.audit_formal_reading_endorsement(
                conn, rid, texts=[bad_prose], formal_readings=formal,
                metric_details=metric_details, by_source=inventory[0], zh=True,
            )
            self.assertTrue(audit["overclaim_detected"], msg=f"Should detect overclaim for: {bad_prose}")
            self.assertEqual(audit["endorsed_objects"], ["甲"])
            self.assertIn("乙", audit["unendorsed_narrative_objects"], msg=f"Should isolate 乙 for: {bad_prose}")

        # 2) English counterexample: 'Both SampleA and SampleB reached the target value of 1.36'
        src_en = assets.put(
            run_id=rid,
            kind="json_report",
            media_type="application/json",
            content=ids.canonical_json({"samples": [{"sample_id": "SampleA", "score": 1.36}]}),
            origin="JOB_OUTPUT",
            put_by="test",
        ).artifact_ref
        m_en = "metric_" + "8" * 64
        md_en = {
            m_en: {
                "schema": "gx.verified_metric/1",
                "metric_ref": m_en,
                "artifact_ref": src_en,
                "metric_id": "score",
                "value": 1.36,
                "display": "1.36",
                "unit": "au",
                "selectors": {"json_pointer": "/samples/0/score"},
                "output_name": "en.json",
            }
        }
        formal_en = v623_endpoint_use.build_formal_readings(
            conn, rid, {m_en: {"source_ref": src_en, "event_id": 12}}, md_en, ({src_en: {m_en}}, {})
        )
        audit_en = v623_endpoint_use.audit_formal_reading_endorsement(
            conn, rid,
            texts=["Both SampleA and SampleB reached the target value of 1.36."],
            formal_readings=formal_en, metric_details=md_en, by_source={src_en: {m_en}}, zh=False,
        )
        self.assertTrue(audit_en["overclaim_detected"])
        self.assertIn("SampleB", audit_en["unendorsed_narrative_objects"])

        # 3) Genuine forward plans MUST continue to pass without overclaim!
        for ok_prose in (
            "甲实测 1.36，乙下轮目标是 3",
            "甲实测 1.36，乙的目标是 3，建议后续补充测定。",
            "甲实测 1.36，如果乙下轮实测达到 3，再纳入候选。",
        ):
            audit_ok = v623_endpoint_use.audit_formal_reading_endorsement(
                conn, rid, texts=[ok_prose], formal_readings=formal,
                metric_details=metric_details, by_source=inventory[0], zh=True,
            )
            self.assertFalse(audit_ok["overclaim_detected"], msg=f"Should allow genuine plan: {ok_prose}")
            self.assertEqual(audit_ok["unendorsed_narrative_objects"], [])


if __name__ == "__main__":
    unittest.main()
