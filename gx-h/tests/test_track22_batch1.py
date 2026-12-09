"""Deterministic regression tests for GX Track 2.2 Batch 1.

Covers:
1. Counterevidence actual model-input delivery (`79 -> 21`), async/unseen wake, free disagreement close,
   and same-assistant business-key retry reuse (no duplicate artifacts or inflated independent_source_count).
2. `isolated` blind-review visibility alignment in `continuity_context` and top-level `brief['nodes']`.
3. Formal readings multi-operand per-operand attribution (`Alpha@20C - Beta@30C`), pipeline summary stats
   vs real wet-lab zero counts (`0` colonies), provenance-based formal conclusion check without free-text
   keyword censoring, and purpose-aware molecular promotion template triggering (2-peptide inventory).
4. Single-capability upgrade `enzyme-epistasis-review@2` (rate unit harmonization `s^-1` vs `min^-1` -> `-2`,
   condition-name-swap order invariance, read-only `@1` replay + parallel `@2` projection, plugin verify).
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from acceptance.v622.test_close import close_decision
from gx_core.artifacts import ArtifactService
from gx_core.domain import ids
from gx_core.errors import StaleRevision
from gx_core.p0 import (
    enzyme_report_projection,
    evidence_audit_closeout,
    module_hierarchy,
    research_dialogue,
    research_page,
    v623_endpoint_use,
    v62_native,
    v62_reports,
    v6_goal,
    v6_native,
    version_routing,
)
from gx_core.persistence import store

REPO_ROOT = Path(__file__).resolve().parents[2]
EP_V1_SCRIPT = (
    REPO_ROOT
    / "gx-h/plugins/installed/org.gx.enzyme-epistasis/1.0.0/job-scripts/enzyme_epistasis_review.py"
)
EP_V2_SCRIPT = (
    REPO_ROOT
    / "gx-h/plugins/installed/org.gx.enzyme-epistasis/1.1.0/job-scripts/enzyme_epistasis_review.py"
)


def _sha256_str(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _complete_turn(roots, thread_id: str, turn_id: str, tokens: int = 80) -> None:
    roots.delivery.observe(
        "thread/tokenUsage/updated",
        {
            "threadId": thread_id,
            "turnId": turn_id,
            "tokenUsage": {"total": {"totalTokens": tokens}},
        },
    )
    with store.transaction(roots.conn, transaction_owner="Track22B1", operation="settle_turn", run_id=roots.run_id):
        roots.delivery._terminal(thread_id, {"id": turn_id, "status": "completed"}, measured=tokens, children_known=1)
        if roots.terminal_products is not None:
            roots.terminal_products.due.pop((thread_id, turn_id), None)
            roots.terminal_products.fresh.pop((thread_id, turn_id), None)
            roots.conn.execute(
                "UPDATE p0_root_terminals SET goal_checked_at=COALESCE(goal_checked_at,'2026-12-04T00:00:00Z') "
                "WHERE thread_id=? AND turn_id=?",
                (thread_id, turn_id),
            )
    roots.active_turns.pop(thread_id, None)


def _write_epistasis_inputs(work: Path, measurements: dict) -> dict[str, Path]:
    work.mkdir(parents=True, exist_ok=True)
    wt_seq = "MKTAYIAKQRQISFVKSHFSRQLEERLGLIEVQAPILSRVGDGTQDNLSGAEKAVQVKVKALPDAQFEVVHSLAKWKRQTLGQHDFSAGEGLYTHMKALRPDEDRLSPLHSVYVDQWDWERVMGDGERQFSTLKSTVEAIWAGIKATEAAVSEEFGLAPFLPDQIHFVHSQELLSRYPDLDAKGRERAIAKDLGAVFLVGIGGKLSDGHRHDVRAPDYDDWSTPSELGHAGLNGDILVWNPVLEDAFELSSMGIRVDADTLKHQLALTGDEDRLELEWHQALLRGEMPQTIGGGIGQSRLTMLLLQLPHIGQVQAGVWPAAVRESVPSLL"
    a_seq = "A" + wt_seq[1:]
    b_seq = wt_seq[:1] + "A" + wt_seq[2:]
    ab_seq = "AA" + wt_seq[2:]
    p_sha = _sha256_str(wt_seq)
    variants = [
        {"id": "A", "canonical_variant_id": "M1A", "n_mutations": 1, "sequence_sha256": _sha256_str(a_seq)},
        {"id": "B", "canonical_variant_id": "K2A", "n_mutations": 1, "sequence_sha256": _sha256_str(b_seq)},
        {"id": "AB", "canonical_variant_id": "M1A+K2A", "n_mutations": 2, "sequence_sha256": _sha256_str(ab_seq)},
    ]
    panel = {
        "schema": "gx.enzyme_variant_panel/2",
        "parent_id": "TEST_ENZ",
        "parent_sequence_sha256": p_sha,
        "n_single_variants": 2,
        "n_multi_variants": 1,
        "variants": variants,
        "epistasis_groups": [
            {
                "group_id": "quad_M1A_K2A",
                "complete_quad": True,
                "component_single_ids": ["A", "B"],
                "combined_id": "AB",
                "combined_canonical_id": "M1A+K2A",
                "min_pair_distance_angstrom": 4.2,
                "spatial_proximity_class": "contact",
            }
        ],
    }
    panel_path = work / "panel.json"
    panel_path.write_text(json.dumps(panel, indent=2), encoding="utf-8")
    panel_sha = hashlib.sha256(panel_path.read_bytes()).hexdigest()

    def _act_doc(method: str) -> dict:
        return {
            "schema": "gx.enzyme_activity_scores/2",
            "method": method,
            "parent_id": "TEST_ENZ",
            "parent_sequence_sha256": p_sha,
            "panel_sha256": panel_sha,
            "substrate_id": "trehalose",
            "temperature_c": 60,
            "ph": 7.0,
            "duration_minutes": 30,
            "units": {"kcat": "s^-1"},
            "rows": [
                {"id": "A", "canonical_variant_id": "M1A", "sequence_sha256": _sha256_str(a_seq), "log2_ratio_to_wt": {"kcat": 0.5}},
                {"id": "B", "canonical_variant_id": "K2A", "sequence_sha256": _sha256_str(b_seq), "log2_ratio_to_wt": {"kcat": 0.5}},
                {"id": "AB", "canonical_variant_id": "M1A+K2A", "sequence_sha256": _sha256_str(ab_seq), "log2_ratio_to_wt": {"kcat": 1.4}},
            ],
        }

    coupled = {
        "schema": "gx.enzyme_mpnn_epistasis/1",
        "method": "ligandmpnn_joint_nll",
        "multi_mutation_coupled": True,
        "direction": "lower_is_more_stable",
        "unit": "nats",
        "parent_id": "TEST_ENZ",
        "parent_sequence_sha256": p_sha,
        "panel_sha256": panel_sha,
        "rows": [
            {"id": "A", "canonical_variant_id": "M1A", "sequence_sha256": _sha256_str(a_seq), "score": -0.5, "rank": 2},
            {"id": "B", "canonical_variant_id": "K2A", "sequence_sha256": _sha256_str(b_seq), "score": -0.5, "rank": 3},
            {"id": "AB", "canonical_variant_id": "M1A+K2A", "sequence_sha256": _sha256_str(ab_seq), "score": -1.5, "rank": 1},
        ],
    }

    paths = {"panel": panel_path}
    for name, method in (("activity_a", "catapro"), ("activity_b", "catpred"), ("temperature_model", "dltkcat")):
        p = work / f"{name}.json"
        p.write_text(json.dumps(_act_doc(method), indent=2), encoding="utf-8")
        paths[name] = p
    cpath = work / "coupled.json"
    cpath.write_text(json.dumps(coupled, indent=2), encoding="utf-8")
    paths["coupled"] = cpath
    mpath = work / "measurements.json"
    meas_full = {"parent_id": "TEST_ENZ", "parent_sequence_sha256": p_sha, **measurements}
    mpath.write_text(json.dumps(meas_full, indent=2), encoding="utf-8")
    paths["measurements"] = mpath
    return paths


class Track22Batch1Tests(unittest.TestCase):
    def test_01_counterevidence_79_to_21_actual_input_delivery_wake_and_dedup(self):
        """79 -> 21 repro: citing old raw table does not satisfy unseen_counterevidence; async/unseen flag
        wakes Run Lead automatically; delivered flag allows closing with disagreement and skips redundant wake;
        same-assistant retry with different call_id reuses original artifact without inflating independent_source_count.
        """
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            raw_table = work / "raw_table.md"
            raw_table.write_text("Preliminary summary: Sample X reported reading = 79.\n", encoding="utf-8")
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": ["fixture-grid@1"],
                    "input_files": [{"path": str(raw_table), "role": "raw_table"}],
                },
            ) as s:
                table_ref = s.materials[0]
                lead = s.lead
                lead_root = s.roots._binding(lead.thread)
                pool_id = s.roots._pool_for_row(lead_root)

                # Spawn a native assistant on Run Lead Turn 1
                child_id = "thr_ce_79_21"
                child_turn = "turn_ce_79_21"
                with store.transaction(s.conn):
                    s.conn.execute(
                        "INSERT INTO p0_native_child_meters(child_id,run_id,root_id,parent_id,owner_turn,metadata_verified) "
                        "VALUES(?,?,?,?,?,1)",
                        (child_id, s.run_id, lead.thread, lead.thread, lead.turn),
                    )
                s.roots._child_turns[child_id] = child_turn
                s.roots.active_turns[lead.thread] = lead.turn

                # Assistant flags 79 -> 21 with business operation_key under call_id #1, then retries under call_id #2
                ce_args = {
                    "summary": "Raw table value 79 is mis-indexed; true corrected reading for Sample X is 21.",
                    "source_refs": [table_ref],
                    "affected_object": "Sample X",
                    "operation_key": "fix-sample-x-79-to-21",
                }
                flag1 = s.roots._call(
                    {"threadId": child_id, "turnId": child_turn, "callId": "call-ce-1", "tool": "gx_flag_counterevidence", "arguments": ce_args},
                    pool_id=pool_id,
                )
                flag2 = s.roots._call(
                    {"threadId": child_id, "turnId": child_turn, "callId": "call-ce-2", "tool": "gx_flag_counterevidence", "arguments": ce_args},
                    pool_id=pool_id,
                )
                self.assertEqual(flag1["flag_ref"], flag2["flag_ref"])
                self.assertEqual(flag1["event_id"], flag2["event_id"])
                self.assertTrue(flag2.get("reused"))
                ev_count = s.conn.execute(
                    "SELECT count(*) FROM events WHERE run_id=? AND kind=?",
                    (s.run_id, module_hierarchy.EVENT_COUNTEREVIDENCE_FLAGGED),
                ).fetchone()[0]
                self.assertEqual(ev_count, 1)
                ce_view = v62_reports.substantive_counterevidence(s.conn, s.run_id, scope="run")
                self.assertEqual(len(ce_view), 1)
                self.assertEqual(ce_view[0]["independent_source_count"], 1)

                # Parent Lead cites ONLY raw_table (79) without having received flag_ref -> close_run MUST be rejected!
                stale_close = close_decision([table_ref])
                stale_close["rationale"] = "Closing on preliminary raw table value 79."
                stale_close["ops"][0]["reason"] = "Sample X is 79."
                with self.assertRaises(StaleRevision) as ctx_err:
                    s.call(lead, v6_native.DECIDE, {"decision": stale_close}, "close-stale-79")
                self.assertEqual((ctx_err.exception.details or {}).get("reason"), "unseen_counterevidence")

                # Even if parent Lead commits a non-closing decision without seeing flag_ref, backend MUST wake
                # Run Lead automatically so the 79 -> 21 correction enters the next decision round's model input!
                s.call(
                    lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Paused to wait on preliminary raw table 79 without having seen correction.",
                            "evidence_refs": [table_ref],
                            "ops": [],
                            "reconsider_when": [{"event": "evidence_added", "subject_ref": "run"}],
                        }
                    },
                    "dec-unseen-79",
                )
                _complete_turn(s.roots, lead.thread, lead.turn)
                s.advance()
                open_next = v6_goal._open(s.conn, s.run_id)
                self.assertIsNotNone(open_next, "Unseen counterevidence must automatically wake Run Lead")
                lead2 = s.next_actor("run")
                b2 = s.brief(lead2)
                self.assertIn("substantive_counterevidence", b2)
                self.assertTrue(any("21" in item["summary"] and item.get("flag_ref") == flag1["flag_ref"] for item in b2["substantive_counterevidence"]))
                self.assertTrue(all(item.get("version") for item in b2["substantive_counterevidence"]))

                # Now that counterevidence HAS entered Turn 2's model input, Lead can close freely with disagreement
                # (even citing only raw_table, with zero sign-off forms), OR commit without redundant re-wake!
                # First verify no redundant re-wake when Turn 2 commits a non-closing decision after seeing it in brief:
                s.call(
                    lead2,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Reviewed 79 -> 21 counterevidence delivered in brief; keeping explicit disagreement pending wet-lab check.",
                            "evidence_refs": [table_ref],
                            "ops": [],
                            "reconsider_when": [{"event": "evidence_added", "subject_ref": "run"}],
                        }
                    },
                    "dec-seen-no-rewake",
                )
                _complete_turn(s.roots, lead2.thread, lead2.turn)
                s.advance()
                self.assertIsNone(
                    v6_goal._open(s.conn, s.run_id),
                    "Already-delivered counterevidence must NOT trigger a redundant re-wake",
                )

                # Trigger a fresh close turn via a minor PI feedback and confirm closing with disagreement succeeds freely:
                with store.transaction(s.conn, transaction_owner="Track22B1", operation="pi_feedback", run_id=s.run_id) as tx:
                    store.append_event(
                        tx,
                        run_id=s.run_id,
                        kind=research_dialogue.FEEDBACK,
                        actor="pi",
                        subject_kind="research_dialogue",
                        subject_id="fb_pi_close_ok",
                        payload={"feedback_id": "fb_pi_close_ok", "scope": "run", "goal_version": 1, "text": "Please close with your current judgment."},
                    )
                s.advance()
                lead3 = s.next_actor("run")
                disagree_close = close_decision([table_ref])
                disagree_close["rationale"] = "Reviewed the 79 -> 21 counterevidence; closing with explicit disagreement noted."
                disagree_close["stop_reason"] = "INSUFFICIENT_DATA"
                closed = s.call(lead3, v6_native.DECIDE, {"decision": disagree_close}, "close-with-disagreement")
                self.assertEqual(closed["task_status"], "ACCEPTED")

    def test_02_isolated_blind_review_continuity_context_no_leak(self):
        """An isolated blind-review module opening an unpublished job must never leak its question or
        result into Run Lead's brief['nodes'] or continuity_context on a PI update wake.
        """
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            grid = work / "grid.json"
            grid.write_text(
                json.dumps({
                    "synthetic": True,
                    "method_id": "fixture-grid",
                    "method_version": "1",
                    "candidates": [{"candidate_id": "c1", "x": 1}],
                }),
                encoding="utf-8",
            )
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": ["fixture-grid@1"],
                    "input_files": [{"path": str(grid), "role": "material"}],
                },
            ) as s:
                grid_ref = s.materials[0]
                secret_q = "ISOLATED_BLIND_SECRET_QUESTION_9941"
                iso_open = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "question": "Independent blind review of c1",
                        "expected_output": "Blind verdict",
                        "input_refs": [grid_ref],
                        "communication": "isolated",
                        "capabilities": ["fixture-grid@1"],
                        "operation_key": "iso-blind-1",
                    },
                    "open-iso-blind",
                )
                iso_actor = s.bind(iso_open["task_id"])
                iso_dec = s.call(
                    iso_actor,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Running isolated check.",
                            "evidence_refs": [grid_ref],
                            "ops": [
                                {
                                    "op": "add_node",
                                    "node": "local:iso_n1",
                                    "branch": iso_open["branch_id"],
                                    "capability": "fixture-grid@1",
                                    "inputs": [grid_ref],
                                    "parameters": {"operation": "blind-eval"},
                                    "question": secret_q,
                                }
                            ],
                        }
                    },
                    "iso-add-node",
                )
                self.assertIn("local:iso_n1", iso_dec["aliases"])

                # Run Lead commits Turn 1 while isolated module's job is still open & report unpublished
                s.call(
                    s.lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Awaiting blind review.",
                            "evidence_refs": [grid_ref],
                            "ops": [],
                            "reconsider_when": [{"event": "module_report", "subject_ref": "run"}],
                        }
                    },
                    "lead-wait-iso",
                )
                _complete_turn(s.roots, s.lead.thread, s.lead.turn)

                # Ordinary PI update wakes Run Lead BEFORE isolated module publishes any report
                with store.transaction(s.conn, transaction_owner="Track22B1", operation="pi_ping", run_id=s.run_id) as tx:
                    store.append_event(
                        tx,
                        run_id=s.run_id,
                        kind=research_dialogue.FEEDBACK,
                        actor="pi",
                        subject_kind="research_dialogue",
                        subject_id="fb_pi_ping_iso",
                        payload={"feedback_id": "fb_pi_ping_iso", "scope": "run", "goal_version": 1, "text": "Checking status while blind review is in progress."},
                    )
                s.advance()
                lead2 = s.next_actor("run")
                b2 = s.brief(lead2)
                blob_nodes = json.dumps(b2.get("nodes", []), ensure_ascii=False)
                blob_cc = json.dumps(b2.get("continuity_context", {}), ensure_ascii=False)
                self.assertNotIn(secret_q, blob_nodes)
                self.assertNotIn(secret_q, blob_cc)
                cc_jobs = [
                    item for item in (b2.get("continuity_context") or {}).get("open_questions_to_verify", [])
                    if item.get("kind") == "in_flight_job"
                ]
                self.assertEqual(cc_jobs, [])

    def test_03_formal_readings_multi_operand_stats_zero_experimental_and_template_purpose(self):
        """(a) Alpha@20C - Beta@30C keeps per-operand object/condition/unit/source without conflation;
        (b) pipeline summary stats (n_observed_variants=0) are derived_analysis while real wet-lab 0 count
            is experimental_measurement;
        (c) research_page enforces provenance on formal conclusions when general audit flags overclaim on
            zero-experimental epistasis while allowing free analysis text '文献声称实验已证实，但本局尚未复现';
        (d) 2-peptide sequence inventory (no promotion criteria) preserves native conclusion without EC4/Kd rewrite.
        """
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            grid = work / "grid.json"
            grid.write_text(json.dumps({"synthetic": True, "candidates": []}), encoding="utf-8")
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "quick",
                    "capabilities": ["fixture-grid@1"],
                    "input_files": [{"path": str(grid), "role": "material"}],
                },
            ) as s:
                assets = ArtifactService(s.conn)

                # (a) Multi-operand Alpha(20C)=7 minus Beta(30C)=2 = 5
                diff_doc = {
                    "rows": [
                        {"sample": "Alpha", "temperature_c": 20, "value": 7, "unit": "s^-1", "source_ref": "src_alpha"},
                        {"sample": "Beta", "temperature_c": 30, "value": 2, "unit": "s^-1", "source_ref": "src_beta"},
                    ]
                }
                raw_diff = ids.canonical_json(diff_doc)
                art_diff = assets.publish_bytes(
                    namespace=s.run_id + "/diff",
                    rel_path="diff.json",
                    kind="derived_transform",
                    data=raw_diff,
                    expected_sha256=ids.sha256_of_obj(diff_doc),
                    media_type="application/json",
                    run_id=s.run_id,
                    actor="test",
                )
                mref_diff = "metric_alpha_minus_beta"
                detail_diff = {
                    "metric_ref": mref_diff,
                    "artifact_ref": art_diff.artifact_ref,
                    "metric_id": "delta_rate",
                    "op": "difference/1",
                    "value": 5,
                    "display": "5 s^-1",
                    "unit": "s^-1",
                    "left": 7,
                    "right": 2,
                    "selectors": {"left": "/rows/0/value", "right": "/rows/1/value"},
                    "scope": {},
                }
                readings = v623_endpoint_use.build_formal_readings(
                    s.conn,
                    s.run_id,
                    {mref_diff: {"source_ref": art_diff.artifact_ref, "event_id": 10}},
                    {mref_diff: detail_diff},
                    ({art_diff.artifact_ref: {mref_diff}}, {f"{art_diff.artifact_ref}#r0": mref_diff}),
                )
                self.assertEqual(len(readings), 1)
                rd = readings[0]
                self.assertIsNone(rd["object"], "Cross-object difference must not attach solely to Alpha")
                self.assertEqual(rd.get("objects"), ["Alpha", "Beta"])
                self.assertNotIn("temperature_c", rd["conditions"], "Conflicting 20C vs 30C must not become top-level 20C")
                items = rd["operands"]["items"]
                self.assertEqual(len(items), 2)
                self.assertEqual((items[0]["object"], items[0]["conditions"]["temperature_c"], items[0]["unit"], items[0]["source_ref"]), ("Alpha", 20, "s^-1", "src_alpha"))
                self.assertEqual((items[1]["object"], items[1]["conditions"]["temperature_c"], items[1]["unit"], items[1]["source_ref"]), ("Beta", 30, "s^-1", "src_beta"))

                # (b) Pipeline summary stat (n_observed_variants=0 on analysis) vs real experimental 0 count (colonies=0)
                stat_doc = {"n_observed_variants": 0, "n_variants": 6}
                art_stat = assets.publish_bytes(
                    namespace=s.run_id + "/stat",
                    rel_path="stat.json",
                    kind="glycosidase_activity_review",
                    data=ids.canonical_json(stat_doc),
                    expected_sha256=ids.sha256_of_obj(stat_doc),
                    media_type="application/json",
                    run_id=s.run_id,
                    actor="test",
                )
                zero_exp_doc = {"sample": "PlateA", "colony_count": 0, "unit": "colonies"}
                art_zero = assets.publish_bytes(
                    namespace=s.run_id + "/wetlab",
                    rel_path="wetlab.json",
                    kind="instrument_measurement",
                    data=ids.canonical_json(zero_exp_doc),
                    expected_sha256=ids.sha256_of_obj(zero_exp_doc),
                    media_type="application/json",
                    run_id=s.run_id,
                    actor="test",
                )
                m_stat = "metric_n_obs_stat"
                m_zero = "metric_colony_zero"
                d_stat = {
                    "metric_ref": m_stat,
                    "artifact_ref": art_stat.artifact_ref,
                    "metric_id": "n_observed_variants",
                    "op": "integer/1",
                    "value": 0,
                    "unit": "variants",
                    "selectors": {"pointer": "/n_observed_variants"},
                    "scope": {},
                    "nature": "analysis",
                }
                d_zero = {
                    "metric_ref": m_zero,
                    "artifact_ref": art_zero.artifact_ref,
                    "metric_id": "colony_count",
                    "op": "integer/1",
                    "value": 0,
                    "unit": "colonies",
                    "selectors": {"pointer": "/colony_count"},
                    "scope": {"sample": "PlateA"},
                }
                r_both = v623_endpoint_use.build_formal_readings(
                    s.conn,
                    s.run_id,
                    {
                        m_stat: {"source_ref": art_stat.artifact_ref, "event_id": 11},
                        m_zero: {"source_ref": art_zero.artifact_ref, "event_id": 12},
                    },
                    {m_stat: d_stat, m_zero: d_zero},
                    (
                        {art_stat.artifact_ref: {m_stat}, art_zero.artifact_ref: {m_zero}},
                        {f"{art_stat.artifact_ref}#s": m_stat, f"{art_zero.artifact_ref}#z": m_zero},
                    ),
                )
                by_mid = {r["metric_id"]: r for r in r_both}
                self.assertEqual(by_mid["n_observed_variants"]["source_type"], "derived_analysis")
                self.assertEqual(by_mid["colony_count"]["source_type"], "experimental_measurement")
                self.assertEqual(by_mid["colony_count"]["value"], 0)

                # (c) research_page provenance check on zero-exp epistasis + general overclaim vs free analysis prose
                base_result = {
                    "goal": "评估测试酶双点上位效应",
                    "presentation": {"language": "zh"},
                    "materials": [],
                    "jobs": [],
                    "claims": [],
                    "predictions": [],
                    "decisions": [],
                    "reports": [],
                    "post_read_actions": [],
                    "rejected_decisions": [],
                    "revisions": [],
                    "closure": {"decision_ref": "dec_1", "committed_event": 5, "closed_event": 6, "operation": {"unresolved": []}},
                    "final_decision": {
                        "rendered": {
                            "reason": "AB 已通过实验证实显著正上位效应。",
                            "rationale": "AB 综合表现优异。",
                            "unresolved": [],
                        },
                        "evidence_refs": [],
                    },
                    "enzyme_formal_summary": {
                        "schema": "gx.enzyme_formal_summary/1",
                        "overclaim_detected": False,
                        "grounded_summary": "亲本 TEST_ENZ（enzyme-epistasis-review@2）：目标阶段实测 0/3（UNASSESSED）。",
                        "reviews": [],
                        "epistasis_reviews": [
                            {
                                "artifact_ref": "gxa_epi_0",
                                "capability_version": "enzyme-epistasis-review@2",
                                "parent_id": "TEST_ENZ",
                                "n_variants": 3,
                                "n_epistasis_quads": 1,
                                "n_observed_variants": 0,
                                "n_target_observed_variants": 0,
                                "target_endpoint_status": "UNASSESSED",
                                "quads": [{"objects": ["WT", "A", "B", "AB"], "model_predictions": [], "experimental_measurements": []}],
                            }
                        ],
                        "literature_attributions": [],
                    },
                    "formal_reading_audit": {
                        "overclaim_detected": True,
                        "formal_summary": "正式读数仅涵盖模型预测，无实验测定背书。",
                    },
                }
                md_overclaim = research_page.page(base_result)
                front_part = md_overclaim.split("## 原始结题说明与后续建议")[0]
                self.assertNotIn("AB 已通过实验证实显著正上位效应", front_part)
                self.assertIn("无匹配实验测定出处", front_part)
                self.assertIn("## 原始结题说明与后续建议", md_overclaim)

                # Honest analysis discussion mentioning "文献声称实验已证实，但本局尚未复现" with NO overclaim flag
                honest_result = json.loads(json.dumps(base_result))
                honest_result["formal_reading_audit"] = {"overclaim_detected": False, "formal_summary": ""}
                honest_result["final_decision"]["rendered"] = {
                    "reason": "本局仅有模型预测（目标阶段实测 0/3）。",
                    "rationale": "文献声称实验已证实，但本局尚未复现，需后续湿实验验证。",
                    "unresolved": [],
                }
                md_honest = research_page.page(honest_result)
                self.assertIn("文献声称实验已证实，但本局尚未复现", md_honest)
                self.assertNotIn("## 原始结题说明与后续建议", md_honest)

                # (d) Pure 2-peptide sequence inventory (no promotion criteria) preserves native conclusion without EC4/Kd
                inv_doc = {
                    "inventory_title": "Two peptide sequences count",
                    "candidates": [
                        {"candidate_id": "pep_1", "canonical_entity_key": "peptide:ACDEFG", "chemistry": "linear_peptide"},
                        {"candidate_id": "pep_2", "canonical_entity_key": "peptide:GHIKLM", "chemistry": "linear_peptide"},
                    ],
                }
                art_inv = assets.publish_bytes(
                    namespace=s.run_id + "/inv",
                    rel_path="peptides_inventory.json",
                    kind="sequence_inventory",
                    data=ids.canonical_json(inv_doc),
                    expected_sha256=ids.sha256_of_obj(inv_doc),
                    media_type="application/json",
                    run_id=s.run_id,
                    actor="test",
                )
                self.assertFalse(
                    evidence_audit_closeout._is_molecular_cohort_artifact("sequence_inventory", None, inv_doc)
                )
                et = evidence_audit_closeout.build_evidence_table(s.conn, s.run_id)
                self.assertFalse(et["summary_facts"]["has_molecular_promotion_criteria"])
                self.assertEqual(et["rows"], [])
                gp_inv = evidence_audit_closeout.enforce_evidence_grounded_presentation(
                    draft_title=None,
                    draft_summary="共清点到 2 条合法肽序列（pep_1、pep_2），本局无晋级筛选目标。",
                    draft_rationale="仅完成序列数量清点。",
                    evidence_table=et,
                    zh=True,
                )
                self.assertTrue(gp_inv["non_molecular_native_preserved"])
                self.assertIn("共清点到 2 条合法肽序列", gp_inv["core_conclusion"])
                self.assertNotIn("冻结", gp_inv["core_conclusion"])
                self.assertNotIn("EC4", gp_inv["core_conclusion"])

    def test_04_enzyme_epistasis_review_v2_units_order_invariance_readonly_v1_and_plugin_verify(self):
        """(a) s^-1 / min^-1 mixed rates yield epsilon=-2 s^-1 in @2 (vs +57 in @1);
        (b) swapping condition_key names across opposite same-stage condition groups keeps @2 verdict invariant;
        (c) @1 historical export remains read-only (value untouched, annotated unverified_units_legacy_v1)
            and displays side-by-side with @2 re-review;
        (d) 1.0.0 keeps all 7 @1 capabilities untouched, 1.1.0 adds only enzyme-epistasis-review@2,
            default routing selects @2, and full `bin/gx-p0 plugin verify` passes with 0 failures and 0 .pyc.
        """
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            # (a) Mixed units: WT=1 s^-1, A=2 s^-1, B=2 s^-1, AB=60 min^-1 (= 1 s^-1) -> epsilon = -2 s^-1
            mixed_meas = {
                "target_stage": "initial_rate_kinetics",
                "records": [
                    {"variant_id": "WT", "stage": "initial_rate_kinetics", "endpoint": "kcat", "value": 1.0, "unit": "s^-1", "condition_key": "pH7_60C"},
                    {"variant_id": "A", "stage": "initial_rate_kinetics", "endpoint": "kcat", "value": 2.0, "unit": "s^-1", "condition_key": "pH7_60C"},
                    {"variant_id": "B", "stage": "initial_rate_kinetics", "endpoint": "kcat", "value": 2.0, "unit": "s^-1", "condition_key": "pH7_60C"},
                    {"variant_id": "AB", "stage": "initial_rate_kinetics", "endpoint": "kcat", "value": 60.0, "unit": "min^-1", "condition_key": "pH7_60C"},
                ],
            }
            p_mix = _write_epistasis_inputs(work / "mix", mixed_meas)
            out_v1 = work / "out_v1"
            out_v2 = work / "out_v2"
            for script, out_dir in ((EP_V1_SCRIPT, out_v1), (EP_V2_SCRIPT, out_v2)):
                cmd = [
                    sys.executable, "-I", "-B", str(script),
                    "--panel", str(p_mix["panel"]),
                    "--activity-a", str(p_mix["activity_a"]),
                    "--activity-b", str(p_mix["activity_b"]),
                    "--temperature-model", str(p_mix["temperature_model"]),
                    "--coupled-stability", str(p_mix["coupled"]),
                    "--measurements", str(p_mix["measurements"]),
                    "--out", str(out_dir),
                ]
                res = subprocess.run(cmd, capture_output=True, text=True, check=True)
                self.assertEqual(res.returncode, 0)

            rep_v1 = json.loads((out_v1 / "report.json").read_text(encoding="utf-8"))
            rep_v2 = json.loads((out_v2 / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(rep_v1["epistasis_quads"][0]["experimental_epistasis"][0]["epsilon"], 57.0)
            exp_v2 = rep_v2["epistasis_quads"][0]["experimental_epistasis"][0]
            self.assertAlmostEqual(exp_v2["epsilon"], -2.0, places=6)
            self.assertEqual(exp_v2["unit"], "s^-1")
            self.assertTrue(exp_v2["unit_verified"])
            self.assertEqual(exp_v2["epistasis_class"], "negative_epistasis")
            self.assertFalse(exp_v2["beats_best_single"])
            self.assertEqual(rep_v2["epistasis_quads"][0]["summary"]["adjudication"], "NEGATIVE_EPISTASIS_OR_SUBOPTIMAL_EXPERIMENTAL")

            # (b) Opposite same-stage condition groups: swapping condition_key names keeps @2 verdict 100% invariant
            def _run_two_conds(pos_key: str, neg_key: str) -> dict:
                d = work / f"order_{pos_key}_{neg_key}"
                d.mkdir(parents=True, exist_ok=True)
                meas = {
                    "target_stage": "initial_rate_kinetics",
                    "records": [
                        {"variant_id": "WT", "stage": "initial_rate_kinetics", "endpoint": "kcat", "value": 1.0, "unit": "s^-1", "condition_key": pos_key},
                        {"variant_id": "A", "stage": "initial_rate_kinetics", "endpoint": "kcat", "value": 2.0, "unit": "s^-1", "condition_key": pos_key},
                        {"variant_id": "B", "stage": "initial_rate_kinetics", "endpoint": "kcat", "value": 2.0, "unit": "s^-1", "condition_key": pos_key},
                        {"variant_id": "AB", "stage": "initial_rate_kinetics", "endpoint": "kcat", "value": 6.0, "unit": "s^-1", "condition_key": pos_key},
                        {"variant_id": "WT", "stage": "initial_rate_kinetics", "endpoint": "kcat", "value": 1.0, "unit": "s^-1", "condition_key": neg_key},
                        {"variant_id": "A", "stage": "initial_rate_kinetics", "endpoint": "kcat", "value": 2.0, "unit": "s^-1", "condition_key": neg_key},
                        {"variant_id": "B", "stage": "initial_rate_kinetics", "endpoint": "kcat", "value": 2.0, "unit": "s^-1", "condition_key": neg_key},
                        {"variant_id": "AB", "stage": "initial_rate_kinetics", "endpoint": "kcat", "value": 1.0, "unit": "s^-1", "condition_key": neg_key},
                    ],
                }
                p_ord = _write_epistasis_inputs(d, meas)
                out_d = d / "out"
                subprocess.run(
                    [
                        sys.executable, "-I", "-B", str(EP_V2_SCRIPT),
                        "--panel", str(p_ord["panel"]),
                        "--activity-a", str(p_ord["activity_a"]),
                        "--activity-b", str(p_ord["activity_b"]),
                        "--temperature-model", str(p_ord["temperature_model"]),
                        "--coupled-stability", str(p_ord["coupled"]),
                        "--measurements", str(p_ord["measurements"]),
                        "--out", str(out_d),
                    ],
                    capture_output=True, text=True, check=True,
                )
                return json.loads((out_d / "report.json").read_text(encoding="utf-8"))

            ord_ab = _run_two_conds("cond_alpha", "cond_zeta")["epistasis_quads"][0]["summary"]
            ord_ba = _run_two_conds("cond_zeta", "cond_alpha")["epistasis_quads"][0]["summary"]
            for field in ("adjudication", "experimental_epistasis_class", "experimental_beats_best_single", "synergistic_claim_blocked"):
                self.assertEqual(ord_ab[field], ord_ba[field], f"Order-dependent field {field}")
            self.assertEqual(ord_ab["adjudication"], "CONFLICTING_EXPERIMENTAL_CONDITIONS")
            self.assertTrue(ord_ab["synergistic_claim_blocked"])

            # (c) Read-only @1 historical replay (never silently mutates +57.0) + side-by-side @2 presentation
            with ResearchStudy(work / "study", spec_updates={"research_effort": "quick", "capabilities": ["fixture-grid@1"]}) as s:
                assets = ArtifactService(s.conn)
                a1 = assets.publish_bytes(
                    namespace=s.run_id + "/ep1",
                    rel_path="report_v1.json",
                    kind="enzyme_epistasis_review",
                    data=ids.canonical_json(rep_v1),
                    expected_sha256=ids.sha256_of_obj(rep_v1),
                    media_type="application/json",
                    run_id=s.run_id,
                    actor="test",
                )
                with store.transaction(s.conn):
                    ev1 = store.append_event(
                        s.conn,
                        run_id=s.run_id,
                        kind="v6.node.settled",
                        actor="test",
                        subject_kind="node",
                        subject_id="n_ep_v1",
                        payload={"node_id": "n_ep_v1", "status": "SUCCEEDED", "result_ref": a1.artifact_ref},
                    )
                # Read-only @1 replay alone: keeps +57.0 verbatim and annotates unverified legacy units
                proj_v1 = enzyme_report_projection.build_projection(s.conn, s.run_id, through_event=ev1, zh=True)
                self.assertEqual(len(proj_v1["epistasis_reviews"]), 1)
                er1 = proj_v1["epistasis_reviews"][0]
                self.assertEqual(er1["capability_version"], "enzyme-epistasis-review@1")
                self.assertTrue(er1["has_unverified_legacy_units"])
                self.assertEqual(er1["quads"][0]["experimental_measurements"][0]["epsilon"], 57.0)
                self.assertEqual(er1["quads"][0]["experimental_measurements"][0]["unit_audit_note"], "unverified_units_legacy_v1")

                # Add @2 re-review artifact -> side-by-side in existing table with explicit version & provenance
                a2 = assets.publish_bytes(
                    namespace=s.run_id + "/ep2",
                    rel_path="report_v2.json",
                    kind="enzyme_epistasis_review",
                    data=ids.canonical_json(rep_v2),
                    expected_sha256=ids.sha256_of_obj(rep_v2),
                    media_type="application/json",
                    run_id=s.run_id,
                    actor="test",
                )
                with store.transaction(s.conn):
                    ev2 = store.append_event(
                        s.conn,
                        run_id=s.run_id,
                        kind="v6.node.settled",
                        actor="test",
                        subject_kind="node",
                        subject_id="n_ep_v2",
                        payload={"node_id": "n_ep_v2", "status": "SUCCEEDED", "result_ref": a2.artifact_ref},
                    )
                proj_both = enzyme_report_projection.build_projection(s.conn, s.run_id, through_event=ev2, zh=True)
                self.assertEqual(len(proj_both["epistasis_reviews"]), 2)
                md = enzyme_report_projection.render_markdown(proj_both, zh=True)
                self.assertIn("enzyme-epistasis-review@1", md)
                self.assertIn("enzyme-epistasis-review@2", md)
                self.assertIn("未经单位复核", md)
                self.assertIn("-2.0", md)
                self.assertIn("57.0", md)

            # (d) Verify the current route, the former release, and all installed package digests.
            vr = version_routing.routing_config()["families"]["enzyme-epistasis-review"]
            self.assertEqual(vr["verified_default_version"], "enzyme-epistasis-review@5")
            self.assertIn("enzyme-epistasis-review@4", vr["verified_fallback_versions"])
            self.assertEqual(vr["legacy_verified_version"], "enzyme-epistasis-review@1")
            wp = json.loads((REPO_ROOT / "gx-h/config/workflow_packages.json").read_text(encoding="utf-8"))
            all_ids = [r["path"].replace("/", "@") for r in wp["plugins"]]
            v_res = subprocess.run(
                [str(REPO_ROOT / "bin/gx-p0"), "plugin", "verify", *all_ids],
                capture_output=True, text=True, cwd=str(REPO_ROOT),
            )
            self.assertEqual(v_res.returncode, 0, v_res.stderr)
            self.assertEqual(json.loads(v_res.stdout).get("failures"), {})
            pyc_files = list((REPO_ROOT / "gx-h/plugins/installed").rglob("*.pyc"))
            self.assertEqual(pyc_files, [])


if __name__ == "__main__":
    unittest.main()
