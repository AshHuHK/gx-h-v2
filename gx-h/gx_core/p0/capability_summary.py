"""Compact, scope-aware capability summary (~1-1.5 KB) reusing cached catalog snapshots.

Purely informational for Run Lead and module sub-seats:
- Reuses ``catalog_index._snapshot()`` (stat-cached, zero per-turn disk rescans).
- Distinguishes four precise states: ``installed``, ``discoverable``, ``authorized``,
  and ``dependency_ready``, plus separate entry points for compute methods, knowledge
  cards / Playbooks (``knowledge_only`` / ``reference_only``), and compatible saved Recipes.
- Folding is strictly for brevity: any authorized, dependency-ready capability in scope
  may be dispatched directly via ``add_node`` without appearing in the folded top list
  and without calling ``gx_query_catalog`` first.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..domain import ids
from . import (
    capability_views,
    catalog_facts,
    catalog_index,
    catalog_resources,
    harness_policy,
    module_methods,
    pi_method_scope,
    v62_catalog,
)

MAX_SUMMARY_BYTES = 1536


def _byte_size(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def _goal_text(brief: dict[str, Any], *, focus_text: str = "") -> str:
    parts = [focus_text or "", str(brief.get("goal") or "")]
    if isinstance(brief.get("module"), dict):
        parts.append(str(brief["module"].get("focus") or ""))
    if isinstance(brief.get("catalog_discovery"), dict):
        parts.append(str(brief["catalog_discovery"].get("pi_update") or ""))
    for item in (brief.get("pi_dialogue") or ())[-2:]:
        if isinstance(item, dict) and item.get("text"):
            parts.append(str(item["text"]))
    return " ".join(p for p in parts if p)


def _goal_words(brief: dict[str, Any], *, focus_text: str = "") -> tuple[str, ...]:
    avail = []
    if isinstance(brief.get("catalog_discovery"), dict):
        avail.extend(brief["catalog_discovery"].get("available_inputs") or ())
    if not avail:
        avail.extend(brief.get("materials") or ())
    ctx = {
        "question": _goal_text(brief, focus_text=focus_text),
        "available_inputs": avail,
    }
    return tuple(catalog_index._context_words(ctx))


def _row_match_score(
    row: dict[str, Any],
    words: tuple[str, ...],
    query_text: str = "",
) -> tuple[int, int]:
    if not words:
        return 0, 0
    fields = catalog_index._fields(row)
    matches = catalog_index._match(fields, words, whole_token_ascii=True)
    if not matches:
        return 0, 0
    score = catalog_index._match_score(row, fields, words, query_text, matches)
    return score, len(matches)


def _score_row(
    row: dict[str, Any],
    words: tuple[str, ...],
    *,
    query_text: str = "",
    routing_families: dict[str, Any] | None = None,
    match_stats: tuple[int, int] | None = None,
) -> tuple[int, int, int, int, int, tuple]:
    ref = str(row.get("reference") or "")
    score, hit_count = _row_match_score(row, words, query_text) if match_stats is None else match_stats
    weight = int(row.get("selection_weight") or 50)
    quarantined = 1 if catalog_index._is_quarantined_reference(ref, routing_families) else 0
    return (
        quarantined,
        -score,
        -hit_count,
        0 if row.get("status") == "available" else 1,
        -weight,
        catalog_index._version_order(ref),
    )


def _previous_ready_map(previous_brief: dict[str, Any] | None) -> dict[str, str]:
    if not isinstance(previous_brief, dict):
        return {}
    summary = previous_brief.get("capability_summary")
    if not isinstance(summary, dict):
        return {}
    prev: dict[str, str] = {}
    for item in summary.get("top_ready_methods") or ():
        if isinstance(item, dict):
            ref = item.get("ref") or item.get("reference")
            if isinstance(ref, str) and ref:
                prev[ref] = "ready"
    for item in summary.get("changed_items") or ():
        if isinstance(item, dict):
            ref = item.get("ref") or item.get("reference")
            if isinstance(ref, str) and ref and item.get("state"):
                prev[ref] = str(item["state"])
    return prev


def _as_cap_list(raw: Any) -> list[str]:
    if isinstance(raw, str):
        return [raw] if raw else []
    if isinstance(raw, (list, tuple)):
        return [x for x in raw if isinstance(x, str) and x]
    return []


def visibility_ledger(conn: sqlite3.Connection, run_id: str) -> dict[str, bool]:
    """Passive audit record distinguishing brief summary display vs explicit catalog queries.

    Never used as a dispatch or closure gate.
    """
    shown = (
        conn.execute(
            "SELECT 1 FROM research_contexts WHERE run_id=? "
            "AND json_type(snapshot_json,'$.capability_summary')='object' LIMIT 1",
            (run_id,),
        ).fetchone()
        is not None
    )
    queried = (
        conn.execute(
            "SELECT 1 FROM events WHERE run_id=? AND kind='research.catalog.surveyed' LIMIT 1",
            (run_id,),
        ).fetchone()
        is not None
        or conn.execute(
            "SELECT 1 FROM p0_v6_native_calls n JOIN p0_roots p USING(thread_id) WHERE p.run_id=? "
            "AND json_extract(n.request_json,'$.tool')='gx_query_catalog' LIMIT 1",
            (run_id,),
        ).fetchone()
        is not None
    )
    return {"shown_in_brief": shown, "queried_explicitly": queried}


def build_summary(
    conn: sqlite3.Connection,
    run_id: str,
    brief: dict[str, Any],
    inputs: dict[str, Any],
    *,
    scope: str = "run",
    previous_brief: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a bounded (~1-1.5 KB) scoped capability summary without rescanning disk."""
    snap = catalog_index._snapshot()
    active = v62_catalog._methods(conn, run_id, inputs)
    is_module = scope.startswith("module:")

    # Reuse the exact scoped method projection from catalog_index when catalog grant exists;
    # modules without gx_query_catalog must never hit ScopeDenied during brief construction.
    if is_module and "gx_query_catalog" not in (brief.get("allowed_tools") or ()):
        installed_by_ref = {m["capability_version"]: m for m in catalog_index.installed_methods(registered_only=True)}
        needed_refs = [
            (e.get("capability_version") if isinstance(e, dict) else str(e))
            for e in (brief.get("capabilities") or ())
        ]
        if any(r and r not in installed_by_ref for r in needed_refs):
            installed_by_ref = {m["capability_version"]: m for m in catalog_index.installed_methods(registered_only=False)}
        method_rows = []
        for cap_entry in brief.get("capabilities") or ():
            ref = cap_entry.get("capability_version") if isinstance(cap_entry, dict) else str(cap_entry)
            if not ref:
                continue
            card = installed_by_ref.get(ref) or (cap_entry if isinstance(cap_entry, dict) else {})
            method_rows.append(
                {
                    **card,
                    "reference": ref,
                    "capability_version": ref,
                    "status": "available",
                    "installation_status": "installed" if ref in installed_by_ref else "catalog_only",
                }
            )
    else:
        method_rows = list(catalog_index._method_rows(conn, run_id, brief, inputs, active))
    envs: dict[str, Any] = {}

    from . import atomic_select
    scope_info = atomic_select.scope_for_run(conn, run_id, scope=scope)
    installed_methods = {m["capability_version"] for m in snap.methods}
    authorized_rows = [
        r for r in method_rows
        if r.get("status") in ("available", "selectable")
        and (
            scope_info is None
            or (
                r["reference"] not in scope_info["disabled"]
                and not scope_info["is_banned"](r["reference"])
                and (r.get("status") != "available" or r["reference"] in scope_info["enabled"])
            )
        )
    ]
    ready_rows = []
    unprobed_rows = []
    dep_state_by_ref: dict[str, str] = {}
    for r in authorized_rows:
        if r.get("installation_status") == "installed":
            is_ready = catalog_facts._ready(conn, r.get("_dependencies"), envs)
            if is_ready is True:
                ready_rows.append(r)
                dep_state_by_ref[r["reference"]] = "ready"
            elif is_ready is None:
                unprobed_rows.append(r)
                dep_state_by_ref[r["reference"]] = "unprobed_auto"

    # Skills / Playbooks (knowledge_only — strictly separate from compute methods)
    skill_rows: list[dict[str, Any]] = []
    if inputs.get("harness_policy") == harness_policy.VERSION:
        skill_rows.extend(snap.skills)
    skill_rows.extend(
        catalog_resources.rows_for_kind(
            conn, run_id, brief, "skill", (), (), current_reading=True, include_references=False
        )
    )

    # Reference-only assets (Run Lead or public_methods survey)
    ref_only_count = 0
    if not is_module or brief.get("catalog_access") == "public_methods":
        occupied = {("method", r["reference"]) for r in method_rows} | {("skill", s["reference"]) for s in skill_rows}
        refs, _ = catalog_resources.reference_rows("all" if not is_module else "method", occupied)
        ref_only_count = len(refs)

    # Compatible workspace Recipes
    recipe_rows = catalog_resources.rows_for_kind(
        conn, run_id, brief, "recipe", active, (), current_reading=True, include_references=False,
        scope_info=scope_info,
    )
    compatible_recipes = [
        r for r in recipe_rows if r.get("status") in ("available", "shareable_suggest_lead")
    ]

    query_text = _goal_text(brief)
    words = _goal_words(brief)
    current = inputs.get("harness_policy") == harness_policy.VERSION
    routing_families = catalog_index._routing_families()

    def _select_and_rank(rows: list[dict[str, Any]], default_kind: str) -> list[dict[str, Any]]:
        stats = {id(r): _row_match_score(r, words, query_text) for r in rows}
        reps = catalog_index.select_family_representatives(
            rows,
            default_kind=default_kind,
            routing_families=routing_families,
            match_score_of=(lambda r: stats[id(r)][0]) if words else None,
            alias_match_of=(
                lambda r: catalog_index._exact_alias_match(r, query_text, words, current=current)
            )
            if words
            else None,
        )
        return sorted(
            reps,
            key=lambda r: _score_row(
                r, words, query_text=query_text, routing_families=routing_families, match_stats=stats[id(r)]
            ),
        )

    ranked_ready = _select_and_rank(ready_rows + unprobed_rows, "method")
    ranked_skills = _select_and_rank(skill_rows, "skill")
    ranked_recipes = _select_and_rank(compatible_recipes, "recipe")

    def _compact_method(r: dict[str, Any]) -> dict[str, Any]:
        roles = catalog_index._input_roles(r)
        item = {
            "ref": r["reference"],
            "cost": r.get("cost_class") or "local_cpu",
            "in": roles[:3],
            "entry": "add_node",
        }
        if dep_state_by_ref.get(r["reference"]) == "unprobed_auto":
            item["dep"] = "auto"
        return item

    def _compact_skill(r: dict[str, Any]) -> dict[str, Any]:
        return {
            "ref": r["reference"],
            "use": r.get("use") or "knowledge_only",
            "entry": "gx_query_catalog",
        }

    def _compact_recipe(r: dict[str, Any]) -> dict[str, Any]:
        return {
            "ref": r["reference"],
            "title": str(r.get("title") or r["reference"])[:64],
            "entry": "suggest_to_lead_for_gx_instantiate_recipe" if is_module else "gx_instantiate_recipe",
        }

    # Detect status changes on subsequent / Recycle briefs since previous_brief snapshot_head_seq
    changed_items: list[dict[str, Any]] = []
    if not is_module and previous_brief is not None:
        prev_seq = previous_brief.get("snapshot_head_seq")
        cur_seq = brief.get("snapshot_head_seq") if isinstance(brief, dict) else None
        revisions: list[dict[str, Any]] = []
        if type(prev_seq) is int:
            for erow in conn.execute(
                "SELECT payload_json FROM events WHERE run_id=? AND kind=? AND event_id>? "
                "AND (? IS NULL OR event_id<=?) ORDER BY event_id ASC",
                (
                    run_id,
                    capability_views.EVENT,
                    prev_seq,
                    int(cur_seq) if type(cur_seq) is int else None,
                    int(cur_seq) if type(cur_seq) is int else None,
                ),
            ):
                try:
                    p = json.loads(erow[0] or "{}")
                except Exception:
                    continue
                if isinstance(p, dict):
                    revisions.append(p)
        else:
            rev_latest = capability_views.latest(conn, run_id)
            if isinstance(rev_latest, dict):
                revisions.append(rev_latest)
        for rev in revisions:
            for cap in _as_cap_list(rev.get("enabled"))[-3:]:
                changed_items.append({"ref": cap, "state": "enabled"})
            for cap in _as_cap_list(rev.get("disabled"))[-3:]:
                changed_items.append({"ref": cap, "state": "disabled"})
        disabled_pi = sorted(pi_method_scope.pi_disabled_capabilities(conn, run_id))
        for cap in disabled_pi[:3]:
            if not any(c["ref"] == cap for c in changed_items):
                changed_items.append({"ref": cap, "state": "pi_disabled"})
        # Highlight any newly relevant methods matching latest PI update or branch change
        prev_ready = _previous_ready_map(previous_brief)
        if prev_ready:
            for r in ranked_ready[:4]:
                if r["reference"] not in prev_ready:
                    changed_items.append({"ref": r["reference"], "state": "relevant_ready"})
        # Deduplicate preserving order
        seen_ch = set()
        deduped = []
        for item in changed_items:
            if item["ref"] not in seen_ch:
                seen_ch.add(item["ref"])
                deduped.append(item)
        changed_items = deduped[:4]

    discoverable_total = len(method_rows) + len(skill_rows) + len(recipe_rows) + ref_only_count
    status_counts = {
        "installed": len(installed_methods) if not is_module else len([r for r in method_rows if r.get("installation_status") == "installed"]),
        "discoverable": discoverable_total,
        "authorized": len(authorized_rows),
        "dependency_ready": len(ready_rows),
        "unprobed_authorized": len(unprobed_rows),
        "knowledge_skills": len(skill_rows),
        "reference_only": ref_only_count,
        "compatible_recipes": len(compatible_recipes),
    }

    summary: dict[str, Any] = {
        "scope": scope,
        "counts": status_counts,
        "top_ready_methods": [_compact_method(r) for r in ranked_ready[:6]],
        "top_skills": [_compact_skill(r) for r in ranked_skills[:3]],
        "compatible_recipes": [_compact_recipe(r) for r in ranked_recipes[:3]],
        **({"changed_items": changed_items} if changed_items else {}),
        "entries": {
            "compute": "add_node (direct bind; unprobed auto-probe)",
            "details_and_playbooks": "gx_query_catalog",
            "recipes": "suggest_to_lead_for_gx_instantiate_recipe" if is_module else "gx_instantiate_recipe",
        },
        "folding_non_blocking": True,
    }

    # Guarantee compact size <= MAX_SUMMARY_BYTES (~1-1.5 KB)
    while _byte_size(summary) > MAX_SUMMARY_BYTES:
        if len(summary["top_ready_methods"]) > 3:
            summary["top_ready_methods"].pop()
        elif len(summary["top_skills"]) > 1:
            summary["top_skills"].pop()
        elif len(summary["compatible_recipes"]) > 1:
            summary["compatible_recipes"].pop()
        elif summary.get("changed_items") and len(summary["changed_items"]) > 1:
            summary["changed_items"].pop()
        elif len(summary["top_ready_methods"]) > 1:
            summary["top_ready_methods"].pop()
        else:
            break
    return summary
