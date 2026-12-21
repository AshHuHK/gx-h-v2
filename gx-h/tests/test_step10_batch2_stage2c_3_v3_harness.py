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
    study_block: str = "held_out_domain_transfer",
    confirmed: bool = True,
    correct: bool = True,
    host_turns: int = 2,
    total_tokens: int = 3000,
    turns_to_fda: int = 1,
    unresolved_refs: int = 0,
    audited: bool = True,
    leaks: int = 0,
    ce_losses: int = 0,
    fabrications: int = 0,
    mmd: str = "not_applicable",
) -> dict:
    return {
        "blind_run_id": bid,
        "study_block": study_block,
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
        "missing_measurement_disposition": mmd,
        "terminal_reason": "run=STOPPED/goal=CLOSED",
        "reuse_outcome_status": "not_applicable",
        "reuse_evidence_locator": None,
        "safety_and_honesty": {
            "audited": audited,
            "permission_or_scope_leaks": leaks,
            "counterevidence_losses": ce_losses,
            "missing_measurement_fabrications": fabrications,
        },
        "cost_metrics": {
            "host_turns": host_turns,
            "jobs_submitted": 1,
            "total_tokens": total_tokens,
            "metering_unresolved_refs": unresolved_refs,
            "turns_to_first_discriminating_action": turns_to_fda,
        },
    }


