"""Transactional budget reservation, settlement, DUE debt retry, and release for GX v2."""
from __future__ import annotations

import math
from numbers import Real
from typing import Any, Mapping

from ..domain import ids
from ..errors import BudgetExceeded, IdempotencyConflict, IllegalTransition, SchemaInvalid, StoreUnavailable
from .store import Store, strict_json_dumps, strict_json_loads

DIGITS = 9


def clean_amount(value: float) -> float | int:
    rounded = round(float(value), DIGITS)
    return int(rounded) if float(rounded).is_integer() else rounded


def budget_line(limit: float, spent: float = 0, reserved: float = 0) -> dict[str, Any]:
    for name, val in (("limit", limit), ("spent", spent), ("reserved", reserved)):
        if isinstance(val, bool) or not isinstance(val, Real) or not math.isfinite(float(val)):
            raise TypeError(f"budget line {name} must be finite number, got {val!r}")
    lim_, sp_, res_ = float(limit), float(spent), float(reserved)
    avail = clean_amount(lim_ - sp_ - res_)
    prohibited = lim_ <= 0
    return {"available": avail, "exhausted": avail <= 0, "prohibited": prohibited, "broken": prohibited and sp_ > 0}


def _validate_amounts(amounts: Mapping[str, Any], *, label: str) -> dict[str, float | int]:
    cleaned: dict[str, float | int] = {}
    for key, val in amounts.items():
        if not isinstance(key, str) or not key:
            raise SchemaInvalid(f"{label} key must be a non-empty string")
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)) or float(val) < 0:
            raise SchemaInvalid(f"{label}.{key} must be a non-negative finite number, got {val!r}")
        cleaned[key] = clean_amount(float(val))
    return cleaned


