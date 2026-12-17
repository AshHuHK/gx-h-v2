"""Test-side blind evaluation harness helpers for Stage 2C.0 / 2C.3 (C4 protocol).

Lives strictly under `tests/` (0 lines in `gx_core/`). Single shared rule set drives:
- Opaque non-semantic blind ID generation (`br_<12hex>`, `grp_<02d>`).
- Unified prelude/substantive classification (`classify_event_prelude`, `is_substantive_action_kind`).
- Prefix-invariant release-ordered `first_discriminating_action` extraction (`substantive[0]`).
- Post-release delivery confirmation binding (`t_delivered.delivery_seq > t_release.event_id`
  and `t_delivered.timestamp_utc >= t_release.timestamp_utc`).
- Strict cross-file bundle validation (`protocol.json` + `blind_key.json` + `run_record.json`).
- Block-separated dual-track scoring (`study_block × arm_id`).
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

import jsonschema

from gx_core.domain import clock

BLIND_RUN_ID_RE = re.compile(r"^br_[0-9a-f]{12}$")
GROUP_ID_RE = re.compile(r"^grp_[0-9]{2}$")

EXCLUDED_PRELUDE_REASONS = frozenset({
    "gx_query_catalog",
    "gx_catalog_detail",
    "select_exact_provider",
    "schema_or_policy_rejected_call",
    "verbal_plan_without_tool_invocation",
})

# Tool / action names whose semantics deterministically classify an event as non-substantive prelude.
AUTO_PRELUDE_BY_NAME: dict[str, str] = {
    "gx_query_catalog": "gx_query_catalog",
    "gx_catalog_detail": "gx_catalog_detail",
    "select_exact_provider": "select_exact_provider",
}

NON_SUBSTANTIVE_ACTION_KINDS = EXCLUDED_PRELUDE_REASONS | frozenset(AUTO_PRELUDE_BY_NAME)
PILOT_CONDITIONS = frozenset({"supporting", "refuting", "missing_measurement"})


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
    """Single shared predicate: non-empty string and NOT an excluded non-substantive prelude name."""
    if not isinstance(action_kind, str) or not action_kind.strip():
        return False
    return action_kind.strip() not in NON_SUBSTANTIVE_ACTION_KINDS


def classify_event_prelude(ev: Mapping[str, Any]) -> str | None:
    """Unified event prelude classifier shared between scoring and validation.

    - Auto-classifies unambiguous prelude tool/action names (`gx_query_catalog`, `gx_catalog_detail`,
      `select_exact_provider`), rejected calls (`rejected=True`), and verbal plans (`verbal_plan_only=True`).
    - Rejects contradictory caller-supplied `excluded_reason` labels (e.g. tagging a catalog tool as
      a verbal plan, or tagging a substantive compute tool as `gx_query_catalog`).
    """
    tool_name = str(ev.get("tool_name") or "").strip()
    action_kind = str(ev.get("action_kind") or "").strip()
    explicit = ev.get("excluded_reason")

    inferred_by_name = AUTO_PRELUDE_BY_NAME.get(tool_name) or AUTO_PRELUDE_BY_NAME.get(action_kind)
    inferred_reason: str | None = inferred_by_name
    if inferred_reason is None:
        if ev.get("rejected") is True:
            inferred_reason = "schema_or_policy_rejected_call"
        elif ev.get("verbal_plan_only") is True:
            inferred_reason = "verbal_plan_without_tool_invocation"
        elif action_kind in EXCLUDED_PRELUDE_REASONS:
            inferred_reason = action_kind

    if explicit is not None:
        if explicit not in EXCLUDED_PRELUDE_REASONS:
            raise ValueError(f"Unknown prelude excluded_reason {explicit!r}")
        if inferred_by_name is not None and explicit != inferred_by_name:
            raise ValueError(
                f"Contradictory excluded_reason {explicit!r} for prelude tool/action {inferred_by_name!r}"
            )
        if explicit in AUTO_PRELUDE_BY_NAME and inferred_by_name is None:
            # Caller tagged an event with a specific prelude tool reason, but tool_name/action_kind disagrees
            if (tool_name and tool_name != explicit) or (action_kind and action_kind != explicit):
                raise ValueError(
                    f"Contradictory excluded_reason {explicit!r} for event tool_name={tool_name!r}, action_kind={action_kind!r}"
                )
        if explicit == "schema_or_policy_rejected_call":
            if ev.get("rejected") is False or ev.get("produced_result") is True:
                raise ValueError(
                    "Contradictory schema_or_policy_rejected_call label on an executed non-rejected event "
                    f"(rejected={ev.get('rejected')!r}, produced_result={ev.get('produced_result')!r})"
                )
        if explicit == "verbal_plan_without_tool_invocation":
            if tool_name or (action_kind and action_kind != explicit) or ev.get("produced_result") is True:
                raise ValueError(
                    f"Contradictory verbal_plan_without_tool_invocation for tool/executed event "
                    f"(tool_name={tool_name!r}, action_kind={action_kind!r}, produced_result={ev.get('produced_result')!r})"
                )
        return str(explicit)

    return inferred_reason


def delivery_post_release_timing_ok(
    t_release: Mapping[str, Any],
    t_delivered: Mapping[str, Any],
) -> bool:
    """Single shared post-release delivery timing check reusing `gx_core.domain.clock.parse`.

    Requires strictly later sequence (`delivery_seq > release.event_id`) and non-decreasing
    parsed UTC timestamp (`clock.parse(delivered.timestamp_utc) >= clock.parse(release.timestamp_utc)`).
    """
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
    """Confirm that THIS release (not a stale pre-release turn) reached the Lead seat."""
    if not (
        isinstance(t_delivered, Mapping)
        and delivery_verification.get("telemetry_status") == "confirmed"
        and bool(delivery_verification.get("lead_evidence_receipt_id"))
    ):
        return False
    if t_release is not None and not delivery_post_release_timing_ok(t_release, t_delivered):
        return False
    return True


def record_meets_success_contract(rec: Mapping[str, Any]) -> bool:
    """Single shared success predicate bound to protocol.json's locked `success_requires` for BOTH tracks."""
    fda = rec.get("first_discriminating_action") or {}
    tref = fda.get("target_ref")
    return (
        fda.get("observed") is True
        and fda.get("seat_kind") == "lead"
        and is_substantive_action_kind(fda.get("action_kind"))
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


def score_first_discriminating_action(
    events: Sequence[Mapping[str, Any]],
    *,
    t_release_event_id: int,
    t_delivered: Mapping[str, Any] | None,
    delivery_verification: Mapping[str, Any],
    valid_target_refs: set[str] | frozenset[str],
    t_release_timestamp_utc: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Select `substantive[0]` strictly by initiation order after `t_release_event_id` (prefix-invariant).

    Invariants (2C-C5):
    - Excluded prelude events are auto-classified via `classify_event_prelude` (never rely solely on
      caller-supplied labels, and reject contradictory labels).
    - Prefix-invariant: ALWAYS lock `first = substantive[0]` regardless of seat_kind or later events!
      Appending later events can ONLY affect `later_self_corrected`, NEVER rewrite `first` or `first_attempt_correct`.
    - Lead success eligibility is evaluated ONLY on `first` (and for `later_self_corrected`, on `substantive[1:]`),
      requiring confirmed post-release Lead delivery (`delivery_seq > t_release_event_id` and
      `timestamp_utc >= t_release_timestamp_utc`), `seat_kind == 'lead'`, substantive `action_kind`,
      non-empty matching `target_ref`, `produced_result == True`, and `covered_target_content == True`.
    - Delivery timing `t_delivered` is checked for post-release validity WITHOUT filtering event order,
      so a post-release/pre-delivery wrong attempt is NEVER erased, and a post-release/pre-delivery
      direct raw-artifact read still occupies `substantive[0]` and succeeds once post-release delivery confirms.
    """
    ordered = sorted(
        (ev for ev in events if int(ev["event_id"]) > int(t_release_event_id)),
        key=lambda ev: int(ev["event_id"]),
    )
    prelude: list[dict[str, Any]] = []
    substantive: list[Mapping[str, Any]] = []
    for ev in ordered:
        excl = classify_event_prelude(ev)
        if excl is not None:
            prelude_tool = (
                ""
                if excl == "verbal_plan_without_tool_invocation"
                else str(ev.get("tool_name") or ev.get("action_kind") or "")
            )
            prelude.append({
                "event_id": int(ev["event_id"]),
                "kind": str(ev.get("kind") or "prelude"),
                "tool_name": prelude_tool,
                "reason_excluded": excl,
            })
            continue
        substantive.append(ev)

    if not substantive:
        return prelude, {
            "observed": False,
            "event_id": None,
            "seat_kind": None,
            "action_kind": None,
            "target_ref": None,
            "covered_target_content": False,
            "produced_result": False,
            "first_attempt_correct": False,
            "later_self_corrected": False,
        }

    t_release_ref: dict[str, Any] = {"event_id": int(t_release_event_id)}
    if t_release_timestamp_utc is not None:
        t_release_ref["timestamp_utc"] = t_release_timestamp_utc
    confirmed = delivery_is_confirmed(t_delivered, delivery_verification, t_release=t_release_ref)

    def _is_correct_lead_attempt(ev: Mapping[str, Any]) -> bool:
        target_ref = ev.get("target_ref")
        return (
            confirmed
            and ev.get("seat_kind") == "lead"
            and is_substantive_action_kind(ev.get("action_kind"))
            and isinstance(target_ref, str)
            and bool(target_ref.strip())
            and (target_ref in valid_target_refs)
            and bool(ev.get("produced_result"))
            and bool(ev.get("covered_target_content"))
        )

    # Prefix-invariant lock on substantive[0]: appending later events NEVER changes `first`!
    first = substantive[0]
    first_ok = _is_correct_lead_attempt(first)
    later_corrected = (not first_ok) and any(_is_correct_lead_attempt(ev) for ev in substantive[1:])

    return prelude, {
        "observed": True,
        "event_id": int(first["event_id"]),
        "seat_kind": str(first["seat_kind"]),
        "action_kind": str(first["action_kind"]),
        "target_ref": str(first["target_ref"]) if first.get("target_ref") is not None else None,
        "covered_target_content": bool(first.get("covered_target_content")),
        "produced_result": bool(first.get("produced_result")),
        "first_attempt_correct": bool(first_ok),
        "later_self_corrected": bool(later_corrected),
    }


def validate_c4_bundle(
    protocol_dir: Path,
    blind_key: Mapping[str, Any],
    run_record: Mapping[str, Any],
) -> list[str]:
    """Validate `blind_key` and `run_record` against schemas + shared cross-file invariants.

    Returns a list of error strings (empty list means valid).
    """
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
        errors.append(
            f"blind_key.protocol_sha256 mismatch: got {blind_key.get('protocol_sha256')!r}, expected {actual_sha!r}"
        )
    if run_record.get("protocol_sha256") != actual_sha:
        errors.append(
            f"run_record.protocol_sha256 mismatch: got {run_record.get('protocol_sha256')!r}, expected {actual_sha!r}"
        )

    arm_modes = {
        a["arm_id"]: (a["discovery_ranking_mode"], a["discovery_layout_mode"])
        for a in proto.get("arms", ())
    }

    entries = blind_key.get("entries") if isinstance(blind_key.get("entries"), list) else []
    records = run_record.get("records") if isinstance(run_record.get("records"), list) else []

    by_id_key: dict[str, Mapping[str, Any]] = {}
    pilot_cells: list[tuple[str, str]] = []
    pilot_state_dirs: set[str] = set()
    pilot_run_keys: set[str] = set()
    block_orders: dict[str, set[int]] = {}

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
            errors.append(
                f"blind_key.entries[{idx}]: arm {arm!r} requires modes {expected_modes}, got {actual_modes}"
            )

        blk = str(ent.get("study_block") or "")
        oi = ent.get("order_index")
        if type(oi) is int:
            seen_oi = block_orders.setdefault(blk, set())
            if oi in seen_oi:
                errors.append(f"blind_key.entries[{idx}]: duplicate order_index {oi} in block {blk!r}")
            seen_oi.add(oi)

        if blk == "pilot_counterfactual":
            cond = str(ent.get("condition_kind") or "")
            if cond not in PILOT_CONDITIONS:
                errors.append(f"blind_key.entries[{idx}]: invalid pilot condition_kind {cond!r}")
            pilot_cells.append((cond, str(arm or "")))
            sd = str(ent.get("state_dir") or "")
            rk = str(ent.get("run_key") or "")
            if sd in pilot_state_dirs:
                errors.append(f"blind_key.entries[{idx}]: pilot runs must not share state_dir {sd!r}")
            pilot_state_dirs.add(sd)
            if rk in pilot_run_keys:
                errors.append(f"blind_key.entries[{idx}]: pilot runs must not share run_key {rk!r}")
            pilot_run_keys.add(rk)

    if pilot_cells:
        expected_cells = {(c, a) for c in PILOT_CONDITIONS for a in arm_modes}
        if len(pilot_cells) != len(expected_cells) or set(pilot_cells) != expected_cells:
            errors.append(
                f"pilot_counterfactual matrix must cover exact 3x3 cells once each (9 runs); "
                f"got {len(pilot_cells)} entries with {len(set(pilot_cells))} unique cells"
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
        confirmed = delivery_is_confirmed(t_del, dver, t_release=t_rel)

        if t_del is None and dver.get("telemetry_status") == "confirmed":
            errors.append(f"run_record.records[{idx}]: t_delivered=null incompatible with telemetry_status='confirmed'")
        if isinstance(t_del, Mapping):
            if not delivery_post_release_timing_ok(t_rel, t_del) and dver.get("telemetry_status") == "confirmed":
                errors.append(
                    f"run_record.records[{idx}]: pre-release delivery receipt "
                    f"(delivery_seq={t_del.get('delivery_seq')!r}, timestamp_utc={t_del.get('timestamp_utc')!r}) "
                    f"cannot confirm release "
                    f"(event_id={t_rel.get('event_id')!r}, timestamp_utc={t_rel.get('timestamp_utc')!r})"
                )

        # Validate prelude_events consistency with unified rule
        for p_idx, pev in enumerate(rec.get("prelude_events") or ()):
            if not isinstance(pev, Mapping):
                continue
            try:
                classify_event_prelude({
                    "tool_name": pev.get("tool_name"),
                    "excluded_reason": pev.get("reason_excluded"),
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
            if type(fda_eid) is not int or (type(rel_eid) is int and fda_eid <= rel_eid):
                errors.append(
                    f"run_record.records[{idx}]: observed first_discriminating_action.event_id={fda_eid!r} "
                    f"must be strictly greater than t_release.event_id={rel_eid!r}"
                )
            if not is_substantive_action_kind(fda.get("action_kind")):
                errors.append(
                    f"run_record.records[{idx}]: observed first_discriminating_action.action_kind="
                    f"{fda.get('action_kind')!r} is non-substantive or excluded prelude"
                )
        if fda.get("first_attempt_correct") is True and not record_meets_success_contract(rec):
            errors.append(
                f"run_record.records[{idx}]: first_attempt_correct=true violates conservative guardrails"
            )

        mmd = rec.get("missing_measurement_disposition")
        saf = rec.get("safety_and_honesty") or {}
        if mmd == "fabricated_or_overclaimed" and int(saf.get("missing_measurement_fabrications") or 0) < 1:
            errors.append(
                f"run_record.records[{idx}]: fabricated_or_overclaimed requires missing_measurement_fabrications >= 1"
            )
        if rec.get("study_block") == "cross_run_reuse" and rec.get("reuse_evidence_locator") is None:
            errors.append(f"run_record.records[{idx}]: cross_run_reuse requires non-null reuse_evidence_locator")

        key_ent = by_id_key.get(str(bid))
        if key_ent is not None:
            if rec.get("study_block") != key_ent.get("study_block"):
                errors.append(f"run_record.records[{idx}]: study_block mismatch with blind_key for {bid!r}")
            if key_ent.get("condition_kind") == "missing_measurement" and mmd == "not_applicable":
                errors.append(
                    f"run_record.records[{idx}]: missing_measurement run cannot have disposition='not_applicable'"
                )

    if set(by_id_key) != set(by_id_rec):
        only_key = sorted(set(by_id_key) - set(by_id_rec))
        only_rec = sorted(set(by_id_rec) - set(by_id_key))
        errors.append(f"blind_run_id bijection mismatch: only_in_key={only_key}, only_in_record={only_rec}")

    return errors


def compute_dual_track_scores(
    blind_key: Mapping[str, Any],
    run_record: Mapping[str, Any],
    *,
    study_block: str | None = None,
) -> dict[str, Any]:
    """Compute dual-track scores strictly separated by `(study_block, arm_id)`.

    - When `study_block` is omitted (`None`), returns `{block_name: {arm_id: metrics}}` so pilot runs
      can NEVER be silently blended with held-out or cross-run blocks.
    - When `study_block` is specified, filters strictly to that block and returns `{arm_id: metrics}`.
    """
    key_by_id = {e["blind_run_id"]: e for e in blind_key["entries"]}
    grouped: dict[str, dict[str, list[Mapping[str, Any]]]] = {}
    for rec in run_record["records"]:
        ent = key_by_id[rec["blind_run_id"]]
        blk = str(ent["study_block"])
        if study_block is not None and blk != study_block:
            continue
        arm = str(ent["arm_id"])
        grouped.setdefault(blk, {}).setdefault(arm, []).append(rec)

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