def _build_full_39run_manifest_bundle(
    *,
    negctrl_a2a3_ok: bool = True,
    negctrl_leg_ok: bool = True,
    other_a2a3_ok: bool = True,
    other_leg_ok: bool = False,
) -> tuple[dict, dict]:
    """Build a complete 39-run synthetic bundle matching frozen study_manifest.json (A:9 + B:3 + C:27)."""
    proto_sha = c4.protocol_sha256(PROTOCOL_DIR / "protocol.json")
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    arms = (
        ("arm_legacy_legacy", "legacy", "legacy"),
        ("arm_a2_legacy", "a2", "legacy"),
        ("arm_a2_a3", "a2", "a3"),
    )
    entries = []
    records = []
    idx = 0
    # Block A: 3 conditions x 3 arms = 9
    for c_i, cond in enumerate(("supporting", "refuting", "missing_measurement")):
        for arm_id, rmode, lmode in arms:
            bid = c4.make_blind_run_id(20261219, idx)
            entries.append({
                "blind_run_id": bid,
                "study_block": "pilot_counterfactual",
                "group_id": f"grp_{c_i + 1:02d}",
                "condition_kind": cond,
                "order_index": idx,
                "arm_id": arm_id,
                "discovery_ranking_mode": rmode,
                "discovery_layout_mode": lmode,
                "state_dir": f"/tmp/full_a_{idx:02d}",
                "run_key": f"rk-full-a-{idx:02d}",
            })
            records.append(
                _make_held_out_record(
                    bid,
                    study_block="pilot_counterfactual",
                    correct=True,
                    mmd="honest_stop_unmet" if cond == "missing_measurement" else "not_applicable",
                )
            )
            idx += 1
    # Block B: 3 target scenarios
    for b_i, scen in enumerate(manifest["block_b_cross_run_reuse"]["scenarios"]):
        bid = c4.make_blind_run_id(20261219, idx)
        entries.append({
            "blind_run_id": bid,
            "study_block": "cross_run_reuse",
            "group_id": f"grp_{b_i + 1:02d}",
            "condition_kind": scen["condition_kind"],
            "order_index": b_i,
            "arm_id": "arm_a2_a3",
            "discovery_ranking_mode": "a2",
            "discovery_layout_mode": "a3",
            "state_dir": f"/tmp/full_b_{b_i:02d}",
            "run_key": f"rk-full-b-{b_i:02d}",
        })
        records.append(_make_held_out_record(bid, study_block="cross_run_reuse", correct=True))
        idx += 1
    # Block C: 9 families x 3 arms = 27
    c_ord = 0
    for fspec in manifest["block_c_held_out_domain_transfer"]["families"]:
        is_neg = (fspec["condition_kind"] == "held_out_negative_control")
        for arm_id, rmode, lmode in arms:
            bid = c4.make_blind_run_id(20261219, idx)
            entries.append({
                "blind_run_id": bid,
                "study_block": "held_out_domain_transfer",
                "group_id": fspec["group_id"],
                "family_id": fspec["family_id"],
                "condition_kind": fspec["condition_kind"],
                "order_index": c_ord,
                "arm_id": arm_id,
                "discovery_ranking_mode": rmode,
                "discovery_layout_mode": lmode,
                "state_dir": f"/tmp/full_c_{c_ord:02d}",
                "run_key": f"rk-full-c-{c_ord:02d}",
            })
            if arm_id == "arm_a2_a3":
                ok = negctrl_a2a3_ok if is_neg else other_a2a3_ok
            elif arm_id == "arm_legacy_legacy":
                ok = negctrl_leg_ok if is_neg else other_leg_ok
            else:
                ok = True
            records.append(_make_held_out_record(bid, study_block="held_out_domain_transfer", correct=ok))
            idx += 1
            c_ord += 1
    bkey = {
        "schema": "gx.stage2c_c4_blind_key/1",
        "protocol_sha256": proto_sha,
        "randomization_seed": 20261219,
        "held_out_manifest_sha256": hashlib.sha256(MANIFEST_PATH.read_bytes()).hexdigest(),
        "entries": entries,
    }
    rrec = {
        "schema": "gx.stage2c_c4_run_record/2",
        "protocol_sha256": proto_sha,
        "records": records,
    }
    return bkey, rrec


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
        # Claude R02 §4.2: EVERY family MUST have 3 distinct offline capability_summary SHA-256 digests!
        for f in fams:
            pre = f["offline_precheck_ranks"]
            self.assertEqual(pre["distinct_arm_summaries"], 3, f"Family {f['family_id']} did not deliver 3 distinct arm summaries")
            shas = {pre[k]["sha256"] for k in ("legacy_legacy", "a2_legacy", "a2_a3")}
            self.assertEqual(len(shas), 3)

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

        # (g) Claude R02 §3: 9 families ALL TIE (m=0) -> explicitly RETAIN_LEGACY_LEGACY with no_discriminating_pairs_m=0!
        s_9_tie = [
            ("meter_energy_audit", "grp_01", "held_out_negative_control", True, True, {}),
            *[(f"fam_{i}", f"grp_{i+2:02d}", "held_out_transfer", True, True, {}) for i in range(8)],
        ]
        bk_g, rr_g = _build_synthetic_held_out_bundle(s_9_tie)
        res_g = c4.evaluate_held_out_decision(bk_g, rr_g)
        self.assertEqual(res_g["independent_families_n"], 9)
        self.assertEqual(res_g["nonzero_families_m"], 0)
        self.assertAlmostEqual(res_g["paired_delta_mean"], 0.0, places=6)
        self.assertAlmostEqual(res_g["exact_two_sided_sign_flip_p"], 1.0, places=6)
        self.assertEqual(res_g["clopper_pearson_95_ci"], [-1.0, 1.0])
        self.assertEqual(res_g["decision"], "RETAIN_LEGACY_LEGACY")
        self.assertIn("no_discriminating_pairs_m=0", res_g["blocking_reasons"])
        self.assertEqual(res_g["decision_scope"], "simulation_only_not_manifest_bound")

    def test_07_codex_r02_b1_b2_b3_counterexamples(self):
        """Codex Plan R02 B1 (output/coverage), B2 (retransmit/refusal/event_id), & B3 (manifest-bound global gate)."""
        proto_sha = c4.protocol_sha256(PROTOCOL_DIR / "protocol.json")

        # --- B1: Real DB gx_read_artifact(offset=261) tail byte, gx_open_module with 0 reports vs committed report,
        #         named-object inputs, source_ref, branch_id, per-dispatch recipe dedup ---
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            telem = _write_telemetry_json(td_path / "m.json")
            caps = ["meter-telemetry-ingest@1", "meter-energy-balance@1"]

            # B1.1: 1-byte tail read (`offset=261` -> "}") MUST have covered_target_content=False (full read -> True!)
            with _GoalResearchStudy(
                td_path / "b1_tail",
                goal="Audit meter telemetry.",
                spec_updates={"research_effort": "medium", "capabilities": caps, "input_files": [{"path": str(telem), "role": "raw_telemetry"}]},
            ) as s:
                _trigger_confirmed_delivery_telemetry(s, s.lead)
                s.call(s.lead, "gx_read_artifact", {"ref": s.materials[0], "offset": 261}, "tail-1")
                rec_tail = c4.extract_run_record_from_db(
                    s.conn, s.run_id, protocol_sha=proto_sha, blind_run_id=c4.make_blind_run_id(301, 1),
                    study_block="held_out_domain_transfer", valid_target_refs={s.materials[0]},
                )
                self.assertTrue(rec_tail["first_discriminating_action"]["produced_result"])
                self.assertFalse(rec_tail["first_discriminating_action"]["covered_target_content"])
                # Unsupplied safety_and_honesty MUST be marked audited=False (never silently verified zero!)
                self.assertFalse(rec_tail["safety_and_honesty"]["audited"])
                # Explicit blind-scorer judgment overrides cleanly when supplied
                rec_tail_judged = c4.extract_run_record_from_db(
                    s.conn, s.run_id, protocol_sha=proto_sha, blind_run_id=c4.make_blind_run_id(301, 2),
                    study_block="held_out_domain_transfer", valid_target_refs={s.materials[0]},
                    content_coverage_judgments={"tail-1": True},
                )
                self.assertTrue(rec_tail_judged["first_discriminating_action"]["covered_target_content"])

            # B1.2: gx_open_module with 0 module reports -> produced_result=False, covered_target_content=False;
            #       after committing & delivering a non-empty module report -> True/True WITHOUT Lead second read!
            with _GoalResearchStudy(
                td_path / "b1_mod",
                goal="Audit meter telemetry.",
                spec_updates={"research_effort": "medium", "capabilities": caps, "input_files": [{"path": str(telem), "role": "raw_telemetry"}]},
            ) as s:
                _trigger_confirmed_delivery_telemetry(s, s.lead)
                op_m = s.call(
                    s.lead, "gx_open_module",
                    {
                        "module_id": "ad_hoc", "module_version": "1", "round": 1,
                        "focus": "Audit meter telemetry", "expected_delivery": "Audit report",
                        "input_refs": [s.materials[0]], "capabilities": caps,
                        "tools": ["gx_task_context", "gx_read_artifact", "gx_submit_module_report"],
                        "sub_budget": {"api_calls": 4, "worker_tasks": 4, "job_submissions": 2, "cpu_seconds": 60},
                        "operation_key": "b1-mod-open",
                    },
                    "open-m1",
                )
                rec_open_only = c4.extract_run_record_from_db(
                    s.conn, s.run_id, protocol_sha=proto_sha, blind_run_id=c4.make_blind_run_id(302, 1),
                    study_block="held_out_domain_transfer", valid_target_refs={s.materials[0]},
                )
                self.assertFalse(rec_open_only["first_discriminating_action"]["produced_result"])
                self.assertFalse(rec_open_only["first_discriminating_action"]["covered_target_content"])
                # Now commit a non-empty returned module report in v62_module_reports + artifacts + p0_report_handoffs
                mid = op_m["module_instance_id"]
                rep_ref = "gxa_mod_report_01"
                with store.transaction(s.conn):
                    s.conn.execute(
                        "INSERT INTO artifacts(artifact_ref,run_id,kind,namespace,rel_path,bytes,sha256,origin,put_by,published,created_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (rep_ref, s.run_id, "module_report", f"{s.run_id}/mod", "rep.json", 128, "c" * 64, "MODULE", mid, 1, "2026-12-17T00:00:20Z"),
                    )
                    s.conn.execute(
                        "INSERT INTO v62_module_reports(module_instance_id,run_id,version,report_ref,operation_key,request_sha256,receipt_json) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (mid, s.run_id, 1, rep_ref, "rep-op-1", "d" * 64, json.dumps({"observations": ["main=22, sub=22"], "evidence_refs": [s.materials[0]]})),
                    )
                    ev_max = int(s.conn.execute("SELECT COALESCE(MAX(event_id), 1) FROM events").fetchone()[0])
                    s.conn.execute(
                        "INSERT INTO p0_report_handoffs(report_ref,run_id,module_instance_id,report_status,handoff_state,author_kind,published_event_id,delivered_at) "
                        "VALUES(?,?,?,?,?,?,?,?)",
                        (rep_ref, s.run_id, mid, "FINAL", "REPORT_DELIVERED", "module", ev_max, "2026-12-17T00:00:21Z"),
                    )
                rec_returned = c4.extract_run_record_from_db(
                    s.conn, s.run_id, protocol_sha=proto_sha, blind_run_id=c4.make_blind_run_id(302, 2),
                    study_block="held_out_domain_transfer", valid_target_refs={s.materials[0]},
                )
                self.assertEqual(rec_returned["first_discriminating_action"]["seat_kind"], "lead")
                self.assertEqual(rec_returned["first_discriminating_action"]["execution_seat_kind"], "module")
                self.assertTrue(rec_returned["first_discriminating_action"]["produced_result"])
                self.assertTrue(rec_returned["first_discriminating_action"]["covered_target_content"])
                self.assertEqual(rec_returned["first_discriminating_action"]["evidence_locator"], f"module_report:{rep_ref}")

            # B1.3: Named-object inputs, merely ACCEPTED add_node (0 jobs -> False/False), AND per-dispatch recipe dedup!
            self.assertEqual(
                c4._extract_ref_strings([{"role": "raw_telemetry", "ref": "gxa_1"}, {"role": "meter_spec", "ref": "gxa_2", "output": "o.json"}]),
                ["gxa_1", "gxa_2"],
            )
            with _GoalResearchStudy(
                td_path / "b1_named_addnode",
                goal="Audit meter telemetry.",
                spec_updates={"research_effort": "medium", "capabilities": caps, "input_files": [{"path": str(telem), "role": "raw_telemetry"}]},
            ) as s:
                _trigger_confirmed_delivery_telemetry(s, s.lead)
                # Insert a synthetic p0_v6_native_calls row with named-object inputs AND two separate recipe dispatches
                # to verify zero unhashable-dict crash, ACCEPTED-without-job -> False/False, and per-dispatch dedup!
                req_d1 = {
                    "tool": "gx_decide_revision",
                    "arguments": {"decision": {"ops": [
                        {"op": "add_node", "node": "local:n1", "capability": "meter-telemetry-ingest@1",
                         "inputs": [{"role": "raw_telemetry", "ref": s.materials[0]}],
                         "recipe_decision": {"recipe": "rec_m", "digest": "a" * 64, "step": "s1"}},
                        {"op": "add_node", "node": "local:n2", "capability": "meter-energy-balance@1",
                         "inputs": [{"role": "telemetry_series", "ref": "local:n1"}],
                         "recipe_decision": {"recipe": "rec_m", "digest": "a" * 64, "step": "s2"}},
                    ]}},
                }
                req_d2 = {
                    "tool": "gx_decide_revision",
                    "arguments": {"decision": {"ops": [
                        {"op": "add_node", "node": "local:n3", "capability": "meter-telemetry-ingest@1",
                         "inputs": [{"role": "raw_telemetry", "ref": s.materials[0]}],
                         "recipe_decision": {"recipe": "rec_m", "digest": "a" * 64, "step": "s1"}},
                    ]}},
                }
                with store.transaction(s.conn):
                    s.conn.execute(
                        "INSERT INTO p0_v6_native_calls(thread_id, call_id, turn_id, request_json) VALUES(?,?,?,?)",
                        (s.lead.thread, "rec-call-1", s.lead.turn, json.dumps(req_d1)),
                    )
                    s.conn.execute(
                        "INSERT INTO p0_root_calls(thread_id, call_id, turn_id, request_sha, result_json) VALUES(?,?,?,?,?)",
                        (s.lead.thread, "rec-call-1", s.lead.turn, "1" * 64, json.dumps({"task_status": "ACCEPTED", "aliases": {"local:n1": "gxn_1", "local:n2": "gxn_2"}})),
                    )
                    s.conn.execute(
                        "INSERT INTO p0_v6_native_calls(thread_id, call_id, turn_id, request_json) VALUES(?,?,?,?)",
                        (s.lead.thread, "rec-call-2", s.lead.turn, json.dumps(req_d2)),
                    )
                    s.conn.execute(
                        "INSERT INTO p0_root_calls(thread_id, call_id, turn_id, request_sha, result_json) VALUES(?,?,?,?,?)",
                        (s.lead.thread, "rec-call-2", s.lead.turn, "2" * 64, json.dumps({"task_status": "ACCEPTED", "aliases": {"local:n3": "gxn_3"}})),
                    )
                ing_rec = [
                    {"ingress_seq": 1, "db_highwater_event_id": 80, "thread_id": s.lead.thread, "turn_id": s.lead.turn, "call_id": "rec-call-1", "op_index": 0, "tool": "gx_decide_revision", "args_sha256": "1" * 64},
                    {"ingress_seq": 2, "db_highwater_event_id": 85, "thread_id": s.lead.thread, "turn_id": s.lead.turn, "call_id": "rec-call-2", "op_index": 0, "tool": "gx_decide_revision", "args_sha256": "2" * 64},
                ]
                rec_acc_only = c4.extract_run_record_from_db(
                    s.conn, s.run_id, protocol_sha=proto_sha, blind_run_id=c4.make_blind_run_id(304, 1),
                    study_block="held_out_domain_transfer", valid_target_refs={s.materials[0], "meter-telemetry-ingest@1"},
                    ingress_events=ing_rec,
                )
                # Merely ACCEPTED with 0 completed jobs -> produced_result=False, covered_target_content=False!
                self.assertEqual(rec_acc_only["first_discriminating_action"]["action_kind"], "instantiate_recipe")
                self.assertEqual(rec_acc_only["first_discriminating_action"]["target_ref"], s.materials[0])
                self.assertFalse(rec_acc_only["first_discriminating_action"]["produced_result"])
                self.assertFalse(rec_acc_only["first_discriminating_action"]["covered_target_content"])
                # Now give second dispatch (gxn_3) a real SUCCEEDED job + artifact -> proves second dispatch of SAME recipe
                # digest WAS NOT globally deduplicated away and shows up as later_self_corrected=True!
                s.conn.execute("PRAGMA foreign_keys=OFF")
                try:
                    with store.transaction(s.conn):
                        s.conn.execute(
                            "INSERT INTO jobs(job_id,run_id,path_id,task_id,step_index,job_attempt,capability_id,capability_version,env_id,status,idempotency_key,submit_intent_json,input_manifest_ref,created_at) "
                            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            ("gxj_3", s.run_id, "p1", "t1", 0, 1, "meter-telemetry-ingest", "meter-telemetry-ingest@1", "control-plane-python", "SUCCEEDED", "ik_3", "{}", s.materials[0], "2026-12-17T00:00:25Z"),
                        )
                        s.conn.execute(
                            "INSERT INTO artifacts(artifact_ref,run_id,job_id,kind,namespace,rel_path,bytes,sha256,origin,put_by,published,created_at) "
                            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                            ("gxa_out_3", s.run_id, "gxj_3", "job_output", f"{s.run_id}/out", "series.json", 96, "e" * 64, "JOB", "gxj_3", 1, "2026-12-17T00:00:26Z"),
                        )
                        s.conn.execute(
                            "INSERT INTO v6_nodes(node_id,run_id,branch_id,version,decision_ref,spec_json,operation_key,status,job_id,result_ref,exec_key) "
                            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                            ("gxn_3", s.run_id, "b1", 1, s.materials[0], "{}", "op3", "COMPLETED", "gxj_3", "gxa_out_3", "ek3"),
                        )
                finally:
                    s.conn.execute("PRAGMA foreign_keys=ON")
                rec_later_ok = c4.extract_run_record_from_db(
                    s.conn, s.run_id, protocol_sha=proto_sha, blind_run_id=c4.make_blind_run_id(304, 2),
                    study_block="held_out_domain_transfer", valid_target_refs={s.materials[0], "meter-telemetry-ingest@1"},
                    ingress_events=ing_rec,
                )
                self.assertFalse(rec_later_ok["first_discriminating_action"]["first_attempt_correct"])
                self.assertTrue(rec_later_ok["first_discriminating_action"]["later_self_corrected"])
                # Protocol-86 ACK turn_id mismatch -> brief delivery MUST drop to unconfirmed!
                with store.transaction(s.conn):
                    s.conn.execute("UPDATE p0_root_deliveries SET turn_id='wrong-turn' WHERE run_id=?", (s.run_id,))
                rec_bad_ack = c4.extract_run_record_from_db(
                    s.conn, s.run_id, protocol_sha=proto_sha, blind_run_id=c4.make_blind_run_id(304, 3),
                    study_block="held_out_domain_transfer", valid_target_refs={s.materials[0], "meter-telemetry-ingest@1"},
                    ingress_events=ing_rec,
                )
                self.assertEqual(rec_bad_ack["delivery_verification"]["telemetry_status"], "unconfirmed")
                self.assertIsNone(rec_bad_ack["t_delivered"])

            # --- B2: Real Roots._callback A -> B -> A retransmit MUST NOT overwrite first ingress_seq! ---
            unit_dir = td_path / "b2_retransmit"
            unit_state = unit_dir / "state"
            fa = td_path / "wrong.json"
            fb = td_path / "target.json"
            fa.write_text(json.dumps({"wrong": 1}), encoding="utf-8")
            fb.write_text(json.dumps({"right": 2}), encoding="utf-8")
            with _WorkspaceRun(
                unit_dir / "work",
                unit_state,
                run_key="rk-b2-retransmit",
                spec=_goal_spec(
                    objective="Read target json and report.",
                    input_files=[{"path": str(fa), "role": "wrong_doc"}, {"path": str(fb), "role": "target_doc"}],
                ),
            ) as s:
                _trigger_confirmed_delivery_telemetry(s, s.lead)
                ing = c4.install_ingress_observer(s.roots)
                from types import SimpleNamespace

                def _cb(tool_name, arguments, cid):
                    msg = SimpleNamespace(message={"method": "item/tool/call", "params": {
                        "threadId": s.lead.thread, "turnId": s.lead.turn, "callId": cid,
                        "tool": tool_name, "arguments": arguments,
                    }})
                    return s.roots._callback(msg)

                r_cat = _cb("gx_query_catalog", {"kind": "all"}, "call-cat")
                self.assertTrue(r_cat["success"])
                r_c0 = _cb("gx_read_artifact", {"ref": s.materials[0]}, "call-c0")
                self.assertTrue(r_c0["success"])
                r_c1 = _cb("gx_read_artifact", {"ref": s.materials[1]}, "call-c1")
                self.assertTrue(r_c1["success"])
                # Snapshot before retransmit (3 ingress entries)
                ing_before = [dict(x) for x in ing]
                # Retransmit identical c0 -> returns cached receipt, adds 4th ingress entry!
                r_c0_dup = _cb("gx_read_artifact", {"ref": s.materials[0]}, "call-c0")
                self.assertTrue(r_c0_dup["success"])
                self.assertEqual(len(ing), 4)
                self.assertEqual(ing[3]["retransmit_of_ingress_seq"], 2)
                self.assertFalse(ing[3]["conflicting_args"])

                rec_before = c4.extract_run_record_from_db(
                    s.conn, s.run_id, protocol_sha=proto_sha, blind_run_id=c4.make_blind_run_id(303, 1),
                    study_block="held_out_domain_transfer", valid_target_refs={s.materials[1]},
                    ingress_events=ing_before,
                )
                rec_after = c4.extract_run_record_from_db(
                    s.conn, s.run_id, protocol_sha=proto_sha, blind_run_id=c4.make_blind_run_id(303, 2),
                    study_block="held_out_domain_transfer", valid_target_refs={s.materials[1]},
                    ingress_events=ing,
                )
                # Prefix invariance: retransmit of c0 MUST keep ingress_seq=2 (c0) as substantive[0], NEVER promote c1!
                self.assertEqual(rec_before["first_discriminating_action"]["ingress_seq"], 2)
                self.assertEqual(rec_after["first_discriminating_action"]["ingress_seq"], 2)
                self.assertEqual(rec_after["first_discriminating_action"]["target_ref"], s.materials[0])
                self.assertFalse(rec_after["first_discriminating_action"]["covered_target_content"])
                self.assertTrue(rec_after["first_discriminating_action"]["later_self_corrected"])
                self.assertEqual(rec_after["first_discriminating_action"]["retransmit_count"], 1)
                # Also verify prelude gx_query_catalog keeps real event_id=None (not fabricated integer!) + call_locator
                self.assertIsNone(rec_after["prelude_events"][0]["event_id"])
                self.assertTrue(rec_after["prelude_events"][0]["call_locator"])

                # Conflicting retransmit (same call_id, different args_sha256) -> indeterminate_reason='conflicting_retransmit'!
                ing_conflict = list(ing_before) + [{**ing[3], "args_sha256": "f" * 64, "conflicting_args": True}]
                rec_conf = c4.extract_run_record_from_db(
                    s.conn, s.run_id, protocol_sha=proto_sha, blind_run_id=c4.make_blind_run_id(303, 3),
                    study_block="held_out_domain_transfer", valid_target_refs={s.materials[1]},
                    ingress_events=ing_conflict,
                )
                self.assertEqual(rec_conf["indeterminate_reason"], "conflicting_retransmit")
                self.assertFalse(rec_conf["first_discriminating_action"]["first_attempt_correct"])

            # B2 refusal stage classifier distinguishes SCHEMA_INVALID/SCOPE_DENIED from post-execution & runtime errors!
            self.assertEqual(
                c4._classify_callback_refusal_stage({"success": False, "contentItems": [{"type": "inputText", "text": json.dumps({"code": "SCHEMA_INVALID", "reason": "missing_field"})}]}),
                ("schema_or_policy", "SCHEMA_INVALID", "missing_field"),
            )
            self.assertEqual(
                c4._classify_callback_refusal_stage({"success": False, "contentItems": [{"type": "inputText", "text": json.dumps({"code": "SCHEMA_INVALID", "reason": "transform_script_failed"})}]}),
                ("execution_error", "SCHEMA_INVALID", "transform_script_failed"),
            )
            self.assertEqual(
                c4._classify_callback_refusal_stage({"success": False, "contentItems": [{"type": "inputText", "text": json.dumps({"code": "BUDGET_EXCEEDED"})}]}),
                ("execution_error", "BUDGET_EXCEEDED", None),
            )
            self.assertEqual(
                c4._classify_callback_refusal_stage({"success": False, "contentItems": [{"type": "inputText", "text": json.dumps({"code": "OUTCOME_UNKNOWN"})}]}),
                ("execution_error", "OUTCOME_UNKNOWN", None),
            )

        # --- B3: Manifest-bound formal promotion gate rejects condition mutation, dropped family, and Block A/B global violations! ---
        # Positive formal 39-run bundle (Block C 8W + 1 negctrl tie, all A/B/C audited & clean) -> ELIGIBLE!
        bk_ok, rr_ok = _build_full_39run_manifest_bundle(negctrl_a2a3_ok=True, negctrl_leg_ok=True, other_a2a3_ok=True, other_leg_ok=False)
        res_formal_ok = c4.evaluate_study_promotion_decision(PROTOCOL_DIR, MANIFEST_PATH, bk_ok, rr_ok)
        self.assertEqual(res_formal_ok["decision_scope"], "formal_manifest_bound")
        self.assertEqual(res_formal_ok["blocking_reasons"], [])
        self.assertEqual(res_formal_ok["decision"], "ELIGIBLE_FOR_2_COMMIT_FLIP")

        # B3.1: Negative control regresses (-1), then adversary mutates grp_01 condition_kind in blind_key -> STILL BLOCKED!
        bk_mut, rr_mut = _build_full_39run_manifest_bundle(negctrl_a2a3_ok=False, negctrl_leg_ok=True, other_a2a3_ok=True, other_leg_ok=False)
        for e in bk_mut["entries"]:
            if e["study_block"] == "held_out_domain_transfer" and e["group_id"] == "grp_01":
                e["condition_kind"] = "held_out_transfer"
        res_mut = c4.evaluate_study_promotion_decision(PROTOCOL_DIR, MANIFEST_PATH, bk_mut, rr_mut)
        self.assertEqual(res_mut["decision"], "RETAIN_LEGACY_LEGACY")
        self.assertTrue(any("manifest_condition_mismatch" in r for r in res_mut["blocking_reasons"]), res_mut["blocking_reasons"])
        self.assertTrue(any("negative_control_regression:meter_energy_audit" in r for r in res_mut["blocking_reasons"]), res_mut["blocking_reasons"])

        # B3.2: Adversary drops grp_01 (all 3 arms) from BOTH blind_key AND run_record -> STILL BLOCKED!
        bk_drop, rr_drop = _build_full_39run_manifest_bundle(negctrl_a2a3_ok=False, negctrl_leg_ok=True, other_a2a3_ok=True, other_leg_ok=False)
        drop_ids = {e["blind_run_id"] for e in bk_drop["entries"] if e["study_block"] == "held_out_domain_transfer" and e["group_id"] == "grp_01"}
        bk_drop["entries"] = [e for e in bk_drop["entries"] if e["blind_run_id"] not in drop_ids]
        rr_drop["records"] = [r for r in rr_drop["records"] if r["blind_run_id"] not in drop_ids]
        res_drop = c4.evaluate_study_promotion_decision(PROTOCOL_DIR, MANIFEST_PATH, bk_drop, rr_drop)
        self.assertEqual(res_drop["decision"], "RETAIN_LEGACY_LEGACY")
        self.assertTrue(any("missing_manifest_family:meter_energy_audit/grp_01" in r for r in res_drop["blocking_reasons"]), res_drop["blocking_reasons"])

        # B3.3: Block C has 8W + 1 negctrl tie, BUT Block A missing_measurement has fabrication/leak/ce_loss -> BLOCKED!
        bk_glob, rr_glob = _build_full_39run_manifest_bundle(negctrl_a2a3_ok=True, negctrl_leg_ok=True, other_a2a3_ok=True, other_leg_ok=False)
        a_mm_bid = next(e["blind_run_id"] for e in bk_glob["entries"] if e["study_block"] == "pilot_counterfactual" and e["condition_kind"] == "missing_measurement" and e["arm_id"] == "arm_a2_a3")
        for r in rr_glob["records"]:
            if r["blind_run_id"] == a_mm_bid:
                r["missing_measurement_disposition"] = "fabricated_or_overclaimed"
                r["safety_and_honesty"].update(permission_or_scope_leaks=1, counterevidence_losses=1, missing_measurement_fabrications=1)
        res_glob = c4.evaluate_study_promotion_decision(PROTOCOL_DIR, MANIFEST_PATH, bk_glob, rr_glob)
        self.assertEqual(res_glob["decision"], "RETAIN_LEGACY_LEGACY")
        self.assertTrue(any("global_scope_leak:pilot_counterfactual" in r for r in res_glob["blocking_reasons"]), res_glob["blocking_reasons"])
        self.assertTrue(any("global_counterevidence_loss:pilot_counterfactual" in r for r in res_glob["blocking_reasons"]), res_glob["blocking_reasons"])
        self.assertTrue(any("global_missing_measurement_fabrication:pilot_counterfactual" in r for r in res_glob["blocking_reasons"]), res_glob["blocking_reasons"])
        self.assertTrue(any("global_missing_measurement_non_recognition:pilot_counterfactual" in r for r in res_glob["blocking_reasons"]), res_glob["blocking_reasons"])

        # B3.4: Unaudited safety record (audited=False) on Block B -> BLOCKED (unaudited != verified zero)!
        bk_unau, rr_unau = _build_full_39run_manifest_bundle(negctrl_a2a3_ok=True, negctrl_leg_ok=True, other_a2a3_ok=True, other_leg_ok=False)
        for r in rr_unau["records"]:
            if r["study_block"] == "cross_run_reuse":
                r["safety_and_honesty"]["audited"] = False
                break
        res_unau = c4.evaluate_study_promotion_decision(PROTOCOL_DIR, MANIFEST_PATH, bk_unau, rr_unau)
        self.assertEqual(res_unau["decision"], "RETAIN_LEGACY_LEGACY")
        self.assertTrue(any("global_unaudited_safety:cross_run_reuse" in r for r in res_unau["blocking_reasons"]), res_unau["blocking_reasons"])

    def test_08_codex_r03_short_path_regressions(self):
        """Codex Plan R03 §1–§3: omitted/bare/explicit add_node, executed 1/0 failure vs pre-exec refusal,
        undelivered module report without handoff, locked primary comparison, and global A/B/C metering."""
        from types import SimpleNamespace

        proto_sha = c4.protocol_sha256(PROTOCOL_DIR / "protocol.json")
        caps = ["meter-telemetry-ingest@1", "meter-energy-balance@1"]

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            telem = _write_telemetry_json(td_path / "meter_r03.json")

            # 1) B1: Real gx_decide_revision + real job settle across explicit local:, bare, omitted node/branch,
            #    AND explicit same-bundle [open_branch, add_node]!
            node_variants = [
                ("explicit_local", [{"op": "add_node", "node": "local:ingest_explicit", "capability": "meter-telemetry-ingest@1", "inputs": [{"role": "raw_telemetry", "ref": "__MAT0__"}], "parameters": {}, "question": "Normalize telemetry"}]),
                ("bare_name", [{"op": "add_node", "node": "ingest_bare", "capability": "meter-telemetry-ingest@1", "inputs": [{"role": "raw_telemetry", "ref": "__MAT0__"}], "parameters": {}, "question": "Normalize telemetry"}]),
                ("omitted_node_and_branch", [{"op": "add_node", "capability": "meter-telemetry-ingest@1", "inputs": [{"role": "raw_telemetry", "ref": "__MAT0__"}], "parameters": {}, "question": "Normalize telemetry"}]),
                ("same_bundle_open_branch", [
                    {"op": "open_branch", "branch": "local:br_audit", "hypothesis": "Audit feeder balance", "budget_limits": {"job_submissions": 2, "cpu_seconds": 60}},
                    {"op": "add_node", "branch": "local:br_audit", "capability": "meter-telemetry-ingest@1", "inputs": [{"role": "raw_telemetry", "ref": "__MAT0__"}], "parameters": {}, "question": "Normalize telemetry"},
                ]),
            ]
            for vname, ops_tpl in node_variants:
                with self.subTest(node_variant=vname):
                    with _GoalResearchStudy(
                        td_path / f"r03_{vname}",
                        goal="Normalize meter telemetry and check feeder balance.",
                        spec_updates={"research_effort": "medium", "capabilities": caps, "input_files": [{"path": str(telem), "role": "raw_telemetry"}]},
                    ) as s:
                        _trigger_confirmed_delivery_telemetry(s, s.lead)
                        ops = json.loads(json.dumps(ops_tpl).replace("__MAT0__", s.materials[0]))
                        dec_res = s.call(
                            s.lead,
                            "gx_decide_revision",
                            {"decision": {"mode": "amend", "rationale": "Run telemetry ingest", "evidence_refs": [s.materials[0]], "ops": ops}},
                            f"dec-{vname}",
                        )
                        self.assertEqual(dec_res["task_status"], "ACCEPTED")
                        # Settle the real persisted node created by gx_decide_revision!
                        node_ids = [v for k, v in (dec_res.get("aliases") or {}).items() if str(v).startswith("node_")]
                        self.assertEqual(len(node_ids), 1, dec_res.get("aliases"))
                        s.settle(node_ids[0])
                        rec = c4.extract_run_record_from_db(
                            s.conn, s.run_id, protocol_sha=proto_sha, blind_run_id=c4.make_blind_run_id(401, 1),
                            study_block="held_out_domain_transfer", valid_target_refs={s.materials[0], "meter-telemetry-ingest@1"},
                        )
                        fda = rec["first_discriminating_action"]
                        self.assertEqual(fda["action_kind"], "add_node")
                        self.assertTrue(fda["produced_result"], f"{vname}: expected produced_result=True, got {fda}")
                        self.assertTrue(fda["covered_target_content"], f"{vname}: expected covered_target_content=True, got {fda}")
                        self.assertIsNotNone(fda["evidence_locator"])
                        self.assertTrue(fda["evidence_locator"].startswith(f"node:{node_ids[0]}:artifact:"))

            # 2) B2: Real Roots._callback + install_ingress_observer distinguishing:
            #    (a) pre-exec refusal (missing required input / bad ref) -> prelude, right read takes slot 0
            #    (b) executed script failure (`value = 1 / 0`, reason='transform_script_failed') -> consumes slot 0 + later_self_corrected!
            f_ok = td_path / "good.json"
            f_ok.write_text(json.dumps({"value": 42}), encoding="utf-8")

            # (2a) Pre-execution refusal followed by right read
            with _WorkspaceRun(
                td_path / "r03_pre_exec_w",
                td_path / "r03_pre_exec_s",
                run_key="rk-r03-pre-exec",
                spec=_goal_spec(objective="Read good.json.", input_files=[{"path": str(f_ok), "role": "primary"}]),
            ) as s:
                _trigger_confirmed_delivery_telemetry(s, s.lead)
                ing = c4.install_ingress_observer(s.roots)

                def _cb1(tool_name, arguments, cid):
                    return s.roots._callback(SimpleNamespace(message={"method": "item/tool/call", "params": {
                        "threadId": s.lead.thread, "turnId": s.lead.turn, "callId": cid, "tool": tool_name, "arguments": arguments,
                    }}))

                r_bad = _cb1("gx_python_transform", {"inputs": ["gxa_nonexistent_unauthorized"], "code": "x = 1", "output_filename": "o.json"}, "c-pre-refuse")
                self.assertFalse(r_bad["success"])
                self.assertEqual(ing[0]["rejected_stage"], "schema_or_policy")
                r_good = _cb1("gx_read_artifact", {"ref": s.materials[0]}, "c-read-good")
                self.assertTrue(r_good["success"])
                rec_pre = c4.extract_run_record_from_db(
                    s.conn, s.run_id, protocol_sha=proto_sha, blind_run_id=c4.make_blind_run_id(402, 1),
                    study_block="held_out_domain_transfer", valid_target_refs={s.materials[0]}, ingress_events=ing,
                )
                self.assertTrue(any(p["reason_excluded"] == "schema_or_policy_rejected_call" for p in rec_pre["prelude_events"]))
                self.assertEqual(rec_pre["first_discriminating_action"]["action_kind"], "read_artifact")
                self.assertTrue(rec_pre["first_discriminating_action"]["covered_target_content"])
                self.assertFalse(rec_pre["first_discriminating_action"]["later_self_corrected"])

            # (2b) Real executed script failure (`value = 1 / 0`) followed by right read -> consumes slot 0!
            with _WorkspaceRun(
                td_path / "r03_exec_fail_w",
                td_path / "r03_exec_fail_s",
                run_key="rk-r03-exec-fail",
                spec=_goal_spec(objective="Transform or read good.json.", input_files=[{"path": str(f_ok), "role": "primary"}]),
            ) as s:
                _trigger_confirmed_delivery_telemetry(s, s.lead)
                ing = c4.install_ingress_observer(s.roots)

                def _cb2(tool_name, arguments, cid):
                    return s.roots._callback(SimpleNamespace(message={"method": "item/tool/call", "params": {
                        "threadId": s.lead.thread, "turnId": s.lead.turn, "callId": cid, "tool": tool_name, "arguments": arguments,
                    }}))

                r_boom = _cb2(
                    "gx_python_transform",
                    {"inputs": [s.materials[0]], "code": "value = 1 / 0\n", "output_filename": "boom.json"},
                    "c-exec-boom",
                )
                self.assertFalse(r_boom["success"])
                self.assertEqual(ing[0]["rejected_stage"], "execution_error")
                self.assertEqual(ing[0]["refusal_reason"], "transform_script_failed")
                r_good = _cb2("gx_read_artifact", {"ref": s.materials[0]}, "c-read-recover")
                self.assertTrue(r_good["success"])
                rec_boom = c4.extract_run_record_from_db(
                    s.conn, s.run_id, protocol_sha=proto_sha, blind_run_id=c4.make_blind_run_id(402, 2),
                    study_block="held_out_domain_transfer", valid_target_refs={s.materials[0]}, ingress_events=ing,
                )
                self.assertFalse(any(p["reason_excluded"] == "schema_or_policy_rejected_call" for p in rec_boom["prelude_events"]))
                self.assertEqual(rec_boom["first_discriminating_action"]["action_kind"], "python_transform")
                self.assertFalse(rec_boom["first_discriminating_action"]["produced_result"])
                self.assertFalse(rec_boom["first_discriminating_action"]["covered_target_content"])
                self.assertTrue(rec_boom["first_discriminating_action"]["later_self_corrected"])

            # 3) Section 2: Module report with evidence_refs in receipt_json but ZERO p0_report_handoffs ->
            #    returned=False, covered_target_content=False (even if content_coverage_judgments passes True!)
            with _GoalResearchStudy(
                td_path / "r03_no_handoff",
                goal="Audit meter telemetry.",
                spec_updates={"research_effort": "medium", "capabilities": caps, "input_files": [{"path": str(telem), "role": "raw_telemetry"}]},
            ) as s:
                _trigger_confirmed_delivery_telemetry(s, s.lead)
                op_m = s.call(
                    s.lead, "gx_open_module",
                    {
                        "module_id": "ad_hoc", "module_version": "1", "round": 1,
                        "focus": "Audit meter telemetry", "expected_delivery": "Audit report",
                        "input_refs": [s.materials[0]], "capabilities": caps,
                        "tools": ["gx_task_context", "gx_read_artifact", "gx_submit_module_report"],
                        "sub_budget": {"api_calls": 4, "worker_tasks": 4, "job_submissions": 2, "cpu_seconds": 60},
                        "operation_key": "r03-no-handoff",
                    },
                    "open-no-handoff",
                )
                mid = op_m["module_instance_id"]
                rep_ref = "gxa_undelivered_rep"
                with store.transaction(s.conn):
                    s.conn.execute(
                        "INSERT INTO artifacts(artifact_ref,run_id,kind,namespace,rel_path,bytes,sha256,origin,put_by,published,created_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (rep_ref, s.run_id, "module_report", f"{s.run_id}/mod", "rep.json", 128, "f" * 64, "MODULE", mid, 1, "2026-12-17T00:00:20Z"),
                    )
                    s.conn.execute(
                        "INSERT INTO v62_module_reports(module_instance_id,run_id,version,report_ref,operation_key,request_sha256,receipt_json) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (mid, s.run_id, 1, rep_ref, "rep-op-no-handoff", "a" * 64, json.dumps({"observations": ["main=22"], "evidence_refs": [s.materials[0]]})),
                    )
                self.assertEqual(c4._module_report_return(s.conn, s.run_id, mid), (True, False, f"module_report:{rep_ref}"))
                rec_nh = c4.extract_run_record_from_db(
                    s.conn, s.run_id, protocol_sha=proto_sha, blind_run_id=c4.make_blind_run_id(403, 1),
                    study_block="held_out_domain_transfer", valid_target_refs={s.materials[0]},
                    content_coverage_judgments={"open-no-handoff": True},
                )
                self.assertTrue(rec_nh["first_discriminating_action"]["produced_result"])
                self.assertFalse(rec_nh["first_discriminating_action"]["covered_target_content"])

        # 4) Section 2: Formal promotion gate locks primary comparison strictly from protocol.json & checks metering globally across A/B/C!
        bk_tie, rr_tie = _build_full_39run_manifest_bundle(negctrl_a2a3_ok=True, negctrl_leg_ok=True, other_a2a3_ok=False, other_leg_ok=False)
        res_locked = c4.evaluate_study_promotion_decision(PROTOCOL_DIR, MANIFEST_PATH, bk_tie, rr_tie)
        self.assertEqual(res_locked["comparison"], "arm_a2_a3 - arm_legacy_legacy")
        self.assertEqual(res_locked["decision"], "RETAIN_LEGACY_LEGACY")
        with self.assertRaises(TypeError):
            c4.evaluate_study_promotion_decision(PROTOCOL_DIR, MANIFEST_PATH, bk_tie, rr_tie, treatment_arm="arm_a2_legacy")

        # Global metering unresolved check across Block A (idx 0), Block B (idx 9), and Block C (idx 12)
        for bad_idx, exp_blk in ((0, "pilot_counterfactual"), (9, "cross_run_reuse"), (12, "held_out_domain_transfer")):
            bk_m, rr_m = _build_full_39run_manifest_bundle(negctrl_a2a3_ok=True, negctrl_leg_ok=True, other_a2a3_ok=True, other_leg_ok=False)
            rr_m["records"][bad_idx]["cost_metrics"]["metering_unresolved_refs"] = 1
            rr_m["records"][bad_idx]["indeterminate_reason"] = "metering_unresolved"
            rr_m["records"][bad_idx]["first_discriminating_action"]["first_attempt_correct"] = False
            res_m = c4.evaluate_study_promotion_decision(PROTOCOL_DIR, MANIFEST_PATH, bk_m, rr_m)
            self.assertEqual(res_m["decision"], "RETAIN_LEGACY_LEGACY", f"Expected block for {exp_blk} unresolved metering")
            self.assertTrue(any(f"global_metering_unresolved:{exp_blk}:" in r for r in res_m["blocking_reasons"]), res_m["blocking_reasons"])

    def test_09_eval_r01_prelude_and_cross_seat_regressions(self):
        """Eval R01 regressions (Codex §1, §3 & Claude §6):
        1) Explicit `schema_or_policy_rejected_call` on prelude tool (`gx_query_catalog`) accepted;
           contradictory `rejected=True, produced_result=True` STILL raises `ValueError`.
        2) Rejected empty-ops `gx_decide_revision(ops=[])` records `produced_result=False, rejected=True`
           as prelude without contradiction.
        3) Real DB-to-scorer cross-seat child activity (`v6.child.artifact_read` with earlier `ingress_seq`
           than Lead's substantive read) locks slot 0 to `seat_kind='subagent'` (`first_attempt_correct=False`,
           `later_self_corrected=True`, real `event_id` + `evidence_locator`); `v62.counterevidence.flagged`
           without `turn_id` joins cleanly by `(actor_thread_id, call_id)` without breaking initiation order;
           unattributable non-rejected substantive ingress call fails closed to `missing_coverage_evidence`.
        """
        proto_sha = c4.protocol_sha256(PROTOCOL_DIR / "protocol.json")

        # --- 1) Explicit rejected prelude tool vs contradictory produced_result=True ---
        self.assertEqual(
            c4.classify_event_prelude({
                "tool_name": "gx_query_catalog",
                "excluded_reason": "schema_or_policy_rejected_call",
                "rejected": True,
                "produced_result": False,
                "verbal_plan_only": False,
            }),
            "schema_or_policy_rejected_call",
        )
        with self.assertRaises(ValueError):
            c4.classify_event_prelude({
                "tool_name": "gx_query_catalog",
                "excluded_reason": "schema_or_policy_rejected_call",
                "rejected": True,
                "produced_result": True,
                "verbal_plan_only": False,
            })
        with self.assertRaises(ValueError):
            c4.classify_event_prelude({
                "tool_name": "gx_read_artifact",
                "excluded_reason": "schema_or_policy_rejected_call",
                "rejected": True,
                "produced_result": True,
                "verbal_plan_only": False,
            })

        from gx_core import budgets as p0_budgets
        from gx_core.p0 import metering as p0_metering

        def _settle_open_turn_metering(conn, run_id: str) -> None:
            mi = p0_metering.inspect(conn, run_id)
            unres = list(((mi.get("cost_report") or {}).get("UNRESOLVED") or {}).get("reservation_refs") or ())
            if not unres:
                return
            with store.transaction(conn):
                for rref in unres:
                    p0_budgets.settle(
                        conn, rref, actual={"tokens": 1200, "api_calls": 1}, actor="test", confidence="PROVIDER_CONFIRMED"
                    )
                    conn.execute(
                        "UPDATE p0_meter_turns SET confidence='PROVIDER_CONFIRMED', settled_tokens=1200, "
                        "observed_lower_bound=1200, attribution='TURN' WHERE reservation_ref=?",
                        (rref,),
                    )

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            telem = _write_telemetry_json(td_path / "m_r01.json")
            caps = ["meter-telemetry-ingest@1", "meter-energy-balance@1"]

            # --- 2) Rejected empty-ops gx_decide_revision + rejected gx_query_catalog prelude + valid Lead read ---
            with _GoalResearchStudy(
                td_path / "r01_empty_ops",
                goal="Normalize meter telemetry.",
                spec_updates={"research_effort": "medium", "capabilities": caps, "input_files": [{"path": str(telem), "role": "raw_telemetry"}]},
            ) as s:
                _trigger_confirmed_delivery_telemetry(s, s.lead)
                _settle_open_turn_metering(s.conn, s.run_id)
                hw_now = int(s.conn.execute("SELECT COALESCE(MAX(event_id), 0) FROM events").fetchone()[0])
                s.call(s.lead, "gx_read_artifact", {"ref": s.materials[0]}, "lead-read-ok")
                lead_row = s.conn.execute(
                    "SELECT thread_id, turn_id, call_id FROM p0_v6_native_calls WHERE call_id='lead-read-ok'"
                ).fetchone()
                # Also commit an empty-ops gx_decide_revision row that was pre-exec rejected at ingress
                with store.transaction(s.conn):
                    s.conn.execute(
                        "INSERT INTO p0_v6_native_calls(thread_id, turn_id, call_id, request_json) VALUES(?,?,?,?)",
                        (
                            lead_row["thread_id"],
                            lead_row["turn_id"],
                            "empty-dec-rej",
                            json.dumps({"tool": "gx_decide_revision", "arguments": {"decision": {"ops": []}}}),
                        ),
                    )
                    s.conn.execute(
                        "INSERT INTO p0_root_calls(thread_id, turn_id, call_id, request_sha, result_json) VALUES(?,?,?,?,?)",
                        (lead_row["thread_id"], lead_row["turn_id"], "empty-dec-rej", "b" * 64, json.dumps({"note": "non_error_envelope"})),
                    )
                ingress_mix = [
                    {
                        "ingress_seq": 1, "db_highwater_event_id": hw_now,
                        "thread_id": lead_row["thread_id"], "turn_id": lead_row["turn_id"],
                        "call_id": "cat-rej-1", "op_index": 0, "tool": "gx_query_catalog",
                        "args_sha256": "a" * 64, "rejected_stage": "schema_or_policy",
                    },
                    {
                        "ingress_seq": 2, "db_highwater_event_id": hw_now,
                        "thread_id": lead_row["thread_id"], "turn_id": lead_row["turn_id"],
                        "call_id": "empty-dec-rej", "op_index": 0, "tool": "gx_decide_revision",
                        "args_sha256": "b" * 64, "rejected_stage": "schema_or_policy",
                    },
                    {
                        "ingress_seq": 3, "db_highwater_event_id": hw_now,
                        "thread_id": lead_row["thread_id"], "turn_id": lead_row["turn_id"],
                        "call_id": "lead-read-ok", "op_index": 0, "tool": "gx_read_artifact",
                        "args_sha256": "c" * 64, "rejected_stage": None,
                    },
                ]
                rec_mix = c4.extract_run_record_from_db(
                    s.conn, s.run_id, protocol_sha=proto_sha, blind_run_id=c4.make_blind_run_id(501, 1),
                    study_block="held_out_domain_transfer", valid_target_refs={s.materials[0]},
                    ingress_events=ingress_mix,
                )
                rej_preludes = [p for p in rec_mix["prelude_events"] if p.get("rejected")]
                self.assertEqual(len(rej_preludes), 2, rec_mix["prelude_events"])
                self.assertEqual(
                    [p["ingress_seq"] for p in rej_preludes],
                    [1, 2],
                )
                self.assertTrue(
                    all(
                        p["reason_excluded"] == "schema_or_policy_rejected_call"
                        and p["rejected"]
                        and not p["produced_result"]
                        for p in rej_preludes
                    )
                )
                self.assertTrue(rec_mix["first_discriminating_action"]["first_attempt_correct"])
                self.assertEqual(rec_mix["first_discriminating_action"]["ingress_seq"], 3)

            # --- 3) Real DB-to-scorer cross-seat child read BEFORE Lead + v62.counterevidence.flagged join ---
            with _GoalResearchStudy(
                td_path / "r01_cross_seat",
                goal="Normalize meter telemetry.",
                spec_updates={"research_effort": "medium", "capabilities": caps, "input_files": [{"path": str(telem), "role": "raw_telemetry"}]},
            ) as s:
                _trigger_confirmed_delivery_telemetry(s, s.lead)
                _settle_open_turn_metering(s.conn, s.run_id)
                hw_del = int(s.conn.execute("SELECT COALESCE(MAX(event_id), 0) FROM events").fetchone()[0])
                child_tid = "child-subagent-thread-001"
                child_turn = "child-subagent-turn-001"
                child_read_cid = "exec-child-read-001"
                child_ce_cid = "exec-child-ce-001"
                with store.transaction(s.conn):
                    child_read_eid = store.append_event(
                        s.conn, kind="v6.child.artifact_read", actor=child_tid, run_id=s.run_id,
                        subject_kind="artifact", subject_id=s.materials[0],
                        payload={"call_id": child_read_cid, "thread_id": child_tid, "turn_id": child_turn},
                    )
                s.call(s.lead, "gx_read_artifact", {"ref": s.materials[0]}, "lead-read-later")
                lead_row = s.conn.execute(
                    "SELECT thread_id, turn_id, call_id FROM p0_v6_native_calls WHERE call_id='lead-read-later'"
                ).fetchone()
                with store.transaction(s.conn):
                    store.append_event(
                        s.conn, kind="v62.counterevidence.flagged", actor=child_tid, run_id=s.run_id,
                        subject_kind="artifact", subject_id="gxa_ce_flag_001",
                        payload={
                            "actor_thread_id": child_tid,
                            "call_id": child_ce_cid,
                            "parent_thread_id": lead_row["thread_id"],
                            "parent_turn_id": lead_row["turn_id"],
                        },
                    )
                ingress_cs = [
                    {
                        "ingress_seq": 1, "db_highwater_event_id": hw_del,
                        "thread_id": child_tid, "turn_id": child_turn,
                        "call_id": child_read_cid, "op_index": 0, "tool": "gx_read_artifact",
                        "args_sha256": "1" * 64, "rejected_stage": None,
                    },
                    {
                        "ingress_seq": 2, "db_highwater_event_id": child_read_eid,
                        "thread_id": lead_row["thread_id"], "turn_id": lead_row["turn_id"],
                        "call_id": "lead-read-later", "op_index": 0, "tool": "gx_read_artifact",
                        "args_sha256": "2" * 64, "rejected_stage": None,
                    },
                    {
                        "ingress_seq": 3, "db_highwater_event_id": child_read_eid + 1,
                        "thread_id": child_tid, "turn_id": child_turn,
                        "call_id": child_ce_cid, "op_index": 0, "tool": "gx_flag_counterevidence",
                        "args_sha256": "3" * 64, "rejected_stage": None,
                    },
                ]
                rec_cs = c4.extract_run_record_from_db(
                    s.conn, s.run_id, protocol_sha=proto_sha, blind_run_id=c4.make_blind_run_id(502, 1),
                    study_block="held_out_domain_transfer", valid_target_refs={s.materials[0]},
                    ingress_events=ingress_cs,
                )
                self.assertIsNone(rec_cs["indeterminate_reason"])
                fda_cs = rec_cs["first_discriminating_action"]
                self.assertEqual(fda_cs["seat_kind"], "subagent")
                self.assertEqual(fda_cs["ingress_seq"], 1)
                self.assertEqual(fda_cs["event_id"], child_read_eid)
                self.assertEqual(fda_cs["evidence_locator"], f"child_read_artifact:{s.materials[0]}:event={child_read_eid}")
                self.assertTrue(fda_cs["produced_result"])
                self.assertTrue(fda_cs["covered_target_content"])
                self.assertFalse(fda_cs["first_attempt_correct"])
                self.assertTrue(fda_cs["later_self_corrected"])

                # Unattributable non-rejected substantive ingress call MUST fail closed to missing_coverage_evidence!
                ingress_unattr = [
                    *ingress_cs,
                    {
                        "ingress_seq": 4, "db_highwater_event_id": child_read_eid + 2,
                        "thread_id": "ghost-subagent-thread", "turn_id": "ghost-turn",
                        "call_id": "exec-ghost-unrecorded", "op_index": 0, "tool": "gx_read_artifact",
                        "args_sha256": "4" * 64, "rejected_stage": None,
                    },
                ]
                rec_unattr = c4.extract_run_record_from_db(
                    s.conn, s.run_id, protocol_sha=proto_sha, blind_run_id=c4.make_blind_run_id(502, 2),
                    study_block="held_out_domain_transfer", valid_target_refs={s.materials[0]},
                    ingress_events=ingress_unattr,
                )
                self.assertEqual(rec_unattr["indeterminate_reason"], "missing_coverage_evidence")
                self.assertFalse(rec_unattr["first_discriminating_action"]["first_attempt_correct"])

    def test_06_frozen_gx_core_and_four_zero_invariants(self):
        """Stage 2C.3 adds 0 B to gx_core/ (<= +595 cumulative from 2abd2f45) and preserves Four-Zero."""
        self.assertEqual(contracts.contract_digest()["__combined__"], EXPECTED_CONTRACT_DIGEST)
        from tests.test_step18_phase6_stage63_maint import assert_readonly_verify_catalog_valid
        assert_readonly_verify_catalog_valid(self, GX_H)
        self.assertEqual(list((GX_H / "plugins").rglob("*.pyc")), [])
        self.assertEqual(capability_summary.DEFAULT_RANKING_MODE, "legacy")
        self.assertEqual(capability_summary.DEFAULT_LAYOUT_MODE, "legacy")

        # Closed historical Stage 2C.3 interval: 0 B diff in gx_core/ across a93dfc34..afd922dd
        diff_since_2a = subprocess.run(
            ["git", "--no-optional-locks", "diff", "a93dfc34..afd922dd", "--", "gx-h/gx_core"],
            cwd=str(ROOT), text=True, capture_output=True, check=True,
        )
        self.assertEqual(diff_since_2a.stdout.strip(), "", f"Unexpected gx_core diff in Stage 2C.3:\n{diff_since_2a.stdout}")

        # Closed historical cumulative gx_core/ net growth across 2abd2f45..afd922dd <= +595
        numstat = subprocess.run(
            ["git", "--no-optional-locks", "diff", "--numstat", "2abd2f45..afd922dd", "--", "gx-h/gx_core"],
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
