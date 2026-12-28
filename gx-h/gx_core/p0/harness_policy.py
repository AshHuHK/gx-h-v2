"""Freeze the research control contract independently of scientific evidence grading."""
from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping

VERSION = "gx.harness/3"

_EFFORT_COMMON_GUIDANCE = (
    "Lead autonomously adjusts exploration volume based on the task, budget, and accumulated evidence "
    "(adding, replacing, or stopping routes as intermediate evidence warrants). "
    "Deterministic steps do not need repetition; converge once conclusions stabilize or additional "
    "exploration is unlikely to change the choice. "
    "All efforts share PI-granted permissions and budget, with no fixed tool count, channel count, or required order."
)


@dataclass(frozen=True)
class EffortProfile:
    """Single immutable definition of one research effort level."""

    effort: str
    legacy_parallel: int
    legacy_rounds: int
    autonomous_parallel: int
    autonomous_rounds: int
    formal_rounds: bool
    targets: Mapping[str, Any]
    guidance: str

    def limits(self, *, autonomous: bool) -> tuple[int, int]:
        if autonomous:
            return (self.autonomous_parallel, self.autonomous_rounds)
        return (self.legacy_parallel, self.legacy_rounds)


MODULE_POLICY_DEFAULTS: Mapping[str, int] = MappingProxyType({
    "report_bytes": 4096,
    "brief_bytes": 65536,
    "catalog_limit": 15,
    "catalog_bytes": 8192,
    "no_progress_rounds": 2,
})

MODULE_POLICY_MINIMUMS: Mapping[str, int] = MappingProxyType({
    "report_bytes": 512,
    "brief_bytes": 4096,
    "catalog_limit": 1,
    "catalog_bytes": 256,
    "max_parallel": 0,
    "max_rounds": 0,
    "no_progress_rounds": 1,
})

EFFORT_PROFILES: Mapping[str, EffortProfile] = MappingProxyType({
    "quick": EffortProfile(
        effort="quick",
        legacy_parallel=0,
        legacy_rounds=0,
        autonomous_parallel=1,
        autonomous_rounds=1,
        formal_rounds=False,
        targets=MappingProxyType({
            "multi_seed": False,
            "beyond_top1": True,
            "evaluate_before_filtering": True,
            "route_coverage": "focused_primary",
            "sampling_scale": "lean",
        }),
        guidance=(
            "PI effort=quick: prioritize obtaining the first usable direct evidence on a focused primary route; "
            "keep branching and sampling lean unless an error or key ambiguity prevents a usable answer. "
            "Retain multiple candidate outputs where supported and evaluate before filtering rather than pre-truncating to top-1. "
            "Apply concrete numeric sample counts only when an explicit run asks for a specific scale. "
            + _EFFORT_COMMON_GUIDANCE
        ),
    ),
    "medium": EffortProfile(
        effort="medium",
        legacy_parallel=4,
        legacy_rounds=3,
        autonomous_parallel=4,
        autonomous_rounds=3,
        formal_rounds=True,
        targets=MappingProxyType({
            "multi_seed": True,
            "beyond_top1": True,
            "evaluate_before_filtering": True,
            "route_coverage": "representative_routes",
            "sampling_scale": "representative_diverse",
        }),
        guidance=(
            "PI effort=medium: at key choice points that affect outcomes, compare representative complementary "
            "methods, models, or routes and retain diverse candidates rather than narrowing to top-1 only. "
            "For strongly stochastic steps, check result stability across multiple distinct seeds. "
            "Explore a representative batch of candidates, evaluate before filtering with task-appropriate metrics, "
            "and carry top-performing and representatively diverse candidates forward. "
            "When independent methods diverge in ways that affect selection, run targeted controls or ablations. "
            "Consider competing explanations when they would change the decision. "
            "Choose the next measurement that best distinguishes them. "
            "Reuse valid results and refine the approach when new evidence warrants it. "
            "Apply explicit numeric sample-count targets only when a run explicitly requests scale. "
            + _EFFORT_COMMON_GUIDANCE
        ),
    ),
    "deep": EffortProfile(
        effort="deep",
        legacy_parallel=6,
        legacy_rounds=5,
        autonomous_parallel=6,
        autonomous_rounds=5,
        formal_rounds=True,
        targets=MappingProxyType({
            "multi_seed": True,
            "beyond_top1": True,
            "evaluate_before_filtering": True,
            "route_coverage": "broad_routes_and_disagreement",
            "sampling_scale": "broad_until_stable",
        }),
        guidance=(
            "PI effort=deep: across key choice points, achieve broader coverage of substantively distinct routes, "
            "stochasticity, and model disagreements, and converge once accumulated evidence stabilizes. "
            "For stochastic steps that affect conclusions, use multiple distinct seeds and broader sampling where informative. "
            "Evaluate before filtering and carry high-scoring candidates, representatives from distinct routes, and "
            "candidates where models clearly disagree forward rather than narrowing to top-1 only. "
            "Consider competing explanations when they would change the decision. "
            "Choose the next measurement that best distinguishes them. "
            "Reuse valid results and refine the approach when new evidence warrants it. "
            "Combine task-appropriate metrics, consensus across independent methods, cross-seed stability, and "
            "necessary ablations to determine under which conditions conclusions hold; apply explicit numeric floors "
            "only when a run requests specific scale. "
            + _EFFORT_COMMON_GUIDANCE
        ),
    ),
})


