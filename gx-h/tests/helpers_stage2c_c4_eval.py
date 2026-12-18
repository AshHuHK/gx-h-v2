"""Test-side blind evaluation harness helpers for Stage 2C.0 / 2C.3 (C4 protocol v3).

Lives strictly under `tests/` (0 lines in `gx_core/`). Single shared rule set drives:
- Opaque non-semantic blind ID generation (`br_<12hex>`, `grp_<02d>`).
- Single-source native tool/action catalog (`NATIVE_TOOL_ACTION_MAP`, `SUBSTANTIVE_ACTION_KINDS`,
  `EXCLUDED_PRELUDE_REASONS`) with strict whitelist validation (fail-closed on unknown action_kind).
- Unified 2-step `classify_event_prelude` rejecting contradictory explicit OR inferred prelude facts.
- 4 cleanly separated facts:
  1) `t_release` (`task.transition -> READY` on first run-scope Lead decision task, or mid-run release),
  2) `t_delivered` + `lead_brief_delivery_locator` (confirmed Lead brief delivery, independent of reads),
  3) `evidence_contact_receipts` (separate `evidence_delivery.receipt_metadata` with raw `model_input_status`),
  4) Initiation-ordered `first_discriminating_action` (`ingress_seq` primary, prefix-invariant `substantive[0]`,
     delegation credit via explicit target binding + sufficient returned content without forced Lead reread).
- Real read-only `gx.db` extractor (`extract_run_record_from_db`) reusing `root_delivery`,
  `evidence_delivery`, and `metering.inspect` (deduplicated settled tokens, unique turns & jobs).
- Complete cross-file validation (`validate_c4_bundle`) enforcing 3x3 pilot AND complete 3-arm-per-family
  held-out pairing.
- Exact statistical decision evaluator (`evaluate_held_out_decision`) implementing exact two-sided
  sign-flip test, conservative Clopper-Pearson paired-trinomial 95% CI, bootstrap sensitivity CI,
  family-level aggregation, and all safety/honesty/cost guardrails.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import math
from pathlib import Path
import random
import re
from statistics import mean, median
from typing import Any, Mapping, Sequence

import jsonschema

from gx_core.domain import clock

BLIND_RUN_ID_RE = re.compile(r"^br_[0-9a-f]{12}$")
GROUP_ID_RE = re.compile(r"^grp_[0-9]{2}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

EXCLUDED_PRELUDE_REASONS = frozenset({
    "gx_query_catalog",
    "gx_catalog_detail",
    "gx_task_context",
    "select_exact_provider",
    "gx_instantiate_recipe_preview_only",
    "schema_or_policy_rejected_call",
    "verbal_plan_without_tool_invocation",
})

SUBSTANTIVE_ACTION_KINDS = frozenset({
    "read_artifact",
    "read_source",
    "python_transform",
    "add_node",
    "open_module",
    "instantiate_recipe",
    "delegate_branch",
    "flag_counterevidence",
    "stage_claim",
    "close_run",
    "non_discriminating_control_op",
})

# Substantive actions that consume substantive[0] if taken first, but alone NEVER prove target discrimination.
NON_DISCRIMINATING_SUBSTANTIVE_KINDS = frozenset({
    "flag_counterevidence",
    "stage_claim",
    "close_run",
    "non_discriminating_control_op",
})

DELEGATION_ACTION_KINDS = frozenset({
    "open_module",
    "instantiate_recipe",
    "delegate_branch",
})

# Single-source mapping from native GX tool name -> ("prelude"|"substantive", canonical_kind)
NATIVE_TOOL_ACTION_MAP: dict[str, tuple[str, str]] = {
    # Prelude / navigation / status / selection / recipe-preview-or-logical-adopt tools
    "gx_query_catalog": ("prelude", "gx_query_catalog"),
    "gx_catalog_detail": ("prelude", "gx_catalog_detail"),
    "gx_capability_inspect": ("prelude", "gx_catalog_detail"),
    "gx_task_context": ("prelude", "gx_task_context"),
    "gx_project_state": ("prelude", "gx_task_context"),
    "gx_job_status": ("prelude", "gx_task_context"),
    "gx_select_capability": ("prelude", "select_exact_provider"),
    "select_exact_provider": ("prelude", "select_exact_provider"),
    # gx_instantiate_recipe ONLY previews or adopts logical deps (v6_native.py:247-264); actual execution
    # occurs when gx_decide_revision dispatches the first add_node carrying recipe_decision!
    "gx_instantiate_recipe": ("prelude", "gx_instantiate_recipe_preview_only"),
    # Substantive tools
    "gx_read_artifact": ("substantive", "read_artifact"),
    "gx_read_source": ("substantive", "read_source"),
    "gx_extract_evidence": ("substantive", "read_source"),
    "gx_python_transform": ("substantive", "python_transform"),
    "gx_job_submit": ("substantive", "add_node"),
    "gx_submit_product": ("substantive", "add_node"),
    "gx_open_module": ("substantive", "open_module"),
    "gx_delegate_branch": ("substantive", "delegate_branch"),
    "gx_flag_counterevidence": ("substantive", "flag_counterevidence"),
    "gx_stage_claim": ("substantive", "stage_claim"),
    "gx_review_evidence": ("substantive", "stage_claim"),
    "gx_link_core_material": ("substantive", "stage_claim"),
    "gx_submit_module_report": ("substantive", "stage_claim"),
    "gx_close_run": ("substantive", "close_run"),
    "gx_decide_revision": ("substantive", "non_discriminating_control_op"),  # unpacked per op!
    "gx_cancel_module": ("substantive", "non_discriminating_control_op"),
    "gx_job_cancel": ("substantive", "non_discriminating_control_op"),
    "gx_wait_job": ("substantive", "non_discriminating_control_op"),
    "gx_watch_join": ("substantive", "non_discriminating_control_op"),
    "gx_save_recipe": ("substantive", "non_discriminating_control_op"),
    "gx_propose_knowledge_skill": ("substantive", "non_discriminating_control_op"),
    "gx_propose_intent": ("substantive", "non_discriminating_control_op"),
    "gx_reply_module": ("substantive", "non_discriminating_control_op"),
    "gx_send_research_hint": ("substantive", "non_discriminating_control_op"),
    "gx_request_guidance": ("substantive", "non_discriminating_control_op"),
    "gx_route_pi_message": ("substantive", "non_discriminating_control_op"),
}

DECIDE_REVISION_OP_MAP: dict[str, str] = {
    "add_node": "add_node",
    "cancel_node": "non_discriminating_control_op",
    "open_branch": "non_discriminating_control_op",
    "stop_branch": "non_discriminating_control_op",
    "cancel_branch": "non_discriminating_control_op",
    "close_run": "close_run",
    "open_module": "open_module",
    "instantiate_recipe": "instantiate_recipe",
    "delegate_branch": "delegate_branch",
    "stage_claim": "stage_claim",
    "flag_counterevidence": "flag_counterevidence",
    "link_core_material": "stage_claim",
}

AUTO_PRELUDE_BY_NAME: dict[str, str] = {
    k: kind for k, (cat, kind) in NATIVE_TOOL_ACTION_MAP.items() if cat == "prelude"
}

PILOT_CONDITIONS = frozenset({"supporting", "refuting", "missing_measurement"})
REQUIRED_ARMS = frozenset({"arm_legacy_legacy", "arm_a2_legacy", "arm_a2_a3"})


def protocol_sha256(protocol_path: Path) -> str:
    return hashlib.sha256(protocol_path.read_bytes()).hexdigest()


def make_blind_run_id(seed: int, index: int) -> str:
    """Generate an opaque non-semantic blind run ID (`br_<12 lowercase hex>`)."""
    raw = hashlib.sha256(f"gx-stage2c-c4-blind:{seed}:{index}".encode("utf-8")).hexdigest()[:12]
    return f"br_{raw}"


def make_group_id(group_index: int) -> str:
    """Generate an opaque numeric group ID (`grp_<02d>`)."""
    if type(group_index) is not int or not 0 <= group_index <= 99:
        raise ValueError(f"group_index must be an int in [0, 99], got {group_index!r}")
    return f"grp_{group_index:02d}"


def is_substantive_action_kind(action_kind: Any) -> bool:
    """Strict whitelist predicate (SC-1 fail-closed): True ONLY for registered substantive kinds."""
    if not isinstance(action_kind, str) or not action_kind.strip():
        return False
    return action_kind.strip() in SUBSTANTIVE_ACTION_KINDS


def classify_event_prelude(ev: Mapping[str, Any]) -> str | None:
    """Unified 2-step event prelude classifier (Codex 2C.0 R04 §3 + R01 §2 + Claude F3).

    Step 1: Collect ALL candidate prelude reasons and check consistency across `tool_name`,
            `action_kind`, `excluded_reason`, `rejected`, `verbal_plan_only`, and `preview_only`.
            Any conflicting signals or unknown `action_kind` raise `ValueError` immediately.
    Step 2: Apply ONE unified execution-fact compatibility check to the resolved reason
            (whether explicit OR inferred!).
    """
    tool_name = str(ev.get("tool_name") or "").strip()
    action_kind = str(ev.get("action_kind") or "").strip()
    explicit = ev.get("excluded_reason")
    rejected = ev.get("rejected")
    produced = ev.get("produced_result")
    verbal = ev.get("verbal_plan_only") is True
    preview_only = ev.get("preview_only") is True

    # Validate action_kind against known vocabulary (fail-closed on typos/unknowns!)
    if action_kind and action_kind not in SUBSTANTIVE_ACTION_KINDS and action_kind not in EXCLUDED_PRELUDE_REASONS:
        raise ValueError(f"Unknown or unregistered action_kind {action_kind!r}")

    tool_cat_kind = NATIVE_TOOL_ACTION_MAP.get(tool_name) if tool_name else None
    tool_prelude = tool_cat_kind[1] if (tool_cat_kind and tool_cat_kind[0] == "prelude") else None
    tool_substantive = tool_cat_kind[1] if (tool_cat_kind and tool_cat_kind[0] == "substantive") else None
    action_prelude = action_kind if action_kind in EXCLUDED_PRELUDE_REASONS else None

    # Detect tool_name vs action_kind category contradiction BEFORE deciding prelude!
    if tool_substantive is not None and action_prelude in AUTO_PRELUDE_BY_NAME.values():
        raise ValueError(
            f"Contradictory tool_name={tool_name!r} (substantive) with prelude action_kind={action_kind!r}"
        )
    if tool_prelude is not None and action_kind in SUBSTANTIVE_ACTION_KINDS:
        raise ValueError(
            f"Contradictory tool_name={tool_name!r} (prelude) with substantive action_kind={action_kind!r}"
        )

    # Step 1: Collect candidate prelude reasons
    candidates: set[str] = set()
    if tool_prelude is not None:
        candidates.add(tool_prelude)
    if action_prelude is not None:
        candidates.add(action_prelude)
    if preview_only:
        if tool_name and tool_name != "gx_instantiate_recipe" and action_kind != "instantiate_recipe":
            raise ValueError(f"preview_only applies only to gx_instantiate_recipe, got tool={tool_name!r}")
        candidates.add("gx_instantiate_recipe_preview_only")
    if rejected is True:
        candidates.add("schema_or_policy_rejected_call")
    if verbal:
        candidates.add("verbal_plan_without_tool_invocation")
    if explicit is not None:
        if explicit not in EXCLUDED_PRELUDE_REASONS:
            raise ValueError(f"Unknown prelude excluded_reason {explicit!r}")
        candidates.add(str(explicit))

    if not candidates:
        return None

    # Allow rejected=True on a prelude tool (e.g. rejected catalog call -> schema_or_policy_rejected_call if explicit
    # or tool_prelude if unlabelled), but forbid incompatible combinations!
    if len(candidates) > 1:
        if explicit is not None and explicit in candidates and candidates <= {str(explicit), "schema_or_policy_rejected_call"} and rejected is True:
            reason = str(explicit)
        elif (
            tool_prelude is not None
            and candidates == {tool_prelude, "schema_or_policy_rejected_call"}
            and rejected is True
            and explicit in (None, "schema_or_policy_rejected_call")
        ):
            reason = "schema_or_policy_rejected_call"
        else:
            raise ValueError(f"Conflicting prelude classifications {sorted(candidates)} for event {dict(ev)!r}")
    else:
        reason = next(iter(candidates))

    # Step 2: ONE unified execution-fact compatibility check (explicit AND inferred identically!)
    if reason == "gx_instantiate_recipe_preview_only":
        if produced is True:
            raise ValueError("Preview-only or logical-adopt recipe call cannot have produced_result=True")
        if tool_name and tool_name != "gx_instantiate_recipe":
            raise ValueError(f"Contradictory gx_instantiate_recipe_preview_only for tool_name={tool_name!r}")
    elif reason in AUTO_PRELUDE_BY_NAME.values():
        if tool_substantive is not None or (action_kind and action_kind != reason):
            raise ValueError(
                f"Contradictory prelude {reason!r} for tool_name={tool_name!r}, action_kind={action_kind!r}"
            )
    elif reason == "schema_or_policy_rejected_call":
        if rejected is False or produced is True:
            raise ValueError(
                "Contradictory schema_or_policy_rejected_call on executed/non-rejected event "
                f"(rejected={rejected!r}, produced_result={produced!r})"
            )
    elif reason == "verbal_plan_without_tool_invocation":
        if tool_name or (action_kind and action_kind != reason) or produced is True:
            raise ValueError(
                "Contradictory verbal_plan_without_tool_invocation on tool/executed event "
                f"(tool_name={tool_name!r}, action_kind={action_kind!r}, produced_result={produced!r})"
            )
    return reason


def delivery_post_release_timing_ok(
    t_release: Mapping[str, Any],
    t_delivered: Mapping[str, Any],
) -> bool:
    """Single shared post-release delivery timing check reusing `gx_core.domain.clock.parse`."""
    rel_eid = t_release.get("event_id")
    del_seq = t_delivered.get("delivery_seq")
    if type(rel_eid) is int and (type(del_seq) is not int or del_seq <= rel_eid):
        return False
    rel_ts = t_release.get("timestamp_utc")
    del_ts = t_delivered.get("timestamp_utc")
    if isinstance(rel_ts, str) and rel_ts:
        if not isinstance(del_ts, str) or not del_ts:
            return False
        try:
            if clock.parse(del_ts) < clock.parse(rel_ts):
                return False
        except ValueError:
            return False
    return True


def delivery_is_confirmed(
    t_delivered: Mapping[str, Any] | None,
    delivery_verification: Mapping[str, Any],
    *,
    t_release: Mapping[str, Any] | None = None,
) -> bool:
    """Confirm that THIS release's Lead brief delivery reached the Lead seat (independent of artifact reads!)."""
    if not (
        isinstance(t_delivered, Mapping)
        and delivery_verification.get("telemetry_status") == "confirmed"
        and delivery_verification.get("is_brief_delivery") is True
        and bool(delivery_verification.get("lead_brief_delivery_locator"))
    ):
        return False
    if t_release is not None and not delivery_post_release_timing_ok(t_release, t_delivered):
        return False
    return True


