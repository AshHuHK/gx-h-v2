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
    return len(ids.canonical_json(obj).encode("utf-8"))


def _entry_only_summary(summary: dict[str, Any], *, omitted_count: int = 0) -> dict[str, Any]:
    out: dict[str, Any] = {
        k: summary[k]
        for k in ("scope", "counts", "entries", "folding_non_blocking")
        if k in summary
    }
    if omitted_count > 0:
        out["truncated"] = True
        out["omitted_count"] = omitted_count
    return out


def _shrink_entries_prose(entries: dict[str, Any]) -> dict[str, str]:
    short: dict[str, str] = {}
    for k, v in entries.items():
        s = str(v or "")
        head = s.split("(", 1)[0].split(";", 1)[0].strip()
        short[k] = head or s[:32]
    return short


def _compact_card_prose(card: dict[str, Any], limit: int | None) -> bool:
    """Shorten optional descriptive prose on a card without ever truncating its `ref`."""
    changed = False
    for field in ("purpose", "title", "note"):
        val = card.get(field)
        if not isinstance(val, str):
            continue
        if limit is None:
            card.pop(field, None)
            changed = True
        elif len(val) > limit:
            card[field] = val[: max(1, limit - 1)].rstrip() + "…"
            changed = True
    return changed


def fit_summary_to_budget(
    summary: dict[str, Any],
    max_bytes: int = MAX_SUMMARY_BYTES,
) -> dict[str, Any]:
    """Fit a capability summary strictly within `max_bytes` using canonical_json UTF-8 bytes.

    Degradation order (never truncates `ref`):
      1. Shrink optional prose fields (`purpose`, `title`, `note`) -> drop prose.
      2. Drop tail cards by existing score order (all the way to 0 if required, never early-breaking),
         recording `truncated: true` and `omitted_count` directly on the truncated container.
      3. Fold to `entry_only` when 0 cards fit within budget.
      4. Compact verbose `entries` prose if even `entry_only` exceeds tight `max_bytes`.
    """
    from copy import deepcopy

    out = deepcopy(summary)
    if _byte_size(out) <= max_bytes:
        return out

    is_unified = isinstance(out.get("discovery"), dict) and isinstance(out["discovery"].get("cards"), list)
    if is_unified:
        container = out["discovery"]
        cards: list[dict[str, Any]] = container["cards"]
        omitted = int(container.get("omitted_count") or 0)
        # Stage 1: shrink optional prose only (never touch `ref`)
        for prose_limit in (40, 20, None):
            if _byte_size(out) <= max_bytes:
                return out
            changed = False
            for card in cards:
                if isinstance(card, dict) and _compact_card_prose(card, prose_limit):
                    changed = True
            if changed and _byte_size(out) <= max_bytes:
                return out
        # Stage 2: drop tail cards in reverse score order, then trim changed_items tail
        while _byte_size(out) > max_bytes:
            if cards:
                cards.pop()
                omitted += 1
                container["truncated"] = True
                container["omitted_count"] = omitted
                if not cards:
                    break
            elif isinstance(out.get("changed_items"), list) and out["changed_items"]:
                out["changed_items"].pop()
                if not out["changed_items"]:
                    out.pop("changed_items", None)
            else:
                break
        if _byte_size(out) <= max_bytes and cards:
            return out
        # Stage 3: fold cleanly to entry_only (never leave an empty cards=[] masquerading as full_cards)
        total_omitted = omitted + len(cards)
        out = _entry_only_summary(out, omitted_count=total_omitted)
    else:
        omitted = int(out.get("omitted_count") or 0)
        list_keys = ("top_ready_methods", "needs_exact_provider", "top_skills", "compatible_recipes", "top_modules")
        # Stage 1: shrink optional prose only (never touch `ref`)
        for prose_limit in (40, 20, None):
            if _byte_size(out) <= max_bytes:
                return out
            changed = False
            for key in list_keys:
                for card in out.get(key) or ():
                    if isinstance(card, dict) and _compact_card_prose(card, prose_limit):
                        changed = True
            if changed and _byte_size(out) <= max_bytes:
                return out
        # Stage 2: drop tail cards all the way to 0 (no early break while still over budget!)
        def _total_cards() -> int:
            return sum(len(out.get(k) or ()) for k in list_keys if isinstance(out.get(k), list))

        while _byte_size(out) > max_bytes:
            if len(out.get("top_ready_methods") or ()) > 3:
                out["top_ready_methods"].pop()
                omitted += 1
            elif len(out.get("top_skills") or ()) > 1:
                out["top_skills"].pop()
                omitted += 1
            elif len(out.get("compatible_recipes") or ()) > 1:
                out["compatible_recipes"].pop()
                omitted += 1
            elif len(out.get("needs_exact_provider") or ()) > 1:
                out["needs_exact_provider"].pop()
                omitted += 1
            elif len(out.get("top_modules") or ()) > 1:
                out["top_modules"].pop()
                omitted += 1
            elif isinstance(out.get("changed_items"), list) and out["changed_items"]:
                out["changed_items"].pop()
                if not out["changed_items"]:
                    out.pop("changed_items", None)
            elif out.get("top_skills"):
                out["top_skills"].pop()
                omitted += 1
            elif out.get("compatible_recipes"):
                out["compatible_recipes"].pop()
                omitted += 1
            elif out.get("needs_exact_provider"):
                out["needs_exact_provider"].pop()
                omitted += 1
            elif out.get("top_modules"):
                out["top_modules"].pop()
                omitted += 1
            elif out.get("top_ready_methods"):
                out["top_ready_methods"].pop()
                omitted += 1
            else:
                break
            if omitted > 0:
                out["truncated"] = True
                out["omitted_count"] = omitted
        if _byte_size(out) <= max_bytes and _total_cards() > 0:
            return out
        # Stage 3: fold cleanly to entry_only
        out = _entry_only_summary(out, omitted_count=omitted + _total_cards())

    if _byte_size(out) <= max_bytes:
        return out
    # Stage 4: compact verbose entries prose while preserving tool names
    if isinstance(out.get("entries"), dict) and out["entries"]:
        out["entries"] = _shrink_entries_prose(out["entries"])
    if _byte_size(out) > max_bytes:
        out.pop("truncated", None)
        out.pop("omitted_count", None)
    return out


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
    if not isinstance(previous_brief, dict) or previous_brief.get("full_brief_ref"):
        return {}
    summary = previous_brief.get("capability_summary")
    if not isinstance(summary, dict) or "top_ready_methods" not in summary:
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