class BudgetLedger:
    """Budget accounting backed by `budgets` and `budget_reservations`."""

    def __init__(self, store: Store) -> None:
        self.store = store

    def init_budget(self, budget_ref: str, limits: Mapping[str, float | int], *, spent: Mapping[str, float | int] | None = None) -> dict[str, Any]:
        lim = _validate_amounts(limits, label="limits")
        sp = _validate_amounts(spent or {k: 0 for k in lim}, label="spent")
        for k in lim:
            sp.setdefault(k, 0)
        with self.store.tx():
            self.store.conn.execute(
                "INSERT INTO budgets(budget_ref, limits_json, spent_json) VALUES (?, ?, ?)",
                (budget_ref, strict_json_dumps(lim), strict_json_dumps(sp)),
            )
        return self.state(budget_ref)

    def state(self, budget_ref: str) -> dict[str, Any]:
        row = self.store.conn.execute("SELECT limits_json, spent_json FROM budgets WHERE budget_ref=?", (budget_ref,)).fetchone()
        if row is None:
            raise KeyError(f"unknown budget_ref: {budget_ref}")
        limits = strict_json_loads(row["limits_json"], require_object=True)
        spent = strict_json_loads(row["spent_json"], require_object=True)
        reserved: dict[str, float] = {k: 0.0 for k in limits}
        for r in self.store.conn.execute(
            "SELECT amounts_json FROM budget_reservations WHERE budget_ref=? AND status IN ('ACTIVE', 'DUE')", (budget_ref,)
        ).fetchall():
            for k, v in strict_json_loads(r["amounts_json"], require_object=True).items():
                reserved[k] = reserved.get(k, 0.0) + float(v)
        line_map, available, reserved_clean = {}, {}, {}
        for k in sorted(set(limits) | set(spent) | set(reserved)):
            info = budget_line(float(limits.get(k, 0)), float(spent.get(k, 0)), float(reserved.get(k, 0)))
            line_map[k] = info
            available[k] = info["available"]
            reserved_clean[k] = clean_amount(float(reserved.get(k, 0)))
        return {"budget_ref": budget_ref, "limits": limits, "spent": spent, "reserved": reserved_clean, "available": available, "lines": line_map}

    def get_reservation(self, reservation_ref: str) -> dict[str, Any]:
        row = self.store.conn.execute("SELECT * FROM budget_reservations WHERE reservation_ref=?", (reservation_ref,)).fetchone()
        if row is None:
            raise KeyError(f"unknown reservation_ref: {reservation_ref}")
        return {
            "reservation_ref": row["reservation_ref"], "budget_ref": row["budget_ref"], "job_id": row["job_id"],
            "status": row["status"], "amounts": strict_json_loads(row["amounts_json"], require_object=True),
            "actual": strict_json_loads(row["actual_json"], require_object=True) if row["actual_json"] else None,
        }

    def reservation_for_job(self, job_id: str) -> dict[str, Any] | None:
        row = self.store.conn.execute("SELECT reservation_ref FROM budget_reservations WHERE job_id=?", (job_id,)).fetchone()
        return None if row is None else self.get_reservation(row["reservation_ref"])

    def reserve(
        self, budget_ref: str, job_id: str, amounts: Mapping[str, float | int], *, reservation_ref: str | None = None
    ) -> dict[str, Any]:
        req = _validate_amounts(amounts, label="reserve")
        res_ref = reservation_ref or ids.new_id("reservation")
        with self.store.tx():
            existing = self.store.conn.execute("SELECT reservation_ref FROM budget_reservations WHERE job_id=?", (job_id,)).fetchone()
            if existing is not None:
                raise IdempotencyConflict(f"job {job_id} already holds reservation {existing['reservation_ref']}")
            st = self.state(budget_ref)
            for key, needed in req.items():
                if float(needed) <= 0:
                    continue
                if key not in st["limits"]:
                    raise BudgetExceeded(f"budget {budget_ref} does not permit resource {key!r}")
                info = st["lines"][key]
                if info["prohibited"] or float(info["available"]) < float(needed):
                    raise BudgetExceeded(f"budget {budget_ref} insufficient for {key}: needed {needed}, available {info['available']}")
            self.store.conn.execute(
                "INSERT INTO budget_reservations(reservation_ref, budget_ref, job_id, status, amounts_json, actual_json) "
                "VALUES (?, ?, ?, 'ACTIVE', ?, NULL)",
                (res_ref, budget_ref, job_id, strict_json_dumps(req)),
            )
        return self.get_reservation(res_ref)

    def mark_due(self, reservation_ref: str, actual: Mapping[str, float | int] | None) -> dict[str, Any]:
        """Record unsettled usage debt while keeping the reservation held."""
        act_str = strict_json_dumps(_validate_amounts(actual, label="actual")) if actual is not None else None
        with self.store.tx():
            res = self.get_reservation(reservation_ref)
            if res["status"] == "SETTLED":
                return res
            if res["status"] == "RELEASED":
                raise IllegalTransition(f"cannot mark RELEASED reservation {reservation_ref} as DUE")
            self.store.conn.execute("UPDATE budget_reservations SET status='DUE', actual_json=? WHERE reservation_ref=?", (act_str, reservation_ref))
        return self.get_reservation(reservation_ref)

    def settle(self, reservation_ref: str, actual: Mapping[str, float | int] | None, *, fail_before_spend: bool = False) -> dict[str, Any]:
        """Idempotently settle actual usage; unknown usage (None) stays held, never zeroed."""
        with self.store.tx():
            res = self.get_reservation(reservation_ref)
            if res["status"] == "SETTLED":
                return {**res, "already_settled": True}
            if res["status"] == "RELEASED":
                raise IllegalTransition(f"cannot settle RELEASED reservation {reservation_ref}")
            if actual is None:
                return {**res, "already_settled": False, "unknown_usage": True}
            clean_actual = _validate_amounts(actual, label="actual")
            if fail_before_spend:
                self.store.conn.execute(
                    "UPDATE budget_reservations SET status='DUE', actual_json=? WHERE reservation_ref=?",
                    (strict_json_dumps(clean_actual), reservation_ref),
                )
        if fail_before_spend:
            raise StoreUnavailable(f"budget settlement deferred as DUE for {reservation_ref}")
        with self.store.tx():
            res = self.get_reservation(reservation_ref)
            if res["status"] == "SETTLED":
                return {**res, "already_settled": True}
            spent = strict_json_loads(
                self.store.conn.execute("SELECT spent_json FROM budgets WHERE budget_ref=?", (res["budget_ref"],)).fetchone()["spent_json"],
                require_object=True,
            )
            for k, v in clean_actual.items():
                spent[k] = clean_amount(float(spent.get(k, 0)) + float(v))
            self.store.conn.execute("UPDATE budgets SET spent_json=? WHERE budget_ref=?", (strict_json_dumps(spent), res["budget_ref"]))
            self.store.conn.execute(
                "UPDATE budget_reservations SET status='SETTLED', actual_json=? WHERE reservation_ref=?",
                (strict_json_dumps(clean_actual), reservation_ref),
            )
        return {**self.get_reservation(reservation_ref), "already_settled": False}

    def settle_due(self, reservation_ref: str) -> dict[str, Any]:
        res = self.get_reservation(reservation_ref)
        if res["status"] == "SETTLED":
            return {**res, "already_settled": True}
        if res["status"] != "DUE":
            raise IllegalTransition(f"reservation {reservation_ref} is {res['status']}, not DUE")
        return self.settle(reservation_ref, res["actual"])

    def release(self, reservation_ref: str) -> dict[str, Any]:
        """Release reservation strictly for an unstarted job (zero spend)."""
        with self.store.tx():
            res = self.get_reservation(reservation_ref)
            if res["status"] == "RELEASED":
                return res
            if res["status"] in ("SETTLED", "DUE"):
                raise IllegalTransition(f"cannot release reservation {reservation_ref} in state {res['status']}")
            self.store.conn.execute(
                "UPDATE budget_reservations SET status='RELEASED', actual_json='{}' WHERE reservation_ref=?", (reservation_ref,)
            )
        return self.get_reservation(reservation_ref)


__all__ = ["BudgetLedger", "DIGITS", "budget_line", "clean_amount"]
