"""Enforce the station's recorded objective screen for generative design families.

The screen is not computed here. ``orchestration/service.run_start`` already runs
``planning.objective.screen`` for every Run and records the result on the objective, and a
``BLOCKED`` result refuses admission there. Measured on 2026-11-28, a
``NEEDS_HUMAN_REVIEW`` result was recorded and then not enforced: a Goal whose text tripped
a biosafety tripwire still started and went ACTIVE, because ``require_confirmed`` has no
caller and nothing moves the objective out of DRAFT.

This module closes that gap for the method families ``config/design_screen.json`` lists. It
re-screens nothing and adds no second policy: it reads the result the station already wrote
and refuses the capability while that result stands.

Ownership: the capability declares its family in its own method card; the station decides
which families need a cleared objective. A plugin cannot exempt itself.
"""
from __future__ import annotations

import json
from typing import Any

from .. import config
from ..errors import PolicyScreenBlocked

CONFIG_NAME = "design_screen.json"
SCHEMA = "gx.design_screen_policy/1"


def policy() -> dict[str, Any]:
    """The station's list, or an empty policy when the station installs none."""
    path = config.CONFIG_DIR / CONFIG_NAME
    if not path.is_file():
        return {"families": [], "blocking_results": [], "unscreened_is_blocking": False}
    document = json.loads(path.read_text(encoding="utf-8"))
    if document.get("schema") != SCHEMA:
        raise PolicyScreenBlocked(
            f"{CONFIG_NAME} must declare schema {SCHEMA}",
            details={"reason": "design_screen_policy_schema", "observed": document.get("schema")})
    return document


def families() -> dict[str, str]:
    """family -> why the station requires a cleared objective for it."""
    return {row["family"]: row.get("why", "") for row in policy().get("families", [])}


def _family(conn, capability: str) -> str | None:
    from ..capabilities import registry

    try:
        return registry.method_card(conn, capability).get("family")
    except Exception:
        # A capability this station cannot resolve is refused by its own owner, with a
        # better message than this gate could give. Do not mask that refusal.
        return None


def require(conn, run_id: str, capability: str) -> dict[str, Any] | None:
    """Refuse a listed family while the Run's recorded screen stands against it.

    Returns the screen facts when the capability is listed and permitted, or None when the
    family is not listed at all. Raises PolicyScreenBlocked otherwise.
    """
    document = policy()
    listed = {row["family"]: row.get("why", "") for row in document.get("families", [])}
    if not listed:
        return None
    family = _family(conn, capability)
    if family is None or family not in listed:
        return None

    from ..planning import objective

    blocking = set(document.get("blocking_results", []))
    record = objective.for_run(conn, run_id)
    if record is None:
        if not document.get("unscreened_is_blocking"):
            return None
        raise PolicyScreenBlocked(
            f"{capability} is a {family} method and this Run carries no screened objective, so "
            "no cleared screen can be shown for it",
            details={"reason": "design_screen_unscreened", "capability": capability,
                     "family": family, "why_listed": listed[family], "run_id": run_id})
    screen = record.get("screen") or {}
    result = screen.get("result")
    if result in blocking or record["status"] in blocking:
        raise PolicyScreenBlocked(
            f"{capability} is a {family} method and the objective of this Run is "
            f"{result or record['status']}; it waits for a person",
            details={"reason": "design_screen_not_cleared", "capability": capability,
                     "family": family, "why_listed": listed[family],
                     "screen_result": result, "objective_status": record["status"],
                     "objective_id": record["objective_id"],
                     "approval_id": record.get("approval_id"),
                     "findings": [
                         {key: finding.get(key) for key in ("axis", "result", "tripwire", "id")
                          if key in finding}
                         for finding in (screen.get("findings") or [])][:8],
                     "policy": CONFIG_NAME})
    return {"family": family, "screen_result": result, "objective_status": record["status"],
            "objective_id": record["objective_id"]}
