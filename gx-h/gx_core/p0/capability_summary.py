"""Compact, scope-aware capability summary (~1-1.5 KB) reusing cached catalog snapshots.

Purely informational for Run Lead and module sub-seats:
- Reuses ``catalog_index._snapshot()`` (stat-cached, zero per-turn disk rescans).
- Distinguishes four precise states: ``installed``, ``discoverable``, ``authorized``,
  and ``dependency_ready``, plus separate entry points for compute methods, knowledge
  cards / Playbooks (``knowledge_only`` / ``reference_only``), granted research modules,
  and compatible saved/candidate Recipes.
- Strictly separates candidate collection/recovery from pure discovery functions
  (signal extraction, 4-state material fit, positive-whitelist ranking, and canonical
  UTF-8 byte packing), which execute with zero SQL, zero file reads, and zero validators.
- Single card reader ``iter_summary_cards()`` is shared by ``project_summary_for_tools``,
  module instruction hints, ``changed_items``, and out-of-band delivery telemetry.
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
import json
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Iterator

from ..capabilities import contract as capability_contract, manifest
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

# Controlled by Stage 2B.2 (B2-C7) conservative default-mode gate:
# - Offline 2x2 proves confirmed packet-ranking & budget gains, while real Lead first-discriminating-action
#   confirmation belongs to Stage 2C live Lead validation. Per B2-C7 and R01 review consensus, keep both
#   defaults on "legacy" until live Lead validation confirms action-level improvement; both "a2" ranking
#   and "a3" unified layout are fully wired and explicitly selectable via `ranking_mode`/`layout_mode`
#   or `inputs["discovery_ranking_mode"]`/`inputs["discovery_layout_mode"]`.
DEFAULT_RANKING_MODE = "legacy"
DEFAULT_LAYOUT_MODE = "legacy"

_MATERIAL_STATE_RANK = {
    "matched": 0,
    "needs_binding": 1,
    "ambiguous_material": 2,
    "missing": 3,
}

_COST_CLASS_SCALE = {
    "free": 0,
    "knowledge_only": 0,
    "metadata": 0,
    "in_memory": 0,
    "local_cpu": 1,
    "low": 1,
    "cpu": 1,
    "unspecified": 1,
    "medium": 2,
    "network": 2,
    "paid_api": 2,
    "gpu": 3,
    "local_gpu": 3,
    "high": 3,
    "hpc": 3,
}

# Exact `ids.canonical_json` (`sort_keys=True`) wire key order so `iter_summary_cards`
# and `delivered_entries` always match the true first-occurrence order in sent brief text.
_LEGACY_CARD_SECTIONS: tuple[tuple[str, str], ...] = (
    ("compatible_recipes", "recipe"),
    ("needs_exact_provider", "method"),
    ("top_modules", "module"),
    ("top_ready_methods", "method"),
    ("top_skills", "skill"),
)


def _byte_size(obj: Any) -> int:
    return len(ids.canonical_json(obj).encode("utf-8"))


# ---------------------------------------------------------------------------
# Single unified card reader (shared across tool downgrade, hints, diff, telemetry)
# ---------------------------------------------------------------------------

def iter_summary_cards(summary: dict[str, Any] | None) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield ``(kind, card_dict)`` in exact display order across A3 unified and legacy layouts."""
    if not isinstance(summary, dict):
        return
    disc = summary.get("discovery")
    if isinstance(disc, dict) and isinstance(disc.get("cards"), list):
        for card in disc["cards"]:
            if isinstance(card, dict):
                yield str(card.get("kind") or "method"), card
        return
    for section, default_kind in _LEGACY_CARD_SECTIONS:
        rows = summary.get(section)
        if not isinstance(rows, list):
            continue
        for card in rows:
            if isinstance(card, dict):
                yield str(card.get("kind") or default_kind), card


def summary_has_cards(summary: dict[str, Any] | None) -> bool:
    """Return True when the summary carries card containers (not folded to entry_only/omitted)."""
    if not isinstance(summary, dict) or not summary:
        return False
    disc = summary.get("discovery")
    if isinstance(disc, dict) and isinstance(disc.get("cards"), list):
        return True
    return any(section in summary for section, _ in _LEGACY_CARD_SECTIONS)


# ---------------------------------------------------------------------------
# Canonical UTF-8 byte-bounded packing & progressive shrink (never truncates ref)
# ---------------------------------------------------------------------------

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


def _compact_legacy_optional_stage1(out: dict[str, Any], max_bytes: int) -> bool:
    """Shrink optional prose & default candidate_only hints without ever dropping a card.

    Interleaved order preserves short human titles ahead of dropping auto-candidate details,
    while keeping `candidate_only` alive until last right before any card would be dropped:
      prose(40) -> candidate mat -> prose(20) -> candidate slots -> drop prose -> candidate_only.
    """
    list_keys = tuple(sec for sec, _ in _LEGACY_CARD_SECTIONS)

    def _shrink_prose(limit: int | None) -> bool:
        changed = False
        for key in list_keys:
            for card in out.get(key) or ():
                if isinstance(card, dict) and _compact_card_prose(card, limit):
                    changed = True
        return changed

    def _fold_candidate_hint(hint_field: str) -> bool:
        changed = False
        for card in out.get("compatible_recipes") or ():
            if isinstance(card, dict) and card.get("candidate_only") is True and hint_field in card:
                card.pop(hint_field, None)
                changed = True
        return changed

    for step in (
        lambda: _shrink_prose(40),
        lambda: _fold_candidate_hint("mat"),
        lambda: _shrink_prose(20),
        lambda: _fold_candidate_hint("slots"),
        lambda: _fold_candidate_hint("summary"),
        lambda: _fold_candidate_hint("variants"),
        lambda: _shrink_prose(None),
        lambda: _fold_candidate_hint("candidate_only"),
    ):
        if _byte_size(out) <= max_bytes:
            return True
        if step() and _byte_size(out) <= max_bytes:
            return True
    return _byte_size(out) <= max_bytes


def fit_summary_to_budget(
    summary: dict[str, Any],
    max_bytes: int = MAX_SUMMARY_BYTES,
) -> dict[str, Any]:
    """Fit a capability summary strictly within `max_bytes` using canonical_json UTF-8 bytes.

    Degradation order (never truncates `ref`):
      1. Shrink optional prose fields (`purpose`, `title`, `note`) -> drop prose
         (interleaved with default `candidate_only` hints: `mat` -> `slots` -> `candidate_only` last).
      2. Drop tail cards in reverse score order (all the way to 0 if required, never early-breaking),
         recording `truncated: true` and `omitted_count` directly on the truncated container.
      3. Fold to `entry_only` when 0 cards fit within budget.
      4. Compact verbose `entries` prose if even `entry_only` exceeds tight `max_bytes`.
    """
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
        out = _entry_only_summary(out, omitted_count=omitted + len(cards))
    else:
        omitted = int(out.get("omitted_count") or 0)
        list_keys = tuple(sec for sec, _ in _LEGACY_CARD_SECTIONS)
        # Stage 1: shrink optional prose & default candidate_only hints only (never touch `ref` or drop cards)
        if _compact_legacy_optional_stage1(out, max_bytes):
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


# ---------------------------------------------------------------------------
# Pure signal extraction, 4-state material fit, and A2 / legacy scoring
# (ZERO SQL, ZERO file reads, ZERO validator calls — takes dicts only)
# ---------------------------------------------------------------------------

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


def normalize_visible_materials(brief: dict[str, Any]) -> list[dict[str, Any]]:
    """Purely normalize & deduplicate visible materials from in-memory brief fields."""
    raw_items: list[dict[str, Any]] = []
    if isinstance(brief.get("catalog_discovery"), dict):
        for item in brief["catalog_discovery"].get("available_inputs") or ():
            if isinstance(item, dict):
                raw_items.append(item)
    for item in brief.get("materials") or ():
        if isinstance(item, dict):
            raw_items.append(item)

    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for idx, item in enumerate(raw_items):
        ref = item.get("artifact_ref") or item.get("ref")
        key = str(ref) if isinstance(ref, str) and ref else f"__anon_{idx}"
        name = item.get("name") or item.get("rel_path") or ""
        base = Path(str(name)).name if name else ""
        stem = base.rsplit(".", 1)[0] if "." in base else base
        ot = item.get("object_type")
        if not ot and isinstance(item.get("metadata"), dict):
            ot = item["metadata"].get("object_type")
        rec = merged.get(key)
        if rec is None:
            rec = {
                "artifact_ref": str(ref) if isinstance(ref, str) and ref else None,
                "key": key,
                "role": str(item["role"]) if isinstance(item.get("role"), str) and item["role"] else None,
                "name": str(name) if name else "",
                "basename": base,
                "basename_folded": catalog_index._fold(base) if base else "",
                "stem_folded": catalog_index._fold(stem) if stem else "",
                "kind": str(item["kind"]) if isinstance(item.get("kind"), str) and item["kind"] else None,
                "media_type": str(item["media_type"]) if isinstance(item.get("media_type"), str) and item["media_type"] else None,
                "source_schema": str(item["source_schema"]) if isinstance(item.get("source_schema"), str) and item["source_schema"] else None,
                "object_type": str(ot) if isinstance(ot, str) and ot else None,
                "published": (
                    bool(item["published"])
                    if "published" in item and item["published"] is not None
                    else (True if (item.get("publication") is not None or item.get("original_input")) else None)
                ),
            }
            merged[key] = rec
            order.append(key)
        else:
            for field, val in (
                ("role", item.get("role")),
                ("kind", item.get("kind")),
                ("media_type", item.get("media_type")),
                ("source_schema", item.get("source_schema")),
                ("object_type", ot),
            ):
                if rec[field] is None and isinstance(val, str) and val:
                    rec[field] = val
            if not rec["basename"] and base:
                rec["name"] = str(name)
                rec["basename"] = base
                rec["basename_folded"] = catalog_index._fold(base)
                rec["stem_folded"] = catalog_index._fold(stem)

    out = [merged[k] for k in order]
    base_counts = Counter(m["basename_folded"] for m in out if m["basename_folded"])
    for m in out:
        m["basename_collision"] = bool(m["basename_folded"] and base_counts[m["basename_folded"]] > 1)
    return out


def _is_structured_output_id(text: str, raw_goal: str) -> bool:
    """Accept single-token identifiers of any length or short (<=4-word) punctuation-free labels; reject raw goal echoes and prose sentences."""
    if not text or text == raw_goal or "\n" in text:
        return False
    if any(p in text for p in (". ", "; ", "?", "!", "。", "，", "；", "？", "！")):
        return False
    if not any(ch.isspace() for ch in text):
        return True
    return len(text.split()) <= 4


def _slot_needs_binding_reason(spec: dict[str, Any]) -> str | None:
    """Identify slots requiring runtime binding/lookup/condition checks even when compiled optional=True."""
    if spec.get("authorized_lookup") or spec.get("origin") in ("authorized_lookup", "sibling_job_output"):
        return "authorized_lookup_slot"
    if spec.get("conditional_required") or spec.get("required_when"):
        return "conditional_required_slot"
    return None