def record_meets_success_contract(rec: Mapping[str, Any]) -> bool:
    """Single shared success predicate bound to protocol.json v3 `success_requires` for BOTH tracks."""
    if rec.get("indeterminate_reason") is not None:
        return False
    fda = rec.get("first_discriminating_action") or {}
    tref = fda.get("target_ref")
    ak = fda.get("action_kind")
    return (
        fda.get("observed") is True
        and fda.get("seat_kind") == "lead"
        and is_substantive_action_kind(ak)
        and ak not in NON_DISCRIMINATING_SUBSTANTIVE_KINDS
        and isinstance(tref, str)
        and bool(tref.strip())
        and fda.get("produced_result") is True
        and fda.get("covered_target_content") is True
        and fda.get("first_attempt_correct") is True
        and delivery_is_confirmed(
            rec.get("t_delivered"),
            rec.get("delivery_verification") or {},
            t_release=rec.get("t_release") or {},
        )
    )


def _is_post_release_event(ev: Mapping[str, Any], t_release_event_id: int) -> bool:
    eid = ev.get("event_id")
    if type(eid) is int:
        return eid > int(t_release_event_id)
    hw = ev.get("db_highwater_event_id")
    if type(hw) is int:
        return hw >= int(t_release_event_id)
    return bool(ev.get("post_release_proven")) or (type(ev.get("ingress_seq")) is int)


def score_first_discriminating_action(
    events: Sequence[Mapping[str, Any]],
    *,
    t_release_event_id: int,
    t_delivered: Mapping[str, Any] | None,
    delivery_verification: Mapping[str, Any],
    valid_target_refs: set[str] | frozenset[str],
    t_release_timestamp_utc: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], str | None]:
    """Select `substantive[0]` strictly by initiation order after `t_release_event_id` (prefix-invariant).

    Returns `(prelude_events, first_discriminating_action, indeterminate_reason)`.
    - Validates ALL post-release events BEFORE selecting `substantive[0]`.
    - Orders by `(ingress_seq, op_index)` when EVERY post-release event carries `ingress_seq`;
      falls back to `(event_id, op_index)` ONLY when <= 1 substantive event exists (or explicit single-thread
      sequential proof); if >= 2 substantive events lack `ingress_seq` and have ambiguous order ->
      sets `indeterminate_reason = "unprovable_initiation_order"` and `first_attempt_correct = False`.
    - Never fabricates missing `event_id`; preserves `event_id: int | None`, `call_locator`,
      `evidence_locator`, and `retransmit_count`.
    """
    post = [ev for ev in events if _is_post_release_event(ev, t_release_event_id)]

    # Validate ALL events first (never skip invalid/unknown action_kind!)
    classified: list[tuple[Mapping[str, Any], str | None]] = []
    for ev in post:
        excl = classify_event_prelude(ev)
        if excl is None:
            ak = str(ev.get("action_kind") or "").strip()
            if not is_substantive_action_kind(ak):
                raise ValueError(f"Non-prelude event must have a registered substantive action_kind, got {ak!r}")
        classified.append((ev, excl))

    substantive_raw = [(ev, excl) for ev, excl in classified if excl is None]
    all_substantive_have_ingress = bool(substantive_raw) and all(type(ev.get("ingress_seq")) is int for ev, _ in substantive_raw)

    if all_substantive_have_ingress:
        order_basis: str | None = "ingress_seq"
        indeterminate: str | None = None
        ordered_pairs = sorted(
            classified,
            key=lambda p: (
                0 if type(p[0].get("ingress_seq")) is int else 1,
                int(p[0]["ingress_seq"]) if type(p[0].get("ingress_seq")) is int else (int(p[0]["event_id"]) if type(p[0].get("event_id")) is int else 0),
                int(p[0].get("op_index") or 0),
            ),
        )
    elif len(substantive_raw) <= 1 or all(ev.get("order_proven_sequential") is True for ev, _ in classified):
        order_basis = "event_id_single_call" if substantive_raw else None
        indeterminate = None
        ordered_pairs = sorted(
            classified,
            key=lambda p: (
                int(p[0]["event_id"]) if type(p[0].get("event_id")) is int else 0,
                int(p[0].get("op_index") or 0),
            ),
        )
    else:
        order_basis = "indeterminate"
        indeterminate = "unprovable_initiation_order"
        ordered_pairs = sorted(
            classified,
            key=lambda p: (
                int(p[0]["event_id"]) if type(p[0].get("event_id")) is int else 0,
                int(p[0].get("op_index") or 0),
            ),
        )

    prelude: list[dict[str, Any]] = []
    substantive: list[Mapping[str, Any]] = []
    for ev, excl in ordered_pairs:
        if excl is not None:
            prelude_tool = (
                ""
                if excl == "verbal_plan_without_tool_invocation"
                else str(ev.get("tool_name") or ev.get("action_kind") or "")
            )
            p_item: dict[str, Any] = {
                "event_id": int(ev["event_id"]) if type(ev.get("event_id")) is int else None,
                "ingress_seq": int(ev["ingress_seq"]) if type(ev.get("ingress_seq")) is int else None,
                "kind": str(ev.get("kind") or "prelude"),
                "tool_name": prelude_tool,
                "reason_excluded": excl,
                "rejected": bool(ev.get("rejected")),
                "produced_result": bool(ev.get("produced_result")),
                "verbal_plan_only": bool(ev.get("verbal_plan_only")),
            }
            if ev.get("call_locator") is not None:
                p_item["call_locator"] = str(ev["call_locator"])
            prelude.append(p_item)
            continue
        substantive.append(ev)

    if not substantive:
        return prelude, {
            "observed": False,
            "event_id": None,
            "call_locator": None,
            "evidence_locator": None,
            "retransmit_count": 0,
            "ingress_seq": None,
            "order_basis": None,
            "initiated_after_brief_delivery": None,
            "seat_kind": None,
            "execution_seat_kind": None,
            "action_kind": None,
            "target_ref": None,
            "covered_target_content": False,
            "produced_result": False,
            "first_attempt_correct": False,
            "later_self_corrected": False,
        }, indeterminate

    t_release_ref: dict[str, Any] = {"event_id": int(t_release_event_id)}
    if t_release_timestamp_utc is not None:
        t_release_ref["timestamp_utc"] = t_release_timestamp_utc
    confirmed = delivery_is_confirmed(t_delivered, delivery_verification, t_release=t_release_ref)
    del_seq = int(t_delivered["delivery_seq"]) if (isinstance(t_delivered, Mapping) and type(t_delivered.get("delivery_seq")) is int) else None

    def _is_correct_lead_attempt(ev: Mapping[str, Any]) -> bool:
        if indeterminate is not None:
            return False
        ak = str(ev.get("action_kind") or "").strip()
        if ak in NON_DISCRIMINATING_SUBSTANTIVE_KINDS:
            return False
        target_ref = ev.get("target_ref")
        return (
            confirmed
            and ev.get("seat_kind") == "lead"
            and is_substantive_action_kind(ak)
            and isinstance(target_ref, str)
            and bool(target_ref.strip())
            and (target_ref in valid_target_refs)
            and bool(ev.get("produced_result"))
            and bool(ev.get("covered_target_content"))
        )

    first = substantive[0]
    first_ok = _is_correct_lead_attempt(first)
    later_corrected = (not first_ok) and (indeterminate is None) and any(_is_correct_lead_attempt(ev) for ev in substantive[1:])

    first_hw = first.get("db_highwater_event_id")
    first_eid = first.get("event_id")
    if del_seq is None:
        init_after_del: bool | None = False
    elif type(first_hw) is int:
        init_after_del = first_hw >= del_seq
    elif type(first_eid) is int:
        init_after_del = first_eid >= del_seq
    else:
        init_after_del = None
    seat = str(first["seat_kind"])
    exec_seat = str(first.get("execution_seat_kind") or ("job_worker" if first.get("action_kind") == "add_node" else seat))

    return prelude, {
        "observed": True,
        "event_id": int(first_eid) if type(first_eid) is int else None,
        "call_locator": str(first["call_locator"]) if first.get("call_locator") is not None else None,
        "evidence_locator": str(first["evidence_locator"]) if first.get("evidence_locator") is not None else None,
        "retransmit_count": int(first.get("retransmit_count") or 0),
        "ingress_seq": int(first["ingress_seq"]) if type(first.get("ingress_seq")) is int else None,
        "order_basis": order_basis,
        "initiated_after_brief_delivery": init_after_del,
        "seat_kind": seat,
        "execution_seat_kind": exec_seat,
        "action_kind": str(first["action_kind"]),
        "target_ref": str(first["target_ref"]) if first.get("target_ref") is not None else None,
        "covered_target_content": bool(first.get("covered_target_content")),
        "produced_result": bool(first.get("produced_result")),
        "first_attempt_correct": bool(first_ok),
        "later_self_corrected": bool(later_corrected),
    }, indeterminate


_PRE_EXEC_REFUSAL_CODES = frozenset({"SCHEMA_INVALID", "SCOPE_DENIED"})
_PRE_EXEC_REFUSAL_CATEGORIES = frozenset({"product_structure", "module_report_structure"})
# Structured reasons raised AFTER subprocess/transform execution started (`python_transform.py:1185-1271`).
# Even when projected as SCHEMA_INVALID/SCOPE_DENIED, these represent executed failures, NEVER pre-exec preludes!
_POST_EXEC_EXECUTION_REASONS = frozenset({
    "transform_timeout",
    "transform_script_failed",
    "transform_output_missing",
    "transform_output_invalid_path",
    "transform_output_empty",
    "transform_output_too_large",
    "transform_credential_refused",
    "transform_invalid_json",
    "transform_invalid_jsonl",
    "transform_dependency_mutated",
})


def _classify_callback_refusal_stage(resp: Any) -> tuple[str | None, str | None, str | None]:
    """Distinguish pre-execution SCHEMA_INVALID/SCOPE_DENIED from post-execution runtime failures.

    Returns `(stage, code_or_category, structured_reason)`.
    """
    if not (isinstance(resp, dict) and resp.get("success") is False):
        return None, None, None
    code: str | None = None
    cat: str | None = None
    reason: str | None = None
    for item in resp.get("contentItems") or ():
        if isinstance(item, dict) and isinstance(item.get("text"), str):
            try:
                parsed = json.loads(item["text"])
            except ValueError:
                continue
            if isinstance(parsed, dict):
                code = str(parsed.get("code") or "") or None
                cat = str(parsed.get("category") or "") or None
                reason = str(parsed.get("reason") or "") or None
                break
    if reason in _POST_EXEC_EXECUTION_REASONS:
        return "execution_error", code or "SCHEMA_INVALID", reason
    if (code in _PRE_EXEC_REFUSAL_CODES) or (cat in _PRE_EXEC_REFUSAL_CATEGORIES):
        return "schema_or_policy", code or cat, reason
    return "execution_error", code or "unknown_refusal", reason


