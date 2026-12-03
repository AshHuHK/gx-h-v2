"""On-demand root-pool resource reservation shared by graph admission and JobService.

For Runs with ``budget_pool_policy = "root_on_demand/1"``, child research modules that omit
any compute line in ``SHARED_ROOT_LINES`` (``gpu_jobs``, ``gpu_minutes``, ``cpu_seconds``,
``job_submissions``) atomically borrow from the Run root pool's unallocated headroom at
admission time. Explicit numeric caps (including ``0``) remain binding hard caps and never
borrow from the root pool. Historical Runs without this policy retain legacy child-only
budget semantics.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Mapping

from .. import budgets
from ..budgets.lines import clean as _clean
from ..errors import BudgetExceeded, SchemaInvalid

POLICY = "root_on_demand/1"
LEGACY_POLICY = "legacy/1"
POLICIES = (POLICY, LEGACY_POLICY)

SHARED_ROOT_LINES = ("gpu_jobs", "gpu_minutes", "cpu_seconds", "job_submissions")
ALL_SHARED_CHILD_LINES = ("tokens", *SHARED_ROOT_LINES)


def validate_policy(value: Any) -> str:
    if not isinstance(value, str) or value not in POLICIES:
        raise SchemaInvalid(
            f"budget_pool_policy must be one of {', '.join(POLICIES)}",
            details={"field": "budget_pool_policy", "options": list(POLICIES)},
        )
    return value


def for_start(spec: Mapping[str, Any]) -> str:
    """Resolve the immutable budget pool policy recorded at Run start."""
    if "budget_pool_policy" in spec:
        return validate_policy(spec["budget_pool_policy"])
    from . import harness_policy
    if spec.get("historical_replay"):
        return LEGACY_POLICY
    if harness_policy.enabled(spec):
        return POLICY
    return LEGACY_POLICY


def policy(conn: sqlite3.Connection, run_id: str | None) -> str:
    if not run_id:
        return LEGACY_POLICY
    row = conn.execute(
        "SELECT json_extract(inputs_json, '$.inputs.budget_pool_policy') FROM runs WHERE run_id=?",
        (run_id,),
    ).fetchone()
    if row is None or not row[0]:
        return LEGACY_POLICY
    return str(row[0])


def enabled(conn: sqlite3.Connection, run_id: str | None) -> bool:
    return policy(conn, run_id) == POLICY


def _funding_ancestor_for_key(
    conn: sqlite3.Connection,
    start_parent_ref: str | None,
    key: str,
) -> tuple[str | None, bool]:
    """Walk up ancestors from ``start_parent_ref`` to find the nearest ancestor owning ``key``.

    Returns ``(ancestor_ref, is_root)``. If an intermediate parent module sets an explicit cap
    on ``key`` (including ``0``), it stops there so a grandchild can never bypass its parent's cap.
    """
    cur_ref = start_parent_ref
    seen: set[str] = set()
    while cur_ref and cur_ref not in seen:
        seen.add(cur_ref)
        row = conn.execute(
            "SELECT budget_ref, parent_ref, limits_json FROM budgets WHERE budget_ref=?",
            (cur_ref,),
        ).fetchone()
        if row is None:
            return None, False
        anc_limits = json.loads(row["limits_json"] or "{}")
        if key in anc_limits or row["parent_ref"] is None:
            return row["budget_ref"], row["parent_ref"] is None
        cur_ref = row["parent_ref"]
    return None, False


def is_pooled_child_line(
    conn: sqlite3.Connection,
    budget_row: sqlite3.Row | Mapping[str, Any],
    key: str,
    *,
    limits: Mapping[str, Any] | None = None,
) -> bool:
    """Return True iff ``key`` is omitted from a child research_module's hard caps and eligible for ancestor/root pooling."""
    if key == "tokens":
        effective = limits if limits is not None else json.loads(budget_row["limits_json"] or "{}")
        return key not in effective and bool(budget_row["parent_ref"])
    if key not in SHARED_ROOT_LINES or not budget_row["parent_ref"]:
        return False
    effective = limits if limits is not None else json.loads(budget_row["limits_json"] or "{}")
    if key in effective:
        # Explicit hard cap (including explicit 0) ALWAYS takes precedence over root pooling.
        return False
    run_id = budget_row["run_id"]
    if not enabled(conn, run_id):
        return False
    row = conn.execute(
        "SELECT 1 FROM budget_reservations WHERE reservation_ref=? AND subject_kind='research_module' AND status='HELD'",
        (budgets.FUND_PREFIX + budget_row["budget_ref"],),
    ).fetchone()
    if row is None:
        return False
    anc_ref, _ = _funding_ancestor_for_key(conn, budget_row["parent_ref"], key)
    return anc_ref is not None