def extract_discovery_signals(
    brief: dict[str, Any],
    *,
    focus_text: str = "",
    raw_hypotheses: dict[str, Any] | None = None,
    decision_delta: dict[str, Any] | None = None,
    open_gaps: Any = None,
    visible_materials: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Pure same-snapshot signal extraction (ZERO SQL, ZERO disk reads, ZERO validators)."""
    mats = visible_materials if visible_materials is not None else normalize_visible_materials(brief)
    goal_text = _goal_text(brief, focus_text=focus_text)
    goal_words = tuple(catalog_index._context_words({"question": goal_text, "available_inputs": mats}))

    req_outputs: set[str] = set()
    needed_roles: set[str] = set()
    disc_parts: list[str] = []
    explicit_parts: list[str] = [goal_text]

    raw_goal_stripped = str(brief.get("goal") or "").strip()
    if isinstance(brief.get("catalog_discovery"), dict):
        cd = brief["catalog_discovery"]
        for ro in cd.get("required_outputs") or ():
            if not isinstance(ro, str) or not ro.strip():
                continue
            ro_s = ro.strip()
            # catalog_survey.describe falls back to placing the full raw goal prose inside required_outputs;
            # accept any single-token structured identifier (regardless of length) or short label, rejecting prose.
            if not _is_structured_output_id(ro_s, raw_goal_stripped):
                continue
            req_outputs.add(catalog_index._fold(ro_s))
            disc_parts.append(ro_s)
        if cd.get("pi_update"):
            disc_parts.append(str(cd["pi_update"]))
            explicit_parts.append(str(cd["pi_update"]))

    for item in (brief.get("pi_dialogue") or ())[-2:]:
        if isinstance(item, dict) and item.get("text"):
            disc_parts.append(str(item["text"]))

    if isinstance(brief.get("needed_research_roles"), (list, tuple)):
        for role in brief["needed_research_roles"]:
            if isinstance(role, str) and role.strip():
                needed_roles.add(catalog_index._fold(role.strip()))
                disc_parts.append(role)

    # Open gaps (explicit arg or brief.research_progress.open_gaps)
    gaps_src = open_gaps
    if gaps_src is None and isinstance(brief.get("research_progress"), dict):
        gaps_src = brief["research_progress"].get("open_gaps")
    for gap in gaps_src or ():
        if isinstance(gap, str) and gap.strip():
            disc_parts.append(gap)
        elif isinstance(gap, dict):
            for k in ("description", "question", "reason", "gap_kind", "summary", "metric_id", "expected_output"):
                if isinstance(gap.get(k), str) and gap[k].strip():
                    disc_parts.append(gap[k])
                    if k in ("metric_id", "expected_output"):
                        req_outputs.add(catalog_index._fold(gap[k].strip()))
            for ro in gap.get("required_outputs") or ():
                if isinstance(ro, str) and ro.strip():
                    req_outputs.add(catalog_index._fold(ro.strip()))
                    disc_parts.append(ro)
            for rr in gap.get("research_roles") or ():
                if isinstance(rr, str) and rr.strip():
                    needed_roles.add(catalog_index._fold(rr.strip()))
                    disc_parts.append(rr)
            if isinstance(gap.get("role"), str) and gap["role"].strip():
                needed_roles.add(catalog_index._fold(gap["role"].strip()))
                disc_parts.append(gap["role"])

    # Untruncated hypotheses & active intents (explicit raw_hypotheses or pinned_handoff_header/research_intents)
    hyp_list = (
        raw_hypotheses.get("active_hypotheses")
        if isinstance(raw_hypotheses, dict)
        else (brief.get("pinned_handoff_header") or {}).get("active_hypotheses")
    ) or ()
    for hyp in hyp_list:
        if not isinstance(hyp, dict):
            continue
        for k in ("statement", "hypothesis", "question", "summary", "metric_id"):
            if isinstance(hyp.get(k), str) and hyp[k].strip():
                disc_parts.append(hyp[k])
                if k == "metric_id":
                    req_outputs.add(catalog_index._fold(hyp[k].strip()))
        pred = hyp.get("prediction")
        if isinstance(pred, dict) and isinstance(pred.get("metric_id"), str) and pred["metric_id"].strip():
            req_outputs.add(catalog_index._fold(pred["metric_id"].strip()))
            disc_parts.append(pred["metric_id"])
        for rr in hyp.get("research_roles") or hyp.get("role_gaps") or ():
            if isinstance(rr, str) and rr.strip():
                needed_roles.add(catalog_index._fold(rr.strip()))
                disc_parts.append(rr)
        for g in hyp.get("gaps") or hyp.get("missing_evidence") or ():
            if isinstance(g, str) and g.strip():
                disc_parts.append(g)
            elif isinstance(g, dict):
                for gk in ("kind", "description", "metric_id", "reason"):
                    if isinstance(g.get(gk), str) and g[gk].strip():
                        disc_parts.append(g[gk])
                        if gk == "metric_id":
                            req_outputs.add(catalog_index._fold(g[gk].strip()))

    intent_list = (
        raw_hypotheses.get("active_intents")
        if isinstance(raw_hypotheses, dict)
        else brief.get("research_intents")
    ) or ()
    for it in intent_list:
        if not isinstance(it, dict):
            continue
        if isinstance(it.get("question"), str) and it["question"].strip():
            disc_parts.append(it["question"])
            explicit_parts.append(it["question"])
        for ro in it.get("required_outputs") or ():
            if isinstance(ro, str) and ro.strip():
                req_outputs.add(catalog_index._fold(ro.strip()))
                disc_parts.append(ro)
        for rr in it.get("research_roles") or ():
            if isinstance(rr, str) and rr.strip():
                needed_roles.add(catalog_index._fold(rr.strip()))
                disc_parts.append(rr)

    # Same-snapshot scientific_assessments (UNASSESSED / CONTRADICTED / FAILED gaps)
    for row in brief.get("scientific_assessments") or ():
        if not isinstance(row, dict):
            continue
        st = str(row.get("status") or "").upper()
        if st in ("UNASSESSED", "CONTRADICTED", "FAILED", "REJECTED", "MISSING", "INCONCLUSIVE"):
            for k in ("metric_id", "dimension"):
                if isinstance(row.get(k), str) and row[k].strip():
                    req_outputs.add(catalog_index._fold(row[k].strip()))
                    disc_parts.append(row[k])
            for mr in row.get("missing_reasons") or ():
                if isinstance(mr, str) and mr.strip():
                    disc_parts.append(mr)

    # Same-snapshot decision_delta (counterevidence / adverse verification / failures)
    delta_obj = decision_delta if isinstance(decision_delta, dict) else brief.get("decision_delta")
    if isinstance(delta_obj, dict):
        for ch in delta_obj.get("changed_items") or ():
            if not isinstance(ch, dict):
                continue
            if ch.get("priority") == 0 or ch.get("kind") in (
                "counterevidence", "substantive_counterevidence", "adverse_verification", "verification_adverse", "node_failed",
            ):
                for k in ("summary", "reason", "dimension", "metric_id", "affected_object", "question"):
                    if isinstance(ch.get(k), str) and ch[k].strip():
                        disc_parts.append(ch[k])
                        if k in ("metric_id", "dimension"):
                            req_outputs.add(catalog_index._fold(ch[k].strip()))
                for rr in ch.get("research_roles") or ():
                    if isinstance(rr, str) and rr.strip():
                        needed_roles.add(catalog_index._fold(rr.strip()))
                        disc_parts.append(rr)

    # Same-snapshot substantive_counterevidence & opposed/disputed claims
    for ce in brief.get("substantive_counterevidence") or ():
        if isinstance(ce, dict):
            for k in ("summary", "affected_object", "reason"):
                if isinstance(ce.get(k), str) and ce[k].strip():
                    disc_parts.append(ce[k])
    for claim in brief.get("claims") or ():
        if not isinstance(claim, dict):
            continue
        mat = claim.get("maturity") if isinstance(claim.get("maturity"), dict) else {}
        if claim.get("direction") == "opposed" or claim.get("disputed") or mat.get("gaps"):
            if isinstance(claim.get("statement"), str) and claim["statement"].strip():
                disc_parts.append(claim["statement"])
            for g in mat.get("gaps") or ():
                if isinstance(g, dict) and isinstance(g.get("kind"), str):
                    disc_parts.append(g["kind"])

    # Failed / contradicted nodes contribute their open scientific question/failure context (not capability name)
    for node in brief.get("nodes") or ():
        if not isinstance(node, dict):
            continue
        ver = node.get("verification") if isinstance(node.get("verification"), dict) else {}
        if node.get("status") == "FAILED" or str(ver.get("overall_verdict") or "").upper() in ("CONTRADICTED", "REJECTED"):
            if isinstance(node.get("question"), str) and node["question"].strip():
                disc_parts.append(node["question"])

    disc_text = " ".join(p for p in disc_parts if p)
    disc_words = tuple(catalog_index._words(disc_text, mask_subsumed=True)) if disc_text else ()
    disc_words = tuple(w for w in disc_words if not w.isdigit())
    has_round_disc_signals = bool(disc_words)
    # On opening turns without round-2+ delta/gaps/hypotheses/counterevidence yet,
    # the opening goal statement IS the discriminating context (scored strictly over _positive_fields).
    # Once round-2+ discriminating signals exist, they govern discriminating_relevance directly so
    # evidence reversals supersede stale opening text.
    if not has_round_disc_signals and goal_words:
        disc_text = goal_text
        disc_words = goal_words
    explicit_text = " ".join(p for p in explicit_parts if p)
    visible_ots = frozenset(m["object_type"] for m in mats if m.get("object_type"))

    return {
        "goal_text": goal_text,
        "goal_words": goal_words,
        "explicit_text": explicit_text,
        "explicit_folded": catalog_index._fold(explicit_text),
        "discriminating_text": disc_text,
        "discriminating_words": disc_words,
        "has_round_disc_signals": has_round_disc_signals,
        "required_outputs": frozenset(req_outputs),
        "needed_roles": frozenset(needed_roles),
        "visible_object_types": visible_ots,
    }


def _match_recipe_slot_materials(
    slot_name: str,
    meta: Any,
    visible_materials: list[dict[str, Any]],
) -> tuple[str, str]:
    """Pure 4-state evaluation for one external recipe input slot."""
    if not visible_materials:
        return "missing", "missing_recipe_input"
    expected_kind = meta.get("kind") if isinstance(meta, dict) else None
    expected_mt = (meta.get("media_type") or meta.get("inferred_media_type")) if isinstance(meta, dict) else None
    expected_schema = meta.get("source_schema") if isinstance(meta, dict) else None
    expected_ot = meta.get("object_type") if isinstance(meta, dict) else None

    compat: list[dict[str, Any]] = []
    had_ot_incompat = False
    for m in visible_materials:
        ot_ok = capability_contract.object_types_compatible(m.get("object_type"), expected_ot)
        if ot_ok is False:
            had_ot_incompat = True
            continue
        if expected_mt and m.get("media_type") and m["media_type"] != expected_mt:
            continue
        if expected_schema and m.get("source_schema") and m["source_schema"] != expected_schema:
            continue
        if expected_kind and m.get("kind") and m["kind"] != expected_kind:
            if not (expected_mt == "application/json" and m.get("media_type") == "application/json"):
                continue
        compat.append(m)

    if not compat:
        return "missing", ("object_type_incompatible" if had_ot_incompat else "missing_recipe_input")
    slot_folded = catalog_index._fold(slot_name)
    role_exact = [m for m in compat if m.get("role") and catalog_index._fold(m["role"]) == slot_folded]
    if len(role_exact) > 1:
        return "ambiguous_material", "multiple_materials_for_slot"
    if len(role_exact) == 1:
        m = role_exact[0]
        if m.get("basename_collision"):
            return "ambiguous_material", "duplicate_basename_materials"
        if expected_ot is not None and m.get("object_type") is None:
            return "needs_binding", "unverified_material_object_type"
        return "matched", "slot_matched"
    if len(compat) > 1:
        return "ambiguous_material", "ambiguous_recipe_input"
    if compat[0].get("basename_collision"):
        return "ambiguous_material", "duplicate_basename_materials"
    return "needs_binding", "recipe_input_needs_binding"


def evaluate_material_fit(
    row: dict[str, Any],
    visible_materials: list[dict[str, Any]],
) -> dict[str, Any]:
    """Pure 4-state material fit across ALL required slots (deletes roles[:3]).

    Primary state precedence: ``missing > ambiguous_material > needs_binding > matched``.
    Always tests ``object_types_compatible(...) is False`` / ``is None`` (never ``if not ...``).
    """
    kind = str(row.get("kind") or "method")
    slot_reasons: list[dict[str, str]] = []
    missing_slots: list[str] = []
    ambiguous_slots: list[str] = []
    needs_binding_slots: list[str] = []
    matched_slots: list[str] = []

    def _record(slot: str, state: str, reason: str) -> None:
        if state == "missing":
            missing_slots.append(slot)
        elif state == "ambiguous_material":
            ambiguous_slots.append(slot)
        elif state == "needs_binding":
            needs_binding_slots.append(slot)
        elif state == "matched":
            matched_slots.append(slot)
        if state != "matched":
            slot_reasons.append({"slot": slot, "state": state, "reason": reason})

    if kind == "method":
        roles = list(catalog_index._input_roles(row))
        raw_specs = row.get("input_slot_specs") or ()
        spec_by_role: dict[str, dict[str, Any]] = {}
        for s in raw_specs:
            if isinstance(s, dict) and isinstance(s.get("role"), str):
                spec_by_role[s["role"]] = s
                if s["role"] not in roles:
                    roles.append(s["role"])
        optional_set = {
            r for r, s in spec_by_role.items() if s.get("optional")
        } | set(row.get("optional_input_roles") or ())
        input_ot_map = row.get("input_object_types") if isinstance(row.get("input_object_types"), dict) else {}

        for r in roles:
            spec = spec_by_role.get(r) or {}
            # Check authorized_lookup / sibling_job_output / conditional_required BEFORE skipping ordinary
            # optional slots, because contract compilation marks authorized_lookup slots optional=True.
            nb_reason = _slot_needs_binding_reason(spec)
            if nb_reason is not None:
                _record(r, "needs_binding", nb_reason)
                continue
            if r in optional_set:
                continue

            exp_ot = input_ot_map.get(r) or spec.get("object_type")
            r_folded = catalog_index._fold(r)
            role_ok: list[dict[str, Any]] = []
            ot_only_ok: list[dict[str, Any]] = []
            base_ok: list[dict[str, Any]] = []
            had_ot_incompat = False

            for m in visible_materials:
                compat = capability_contract.object_types_compatible(m.get("object_type"), exp_ot)
                if m.get("role") == r:
                    if compat is False:
                        had_ot_incompat = True
                    else:
                        role_ok.append(m)
                else:
                    if exp_ot is not None and compat is True:
                        ot_only_ok.append(m)
                    elif compat is not False and (
                        m.get("basename_folded") == r_folded or m.get("stem_folded") == r_folded
                    ):
                        base_ok.append(m)

            if len(role_ok) > 1:
                _record(r, "ambiguous_material", "multiple_materials_for_role")
            elif len(role_ok) == 1:
                m = role_ok[0]
                if m.get("basename_collision"):
                    _record(r, "ambiguous_material", "duplicate_basename_materials")
                elif exp_ot is not None and m.get("object_type") is None:
                    _record(r, "needs_binding", "unverified_material_object_type")
                else:
                    _record(r, "matched", "role_matched")
            elif exp_ot is not None and ot_only_ok:
                if len(ot_only_ok) > 1:
                    _record(r, "ambiguous_material", "multiple_compatible_object_types")
                elif ot_only_ok[0].get("basename_collision"):
                    _record(r, "ambiguous_material", "duplicate_basename_materials")
                else:
                    _record(r, "needs_binding", "compatible_object_type_needs_role_binding")
            elif base_ok:
                if len(base_ok) > 1 or base_ok[0].get("basename_collision"):
                    _record(r, "ambiguous_material", "duplicate_basename_materials")
                else:
                    _record(r, "needs_binding", "basename_match_needs_role_binding")
            else:
                _record(r, "missing", "object_type_incompatible" if had_ot_incompat else "missing_required_role")

        # Grouped inputs: separate valid grouped-role bindings (`manifest.GROUPED_ROLE`) from
        # object_type-only candidates that still require binding to a valid grouped role.
        grouped = row.get("grouped_inputs") if isinstance(row.get("grouped_inputs"), dict) else None
        if grouped is not None:
            min_count = int(grouped.get("min_count", 1))
            grouped_ot = (
                row.get("grouped_item_object_type")
                or grouped.get("item_object_type")
                or grouped.get("object_type")
            )
            fixed_set = set(roles)
            bound_grouped: dict[str, dict[str, Any]] = {}
            ot_only_grouped: dict[str, dict[str, Any]] = {}
            for m in visible_materials:
                compat = capability_contract.object_types_compatible(m.get("object_type"), grouped_ot)
                if compat is False:
                    continue
                role_s = m.get("role") or ""
                is_grouped_role = bool(role_s and role_s not in fixed_set and manifest.GROUPED_ROLE.fullmatch(role_s))
                if is_grouped_role:
                    bound_grouped[m["key"]] = m
                    ot_only_grouped.pop(m["key"], None)
                elif grouped_ot is not None and compat is True and role_s not in fixed_set and m["key"] not in bound_grouped:
                    ot_only_grouped[m["key"]] = m
            total_avail = len(bound_grouped) + len(ot_only_grouped)
            if total_avail < min_count:
                _record("grouped_inputs", "missing", f"missing_grouped_inputs:{min_count - total_avail}")
            elif len(bound_grouped) < min_count:
                combined_vals = (*bound_grouped.values(), *ot_only_grouped.values())
                if any(m.get("basename_collision") for m in combined_vals):
                    _record("grouped_inputs", "ambiguous_material", "duplicate_basename_grouped_materials")
                else:
                    _record("grouped_inputs", "needs_binding", "grouped_object_type_needs_role_binding")
            elif any(m.get("basename_collision") for m in bound_grouped.values()):
                _record("grouped_inputs", "ambiguous_material", "duplicate_basename_grouped_materials")
            elif grouped_ot is not None and any(m.get("object_type") is None for m in bound_grouped.values()):
                _record("grouped_inputs", "needs_binding", "unverified_grouped_object_type")
            else:
                _record("grouped_inputs", "matched", "grouped_matched")

    elif kind == "recipe":
        auth_roles = row.get("_step_authorized_lookup_roles") or row.get("authorized_lookup_roles") or ()
        for ar in auth_roles:
            if isinstance(ar, str) and ar:
                _record(ar, "needs_binding", "authorized_lookup_step_input")
        for step in row.get("steps") or ():
            if isinstance(step, dict):
                for inp in step.get("inputs") or ():
                    if isinstance(inp, dict) and inp.get("authorized_lookup"):
                        _record(str(inp["authorized_lookup"]), "needs_binding", "authorized_lookup_step_input")
        rec_inputs = row.get("inputs")
        if isinstance(rec_inputs, dict):
            for sname, smeta in rec_inputs.items():
                st, rsn = _match_recipe_slot_materials(str(sname), smeta, visible_materials)
                _record(str(sname), st, rsn)

    elif kind == "module":
        # Align with v62b_handoff.select_materials: input_roles is a per-item allowlist (plus '*' wildcard),
        # never an all-required slot set; omitted/unknown input_roles stays neutral (cost=(0,1)).
        mod_roles = row.get("input_roles")
        published_only = bool(row.get("published_inputs_only"))
        if isinstance(mod_roles, (list, tuple)) and mod_roles:
            role_set = {r for r in mod_roles if isinstance(r, str) and r}
            if role_set:
                eligible_mats = [
                    m for m in visible_materials
                    if not published_only or m.get("published") is not False
                ]
                if "*" in role_set:
                    if eligible_mats:
                        _record("*", "matched", "wildcard_allowed")
                    elif visible_materials and published_only:
                        _record("published_inputs", "needs_binding", "published_inputs_only")
                else:
                    role_matches = [m for m in eligible_mats if m.get("role") in role_set]
                    if role_matches:
                        _record("input_roles", "matched", "module_allowlist_matched")
                    elif visible_materials:
                        _record("input_roles", "needs_binding", "module_input_role_unbound")

    if missing_slots:
        primary = "missing"
        cost = (_MATERIAL_STATE_RANK[primary], len(missing_slots))
    elif ambiguous_slots:
        primary = "ambiguous_material"
        cost = (_MATERIAL_STATE_RANK[primary], len(ambiguous_slots))
    elif needs_binding_slots:
        primary = "needs_binding"
        cost = (_MATERIAL_STATE_RANK[primary], len(needs_binding_slots))
    else:
        primary = "matched"
        # Distinguish genuinely material-matched required slots (0, 0) from 0-required-slot cards (0, 1).
        cost = (0, 0 if matched_slots else 1)

    return {
        "state": primary,
        "cost": cost,
        "matched_slot_count": len(matched_slots),
        "missing_slots": missing_slots,
        "ambiguous_slots": ambiguous_slots,
        "needs_binding_slots": needs_binding_slots,
        "slot_reasons": slot_reasons,
    }


def _row_match_score(
    row: dict[str, Any],
    words: tuple[str, ...],
    query_text: str = "",
) -> tuple[int, int]:
    """Positive-whitelist relevance matcher (ignores limitations/caveats and stopwords)."""
    if not words:
        return 0, 0
    score, hit_count, _ = catalog_index._positive_match_score(row, words, query_text)
    return score, hit_count


def _declared_weight(row: dict[str, Any]) -> int:
    raw_w = row.get("selection_weight")
    return int(raw_w) if raw_w is not None else 50


def _collection_scope_multiplier(row: dict[str, Any], query_text: str) -> float:
    """Purely metadata-driven scope factor: dampen cards whose declared collections are all
    specialized to non-generic subject tokens absent from the research question."""
    cols = [c for c in (row.get("collections") or ()) if isinstance(c, str) and c.strip()]
    if not cols or not query_text:
        return 1.0
    q_fold = catalog_index._fold(query_text)
    generic = catalog_index._GENERIC_TERMS | {"fold", "orthogonal", "cpu", "gpu", "public", "biophysics", "bio", "science"}
    col_subjects: list[set[str]] = []
    for c in cols:
        toks = {
            t for t in re.split(r"[^a-z0-9\u4e00-\u9fff]+", catalog_index._fold(c))
            if len(t) >= 3 and t not in generic
        }
        if not toks:
            # At least one general-purpose collection (e.g. protein_design, fold_orthogonal) -> never dampen!
            return 1.0
        col_subjects.append(toks)
    if any(any(catalog_index._whole_token_in(t, q_fold) for t in toks) for toks in col_subjects):
        return 1.0
    return 0.45


def _score_row(
    row: dict[str, Any],
    words: tuple[str, ...],
    *,
    query_text: str = "",
    routing_families: dict[str, Any] | None = None,
    match_stats: tuple[int, int] | None = None,
    material_cost: tuple[int, int] | None = None,
) -> tuple[Any, ...]:
    """Ranking key incorporating positive-whitelist match, collection-scope alignment, material fit, and declared weight."""
    ref = str(row.get("reference") or "")
    score, hit_count = _row_match_score(row, words, query_text) if match_stats is None else match_stats
    if score > 0 and query_text:
        score = int(score * _collection_scope_multiplier(row, query_text))
    weight = _declared_weight(row)
    quarantined = 1 if catalog_index._is_quarantined_reference(ref, routing_families) else 0
    mcost = material_cost if material_cost is not None else (0, 0)
    return (
        quarantined,
        -score,
        -hit_count,
        mcost,
        0 if row.get("status") == "available" else 1,
        -weight,
        catalog_index._version_order(ref),
    )


def _explicit_hit_level(row: dict[str, Any], signals: dict[str, Any], *, current: bool = True) -> int:
    """Return 2 for explicit reference/id mention, 1 for specific positive alias match, else 0."""
    exp_folded = signals.get("explicit_folded") or ""
    if not exp_folded:
        return 0
    ref = catalog_index._fold(str(row.get("reference") or row.get("capability_version") or ""))
    base = ref.rsplit("@", 1)[0] if "@" in ref else ref
    for token in (ref, base, catalog_index._fold(str(row.get("canonical_method_id") or ""))):
        is_specific = len(token) >= 6 or ("-" in token) or ("_" in token) or ("@" in token)
        if is_specific and token not in catalog_index._GENERIC_TERMS:
            if catalog_index._whole_token_in(token, exp_folded):
                return 2
    if catalog_index._exact_alias_match(row, signals.get("goal_text") or "", signals.get("goal_words") or (), current=current):
        return 1
    canon = catalog_index._fold(str(row.get("canonical_method_id") or ""))
    ref_stems = {
        part
        for src in (base, canon)
        for part in re.split(r"[-_/.\s]+", src)
        if len(part) >= 2 and part not in catalog_index._GENERIC_TERMS
    }
    for phrase in catalog_index._declared_phrases(row, ("aliases", "names")):
        # Structural specificity: a short alias is specific if it equals a non-generic stem
        # of this row's own reference/canonical_method_id (e.g. `af3` on `af3-fold@3`), or is a
        # compound/multi-word phrase, or >=6 ASCII / >=4 non-ASCII chars. Generic format words
        # like `pdb` that are not a stem of the row's own reference remain filtered out.
        is_specific_alias = (
            (phrase in ref_stems)
            or (" " in phrase or "-" in phrase or "_" in phrase)
            or (len(phrase) >= 6 and phrase.isascii())
            or (not phrase.isascii() and len(phrase) >= 4)
        )
        if is_specific_alias and phrase not in catalog_index._GENERIC_TERMS:
            if catalog_index._whole_token_in(phrase, exp_folded):
                return 1
    return 0


def _contract_gap_fit_score(row: dict[str, Any], signals: dict[str, Any]) -> int:
    """Count distinct positive contract/gap/role matches (zero domain hardcoding)."""
    hits: set[str] = set()
    req_outputs = signals.get("required_outputs") or frozenset()
    if req_outputs:
        out_tokens = {
            catalog_index._fold(tok)
            for tok in catalog_index._positive_output_tokens(row.get("outputs"))
            if isinstance(tok, str) and tok
        }
        if isinstance(row.get("produces"), (list, tuple)):
            out_tokens.update(catalog_index._fold(p) for p in row["produces"] if isinstance(p, str) and p)
        elif isinstance(row.get("produces"), str) and row["produces"]:
            out_tokens.add(catalog_index._fold(row["produces"]))
        for req in req_outputs:
            if req in out_tokens or any(req in tok or tok in req for tok in out_tokens if len(tok) >= 3 and len(req) >= 3):
                hits.add(f"out:{req}")

    # B2-C9: research_roles (and declared module focuses) gap matching (never uses runtime module_role!)
    row_roles = {
        catalog_index._fold(r)
        for r in (row.get("research_roles") or ())
        if isinstance(r, str) and r.strip()
    }
    if row.get("kind") == "module":
        for f in (row.get("focuses") or ()):
            if isinstance(f, str) and f.strip():
                cf = catalog_index._fold(f.strip())
                if cf and cf not in catalog_index._GENERIC_TERMS:
                    row_roles.add(cf)
    if row_roles:
        needed_roles = signals.get("needed_roles") or frozenset()
        for nr in needed_roles:
            if nr in row_roles or any(nr in rr or rr in nr for rr in row_roles if len(rr) >= 3 and len(nr) >= 3):
                hits.add(f"role:{nr}")
        disc_words = signals.get("discriminating_words") or ()
        for rr in row_roles:
            rr_parts = [p for p in re.split(r"[^a-z0-9\u4e00-\u9fff]+", rr) if len(p) >= 3]
            if rr_parts and any(p in disc_words for p in rr_parts):
                hits.add(f"role_disc:{rr}")

    # B2-C1: typed input object_type compatibility with visible materials (strictly `is True`)
    vis_ots = signals.get("visible_object_types") or frozenset()
    if vis_ots:
        declared_in_ots: list[str] = []
        if isinstance(row.get("input_object_types"), dict):
            declared_in_ots.extend(v for v in row["input_object_types"].values() if isinstance(v, str) and v)
        if isinstance(row.get("grouped_item_object_type"), str) and row["grouped_item_object_type"]:
            declared_in_ots.append(row["grouped_item_object_type"])
        for exp_ot in declared_in_ots:
            if any(capability_contract.object_types_compatible(mat_ot, exp_ot) is True for mat_ot in vis_ots):
                hits.add(f"ot:{exp_ot}")

    return len(hits)


def _same_scale_cost(row: dict[str, Any]) -> int:
    raw = catalog_index._fold(str(row.get("cost_class") or "unspecified")).strip()
    base = _COST_CLASS_SCALE.get(raw, 1)
    if row.get("paid_api_calls"):
        base += 1
    return base


def _routing_preference(
    row: dict[str, Any],
    *,
    routing_families: dict[str, Any] | None = None,
    dep_state: str | None = None,
) -> tuple[int, int]:
    """Cross-family routing preference: strictly quarantined + scope readiness tier.

    Intra-family `_routing_tier` (verified_default vs fallback vs undeclared) stays strictly
    inside `select_family_representatives` so declared families never outrank undeclared
    families across unrelated domains on zero-relevance ties.
    """
    ref = str(row.get("reference") or "")
    quarantined = 1 if catalog_index._is_quarantined_reference(ref, routing_families) else 0
    status = str(row.get("status") or "")
    if status == "available" and dep_state != "unprobed_auto":
        exec_tier = 0
    elif status in ("available", "selectable"):
        exec_tier = 1
    elif status in ("needs_exact_provider", "preview_only", "shareable_suggest_lead"):
        exec_tier = 2
    else:
        exec_tier = 3
    return (quarantined, exec_tier)


def score_discovery_candidate(
    row: dict[str, Any],
    signals: dict[str, Any],
    material_fit: dict[str, Any],
    *,
    routing_families: dict[str, Any] | None = None,
    current: bool = True,
    dep_state: str | None = None,
) -> tuple[Any, ...]:
    """Exact 12-component unified A2 lexicographic sort tuple (zero domain/family if/else).

    Tuple layout (B2-C5):
      0: -explicit_hit
      1: -contract_gap_fit
      2: -discriminating_relevance
      3: material_cost
      4: -positive_coverage (score, hits)
      5: routing_preference
      6: -declared_weight
      7: same_scale_incremental_cost
      8: kind
      9: ref
     10: provider
     11: digest
    """
    ref = str(row.get("reference") or "")
    kind = str(row.get("kind") or "method")
    provider = str(row.get("provider") or "")
    digest = str(row.get("digest") or row.get("portable_sha256") or "")

    explicit_hit = _explicit_hit_level(row, signals, current=current)
    gap_fit = _contract_gap_fit_score(row, signals)
    disc_score, _disc_hits, _ = catalog_index._positive_match_score(
        row, signals.get("discriminating_words") or (), signals.get("discriminating_text") or "",
    )
    pos_score, pos_hits, _ = catalog_index._positive_match_score(
        row, signals.get("goal_words") or (), signals.get("goal_text") or "",
    )
    # Tiered discriminating relevance (strictly per-card, domain-agnostic):
    # - Tier 2: matches active discriminating signals (or opening positive goal signal >= 5)
    # - Tier 1: non-generic positive goal relevance (>= 5) when round-2+ signals did not hit directly
    # - Tier 0: zero or generic-only (<= 4) noise — never leaps over relevant cards solely via 0 required inputs
    if signals.get("has_round_disc_signals"):
        if disc_score >= 5:
            disc_rel = (-2, -disc_score)
        elif pos_score >= 5:
            disc_rel = (-1, 0)
        else:
            disc_rel = (0, 0)
    else:
        if disc_score >= 5:
            disc_rel = (-2, -disc_score)
        else:
            disc_rel = (0, 0)
    routing_pref = _routing_preference(row, routing_families=routing_families, dep_state=dep_state)
    weight = _declared_weight(row)
    cost = _same_scale_cost(row)

    exact_id_hit = 1 if explicit_hit >= 2 else 0
    alias_hit = 1 if explicit_hit == 1 else 0
    return (
        -exact_id_hit,
        -gap_fit,
        -alias_hit,
        disc_rel,
        material_fit["cost"],
        (-pos_score, -pos_hits),
        routing_pref,
        -weight,
        cost,
        kind,
        ref,
        provider,
        digest,
    )


def rank_discovery_candidates(
    rows: list[dict[str, Any]],
    signals: dict[str, Any],
    visible_materials: list[dict[str, Any]],
    *,
    ranking_mode: str = DEFAULT_RANKING_MODE,
    routing_families: dict[str, Any] | None = None,
    current: bool = True,
    dep_state_by_key: dict[tuple[str, str, str], str] | None = None,
) -> list[dict[str, Any]]:
    """Pure family-representative collapse + ranking (returns annotated items with sort key & tie flag)."""
    dep_map = dep_state_by_key or {}

    def _row_key(r: dict[str, Any]) -> tuple[str, str, str]:
        return (
            str(r.get("reference") or ""),
            str(r.get("provider") or ""),
            str(r.get("digest") or r.get("portable_sha256") or ""),
        )

    if ranking_mode == "a2":
        # Compute positive-whitelist relevance BEFORE family representative selection so
        # intra-family representative selection preserves match_score magnitude (B2-C5).
        pos_stats = {}
        for r in rows:
            ps, ph, _ = catalog_index._positive_match_score(
                r, signals.get("goal_words") or (), signals.get("goal_text") or "",
            )
            ds, _, _ = catalog_index._positive_match_score(
                r, signals.get("discriminating_words") or (), signals.get("discriminating_text") or "",
            )
            pos_stats[id(r)] = (ps + ds, ph)
        reps = catalog_index.select_family_representatives(
            rows,
            routing_families=routing_families,
            match_score_of=(lambda r: pos_stats[id(r)][0]) if (signals.get("goal_words") or signals.get("discriminating_words")) else None,
            alias_match_of=(
                lambda r: catalog_index._exact_alias_match(
                    r, signals.get("goal_text") or "", signals.get("goal_words") or (), current=current
                )
            )
            if signals.get("goal_words")
            else None,
        )
        scored: list[dict[str, Any]] = []
        prefix_counts: Counter = Counter()
        for r in reps:
            mfit = evaluate_material_fit(r, visible_materials)
            key = score_discovery_candidate(
                r,
                signals,
                mfit,
                routing_families=routing_families,
                current=current,
                dep_state=dep_map.get(_row_key(r)),
            )
            prefix = key[:8]
            prefix_counts[prefix] += 1
            scored.append({"row": r, "material_fit": mfit, "sort_key": key, "prefix": prefix})
        scored.sort(key=lambda it: it["sort_key"])
        for it in scored:
            it["tie_broken_lexically"] = prefix_counts[it["prefix"]] > 1
        return scored

    # Legacy ranking path (for exact 2x2 OldRank baseline comparison)
    words = signals.get("goal_words") or ()
    query_text = signals.get("goal_text") or ""
    stats = {id(r): _row_match_score(r, words, query_text) for r in rows}
    reps = catalog_index.select_family_representatives(
        rows,
        routing_families=routing_families,
        match_score_of=(lambda r: stats[id(r)][0]) if words else None,
        alias_match_of=(
            lambda r: catalog_index._exact_alias_match(r, query_text, words, current=current)
        )
        if words
        else None,
    )
    scored_legacy = []
    for r in reps:
        mfit = evaluate_material_fit(r, visible_materials)
        key = _score_row(
            r,
            words,
            query_text=query_text,
            routing_families=routing_families,
            match_stats=stats[id(r)],
            material_cost=mfit["cost"],
        )
        scored_legacy.append({
            "row": r,
            "material_fit": mfit,
            "sort_key": key,
            "tie_broken_lexically": False,
        })
    scored_legacy.sort(key=lambda it: it["sort_key"])
    return scored_legacy


# ---------------------------------------------------------------------------
# Previous-brief diff & tool-binding re-projection (both use iter_summary_cards!)
# ---------------------------------------------------------------------------

def _previous_ready_map(previous_brief: dict[str, Any] | None) -> dict[str, str]:
    if not isinstance(previous_brief, dict) or previous_brief.get("full_brief_ref"):
        return {}
    summary = previous_brief.get("capability_summary")
    if not isinstance(summary, dict) or not summary_has_cards(summary):
        return {}
    prev: dict[str, str] = {}
    for kind, item in iter_summary_cards(summary):
        if kind != "method":
            continue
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

    Shares the single card reader ``iter_summary_cards()`` across A3 unified and legacy layouts
    so new layouts can never bypass ``read_only`` downgrades. Never mutates the parent summary dict.
    """
    out = deepcopy(summary)
    tools = frozenset(available_tools) if available_tools is not None else None
    can_run_step = tools is not None and "gx_run_step" in tools
    can_decide = tools is not None and "gx_decide_revision" in tools
    can_select = tools is not None and "gx_select_capability" in tools
    can_query = tools is not None and "gx_query_catalog" in tools
    can_inst = tools is not None and "gx_instantiate_recipe" in tools
    can_open = tools is not None and "gx_open_module" in tools
    is_mod = str(out.get("scope") or "").startswith("module:")

    for kind, item in iter_summary_cards(out):
        if tools is None:
            item.pop("entry", None)
            item.pop("rev", None)
            if item.get("action") in ("execute", "select_then_execute", "select_capability_first", "open_module", "preview_then_adopt", "preview_only"):
                item.pop("action", None)
            continue
        entry = item.get("entry")
        if kind == "method":
            if can_run_step and entry in ("add_node", "gx_run_step"):
                item["entry"] = "gx_run_step"
                item.pop("rev", None)
            elif entry == "gx_run_step" and not can_run_step:
                item["entry"] = "add_node" if can_decide else ("gx_select_capability" if can_select else "read_only")
                if item["entry"] == "read_only":
                    item["action"] = "read_only"
            elif entry == "add_node" and not can_decide:
                item["entry"] = "gx_select_capability" if can_select else "read_only"
                item.pop("rev", None)
                if not can_select:
                    item["action"] = "read_only"
            elif entry in ("gx_select_capability", "select_exact_provider") and not can_select:
                if item.get("action") == "select_exact_provider":
                    item["reason"] = "needs_exact_provider"
                item["entry"] = "read_only"
                item.pop("rev", None)
                item["action"] = "read_only"
        elif kind == "skill":
            item["entry"] = "gx_query_catalog" if can_query else "read_only"
        elif kind == "recipe":
            if entry == "gx_instantiate_recipe" and not can_inst:
                item["entry"] = "read_only"
        elif kind == "module":
            if entry == "gx_open_module" and not can_open:
                item["entry"] = "read_only"
                if "action" in item:
                    item["action"] = "read_only"

    entries = out.get("entries")
    if isinstance(entries, dict):
        if tools is None:
            out["entries"] = {}
        else:
            new_entries = dict(entries)
            if can_run_step:
                new_entries["compute"] = (
                    "gx_run_step (direct non-terminating plugin execution; inputs={role: path_or_ref}; unprobed auto-probe)"
                    + (" or add_node" if can_decide else "")
                )
            elif not can_decide and not can_select:
                new_entries["compute"] = "read_only (no compute execution tool bound)"
            elif not can_decide and can_select:
                new_entries["compute"] = "gx_select_capability (selection only)"
            new_entries["details_and_playbooks"] = "gx_query_catalog" if can_query else "read_only"
            if not is_mod and not can_inst:
                new_entries["recipes"] = "read_only (gx_instantiate_recipe not bound)"
            if "modules" in new_entries and not can_open:
                new_entries["modules"] = "read_only (gx_open_module not bound)"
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


# ---------------------------------------------------------------------------
# Exact pin resolution for no-catalog-grant modules (order-invariant across dual providers)
# ---------------------------------------------------------------------------

def _owner_provider(entry: dict[str, Any]) -> str | None:
    prov = entry.get("provider")
    if isinstance(prov, str) and prov:
        return prov
    plugin = entry.get("plugin")
    if isinstance(plugin, dict) and plugin.get("id") and plugin.get("version"):
        return f"{plugin['id']}@{plugin['version']}"
    return None


def _owner_provider_sha(entry: dict[str, Any]) -> str | None:
    sha = entry.get("provider_sha256")
    if isinstance(sha, str) and sha:
        return sha
    plugin = entry.get("plugin")
    if isinstance(plugin, dict) and isinstance(plugin.get("sha256"), str) and plugin["sha256"]:
        return plugin["sha256"]
    return None


def _resolve_no_catalog_module_methods(
    conn: sqlite3.Connection,
    run_id: str,
    scope: str,
    brief: dict[str, Any],
    active: list[dict[str, Any]],
    inputs: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Resolve granted module methods by exact authorized `(cap, digest, provider)` pin.

    Reuses `catalog_index._deployment_present` for provider/sha256/deployment-file verification.
    When an explicit provider pin is present and missing/mismatched, preserves the pinned
    provider's identity with `status="pinned_deployment_missing", execution_granted=False`
    (never silently falling back to another installed provider).
    """
    grant_by_cap: dict[str, list[dict[str, Any]]] = {}
    seen_grants: set[tuple[str, str | None, str | None, str | None]] = set()
    all_grant_rows: list[dict[str, Any]] = [r for r in active if isinstance(r, dict)]
    try:
        all_grant_rows.extend(r for r in module_methods.catalog(conn, run_id, scope) if isinstance(r, dict))
    except Exception:
        pass
    for row in all_grant_rows:
        cap_k = row.get("capability_version")
        if not cap_k:
            continue
        gkey = (str(cap_k), row.get("portable_sha256"), _owner_provider(row), _owner_provider_sha(row))
        if gkey in seen_grants:
            continue
        seen_grants.add(gkey)
        grant_by_cap.setdefault(str(cap_k), []).append(row)

    def _index_installed(rows: Any) -> tuple[dict, dict, dict, dict]:
        by_pin: dict[tuple[str, str | None, str | None], dict[str, Any]] = {}
        by_cap_prov: dict[tuple[str, str], list[dict[str, Any]]] = {}
        by_cap_digest: dict[tuple[str, str], list[dict[str, Any]]] = {}
        by_cap: dict[str, list[dict[str, Any]]] = {}
        sorted_rows = sorted(
            rows,
            key=lambda m: (
                str(m.get("capability_version") or ""),
                str(m.get("provider") or ""),
                str(m.get("portable_sha256") or ""),
            ),
        )
        for m in sorted_rows:
            cap = str(m.get("capability_version") or "")
            dig = m.get("portable_sha256")
            prov = m.get("provider")
            by_pin[(cap, dig, prov)] = m
            if prov:
                by_cap_prov.setdefault((cap, prov), []).append(m)
            if dig:
                by_cap_digest.setdefault((cap, dig), []).append(m)
            by_cap.setdefault(cap, []).append(m)
        return by_pin, by_cap_prov, by_cap_digest, by_cap

    by_pin, by_cap_prov, by_cap_digest, by_cap = _index_installed(catalog_index.installed_methods(registered_only=True))
    cap_entries = list(brief.get("capabilities") or ())

    def _pin_for_entry(cap_entry: Any) -> tuple[str, str | None, str | None, str | None, dict[str, Any] | None]:
        if isinstance(cap_entry, dict):
            cap = str(cap_entry.get("capability_version") or cap_entry.get("reference") or "")
            dig = cap_entry.get("portable_sha256") or cap_entry.get("digest")
            prov = _owner_provider(cap_entry)
            prov_sha = _owner_provider_sha(cap_entry)
        else:
            cap, dig, prov, prov_sha = str(cap_entry or ""), None, None, None
        grant_row: dict[str, Any] | None = None
        grants = grant_by_cap.get(cap) or ()
        if cap and grants:
            if prov is not None:
                matched = [
                    g for g in grants
                    if _owner_provider(g) == prov and (dig is None or g.get("portable_sha256") == dig)
                ]
                if len(matched) == 1:
                    grant_row = matched[0]
            elif dig is not None:
                matched = [g for g in grants if g.get("portable_sha256") == dig]
                if len(matched) == 1:
                    grant_row = matched[0]
            elif len(grants) == 1:
                grant_row = grants[0]
            if grant_row is not None:
                dig = dig or grant_row.get("portable_sha256")
                prov = prov or _owner_provider(grant_row)
                prov_sha = prov_sha or _owner_provider_sha(grant_row)
        return cap, dig, prov, prov_sha, grant_row

    pins = [_pin_for_entry(e) for e in cap_entries]
    needs_archived = any(
        cap
        and (
            (prov is not None and dig is not None and (cap, dig, prov) not in by_pin)
            or (prov is not None and dig is None and (cap, prov) not in by_cap_prov)
            or (prov is None and dig is not None and (cap, dig) not in by_cap_digest)
            or (prov is None and dig is None and cap not in by_cap)
        )
        for cap, dig, prov, _psha, _gr in pins
    )
    if needs_archived:
        by_pin, by_cap_prov, by_cap_digest, by_cap = _index_installed(catalog_index.installed_methods(registered_only=False))

    check_files = bool(inputs is not None and harness_policy.enabled(inputs))
    file_cache: dict[str, bool] = {}

    def _missing_row(cap_entry: Any, grant_row: dict[str, Any] | None, cap: str, dig: str | None, prov: str | None) -> dict[str, Any]:
        if isinstance(grant_row, dict) and grant_row.get("capability_version"):
            base = v62_catalog._public_card(grant_row, metric_contract=True)
        elif isinstance(cap_entry, dict):
            base = dict(cap_entry)
        else:
            base = {}
        return {
            **base,
            "kind": "method",
            "reference": cap,
            "capability_version": cap,
            "digest": dig,
            "provider": prov,
            "status": "pinned_deployment_missing",
            "execution_granted": False,
            "installation_status": "unavailable",
        }

    method_rows: list[dict[str, Any]] = []
    for cap_entry, (cap, dig, prov, prov_sha, grant_row) in zip(cap_entries, pins, strict=True):
        if not cap:
            continue
        if prov is not None:
            # Explicit provider pin: verify exact provider + package sha256 + deployment files.
            # NEVER fall through to another installed provider when pinned provider is absent/mismatched.
            if dig is not None:
                exact_card = by_pin.get((cap, dig, prov))
            else:
                prov_matches = by_cap_prov.get((cap, prov), [])
                exact_card = prov_matches[0] if len(prov_matches) == 1 else None
            exp_sha = prov_sha if prov_sha is not None else catalog_index._UNSET
            if catalog_index._deployment_present(
                exact_card,
                provider=prov,
                expected_provider_sha256=exp_sha,
                check_files=check_files,
                file_cache=file_cache,
            ):
                method_rows.append({
                    **exact_card,
                    "kind": "method",
                    "reference": cap,
                    "capability_version": cap,
                    "digest": exact_card.get("portable_sha256") or dig,
                    "provider": exact_card.get("provider") or prov,
                    "status": "available",
                    "execution_granted": True,
                    "installation_status": "installed",
                })
            else:
                method_rows.append(_missing_row(cap_entry, grant_row, cap, dig, prov))
            continue

        # No explicit provider pin on grant: unique fallback or sorted dual-provider disambiguation.
        matches = (
            by_cap_digest.get((cap, dig), [])
            if dig is not None
            else by_cap.get(cap, [])
        )
        if len(matches) == 1:
            card = matches[0]
            exp_sha = prov_sha if prov_sha is not None else catalog_index._UNSET
            if catalog_index._deployment_present(
                card,
                provider=card.get("provider"),
                expected_provider_sha256=exp_sha,
                check_files=check_files,
                file_cache=file_cache,
            ):
                method_rows.append({
                    **card,
                    "kind": "method",
                    "reference": cap,
                    "capability_version": cap,
                    "digest": card.get("portable_sha256") or dig,
                    "provider": card.get("provider"),
                    "status": "available",
                    "execution_granted": True,
                    "installation_status": "installed",
                })
            else:
                method_rows.append(_missing_row(cap_entry, grant_row, cap, dig, card.get("provider")))
        elif len(matches) > 1:
            # Dual-provider ambiguity without an explicit provider pin: NEVER last-write-wins!
            for card in matches:
                method_rows.append({
                    **card,
                    "kind": "method",
                    "reference": cap,
                    "capability_version": cap,
                    "digest": card.get("portable_sha256") or dig,
                    "provider": card.get("provider"),
                    "status": "needs_exact_provider",
                    "execution_granted": False,
                    "installation_status": "installed",
                })
        else:
            method_rows.append(_missing_row(cap_entry, grant_row, cap, dig, None))
    return method_rows


# ---------------------------------------------------------------------------
# Pure compact card rendering & summary assembly
# ---------------------------------------------------------------------------

def _attach_material_fit_fields(
    item: dict[str, Any],
    mfit: dict[str, Any],
    *,
    include_state: bool = True,
) -> None:
    """Attach compact 4-state material fit onto a card (preserving >=1 missing slot + remainder count)."""
    state = mfit["state"]
    if include_state:
        item["mat"] = state
    if state == "missing" and mfit["missing_slots"]:
        item["miss"] = mfit["missing_slots"][:1]
        if len(mfit["missing_slots"]) > 1:
            item["miss_more"] = len(mfit["missing_slots"]) - 1
    elif state == "ambiguous_material" and mfit["ambiguous_slots"]:
        item["ambig"] = mfit["ambiguous_slots"][:1]
        if len(mfit["ambiguous_slots"]) > 1:
            item["ambig_more"] = len(mfit["ambiguous_slots"]) - 1
    elif state == "needs_binding" and mfit["needs_binding_slots"]:
        item["bind"] = mfit["needs_binding_slots"][:1]
        if len(mfit["needs_binding_slots"]) > 1:
            item["bind_more"] = len(mfit["needs_binding_slots"]) - 1


def _build_compact_card(
    item_rec: dict[str, Any],
    *,
    scope: str,
    bound_tools: frozenset[str] | None,
    can_instantiate_recipe: bool,
    current: bool,
    scope_info: dict[str, Any] | None,
    dep_state_by_key: dict[tuple[str, str, str], str],
    layout_mode: str,
    ranking_mode: str,
) -> dict[str, Any]:
    r = item_rec["row"]
    mfit = item_rec["material_fit"]
    kind = str(r.get("kind") or "method")
    ref = str(r["reference"])
    unified = (layout_mode == "a3")
    show_mat = unified or (ranking_mode == "a2")

    if kind == "method":
        ea = catalog_index._project_entry_action(
            {
                **r,
                "kind": "method",
                "execution_granted": bool(r.get("execution_granted", r.get("status") == "available")),
            },
            scope,
            available_tools=bound_tools,
            modern=current,
            scope_info=scope_info,
        )
        card: dict[str, Any] = {
            **({"kind": "method"} if unified else {}),
            "ref": ref,
            "cost": r.get("cost_class") or "local_cpu",
        }
        if not show_mat:
            # Legacy OldRank+OldLayout compact method card (preserves all required roles without roles[:3] truncation)
            roles = catalog_index._input_roles(r)
            card["in"] = roles
        if ea.get("action") == "select_exact_provider":
            if r.get("provider"):
                card["provider"] = r["provider"]
            if r.get("digest"):
                card["digest"] = str(r["digest"])[:16]
            if "selection_tool" in ea:
                card["action"] = "select_exact_provider"
                card["entry"] = "gx_select_capability"
            elif bound_tools is not None:
                card["reason"] = "needs_exact_provider"
                card["action"] = "read_only"
                card["entry"] = "read_only"
            else:
                card["reason"] = "needs_exact_provider"
        elif ea.get("callable") is True and ea.get("action") in ("execute", "select_then_execute"):
            card["entry"] = "gx_run_step" if ea.get("entry_tool") == "gx_run_step" else "add_node"
        elif ea.get("callable") is True and ea.get("action") == "select_capability_first":
            card["entry"] = "gx_select_capability"
            target = ea.get("exact_target")
            if isinstance(target, dict) and target.get("revision") is not None:
                card["rev"] = target["revision"]
        elif ea.get("reason") != "tool_binding_unknown":
            card["entry"] = "read_only"
        rkey = (ref, str(r.get("provider") or ""), str(r.get("digest") or r.get("portable_sha256") or ""))
        if dep_state_by_key.get(rkey) == "unprobed_auto":
            card["dep"] = "auto"
        if show_mat:
            _attach_material_fit_fields(card, mfit, include_state=True)
    elif kind == "skill":
        card = {
            **({"kind": "skill"} if unified else {}),
            "ref": ref,
            "use": r.get("use") or "knowledge_only",
        }
        if bound_tools is not None:
            card["entry"] = "gx_query_catalog" if "gx_query_catalog" in bound_tools else "read_only"
        if show_mat:
            card["mat"] = mfit["state"]
    elif kind == "recipe":
        from . import v6_recipes
        ea = catalog_index._project_entry_action(
            {**r, "kind": "recipe"},
            scope,
            can_instantiate_recipe=can_instantiate_recipe,
            available_tools=bound_tools,
            modern=current,
            scope_info=scope_info,
        )
        card = {
            **({"kind": "recipe"} if unified else {}),
            "ref": ref,
            "title": str(r.get("title") or ref)[:64],
            **({"steps": int(r["step_count"])} if isinstance(r.get("step_count"), int) and r["step_count"] > 0 else {}),
            **({"variants": int(r["variant_count"])} if isinstance(r.get("variant_count"), int) and r["variant_count"] > 1 else {}),
        }
        if ea.get("callable") is True and ea.get("action") in ("preview_then_adopt", "preview_only"):
            card["entry"] = v6_recipes.INSTANTIATE
        elif ea.get("action") == "suggest_to_lead":
            card["entry"] = "suggest_to_lead_for_gx_instantiate_recipe"
        elif ea.get("reason") != "tool_binding_unknown":
            card["entry"] = "read_only"
        if show_mat:
            _attach_material_fit_fields(card, mfit, include_state=True)
    elif kind == "module":
        ea = catalog_index._project_entry_action(
            {**r, "kind": "module"},
            scope,
            available_tools=bound_tools,
            modern=current,
            scope_info=scope_info,
        )
        card = {
            **({"kind": "module"} if unified else {}),
            "ref": ref,
            "cost": r.get("cost_class") or "medium",
            **({"py": True} if r.get("can_python_transform") else {}),
            **({"methods": int(r["effective_method_count"])} if isinstance(r.get("effective_method_count"), int) and r["effective_method_count"] > 0 else {}),
            **({"ro": True} if r.get("readonly") else {}),
            **({"purpose": str(r.get("purpose") or "")[:48]} if r.get("purpose") else {}),
        }
        if ea.get("callable") is True and ea.get("action") == "open_module":
            card["entry"] = "gx_open_module"
        elif ea.get("reason") != "tool_binding_unknown":
            card["entry"] = "read_only"
        if show_mat:
            _attach_material_fit_fields(card, mfit, include_state=True)
    else:
        card = {
            **({"kind": kind} if unified else {}),
            "ref": ref,
        }
        if bound_tools is not None:
            card["entry"] = "gx_query_catalog" if "gx_query_catalog" in bound_tools else "read_only"
        if show_mat:
            _attach_material_fit_fields(card, mfit, include_state=True)

    if item_rec.get("tie_broken_lexically") is True:
        card["tie_broken_lexically"] = True
    return card


def _compact_candidate_recipes_in_budget(
    cards: list[dict[str, Any]],
    recipe_items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Replace auto-candidate titles with compact hints strictly within each surviving card's fitted byte budget."""
    out: list[dict[str, Any]] = []
    for idx, card in enumerate(cards):
        it = recipe_items[idx] if idx < len(recipe_items) else None
        r = (it.get("row") or {}) if isinstance(it, dict) else {}
        if not (isinstance(card, dict) and r.get("candidate_only") and "title" in card and str(r.get("reference") or "") == str(card.get("ref") or "")):
            out.append(card)
            continue
        budget = _byte_size(card)
        compact = {k: v for k, v in card.items() if k != "title"}
        compact["candidate_only"] = True
        if _byte_size(compact) > budget:
            out.append(card)
            continue
        mfit = it.get("material_fit") if isinstance(it, dict) else None
        steps_caps = r.get("steps_summary") if isinstance(r.get("steps_summary"), list) else None
        short_label = (
            " -> ".join(str(s) for s in steps_caps[:2])[:40]
            if steps_caps
            else (str(r.get("title") or "")[:36] or None)
        )
        for key, val in (
            ("summary", short_label),
            ("variants", int(r["variant_count"]) if isinstance(r.get("variant_count"), int) and r["variant_count"] > 1 else None),
            ("mat", mfit.get("state") if isinstance(mfit, dict) else None),
            ("slots", len(r["inputs"]) if isinstance(r.get("inputs"), dict) else None),
        ):
            if val is not None:
                trial = {**compact, key: val}
                if _byte_size(trial) <= budget:
                    compact = trial
        out.append(compact)
    return out


def pack_discovery_summary(
    *,
    scope: str,
    status_counts: dict[str, int],
    entries: dict[str, str],
    changed_items: list[dict[str, Any]],
    ranked_unified: list[dict[str, Any]] | None = None,
    ranked_methods: list[dict[str, Any]] | None = None,
    ranked_disambiguation: list[dict[str, Any]] | None = None,
    ranked_skills: list[dict[str, Any]] | None = None,
    ranked_recipes: list[dict[str, Any]] | None = None,
    bound_tools: frozenset[str] | None = None,
    can_instantiate_recipe: bool = False,
    current: bool = True,
    scope_info: dict[str, Any] | None = None,
    dep_state_by_key: dict[tuple[str, str, str], str] | None = None,
    layout_mode: str = DEFAULT_LAYOUT_MODE,
    ranking_mode: str = DEFAULT_RANKING_MODE,
    max_bytes: int = MAX_SUMMARY_BYTES,
) -> dict[str, Any]:
    """Pure packing of already-scored candidates into <= `max_bytes` canonical_json UTF-8 bytes."""
    dep_map = dep_state_by_key or {}
    card_kw = dict(
        scope=scope,
        bound_tools=bound_tools,
        can_instantiate_recipe=can_instantiate_recipe,
        current=current,
        scope_info=scope_info,
        dep_state_by_key=dep_map,
        layout_mode=layout_mode,
        ranking_mode=ranking_mode,
    )

    if layout_mode == "a3":
        all_scored = list(ranked_unified or ())
        # Prevent any single kind (e.g. zero-input research modules on opening turn) from
        # crowding out scored computational methods in the top visible slots.
        top_mod = [it for it in all_scored if it["row"].get("kind") == "module"]
        top_non_mod = [it for it in all_scored if it["row"].get("kind") != "module"]
        if len(top_mod) > 2 and top_non_mod and all(it["row"].get("kind") == "module" for it in all_scored[:4]):
            balanced: list[dict[str, Any]] = []
            seen_ids: set[int] = set()
            for it in (*top_mod[:2], *top_non_mod[:4], *all_scored):
                if id(it) not in seen_ids:
                    seen_ids.add(id(it))
                    balanced.append(it)
            all_scored = balanced
        # Cap initial working slice generously to 16 so fit_summary_to_budget records exact omitted_count.
        pre_omitted = max(0, len(all_scored) - 16)
        cards = [_build_compact_card(it, **card_kw) for it in all_scored[:16]]
        container: dict[str, Any] = {"cards": cards}
        if pre_omitted > 0:
            container["truncated"] = True
            container["omitted_count"] = pre_omitted
        summary: dict[str, Any] = {
            "scope": scope,
            "counts": status_counts,
            "discovery": container,
            **({"changed_items": changed_items} if changed_items else {}),
            "entries": entries,
            "folding_non_blocking": True,
        }
        return fit_summary_to_budget(summary, max_bytes)

    # Legacy sectioned layout
    methods_all = list(ranked_methods or ())
    disambig_all = list(ranked_disambiguation or ())
    skills_all = list(ranked_skills or ())
    # Collapse redundant single-step prior-workflow-candidate recipes sharing the same step capability
    # so they do not consume 3 slots inside the shared 1,536 B discovery budget.
    recipes_all: list[dict[str, Any]] = []
    seen_single_step_caps: set[str] = set()
    for it in (ranked_recipes or ()):
        rrow = it.get("row") if isinstance(it, dict) else None
        caps = tuple(rrow.get("step_capabilities") or ()) if isinstance(rrow, dict) else ()
        is_cand = isinstance(rrow, dict) and str(rrow.get("reference") or "").startswith("prior-workflow-candidate-")
        if is_cand and len(caps) == 1:
            if caps[0] in seen_single_step_caps:
                continue
            seen_single_step_caps.add(caps[0])
        recipes_all.append(it)
    summary = {
        "scope": scope,
        "counts": status_counts,
        "top_ready_methods": [_build_compact_card(it, **card_kw) for it in methods_all[:6]],
        **({"needs_exact_provider": [_build_compact_card(it, **card_kw) for it in disambig_all[:2]]} if disambig_all else {}),
        "top_skills": [_build_compact_card(it, **card_kw) for it in skills_all[:3]],
        "compatible_recipes": [_build_compact_card(it, **card_kw) for it in recipes_all[:3]],
        **({"changed_items": changed_items} if changed_items else {}),
        "entries": entries,
        "folding_non_blocking": True,
    }
    fitted = fit_summary_to_budget(summary, max_bytes)
    if ranking_mode != "a2" and isinstance(fitted.get("compatible_recipes"), list):
        fitted["compatible_recipes"] = _compact_candidate_recipes_in_budget(
            fitted["compatible_recipes"], recipes_all[:3],
        )
    return fitted


# ---------------------------------------------------------------------------
# Entry point: candidate collection/recovery -> pure signal/score/pack pipeline
# ---------------------------------------------------------------------------

def build_summary(
    conn: sqlite3.Connection,
    run_id: str,
    brief: dict[str, Any],
    inputs: dict[str, Any],
    *,
    scope: str = "run",
    previous_brief: dict[str, Any] | None = None,
    available_tools: Any = None,
    raw_hypotheses: dict[str, Any] | None = None,
    decision_delta: dict[str, Any] | None = None,
    open_gaps: Any = None,
    ranking_mode: str | None = None,
    layout_mode: str | None = None,
    recipe_limit: int | None = None,
    stats_out: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a bounded (~1.5 KB) scoped capability summary without rescanning disk.

    Separates candidate collection/recovery from pure signal-extraction, scoring, and packing.
    """
    eff_ranking = ranking_mode or inputs.get("discovery_ranking_mode") or "legacy"
    eff_layout = layout_mode or inputs.get("discovery_layout_mode") or "legacy"

    sql_counter = [0]
    read_bytes_counter = [0]
    validator_counter = [0]
    tracing_enabled = stats_out is not None
    _orig_art_read = None
    _orig_path_rb = None
    _orig_path_rt = None
    _orig_invoke = None
    _orig_val_staged = None
    _in_art_read = [0]
    t_collect_start = time.perf_counter()
    try:
        if tracing_enabled:
            from ..artifacts import ArtifactService as _ArtSvc
            from . import v6_method_context as _vmc

            def _trace_cb(_sql: str) -> None:
                sql_counter[0] += 1
            conn.set_trace_callback(_trace_cb)

            _orig_art_read = _ArtSvc.read_bytes
            _orig_path_rb = Path.read_bytes
            _orig_path_rt = Path.read_text
            _orig_invoke = _vmc.invoke
            _orig_val_staged = capability_contract.validate_staged_entries

            def _wrap_art_read(self_svc, artifact_ref, *a, **kw):
                _in_art_read[0] += 1
                try:
                    data = _orig_art_read(self_svc, artifact_ref, *a, **kw)
                finally:
                    _in_art_read[0] -= 1
                read_bytes_counter[0] += len(data)
                return data

            def _wrap_path_rb(self_p, *a, **kw):
                data = _orig_path_rb(self_p, *a, **kw)
                if _in_art_read[0] == 0:
                    read_bytes_counter[0] += len(data)
                return data

            def _wrap_path_rt(self_p, *a, **kw):
                txt = _orig_path_rt(self_p, *a, **kw)
                if _in_art_read[0] == 0:
                    read_bytes_counter[0] += len(txt.encode("utf-8"))
                return txt

            def _wrap_invoke(*a, **kw):
                validator_counter[0] += 1
                return _orig_invoke(*a, **kw)

            def _wrap_val_staged(*a, **kw):
                validator_counter[0] += 1
                return _orig_val_staged(*a, **kw)

            _ArtSvc.read_bytes = _wrap_art_read  # type: ignore[assignment]
            Path.read_bytes = _wrap_path_rb  # type: ignore[assignment]
            Path.read_text = _wrap_path_rt  # type: ignore[assignment]
            _vmc.invoke = _wrap_invoke  # type: ignore[assignment]
            capability_contract.validate_staged_entries = _wrap_val_staged  # type: ignore[assignment]
            t_collect_start = time.perf_counter()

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

        # Exact pin resolution for modules without gx_query_catalog grant (zero last-write-wins).
        if is_module and "gx_query_catalog" not in (brief.get("allowed_tools") or ()):
            method_rows = _resolve_no_catalog_module_methods(conn, run_id, scope, brief, active, inputs=inputs)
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
        # Surface needs_exact_provider as visible disambiguation actions without inflating executable authorized count.
        disambiguation_rows = [
            r for r in method_rows
            if r.get("status") == "needs_exact_provider"
            and (
                scope_info is None
                or (
                    r["reference"] not in scope_info["disabled"]
                    and not scope_info["is_banned"](r["reference"])
                )
            )
        ]

        ready_rows = []
        unprobed_rows = []
        dep_state_by_key: dict[tuple[str, str, str], str] = {}
        for r in authorized_rows:
            if r.get("installation_status") == "installed":
                is_ready = catalog_facts._ready(conn, r.get("_dependencies"), envs)
                rkey = (
                    str(r["reference"]),
                    str(r.get("provider") or ""),
                    str(r.get("digest") or r.get("portable_sha256") or ""),
                )
                if is_ready is True:
                    ready_rows.append(r)
                    dep_state_by_key[rkey] = "ready"
                elif is_ready is None:
                    unprobed_rows.append(r)
                    dep_state_by_key[rkey] = "unprobed_auto"

        # Skills / Playbooks (knowledge_only — strictly separate from compute methods)
        skill_rows: list[dict[str, Any]] = []
        if inputs.get("harness_policy") == harness_policy.VERSION:
            skill_rows.extend(dict(s, kind="skill") for s in snap.skills)
        skill_rows.extend(
            dict(r, kind="skill")
            for r in catalog_resources.rows_for_kind(
                conn, run_id, brief, "skill", (), (), current_reading=True, include_references=False
            )
        )

        # Granted research modules via shared v62_catalog.catalog_module_row (zero extra SQL, zero plugin imports)
        module_rows: list[dict[str, Any]] = []
        if not is_module:
            mod_autonomous = harness_policy.enabled(inputs)
            mod_current = inputs.get("harness_policy") == harness_policy.VERSION
            mod_choices = scope_info.get("selectable") if isinstance(scope_info, dict) else {}
            mod_banned = scope_info.get("is_banned") if isinstance(scope_info, dict) else None
            for mod in v62_catalog.module_choices(inputs.get("research_catalog") or {}):
                module_rows.append(
                    v62_catalog.catalog_module_row(
                        mod,
                        method_rows=active,
                        active_choices=mod_choices,
                        is_banned=mod_banned,
                        installed_methods=snap.methods,
                        autonomous=mod_autonomous,
                        harness_current=mod_current,
                    )
                )

        # Reference-only assets (Run Lead or public_methods survey)
        ref_only_count = 0
        if not is_module or brief.get("catalog_access") == "public_methods":
            occupied = {("method", r["reference"]) for r in method_rows} | {("skill", s["reference"]) for s in skill_rows}
            refs, _ = catalog_resources.reference_rows("all" if not is_module else "method", occupied)
            ref_only_count = len(refs)

        # Compatible workspace Recipes: recipe_limit=None by default (never pre-truncate 9th/11th by rowid/time!)
        sql_before_recipes = sql_counter[0]
        t_rec_start = time.perf_counter()
        recipe_defs: dict[tuple[str, str], dict[str, Any]] = {}
        raw_recipe_rows = catalog_resources.rows_for_kind(
            conn, run_id, brief, "recipe", active, (), current_reading=True, include_references=False,
            scope_info=scope_info, recipe_limit=recipe_limit, recipe_definitions_out=recipe_defs,
        )
        t_rec_ms = (time.perf_counter() - t_rec_start) * 1000.0
        sql_recipes = sql_counter[0] - sql_before_recipes

        # Annotate step-level authorized_lookup / conditional_required slots from in-memory installed cards
        # without mutating public recipe cards or running extra SQL.
        installed_specs_by_cap = {
            m["capability_version"]: m.get("input_slot_specs") or ()
            for m in snap.methods
        }
        recipe_rows: list[dict[str, Any]] = []
        recovered_subgraphs = 0
        recipe_output_bytes = 0
        for rec in raw_recipe_rows:
            r_copy = dict(rec, kind="recipe")
            if r_copy.get("candidate_only"):
                recovered_subgraphs += 1
            if tracing_enabled:
                recipe_output_bytes += _byte_size(rec)
            auth_lookup_roles: list[str] = []
            rec_ext_inputs = set(r_copy.get("inputs").keys()) if isinstance(r_copy.get("inputs"), dict) else set()
            for step_cap in (r_copy.get("methods") or {}).values():
                for sp in installed_specs_by_cap.get(step_cap, ()):
                    if isinstance(sp, dict) and _slot_needs_binding_reason(sp) is not None:
                        rname = sp.get("role")
                        if isinstance(rname, str) and rname and rname not in rec_ext_inputs and rname not in auth_lookup_roles:
                            auth_lookup_roles.append(rname)
            if auth_lookup_roles:
                r_copy["_step_authorized_lookup_roles"] = auth_lookup_roles
            recipe_rows.append(r_copy)

        compatible_recipes = [
            r for r in recipe_rows if r.get("status") in ("available", "shareable_suggest_lead")
        ]
        if recipe_defs and any(r.get("candidate_only") for r in compatible_recipes):
            from . import recipe_views as _rv_sum
            vis_keys_sum = _rv_sum.visible_recipe_keys(compatible_recipes, recipe_defs)
            compatible_recipes = _rv_sum.group_auto_candidate_recipe_rows(
                compatible_recipes,
                recipe_defs,
                base_rows=method_rows,
                visible_keys=vis_keys_sum,
            )

        # Collect bounded event transitions for changed_items (DB read happens in Phase A, before pure Phase B)
        final_states: dict[str, str] = {}
        disabled_pi: set[str] = set()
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

        routing_families = catalog_index._routing_families()
        current = inputs.get("harness_policy") == harness_policy.VERSION
        from . import v6_recipes
        can_instantiate_recipe = bool(not is_module and bound_tools is not None and v6_recipes.INSTANTIATE in bound_tools)

        t_collect_ms = (time.perf_counter() - t_collect_start) * 1000.0
        sql_collect_total = sql_counter[0]
        read_bytes_collect = read_bytes_counter[0]
        validators_collect = validator_counter[0]

        # ------------------------------------------------------------------
        # PHASE B: STRICTLY PURE PIPELINE (zero SQL, zero file reads, zero validators)
        # ------------------------------------------------------------------
        sql_before_pure = sql_counter[0]
        read_bytes_before_pure = read_bytes_counter[0]
        validators_before_pure = validator_counter[0]
        t_pure_start = time.perf_counter()

        visible_materials = normalize_visible_materials(brief)
        signals = extract_discovery_signals(
            brief,
            raw_hypotheses=raw_hypotheses,
            decision_delta=decision_delta,
            open_gaps=open_gaps,
            visible_materials=visible_materials,
        )

        ready_pool = ready_rows + unprobed_rows
        if eff_layout == "a3":
            unified_pool = [*ready_pool, *disambiguation_rows, *compatible_recipes, *module_rows, *skill_rows]
            ranked_unified = rank_discovery_candidates(
                unified_pool,
                signals,
                visible_materials,
                ranking_mode=eff_ranking,
                routing_families=routing_families,
                current=current,
                dep_state_by_key=dep_state_by_key,
            )
            ranked_ready = [it for it in ranked_unified if it["row"].get("kind") == "method" and it["row"].get("status") != "needs_exact_provider"]
            ranked_disambig = [it for it in ranked_unified if it["row"].get("status") == "needs_exact_provider"]
            ranked_skills = [it for it in ranked_unified if it["row"].get("kind") == "skill"]
            ranked_recipes = [it for it in ranked_unified if it["row"].get("kind") == "recipe"]
        else:
            ranked_unified = None
            ranked_ready = rank_discovery_candidates(
                ready_pool,
                signals,
                visible_materials,
                ranking_mode=eff_ranking,
                routing_families=routing_families,
                current=current,
                dep_state_by_key=dep_state_by_key,
            )
            ranked_disambig = rank_discovery_candidates(
                disambiguation_rows,
                signals,
                visible_materials,
                ranking_mode=eff_ranking,
                routing_families=routing_families,
                current=current,
                dep_state_by_key=dep_state_by_key,
            ) if disambiguation_rows else []
            ranked_skills = rank_discovery_candidates(
                skill_rows,
                signals,
                visible_materials,
                ranking_mode=eff_ranking,
                routing_families=routing_families,
                current=current,
                dep_state_by_key=dep_state_by_key,
            )
            ranked_recipes = rank_discovery_candidates(
                compatible_recipes,
                signals,
                visible_materials,
                ranking_mode=eff_ranking,
                routing_families=routing_families,
                current=current,
                dep_state_by_key=dep_state_by_key,
            )

        changed_items: list[dict[str, Any]] = []
        if not is_module and previous_brief is not None:
            for cap, st in list(final_states.items())[-4:]:
                changed_items.append({"ref": cap, "state": st})
            for cap in sorted(disabled_pi)[:3]:
                if cap not in final_states:
                    changed_items.append({"ref": cap, "state": "pi_disabled"})
            prev_ready = _previous_ready_map(previous_brief)
            if prev_ready and not is_historical:
                for it in ranked_ready[:4]:
                    ref = it["row"]["reference"]
                    if ref not in prev_ready and ref not in final_states and ref not in disabled_pi:
                        changed_items.append({"ref": ref, "state": "relevant_ready"})
            seen_ch: set[str] = set()
            deduped = []
            for item in changed_items:
                if item["ref"] not in seen_ch:
                    seen_ch.add(item["ref"])
                    deduped.append(item)
            changed_items = deduped[:4]

        ready_actions = [
            catalog_index._project_entry_action(
                {**r, "kind": "method", "execution_granted": bool(r.get("execution_granted", r.get("status") == "available"))},
                scope,
                available_tools=bound_tools,
                modern=current,
                scope_info=scope_info,
            )
            for r in ready_pool
        ]
        method_action_names = {ea.get("action") for ea in ready_actions}

        discoverable_total = len(method_rows) + len(skill_rows) + len(recipe_rows) + ref_only_count
        status_counts: dict[str, int] = {
            "installed": len(installed_methods) if not is_module else len([r for r in method_rows if r.get("installation_status") == "installed"]),
            "discoverable": discoverable_total,
            "authorized": len(authorized_rows),
            "dependency_ready": len(ready_rows),
            "unprobed_authorized": len(unprobed_rows),
            **({"needs_exact_provider": len(disambiguation_rows)} if disambiguation_rows else {}),
            "knowledge_skills": len(skill_rows),
            "reference_only": ref_only_count,
            "compatible_recipes": sum(int(r.get("variant_count") or 1) for r in compatible_recipes),
            **({"modules": len(module_rows)} if (eff_layout == "a3" and module_rows) else {}),
        }

        if bound_tools is None:
            entries: dict[str, str] = {}
        else:
            can_run_step = "gx_run_step" in bound_tools
            can_decide = "gx_decide_revision" in bound_tools
            can_select = "gx_select_capability" in bound_tools
            if can_run_step and ("execute" in method_action_names or "select_then_execute" in method_action_names or authorized_rows):
                compute_entry = (
                    "gx_run_step (direct non-terminating plugin execution; inputs={role: path_or_ref}; unprobed auto-probe)"
                    + (" or add_node" if can_decide else "")
                )
            elif can_decide:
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
            if eff_layout == "a3" and module_rows:
                entries["modules"] = (
                    "gx_open_module" if "gx_open_module" in bound_tools else "read_only (gx_open_module not bound)"
                )

        summary = pack_discovery_summary(
            scope=scope,
            status_counts=status_counts,
            entries=entries,
            changed_items=changed_items,
            ranked_unified=ranked_unified,
            ranked_methods=ranked_ready,
            ranked_disambiguation=ranked_disambig,
            ranked_skills=ranked_skills,
            ranked_recipes=ranked_recipes,
            bound_tools=bound_tools,
            can_instantiate_recipe=can_instantiate_recipe,
            current=current,
            scope_info=scope_info,
            dep_state_by_key=dep_state_by_key,
            layout_mode=eff_layout,
            ranking_mode=eff_ranking,
            max_bytes=MAX_SUMMARY_BYTES,
        )

        t_pure_ms = (time.perf_counter() - t_pure_start) * 1000.0
        sql_pure = sql_counter[0] - sql_before_pure
        read_bytes_pure = read_bytes_counter[0] - read_bytes_before_pure
        validators_pure = validator_counter[0] - validators_before_pure

        if stats_out is not None:
            stats_out["candidate_recovery"] = {
                "sql_queries": sql_collect_total,
                "recipe_sql_queries": sql_recipes,
                "read_bytes": read_bytes_collect,
                "recipe_output_bytes": recipe_output_bytes,
                "validator_calls": validators_collect,
                "recovered_subgraphs": recovered_subgraphs,
                "elapsed_ms": round(t_collect_ms, 3),
                "recipe_elapsed_ms": round(t_rec_ms, 3),
            }
            stats_out["pure_pipeline"] = {
                "sql_queries": sql_pure,
                "read_bytes": read_bytes_pure,
                "validator_calls": validators_pure,
                "elapsed_ms": round(t_pure_ms, 3),
            }
            stats_out["ranking_mode"] = eff_ranking
            stats_out["layout_mode"] = eff_layout
            stats_out["summary_bytes"] = _byte_size(summary)

        return summary
    finally:
        if tracing_enabled:
            conn.set_trace_callback(None)
            if _orig_art_read is not None:
                from ..artifacts import ArtifactService as _ArtSvc
                from . import v6_method_context as _vmc
                _ArtSvc.read_bytes = _orig_art_read  # type: ignore[assignment]
                Path.read_bytes = _orig_path_rb  # type: ignore[assignment]
                Path.read_text = _orig_path_rt  # type: ignore[assignment]
                _vmc.invoke = _orig_invoke  # type: ignore[assignment]
                capability_contract.validate_staged_entries = _orig_val_staged  # type: ignore[assignment]