def project_summary_for_tools(
    summary: dict[str, Any],
    available_tools: Any,
) -> dict[str, Any]:
    """Re-project a copy of a frozen capability_summary for a narrower recipient (e.g., native subagent).

    Never mutates the parent summary dict. When ``available_tools is None`` (binding unknown),
    all executable entry promises are omitted.
    """
    from copy import deepcopy

    out = deepcopy(summary)
    tools = frozenset(available_tools) if available_tools is not None else None
    can_decide = tools is not None and "gx_decide_revision" in tools
    can_select = tools is not None and "gx_select_capability" in tools
    can_query = tools is not None and "gx_query_catalog" in tools
    can_inst = tools is not None and "gx_instantiate_recipe" in tools
    is_mod = str(out.get("scope") or "").startswith("module:")

    for item in out.get("top_ready_methods") or ():
        if not isinstance(item, dict):
            continue
        if tools is None:
            item.pop("entry", None)
            item.pop("rev", None)
            continue
        entry = item.get("entry")
        if entry == "add_node" and not can_decide:
            item["entry"] = "gx_select_capability" if can_select else "read_only"
            item.pop("rev", None)
        elif entry == "gx_select_capability" and not can_select:
            item["entry"] = "read_only"
            item.pop("rev", None)

    for item in out.get("top_skills") or ():
        if not isinstance(item, dict):
            continue
        if tools is None:
            item.pop("entry", None)
        else:
            item["entry"] = "gx_query_catalog" if can_query else "read_only"

    for item in out.get("compatible_recipes") or ():
        if not isinstance(item, dict):
            continue
        if tools is None:
            item.pop("entry", None)
            continue
        if item.get("entry") == "gx_instantiate_recipe" and not can_inst:
            item["entry"] = "read_only"

    entries = out.get("entries")
    if isinstance(entries, dict):
        if tools is None:
            out["entries"] = {}
        else:
            new_entries = dict(entries)
            if not can_decide and not can_select:
                new_entries["compute"] = "read_only (no compute execution tool bound)"
            elif not can_decide and can_select:
                new_entries["compute"] = "gx_select_capability (selection only)"
            new_entries["details_and_playbooks"] = "gx_query_catalog" if can_query else "read_only"
            if not is_mod and not can_inst:
                new_entries["recipes"] = "read_only (gx_instantiate_recipe not bound)"
            out["entries"] = new_entries
    return out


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
    available_tools: Any = None,
) -> dict[str, Any]:
    """Build a bounded (~1-1.5 KB) scoped capability summary without rescanning disk."""
    snap = catalog_index._snapshot()
    is_module = scope.startswith("module:")
    cur_seq = brief.get("snapshot_head_seq") if isinstance(brief, dict) else None
    live_head_row = conn.execute(
        "SELECT COALESCE(MAX(event_id), 0) FROM events WHERE run_id=?",
        (run_id,),
    ).fetchone()
    live_head = int(live_head_row[0]) if live_head_row is not None else 0
    is_historical = (
        not is_module
        and previous_brief is not None
        and type(cur_seq) is int
        and cur_seq < live_head
    )
    if available_tools is not None:
        bound_tools: frozenset[str] | None = frozenset(available_tools)
    elif is_module and isinstance(brief.get("allowed_tools"), (list, tuple, set, frozenset)):
        bound_tools = frozenset(brief["allowed_tools"])
    else:
        bound_tools = None

    from . import atomic_select, intent
    scope_info = atomic_select.scope_for_run(conn, run_id, scope=scope)
    if is_historical:
        # Reconstruct ALL 4 Run-level authorization channels strictly as of event_id <= cur_seq:
        # 1) capability_views.EVENT (falling back to immutable runs.inputs.capability_catalog before first change,
        #    NEVER mutable v6_goals.capabilities_json),
        # 2) static run-start pi_disabled_capabilities & pi_method_scope.ceiling(..., through_event=cur_seq),
        # 3) capability_views.active_options(..., through_event=cur_seq) (PINNED <= cur_seq, bound options only),
        # 4) intent.active_items_as_of(..., cur_seq, intent.BAN_TYPES) (local v6.intent.changed / intent.committed <= cur_seq).
        cv_row = conn.execute(
            "SELECT payload_json FROM events WHERE run_id=? AND kind=? AND event_id<=? "
            "ORDER BY event_id DESC LIMIT 1",
            (run_id, capability_views.EVENT, int(cur_seq)),
        ).fetchone()
        if cv_row is not None:
            cv_doc = json.loads(cv_row[0] or "{}")
            as_of_catalog = list(cv_doc.get("catalog") or ())
            as_of_pins = dict(cv_doc.get("active") or {})
            as_of_rev = int(cv_doc.get("revision") or 0)
        else:
            as_of_catalog = list(inputs.get("capability_catalog") or ())
            as_of_pins = {
                row["capability_version"]: row.get("portable_sha256")
                for row in as_of_catalog
                if isinstance(row, dict) and row.get("capability_version")
            }
            as_of_rev = 0
        as_of_disabled = {
            row[0]
            for row in conn.execute(
                """SELECT e.subject_id FROM events e
                WHERE e.run_id=? AND e.kind=? AND e.event_id<=?
                AND json_extract(e.payload_json,'$.disabled')=e.subject_id
                AND NOT EXISTS (
                    SELECT 1 FROM events newer WHERE newer.run_id=e.run_id AND newer.kind=e.kind
                    AND newer.subject_id=e.subject_id AND newer.event_id>e.event_id AND newer.event_id<=?
                )""",
                (run_id, capability_views.EVENT, int(cur_seq), int(cur_seq)),
            )
        }
        brief_gv = brief.get("goal_version") if isinstance(brief, dict) else None
        static_pi_dis = pi_method_scope.pi_disabled_capabilities(conn, run_id)
        allowed_at_cur = pi_method_scope.ceiling(
            conn, run_id, through_event=int(cur_seq), goal_version=brief_gv,
        )
        as_of_bans = intent.active_items_as_of(conn, run_id, int(cur_seq), intent.BAN_TYPES)

        def _as_of_banned(cap: str) -> bool:
            if pi_method_scope._matches_disabled(cap, static_pi_dis):
                return True
            if allowed_at_cur is not None and cap not in allowed_at_cur:
                return True
            if "@" not in cap:
                return any(cap in (r["value"].get("forbidden_capabilities") or ()) for r in as_of_bans.values())
            return bool(intent.forbidden_capability(*cap.rsplit("@", 1), as_of_bans))

        as_of_enabled = {c for c in as_of_pins if c not in as_of_disabled and not _as_of_banned(c)}
        active = [
            row for row in as_of_catalog
            if isinstance(row, dict)
            and row.get("capability_version") in as_of_enabled
            and as_of_pins.get(row["capability_version"]) == row.get("portable_sha256")
        ]
        raw_options = capability_views.active_options(
            conn, run_id, inputs, through_event=int(cur_seq), goal_version=brief_gv,
        )
        as_of_selectable = {
            c: pin for c, pin in raw_options.items()
            if c not in as_of_enabled and c not in as_of_disabled and not _as_of_banned(c)
        }
        if scope_info is not None:
            scope_info = {
                **scope_info,
                "enabled": as_of_enabled,
                "selectable": as_of_selectable,
                "disabled": as_of_disabled,
                "revision": as_of_rev,
                "is_banned": _as_of_banned,
            }
    else:
        active = v62_catalog._methods(conn, run_id, inputs)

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
                    "kind": "method",
                    "reference": ref,
                    "capability_version": ref,
                    "status": "available",
                    "execution_granted": ref in installed_by_ref,
                    "installation_status": "installed" if ref in installed_by_ref else "catalog_only",
                }
            )
    else:
        method_rows = list(
            catalog_index._method_rows(
                conn, run_id, brief, inputs, active,
                bans_override=as_of_bans if is_historical else None,
                options_override=as_of_selectable if is_historical else None,
            )
        )
    envs: dict[str, Any] = {}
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

    # Compatible workspace Recipes (short page for first screen; full catalog queries pass recipe_limit=None)
    recipe_rows = catalog_resources.rows_for_kind(
        conn, run_id, brief, "recipe", active, (), current_reading=True, include_references=False,
        scope_info=scope_info, recipe_limit=8,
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

    from . import v6_recipes
    can_instantiate_recipe = bool(not is_module and bound_tools is not None and v6_recipes.INSTANTIATE in bound_tools)

    def _method_entry_action(r: dict[str, Any]) -> dict[str, Any]:
        row_for_proj = {
            **r,
            "kind": "method",
            "execution_granted": bool(r.get("execution_granted", r.get("status") == "available")),
        }
        return catalog_index._project_entry_action(
            row_for_proj,
            scope,
            available_tools=bound_tools,
            modern=current,
            scope_info=scope_info,
        )

    ready_actions = [_method_entry_action(r) for r in (ready_rows + unprobed_rows)]
    method_action_names = {ea.get("action") for ea in ready_actions}

    def _compact_method(r: dict[str, Any]) -> dict[str, Any]:
        roles = catalog_index._input_roles(r)
        ea = _method_entry_action(r)
        item: dict[str, Any] = {
            "ref": r["reference"],
            "cost": r.get("cost_class") or "local_cpu",
            "in": roles[:3],
        }
        if ea.get("callable") is True and ea.get("action") in ("execute", "select_then_execute"):
            item["entry"] = "add_node"
        elif ea.get("callable") is True and ea.get("action") == "select_capability_first":
            item["entry"] = "gx_select_capability"
            target = ea.get("exact_target")
            if isinstance(target, dict) and target.get("revision") is not None:
                item["rev"] = target["revision"]
        elif ea.get("action") == "select_exact_provider" and "selection_tool" in ea:
            item["entry"] = "gx_select_capability"
        elif ea.get("reason") != "tool_binding_unknown":
            item["entry"] = "read_only"
        if dep_state_by_ref.get(r["reference"]) == "unprobed_auto":
            item["dep"] = "auto"
        return item

    def _compact_skill(r: dict[str, Any]) -> dict[str, Any]:
        item: dict[str, Any] = {
            "ref": r["reference"],
            "use": r.get("use") or "knowledge_only",
        }
        if bound_tools is not None:
            item["entry"] = "gx_query_catalog" if "gx_query_catalog" in bound_tools else "read_only"
        return item

    def _compact_recipe(r: dict[str, Any]) -> dict[str, Any]:
        ea = catalog_index._project_entry_action(
            {**r, "kind": "recipe"},
            scope,
            can_instantiate_recipe=can_instantiate_recipe,
            available_tools=bound_tools,
            modern=current,
            scope_info=scope_info,
        )
        item: dict[str, Any] = {
            "ref": r["reference"],
            "title": str(r.get("title") or r["reference"])[:64],
        }
        if ea.get("callable") is True and ea.get("action") in ("preview_then_adopt", "preview_only"):
            item["entry"] = v6_recipes.INSTANTIATE
        elif ea.get("action") == "suggest_to_lead":
            item["entry"] = "suggest_to_lead_for_gx_instantiate_recipe"
        elif ea.get("reason") != "tool_binding_unknown":
            item["entry"] = "read_only"
        return item

    # Detect status changes on subsequent / Recycle briefs since previous_brief snapshot_head_seq
    changed_items: list[dict[str, Any]] = []
    if not is_module and previous_brief is not None:
        prev_seq = previous_brief.get("snapshot_head_seq")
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
        elif is_historical:
            erow = conn.execute(
                "SELECT payload_json FROM events WHERE run_id=? AND kind=? AND event_id<=? "
                "ORDER BY event_id DESC LIMIT 1",
                (run_id, capability_views.EVENT, int(cur_seq)),
            ).fetchone()
            if erow is not None:
                try:
                    p = json.loads(erow[0] or "{}")
                    if isinstance(p, dict):
                        revisions.append(p)
                except Exception:
                    pass
        else:
            rev_latest = capability_views.latest(conn, run_id)
            if isinstance(rev_latest, dict):
                revisions.append(rev_latest)
        # Aggregate chronological transitions in (prev_seq, cur_seq] to final per-ref state
        # (last-write-wins). Never overlay live `scope_info` or future PI-ban events onto a
        # historical `cur_seq < live_head` reconstruction.
        final_states: dict[str, str] = {}
        for rev in revisions:
            for cap in _as_cap_list(rev.get("enabled")):
                final_states.pop(cap, None)
                final_states[cap] = "enabled"
            for cap in _as_cap_list(rev.get("disabled")):
                final_states.pop(cap, None)
                final_states[cap] = "disabled"
        if is_historical:
            disabled_pi = set(static_pi_dis)
            for cap in list(final_states):
                if _as_of_banned(cap):
                    final_states[cap] = "pi_disabled"
        else:
            disabled_pi = set(pi_method_scope.pi_disabled_capabilities(conn, run_id))
            for cap in sorted(disabled_pi):
                if cap in final_states:
                    final_states[cap] = "pi_disabled"
            if scope_info is not None:
                for cap in list(final_states):
                    if scope_info["is_banned"](cap) or cap in disabled_pi:
                        final_states[cap] = "pi_disabled"
                    elif cap in scope_info["disabled"]:
                        final_states[cap] = "disabled"
                    elif cap in scope_info["enabled"]:
                        final_states[cap] = "enabled"
        for cap, st in list(final_states.items())[-4:]:
            changed_items.append({"ref": cap, "state": st})
        for cap in sorted(disabled_pi)[:3]:
            if cap not in final_states:
                changed_items.append({"ref": cap, "state": "pi_disabled"})
        # Highlight newly relevant methods only on live builds when previous_brief had an unfolded summary;
        # historical cur_seq < live_head reconstructions report only provable bounded event transitions.
        prev_ready = _previous_ready_map(previous_brief)
        if prev_ready and not is_historical:
            for r in ranked_ready[:4]:
                ref = r["reference"]
                if ref not in prev_ready and ref not in final_states and ref not in disabled_pi:
                    changed_items.append({"ref": ref, "state": "relevant_ready"})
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

    if bound_tools is None:
        entries: dict[str, str] = {}
    else:
        can_decide = "gx_decide_revision" in bound_tools
        can_select = "gx_select_capability" in bound_tools
        if can_decide:
            if "execute" in method_action_names or "select_then_execute" in method_action_names:
                if "select_capability_first" in method_action_names:
                    compute_entry = "add_node (enabled/auto-select); gx_select_capability first for explicit-select"
                else:
                    compute_entry = "add_node (direct bind; unprobed auto-probe)"
            elif "select_capability_first" in method_action_names:
                rev_hint = f" (revision={scope_info['revision']})" if scope_info is not None else ""
                compute_entry = f"gx_select_capability{rev_hint} first, then add_node"
            elif not authorized_rows:
                compute_entry = "none_authorized_in_scope"
            elif can_select:
                compute_entry = "gx_select_capability first, then add_node"
            else:
                compute_entry = "add_node (direct bind; unprobed auto-probe)"
        elif can_select:
            compute_entry = "gx_select_capability (selection only)"
        else:
            compute_entry = "read_only (no compute execution tool bound)"
        entries = {
            "compute": compute_entry,
            "details_and_playbooks": "gx_query_catalog" if "gx_query_catalog" in bound_tools else "read_only",
            "recipes": (
                "suggest_to_lead_for_gx_instantiate_recipe"
                if is_module
                else (
                    v6_recipes.INSTANTIATE
                    if v6_recipes.INSTANTIATE in bound_tools
                    else "read_only (gx_instantiate_recipe not bound)"
                )
            ),
        }

    summary: dict[str, Any] = {
        "scope": scope,
        "counts": status_counts,
        "top_ready_methods": [_compact_method(r) for r in ranked_ready[:6]],
        "top_skills": [_compact_skill(r) for r in ranked_skills[:3]],
        "compatible_recipes": [_compact_recipe(r) for r in ranked_recipes[:3]],
        **({"changed_items": changed_items} if changed_items else {}),
        "entries": entries,
        "folding_non_blocking": True,
    }

    # Guarantee compact size <= MAX_SUMMARY_BYTES (~1.5 KB) using canonical_json UTF-8 bytes.
    return fit_summary_to_budget(summary, MAX_SUMMARY_BYTES)