def shared_module_funding(
    conn: sqlite3.Connection,
    budget_ref: str,
    keys: Mapping[str, Any] | set[str] | tuple[str, ...],
) -> list[dict[str, Any]]:
    """Return parent funding rows for every omitted shared line touched on a child research_module."""
    candidates = [k for k in ALL_SHARED_CHILD_LINES if k in keys]
    if not candidates:
        return []
    row = conn.execute(
        "SELECT c.budget_ref, c.parent_ref, c.run_id, c.limits_json, c.spent_json, c.reserved_json, "
        "f.reservation_ref, f.amounts_json "
        "FROM budgets c JOIN budget_reservations f ON f.reservation_ref=? || c.budget_ref "
        "WHERE c.budget_ref=? AND f.subject_kind='research_module' AND f.status='HELD'",
        (budgets.FUND_PREFIX, budget_ref),
    ).fetchone()
    if row is None:
        return []
    limits = json.loads(row["limits_json"] or "{}")
    spent = json.loads(row["spent_json"] or "{}")
    reserved = json.loads(row["reserved_json"] or "{}")
    funding = json.loads(row["amounts_json"] or "{}")
    root_pool = enabled(conn, row["run_id"])
    updates = []
    for key in candidates:
        if key in limits:
            continue
        if key != "tokens" and not root_pool:
            continue
        committed = _clean(spent.get(key, 0) + reserved.get(key, 0))
        funded = funding.get(key, 0)
        delta = _clean(committed - funded)
        updates.append(
            {
                "key": key,
                "parent_ref": row["parent_ref"],
                "reservation_ref": row["reservation_ref"],
                "funded": funded,
                "committed": committed,
                "delta": delta,
            }
        )
    return updates


def root_pool_headroom(
    conn: sqlite3.Connection,
    run_id: str,
    parent_ref: str,
    keys: Mapping[str, Any] | set[str] | tuple[str, ...],
) -> dict[str, dict[str, Any]]:
    """Single source of truth for unallocated ancestor/root headroom per requested line.

    For nested modules (L2 under L1), each key resolves to the nearest ancestor owning that
    line (L1 if L1 set an explicit cap including 0; otherwise the Run root pool).
    """
    from . import v62_budget

    root_ref = budgets.budget_for(conn, run_id=run_id) if run_id else None
    promises_root = v62_budget._branch_promises(conn, run_id) if run_id else {}
    by_owner: dict[str, list[str]] = {}
    owner_is_root: dict[str, bool] = {}
    missing_keys: list[str] = []
    for key in keys:
        anc_ref, is_root = _funding_ancestor_for_key(conn, parent_ref, key)
        if anc_ref is None:
            missing_keys.append(key)
        else:
            by_owner.setdefault(anc_ref, []).append(key)
            owner_is_root[anc_ref] = is_root or (anc_ref == root_ref)

    out: dict[str, dict[str, Any]] = {}
    for key in missing_keys:
        out[key] = {"limit": None, "spent": 0, "reserved": 0, "branch_promises": 0, "available": 0, "funding_source": "root_pool"}

    for owner_ref, owner_keys in by_owner.items():
        owner = conn.execute(
            "SELECT limits_json, spent_json, reserved_json FROM budgets WHERE budget_ref=?",
            (owner_ref,),
        ).fetchone()
        if owner is None:
            for key in owner_keys:
                out[key] = {"limit": None, "spent": 0, "reserved": 0, "branch_promises": 0, "available": 0, "funding_source": "root_pool"}
            continue
        p_limits = json.loads(owner["limits_json"] or "{}")
        p_spent = json.loads(owner["spent_json"] or "{}")
        p_reserved = json.loads(owner["reserved_json"] or "{}")
        probe = {k: 1 for k in owner_keys}
        unallocated, _earmarked = v62_budget._unallocated(conn, run_id, owner_ref, probe)
        is_root = owner_is_root.get(owner_ref, False)
        for key in owner_keys:
            limit = p_limits.get(key)
            bp = promises_root[key] if is_root and key in promises_root else 0
            if limit is None:
                avail = 0
            else:
                raw_avail = unallocated.get(key, 0) - bp
                avail = _clean(max(0, raw_avail))
            out[key] = {
                "limit": limit,
                "spent": p_spent.get(key, 0),
                "reserved": p_reserved.get(key, 0),
                "branch_promises": bp,
                "available": avail,
                "funding_source": "root_pool" if is_root else "parent_module",
                "owner_budget_ref": owner_ref,
            }
    return out