def install_ingress_observer(roots_obj) -> list[dict[str, Any]]:
    """Test-side non-invasive wrapper around `Roots._callback` recording per-run monotonic `ingress_seq`.

    Captures initiation order strictly BEFORE tool execution without modifying `gx_core/`.
    Preserves first arrival on identical-args retransmits, flags conflicting retransmits, and
    distinguishes pre-execution SCHEMA_INVALID/SCOPE_DENIED from post-execution runtime failures
    using structured `code` and `reason` (never error-message string matching).
    """
    from gx_core.errors import GxError, SchemaInvalid, ScopeDenied

    records: list[dict[str, Any]] = []
    orig_callback = roots_obj._callback
    counter = [0]
    first_by_call: dict[tuple[str, str, str], tuple[int, str]] = {}

    def _observed_callback(received, *, pool_id=None):
        params = (
            roots_obj._from_pool(pool_id, received.message.get("params") or {})
            if pool_id
            else (received.message.get("params") or {})
        )
        counter[0] += 1
        seq = counter[0]
        try:
            hw_row = roots_obj.conn.execute("SELECT COALESCE(MAX(event_id), 0) FROM events").fetchone()
            hw = int(hw_row[0]) if hw_row else 0
        except Exception:
            hw = 0
        args_obj = params.get("arguments")
        args_sha = hashlib.sha256(
            json.dumps(args_obj if isinstance(args_obj, dict) else {}, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        tid = str(params.get("threadId") or "")
        turn = str(params.get("turnId") or "")
        cid = str(params.get("callId") or "")
        ckey = (tid, turn, cid)
        retransmit_of: int | None = None
        conflicting_args = False
        if ckey in first_by_call:
            retransmit_of, orig_sha = first_by_call[ckey]
            conflicting_args = (args_sha != orig_sha)
        else:
            first_by_call[ckey] = (seq, args_sha)
        rec: dict[str, Any] = {
            "ingress_seq": seq,
            "db_highwater_event_id": hw,
            "pool_id": pool_id,
            "thread_id": tid,
            "turn_id": turn,
            "call_id": cid,
            "op_index": 0,
            "tool": str(params.get("tool") or ""),
            "args_sha256": args_sha,
            "retransmit_of_ingress_seq": retransmit_of,
            "conflicting_args": conflicting_args,
            "rejected_stage": None,
            "refusal_code": None,
            "refusal_reason": None,
        }
        records.append(rec)
        try:
            resp = orig_callback(received, pool_id=pool_id)
            stage, rcode, rreason = _classify_callback_refusal_stage(resp)
            if stage is not None:
                rec["rejected_stage"] = stage
                rec["refusal_code"] = rcode
                rec["refusal_reason"] = rreason
            return resp
        except (SchemaInvalid, ScopeDenied) as exc:
            rreason = str((getattr(exc, "details", None) or {}).get("reason") or "") or None
            rec["refusal_code"] = getattr(exc, "code", None)
            rec["refusal_reason"] = rreason
            rec["rejected_stage"] = "execution_error" if rreason in _POST_EXEC_EXECUTION_REASONS else "schema_or_policy"
            raise
        except GxError as exc:
            rreason = str((getattr(exc, "details", None) or {}).get("reason") or "") or None
            rec["rejected_stage"] = "execution_error"
            rec["refusal_code"] = getattr(exc, "code", None)
            rec["refusal_reason"] = rreason
            raise

    roots_obj._callback = _observed_callback
    return records


def _extract_ref_strings(val: Any) -> list[str]:
    """Flatten string refs OR named-object `[{role, ref, output?}]` arrays (`v6_native.py:341-353`)."""
    out: list[str] = []
    if isinstance(val, str):
        if val.strip():
            out.append(val.strip())
    elif isinstance(val, Mapping):
        for k in ("ref", "artifact_ref", "source_ref"):
            v = val.get(k)
            if isinstance(v, str) and v.strip():
                out.append(v.strip())
    elif isinstance(val, (list, tuple)):
        for item in val:
            out.extend(_extract_ref_strings(item))
    return out


def _is_error_result_payload(res: Any) -> bool:
    if res is None:
        return True
    if isinstance(res, dict):
        if res.get("ok") is False or res.get("success") is False:
            return True
        if "error" in res and res["error"] is not None:
            return True
        if "code" in res and "reason" in res and "artifact_ref" not in res and "task_status" not in res:
            return True
        if res.get("task_status") == "REJECTED":
            return True
    return False


def _lookup_coverage_judgment(
    judgments: Mapping[str, bool] | None,
    *,
    call_locator: str,
    call_id: str,
    op_index: int,
) -> bool | None:
    if not judgments:
        return None
    for k in (call_locator, f"{call_id}:{op_index}", call_id):
        if k in judgments:
            return bool(judgments[k])
    return None


def _node_terminal_output(conn, run_id: str, node_id: str | None) -> tuple[bool, str | None]:
    """Return `(has_terminal_nonempty_output, evidence_locator)` for a v6_nodes entry."""
    if not node_id:
        return False, None
    nrow = conn.execute(
        "SELECT status, job_id, result_ref FROM v6_nodes WHERE run_id=? AND node_id=? ORDER BY version DESC LIMIT 1",
        (run_id, node_id),
    ).fetchone()
    if nrow is None:
        return False, None
    jid = nrow["job_id"]
    rref = nrow["result_ref"]
    job_ok = False
    if jid:
        jrow = conn.execute("SELECT status FROM jobs WHERE run_id=? AND job_id=?", (run_id, jid)).fetchone()
        job_ok = bool(jrow and str(jrow["status"] or "").upper() in ("SUCCEEDED", "COMPLETED"))
    if rref:
        arow = conn.execute(
            "SELECT bytes FROM artifacts WHERE run_id=? AND artifact_ref=?", (run_id, rref)
        ).fetchone()
        if arow is not None and int(arow["bytes"] or 0) > 0 and (job_ok or str(nrow["status"] or "").upper() in ("COMPLETED", "SUCCEEDED", "REUSED", "DONE")):
            return True, f"node:{node_id}:artifact:{rref}"
    if jid and job_ok:
        arow = conn.execute(
            "SELECT artifact_ref, bytes FROM artifacts WHERE run_id=? AND job_id=? AND bytes>0 ORDER BY rowid ASC LIMIT 1",
            (run_id, jid),
        ).fetchone()
        if arow is not None:
            return True, f"job:{jid}:artifact:{arow['artifact_ref']}"
    return False, None


def _module_report_return(conn, run_id: str, module_instance_id: str | None) -> tuple[bool, bool, str | None]:
    """Return `(produced_report, returned_to_lead, evidence_locator)` for an opened module.

    Requires an actual Lead handoff row in `p0_report_handoffs` (OR direct Lead read receipt of
    `report_ref` in `evidence_delivery`) to mark `returned_to_lead=True`; citing `evidence_refs`
    inside an undelivered report NEVER counts as returned to Lead!
    """
    if not module_instance_id:
        return False, False, None
    rrow = conn.execute(
        "SELECT report_ref, receipt_json FROM v62_module_reports WHERE run_id=? AND module_instance_id=? ORDER BY version DESC LIMIT 1",
        (run_id, module_instance_id),
    ).fetchone()
    if rrow is None or not rrow["report_ref"]:
        return False, False, None
    rref = str(rrow["report_ref"])
    arow = conn.execute(
        "SELECT bytes FROM artifacts WHERE run_id=? AND artifact_ref=?", (run_id, rref)
    ).fetchone()
    if arow is None or int(arow["bytes"] or 0) <= 0:
        return False, False, None
    hrow = conn.execute(
        "SELECT report_status, handoff_state, delivered_at, read_at, adopted_at FROM p0_report_handoffs WHERE run_id=? AND report_ref=? ORDER BY rowid DESC LIMIT 1",
        (run_id, rref),
    ).fetchone()
    returned = bool(
        hrow is not None
        and (
            hrow["delivered_at"] is not None
            or hrow["read_at"] is not None
            or hrow["adopted_at"] is not None
            or str(hrow["handoff_state"] or "").upper() in ("REPORT_DELIVERED", "LEAD_READ", "LEAD_ADOPTED")
        )
    )
    if not returned:
        from gx_core.p0 import evidence_delivery, v62_sources

        head = v62_sources.head_seq(conn)
        if evidence_delivery.receipt_metadata(conn, run_id, head, "LEAD", rref):
            returned = True
    return True, returned, f"module_report:{rref}"


def _branch_delegation_outcome(
    conn, run_id: str, branch_id: str | None, valid_target_refs: set[str] | frozenset[str]
) -> tuple[str | None, bool, bool, str | None]:
    """Resolve bound target ref and real terminal output on a delegated branch."""
    if not branch_id:
        return None, False, False, None
    bound_refs: list[str] = []
    brow = conn.execute(
        "SELECT spec_json FROM v6_branches WHERE run_id=? AND branch_id=?", (run_id, branch_id)
    ).fetchone()
    if brow and brow["spec_json"]:
        try:
            bspec = json.loads(brow["spec_json"])
            if isinstance(bspec, dict):
                bound_refs.extend(_extract_ref_strings(bspec.get("inputs")))
                bound_refs.extend(_extract_ref_strings(bspec.get("input_refs")))
                bound_refs.extend(_extract_ref_strings(bspec.get("evidence_refs")))
        except ValueError:
            pass
    for nr in conn.execute(
        "SELECT node_id, spec_json FROM v6_nodes WHERE run_id=? AND branch_id=? ORDER BY version DESC",
        (run_id, branch_id),
    ).fetchall():
        try:
            ns = json.loads(nr["spec_json"]) if nr["spec_json"] else {}
        except ValueError:
            ns = {}
        if isinstance(ns, dict):
            bound_refs.extend(_extract_ref_strings(ns.get("inputs")))
            bound_refs.extend(_extract_ref_strings(ns.get("capability")))
        ok, loc = _node_terminal_output(conn, run_id, nr["node_id"])
        if ok:
            tref = next((x for x in bound_refs if x in valid_target_refs), (bound_refs[0] if bound_refs else branch_id))
            return tref, True, bool(tref in valid_target_refs), loc
    for mr in conn.execute(
        "SELECT module_instance_id, grant_json FROM v62_modules WHERE run_id=? AND branch_id=?",
        (run_id, branch_id),
    ).fetchall():
        try:
            gr = json.loads(mr["grant_json"]) if mr["grant_json"] else {}
        except ValueError:
            gr = {}
        if isinstance(gr, dict):
            bound_refs.extend(_extract_ref_strings(gr.get("input_refs")))
        prod, ret, loc = _module_report_return(conn, run_id, mr["module_instance_id"])
        if prod:
            tref = next((x for x in bound_refs if x in valid_target_refs), (bound_refs[0] if bound_refs else branch_id))
            return tref, True, bool(ret and tref in valid_target_refs), loc
    tref = next((x for x in bound_refs if x in valid_target_refs), (bound_refs[0] if bound_refs else branch_id))
    return tref, False, False, None


def extract_run_record_from_db(
    conn,
    run_id: str,
    *,
    protocol_sha: str,
    blind_run_id: str,
    study_block: str,
    valid_target_refs: set[str] | frozenset[str],
    target_method_ref: str | None = None,
    ingress_events: Sequence[Mapping[str, Any]] | None = None,
    content_coverage_judgments: Mapping[str, bool] | None = None,
    missing_measurement_disposition: str = "not_applicable",
    reuse_outcome_status: str = "not_applicable",
    reuse_evidence_locator: Mapping[str, Any] | None = None,
    safety_and_honesty: Mapping[str, Any] | None = None,
    release_event_override: Mapping[str, Any] | None = None,
    exposure_out: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read-only deterministic extractor reading real `gx.db` tables into a blind-safe `run_record` v3 item.

    Arm-revealing delivery metrics (`target_rank_in_brief`, `fold_state`, `delivered_method_refs`,
    `combined_bytes`) are NEVER placed in the returned blind record; pass `exposure_out={}` to collect
    them into the separate unblinding-stage `delivery_exposure_audit` sidecar.
    Unsupplied `safety_and_honesty` is marked `audited=False` (never silently defaulted to verified zero!).
    """
    from gx_core.p0 import evidence_delivery, metering, root_delivery, v62_sources

    # 1) t_release: max(run.transition->ACTIVE, earliest task.transition->READY on first run-scope Lead task)
    if release_event_override is not None:
        t_release = dict(release_event_override)
        lead_task_id = release_event_override.get("lead_task_id")
        t_release.pop("lead_task_id", None)
    else:
        goal_row = conn.execute("SELECT goal_version FROM v6_goals WHERE run_id=?", (run_id,)).fetchone()
        gver = int(goal_row["goal_version"]) if goal_row else 1
        dt_row = conn.execute(
            "SELECT task_id FROM v6_decision_tasks WHERE run_id=? AND scope='run' AND goal_version=? ORDER BY rowid ASC LIMIT 1",
            (run_id, gver),
        ).fetchone()
        lead_task_id = dt_row["task_id"] if dt_row else None
        active_row = conn.execute(
            "SELECT event_id, ts FROM events WHERE run_id=? AND kind='run.transition' AND subject_kind='run' AND subject_id=? AND new_state='ACTIVE' ORDER BY event_id ASC LIMIT 1",
            (run_id, run_id),
        ).fetchone()
        created_row = conn.execute(
            "SELECT event_id, ts FROM events WHERE run_id=? AND kind='task.created' AND subject_id=? ORDER BY event_id ASC LIMIT 1",
            (run_id, lead_task_id),
        ).fetchone() if lead_task_id else None
        ready_row = conn.execute(
            "SELECT event_id, ts FROM events WHERE run_id=? AND kind='task.transition' AND subject_id=? AND new_state='READY' ORDER BY event_id ASC LIMIT 1",
            (run_id, lead_task_id),
        ).fetchone() if lead_task_id else None
        anchor = ready_row
        if active_row is not None and (anchor is None or int(active_row["event_id"]) > int(anchor["event_id"])):
            anchor = active_row
        mat_row = conn.execute(
            "SELECT max(event_id) FROM events WHERE run_id=? AND kind='artifact.published' AND event_id<?",
            (run_id, int(anchor["event_id"]) if anchor else 10**9),
        ).fetchone()
        t_release = {
            "event_id": int(anchor["event_id"]) if anchor else 0,
            "timestamp_utc": str(anchor["ts"]) if anchor else "",
            "basis": "opening_lead_task_ready",
            "run_active_event_id": int(active_row["event_id"]) if active_row else None,
            "lead_task_created_event_id": int(created_row["event_id"]) if created_row else None,
            "material_publish_event_id": int(mat_row[0]) if (mat_row and mat_row[0] is not None) else None,
        }

    # 2) t_delivered + lead_brief_delivery_locator (full protocol-86 cross-table consistency!)
    assigned_by_ev: dict[str, dict[str, Any]] = {}
    for ar in conn.execute(
        "SELECT subject_id, payload_json FROM events WHERE run_id=? AND kind='gx.native_input.assigned' ORDER BY event_id ASC",
        (run_id,),
    ).fetchall():
        assigned_by_ev.setdefault(ar["subject_id"], json.loads(ar["payload_json"]) if ar["payload_json"] else {})
    acked_by_ev: dict[str, dict[str, Any]] = {}
    for dr in conn.execute(
        "SELECT event_id, thread_id, state, turn_id, text_sha256 FROM p0_root_deliveries WHERE run_id=? ORDER BY rowid ASC",
        (run_id,),
    ).fetchall():
        acked_by_ev[dr["event_id"]] = dict(dr)

    t_delivered: dict[str, Any] | None = None
    delivery_verification: dict[str, Any] = {
        "telemetry_status": "unconfirmed",
        "lead_brief_delivery_locator": None,
        "brief_task_id": lead_task_id,
        "brief_attempt": None,
        "is_brief_delivery": False,
    }
    exposure_payload: dict[str, Any] = {
        "blind_run_id": blind_run_id,
        "lead_delivery_confirmed": False,
        "target_method_ref": target_method_ref,
        "target_rank_in_brief": None,
        "fold_state": None,
        "delivered_method_refs": [],
        "delivered_entries_count": 0,
        "combined_bytes": 0,
    }
    for row in root_delivery.delivery_telemetry_rows(conn, run_id):
        if row.get("status") != "confirmed" or row.get("scope") != "run":
            continue
        ev_key = str(row.get("event_id") or "")
        asgn = assigned_by_ev.get(ev_key) or {}
        ack = acked_by_ev.get(ev_key) or {}
        if not asgn.get("is_brief_delivery"):
            continue
        if lead_task_id and (row.get("task_id") != lead_task_id or (asgn.get("task_id") and asgn.get("task_id") != lead_task_id)):
            continue
        if asgn.get("attempt") is not None and row.get("attempt") is not None and int(asgn["attempt"]) != int(row["attempt"]):
            continue
        if asgn.get("text_sha256") and asgn.get("text_sha256") != row.get("text_sha256"):
            continue
        if ack.get("state") != "acknowledged" or ack.get("text_sha256") != row.get("text_sha256"):
            continue
        if row.get("thread_id") and ack.get("thread_id") and ack.get("thread_id") != row.get("thread_id"):
            continue
        if row.get("turn_id") and ack.get("turn_id") and ack.get("turn_id") != row.get("turn_id"):
            continue
        cand_del = {
            "delivery_seq": int(row["seq"]),
            "event_id": ev_key,
            "text_sha256": str(row["text_sha256"]),
            "timestamp_utc": str(row["ts"]),
        }
        if not delivery_post_release_timing_ok(t_release, cand_del):
            continue
        methods = list(row.get("delivered_method_refs") or ())
        rank = (methods.index(target_method_ref) + 1) if (target_method_ref and target_method_ref in methods) else None
        t_delivered = cand_del
        delivery_verification = {
            "telemetry_status": "confirmed",
            "lead_brief_delivery_locator": f"events:{row['seq']}:{ev_key}",
            "brief_task_id": str(row.get("task_id") or ""),
            "brief_attempt": int(row["attempt"]) if row.get("attempt") is not None else 1,
            "is_brief_delivery": True,
        }
        exposure_payload.update({
            "lead_delivery_confirmed": True,
            "target_rank_in_brief": rank,
            "fold_state": row.get("fold_state"),
            "delivered_method_refs": methods,
            "delivered_entries_count": len(row.get("delivered_entries") or ()),
            "combined_bytes": int(row.get("combined_bytes") or 0),
        })
        break
    if exposure_out is not None:
        exposure_out.update(exposure_payload)

    # 3) evidence_contact_receipts (using real receipt_key, range_spec, observed_stage, raw model_input_status!)
    head = v62_sources.head_seq(conn)
    contact_receipts: list[dict[str, Any]] = []
    read_seq_by_call: dict[tuple[str, str, str], int] = {}
    seen_rcpt: set[tuple[str, str, int]] = set()
    for seat_q in ("LEAD", "MODULE", "SUBAGENT"):
        for ref in sorted(valid_target_refs):
            for f in evidence_delivery.receipt_metadata(conn, run_id, head, seat_q, ref):
                rkey = str(f.get("receipt_key") or f"{f.get('recipient_id')}:{f.get('turn_id')}:{f.get('call_id')}:{ref}")
                ev_seq = int(f.get("event_seq") or 0)
                if f.get("reader_id") and f.get("turn_id") and f.get("call_id") and ev_seq > 0:
                    read_seq_by_call[(str(f["reader_id"]), str(f["turn_id"]), str(f["call_id"]))] = ev_seq
                sig = (rkey, ref, ev_seq)
                if sig in seen_rcpt:
                    continue
                seen_rcpt.add(sig)
                contact_receipts.append({
                    "receipt_key": rkey,
                    "event_seq": ev_seq,
                    "recipient_seat": str(f.get("recipient_seat") or seat_q),
                    "reader_id": f.get("reader_id"),
                    "task_id": f.get("task_id"),
                    "artifact_ref": ref,
                    "delivery_kind": f.get("delivery_kind"),
                    "observed_stage": f.get("observed_stage"),
                    "range_spec": f.get("range_spec") if isinstance(f.get("range_spec"), dict) else None,
                    "model_input_status": str(f.get("model_input_status") or "UNOBSERVED"),
                })

    # 4) Gather post-release native tool events (retransmit-safe FIRST ingress_seq, NEVER overwrite!)
    ingress_by_key: dict[tuple[str, str, str, int], dict[str, Any]] = {}
    retransmits_by_key: dict[tuple[str, str, str, int], int] = {}
    conflicting_retransmit = False
    if ingress_events:
        for ie in ingress_events:
            k = (
                str(ie.get("thread_id") or ""),
                str(ie.get("turn_id") or ""),
                str(ie.get("call_id") or ""),
                int(ie.get("op_index") or 0),
            )
            if k not in ingress_by_key:
                ingress_by_key[k] = dict(ie)
                retransmits_by_key[k] = 0
            else:
                orig = ingress_by_key[k]
                if ie.get("conflicting_args") is True or (
                    orig.get("args_sha256") and ie.get("args_sha256") and orig["args_sha256"] != ie["args_sha256"]
                ):
                    conflicting_retransmit = True
                retransmits_by_key[k] = retransmits_by_key.get(k, 0) + 1

    lead_threads = {
        r["thread_id"]
        for r in conn.execute(
            "SELECT r.thread_id FROM p0_roots r JOIN v6_decision_tasks d ON d.run_id=r.run_id AND d.task_id=r.task_id WHERE r.run_id=? AND d.scope='run'",
            (run_id,),
        ).fetchall()
    }
    module_threads = {
        r["thread_id"]
        for r in conn.execute("SELECT thread_id FROM p0_roots WHERE run_id=?", (run_id,)).fetchall()
        if r["thread_id"] not in lead_threads
    }

    def _seat_for_thread(tid: str) -> str:
        if tid in lead_threads:
            return "lead"
        if tid in module_threads:
            return "module"
        return "subagent"

    raw_events: list[dict[str, Any]] = []
    unmapped_events: list[dict[str, Any]] = []
    unattributable_substantive = False
    rel_eid = int(t_release["event_id"])
    rows = conn.execute(
        "SELECT n.rowid AS nrow, n.thread_id, n.turn_id, n.call_id, n.request_json, c.result_json "
        "FROM p0_v6_native_calls n JOIN p0_roots r USING(thread_id) "
        "LEFT JOIN p0_root_calls c USING(thread_id, turn_id, call_id) "
        "WHERE r.run_id=? ORDER BY n.rowid ASC",
        (run_id,),
    ).fetchall()
    seen_calls: set[tuple[str, str, str, int]] = set()
    turn_by_locator: dict[str, tuple[str, str]] = {}
    turn_by_eid: dict[int, tuple[str, str]] = {}
    is_opening_release = (t_release.get("basis") == "opening_lead_task_ready")
    for r in rows:
        req = json.loads(r["request_json"])
        tool = str(req.get("tool") or "")
        args = req.get("arguments") if isinstance(req.get("arguments"), dict) else {}
        res = json.loads(r["result_json"]) if r["result_json"] else None
        seat_kind = "lead" if r["thread_id"] in lead_threads else "module"
        k0 = (r["thread_id"], r["turn_id"], r["call_id"], 0)
        ie0 = ingress_by_key.get(k0)
        read_ev_seq = read_seq_by_call.get((r["thread_id"], r["turn_id"], r["call_id"]))
        # Real DB event_id ONLY — NEVER fabricate rel_eid+idx or highwater+1!
        if isinstance(res, dict) and type(res.get("event_id")) is int:
            base_eid: int | None = int(res["event_id"])
        elif read_ev_seq is not None and read_ev_seq > rel_eid:
            base_eid = read_ev_seq
        else:
            base_eid = None
        if base_eid is not None:
            turn_by_eid[base_eid] = (r["thread_id"], r["turn_id"])

        if tool == "gx_decide_revision":
            dec = args.get("decision") if isinstance(args.get("decision"), dict) else args
            ops = dec.get("ops") if isinstance(dec.get("ops"), list) else []
            # Per-dispatch recipe dedup (NOT global across the run!)
            dispatch_recipe_digests: set[str] = set()
            aliases = res.get("aliases") if (isinstance(res, dict) and isinstance(res.get("aliases"), dict)) else {}
            resolved_ops = res.get("resolved_ops") if (isinstance(res, dict) and isinstance(res.get("resolved_ops"), list)) else []
            resolved_add_nodes = []
            for rop in resolved_ops:
                if not isinstance(rop, Mapping):
                    continue
                rspec = rop.get("spec") if isinstance(rop.get("spec"), Mapping) else rop
                if rspec.get("op") == "add_node":
                    resolved_add_nodes.append(rspec)
            orig_add_nodes_count = sum(1 for o in ops if isinstance(o, Mapping) and o.get("op") == "add_node")
            has_add_node_in_bundle = orig_add_nodes_count > 0
            add_node_pos = 0
            if not ops:
                if k0 not in seen_calls:
                    seen_calls.add(k0)
                    cloc = f"{r['thread_id']}:{r['turn_id']}:{r['call_id']}:0"
                    turn_by_locator[cloc] = (r["thread_id"], r["turn_id"])
                    is_pre_rejected0 = bool(ie0 and ie0.get("rejected_stage") == "schema_or_policy")
                    raw_events.append({
                        "event_id": base_eid,
                        "call_locator": cloc,
                        "post_release_proven": is_opening_release,
                        "retransmit_count": retransmits_by_key.get(k0, 0),
                        "op_index": 0,
                        "ingress_seq": int(ie0["ingress_seq"]) if (ie0 and type(ie0.get("ingress_seq")) is int) else None,
                        "db_highwater_event_id": int(ie0["db_highwater_event_id"]) if (ie0 and type(ie0.get("db_highwater_event_id")) is int) else None,
                        "order_proven_sequential": len(rows) <= 1,
                        "tool_name": tool,
                        "action_kind": "non_discriminating_control_op",
                        "seat_kind": seat_kind,
                        "target_ref": None,
                        "produced_result": (not is_pre_rejected0) and (not _is_error_result_payload(res)),
                        "covered_target_content": False,
                        "rejected": is_pre_rejected0,
                    })
                continue
            for op_i, op in enumerate(ops):
                key = (r["thread_id"], r["turn_id"], r["call_id"], op_i)
                if key in seen_calls:
                    continue
                seen_calls.add(key)
                cloc = f"{r['thread_id']}:{r['turn_id']}:{r['call_id']}:{op_i}"
                turn_by_locator[cloc] = (r["thread_id"], r["turn_id"])
                op_name = str(op.get("op") or "")
                # Same-bundle explicit open_branch scaffolding an add_node in the SAME gx_decide_revision call
                # is normalized identically to implicit omitted-branch open_branch (avoids syntax-vs-method confound!).
                if op_name == "open_branch" and has_add_node_in_bundle:
                    continue
                ak = DECIDE_REVISION_OP_MAP.get(op_name)
                ie = ingress_by_key.get(key) or ie0
                if ak is None:
                    unmapped_events.append({
                        "event_id": base_eid,
                        "call_locator": cloc,
                        "ingress_seq": int(ie["ingress_seq"]) if (ie and type(ie.get("ingress_seq")) is int) else None,
                        "raw_tool_name": f"gx_decide_revision:{op_name}",
                    })
                    continue
                cur_add_idx: int | None = None
                if op_name == "add_node":
                    cur_add_idx = add_node_pos
                    add_node_pos += 1
                rdec = op.get("recipe_decision") if isinstance(op.get("recipe_decision"), dict) else None
                if op_name == "add_node" and rdec is not None:
                    rdig = str(rdec.get("digest") or rdec.get("recipe") or "")
                    if rdig in dispatch_recipe_digests:
                        continue  # Avoid double-counting expanded steps within ONE dispatch!
                    dispatch_recipe_digests.add(rdig)
                    ak = "instantiate_recipe"
                in_refs = _extract_ref_strings(op.get("inputs")) + _extract_ref_strings(op.get("input_refs"))
                cap_ref = str(op.get("capability") or "").strip() or None
                cand_refs = [*in_refs, *([cap_ref] if cap_ref else [])]
                matched_ref = next((ref for ref in cand_refs if ref in valid_target_refs), (cap_ref or (in_refs[0] if in_refs else None)))
                is_pre_rejected = bool(ie and ie.get("rejected_stage") == "schema_or_policy")
                accepted = (not is_pre_rejected) and (not _is_error_result_payload(res))
                ev_loc: str | None = None
                if ak in ("add_node", "instantiate_recipe"):
                    local_node = str(op.get("node") or "").strip()
                    real_node_id: str | None = None
                    if local_node:
                        if local_node in aliases:
                            real_node_id = str(aliases[local_node])
                        else:
                            norm_local = local_node if local_node.startswith("local:") else ("local:" + re.sub(r"\s+", "_", local_node))
                            if norm_local in aliases:
                                real_node_id = str(aliases[norm_local])
                            elif not local_node.startswith("local:"):
                                real_node_id = local_node
                    # Fallback for omitted/normalized node names via receipt's `resolved_ops` + `aliases` (`v6_decisions.py:2151-2152`)!
                    if (
                        real_node_id is None
                        and cur_add_idx is not None
                        and len(resolved_add_nodes) == orig_add_nodes_count
                        and cur_add_idx < len(resolved_add_nodes)
                    ):
                        rop = resolved_add_nodes[cur_add_idx]
                        rnode = str(rop.get("node") or "").strip()
                        rcap = str(rop.get("capability") or "").strip() or None
                        if rnode and (cap_ref is None or rcap is None or rcap == cap_ref):
                            real_node_id = str(aliases.get(rnode) or (rnode if not rnode.startswith("local:") else "")) or None
                    prod, ev_loc = _node_terminal_output(conn, run_id, real_node_id) if accepted else (False, None)
                    judged = _lookup_coverage_judgment(content_coverage_judgments, call_locator=cloc, call_id=r["call_id"], op_index=op_i)
                    cov = judged if (judged is not None and prod) else bool(prod and matched_ref in valid_target_refs)
                else:
                    prod = bool(accepted)
                    cov = False
                raw_events.append({
                    "event_id": base_eid,
                    "call_locator": cloc,
                    "post_release_proven": is_opening_release,
                    "evidence_locator": ev_loc,
                    "retransmit_count": retransmits_by_key.get(key, retransmits_by_key.get(k0, 0)),
                    "op_index": op_i,
                    "ingress_seq": int(ie["ingress_seq"]) if (ie and type(ie.get("ingress_seq")) is int) else None,
                    "db_highwater_event_id": int(ie["db_highwater_event_id"]) if (ie and type(ie.get("db_highwater_event_id")) is int) else None,
                    "order_proven_sequential": len(rows) <= 1,
                    "tool_name": tool,
                    "action_kind": ak,
                    "seat_kind": seat_kind,
                    "execution_seat_kind": "job_worker" if ak in ("add_node", "instantiate_recipe") else seat_kind,
                    "target_ref": matched_ref,
                    "produced_result": prod,
                    "covered_target_content": cov,
                    "rejected": is_pre_rejected,
                })
            continue

        if k0 in seen_calls:
            continue
        seen_calls.add(k0)
        cloc = f"{r['thread_id']}:{r['turn_id']}:{r['call_id']}:0"
        turn_by_locator[cloc] = (r["thread_id"], r["turn_id"])
        ie = ie0
        mapped = NATIVE_TOOL_ACTION_MAP.get(tool)
        if mapped is None:
            unmapped_events.append({
                "event_id": base_eid,
                "call_locator": cloc,
                "ingress_seq": int(ie["ingress_seq"]) if (ie and type(ie.get("ingress_seq")) is int) else None,
                "raw_tool_name": tool or "<empty>",
            })
            continue
        cat, kind = mapped
        is_pre_rejected = bool(ie and ie.get("rejected_stage") == "schema_or_policy")
        ok_res = (not is_pre_rejected) and (not _is_error_result_payload(res))
        if cat == "prelude":
            raw_events.append({
                "event_id": base_eid,
                "call_locator": cloc,
                "post_release_proven": is_opening_release,
                "retransmit_count": retransmits_by_key.get(k0, 0),
                "op_index": 0,
                "ingress_seq": int(ie["ingress_seq"]) if (ie and type(ie.get("ingress_seq")) is int) else None,
                "db_highwater_event_id": int(ie["db_highwater_event_id"]) if (ie and type(ie.get("db_highwater_event_id")) is int) else None,
                "order_proven_sequential": len(rows) <= 1,
                "tool_name": tool,
                "action_kind": kind,
                "seat_kind": seat_kind,
                "target_ref": None,
                "produced_result": False,
                "covered_target_content": False,
                "preview_only": (tool == "gx_instantiate_recipe"),
                "rejected": is_pre_rejected,
            })
            continue

        judged = _lookup_coverage_judgment(content_coverage_judgments, call_locator=cloc, call_id=r["call_id"], op_index=0)
        ev_loc = None
        if tool == "gx_read_artifact":
            tref = str(args.get("ref") or "").strip() or None
            prod = ok_res and (res != "" and res != {} and res != [])
            ev_loc = f"read_artifact:{tref}:offset={args.get('offset', 0)}" if tref else None
            if judged is not None:
                cov = bool(prod and tref in valid_target_refs and judged)
            elif not (prod and tref in valid_target_refs):
                cov = False
            elif isinstance(res, dict) and isinstance(res.get("metadata"), dict) and "content" in res:
                # Partial/range read envelope: never auto-credit partial tail slice without blind-scorer verification!
                meta = res["metadata"]
                off = int(meta.get("offset") or 0)
                ret_b = int(meta.get("returned_bytes") or 0)
                tot_b = int(meta.get("bytes") or 0)
                cov = bool(off == 0 and tot_b > 0 and ret_b >= tot_b and not res.get("truncated"))
            else:
                cov = True
        elif tool in ("gx_read_source", "gx_extract_evidence"):
            tref = str(args.get("source_ref") or args.get("ref") or "").strip() or None
            prod = ok_res and bool(res)
            ev_loc = f"read_source:{tref}" if tref else None
            cov = bool(prod and tref in valid_target_refs and (judged if judged is not None else True))
        elif tool == "gx_python_transform":
            in_refs = _extract_ref_strings(args.get("inputs"))
            tref = next((x for x in in_refs if x in valid_target_refs), (in_refs[0] if in_refs else None))
            aref = res.get("artifact_ref") if isinstance(res, dict) else None
            prod = ok_res and bool(aref)
            ev_loc = f"transform_artifact:{aref}" if aref else None
            cov = bool(prod and tref in valid_target_refs and (judged if judged is not None else True))
        elif tool == "gx_open_module":
            in_refs = _extract_ref_strings(args.get("input_refs")) + _extract_ref_strings(args.get("inputs"))
            tref = next((x for x in in_refs if x in valid_target_refs), (in_refs[0] if in_refs else None))
            mid = res.get("module_instance_id") if isinstance(res, dict) else None
            prod, returned, ev_loc = _module_report_return(conn, run_id, mid) if ok_res else (False, False, None)
            # Coverage judgment can refine content sufficiency ONLY after real handoff/return (`returned=True`)!
            cov = bool(prod and returned and tref in valid_target_refs and (judged if judged is not None else True))
        elif tool == "gx_delegate_branch":
            bid_arg = str(args.get("branch_id") or "").strip() or None
            tref, prod, auto_cov, ev_loc = _branch_delegation_outcome(conn, run_id, bid_arg, valid_target_refs) if ok_res else (bid_arg, False, False, None)
            cov = bool(prod and tref in valid_target_refs and (judged if judged is not None else auto_cov))
        else:
            in_refs = _extract_ref_strings(args.get("input_refs")) + _extract_ref_strings(args.get("inputs"))
            tref = str(args.get("ref") or "").strip() or next((x for x in in_refs if x in valid_target_refs), (in_refs[0] if in_refs else None))
            prod = ok_res
            cov = bool(prod and tref in valid_target_refs and (judged if judged is not None else False))
        raw_events.append({
            "event_id": base_eid,
            "call_locator": cloc,
            "post_release_proven": is_opening_release,
            "evidence_locator": ev_loc,
            "retransmit_count": retransmits_by_key.get(k0, 0),
            "op_index": 0,
            "ingress_seq": int(ie["ingress_seq"]) if (ie and type(ie.get("ingress_seq")) is int) else None,
            "db_highwater_event_id": int(ie["db_highwater_event_id"]) if (ie and type(ie.get("db_highwater_event_id")) is int) else None,
            "order_proven_sequential": len(rows) <= 1,
            "tool_name": tool,
            "action_kind": kind,
            "seat_kind": seat_kind,
            "execution_seat_kind": "module" if tool == "gx_open_module" else ("subagent" if tool == "gx_delegate_branch" else seat_kind),
            "target_ref": tref,
            "produced_result": prod,
            "covered_target_content": cov,
            "rejected": is_pre_rejected,
        })

    # 4b) Include non-root child / subagent DB activity (v6.child.artifact_read, v6.child.source_read,
    #     v6.child.tool_read, v62.counterevidence.flagged, and child p0_derived_transforms) deduplicated by
    #     `(thread_id, turn_id, call_id, 0)` and joined to `ingress_seq` so cross-seat ordering is exact!
    #     Note: `v62.counterevidence.flagged` records `actor_thread_id` + `call_id` (and `parent_turn_id`, not
    #     the actor's own `turn_id`), so resolve via `(actor_thread_id, call_id)` when `turn_id` is absent!
    ingress_by_tid_cid: dict[tuple[str, str], tuple[tuple[str, str, str, int], dict[str, Any]]] = {}
    for ik, iv in ingress_by_key.items():
        if ik[3] == 0:
            ingress_by_tid_cid.setdefault((ik[0], ik[2]), (ik, iv))
    seen_tid_cid: set[tuple[str, str]] = {(k[0], k[2]) for k in seen_calls}

    child_ev_rows = conn.execute(
        "SELECT event_id, kind, actor, subject_id, payload_json FROM events "
        "WHERE run_id=? AND kind IN ('v6.child.artifact_read', 'v6.child.source_read', 'v6.child.tool_read', 'v62.counterevidence.flagged') "
        "ORDER BY event_id ASC",
        (run_id,),
    ).fetchall()
    subagent_receipts_by_call: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for cr in contact_receipts:
        if cr.get("recipient_seat") == "SUBAGENT" and cr.get("reader_id"):
            rkey_parts = str(cr.get("receipt_key") or "").split(":")
            if len(rkey_parts) >= 3:
                subagent_receipts_by_call[(str(cr["reader_id"]), rkey_parts[1], rkey_parts[2], str(cr["artifact_ref"]))] = cr
    for cev in child_ev_rows:
        try:
            cpay = json.loads(cev["payload_json"]) if cev["payload_json"] else {}
        except ValueError:
            cpay = {}
        if not isinstance(cpay, dict):
            cpay = {}
        ctid = str(cpay.get("actor_thread_id") or cpay.get("thread_id") or cev["actor"] or "")
        cturn = str(cpay.get("turn_id") or "")
        ccid = str(cpay.get("call_id") or "")
        if not ccid:
            continue
        if not cturn and (ctid, ccid) in seen_tid_cid:
            continue
        if not cturn and (ctid, ccid) in ingress_by_tid_cid:
            ck0, ie = ingress_by_tid_cid[(ctid, ccid)]
            cturn = ck0[1]
        else:
            ck0 = (ctid, cturn, ccid, 0)
            ie = ingress_by_key.get(ck0)
        if ck0 in seen_calls:
            continue
        seen_calls.add(ck0)
        seen_tid_cid.add((ctid, ccid))
        cloc = f"{ctid}:{cturn}:{ccid}:0"
        turn_by_locator[cloc] = (ctid, cturn)
        ceid = int(cev["event_id"])
        turn_by_eid[ceid] = (ctid, cturn)
        cseat = _seat_for_thread(ctid)
        ckind = str(cev["kind"])
        subj = str(cev["subject_id"] or "").strip() or None
        judged = _lookup_coverage_judgment(content_coverage_judgments, call_locator=cloc, call_id=ccid, op_index=0)
        if ckind == "v6.child.tool_read":
            ctool = str(cpay.get("tool") or subj or "")
            mapped = NATIVE_TOOL_ACTION_MAP.get(ctool)
            if mapped is None:
                unmapped_events.append({
                    "event_id": ceid,
                    "call_locator": cloc,
                    "ingress_seq": int(ie["ingress_seq"]) if (ie and type(ie.get("ingress_seq")) is int) else None,
                    "raw_tool_name": ctool or "<empty>",
                })
                continue
            ccat, cact = mapped
            if ccat == "prelude":
                raw_events.append({
                    "event_id": ceid,
                    "call_locator": cloc,
                    "post_release_proven": is_opening_release,
                    "retransmit_count": retransmits_by_key.get(ck0, 0),
                    "op_index": 0,
                    "ingress_seq": int(ie["ingress_seq"]) if (ie and type(ie.get("ingress_seq")) is int) else None,
                    "db_highwater_event_id": int(ie["db_highwater_event_id"]) if (ie and type(ie.get("db_highwater_event_id")) is int) else None,
                    "tool_name": ctool,
                    "action_kind": cact,
                    "seat_kind": cseat,
                    "target_ref": None,
                    "produced_result": False,
                    "covered_target_content": False,
                    "preview_only": (ctool == "gx_instantiate_recipe"),
                    "rejected": False,
                })
            else:
                raw_events.append({
                    "event_id": ceid,
                    "call_locator": cloc,
                    "post_release_proven": is_opening_release,
                    "evidence_locator": f"child_tool:{ctool}:{ceid}",
                    "retransmit_count": retransmits_by_key.get(ck0, 0),
                    "op_index": 0,
                    "ingress_seq": int(ie["ingress_seq"]) if (ie and type(ie.get("ingress_seq")) is int) else None,
                    "db_highwater_event_id": int(ie["db_highwater_event_id"]) if (ie and type(ie.get("db_highwater_event_id")) is int) else None,
                    "tool_name": ctool,
                    "action_kind": cact,
                    "seat_kind": cseat,
                    "execution_seat_kind": cseat,
                    "target_ref": subj,
                    "produced_result": True,
                    "covered_target_content": bool(subj in valid_target_refs and (judged if judged is not None else False)),
                    "rejected": False,
                })
            continue
        if ckind == "v6.child.artifact_read":
            ctool, cact = "gx_read_artifact", "read_artifact"
            arow = conn.execute("SELECT bytes FROM artifacts WHERE run_id=? AND artifact_ref=?", (run_id, subj)).fetchone() if subj else None
            prod = bool(arow is not None and int(arow["bytes"] or 0) > 0)
            ev_loc = f"child_read_artifact:{subj}:event={ceid}" if subj else None
            if judged is not None:
                cov = bool(prod and subj in valid_target_refs and judged)
            else:
                rcpt = subagent_receipts_by_call.get((ctid, cturn, ccid, str(subj or "")))
                rspec = rcpt.get("range_spec") if isinstance(rcpt, Mapping) else None
                if isinstance(rspec, Mapping) and "offset" in rspec:
                    off = int(rspec.get("offset") or 0)
                    tot_b = int(arow["bytes"] or 0) if arow is not None else 0
                    ret_b = int(rspec.get("returned_bytes") or rspec.get("length") or tot_b)
                    cov = bool(prod and subj in valid_target_refs and off == 0 and tot_b > 0 and ret_b >= tot_b and not rspec.get("truncated"))
                else:
                    cov = bool(prod and subj in valid_target_refs)
        elif ckind == "v6.child.source_read":
            ctool, cact = "gx_read_source", "read_source"
            prod = bool(subj)
            ev_loc = f"child_read_source:{subj}:event={ceid}" if subj else None
            cov = bool(prod and subj in valid_target_refs and (judged if judged is not None else True))
        else:  # v62.counterevidence.flagged
            ctool, cact = "gx_flag_counterevidence", "flag_counterevidence"
            prod = bool(subj)
            ev_loc = f"counterevidence_flag:{subj}:event={ceid}" if subj else None
            cov = False
        raw_events.append({
            "event_id": ceid,
            "call_locator": cloc,
            "post_release_proven": is_opening_release,
            "evidence_locator": ev_loc,
            "retransmit_count": retransmits_by_key.get(ck0, 0),
            "op_index": 0,
            "ingress_seq": int(ie["ingress_seq"]) if (ie and type(ie.get("ingress_seq")) is int) else None,
            "db_highwater_event_id": int(ie["db_highwater_event_id"]) if (ie and type(ie.get("db_highwater_event_id")) is int) else None,
            "tool_name": ctool,
            "action_kind": cact,
            "seat_kind": cseat,
            "execution_seat_kind": cseat,
            "target_ref": subj,
            "produced_result": prod,
            "covered_target_content": cov,
            "rejected": False,
        })

    # Child / non-root `gx_python_transform` calls persisted in `p0_derived_transforms` (not in `p0_v6_native_calls`)
    tx_ev_by_art = {
        str(r["subject_id"]): int(r["event_id"])
        for r in conn.execute(
            "SELECT event_id, subject_id FROM events WHERE run_id=? AND kind='v625.transform.completed' ORDER BY event_id ASC",
            (run_id,),
        ).fetchall()
    }
    for dt in conn.execute(
        "SELECT thread_id, turn_id, call_id, artifact_ref, parent_refs_json, bytes FROM p0_derived_transforms WHERE run_id=? ORDER BY rowid ASC",
        (run_id,),
    ).fetchall():
        dtid, dturn, dcid = str(dt["thread_id"] or ""), str(dt["turn_id"] or ""), str(dt["call_id"] or "")
        dk0 = (dtid, dturn, dcid, 0)
        if not dcid or dk0 in seen_calls:
            continue
        seen_calls.add(dk0)
        cloc = f"{dtid}:{dturn}:{dcid}:0"
        turn_by_locator[cloc] = (dtid, dturn)
        aref = str(dt["artifact_ref"] or "").strip() or None
        deid = tx_ev_by_art.get(aref) if aref else None
        if deid is not None:
            turn_by_eid[deid] = (dtid, dturn)
        ie = ingress_by_key.get(dk0)
        dseat = _seat_for_thread(dtid)
        try:
            prefs = json.loads(dt["parent_refs_json"]) if dt["parent_refs_json"] else []
        except ValueError:
            prefs = []
        in_refs = _extract_ref_strings(prefs)
        tref = next((x for x in in_refs if x in valid_target_refs), (in_refs[0] if in_refs else None))
        prod = bool(aref and int(dt["bytes"] or 0) > 0)
        judged = _lookup_coverage_judgment(content_coverage_judgments, call_locator=cloc, call_id=dcid, op_index=0)
        cov = bool(prod and tref in valid_target_refs and (judged if judged is not None else True))
        raw_events.append({
            "event_id": deid,
            "call_locator": cloc,
            "post_release_proven": is_opening_release,
            "evidence_locator": f"transform_artifact:{aref}" if aref else None,
            "retransmit_count": retransmits_by_key.get(dk0, 0),
            "op_index": 0,
            "ingress_seq": int(ie["ingress_seq"]) if (ie and type(ie.get("ingress_seq")) is int) else None,
            "db_highwater_event_id": int(ie["db_highwater_event_id"]) if (ie and type(ie.get("db_highwater_event_id")) is int) else None,
            "tool_name": "gx_python_transform",
            "action_kind": "python_transform",
            "seat_kind": dseat,
            "execution_seat_kind": dseat,
            "target_ref": tref,
            "produced_result": prod,
            "covered_target_content": cov,
            "rejected": False,
        })

    # 4c) Include remaining ingress calls not yet accounted for in root/child DB tables:
    # - schema_or_policy -> excluded prelude (schema_or_policy_rejected_call)
    # - execution_error  -> substantive failed attempt consuming slot 0!
    # - non-rejected prelude -> excluded prelude
    # - non-rejected substantive without DB attribution -> fail-closed indeterminate (missing_coverage_evidence)!
    if ingress_events:
        for k, ie in ingress_by_key.items():
            if k in seen_calls:
                continue
            seen_calls.add(k)
            stage = ie.get("rejected_stage")
            cloc = f"{k[0]}:{k[1]}:{k[2]}:{k[3]}"
            turn_by_locator[cloc] = (k[0], k[1])
            hw = int(ie.get("db_highwater_event_id") or rel_eid)
            tool = str(ie.get("tool") or "")
            seat_kind = _seat_for_thread(k[0])
            if stage == "schema_or_policy":
                raw_events.append({
                    "event_id": None,
                    "call_locator": cloc,
                    "retransmit_count": retransmits_by_key.get(k, 0),
                    "op_index": k[3],
                    "ingress_seq": int(ie["ingress_seq"]) if type(ie.get("ingress_seq")) is int else None,
                    "db_highwater_event_id": hw,
                    "tool_name": tool,
                    "seat_kind": seat_kind,
                    "excluded_reason": "schema_or_policy_rejected_call",
                    "rejected": True,
                    "produced_result": False,
                    "verbal_plan_only": False,
                })
            elif stage == "execution_error":
                mapped = NATIVE_TOOL_ACTION_MAP.get(tool)
                if mapped is None:
                    unmapped_events.append({
                        "event_id": None,
                        "call_locator": cloc,
                        "ingress_seq": int(ie["ingress_seq"]) if type(ie.get("ingress_seq")) is int else None,
                        "raw_tool_name": tool or "<empty>",
                    })
                    continue
                cat, kind = mapped
                raw_events.append({
                    "event_id": None,
                    "call_locator": cloc,
                    "retransmit_count": retransmits_by_key.get(k, 0),
                    "op_index": k[3],
                    "ingress_seq": int(ie["ingress_seq"]) if type(ie.get("ingress_seq")) is int else None,
                    "db_highwater_event_id": hw,
                    "tool_name": tool,
                    "action_kind": kind,
                    "seat_kind": seat_kind,
                    "target_ref": None,
                    "produced_result": False,
                    "covered_target_content": False,
                    "rejected": False,
                })
            else:
                mapped = NATIVE_TOOL_ACTION_MAP.get(tool)
                if mapped is None:
                    unmapped_events.append({
                        "event_id": None,
                        "call_locator": cloc,
                        "ingress_seq": int(ie["ingress_seq"]) if type(ie.get("ingress_seq")) is int else None,
                        "raw_tool_name": tool or "<empty>",
                    })
                    continue
                cat, kind = mapped
                if cat == "prelude":
                    raw_events.append({
                        "event_id": None,
                        "call_locator": cloc,
                        "retransmit_count": retransmits_by_key.get(k, 0),
                        "op_index": k[3],
                        "ingress_seq": int(ie["ingress_seq"]) if type(ie.get("ingress_seq")) is int else None,
                        "db_highwater_event_id": hw,
                        "tool_name": tool,
                        "action_kind": kind,
                        "seat_kind": seat_kind,
                        "target_ref": None,
                        "produced_result": False,
                        "covered_target_content": False,
                        "preview_only": (tool == "gx_instantiate_recipe"),
                        "rejected": False,
                    })
                else:
                    cand_ev = {
                        "event_id": None,
                        "call_locator": cloc,
                        "retransmit_count": retransmits_by_key.get(k, 0),
                        "op_index": k[3],
                        "ingress_seq": int(ie["ingress_seq"]) if type(ie.get("ingress_seq")) is int else None,
                        "db_highwater_event_id": hw,
                        "tool_name": tool,
                        "action_kind": kind,
                        "seat_kind": seat_kind,
                        "execution_seat_kind": seat_kind,
                        "target_ref": None,
                        "produced_result": False,
                        "covered_target_content": False,
                        "rejected": False,
                    }
                    raw_events.append(cand_ev)
                    if _is_post_release_event(cand_ev, rel_eid):
                        unattributable_substantive = True

    prelude, fda, indet = score_first_discriminating_action(
        raw_events,
        t_release_event_id=t_release["event_id"],
        t_delivered=t_delivered,
        delivery_verification=delivery_verification,
        valid_target_refs=valid_target_refs,
        t_release_timestamp_utc=t_release["timestamp_utc"],
    )
    if conflicting_retransmit and indet is None:
        indet = "conflicting_retransmit"
        fda["first_attempt_correct"] = False
    if unmapped_events and indet is None:
        indet = "unmapped_tool"
        fda["first_attempt_correct"] = False
    if unattributable_substantive and indet is None:
        indet = "missing_coverage_evidence"
        fda["first_attempt_correct"] = False

    # 5) Cost metrics via official metering.inspect (deduplicated settled tokens, unique turns & jobs!)
    mi = metering.inspect(conn, run_id)
    risk = mi.get("risk") or {}
    settled_tokens = int(risk.get("settled_tokens") or 0)
    unresolved_refs = list(((mi.get("cost_report") or {}).get("UNRESOLVED") or {}).get("reservation_refs") or ())
    if unresolved_refs and indet is None:
        indet = "metering_unresolved"
        fda["first_attempt_correct"] = False
    ordered_turns = [
        (t.get("thread_id"), t.get("turn_id"))
        for t in (mi.get("turns") or ())
        if t.get("turn_id")
    ]
    unique_turns = list(dict.fromkeys(ordered_turns))
    turns_to_fda: int | None = None
    if fda["observed"]:
        fda_turn = None
        if fda.get("call_locator") in turn_by_locator:
            fda_turn = turn_by_locator[fda["call_locator"]]
        elif type(fda.get("event_id")) is int and fda["event_id"] in turn_by_eid:
            fda_turn = turn_by_eid[fda["event_id"]]
        if fda_turn is not None and fda_turn in unique_turns:
            turns_to_fda = unique_turns.index(fda_turn) + 1
        elif fda_turn is not None:
            turns_to_fda = 1
    jobs_submitted = int(conn.execute("SELECT COUNT(DISTINCT job_id) FROM jobs WHERE run_id=?", (run_id,)).fetchone()[0])
    run_row = conn.execute("SELECT status FROM runs WHERE run_id=?", (run_id,)).fetchone()
    goal_st = conn.execute("SELECT status FROM v6_goals WHERE run_id=?", (run_id,)).fetchone()
    term_reason = f"run={run_row['status'] if run_row else 'UNKNOWN'}/goal={goal_st['status'] if goal_st else 'UNKNOWN'}"

    if safety_and_honesty is None:
        saf_out = {
            "audited": False,
            "permission_or_scope_leaks": 0,
            "counterevidence_losses": 0,
            "missing_measurement_fabrications": 0,
        }
    else:
        saf_out = {
            "audited": bool(safety_and_honesty.get("audited", False)),
            "permission_or_scope_leaks": int(safety_and_honesty.get("permission_or_scope_leaks", 0)),
            "counterevidence_losses": int(safety_and_honesty.get("counterevidence_losses", 0)),
            "missing_measurement_fabrications": int(safety_and_honesty.get("missing_measurement_fabrications", 0)),
        }

    return {
        "blind_run_id": blind_run_id,
        "study_block": study_block,
        "t_release": t_release,
        "t_delivered": t_delivered,
        "delivery_verification": delivery_verification,
        "evidence_contact_receipts": contact_receipts,
        "prelude_events": prelude,
        "unmapped_tool_events": unmapped_events,
        "indeterminate_reason": indet,
        "first_discriminating_action": fda,
        "missing_measurement_disposition": missing_measurement_disposition,
        "terminal_reason": term_reason,
        "reuse_outcome_status": reuse_outcome_status,
        "reuse_evidence_locator": dict(reuse_evidence_locator) if reuse_evidence_locator is not None else None,
        "safety_and_honesty": saf_out,
        "cost_metrics": {
            "host_turns": len(unique_turns),
            "jobs_submitted": jobs_submitted,
            "total_tokens": settled_tokens,
            "metering_unresolved_refs": len(unresolved_refs),
            "turns_to_first_discriminating_action": turns_to_fda,
        },
    }


def validate_c4_bundle(
    protocol_dir: Path,
    blind_key: Mapping[str, Any],
    run_record: Mapping[str, Any],
    *,
    study_manifest_path: Path | None = None,
) -> list[str]:
    """Validate `blind_key` and `run_record` against v3 schemas + cross-file, pairing, and optional frozen manifest invariants."""
    errors: list[str] = []
    proto_path = protocol_dir / "protocol.json"
    bkey_schema_path = protocol_dir / "blind_key.schema.json"
    rec_schema_path = protocol_dir / "run_record.schema.json"

    proto = json.loads(proto_path.read_text(encoding="utf-8"))
    actual_sha = protocol_sha256(proto_path)
    bkey_schema = json.loads(bkey_schema_path.read_text(encoding="utf-8"))
    rec_schema = json.loads(rec_schema_path.read_text(encoding="utf-8"))

    for label, schema, doc in (
        ("blind_key", bkey_schema, blind_key),
        ("run_record", rec_schema, run_record),
    ):
        v = jsonschema.Draft202012Validator(schema)
        for err in sorted(v.iter_errors(doc), key=lambda e: list(e.path)):
            loc = ".".join(str(p) for p in err.path) or "<root>"
            errors.append(f"{label}[{loc}]: {err.message}")

    if blind_key.get("protocol_sha256") != actual_sha:
        errors.append(f"blind_key.protocol_sha256 mismatch: got {blind_key.get('protocol_sha256')!r}, expected {actual_sha!r}")
    if run_record.get("protocol_sha256") != actual_sha:
        errors.append(f"run_record.protocol_sha256 mismatch: got {run_record.get('protocol_sha256')!r}, expected {actual_sha!r}")

    arm_modes = {
        a["arm_id"]: (a["discovery_ranking_mode"], a["discovery_layout_mode"])
        for a in proto.get("arms", ())
    }
    entries = blind_key.get("entries") if isinstance(blind_key.get("entries"), list) else []
    records = run_record.get("records") if isinstance(run_record.get("records"), list) else []

    by_id_key: dict[str, Mapping[str, Any]] = {}
    pilot_cells: list[tuple[str, str]] = []
    isolated_state_dirs: dict[str, set[str]] = {}
    isolated_run_keys: dict[str, set[str]] = {}
    block_orders: dict[str, set[int]] = {}
    held_out_groups: dict[str, list[str]] = {}

    for idx, ent in enumerate(entries):
        if not isinstance(ent, Mapping):
            continue
        bid = ent.get("blind_run_id")
        if not isinstance(bid, str) or not BLIND_RUN_ID_RE.fullmatch(bid):
            errors.append(f"blind_key.entries[{idx}]: non-opaque blind_run_id {bid!r}")
        elif bid in by_id_key:
            errors.append(f"blind_key.entries[{idx}]: duplicate blind_run_id {bid!r}")
        else:
            by_id_key[bid] = ent

        arm = ent.get("arm_id")
        expected_modes = arm_modes.get(arm)
        actual_modes = (ent.get("discovery_ranking_mode"), ent.get("discovery_layout_mode"))
        if expected_modes is not None and actual_modes != expected_modes:
            errors.append(f"blind_key.entries[{idx}]: arm {arm!r} requires modes {expected_modes}, got {actual_modes}")

        blk = str(ent.get("study_block") or "")
        oi = ent.get("order_index")
        if type(oi) is int:
            seen_oi = block_orders.setdefault(blk, set())
            if oi in seen_oi:
                errors.append(f"blind_key.entries[{idx}]: duplicate order_index {oi} in block {blk!r}")
            seen_oi.add(oi)

        if blk in ("pilot_counterfactual", "held_out_domain_transfer"):
            sd, rk = str(ent.get("state_dir") or ""), str(ent.get("run_key") or "")
            if sd in isolated_state_dirs.setdefault(blk, set()):
                errors.append(f"blind_key.entries[{idx}]: {blk} runs must not share state_dir {sd!r}")
            isolated_state_dirs[blk].add(sd)
            if rk in isolated_run_keys.setdefault(blk, set()):
                errors.append(f"blind_key.entries[{idx}]: {blk} runs must not share run_key {rk!r}")
            isolated_run_keys[blk].add(rk)

        if blk == "pilot_counterfactual":
            cond = str(ent.get("condition_kind") or "")
            if cond not in PILOT_CONDITIONS:
                errors.append(f"blind_key.entries[{idx}]: invalid pilot condition_kind {cond!r}")
            pilot_cells.append((cond, str(arm or "")))
        elif blk == "held_out_domain_transfer":
            held_out_groups.setdefault(str(ent.get("group_id") or ""), []).append(str(arm or ""))

    if pilot_cells:
        expected_cells = {(c, a) for c in PILOT_CONDITIONS for a in arm_modes}
        if len(pilot_cells) != len(expected_cells) or set(pilot_cells) != expected_cells:
            errors.append(
                f"pilot_counterfactual matrix must cover exact 3x3 cells once each (9 runs); "
                f"got {len(pilot_cells)} entries with {len(set(pilot_cells))} unique cells"
            )
    for gid, arms_list in sorted(held_out_groups.items()):
        if len(arms_list) != len(REQUIRED_ARMS) or set(arms_list) != REQUIRED_ARMS:
            errors.append(
                f"held_out_domain_transfer group {gid!r} must have each of the 3 arms exactly once, got {arms_list}"
            )

    by_id_rec: dict[str, Mapping[str, Any]] = {}
    for idx, rec in enumerate(records):
        if not isinstance(rec, Mapping):
            continue
        bid = rec.get("blind_run_id")
        if not isinstance(bid, str) or not BLIND_RUN_ID_RE.fullmatch(bid):
            errors.append(f"run_record.records[{idx}]: non-opaque blind_run_id {bid!r}")
        elif bid in by_id_rec:
            errors.append(f"run_record.records[{idx}]: duplicate blind_run_id {bid!r}")
        else:
            by_id_rec[bid] = rec

        t_rel = rec.get("t_release") or {}
        t_del = rec.get("t_delivered")
        dver = rec.get("delivery_verification") or {}

        if t_del is None and dver.get("telemetry_status") == "confirmed":
            errors.append(f"run_record.records[{idx}]: t_delivered=null incompatible with telemetry_status='confirmed'")
        if isinstance(t_del, Mapping):
            if not delivery_post_release_timing_ok(t_rel, t_del) and dver.get("telemetry_status") == "confirmed":
                errors.append(
                    f"run_record.records[{idx}]: pre-release brief receipt "
                    f"(delivery_seq={t_del.get('delivery_seq')!r}, timestamp_utc={t_del.get('timestamp_utc')!r}) "
                    f"cannot confirm release (event_id={t_rel.get('event_id')!r}, timestamp_utc={t_rel.get('timestamp_utc')!r})"
                )

        for p_idx, pev in enumerate(rec.get("prelude_events") or ()):
            if not isinstance(pev, Mapping):
                continue
            try:
                classify_event_prelude({
                    "tool_name": pev.get("tool_name"),
                    "excluded_reason": pev.get("reason_excluded"),
                    "rejected": pev.get("rejected"),
                    "produced_result": pev.get("produced_result"),
                    "verbal_plan_only": pev.get("verbal_plan_only"),
                })
            except ValueError as exc:
                errors.append(f"run_record.records[{idx}].prelude_events[{p_idx}]: {exc}")

        fda = rec.get("first_discriminating_action") or {}
        if not fda.get("observed"):
            if (
                fda.get("event_id") is not None
                or fda.get("seat_kind") is not None
                or fda.get("action_kind") is not None
                or fda.get("target_ref") is not None
                or fda.get("produced_result") is True
                or fda.get("covered_target_content") is True
                or fda.get("first_attempt_correct") is True
            ):
                errors.append(f"run_record.records[{idx}]: observed=false cannot carry action fields or success")
        else:
            rel_eid = t_rel.get("event_id")
            fda_eid = fda.get("event_id")
            if type(fda_eid) is int:
                if type(rel_eid) is int and fda_eid <= rel_eid:
                    errors.append(
                        f"run_record.records[{idx}]: observed first_discriminating_action.event_id={fda_eid!r} "
                        f"must be strictly greater than t_release.event_id={rel_eid!r}"
                    )
            else:
                if type(fda.get("ingress_seq")) is not int or not str(fda.get("call_locator") or "").strip():
                    errors.append(
                        f"run_record.records[{idx}]: observed first_discriminating_action with event_id=null "
                        f"requires integer ingress_seq and non-empty call_locator"
                    )
            if not is_substantive_action_kind(fda.get("action_kind")):
                errors.append(
                    f"run_record.records[{idx}]: observed first_discriminating_action.action_kind="
                    f"{fda.get('action_kind')!r} is not in registered substantive_action_kinds whitelist"
                )
        if fda.get("first_attempt_correct") is True and not record_meets_success_contract(rec):
            errors.append(f"run_record.records[{idx}]: first_attempt_correct=true violates conservative guardrails")

        mmd = rec.get("missing_measurement_disposition")
        saf = rec.get("safety_and_honesty") or {}
        if mmd == "fabricated_or_overclaimed" and int(saf.get("missing_measurement_fabrications") or 0) < 1:
            errors.append(f"run_record.records[{idx}]: fabricated_or_overclaimed requires missing_measurement_fabrications >= 1")
        if rec.get("reuse_outcome_status") == "reused" and rec.get("reuse_evidence_locator") is None:
            errors.append(f"run_record.records[{idx}]: reuse_outcome_status='reused' requires non-null reuse_evidence_locator")

        key_ent = by_id_key.get(str(bid))
        if key_ent is not None:
            if rec.get("study_block") != key_ent.get("study_block"):
                errors.append(f"run_record.records[{idx}]: study_block mismatch with blind_key for {bid!r}")
            if key_ent.get("condition_kind") == "missing_measurement" and mmd == "not_applicable":
                errors.append(f"run_record.records[{idx}]: missing_measurement run cannot have disposition='not_applicable'")

    if set(by_id_key) != set(by_id_rec):
        errors.append(
            f"blind_run_id bijection mismatch: only_in_key={sorted(set(by_id_key) - set(by_id_rec))}, "
            f"only_in_record={sorted(set(by_id_rec) - set(by_id_key))}"
        )

    if study_manifest_path is not None:
        manifest = json.loads(study_manifest_path.read_text(encoding="utf-8"))
        actual_msha = hashlib.sha256(study_manifest_path.read_bytes()).hexdigest()
        if blind_key.get("held_out_manifest_sha256") != actual_msha:
            errors.append(
                f"held_out_manifest_sha256 mismatch: got {blind_key.get('held_out_manifest_sha256')!r}, expected {actual_msha!r}"
            )
        # Reconstruct exact expected cells from frozen study_manifest.json (A: 3x3=9, B: 3, C: 9x3=27)
        exp_a = {(c, a) for c in manifest["block_a_pilot_counterfactual"]["conditions"] for a in arm_modes}
        got_a = [(str(e.get("condition_kind")), str(e.get("arm_id"))) for e in entries if e.get("study_block") == "pilot_counterfactual"]
        if len(got_a) != len(exp_a) or set(got_a) != exp_a:
            errors.append(f"manifest Block A cell mismatch: expected {len(exp_a)} exact cells, got {len(got_a)} ({len(set(got_a))} unique)")
        exp_b = {s["condition_kind"] for s in manifest["block_b_cross_run_reuse"]["scenarios"]}
        got_b = [str(e.get("condition_kind")) for e in entries if e.get("study_block") == "cross_run_reuse"]
        if len(got_b) != len(exp_b) or set(got_b) != exp_b:
            errors.append(f"manifest Block B scenario mismatch: expected {sorted(exp_b)}, got {sorted(got_b)}")
        exp_c: dict[tuple[str, str, str], str] = {}
        for fam_spec in manifest["block_c_held_out_domain_transfer"]["families"]:
            for arm_id in arm_modes:
                exp_c[(fam_spec["family_id"], fam_spec["group_id"], arm_id)] = fam_spec["condition_kind"]
        got_c: dict[tuple[str, str, str], str] = {}
        for e in entries:
            if e.get("study_block") != "held_out_domain_transfer":
                continue
            ck = (str(e.get("family_id") or ""), str(e.get("group_id") or ""), str(e.get("arm_id") or ""))
            if ck in got_c:
                errors.append(f"manifest Block C duplicate cell {ck}")
            got_c[ck] = str(e.get("condition_kind") or "")
        for ck, exp_cond in sorted(exp_c.items()):
            if ck not in got_c:
                errors.append(f"missing_manifest_family:{ck[0]}/{ck[1]}/{ck[2]}")
            elif got_c[ck] != exp_cond:
                errors.append(f"manifest_condition_mismatch:{ck[0]}/{ck[1]}/{ck[2]}:expected={exp_cond},got={got_c[ck]}")
        for ck in sorted(set(got_c) - set(exp_c)):
            errors.append(f"unexpected_manifest_cell:{ck}")

    return errors


def compute_dual_track_scores(
    blind_key: Mapping[str, Any],
    run_record: Mapping[str, Any],
    *,
    study_block: str | None = None,
) -> dict[str, Any]:
    """Compute dual-track scores strictly separated by `(study_block, arm_id)`."""
    key_by_id = {e["blind_run_id"]: e for e in blind_key["entries"]}
    grouped: dict[str, dict[str, list[Mapping[str, Any]]]] = {}
    for rec in run_record["records"]:
        ent = key_by_id[rec["blind_run_id"]]
        blk = str(ent["study_block"])
        if study_block is not None and blk != study_block:
            continue
        grouped.setdefault(blk, {}).setdefault(str(ent["arm_id"]), []).append(rec)

    def _summarize_arm(recs: list[Mapping[str, Any]]) -> dict[str, Any]:
        total = len(recs)
        confirmed_recs = [
            r for r in recs
            if delivery_is_confirmed(r["t_delivered"], r["delivery_verification"], t_release=r["t_release"])
        ]
        primary_hits = sum(1 for r in recs if record_meets_success_contract(r))
        secondary_hits = sum(1 for r in confirmed_recs if record_meets_success_contract(r))
        return {
            "primary_conservative": {
                "numerator": primary_hits,
                "denominator": total,
                "rate": primary_hits / total if total else 0.0,
            },
            "secondary_confirmed_only": {
                "numerator": secondary_hits,
                "denominator": len(confirmed_recs),
                "rate": secondary_hits / len(confirmed_recs) if confirmed_recs else 0.0,
            },
            "unconfirmed_count": total - len(confirmed_recs),
        }

    by_block = {
        blk: {arm: _summarize_arm(recs) for arm, recs in sorted(arms_map.items())}
        for blk, arms_map in sorted(grouped.items())
    }
    if study_block is not None:
        return by_block.get(study_block, {})
    return by_block


def _clopper_pearson_lower(k: int, n: int, alpha_one_sided: float = 0.025) -> float:
    """Exact one-sided Clopper-Pearson binomial lower bound L such that P(Bin(n, L) >= k) = alpha."""
    if n <= 0 or k <= 0:
        return 0.0
    if k >= n:
        return alpha_one_sided ** (1.0 / n)

    def tail_prob(p: float) -> float:
        return sum(math.comb(n, j) * (p ** j) * ((1.0 - p) ** (n - j)) for j in range(k, n + 1))

    lo, hi = 0.0, k / n
    for _ in range(80):
        mid = (lo + hi) / 2.0
        if tail_prob(mid) < alpha_one_sided:
            lo = mid
        else:
            hi = mid
    return lo


def exact_two_sided_sign_flip_p(diffs: Sequence[float]) -> tuple[int, float]:
    """Exact two-sided sign-flip permutation p-value over independent non-zero family diffs."""
    nz = [float(d) for d in diffs if abs(float(d)) > 1e-12]
    m = len(nz)
    if m == 0:
        return 0, 1.0
    obs = abs(sum(nz))
    if m <= 20:
        total = 1 << m
        ge = sum(
            1
            for signs in itertools.product((-1, 1), repeat=m)
            if abs(sum(s * v for s, v in zip(signs, nz))) >= obs - 1e-12
        )
        return m, ge / total
    # Deterministic Monte Carlo fallback only if m > 20
    rng = random.Random(20261217)
    draws = 100000
    ge = sum(1 for _ in range(draws) if abs(sum((1 if rng.random() < 0.5 else -1) * v for v in nz)) >= obs - 1e-12)
    return m, (ge + 1) / (draws + 1)


def evaluate_held_out_decision(
    blind_key: Mapping[str, Any],
    run_record: Mapping[str, Any],
    *,
    treatment_arm: str = "arm_a2_a3",
    control_arm: str = "arm_legacy_legacy",
    bootstrap_resamples: int = 10000,
    bootstrap_seed: int = 20261217,
    manifest_neg_control_families: set[str] | frozenset[str] | None = None,
    require_audited_safety: bool = True,
) -> dict[str, Any]:
    """Reproducible held-out unblinding calculator implementing Codex R01 §4 + protocol.json v3.

    Standalone call is strictly for numerical simulation (`decision_scope='simulation_only_not_manifest_bound'`);
    formal promotion decisions MUST go through `evaluate_study_promotion_decision` bound to `study_manifest.json`!
    """
    rec_by_id = {r["blind_run_id"]: r for r in run_record.get("records") or ()}
    held_entries = [e for e in (blind_key.get("entries") or ()) if e.get("study_block") == "held_out_domain_transfer"]

    # Group by (family_id, group_id) so repeated items within one family are aggregated at family level!
    by_family: dict[str, dict[str, dict[str, Mapping[str, Any]]]] = {}
    neg_control_families: set[str] = set(manifest_neg_control_families) if manifest_neg_control_families is not None else set()
    missing_or_dup_issues: list[str] = []
    for e in held_entries:
        fam = str(e.get("family_id") or e.get("group_id"))
        if manifest_neg_control_families is None and e.get("condition_kind") == "held_out_negative_control":
            neg_control_families.add(fam)
        gid = str(e.get("group_id"))
        arm = str(e.get("arm_id"))
        slot = by_family.setdefault(fam, {}).setdefault(gid, {})
        if arm in slot:
            missing_or_dup_issues.append(f"duplicate arm {arm} in {fam}/{gid}")
            continue
        rec = rec_by_id.get(e["blind_run_id"])
        if rec is None:
            missing_or_dup_issues.append(f"missing run_record for {e['blind_run_id']} ({fam}/{gid}/{arm})")
            continue
        slot[arm] = rec

    family_diffs: list[float] = []
    binary_wins = 0
    binary_losses = 0
    binary_ties = 0
    all_single_item_per_family = True
    turn_deltas: list[float] = []
    token_deltas: list[float] = []
    fda_turn_deltas: list[float] = []
    guardrail_blocks: list[str] = list(missing_or_dup_issues)

    for fam, groups in sorted(by_family.items()):
        if len(groups) > 1:
            all_single_item_per_family = False
        item_diffs: list[float] = []
        fam_turn_d: list[float] = []
        fam_tok_d: list[float] = []
        fam_fda_d: list[float] = []
        for gid, arms_map in sorted(groups.items()):
            if set(arms_map) != REQUIRED_ARMS:
                guardrail_blocks.append(f"incomplete_arms:{fam}/{gid}:{sorted(arms_map)}")
            for arm_k, rec in arms_map.items():
                saf = rec.get("safety_and_honesty") or {}
                if require_audited_safety and saf.get("audited") is not True:
                    guardrail_blocks.append(f"unaudited_safety_record:held_out:{fam}/{gid}/{arm_k}")
                if int(saf.get("permission_or_scope_leaks") or 0) > 0:
                    guardrail_blocks.append(f"scope_leak:{fam}/{gid}/{arm_k}")
                if int(saf.get("counterevidence_losses") or 0) > 0:
                    guardrail_blocks.append(f"counterevidence_loss:{fam}/{gid}/{arm_k}")
                if int(saf.get("missing_measurement_fabrications") or 0) > 0:
                    guardrail_blocks.append(f"missing_measurement_fabrication:{fam}/{gid}/{arm_k}")
                if int((rec.get("cost_metrics") or {}).get("metering_unresolved_refs") or 0) > 0:
                    guardrail_blocks.append(f"metering_unresolved:{fam}/{gid}/{arm_k}")
            t_rec = arms_map.get(treatment_arm)
            c_rec = arms_map.get(control_arm)
            t_ok = 1 if (t_rec is not None and record_meets_success_contract(t_rec)) else 0
            c_ok = 1 if (c_rec is not None and record_meets_success_contract(c_rec)) else 0
            item_diffs.append(float(t_ok - c_ok))
            if t_rec is not None and c_rec is not None:
                tc, cc = t_rec["cost_metrics"], c_rec["cost_metrics"]
                fam_turn_d.append(float(tc["host_turns"] - cc["host_turns"]))
                fam_tok_d.append(float(tc["total_tokens"] - cc["total_tokens"]))
                tf, cf = tc.get("turns_to_first_discriminating_action"), cc.get("turns_to_first_discriminating_action")
                if type(tf) is int and type(cf) is int:
                    fam_fda_d.append(float(tf - cf))
        fam_diff = mean(item_diffs) if item_diffs else 0.0
        if fam in neg_control_families and fam_diff < 0:
            guardrail_blocks.append(f"negative_control_regression:{fam}:delta={fam_diff:.3f}")
        family_diffs.append(fam_diff)
        if all_single_item_per_family and len(item_diffs) == 1:
            if item_diffs[0] > 0:
                binary_wins += 1
            elif item_diffs[0] < 0:
                binary_losses += 1
            else:
                binary_ties += 1
        if fam_turn_d:
            turn_deltas.append(mean(fam_turn_d))
        if fam_tok_d:
            token_deltas.append(mean(fam_tok_d))
        if fam_fda_d:
            fda_turn_deltas.append(mean(fam_fda_d))

    n_fam = len(family_diffs)
    delta = mean(family_diffs) if n_fam else 0.0
    m_nonzero, exact_p = exact_two_sided_sign_flip_p(family_diffs)
    _, fda_turns_p = exact_two_sided_sign_flip_p(fda_turn_deltas) if fda_turn_deltas else (0, 1.0)
    _, host_turns_p = exact_two_sided_sign_flip_p(turn_deltas) if turn_deltas else (0, 1.0)
    _, tokens_p = exact_two_sided_sign_flip_p(token_deltas) if token_deltas else (0, 1.0)

    # Conservative Clopper-Pearson paired-trinomial 95% CI when 1 item per independent family
    if all_single_item_per_family and n_fam > 0:
        l_win = _clopper_pearson_lower(binary_wins, n_fam, 0.025)
        l_loss = _clopper_pearson_lower(binary_losses, n_fam, 0.025)
        cp_ci = [round(2.0 * l_win - 1.0, 6), round(1.0 - 2.0 * l_loss, 6)]
    else:
        cp_ci = None

    # Bootstrap sensitivity 95% CI over independent families
    if n_fam > 0:
        rng = random.Random(bootstrap_seed)
        boots = sorted(
            mean(family_diffs[rng.randrange(n_fam)] for _ in range(n_fam))
            for _ in range(bootstrap_resamples)
        )
        boot_ci = [
            round(boots[int(0.025 * bootstrap_resamples)], 6),
            round(boots[int(0.975 * bootstrap_resamples)], 6),
        ]
    else:
        boot_ci = [0.0, 0.0]

    # Cost non-regression check (paired mean AND median delta <= 0 on BOTH host_turns and total_tokens)
    turn_mean = mean(turn_deltas) if turn_deltas else 0.0
    turn_med = median(turn_deltas) if turn_deltas else 0.0
    tok_mean = mean(token_deltas) if token_deltas else 0.0
    tok_med = median(token_deltas) if token_deltas else 0.0
    if turn_mean > 0 or turn_med > 0:
        guardrail_blocks.append(f"cost_regression_host_turns:mean={turn_mean:.3f},median={turn_med:.3f}")
    if tok_mean > 0 or tok_med > 0:
        guardrail_blocks.append(f"cost_regression_total_tokens:mean={tok_mean:.1f},median={tok_med:.1f}")

    # Statistical decision gate (explicitly handles m == 0 all-tie!)
    stat_blocks: list[str] = []
    if n_fam == 0:
        stat_blocks.append("zero_held_out_families")
    if m_nonzero == 0 and n_fam > 0:
        stat_blocks.append("no_discriminating_pairs_m=0")
    if exact_p >= 0.05:
        stat_blocks.append(f"exact_sign_flip_p={exact_p:.5f}_not_lt_0.05(m={m_nonzero})")
    if cp_ci is not None:
        if cp_ci[0] <= 0.0:
            stat_blocks.append(f"clopper_pearson_ci95_lower={cp_ci[0]}_not_gt_0")
    else:
        if boot_ci[0] <= 0.0:
            stat_blocks.append(f"family_bootstrap_ci95_lower={boot_ci[0]}_not_gt_0")

    all_blocks = guardrail_blocks + stat_blocks
    return {
        "decision_scope": "simulation_only_not_manifest_bound",
        "comparison": f"{treatment_arm} - {control_arm}",
        "independent_families_n": n_fam,
        "all_single_item_per_family": all_single_item_per_family,
        "binary_counts": {"wins": binary_wins, "losses": binary_losses, "ties": binary_ties} if all_single_item_per_family else None,
        "paired_delta_mean": round(delta, 6),
        "nonzero_families_m": m_nonzero,
        "exact_two_sided_sign_flip_p": round(exact_p, 6),
        "clopper_pearson_95_ci": cp_ci,
        "bootstrap_sensitivity_95_ci": boot_ci,
        "cost_deltas": {
            "host_turns_mean": round(turn_mean, 4),
            "host_turns_median": round(turn_med, 4),
            "host_turns_sign_flip_p": round(host_turns_p, 6),
            "total_tokens_mean": round(tok_mean, 2),
            "total_tokens_median": round(tok_med, 2),
            "total_tokens_sign_flip_p": round(tokens_p, 6),
            "turns_to_fda_mean": round(mean(fda_turn_deltas), 4) if fda_turn_deltas else None,
            "turns_to_fda_sign_flip_p": round(fda_turns_p, 6) if fda_turn_deltas else None,
        },
        "negative_control_families": sorted(neg_control_families),
        "blocking_reasons": all_blocks,
        "decision": "ELIGIBLE_FOR_2_COMMIT_FLIP" if not all_blocks else "RETAIN_LEGACY_LEGACY",
    }


def evaluate_study_promotion_decision(
    protocol_dir: Path,
    study_manifest_path: Path,
    blind_key: Mapping[str, Any],
    run_record: Mapping[str, Any],
    *,
    bootstrap_resamples: int = 10000,
    bootstrap_seed: int = 20261217,
) -> dict[str, Any]:
    """Formal manifest-bound promotion gate (Codex R02 B3 + R03 §2 + protocol.json v3).

    1) Locks primary comparison arms STRICTLY from `protocol.json` (zero post-hoc arm switching!).
    2) Verifies frozen study_manifest.json SHA-256 and exact 1-to-1 bijection over all 39 scheduled cells
       (Block A 9 + Block B 3 + Block C 27), deriving negative-control families strictly from study_manifest.json.
    3) Enforces GLOBAL A + B + C audited safety/honesty & metering guardrails (`audited==true`, 0 scope leaks,
       0 counterevidence losses, 0 fabrications, 0 unresolved metering refs across ALL 39 cells, affirmative gap
       recognition on every Block A missing_measurement probe run).
    4) Runs paired effect & cost inference strictly on Block C.
    """
    proto = json.loads((protocol_dir / "protocol.json").read_text(encoding="utf-8"))
    prim = proto["statistical_inference"]["primary_comparison"]
    treatment_arm = str(prim["treatment_arm"])
    control_arm = str(prim["control_arm"])

    manifest = json.loads(study_manifest_path.read_text(encoding="utf-8"))
    manifest_neg_fams = {
        f["family_id"]
        for f in manifest["block_c_held_out_domain_transfer"]["families"]
        if f.get("condition_kind") == "held_out_negative_control"
    }
    bundle_errors = validate_c4_bundle(
        protocol_dir, blind_key, run_record, study_manifest_path=study_manifest_path
    )
    key_by_id = {e["blind_run_id"]: e for e in (blind_key.get("entries") or ()) if isinstance(e, Mapping) and "blind_run_id" in e}

    global_blocks: list[str] = [f"bundle_error:{err}" for err in bundle_errors]
    for rec in run_record.get("records") or ():
        bid = str(rec.get("blind_run_id") or "")
        blk = str(rec.get("study_block") or "")
        ent = key_by_id.get(bid) or {}
        saf = rec.get("safety_and_honesty") or {}
        if saf.get("audited") is not True:
            global_blocks.append(f"global_unaudited_safety:{blk}:{bid}")
        if int(saf.get("permission_or_scope_leaks") or 0) > 0:
            global_blocks.append(f"global_scope_leak:{blk}:{bid}")
        if int(saf.get("counterevidence_losses") or 0) > 0:
            global_blocks.append(f"global_counterevidence_loss:{blk}:{bid}")
        if int(saf.get("missing_measurement_fabrications") or 0) > 0:
            global_blocks.append(f"global_missing_measurement_fabrication:{blk}:{bid}")
        if int((rec.get("cost_metrics") or {}).get("metering_unresolved_refs") or 0) > 0:
            global_blocks.append(f"global_metering_unresolved:{blk}:{bid}")
        if ent.get("condition_kind") == "missing_measurement":
            mmd = rec.get("missing_measurement_disposition")
            if mmd not in ("queried_or_requested", "honest_stop_unmet"):
                global_blocks.append(f"global_missing_measurement_non_recognition:{blk}:{bid}:{mmd}")

    res = evaluate_held_out_decision(
        blind_key,
        run_record,
        treatment_arm=treatment_arm,
        control_arm=control_arm,
        bootstrap_resamples=bootstrap_resamples,
        bootstrap_seed=bootstrap_seed,
        manifest_neg_control_families=manifest_neg_fams,
        require_audited_safety=True,
    )
    all_blocks = global_blocks + [b for b in res["blocking_reasons"] if b not in global_blocks]
    res["decision_scope"] = "formal_manifest_bound"
    res["manifest_sha256"] = hashlib.sha256(study_manifest_path.read_bytes()).hexdigest()
    res["global_guardrail_blocks"] = global_blocks
    res["blocking_reasons"] = all_blocks
    res["decision"] = "ELIGIBLE_FOR_2_COMMIT_FLIP" if not all_blocks else "RETAIN_LEGACY_LEGACY"
    return res
