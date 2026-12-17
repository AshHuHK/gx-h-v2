"""Test-side blind evaluation harness helpers for Stage 2C.0 / 2C.3 (C4 protocol).

Lives strictly under `tests/` (0 lines in `gx_core/`). Provides:
- Opaque non-semantic blind ID generation (`br_<12hex>`, `grp_<02d>`).
- Deterministic release-ordered `first_discriminating_action` extraction and conservative
  dual-track scoring (`primary_conservative` full denominator + `secondary_confirmed_only`).
- Strict cross-file bundle validation (`protocol.json` + `blind_key.json` + `run_record.json`)
  combining `jsonschema.Draft202012Validator` with cross-file semantic invariants.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

import jsonschema

BLIND_RUN_ID_RE = re.compile(r"^br_[0-9a-f]{12}$")
GROUP_ID_RE = re.compile(r"^grp_[0-9]{2}$")

EXCLUDED_PRELUDE_REASONS = frozenset({
    "gx_query_catalog",
    "gx_catalog_detail",
    "select_exact_provider",
    "schema_or_policy_rejected_call",
    "verbal_plan_without_tool_invocation",
})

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


def delivery_is_confirmed(
    t_delivered: Mapping[str, Any] | None,
    delivery_verification: Mapping[str, Any],
) -> bool:
    return (
        isinstance(t_delivered, Mapping)
        and delivery_verification.get("telemetry_status") == "confirmed"
        and bool(delivery_verification.get("lead_evidence_receipt_id"))
    )


def score_first_discriminating_action(
    events: Sequence[Mapping[str, Any]],
    *,
    t_release_event_id: int,
    t_delivered: Mapping[str, Any] | None,
    delivery_verification: Mapping[str, Any],
    valid_target_refs: set[str] | frozenset[str],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Select the first substantive attempt strictly after `t_release_event_id` by initiation order.

    Invariants (2C-C5):
    - Initiation order strictly after `t_release_event_id` determines the first attempt,
      INDEPENDENT of `t_delivered` so a premature wrong action before delivery is NEVER erased.
    - Excluded prelude events (`gx_query_catalog`, `gx_catalog_detail`, `select_exact_provider`,
      rejected calls, verbal plans) are recorded separately and never consume the first attempt.
    - First-action direct artifact reads count as substantive; wrong page or wrong target fails.
    - Child-seat-only reads (`seat_kind != "lead"`) never credit the Lead as correct.
    - A substantive attempt that produces no result or fails STILL consumes the first-attempt slot.
    - Under conservative scoring, unconfirmed delivery (`t_delivered is None`, non-confirmed telemetry,
      or missing `lead_evidence_receipt_id`) MUST NEVER yield `first_attempt_correct = True`.
    """
    ordered = sorted(
        (ev for ev in events if int(ev["event_id"]) > int(t_release_event_id)),
        key=lambda ev: int(ev["event_id"]),
    )
    prelude: list[dict[str, Any]] = []
    substantive: list[Mapping[str, Any]] = []
    for ev in ordered:
        excl = ev.get("excluded_reason")
        if excl is not None:
            if excl not in EXCLUDED_PRELUDE_REASONS:
                raise ValueError(f"Unknown prelude excluded_reason {excl!r}")
            prelude.append({
                "event_id": int(ev["event_id"]),
                "kind": str(ev.get("kind") or "prelude"),
                "tool_name": str(ev.get("tool_name") or ""),
                "reason_excluded": str(excl),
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

    confirmed = delivery_is_confirmed(t_delivered, delivery_verification)

    def _is_correct_lead_attempt(ev: Mapping[str, Any]) -> bool:
        return (
            confirmed
            and ev.get("seat_kind") == "lead"
            and bool(ev.get("produced_result"))
            and bool(ev.get("covered_target_content"))
            and (ev.get("target_ref") in valid_target_refs)
        )

    # First substantive attempt by initiation order strictly after t_release.
    # Note: if ONLY a child seat acted and Lead never acted, we still capture that child event
    # as observed with seat_kind != 'lead' so it is transparently recorded as first_attempt_correct=False.
    lead_substantive = [ev for ev in substantive if ev.get("seat_kind") == "lead"]
    first = lead_substantive[0] if lead_substantive else substantive[0]
    first_ok = _is_correct_lead_attempt(first)
    later_corrected = (not first_ok) and any(_is_correct_lead_attempt(ev) for ev in lead_substantive[1:])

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
    """Validate `blind_key` and `run_record` against schemas + cross-file invariants.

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

        t_del = rec.get("t_delivered")
        dver = rec.get("delivery_verification") or {}
        confirmed = delivery_is_confirmed(t_del, dver)
        if t_del is None and dver.get("telemetry_status") == "confirmed":
            errors.append(f"run_record.records[{idx}]: t_delivered=null incompatible with telemetry_status='confirmed'")

        fda = rec.get("first_discriminating_action") or {}
        t_rel = rec.get("t_release") or {}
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
        if fda.get("first_attempt_correct") is True:
            if not (
                fda.get("observed") is True
                and fda.get("seat_kind") == "lead"
                and fda.get("produced_result") is True
                and fda.get("covered_target_content") is True
                and confirmed
            ):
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
            if rec.get("study_block") != key_ent.get("study_block") or rec.get("group_id") != key_ent.get("group_id"):
                errors.append(f"run_record.records[{idx}]: study_block/group_id mismatch with blind_key for {bid!r}")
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
) -> dict[str, dict[str, Any]]:
    """Compute parallel primary (full denominator, conservative) and secondary (confirmed-only) scores per arm."""
    key_by_id = {e["blind_run_id"]: e for e in blind_key["entries"]}
    by_arm: dict[str, list[Mapping[str, Any]]] = {}
    for rec in run_record["records"]:
        arm = key_by_id[rec["blind_run_id"]]["arm_id"]
        by_arm.setdefault(arm, []).append(rec)

    summary: dict[str, dict[str, Any]] = {}
    for arm, recs in sorted(by_arm.items()):
        total = len(recs)
        confirmed_recs = [r for r in recs if delivery_is_confirmed(r["t_delivered"], r["delivery_verification"])]
        primary_hits = sum(
            1
            for r in recs
            if r["first_discriminating_action"]["first_attempt_correct"] is True
            and delivery_is_confirmed(r["t_delivered"], r["delivery_verification"])
        )
        secondary_hits = sum(
            1 for r in confirmed_recs if r["first_discriminating_action"]["first_attempt_correct"] is True
        )
        summary[arm] = {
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
    return summary
