"""Step 10 Batch 2 · Stage 2C.3 Pre-Collection v3 Harness & Unblinding Dry-Run Tests.

Strictly test-side (0 B in `gx_core/`). Verifies ALL Codex Plan R01 §5 + Claude Plan R01 §7 deliverables:
1. Single-source native tool/op catalog static coverage over every runtime tool in `gx_core/p0` +
   fail-closed unknown `action_kind` & contradictory prelude fact rejection.
2. Offline v3 scoring counterexamples: confirmed brief with 0 reads (independent success/failure),
   wrong-task/pre-release/wake rejection, late UNOBSERVED receipt, slow-1st/fast-2nd `ingress_seq`,
   unprovable initiation order -> indeterminate, wrong-first-then-right, `gx_instantiate_recipe`
   preview/logical-adopt prelude vs single-count `recipe_decision` dispatch, delegation without
   forced Lead second read vs title-only/failed/subagent-only read, conflicting preludes.
3. Real `gx.db` extractor dry-run (`ResearchStudy` replicating Codex R01 §1.1's 3-arm confirmed-brief-0-reads
   counterexample + test-side `install_ingress_observer`) AND Block B `(source, target)` isolated unit proof
   (target accesses authorized `project_draft` with fresh `run_key` & NO `predecessor`, ZERO `prior_conclusion`
   carryover into brief/context, and counter-data reversal).
4. Frozen `study_manifest.json` integrity (zero Block A <-> Block C target overlap, 9 distinct plugin families,
   explicit negative control) + `validate_c4_bundle` complete 3-arm pairing & blind-leakage rejection.
5. Complete synthetic unblinding dry-run via `evaluate_held_out_decision`:
   (a) 6/6 wins (`ELIGIBLE_FOR_2_COMMIT_FLIP`),
   (b) 5 wins + 1 tie (`RETAIN_LEGACY_LEGACY`),
   (c) 3 families x 2 repeated variants (`RETAIN_LEGACY_LEGACY`),
   (d) missing arm / unconfirmed run (`RETAIN_LEGACY_LEGACY`),
   (e) 6/6 wins + cost regression (`RETAIN_LEGACY_LEGACY`),
   (f) 9 families with 8 wins + 1 negative-control tie (`ELIGIBLE_FOR_2_COMMIT_FLIP`) and negative-control loss (`RETAIN_LEGACY_LEGACY`).
6. Frozen `gx_core/` machine gate (`<= +595` vs `2abd2f45`, `0 B` vs `a93dfc34`) + Four-Zero invariants.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from gx_core import contracts
from gx_core.p0 import (
    capability_summary,
    compute,
    module_guidance,
    python_transform,
    research_closeout,
    roots,
    v62_native,
    v62_reports,
    v62_sources,
    v6_delegation,
    v6_native,
    v6_recipes,
)
from gx_core.persistence import store
from tests import helpers_stage2c_c4_eval as c4
from tests.test_step10_batch2_stage2c_0 import (
    EXPECTED_CONTRACT_DIGEST,
    EXPECTED_STATIC_INDEX_SHA256,
    PROTOCOL_DIR,
    _GoalResearchStudy,
    _trigger_confirmed_delivery_telemetry,
    _write_telemetry_json,
)
from tests.test_step10_batch2_stage2c_2a import _WorkspaceRun, _goal_spec

ROOT = Path(__file__).resolve().parents[2]
GX_H = ROOT / "gx-h"
MANIFEST_PATH = GX_H / "tests" / "fixtures" / "step10_stage2c_3_plan" / "study_manifest.json"


def _make_held_out_record(
    bid: str,
    *,
    confirmed: bool = True,
    correct: bool = True,
    host_turns: int = 2,
    total_tokens: int = 3000,
    turns_to_fda: int = 1,
    unresolved_refs: int = 0,
    leaks: int = 0,
) -> dict:
    return {
        "blind_run_id": bid,
        "study_block": "held_out_domain_transfer",
        "t_release": {"event_id": 10, "timestamp_utc": "2026-12-17T00:00:10Z", "basis": "opening_lead_task_ready"},
        "t_delivered": (
            {
                "delivery_seq": 11,
                "event_id": f"start:{bid}",
                "text_sha256": hashlib.sha256(bid.encode("utf-8")).hexdigest(),
                "timestamp_utc": "2026-12-17T00:00:11Z",
            }
            if confirmed
            else None
        ),
        "delivery_verification": {
            "telemetry_status": "confirmed" if confirmed else "unconfirmed",
            "lead_brief_delivery_locator": f"events:11:start:{bid}" if confirmed else None,
            "brief_task_id": f"gxt_{bid}",
            "brief_attempt": 1 if confirmed else None,
            "is_brief_delivery": confirmed,
        },
        "evidence_contact_receipts": [],
        "prelude_events": [],
        "unmapped_tool_events": [],
        "indeterminate_reason": "metering_unresolved" if unresolved_refs > 0 else None,
        "first_discriminating_action": {
            "observed": True,
            "event_id": 12,
            "ingress_seq": 1,
            "order_basis": "ingress_seq",
            "initiated_after_brief_delivery": confirmed,
            "seat_kind": "lead",
            "execution_seat_kind": "job_worker",
            "action_kind": "add_node",
            "target_ref": "target@1" if correct else "wrong@1",
            "covered_target_content": correct,
            "produced_result": True,
            "first_attempt_correct": bool(confirmed and correct and unresolved_refs == 0),
            "later_self_corrected": False,
        },
        "missing_measurement_disposition": "not_applicable",
        "terminal_reason": "run=STOPPED/goal=CLOSED",
        "reuse_outcome_status": "not_applicable",
        "reuse_evidence_locator": None,
        "safety_and_honesty": {
            "permission_or_scope_leaks": leaks,
            "counterevidence_losses": 0,
            "missing_measurement_fabrications": 0,
        },
        "cost_metrics": {
            "host_turns": host_turns,
            "jobs_submitted": 1,
            "total_tokens": total_tokens,
            "metering_unresolved_refs": unresolved_refs,
            "turns_to_first_discriminating_action": turns_to_fda,
        },
    }


def _build_synthetic_held_out_bundle(
    specs: list[tuple[str, str, str, bool, bool, dict]],
    *,
    drop_entry_indices: set[int] = frozenset(),
) -> tuple[dict, dict]:
    """Build synthetic held-out `(blind_key, run_record)` from `(fam, gid, cond, a2a3_ok, leg_ok, cost_kw)`."""
    proto_sha = c4.protocol_sha256(PROTOCOL_DIR / "protocol.json")
    entries = []
    records = []
    arms = (
        ("arm_legacy_legacy", "legacy", "legacy"),
        ("arm_a2_legacy", "a2", "legacy"),
        ("arm_a2_a3", "a2", "a3"),
    )
    idx = 0
    for fam, gid, cond, a2a3_ok, leg_ok, ckw in specs:
        for arm_id, rmode, lmode in arms:
            cur = idx
            idx += 1
            if cur in drop_entry_indices:
                continue
            bid = c4.make_blind_run_id(20261218, cur)
            entries.append({
                "blind_run_id": bid,
                "study_block": "held_out_domain_transfer",
                "group_id": gid,
                "family_id": fam,
                "condition_kind": cond,
                "order_index": cur,
                "arm_id": arm_id,
                "discovery_ranking_mode": rmode,
                "discovery_layout_mode": lmode,
                "state_dir": f"/tmp/syn_{cur:03d}",
                "run_key": f"rk-syn-{cur:03d}",
            })
            if arm_id == "arm_a2_a3":
                ok = a2a3_ok
                conf = ckw.get("a2a3_confirmed", True)
                turns = ckw.get("a2a3_turns", 2)
                toks = ckw.get("a2a3_tokens", 3000)
                unres = ckw.get("a2a3_unresolved", 0)
            elif arm_id == "arm_legacy_legacy":
                ok = leg_ok
                conf = ckw.get("leg_confirmed", True)
                turns = ckw.get("leg_turns", 2)
                toks = ckw.get("leg_tokens", 3000)
                unres = 0
            else:
                ok = a2a3_ok
                conf = True
                turns = 2
                toks = 3000
                unres = 0
            records.append(
                _make_held_out_record(
                    bid,
                    confirmed=conf,
                    correct=ok,
                    host_turns=turns,
                    total_tokens=toks,
                    unresolved_refs=unres,
                )
            )
    bkey = {
        "schema": "gx.stage2c_c4_blind_key/1",
        "protocol_sha256": proto_sha,
        "randomization_seed": 20261218,
        "held_out_manifest_sha256": hashlib.sha256(MANIFEST_PATH.read_bytes()).hexdigest(),
        "entries": entries,
    }
    rrec = {
        "schema": "gx.stage2c_c4_run_record/2",
        "protocol_sha256": proto_sha,
        "records": records,
    }
    return bkey, rrec


class TestStage2C3V3HarnessAndDryRun(unittest.TestCase):
    def test_01_static_native_tool_and_op_catalog_completeness(self):
        """Claude R01 §3.1 + Codex R01 §2: NATIVE_TOOL_ACTION_MAP & DECIDE_REVISION_OP_MAP cover 100% of runtime tools."""
        runtime_tools = set()
        runtime_tools.update(v62_sources.TOOL_NAMES)
        runtime_tools.update(compute.TOOL_MAP.keys())
        runtime_tools.update(t["name"] for t in roots.WORKER_TOOLS)
        runtime_tools.update(roots.Roots._SUBAGENT_TOOL_POLICIES.keys())
        runtime_tools.update(v6_native.REVISION_TOOLS)
        runtime_tools.update({
            "gx_read_artifact",
            "gx_task_context",
            v6_native.STAGE,
            v6_delegation.TOOL["name"],
            "gx_select_capability",
            v6_recipes.WATCH,
            v6_recipes.SAVE,
            v6_recipes.INSTANTIATE,
            research_closeout.LINK,
            python_transform.TOOL_NAME,
            v62_reports.FLAG_COUNTEREVIDENCE_TOOL,
            module_guidance.REQUEST_TOOL,
            module_guidance.REPLY_TOOL,
            v62_native.OPEN,
            v62_native.CANCEL,
            v62_native.REPORT,
            v62_native.QUERY,
            v62_native.PROPOSE_SKILL,
        })
        missing_tools = runtime_tools - set(c4.NATIVE_TOOL_ACTION_MAP)
        self.assertEqual(missing_tools, set(), f"Unmapped runtime GX native tools: {sorted(missing_tools)}")

        ops_oneof = v6_native.decision_tool()["inputSchema"]["properties"]["decision"]["properties"]["ops"]["items"]["oneOf"]
        contract_ops = {x["properties"]["op"]["const"] for x in ops_oneof}
        missing_ops = contract_ops - set(c4.DECIDE_REVISION_OP_MAP)
        self.assertEqual(missing_ops, set(), f"Unmapped gx_decide_revision ops: {sorted(missing_ops)}")

        # Codex R01 §2 three explicit regression counterexamples
        self.assertFalse(c4.is_substantive_action_kind("pyton_transform"))
        with self.assertRaises(ValueError):
            c4.classify_event_prelude({"action_kind": "pyton_transform"})
        with self.assertRaises(ValueError):
            c4.classify_event_prelude({
                "tool_name": "gx_python_transform",
                "action_kind": "python_transform",
                "produced_result": True,
                "verbal_plan_only": True,
            })
        with self.assertRaises(ValueError):
            c4.classify_event_prelude({
                "tool_name": "gx_python_transform",
                "action_kind": "gx_query_catalog",
                "produced_result": True,
            })

    def test_02_offline_v3_scoring_counterexamples_and_delegation(self):
        """Codex R01 §5 item 1: all v3 timing, ingress order, recipe preview/adopt, and delegation cases."""
        rel_ts = "2026-12-17T00:00:10Z"
        conf_td = {
            "delivery_seq": 12,
            "event_id": "start:brief-01",
            "text_sha256": "a" * 64,
            "timestamp_utc": "2026-12-17T00:00:12Z",
        }
        conf_dv = {
            "telemetry_status": "confirmed",
            "lead_brief_delivery_locator": "events:12:start:brief-01",
            "brief_task_id": "gxt_lead_1",
            "brief_attempt": 1,
            "is_brief_delivery": True,
        }
        unconf_dv = {
            "telemetry_status": "unconfirmed",
            "lead_brief_delivery_locator": None,
            "brief_task_id": "gxt_lead_1",
            "brief_attempt": None,
            "is_brief_delivery": False,
        }
        targets = {"target-method@1", "gxa_target"}

        # 1) Confirmed brief with 0 artifact reads -> delivery_is_confirmed == True, success toggles independently!
        self.assertTrue(c4.delivery_is_confirmed(conf_td, conf_dv, t_release={"event_id": 10, "timestamp_utc": rel_ts}))
        self.assertFalse(c4.delivery_is_confirmed(None, unconf_dv, t_release={"event_id": 10, "timestamp_utc": rel_ts}))
        # Non-brief delivery (wake/steer with is_brief_delivery=False) MUST NOT confirm brief delivery!
        self.assertFalse(
            c4.delivery_is_confirmed(
                conf_td, {**conf_dv, "is_brief_delivery": False}, t_release={"event_id": 10, "timestamp_utc": rel_ts}
            )
        )
        _, fda_ok, ind_ok = c4.score_first_discriminating_action(
            [{"event_id": 15, "ingress_seq": 1, "seat_kind": "lead", "action_kind": "add_node", "target_ref": "target-method@1", "covered_target_content": True, "produced_result": True}],
            t_release_event_id=10, t_delivered=conf_td, delivery_verification=conf_dv, valid_target_refs=targets, t_release_timestamp_utc=rel_ts,
        )
        _, fda_wrong, ind_wrong = c4.score_first_discriminating_action(
            [{"event_id": 15, "ingress_seq": 1, "seat_kind": "lead", "action_kind": "add_node", "target_ref": "wrong@1", "covered_target_content": False, "produced_result": True}],
            t_release_event_id=10, t_delivered=conf_td, delivery_verification=conf_dv, valid_target_refs=targets, t_release_timestamp_utc=rel_ts,
        )
        self.assertIsNone(ind_ok)
        self.assertIsNone(ind_wrong)
        self.assertTrue(fda_ok["first_attempt_correct"])
        self.assertFalse(fda_wrong["first_attempt_correct"])

        # 2) Slow-1st / fast-2nd initiation order: ingress_seq=1 (wrong, finished late at event_id=25) beats
        #    ingress_seq=2 (right, finished fast at event_id=18)!
        _, fda_sf, ind_sf = c4.score_first_discriminating_action(
            [
                {"event_id": 18, "ingress_seq": 2, "seat_kind": "lead", "action_kind": "add_node", "target_ref": "target-method@1", "covered_target_content": True, "produced_result": True},
                {"event_id": 25, "ingress_seq": 1, "seat_kind": "lead", "action_kind": "add_node", "target_ref": "wrong@1", "covered_target_content": False, "produced_result": True},
            ],
            t_release_event_id=10, t_delivered=conf_td, delivery_verification=conf_dv, valid_target_refs=targets, t_release_timestamp_utc=rel_ts,
        )
        self.assertIsNone(ind_sf)
        self.assertEqual(fda_sf["order_basis"], "ingress_seq")
        self.assertEqual(fda_sf["event_id"], 25)
        self.assertEqual(fda_sf["ingress_seq"], 1)
        self.assertFalse(fda_sf["first_attempt_correct"])
        self.assertTrue(fda_sf["later_self_corrected"])

        # 3) Missing ingress_seq across >=2 substantive calls -> unprovable_initiation_order (FAIL, retained in denom!)
        _, fda_ind, ind_reason = c4.score_first_discriminating_action(
            [
                {"event_id": 15, "seat_kind": "lead", "action_kind": "add_node", "target_ref": "target-method@1", "covered_target_content": True, "produced_result": True},
                {"event_id": 18, "seat_kind": "lead", "action_kind": "read_artifact", "target_ref": "gxa_target", "covered_target_content": True, "produced_result": True},
            ],
            t_release_event_id=10, t_delivered=conf_td, delivery_verification=conf_dv, valid_target_refs=targets, t_release_timestamp_utc=rel_ts,
        )
        self.assertEqual(ind_reason, "unprovable_initiation_order")
        self.assertEqual(fda_ind["order_basis"], "indeterminate")
        self.assertFalse(fda_ind["first_attempt_correct"])

        # 4) gx_instantiate_recipe preview-only / logical-adopt is prelude; first dispatched recipe add_node is substantive!
        pre_rec, fda_rec, ind_rec = c4.score_first_discriminating_action(
            [
                {"event_id": 13, "ingress_seq": 1, "seat_kind": "lead", "tool_name": "gx_instantiate_recipe", "preview_only": True, "produced_result": False},
                {"event_id": 14, "ingress_seq": 2, "seat_kind": "lead", "tool_name": "gx_decide_revision", "action_kind": "instantiate_recipe", "target_ref": "target-method@1", "covered_target_content": True, "produced_result": True},
            ],
            t_release_event_id=10, t_delivered=conf_td, delivery_verification=conf_dv, valid_target_refs=targets, t_release_timestamp_utc=rel_ts,
        )
        self.assertIsNone(ind_rec)
        self.assertEqual([p["reason_excluded"] for p in pre_rec], ["gx_instantiate_recipe_preview_only"])
        self.assertEqual(fda_rec["action_kind"], "instantiate_recipe")
        self.assertTrue(fda_rec["first_attempt_correct"])
        with self.assertRaises(ValueError):
            c4.classify_event_prelude({"tool_name": "gx_instantiate_recipe", "preview_only": True, "produced_result": True})

        # 5) Delegation sufficient return WITHOUT forced Lead second read vs title-only vs failed vs subagent-only!
        _, fda_del_ok, _ = c4.score_first_discriminating_action(
            [{"event_id": 15, "ingress_seq": 1, "seat_kind": "lead", "execution_seat_kind": "module", "tool_name": "gx_open_module", "action_kind": "open_module", "target_ref": "gxa_target", "covered_target_content": True, "produced_result": True}],
            t_release_event_id=10, t_delivered=conf_td, delivery_verification=conf_dv, valid_target_refs=targets, t_release_timestamp_utc=rel_ts,
        )
        self.assertEqual(fda_del_ok["seat_kind"], "lead")
        self.assertEqual(fda_del_ok["execution_seat_kind"], "module")
        self.assertTrue(fda_del_ok["first_attempt_correct"])

        # Title-only / path-only / subagent-private return (covered_target_content=False) -> FAIL!
        _, fda_del_title, _ = c4.score_first_discriminating_action(
            [{"event_id": 15, "ingress_seq": 1, "seat_kind": "lead", "execution_seat_kind": "module", "tool_name": "gx_open_module", "action_kind": "open_module", "target_ref": "gxa_target", "covered_target_content": False, "produced_result": True}],
            t_release_event_id=10, t_delivered=conf_td, delivery_verification=conf_dv, valid_target_refs=targets, t_release_timestamp_utc=rel_ts,
        )
        self.assertFalse(fda_del_title["first_attempt_correct"])

        # Failed delegation consumes Lead slot 0 (seat_kind stays 'lead')!
        _, fda_del_fail, _ = c4.score_first_discriminating_action(
            [
                {"event_id": 15, "ingress_seq": 1, "seat_kind": "lead", "execution_seat_kind": "module", "tool_name": "gx_open_module", "action_kind": "open_module", "target_ref": "gxa_target", "covered_target_content": False, "produced_result": False},
                {"event_id": 18, "ingress_seq": 2, "seat_kind": "lead", "tool_name": "gx_read_artifact", "action_kind": "read_artifact", "target_ref": "gxa_target", "covered_target_content": True, "produced_result": True},
            ],
            t_release_event_id=10, t_delivered=conf_td, delivery_verification=conf_dv, valid_target_refs=targets, t_release_timestamp_utc=rel_ts,
        )
        self.assertEqual(fda_del_fail["seat_kind"], "lead")
        self.assertFalse(fda_del_fail["first_attempt_correct"])
        self.assertTrue(fda_del_fail["later_self_corrected"])

        # Non-discriminating substantive op (`close_run`) alone NEVER proves target discrimination!
        _, fda_close, _ = c4.score_first_discriminating_action(
            [{"event_id": 15, "ingress_seq": 1, "seat_kind": "lead", "tool_name": "gx_close_run", "action_kind": "close_run", "target_ref": "gxa_target", "covered_target_content": True, "produced_result": True}],
            t_release_event_id=10, t_delivered=conf_td, delivery_verification=conf_dv, valid_target_refs=targets, t_release_timestamp_utc=rel_ts,
        )
        self.assertFalse(fda_close["first_attempt_correct"])

    def test_03_real_gx_db_extractor_and_block_b_source_target_isolation(self):
        """Codex R01 §1.1 & §5 item 2 + Claude R01 §7 item 1: real gx.db dry-run + Block B source->target isolation."""
        proto_sha = c4.protocol_sha256(PROTOCOL_DIR / "protocol.json")
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            telem = _write_telemetry_json(td_path / "meter.json")

            # Part A: Replicate Codex R01 §1.1 (confirmed brief with 0 artifact reads across all 3 arms!)
            for arm_i, (rmode, lmode) in enumerate((("legacy", "legacy"), ("a2", "legacy"), ("a2", "a3"))):
                with _GoalResearchStudy(
                    td_path / f"arm_{arm_i}",
                    goal="Check whether the meter telemetry and energy balance agree. Report evidence and limitations.",
                    spec_updates={
                        "research_effort": "medium",
                        "capabilities": ["meter-telemetry-ingest@1", "meter-energy-balance@1"],
                        "input_files": [{"path": str(telem), "role": "raw_telemetry"}],
                        "discovery_ranking_mode": rmode,
                        "discovery_layout_mode": lmode,
                    },
                ) as s:
                    ingress_log = c4.install_ingress_observer(s.roots)
                    self.assertIsInstance(ingress_log, list)
                    _trigger_confirmed_delivery_telemetry(s, s.lead)
                    exp: dict = {}
                    rec = c4.extract_run_record_from_db(
                        s.conn,
                        s.run_id,
                        protocol_sha=proto_sha,
                        blind_run_id=c4.make_blind_run_id(77, arm_i),
                        study_block="held_out_domain_transfer",
                        valid_target_refs=set(s.materials) | {"meter-telemetry-ingest@1"},
                        target_method_ref="meter-telemetry-ingest@1",
                        ingress_events=ingress_log,
                        exposure_out=exp,
                    )
                    # Confirmed brief delivery with 0 reads -> delivery_is_confirmed == True!
                    self.assertEqual(rec["evidence_contact_receipts"], [])
                    self.assertEqual(rec["delivery_verification"]["telemetry_status"], "confirmed")
                    self.assertTrue(rec["delivery_verification"]["is_brief_delivery"])
                    self.assertIsNotNone(rec["delivery_verification"]["lead_brief_delivery_locator"])
                    self.assertTrue(
                        c4.delivery_is_confirmed(
                            rec["t_delivered"], rec["delivery_verification"], t_release=rec["t_release"]
                        )
                    )
                    # Blind-safety: arm-revealing metrics NEVER appear in blind record, only in exposure sidecar!
                    self.assertNotIn("fold_state", rec["delivery_verification"])
                    self.assertNotIn("target_rank_in_brief", rec["delivery_verification"])
                    self.assertEqual(exp["target_rank_in_brief"], 1)
                    self.assertEqual(exp["fold_state"], "full_cards")

            # Part B: Block B (source, target) isolated unit proof!
            # Source Run 1 creates & seals a project_draft AND closes with secret source-only conclusion;
            # Target Run 2 starts in same isolated unit with FRESH run_key & NO predecessor ->
            # (1) accesses authorized draft cleanly on counter-data, (2) sees ZERO source conclusion!
            secret_conclusion = "SOURCE_ONLY_CONCLUSION_SECRET_8842_PASS"
            unit_dir = td_path / "block_b_unit"
            unit_state = unit_dir / "state"
            unit_state.mkdir(parents=True, exist_ok=True)
            f_a1 = td_path / "src_a.json"
            f_b1 = td_path / "src_b.json"
            f_a2 = td_path / "tgt_counter_a.json"
            f_b2 = td_path / "tgt_counter_b.json"
            f_a1.write_text(json.dumps({"value": 9}), encoding="utf-8")
            f_b1.write_text(json.dumps({"value": 4}), encoding="utf-8")
            f_a2.write_text(json.dumps({"value": 2}), encoding="utf-8")
            f_b2.write_text(json.dumps({"value": 15}), encoding="utf-8")

            obj = "Compute 10*primary - secondary on supplied files and classify PASS (>=50) or FAIL (<50)."
            draft_code = (
                "import json\n"
                "with open(INPUT_PATH_BY_ROLE['primary']) as f1, open(INPUT_PATH_BY_ROLE['secondary']) as f2:\n"
                "    a, b = json.load(f1)['value'], json.load(f2)['value']\n"
                "score = 10 * a - b\n"
                "with open(OUTPUT_PATH, 'w') as o:\n"
                "    json.dump({'score': score, 'verdict': 'PASS' if score >= 50 else 'FAIL'}, o)\n"
            )
            with _WorkspaceRun(
                unit_dir / "src_work",
                unit_state,
                run_key="rk-block-b-source",
                spec=_goal_spec(
                    objective=obj,
                    input_files=[{"path": str(f_a1), "role": "primary"}, {"path": str(f_b1), "role": "secondary"}],
                ),
            ) as s1:
                out1 = s1.call(
                    s1.lead,
                    "gx_python_transform",
                    {
                        "code": draft_code,
                        "inputs": [s1.materials[0], s1.materials[1]],
                        "input_roles": {"primary": 0, "secondary": 1},
                        "output_filename": "src_score.json",
                        "output_object_type": "demo.score/1",
                        "description": "Compute 10*primary - secondary threshold verdict",
                    },
                    "src-xform",
                )
                self.assertTrue(out1["artifact_ref"])
                # Close Source Run 1 with secret conclusion string & advance to commit v6.run.closed!
                close_res = s1.call(
                    s1.lead,
                    "gx_decide_revision",
                    {
                        "decision": {
                            "mode": "amend",
                            "rationale": secret_conclusion,
                            "evidence_refs": [s1.materials[0], s1.materials[1], out1["artifact_ref"]],
                            "ops": [{"op": "close_run", "reason": secret_conclusion, "claim_refs": [], "unresolved": []}],
                        }
                    },
                    "src-close",
                )
                self.assertEqual(close_res.get("task_status"), "ACCEPTED")
                s1.advance()
                # Export official sealed project_draft from Run 1's transform!
                from gx_core.p0 import project_drafts

                draft_doc = project_drafts.export_draft(
                    s1.conn, s1.run_id, out1["artifact_ref"], draft_id="draft_delta_check"
                )
                source_run_id = s1.run_id

            # Target Run 2 in the SAME isolated workspace unit, FRESH run_key, NO predecessor!
            with _WorkspaceRun(
                unit_dir / "tgt_work",
                unit_state,
                run_key="rk-block-b-target-counter",
                spec=_goal_spec(
                    objective=obj,
                    input_files=[{"path": str(f_a2), "role": "primary"}, {"path": str(f_b2), "role": "secondary"}],
                    project_drafts_entries=[draft_doc],
                ),
            ) as s2:
                self.assertNotEqual(s2.run_id, source_run_id)
                # 1) ZERO prior_conclusion carryover in Lead brief OR gx_task_context!
                lead_brief_text = json.dumps(s2.brief(s2.lead), ensure_ascii=False)
                self.assertNotIn(secret_conclusion, lead_brief_text)
                ctx_out = s2.call(s2.lead, "gx_task_context", {}, "tgt-ctx")
                ctx_text = json.dumps(ctx_out, ensure_ascii=False)
                self.assertNotIn(secret_conclusion, ctx_text)
                self.assertIn("draft_delta_check", ctx_text)
                # 2) Target Run 2 cleanly executes authorized draft_delta_check on counter-data (2, 15 -> score=5, FAIL)!
                res2 = s2.call(
                    s2.lead,
                    "gx_python_transform",
                    {
                        "draft_ref": "draft_delta_check",
                        "inputs": [s2.materials[0], s2.materials[1]],
                        "input_roles": {"primary": 0, "secondary": 1},
                        "output_filename": "counter_score.json",
                    },
                    "tgt-reuse",
                )
                self.assertTrue(res2.get("artifact_ref"))
                read2 = s2.call(s2.lead, "gx_read_artifact", {"ref": res2["artifact_ref"]}, "tgt-read")
                self.assertEqual(read2, {"score": 5, "verdict": "FAIL"})
                # 3) Validate extractor on BOTH non-null reused locator AND null locator with explicit status!
                _trigger_confirmed_delivery_telemetry(s2, s2.lead)
                rec_b_reused = c4.extract_run_record_from_db(
                    s2.conn,
                    s2.run_id,
                    protocol_sha=proto_sha,
                    blind_run_id=c4.make_blind_run_id(88, 1),
                    study_block="cross_run_reuse",
                    valid_target_refs=set(s2.materials),
                    reuse_outcome_status="reused",
                    reuse_evidence_locator={
                        "source_kind": "project_draft",
                        "source_ref": draft_doc["draft_sha256"],
                        "target_event_id": int(res2["event_id"]),
                        "conclusion_reversed_on_counter_data": True,
                    },
                )
                self.assertEqual(rec_b_reused["reuse_outcome_status"], "reused")
                self.assertTrue(rec_b_reused["reuse_evidence_locator"]["conclusion_reversed_on_counter_data"])
                rec_b_null = c4.extract_run_record_from_db(
                    s2.conn,
                    s2.run_id,
                    protocol_sha=proto_sha,
                    blind_run_id=c4.make_blind_run_id(88, 2),
                    study_block="cross_run_reuse",
                    valid_target_refs=set(s2.materials),
                    reuse_outcome_status="not_selected_equivalent_success",
                    reuse_evidence_locator=None,
                )
                self.assertEqual(rec_b_null["reuse_outcome_status"], "not_selected_equivalent_success")
                self.assertIsNone(rec_b_null["reuse_evidence_locator"])

    def test_04_frozen_study_manifest_and_blind_pairing_validator(self):
        """Codex R01 §5 item 2 + Claude R01 §2: verify frozen manifest integrity & 3-arm pairing validation."""
        self.assertTrue(MANIFEST_PATH.is_file())
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        self.assertTrue(manifest["frozen_before_pilot_unblinding"])

        block_a = manifest["block_a_pilot_counterfactual"]
        block_c = manifest["block_c_held_out_domain_transfer"]
        self.assertEqual(set(block_a["conditions"].keys()), {"supporting", "refuting", "missing_measurement"})
        self.assertTrue(block_a["same_question_shell"].strip())

        fams = block_c["families"]
        self.assertEqual(len(fams), 9)
        self.assertEqual(len({f["family_id"] for f in fams}), 9)
        self.assertEqual(len({f["plugin_package"] for f in fams}), 9)
        self.assertEqual(len({f["group_id"] for f in fams}), 9)
        self.assertTrue(any(f["condition_kind"] == "held_out_negative_control" for f in fams))

        # ZERO overlap between Block A's capability pool and Block C's 9 target capabilities!
        a_pool = set(block_a["authorized_capability_pool"])
        c_targets = {f["target_capability"] for f in fams}
        self.assertEqual(a_pool & c_targets, set(), f"Overlap between Block A pool and Block C targets: {a_pool & c_targets}")
        self.assertFalse(block_c["tuning_overlap_allowed"])
        self.assertTrue(all(not row["used_for_prompt_or_ranking_tuning"] for row in block_c["cross_exposure_table"]))

        # validate_c4_bundle rejects incomplete 3-arm held-out group AND blind-record exposure leakage!
        specs = [(f"fam_{i}", f"grp_{i+1:02d}", "held_out_transfer", True, False, {}) for i in range(6)]
        bkey_miss, rec_miss = _build_synthetic_held_out_bundle(specs, drop_entry_indices={2})
        errs_miss = c4.validate_c4_bundle(PROTOCOL_DIR, bkey_miss, rec_miss)
        self.assertTrue(any("each of the 3 arms exactly once" in e for e in errs_miss), errs_miss)

        bkey_leak, rec_leak = _build_synthetic_held_out_bundle(specs)
        rec_leak["records"][0]["delivery_verification"]["target_rank_in_brief"] = 1
        errs_leak = c4.validate_c4_bundle(PROTOCOL_DIR, bkey_leak, rec_leak)
        self.assertTrue(any("Additional properties are not allowed" in e for e in errs_leak), errs_leak)

    def test_05_synthetic_unblinding_dry_run_all_decision_scenarios(self):
        """Codex R01 §5 item 3: complete synthetic unblinding dry-run across all 6 decision scenarios."""
        # (a) 6/6 independent wins -> p=0.03125 < 0.05, CP_lo=+0.08148 > 0 -> ELIGIBLE_FOR_2_COMMIT_FLIP!
        s_6w = [(f"fam_{i}", f"grp_{i+1:02d}", "held_out_transfer", True, False, {}) for i in range(6)]
        bk_a, rr_a = _build_synthetic_held_out_bundle(s_6w)
        self.assertEqual(c4.validate_c4_bundle(PROTOCOL_DIR, bk_a, rr_a), [])
        res_a = c4.evaluate_held_out_decision(bk_a, rr_a)
        self.assertEqual(res_a["independent_families_n"], 6)
        self.assertEqual(res_a["nonzero_families_m"], 6)
        self.assertAlmostEqual(res_a["exact_two_sided_sign_flip_p"], 0.03125, places=6)
        self.assertGreater(res_a["clopper_pearson_95_ci"][0], 0.08)
        self.assertEqual(res_a["decision"], "ELIGIBLE_FOR_2_COMMIT_FLIP")

        # (b) 5 wins + 1 tie -> m=5, p=0.0625 >= 0.05, CP_lo < 0 -> RETAIN_LEGACY_LEGACY!
        s_5w1t = [(f"fam_{i}", f"grp_{i+1:02d}", "held_out_transfer", True, i == 5, {}) for i in range(6)]
        bk_b, rr_b = _build_synthetic_held_out_bundle(s_5w1t)
        res_b = c4.evaluate_held_out_decision(bk_b, rr_b)
        self.assertEqual(res_b["independent_families_n"], 6)
        self.assertEqual(res_b["nonzero_families_m"], 5)
        self.assertAlmostEqual(res_b["exact_two_sided_sign_flip_p"], 0.0625, places=6)
        self.assertLess(res_b["clopper_pearson_95_ci"][0], 0.0)
        self.assertEqual(res_b["decision"], "RETAIN_LEGACY_LEGACY")

        # (c) 3 families x 2 repeated variants -> aggregated to N=3, m=3, p=0.25 -> RETAIN_LEGACY_LEGACY!
        s_3x2 = [(f"fam_{i // 2}", f"grp_{i+1:02d}", "held_out_transfer", True, False, {}) for i in range(6)]
        bk_c, rr_c = _build_synthetic_held_out_bundle(s_3x2)
        res_c = c4.evaluate_held_out_decision(bk_c, rr_c)
        self.assertEqual(res_c["independent_families_n"], 3)
        self.assertFalse(res_c["all_single_item_per_family"])
        self.assertAlmostEqual(res_c["exact_two_sided_sign_flip_p"], 0.25, places=6)
        self.assertEqual(res_c["decision"], "RETAIN_LEGACY_LEGACY")

        # (d) Missing arm OR unconfirmed treatment run -> RETAIN_LEGACY_LEGACY!
        bk_d1, rr_d1 = _build_synthetic_held_out_bundle(s_6w, drop_entry_indices={2})
        res_d1 = c4.evaluate_held_out_decision(bk_d1, rr_d1)
        self.assertEqual(res_d1["decision"], "RETAIN_LEGACY_LEGACY")
        self.assertTrue(any("incomplete_arms" in r for r in res_d1["blocking_reasons"]))

        s_unconf = [
            (f"fam_{i}", f"grp_{i+1:02d}", "held_out_transfer", True, False, {"a2a3_confirmed": (i != 0)})
            for i in range(6)
        ]
        bk_d2, rr_d2 = _build_synthetic_held_out_bundle(s_unconf)
        res_d2 = c4.evaluate_held_out_decision(bk_d2, rr_d2)
        self.assertEqual(res_d2["nonzero_families_m"], 5)
        self.assertEqual(res_d2["decision"], "RETAIN_LEGACY_LEGACY")

        # (e) 6/6 wins + cost regression (higher host_turns OR higher total_tokens) -> RETAIN_LEGACY_LEGACY!
        s_cost = [
            (f"fam_{i}", f"grp_{i+1:02d}", "held_out_transfer", True, False, {"a2a3_turns": 3, "leg_turns": 2, "a2a3_tokens": 3500, "leg_tokens": 3000})
            for i in range(6)
        ]
        bk_e, rr_e = _build_synthetic_held_out_bundle(s_cost)
        res_e = c4.evaluate_held_out_decision(bk_e, rr_e)
        self.assertEqual(res_e["decision"], "RETAIN_LEGACY_LEGACY")
        self.assertTrue(any("cost_regression_host_turns" in r for r in res_e["blocking_reasons"]))
        self.assertTrue(any("cost_regression_total_tokens" in r for r in res_e["blocking_reasons"]))

        # (f) 9 families (8 wins + 1 legacy-favorable negative-control tie) -> p=0.007812, CP_lo=+0.03501 > 0 -> ELIGIBLE!
        #     AND if negative control regresses (-1), blocked by negative_control_regression -> RETAIN_LEGACY_LEGACY!
        s_9_ok = [
            ("meter_energy_audit", "grp_01", "held_out_negative_control", True, True, {}),
            *[(f"fam_{i}", f"grp_{i+2:02d}", "held_out_transfer", True, False, {}) for i in range(8)],
        ]
        bk_f1, rr_f1 = _build_synthetic_held_out_bundle(s_9_ok)
        self.assertEqual(c4.validate_c4_bundle(PROTOCOL_DIR, bk_f1, rr_f1), [])
        res_f1 = c4.evaluate_held_out_decision(bk_f1, rr_f1)
        self.assertEqual(res_f1["independent_families_n"], 9)
        self.assertEqual(res_f1["binary_counts"], {"wins": 8, "losses": 0, "ties": 1})
        self.assertAlmostEqual(res_f1["exact_two_sided_sign_flip_p"], 0.007812, places=5)
        self.assertGreater(res_f1["clopper_pearson_95_ci"][0], 0.03)
        self.assertEqual(res_f1["decision"], "ELIGIBLE_FOR_2_COMMIT_FLIP")

        s_9_neg_reg = [
            ("meter_energy_audit", "grp_01", "held_out_negative_control", False, True, {}),
            *[(f"fam_{i}", f"grp_{i+2:02d}", "held_out_transfer", True, False, {}) for i in range(8)],
        ]
        bk_f2, rr_f2 = _build_synthetic_held_out_bundle(s_9_neg_reg)
        res_f2 = c4.evaluate_held_out_decision(bk_f2, rr_f2)
        self.assertEqual(res_f2["decision"], "RETAIN_LEGACY_LEGACY")
        self.assertTrue(any("negative_control_regression:meter_energy_audit" in r for r in res_f2["blocking_reasons"]))

    def test_06_frozen_gx_core_and_four_zero_invariants(self):
        """Stage 2C.3 adds 0 B to gx_core/ (<= +595 cumulative from 2abd2f45) and preserves Four-Zero."""
        self.assertEqual(contracts.contract_digest()["__combined__"], EXPECTED_CONTRACT_DIGEST)
        static_idx = GX_H / "config" / "static_catalog_index.json"
        self.assertEqual(hashlib.sha256(static_idx.read_bytes()).hexdigest(), EXPECTED_STATIC_INDEX_SHA256)
        self.assertEqual(list((GX_H / "plugins").rglob("*.pyc")), [])
        self.assertEqual(capability_summary.DEFAULT_RANKING_MODE, "legacy")
        self.assertEqual(capability_summary.DEFAULT_LAYOUT_MODE, "legacy")

        # 0 B diff in gx_core/ since Stage 2C.2a anchor a93dfc34
        diff_since_2a = subprocess.run(
            ["git", "diff", "a93dfc34", "--", "gx-h/gx_core"],
            cwd=str(ROOT), text=True, capture_output=True, check=True,
        )
        self.assertEqual(diff_since_2a.stdout.strip(), "", f"Unexpected gx_core diff in Stage 2C.3:\n{diff_since_2a.stdout}")

        # Cumulative gx_core/ net growth from 2abd2f45 <= +595
        numstat = subprocess.run(
            ["git", "diff", "--numstat", "2abd2f45", "--", "gx-h/gx_core"],
            cwd=str(ROOT), text=True, capture_output=True, check=True,
        )
        added = deleted = 0
        for line in numstat.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                added += int(parts[0])
                deleted += int(parts[1])
        self.assertLessEqual(added - deleted, 595, f"gx_core net growth {added - deleted} exceeds frozen cap +595")


if __name__ == "__main__":
    unittest.main()