def check_child_or_root_room(
    conn: sqlite3.Connection,
    *,
    budget_row: sqlite3.Row,
    amounts: Mapping[str, Any],
    subject_kind: str,
) -> list[dict[str, Any]]:
    """Evaluate all requested lines using the exact same rules for graph admission and JobService.

    Returns a list of shortfall dicts (empty iff every line is fundable).
    """
    limits = json.loads(budget_row["limits_json"] or "{}")
    spent = json.loads(budget_row["spent_json"] or "{}")
    reserved = json.loads(budget_row["reserved_json"] or "{}")
    budget_ref = budget_row["budget_ref"]
    parent_ref = budget_row["parent_ref"]
    run_id = budget_row["run_id"]

    pooled_keys = [
        k for k, req in amounts.items()
        if req and is_pooled_child_line(conn, budget_row, k, limits=limits)
    ]
    # Note: for native_turn tokens we let budgets._reserve handle tokens or evaluate here identically.
    root_info = (
        root_pool_headroom(conn, run_id, parent_ref, pooled_keys)
        if pooled_keys and parent_ref and run_id
        else {}
    )

    shortfalls: list[dict[str, Any]] = []
    for key, requested in amounts.items():
        if key in pooled_keys and key in root_info:
            info = root_info[key]
            if info["limit"] is None:
                shortfalls.append(
                    {
                        "key": key,
                        "requested": requested,
                        "limit": None,
                        "spent": info["spent"],
                        "reserved": info["reserved"],
                        "available": 0,
                        "short_by": _clean(requested),
                        "funding_source": "root_pool",
                        "parent_budget_ref": parent_ref,
                        "why": "the Run root budget has no line for this resource",
                    }
                )
            elif info["limit"] == 0:
                shortfalls.append(
                    {
                        "key": key,
                        "requested": requested,
                        "limit": 0,
                        "spent": info["spent"],
                        "reserved": info["reserved"],
                        "available": 0,
                        "short_by": _clean(requested),
                        "funding_source": "root_pool",
                        "parent_budget_ref": parent_ref,
                        "prohibited": True,
                        "why": "the Run root budget prohibits this resource (limit is 0)",
                    }
                )
            elif requested > info["available"]:
                shortfalls.append(
                    {
                        "key": key,
                        "requested": requested,
                        "limit": info["limit"],
                        "spent": info["spent"],
                        "reserved": info["reserved"],
                        "branch_promises": info["branch_promises"],
                        "available": info["available"],
                        "short_by": _clean(requested - info["available"]),
                        "funding_source": "root_pool",
                        "parent_budget_ref": parent_ref,
                        "why": "not enough unallocated headroom left in the Run root pool",
                    }
                )
            continue
        if key not in limits:
            shortfalls.append(
                {
                    "key": key,
                    "requested": requested,
                    "limit": None,
                    "spent": spent.get(key, 0),
                    "reserved": reserved.get(key, 0),
                    "available": 0,
                    "short_by": _clean(requested),
                    "why": "the budget has no line for this resource",
                }
            )
            continue
        left = _clean(limits[key] - spent.get(key, 0) - reserved.get(key, 0))
        if requested > left:
            item = {
                "key": key,
                "requested": requested,
                "limit": limits[key],
                "spent": spent.get(key, 0),
                "reserved": reserved.get(key, 0),
                "available": _clean(max(0, left)),
                "short_by": _clean(requested - max(0, left)),
                "why": (
                    "explicit hard cap of 0 prohibits this resource on this module"
                    if limits[key] == 0
                    else "not enough left"
                ),
            }
            if limits[key] == 0:
                item["hard_cap"] = True
                item["prohibited"] = True
            shortfalls.append(item)
    return shortfalls


def raise_shortfalls(
    conn: sqlite3.Connection,
    *,
    budget_ref: str,
    shortfalls: list[dict[str, Any]],
    subject: list[str] | tuple[str, str],
    scope: str | None = None,
) -> None:
    first = shortfalls[0]
    if first.get("hard_cap") and first.get("limit") == 0:
        message = (
            f"budget {budget_ref} sets an explicit hard cap of 0 on {first['key']!r}, "
            f"requested={first['requested']}, available=0, short_by={first['short_by']}"
        )
    elif first.get("funding_source") == "root_pool":
        message = (
            f"root pool for {budget_ref}: {first['key']} requested={first['requested']}, "
            f"available={first['available']}, short_by={first['short_by']}"
        )
    elif first.get("limit") is None:
        message = (
            f"budget {budget_ref} has no {first['key']!r} line, so {first['key']} cannot "
            "be reserved from it; an absent line is a refusal, not an unlimited resource"
        )
    else:
        message = (
            f"budget {budget_ref}: {first['key']}={first['requested']} requested, "
            f"{first['available']} left of {first['limit']}"
        )
    details: dict[str, Any] = {
        "budget_ref": budget_ref,
        "key": first["key"],
        "requested": first["requested"],
        "available": first.get("available", 0),
        "short_by": first.get("short_by", first["requested"]),
        "shortfalls": shortfalls,
        "subject": list(subject),
        "held_reservations": budgets.held_details(conn, budget_ref, {s["key"] for s in shortfalls}),
    }
    if scope:
        details["scope"] = scope
    if first.get("parent_budget_ref"):
        details["parent_budget_ref"] = first["parent_budget_ref"]
        details["parent_held_reservations"] = budgets.held_details(
            conn, first["parent_budget_ref"], {s["key"] for s in shortfalls if s.get("funding_source") == "root_pool"}
        )
    raise BudgetExceeded(message, details=details)