def effort_profile(effort_level: str | None) -> EffortProfile | None:
    """Return the immutable EffortProfile for `effort_level` (defaults None/empty to quick)."""
    return EFFORT_PROFILES.get(str(effort_level or "quick"))


def effort_guidance_for(effort_level: str | None) -> str:
    profile = effort_profile(effort_level)
    return profile.guidance if profile is not None else ""


def effort_targets_for(effort_level: str | None) -> dict[str, int | bool | str | None]:
    profile = effort_profile(effort_level) or EFFORT_PROFILES["quick"]
    return dict(profile.targets)


def default_module_policy(effort: str = "quick", *, autonomous: bool = False) -> dict[str, Any]:
    profile = EFFORT_PROFILES[effort]
    parallel, rounds = profile.limits(autonomous=autonomous)
    return {"effort": profile.effort, **MODULE_POLICY_DEFAULTS, "max_parallel": parallel, "max_rounds": rounds}


def enabled(snapshot):
    return (snapshot or {}).get("harness_policy") == VERSION


def version(conn, run_id):
    row = conn.execute(
        "SELECT json_extract(inputs_json, '$.inputs.harness_policy') FROM runs WHERE run_id=?", (run_id,)
    ).fetchone()
    return row[0] if row is not None else None


def current(conn, run_id):
    return version(conn, run_id) == VERSION


active = current


def named_method_inputs(snapshot):
    """Only the current execution policy normalizes named input rows before graph validation."""
    from . import v621_policy
    return (snapshot.get("harness_policy") == VERSION
            and snapshot.get("evidence_policy") == v621_policy.VERSION)


def allow_equivalence(decision_body):
    """Only the current harness may request this check, on a private schema copy."""
    for variant in decision_body["properties"]["ops"]["items"]["oneOf"]:
        if variant["properties"]["op"]["const"] == "add_node":
            variant["properties"]["equivalent_to"] = {"type": "string", "minLength": 1}


_HYPOTHESIS_REF_SCHEMA = {"type": ["string", "object"], "minLength": 1}


def allow_branch_hypothesis_refs(decision_body):
    """Allow explicit hypothesis_ref / hypothesis_refs bindings on open_branch (private copy)."""
    for variant in decision_body["properties"]["ops"]["items"]["oneOf"]:
        if variant["properties"]["op"]["const"] == "open_branch":
            variant["properties"]["hypothesis_ref"] = _HYPOTHESIS_REF_SCHEMA
            variant["properties"]["hypothesis_refs"] = {
                "type": "array",
                "minItems": 1,
                "uniqueItems": True,
                "items": _HYPOTHESIS_REF_SCHEMA,
            }
    return decision_body


def inferable_fields(decision_body):
    """Project the caller-owned draft schema; selected inputs are checked before Job admission."""
    allow_branch_hypothesis_refs(decision_body)
    for variant in decision_body["properties"]["ops"]["items"]["oneOf"]:
        kind = variant["properties"]["op"]["const"]
        field = {"add_node": "inputs", "close_run": "reason", "open_intent": "intent"}.get(kind)
        if field in variant["required"]:
            variant["required"].remove(field)
        if kind == "close_run":
            variant["properties"]["reason"] = dict(variant["properties"]["reason"],
                                                   description="Defaults to the submitted rationale for a sole close_run.")
        elif kind == "open_intent":
            variant["properties"]["intent"] = dict(variant["properties"]["intent"],
                                                   description="New local: label. Optional when this is the only operation.")
    pi_q = decision_body.get("properties", {}).get("pi_questions")
    if isinstance(pi_q, dict) and isinstance(pi_q.get("items"), dict):
        req = pi_q["items"].get("required")
        if isinstance(req, list) and "blocking" in req:
            req.remove("blocking")
        props = pi_q["items"].get("properties")
        if isinstance(props, dict) and isinstance(props.get("blocking"), dict):
            props["blocking"] = dict(
                props["blocking"],
                description=(
                    "Optional; defaults to false (asynchronous/non-blocking) for ordinary PI inquiries. "
                    "Set true only when work strictly blocks on the PI answer."
                ),
            )
    return decision_body
