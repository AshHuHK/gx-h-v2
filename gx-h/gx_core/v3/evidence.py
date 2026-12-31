"""Transparent Hypothesis Board, R15 Provenance Retraction, and Zero-Regex Milestone Publication for GX v3.

Design principles (benchmarked against Codex Native App + Chaperone + OpenDDE):
  - ZERO prose regex policing: the system auto-renders an honest evidence & caveats appendix
    instead of rejecting reports for missing magic keywords.
  - ZERO blocking of autonomous brain-authored analyses: unverified reproducible analyses
    (`NOT_REQUIRED` / local tools) are honestly labeled `EXPLORATORY_REPRODUCIBLE` and allowed
    to advance research and publish freely; `INDEPENDENTLY_VERIFIED` requires a real verifier
    receipt whose `consumption_eligibility` covers the cited output.
  - Per-hypothesis counterevidence: a discriminating observation supporting A and refuting B
    cleanly supports A while transparently reporting B's refutation!
  - Cross-run R15 freshness: default publish idempotency key includes all related runs' watermarks.
"""
from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from ..errors import IdempotencyConflict, SchemaInvalid
from ..v2.artifacts import ArtifactStore
from ..v2.store import Store, canonical_sha256, strict_json_dumps, strict_json_loads

VALID_VERDICTS = frozenset({"SUPPORTED", "REFUTED", "INCONCLUSIVE", "NEGATIVE", "EXPLORATORY"})
_OBS_RESERVED_KEYS = frozenset({"retraction_status", "retracted_sources", "scientific_status", "verification_tier"})


def normalize_relation(raw: Any) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip().lower()
    if s in ("support", "supports", "supporting"):
        return "supports"
    if s in ("refute", "refutes", "refuting", "contradict", "contradicts"):
        return "refutes"
    if s in ("context", "background", "neutral", "info"):
        return "context"
    if s in ("unclassified", "none", "clear"):
        return "unclassified"
    return None


def decode_retraction_graph(
    board: Mapping[str, Any],
) -> tuple[
    set[tuple[str, str]],
    set[tuple[str, str]],
    dict[tuple[str, str], list[dict[str, Any]]],
    dict[tuple[str, str, str], list[dict[str, Any]]],
]:
    return (
        {tuple(s.split("::", 1)) for s in board.get("retracted_sources") or ()},
        {tuple(s.split("::", 1)) for s in board.get("retracted_refs") or ()},
        {tuple(k.split("::", 1)): v for k, v in (board.get("derived_parents") or {}).items()},
        {tuple(k.split("::", 2)): v for k, v in (board.get("derived_row_parents") or {}).items()},
    )


def has_concurrent_retraction(store: Store, run_heads: Mapping[str, int]) -> bool:
    for rr_k, old_head in run_heads.items():
        if rr_k.startswith("ext:"):
            continue
        row_h = store.conn.execute(
            "SELECT MAX(event_id) AS mx FROM events WHERE run_id=? AND kind='source.retracted'",
            (rr_k,),
        ).fetchone()
        if row_h and row_h["mx"] is not None and int(row_h["mx"]) > int(old_head):
            return True
    return False


def has_concurrent_evidence_change(store: Store, run_heads: Mapping[str, int]) -> bool:
    for rr_k, old_head in run_heads.items():
        if rr_k.startswith("ext:"):
            continue
        row_h = store.conn.execute(
            "SELECT MAX(event_id) AS mx FROM events WHERE run_id=? "
            "AND kind IN ('source.retracted', 'observation.recorded', 'hypothesis.noted', 'filter.applied')",
            (rr_k,),
        ).fetchone()
        if row_h and row_h["mx"] is not None and int(row_h["mx"]) > int(old_head):
            return True
    return False

# Case-sensitive biological/physical units (`nM` = nanomolar != `nm` = nanometer; `mWh` != `MWh`!)
_UNIT_FACTORS_EXACT: dict[str, tuple[str, float]] = {
    "mWh": ("energy_kwh", 1e-6),
    "Wh": ("energy_kwh", 1e-3),
    "kWh": ("energy_kwh", 1.0),
    "MWh": ("energy_kwh", 1e3),
    "J": ("energy_kwh", 1.0 / 3_600_000.0),
    "kJ": ("energy_kwh", 1.0 / 3_600.0),
    "fM": ("conc_nm", 1e-6),
    "pM": ("conc_nm", 1e-3),
    "nM": ("conc_nm", 1.0),
    "uM": ("conc_nm", 1e3),
    "µM": ("conc_nm", 1e3),  # U+00B5 micro sign
    "μM": ("conc_nm", 1e3),  # U+03BC Greek small letter mu
    "mM": ("conc_nm", 1e6),
    "M": ("conc_nm", 1e9),
    "A": ("length_a", 1.0),
    "Å": ("length_a", 1.0),
    "angstrom": ("length_a", 1.0),
    "nm": ("length_a", 10.0),
    "um": ("length_a", 1e4),
    "µm": ("length_a", 1e4),
    "μm": ("length_a", 1e4),
    "mm": ("length_a", 1e7),
    "s": ("time_s", 1.0),
    "ms": ("time_s", 1e-3),
    "min": ("time_s", 60.0),
    "h": ("time_s", 3600.0),
    "kcal/mol": ("energy_kcal", 1.0),
    "kJ/mol": ("energy_kcal", 1.0 / 4.184),
}

_UNIT_FACTORS_CI: dict[str, tuple[str, float]] = {
    "kwh": ("energy_kwh", 1.0),
    "wh": ("energy_kwh", 1e-3),
    "kj": ("energy_kwh", 1.0 / 3_600.0),
    "j": ("energy_kwh", 1.0 / 3_600_000.0),
    "angstrom": ("length_a", 1.0),
    "angstroms": ("length_a", 1.0),
    "kcal/mol": ("energy_kcal", 1.0),
    "kj/mol": ("energy_kcal", 1.0 / 4.184),
    "sec": ("time_s", 1.0),
    "seconds": ("time_s", 1.0),
    "minutes": ("time_s", 60.0),
    "hours": ("time_s", 3600.0),
}


def _lookup_unit(unit: str | None) -> tuple[str, float] | None:
    if not unit:
        return None
    u = unit.strip()
    if u in _UNIT_FACTORS_EXACT:
        return _UNIT_FACTORS_EXACT[u]
    # Do NOT case-fold ambiguous symbols (`nM` vs `nm`, `mM` vs `mm`, `MWh` vs `mWh`, `M` vs `m`)
    if u in ("m", "nm", "nM", "mM", "mm", "M", "MWh", "mWh", "pM", "pm", "uM", "um", "fM", "fm"):
        return None
    return _UNIT_FACTORS_CI.get(u.lower())


def convert_unit(value: float, from_unit: str | None, to_unit: str | None) -> tuple[float | None, bool]:
    if not from_unit or not to_unit or from_unit.strip() == to_unit.strip():
        return float(value), True
    f_info = _lookup_unit(from_unit)
    t_info = _lookup_unit(to_unit)
    if f_info is None or t_info is None or f_info[0] != t_info[0]:
        return None, False
    return float(value) * (f_info[1] / t_info[1]), True


_DIRECTION_OPS: dict[str, Any] = {
    "le": lambda v, t: v <= t, "<=": lambda v, t: v <= t, "nonpositive": lambda v, t: v <= t, "non_positive": lambda v, t: v <= t, "non-positive": lambda v, t: v <= t, "at_most": lambda v, t: v <= t,
    "lt": lambda v, t: v < t, "<": lambda v, t: v < t, "negative": lambda v, t: v < t, "less": lambda v, t: v < t, "lower": lambda v, t: v < t, "below": lambda v, t: v < t, "decrease": lambda v, t: v < t,
    "ge": lambda v, t: v >= t, ">=": lambda v, t: v >= t, "nonnegative": lambda v, t: v >= t, "non_negative": lambda v, t: v >= t, "non-negative": lambda v, t: v >= t, "at_least": lambda v, t: v >= t,
    "gt": lambda v, t: v > t, ">": lambda v, t: v > t, "positive": lambda v, t: v > t, "greater": lambda v, t: v > t, "higher": lambda v, t: v > t, "above": lambda v, t: v > t, "increase": lambda v, t: v > t,
    "eq": lambda v, t: v == t, "==": lambda v, t: v == t, "=": lambda v, t: v == t,
    "abs_le": lambda v, t: abs(v) <= t, "abs_lt": lambda v, t: abs(v) < t, "abs_ge": lambda v, t: abs(v) >= t, "abs_gt": lambda v, t: abs(v) > t,
}


def _compare_optional(val: float, direction: Any, threshold: float) -> bool | None:
    """Compare numeric value against threshold; return None for qualitative/free-text directions."""
    fn = _DIRECTION_OPS.get(str(direction or "le").strip().lower())
    return bool(fn(val, threshold)) if fn is not None else None


def _compare(val: float, direction: str, threshold: float) -> bool:
    res = _compare_optional(val, direction, threshold)
    if res is None:
        raise SchemaInvalid(f"unsupported comparison direction: {direction!r}")
    return res


_EXCLUDED_ROW_STATUSES = frozenset({"FAILED", "RETRACTED", "UNASSESSED", "INELIGIBLE", "ERROR", "REJECTED"})


def _is_truthy_flag(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return v != 0 and math.isfinite(float(v))
    if isinstance(v, str):
        return v.strip().lower() in ("true", "1", "yes", "y")
    return False


def _is_falsy_flag(v: Any) -> bool:
    if v is None:
        return False
    if isinstance(v, bool):
        return not v
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return v == 0
    if isinstance(v, str):
        return v.strip().lower() in ("false", "0", "no", "n")
    return False


def run_post_filter(
    rows: Sequence[Mapping[str, Any]],
    *,
    criteria_version: str,
    metric: str,
    threshold: float,
    direction: str = "le",
    id_field: str = "id",
    missing_rule: str = "exclude",
    post_hoc: bool = False,
    prior_criteria_version: str | None = None,
) -> dict[str, Any]:
    """Deterministic 0-GPU OpenDDE-style post_filter keeping full denominator visible and excluding failed/retracted rows."""
    thr = float(threshold)
    if not math.isfinite(thr):
        raise SchemaInvalid(f"post_filter threshold must be finite, got {threshold!r}")
    passed, failed, missing, excluded = [], [], [], []
    for r in rows:
        rid = str(r.get(id_field, ""))
        row_status = str(r.get("status") or "").strip().upper()
        if _is_truthy_flag(r.get("retracted")) or _is_falsy_flag(r.get("eligible")) or row_status in _EXCLUDED_ROW_STATUSES:
            excluded.append(rid)
            continue
        v = r.get(metric)
        if v is None or isinstance(v, bool):
            missing.append(rid)
            if missing_rule == "include":
                passed.append(rid)
            continue
        try:
            fv = float(v)
        except (TypeError, ValueError):
            missing.append(rid)
            continue
        if not math.isfinite(fv):
            missing.append(rid)
            continue
        (passed if _compare(fv, direction, thr) else failed).append(rid)
    return {
        "criteria_version": criteria_version,
        "prior_criteria_version": prior_criteria_version,
        "metric": metric,
        "threshold": thr,
        "direction": direction,
        "id_field": id_field,
        "missing_rule": missing_rule,
        "post_hoc": bool(post_hoc),
        "total_count": len(rows),
        "passed_ids": passed,
        "failed_ids": failed,
        "missing_ids": missing,
        "excluded_ids": excluded,
    }


def validate_post_refold_seeds(search_seeds: Sequence[int], heldout_seeds: Sequence[int]) -> list[int]:
    if not heldout_seeds:
        raise SchemaInvalid("post_refold requires non-empty heldout_seeds")
    s_set = {int(s) for s in search_seeds}
    h_list = [int(s) for s in heldout_seeds]
    overlap = sorted(s_set & set(h_list))
    if overlap:
        raise SchemaInvalid(f"post_refold heldout_seeds must be disjoint from search_seeds; overlap={overlap}")
    return h_list


def resolve_retraction(
    edges: Sequence[Mapping[str, Any]],
    retracted_sources: set[tuple[str, str]],
    retracted_refs: set[tuple[str, str]],
    derived_parents: Mapping[tuple[str, str], list[dict[str, Any]]],
    *,
    derived_row_parents: Mapping[tuple[str, str, str], list[dict[str, Any]]] | None = None,
    lineage_missing: bool = False,
) -> tuple[str, list[str]]:
    """Trace provenance edges by (origin_run, source_id, ref, row_id?) — NEVER by physical SHA!"""
    if lineage_missing:
        return "UNASSESSED", ["lineage_manifest_missing_or_corrupt"]
    if not edges:
        return "VALID", []
    visited: set[tuple[str, str, str, str]] = set()
    queue = [dict(e) for e in edges]
    reasons: list[str] = []
    unverified = False
    while queue:
        e = queue.pop(0)
        if e.get("corrupt") or e.get("missing_manifest"):
            unverified = True
            reasons.append(f"corrupt_edge:{e.get('ref') or e.get('source_id') or 'unknown'}")
            continue
        orun = str(e.get("origin_run") or "")
        sid = str(e.get("source_id") or "")
        ref = str(e.get("ref") or "")
        rid = str(e.get("row_id") or "")
        node = (orun, sid, ref, rid)
        if node in visited:
            continue
        visited.add(node)
        if orun and sid and (orun, sid) in retracted_sources:
            reasons.append(f"{orun}::{sid}")
            continue
        if orun and ref and (orun, ref) in retracted_refs:
            reasons.append(f"{orun}::{ref}")
            continue
        # Row-scoped lineage when row_id is specified; whole-table consumption also traverses row-only ancestry!
        row_edges = derived_row_parents.get((orun, ref, rid)) if (orun and ref and rid and derived_row_parents) else None
        if row_edges:
            queue.extend(row_edges)
        elif orun and ref and derived_parents.get((orun, ref)):
            queue.extend(derived_parents[(orun, ref)])
        elif orun and ref and not rid and derived_row_parents:
            for (r_run, r_ref, _r_id), r_pars in derived_row_parents.items():
                if r_run == orun and r_ref == ref:
                    queue.extend(r_pars)
    if reasons and not unverified:
        return "RETRACTED", sorted(set(reasons))
    if unverified:
        real_r = [r for r in reasons if not r.startswith("corrupt_edge:")]
        return ("RETRACTED", sorted(set(real_r))) if real_r else ("UNASSESSED", sorted(set(reasons)))
    return "VALID", []


def scan_all_events(store: Store, run_id: str, *, after_event_id: int = 0) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    cur = int(after_event_id)
    while True:
        batch = store.scan(run_id, after_event_id=cur, limit=500)
        if not batch:
            break
        out.extend(batch)
        cur = int(batch[-1]["event_id"])
        if len(batch) < 500:
            break
    return out


def fold(
    events: Iterable[Mapping[str, Any]],
    *,
    watermark_event_id: int | None = None,
    primary_run_id: str | None = None,
    watermark_all_runs: bool = False,
) -> dict[str, Any]:
    """Pure deterministic Hypothesis Board + R15 provenance projection."""
    evs = [
        e for e in events
        if watermark_event_id is None
        or int(e["event_id"]) <= 0
        or (not watermark_all_runs and primary_run_id is not None and e.get("run_id") != primary_run_id)
        or int(e["event_id"]) <= watermark_event_id
    ]
    evs.sort(key=lambda e: (int(e.get("ts", 0)), str(e.get("run_id", "")), int(e["event_id"])))

    sources: dict[str, dict[str, Any]] = {}
    retracted_sources: set[tuple[str, str]] = set()
    retracted_refs: set[tuple[str, str]] = set()
    derived_parents: dict[tuple[str, str], list[dict[str, Any]]] = {}
    derived_row_parents: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    issues: dict[str, dict[str, Any]] = {}
    in_flight_jobs: dict[str, dict[str, Any]] = {}
    terminal_jobs: dict[str, dict[str, Any]] = {}
    sealed_milestones: list[dict[str, Any]] = []
    board_notes: list[dict[str, Any]] = []
    last_msg_by_ctx: dict[tuple[str, str, str], dict[str, Any]] = {}
    last_hyp_by_ctx: dict[tuple[str, str, str], dict[str, Any]] = {}

    def _iss(name: str) -> dict[str, Any]:
        k = name or "default"
        if k not in issues:
            issues[k] = {"issue": k, "hypotheses": {}, "routes": {}, "observations": {}, "filters": [], "refolds": [], "adoptions": []}
        return issues[k]

    def _hyp(iss: dict[str, Any], hid: str, eid: int, text: str = "", parent: str | None = None) -> dict[str, Any]:
        if hid not in iss["hypotheses"]:
            iss["hypotheses"][hid] = {
                "id": hid, "parent": parent, "text": text, "predictions": [],
                "supporting_obs": [], "refuting_obs": [], "retracted_supporting_obs": [],
                "status": "OPEN", "reopened_by_retraction": False, "source_event": eid,
            }
        return iss["hypotheses"][hid]

    for ev in evs:
        eid, rid, kind = int(ev["event_id"]), str(ev.get("run_id") or ""), str(ev.get("kind") or "")
        p = ev.get("payload") if isinstance(ev.get("payload"), Mapping) else {}
        if kind == "source.acquired":
            orun, sid, ref = str(p.get("origin_run") or rid), str(p.get("source_id") or f"src:{eid}"), str(p.get("ref") or "")
            sources[f"{orun}::{sid}::{ref}"] = {"origin_run": orun, "source_id": sid, "ref": ref, "status": "ACTIVE"}
        elif kind == "source.derived":
            orun, ref = str(p.get("origin_run") or rid), str(p.get("ref") or "")
            if orun and ref:
                pe_list = [dict(x) for x in (p.get("parent_edges") or ()) if isinstance(x, Mapping)]
                if pe_list:
                    derived_parents.setdefault((orun, ref), []).extend(pe_list)
                for rl in p.get("row_lineage") or ():
                    if isinstance(rl, Mapping) and rl.get("row_id"):
                        rps = [dict(x) for x in (rl.get("parent_edges") or ()) if isinstance(x, Mapping)]
                        if rps:
                            derived_row_parents.setdefault((orun, ref, str(rl["row_id"])), []).extend(rps)
        elif kind == "source.retracted":
            orun, sid, ref = str(p.get("origin_run") or rid), str(p.get("source_id") or ""), str(p.get("ref") or "")
            if orun and ref:
                retracted_refs.add((orun, ref))
                for s in sources.values():
                    if s["origin_run"] == orun and s["ref"] == ref:
                        s["status"] = "RETRACTED"
            elif orun and sid:
                retracted_sources.add((orun, sid))
                for s in sources.values():
                    if s["origin_run"] == orun and s["source_id"] == sid:
                        s["status"] = "RETRACTED"
                        if s.get("ref"):
                            retracted_refs.add((orun, str(s["ref"])))
        elif primary_run_id is not None and rid != primary_run_id:
            # Related runs contribute provenance/retraction lineage ONLY; never merge their hypotheses/observations!
            continue
        elif kind == "message.sent":
            ctx = (rid, str(ev.get("actor") or ""), str(p.get("issue") or "default"))
            last_msg_by_ctx[ctx] = {"event_id": eid, "text": str(p.get("text") or ""), "refs": list(p.get("refs") or ())}
            if str(p.get("to") or "").lower() == "board":
                board_notes.append({
                    "event_id": eid,
                    "from": str(p.get("from") or ev.get("actor") or ""),
                    "issue": str(p.get("issue") or "default"),
                    "text": str(p.get("text") or "")[:400],
                    "refs": list(p.get("refs") or ()),
                })
        elif kind == "hypothesis.noted":
            iss = _iss(str(p.get("issue") or "default"))
            hid = str(p.get("id") or f"hyp:{eid}")
            h = _hyp(iss, hid, eid, text=str(p.get("text") or ""), parent=p.get("parent"))
            if p.get("text") and not h["text"]:
                h["text"] = str(p["text"])
            if isinstance(p.get("prediction"), Mapping):
                h["predictions"].append({**dict(p["prediction"]), "event_id": eid})
            ctx = (rid, str(ev.get("actor") or ""), iss["issue"])
            last_hyp_by_ctx[ctx] = {
                "event_id": eid, "id": hid, "relation": p.get("relation"),
                "text": str(p.get("text") or ""), "refs": list(p.get("refs") or ()),
            }
        elif kind == "observation.recorded":
            iss = _iss(str(p.get("issue") or "default"))
            oid = str(p.get("observation_id") or f"obs:{rid}:{eid}")
            prev_rec = iss["observations"].get(oid)
            rec = dict(prev_rec or {})
            for ek, ev_v in p.items():
                if ek not in _OBS_RESERVED_KEYS:
                    rec[ek] = ev_v
            prev_supports = list(rec.get("supports") or ())
            prev_refutes = list(rec.get("refutes") or ())
            has_new_rel = "relation" in p and p.get("relation") is not None
            new_norm_rel = normalize_relation(p.get("relation")) if has_new_rel else None
            if "supports" in p:
                eff_supports = list(p["supports"] or ())
            elif prev_rec is not None and new_norm_rel in ("context", "unclassified", "refutes"):
                eff_supports = []
            elif prev_rec is not None and "refutes" in p and p["refutes"]:
                ref_set = set(str(x) for x in p["refutes"])
                eff_supports = [x for x in prev_supports if str(x) not in ref_set]
            else:
                eff_supports = prev_supports
            if "refutes" in p:
                eff_refutes = list(p["refutes"] or ())
            elif prev_rec is not None and new_norm_rel in ("context", "unclassified", "supports"):
                eff_refutes = []
            elif prev_rec is not None and "supports" in p and p["supports"]:
                sup_set = set(str(x) for x in p["supports"])
                eff_refutes = [x for x in prev_refutes if str(x) not in sup_set]
            else:
                eff_refutes = prev_refutes
            rec.update({
                "observation_id": oid, "run_id": rid, "event_id": eid, "issue": iss["issue"],
                "hypothesis_ids": list(p["hypothesis_ids"] or ()) if "hypothesis_ids" in p else list(rec.get("hypothesis_ids") or ()),
                "supports": eff_supports,
                "refutes": eff_refutes,
                "relation": p.get("relation", rec.get("relation")),
                "job_id": p.get("job_id", rec.get("job_id")),
                "output_name": p.get("output_name", rec.get("output_name")),
                "output_ref": p.get("output_ref", rec.get("output_ref")),
                "verdict": p.get("verdict", rec.get("verdict")),
                "metric": p.get("metric", rec.get("metric")),
                "value": p.get("value", rec.get("value")),
                "unit": p.get("unit", rec.get("unit")),
                "row_id": p.get("row_id", rec.get("row_id")),
                "source_edges": [dict(e) for e in (p.get("source_edges") if "source_edges" in p else rec.get("source_edges") or ())],
                "lineage_missing": bool(p.get("lineage_missing", rec.get("lineage_missing", False))),
            })
            norm_rel = normalize_relation(rec.get("relation"))
            # Backward-compatible structural pairing for pre-v3.2 atomic gx_send(relation="refutes"|"context", hypothesis_id=..., refs=[...], observation=...)
            # NEVER manufactures positive endorsement (`supports`) from adjacent events, and NEVER overrides explicit fields!
            paired_hid: str | None = None
            if (
                prev_rec is None
                and "relation" not in p
                and "supports" not in p
                and "refutes" not in p
                and "hypothesis_ids" not in p
                and not rec["supports"]
                and not rec["refutes"]
                and norm_rel is None
            ):
                ctx = (rid, str(ev.get("actor") or ""), iss["issue"])
                ph = last_hyp_by_ctx.get(ctx)
                pm = last_msg_by_ctx.get(ctx)
                if (
                    ph is not None
                    and pm is not None
                    and ph["event_id"] == eid - 1
                    and pm["event_id"] == eid - 2
                    and not str(ph["id"]).startswith("hyp:")
                    and pm["text"] == ph["text"]
                    and pm["refs"] == ph["refs"]
                    and bool(ph["refs"])
                ):
                    ph_rel = normalize_relation(ph.get("relation"))
                    obs_refs = {str(e.get("ref") or "") for e in rec["source_edges"] if e.get("ref")}
                    if ph_rel in ("refutes", "context") and set(ph["refs"]) == obs_refs:
                        rec["relation"] = ph_rel
                        norm_rel = ph_rel
                        paired_hid = str(ph["id"])
                        if paired_hid not in rec["hypothesis_ids"]:
                            rec["hypothesis_ids"].append(paired_hid)
            if norm_rel == "supports" and not rec["supports"] and not rec["refutes"] and rec["hypothesis_ids"]:
                rec["supports"] = [paired_hid] if paired_hid else list(rec["hypothesis_ids"])
            elif norm_rel == "refutes" and not rec["refutes"] and not rec["supports"] and rec["hypothesis_ids"]:
                rec["refutes"] = [paired_hid] if paired_hid else list(rec["hypothesis_ids"])
            iss["observations"][oid] = rec
        elif kind == "filter.applied":
            _iss(str(p.get("issue") or "default"))["filters"].append({"event_id": eid, **dict(p)})
        elif kind == "refold.scheduled":
            _iss(str(p.get("issue") or "default"))["refolds"].append({"event_id": eid, **dict(p)})
        elif kind == "finding.adopted":
            _iss(str(p.get("issue") or "default"))["adoptions"].append({"event_id": eid, **dict(p)})
        elif kind in ("job.admitted", "job.submitted"):
            jid = str(p.get("job_id") or "")
            if jid:
                in_flight_jobs[jid] = {"job_id": jid, "run_id": rid, "event_id": eid, "status": "CREATED", **dict(p)}
        elif kind == "job.launched":
            jid = str(p.get("job_id") or "")
            if jid in in_flight_jobs:
                in_flight_jobs[jid]["status"] = "RUNNING"
        elif kind == "job.terminal":
            jid = str(p.get("job_id") or "")
            if jid:
                in_flight_jobs.pop(jid, None)
                terminal_jobs[jid] = {"job_id": jid, "run_id": rid, "event_id": eid, **dict(p)}
        elif kind == "milestone.sealed":
            sealed_milestones.append({"event_id": eid, "run_id": rid, **dict(p)})

    # Resolve ALL source-ID and ref retractions independently of cross-run timestamp ordering!
    for s in sources.values():
        if (s["origin_run"], s["source_id"]) in retracted_sources or (s["origin_run"], s["ref"]) in retracted_refs:
            s["status"] = "RETRACTED"
            if s.get("ref"):
                retracted_refs.add((s["origin_run"], str(s["ref"])))
    # If all acquired refs under (orun, sid) were retracted, retract (orun, sid) too
    by_sid: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for s in sources.values():
        by_sid.setdefault((s["origin_run"], s["source_id"]), []).append(s)
    for k, recs in by_sid.items():
        if recs and all(r["status"] == "RETRACTED" for r in recs):
            retracted_sources.add(k)

    # Second pass: per-observation R15 + prediction matching + post-hoc filter shift detection
    for iss in issues.values():
        for oid, obs in iss["observations"].items():
            eff_edges = []
            for e in obs.get("source_edges") or ():
                ed = dict(e)
                if obs.get("row_id") and not ed.get("row_id"):
                    ed["row_id"] = str(obs["row_id"])
                eff_edges.append(ed)
            # Automatically trace `output_ref` and bare `job_id` through derived provenance so Board & Publish always agree!
            if obs.get("output_ref"):
                out_edge = {"origin_run": str(obs.get("output_origin_run") or obs["run_id"]), "ref": str(obs["output_ref"])}
                if obs.get("row_id"):
                    out_edge["row_id"] = str(obs["row_id"])
                if out_edge not in eff_edges:
                    eff_edges.append(out_edge)
            elif obs.get("job_id"):
                j_base = {"origin_run": obs["run_id"], "ref": f"job:{obs['job_id']}"}
                if obs.get("output_name"):
                    j_named = {"origin_run": obs["run_id"], "ref": f"job:{obs['job_id']}:{obs['output_name']}"}
                    if j_named not in eff_edges:
                        eff_edges.append(j_named)
                    # Also check job-level edge if completion was corrupt/unreadable so named job-only obs stays UNASSESSED!
                    if (obs["run_id"], f"job:{obs['job_id']}:{obs['output_name']}") not in derived_parents and j_base not in eff_edges:
                        eff_edges.append(j_base)
                elif j_base not in eff_edges:
                    eff_edges.append(j_base)
            rstat, rreasons = resolve_retraction(
                eff_edges, retracted_sources, retracted_refs, derived_parents,
                derived_row_parents=derived_row_parents, lineage_missing=bool(obs.get("lineage_missing")),
            )
            obs["retraction_status"] = rstat
            obs["retracted_sources"] = rreasons
            if rstat != "VALID":
                for hid in obs.get("supports") or ():
                    h = _hyp(iss, str(hid), int(obs["event_id"]))
                    if oid not in h["retracted_supporting_obs"]:
                        h["retracted_supporting_obs"].append(oid)
                continue
            for hid in obs.get("supports") or ():
                h = _hyp(iss, str(hid), int(obs["event_id"]))
                if oid not in h["supporting_obs"]:
                    h["supporting_obs"].append(oid)
            for hid in obs.get("refutes") or ():
                h = _hyp(iss, str(hid), int(obs["event_id"]))
                if oid not in h["refuting_obs"]:
                    h["refuting_obs"].append(oid)
            obs_rel = normalize_relation(obs.get("relation"))
            if obs_rel != "context" and obs.get("metric") is not None and isinstance(obs.get("value"), (int, float)) and not isinstance(obs.get("value"), bool):
                pred_hids = list(dict.fromkeys([*(obs.get("hypothesis_ids") or ()), *(obs.get("supports") or ())]))
                for hid in pred_hids:
                    h = _hyp(iss, str(hid), int(obs["event_id"]))
                    for pred in h["predictions"]:
                        if pred.get("metric") != obs["metric"] or pred.get("threshold") is None:
                            continue
                        if int(obs["event_id"]) < int(pred.get("event_id", 0)):
                            continue
                        p_scope, o_scope = pred.get("scope"), obs.get("scope")
                        if p_scope and o_scope and str(p_scope).strip() != str(o_scope).strip():
                            continue
                        try:
                            thr = float(pred["threshold"])
                        except (TypeError, ValueError):
                            continue
                        if not math.isfinite(thr):
                            continue
                        cval, uok = convert_unit(float(obs["value"]), obs.get("unit"), pred.get("unit"))
                        if not uok or cval is None:
                            continue
                        ok = _compare_optional(cval, pred.get("direction"), thr)
                        if ok is None:
                            continue
                        if not ok:
                            if oid not in h["refuting_obs"]:
                                h["refuting_obs"].append(oid)
                            if oid in h["supporting_obs"]:
                                h["supporting_obs"].remove(oid)
                        elif ok and hid in (obs.get("supports") or ()) and oid not in h["supporting_obs"] and oid not in h["refuting_obs"]:
                            h["supporting_obs"].append(oid)
        earliest_flt: dict[str, dict[str, Any]] = {}
        for flt in iss["filters"]:
            m = str(flt.get("metric") or "")
            eff_ph = bool(flt.get("post_hoc"))
            prev = earliest_flt.get(m)
            if prev is not None and (prev.get("threshold"), prev.get("direction")) != (flt.get("threshold"), flt.get("direction")):
                eff_ph = True
            elif m:
                earliest_flt[m] = flt
            flt["effective_post_hoc"] = eff_ph
        for h in iss["hypotheses"].values():
            h["status"] = "CONTESTED" if h["refuting_obs"] else "OPEN"
        for ad in iss["adoptions"]:
            hid, v = str(ad.get("hypothesis_id") or ""), str(ad.get("verdict") or "")
            if hid in iss["hypotheses"] and v:
                ev_ids = [str(x) for x in (ad.get("evidence_obs_ids") or ())]
                if ev_ids and not any(iss["observations"].get(x, {}).get("retraction_status") == "VALID" for x in ev_ids):
                    iss["hypotheses"][hid]["reopened_by_retraction"] = True
                else:
                    iss["hypotheses"][hid]["status"] = v

    # Compute lightweight cross-hypothesis prediction divergence where >=2 hypotheses share (metric, scope)
    hyp_divergences: list[dict[str, Any]] = []
    for iss in issues.values():
        by_ms: dict[tuple[str, str], list[tuple[str, float, str]]] = {}
        for hid, h in iss["hypotheses"].items():
            for pr in h["predictions"]:
                if pr.get("metric") and isinstance(pr.get("threshold"), (int, float)) and not isinstance(pr.get("threshold"), bool):
                    by_ms.setdefault((str(pr["metric"]), str(pr.get("scope") or "")), []).append(
                        (hid, float(pr["threshold"]), str(pr.get("direction") or ""))
                    )
        for (m, sc), items in sorted(by_ms.items()):
            distinct_h = {hid: (v, d) for hid, v, d in items}
            if len(distinct_h) >= 2:
                vals = [v for v, _ in distinct_h.values()]
                spread = max(vals) - min(vals)
                dirs = {d for _, d in distinct_h.values() if d}
                if spread > 0 or len(dirs) > 1:
                    hyp_divergences.append({
                        "issue": iss["issue"], "metric": m, "scope": sc or None,
                        "spread": round(spread, 4),
                        "branches": {k: {"value": v, "direction": d} for k, (v, d) in sorted(distinct_h.items())},
                    })
    hyp_divergences.sort(key=lambda x: -float(x["spread"]))

    body = {
        "schema": "gx.v3.board/1",
        "watermark_event_id": watermark_event_id,
        "issues": issues,
        "board_notes": board_notes[-30:],
        "prediction_divergences": hyp_divergences[:12],
        "sources": sources,
        "in_flight_jobs": in_flight_jobs,
        "terminal_jobs": terminal_jobs,
        "sealed_milestones": sealed_milestones,
        "retracted_sources": sorted(f"{r}::{s}" for r, s in retracted_sources),
        "retracted_refs": sorted(f"{r}::{x}" for r, x in retracted_refs),
        "derived_parents": {f"{r}::{x}": v for (r, x), v in sorted(derived_parents.items())},
        "derived_row_parents": {f"{r}::{x}::{row}": v for (r, x, row), v in sorted(derived_row_parents.items())},
    }
    return {**body, "board_sha256": canonical_sha256(body)}


def compare_prediction_tables(
    tables: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    id_field: str | None = None,
    value_field: str | None = None,
    top_k: int = 10,
) -> dict[str, Any]:
    """Compare 2+ prediction tables on aligned sample IDs and return top-K highest-divergence discriminating samples."""
    from .catalog import domain_compare_columns

    labels = sorted(tables.keys())
    if len(labels) < 2:
        raise SchemaInvalid("compare requires at least 2 prediction tables")
    sample_rows = next((list(v) for v in tables.values() if v), [])
    if not sample_rows:
        return {"labels": labels, "n_shared": 0, "top_divergent": []}
    cols = list(sample_rows[0].keys())
    idf = id_field or next((c for c in ("id", "sample_id", "target_id", "variant_id", "name") if c in cols), cols[0])
    dom_units = domain_compare_columns()
    pref_order = list(dom_units.keys()) + ["pred", "prediction", "y_pred", "value", "score"]

    def _resolve_col(rows: Sequence[Mapping[str, Any]]) -> tuple[str | None, str | None]:
        if not rows:
            return None, None
        tcols = list(rows[0].keys())
        if value_field:
            return (value_field if value_field in tcols else None), dom_units.get(value_field)
        for c in pref_order:
            if c in tcols:
                return c, dom_units.get(c)
        for c in tcols:
            if c == idf:
                continue
            for r in rows:
                raw_v = r.get(c)
                if raw_v in (None, ""):
                    continue
                try:
                    if math.isfinite(float(raw_v)):
                        return c, dom_units.get(c)
                except Exception:
                    break
        return None, None

    by_lbl: dict[str, dict[str, float]] = {}
    chosen_cols: dict[str, str | None] = {}
    chosen_units: dict[str, str | None] = {}
    for lbl in labels:
        rows = tables[lbl]
        vcol, unit = _resolve_col(rows)
        chosen_cols[lbl] = vcol
        chosen_units[lbl] = unit
        m: dict[str, float] = {}
        if vcol is not None:
            for r in rows:
                sid = str(r.get(idf) or "").strip()
                raw_v = r.get(vcol)
                if not sid or raw_v in (None, ""):
                    continue
                try:
                    v = float(raw_v)
                except Exception:
                    continue
                if math.isfinite(v):
                    m[sid] = v
        by_lbl[lbl] = m

    shared = sorted(set.intersection(*(set(m.keys()) for m in by_lbl.values())))
    known_units = {u for u in chosen_units.values() if u}
    if not value_field and len(known_units) > 1:
        return {
            "labels": labels, "id_field": idf, "columns": chosen_cols, "units": chosen_units,
            "n_shared": len(shared), "unit_mismatch": True,
            "note": "Tables use incompatible units; compare same-unit models or pass an explicit normalized value_field.",
            "n_sign_flips": 0, "mean_spread": 0.0, "top_divergent": [],
        }

    divs: list[dict[str, Any]] = []
    raw_spreads: list[float] = []
    sign_flips = 0
    for sid in shared:
        raw_vals = {lbl: by_lbl[lbl][sid] for lbl in labels}
        vs = list(raw_vals.values())
        sp = max(vs) - min(vs)
        flip = (min(vs) < 0.0 < max(vs))
        if flip:
            sign_flips += 1
        raw_spreads.append(sp)
        disp_vals = {lbl: (round(v, 4) if (v == 0.0 or abs(v) >= 1e-4) else v) for lbl, v in raw_vals.items()}
        divs.append({
            "id": sid,
            "spread": round(sp, 4) if (sp == 0.0 or sp >= 1e-4) else sp,
            "_raw_spread": sp,
            "sign_flip": flip,
            "values": disp_vals,
        })
    divs.sort(key=lambda x: (-float(x["_raw_spread"]), x["id"]))
    for d in divs:
        d.pop("_raw_spread", None)
    mean_sp = (sum(raw_spreads) / len(raw_spreads)) if raw_spreads else 0.0
    return {
        "labels": labels, "id_field": idf, "columns": chosen_cols, "units": chosen_units,
        "n_shared": len(shared), "n_sign_flips": sign_flips,
        "mean_spread": round(mean_sp, 4) if (mean_sp == 0.0 or mean_sp >= 1e-4) else mean_sp,
        "top_divergent": divs[:max(1, min(50, int(top_k)))],
    }


def _read_json_cached(
    artifacts: ArtifactStore,
    ref: str,
    *,
    run_id: str,
    cache: dict[tuple[int, str, str], Any] | None = None,
) -> Any:
    if cache is None:
        return artifacts.read_json(ref, run_id=run_id)
    key = (id(artifacts), run_id, ref)
    if key not in cache:
        try:
            cache[key] = (True, artifacts.read_json(ref, run_id=run_id))
        except Exception as exc:
            cache[key] = (False, exc)
    ok, val = cache[key]
    if not ok:
        raise val
    return val


def summarize_board(board: Mapping[str, Any]) -> dict[str, Any]:
    """Decision-focused compact Board view for gx_find(kind='board') omitting giant derived edge maps."""
    out = {k: v for k, v in board.items() if k not in ("derived_parents", "derived_row_parents", "sources")}
    out["sources_count"] = len(board.get("sources") or ())
    out["derived_edges_count"] = len(board.get("derived_parents") or ()) + len(board.get("derived_row_parents") or ())
    out["full_board_hint"] = "Pass query='full' to include full sources and derived provenance maps."
    return out


def _collect_job_provenance(
    store: Store,
    artifacts: ArtifactStore,
    run_id: str,
    *,
    events: Sequence[Mapping[str, Any]] | None = None,
    watermark_event_id: int | None = None,
    json_cache: dict[tuple[int, str, str], Any] | None = None,
) -> tuple[dict[tuple[str, str], list[dict[str, Any]]], set[str], dict[tuple[str, str], list[dict[str, Any]]]]:
    """Auto-derive artifact parent edges from ComputeEngine jobs with watermark stability & fail-closed parity."""
    derived: dict[tuple[str, str], list[dict[str, Any]]] = {}
    referenced_runs: set[str] = set()
    job_inputs_only: dict[tuple[str, str], list[dict[str, Any]]] = {}

    admitted_eid: dict[str, int] = {}
    terminal_ev: dict[str, tuple[int, Mapping[str, Any]]] = {}
    for ev in events or ():
        k = str(ev.get("kind") or "")
        p = ev.get("payload") if isinstance(ev.get("payload"), Mapping) else {}
        jid_e = str(p.get("job_id") or "")
        if not jid_e:
            continue
        if k in ("job.admitted", "job.submitted"):
            admitted_eid.setdefault(jid_e, int(ev["event_id"]))
        elif k == "job.terminal":
            terminal_ev[jid_e] = (int(ev["event_id"]), p)

    rows = store.conn.execute(
        "SELECT job_id, run_id, status, admission_ref, completion_ref FROM jobs WHERE run_id=?",
        (run_id,),
    ).fetchall()
    for row in rows:
        jid = str(row["job_id"])
        if watermark_event_id is not None and jid in admitted_eid and admitted_eid[jid] > watermark_event_id:
            continue
        adm_ok = True
        parents: list[dict[str, Any]] = []
        try:
            adm = _read_json_cached(artifacts, str(row["admission_ref"]), run_id=run_id, cache=json_cache)
            for inp in (adm.get("inputs") or ()) if isinstance(adm, Mapping) else ():
                if not isinstance(inp, Mapping):
                    continue
                iref = str(inp.get("ref") or inp.get("artifact_ref") or "")
                if not iref:
                    continue
                orun = str(inp.get("origin_run") or run_id)
                referenced_runs.add(orun)
                parents.append({"origin_run": orun, "ref": iref, "role": inp.get("role")})
        except Exception:
            adm_ok = False
        if adm_ok and parents:
            job_inputs_only[(run_id, jid)] = list(parents)

        # Respect historical watermark for job completions so later completions NEVER mutate earlier Board snapshots!
        comp_ref: str | None
        if watermark_event_id is not None:
            tinfo = terminal_ev.get(jid)
            if tinfo is not None:
                comp_ref = str(tinfo[1].get("completion_ref") or row["completion_ref"] or "") if tinfo[0] <= watermark_event_id else None
            elif jid in admitted_eid:
                comp_ref = None
            else:
                comp_ref = str(row["completion_ref"]) if row["completion_ref"] else None
        else:
            comp_ref = str(row["completion_ref"]) if row["completion_ref"] else None

        if not comp_ref:
            # Running / non-terminal job: fail closed as UNASSESSED (or RETRACTED if admission input already retracted)
            base_inc = [*parents, {"corrupt": True, "ref": f"job_incomplete:{jid}"}] if adm_ok else [{"corrupt": True, "ref": jid}]
            derived.setdefault((run_id, f"job:{jid}"), []).extend(base_inc)
            continue

        try:
            comp = _read_json_cached(artifacts, comp_ref, run_id=run_id, cache=json_cache)
        except Exception:
            # Unreadable completion record: fail closed for job & any artifact produced by this job!
            corrupt_comp = [*parents, {"corrupt": True, "ref": jid}] if adm_ok else [{"corrupt": True, "ref": jid}]
            derived.setdefault((run_id, f"job:{jid}"), []).extend(corrupt_comp)
            for arow in store.conn.execute(
                "SELECT ref FROM artifacts WHERE run_id=? AND origin_ref=?",
                (run_id, jid),
            ).fetchall():
                derived.setdefault((run_id, str(arow["ref"])), []).extend(corrupt_comp)
            continue

        outputs = comp.get("outputs") if isinstance(comp, Mapping) else None
        if not adm_ok:
            # Unreadable admission means required provenance is unavailable -> mark job & outputs corrupt (UNASSESSED)!
            derived.setdefault((run_id, f"job:{jid}"), []).append({"corrupt": True, "ref": jid})
            if isinstance(outputs, Mapping):
                for oname, ent in outputs.items():
                    if isinstance(ent, Mapping) and ent.get("artifact_ref"):
                        derived.setdefault((run_id, f"job:{jid}:{oname}"), []).append({"corrupt": True, "ref": jid})
                        derived.setdefault((run_id, str(ent["artifact_ref"])), []).append({"corrupt": True, "ref": jid})
            continue

        if not isinstance(comp, Mapping) or comp.get("status") != "SUCCEEDED":
            fail_edges = [*parents, {"corrupt": True, "ref": f"job_failed:{jid}"}]
            derived.setdefault((run_id, f"job:{jid}"), []).extend(fail_edges)
            if isinstance(outputs, Mapping):
                for oname, ent in outputs.items():
                    if isinstance(ent, Mapping) and ent.get("artifact_ref"):
                        derived.setdefault((run_id, f"job:{jid}:{oname}"), []).extend(fail_edges)
                        derived.setdefault((run_id, str(ent["artifact_ref"])), []).extend(fail_edges)
            continue

        all_out_edges: list[dict[str, Any]] = []
        if isinstance(outputs, Mapping):
            for oname, ent in outputs.items():
                if isinstance(ent, Mapping) and ent.get("artifact_ref"):
                    oref = str(ent["artifact_ref"])
                    all_out_edges.append({"origin_run": run_id, "ref": oref})
                    if parents:
                        derived.setdefault((run_id, oref), []).extend(parents)
                    derived.setdefault((run_id, f"job:{jid}:{oname}"), []).extend([*parents, {"origin_run": run_id, "ref": oref}])
        if parents or all_out_edges:
            derived.setdefault((run_id, f"job:{jid}"), []).extend([*parents, *all_out_edges])
        else:
            # Succeeded stdout-only job with 0 inputs & 0 outputs: explicitly mark valid so Board & Publish agree!
            derived.setdefault((run_id, f"job:{jid}"), []).append({"origin_run": run_id, "ref": f"job_ok:{jid}"})
    return derived, referenced_runs, job_inputs_only


def collect_provenance_graph(
    store: Store,
    artifacts: ArtifactStore,
    seed_runs: Sequence[str],
    *,
    watermark_event_id: int | None = None,
    related_stores: Sequence[tuple[Store, str]] = (),
    related_artifacts: Mapping[str, ArtifactStore] | None = None,
    _json_cache: dict[tuple[int, str, str], Any] | None = None,
) -> dict[str, Any]:
    """Single unified transitive provenance collector shared by publication and opt-in cross-run reuse."""
    json_cache = _json_cache if _json_cache is not None else {}
    all_evs: list[dict[str, Any]] = []
    run_heads: dict[str, int] = {}
    seen_runs: set[str] = set()
    job_derived: dict[tuple[str, str], list[dict[str, Any]]] = {}
    job_inputs_only: dict[tuple[str, str], list[dict[str, Any]]] = {}
    primary_evs_by_run: dict[str, list[dict[str, Any]]] = {}

    def _enqueue_from_events(evs: Sequence[Mapping[str, Any]], q: list[str]) -> None:
        for ev in evs:
            if watermark_event_id is not None and int(ev["event_id"]) > watermark_event_id:
                continue
            p = ev.get("payload") if isinstance(ev.get("payload"), Mapping) else {}
            if p.get("origin_run") and str(p["origin_run"]) not in seen_runs:
                q.append(str(p["origin_run"]))
            for key in ("source_edges", "parent_edges"):
                for ed in p.get(key) or ():
                    if isinstance(ed, Mapping) and ed.get("origin_run") and str(ed["origin_run"]) not in seen_runs:
                        q.append(str(ed["origin_run"]))
            for rl in p.get("row_lineage") or ():
                if isinstance(rl, Mapping):
                    for ed in rl.get("parent_edges") or ():
                        if isinstance(ed, Mapping) and ed.get("origin_run") and str(ed["origin_run"]) not in seen_runs:
                            q.append(str(ed["origin_run"]))
            # Also follow observation.recorded job_id references to foreign runs!
            if ev.get("kind") == "observation.recorded" and p.get("job_id"):
                jrow = store.conn.execute("SELECT run_id FROM jobs WHERE job_id=?", (str(p["job_id"]),)).fetchone()
                if jrow and str(jrow["run_id"]) not in seen_runs:
                    q.append(str(jrow["run_id"]))

    queue: list[str] = list(dict.fromkeys(str(r) for r in seed_runs if r))
    while queue:
        rr = queue.pop(0)
        if rr in seen_runs:
            continue
        seen_runs.add(rr)
        if not store.conn.execute("SELECT 1 FROM runs WHERE run_id=?", (rr,)).fetchone():
            continue
        revs = scan_all_events(store, rr)
        primary_evs_by_run[rr] = revs
        all_evs.extend(revs)
        run_heads[rr] = max(
            (
                int(e["event_id"]) for e in revs
                if e.get("kind") not in ("milestone.sealed", "source.materialized")
                and not (e.get("kind") == "source.derived" and isinstance(e.get("payload"), Mapping) and e["payload"].get("milestone_artifact"))
            ),
            default=0,
        )
        _enqueue_from_events(revs, queue)
        jder_r, jruns_r, jin_r = _collect_job_provenance(
            store, artifacts, rr, events=revs, watermark_event_id=watermark_event_id, json_cache=json_cache
        )
        for k, v in jder_r.items():
            job_derived.setdefault(k, []).extend(v)
        job_inputs_only.update(jin_r)
        for jr in jruns_r:
            if jr not in seen_runs:
                queue.append(jr)

    store_by_run: dict[str, Store] = {r: store for r in seen_runs}
    art_by_run: dict[str, ArtifactStore] = {r: artifacts for r in seen_runs}
    for rs, rr in related_stores:
        store_by_run[rr] = rs
        rart = related_artifacts[rr] if (related_artifacts and rr in related_artifacts) else artifacts
        art_by_run[rr] = rart
        revs = scan_all_events(rs, rr)
        all_evs.extend(revs)
        run_heads[f"ext:{Path(rs.path).resolve()}::{rr}"] = int(revs[-1]["event_id"]) if revs else 0
        jder_ext, _, jin_ext = _collect_job_provenance(rs, rart, rr, events=revs, json_cache=json_cache)
        for k, v in jder_ext.items():
            job_derived.setdefault(k, []).extend(v)
        job_inputs_only.update(jin_ext)

    # Merge observation.recorded updates per (obs_run, issue, observation_id) up to watermark_event_id —
    # matching fold() EXACTLY so incrementally added output_name on local OR ancestor jobs resolves identically
    # across Board, Publish, and all three milestone artifacts (closes R2-P0-02, R2-P1-03, R3-P1-02)!
    for obs_run, revs in primary_evs_by_run.items():
        merged_obs: dict[tuple[str, str], dict[str, Any]] = {}
        for ev in revs:
            if watermark_event_id is not None and int(ev["event_id"]) > watermark_event_id:
                continue
            if ev.get("kind") != "observation.recorded":
                continue
            p = ev.get("payload") if isinstance(ev.get("payload"), Mapping) else {}
            iss_k = str(p.get("issue") or "default")
            oid = str(p.get("observation_id") or f"obs:{obs_run}:{ev['event_id']}")
            rec = merged_obs.setdefault((iss_k, oid), {})
            for fk in ("job_id", "output_name", "output_ref"):
                if fk in p:
                    rec[fk] = p[fk]
        for rec in merged_obs.values():
            jid = str(rec.get("job_id") or "")
            if jid and not rec.get("output_ref"):
                jrow = store.conn.execute("SELECT run_id FROM jobs WHERE job_id=?", (jid,)).fetchone()
                jrun = str(jrow["run_id"]) if jrow else obs_run
                if rec.get("output_name"):
                    jkey = f"job:{jid}:{rec['output_name']}"
                    if (jrun, jkey) in job_derived:
                        if jrun != obs_run:
                            job_derived.setdefault((obs_run, jkey), []).extend(job_derived[(jrun, jkey)])
                    else:
                        # Job incomplete, failed, missing, or output_name absent from completion -> fail closed!
                        base_in = job_inputs_only.get((jrun, jid), [])
                        job_derived.setdefault((obs_run, jkey), []).extend(
                            [*base_in, {"corrupt": True, "ref": f"missing_job_output:{jid}:{rec['output_name']}"}]
                        )
                else:
                    jkey = f"job:{jid}"
                    if (jrun, jkey) in job_derived:
                        if jrun != obs_run:
                            job_derived.setdefault((obs_run, jkey), []).extend(job_derived[(jrun, jkey)])
                    else:
                        job_derived.setdefault((obs_run, jkey), []).append({"corrupt": True, "ref": f"missing_job:{jid}"})

    if job_derived:
        synth_eid = 0
        for (dr, oref), parents in sorted(job_derived.items()):
            synth_eid -= 1
            all_evs.append({
                "event_id": synth_eid, "run_id": dr, "kind": "source.derived", "actor": "engine",
                "payload": {"origin_run": dr, "ref": oref, "parent_edges": parents},
            })

    return {
        "all_evs": all_evs,
        "run_heads": run_heads,
        "seen_runs": seen_runs,
        "store_by_run": store_by_run,
        "art_by_run": art_by_run,
        "primary_evs_by_run": primary_evs_by_run,
        "json_cache": json_cache,
    }


def fold_with_provenance(
    store: Store,
    artifacts: ArtifactStore,
    run_id: str,
    *,
    watermark_event_id: int | None = None,
    related_stores: Sequence[tuple[Store, str]] = (),
    related_artifacts: Mapping[str, ArtifactStore] | None = None,
) -> dict[str, Any]:
    """Unified Board projection sharing `collect_provenance_graph()` with publish & reuse (closes async-job lineage split)."""
    graph = collect_provenance_graph(
        store, artifacts, [run_id],
        watermark_event_id=watermark_event_id,
        related_stores=related_stores, related_artifacts=related_artifacts,
    )
    return fold(
        graph["all_evs"],
        watermark_event_id=watermark_event_id,
        primary_run_id=run_id,
        watermark_all_runs=(watermark_event_id is not None),
    )


def fold_board_delta(
    store: Store,
    artifacts: ArtifactStore,
    run_id: str,
    *,
    since_event_id: int,
) -> dict[str, Any]:
    """Incremental Board view applying historical cutoff across ALL contributing same-DB runs & job lifecycles."""
    shared_cache: dict[tuple[int, str, str], Any] = {}
    before_graph = collect_provenance_graph(store, artifacts, [run_id], watermark_event_id=int(since_event_id), _json_cache=shared_cache)
    after_graph = collect_provenance_graph(store, artifacts, [run_id], _json_cache=shared_cache)
    latest_eid = max((int(e["event_id"]) for e in after_graph["all_evs"] if int(e["event_id"]) > 0), default=0)
    before = fold(before_graph["all_evs"], watermark_event_id=int(since_event_id), primary_run_id=run_id, watermark_all_runs=True)
    after = fold(after_graph["all_evs"], primary_run_id=run_id)

    new_obs: list[dict[str, Any]] = []
    changed_obs: list[dict[str, Any]] = []
    changed_hyps: list[dict[str, Any]] = []
    for iss_k, iss_after in sorted(after["issues"].items()):
        iss_before = before["issues"].get(iss_k) or {"hypotheses": {}, "observations": {}}
        for oid, obs in sorted(iss_after["observations"].items(), key=lambda kv: (int(kv[1]["event_id"]), kv[0])):
            if oid not in iss_before["observations"]:
                new_obs.append(obs)
            else:
                prev = iss_before["observations"][oid]
                if prev != obs:
                    changed_obs.append({"observation_id": oid, "issue": iss_k, "before_status": prev.get("retraction_status"), "after": obs})
        for hid, hyp in sorted(iss_after["hypotheses"].items()):
            if iss_before["hypotheses"].get(hid) != hyp:
                changed_hyps.append({"issue": iss_k, **hyp})

    prev_retr = set(before["retracted_sources"]) | set(before["retracted_refs"])
    new_retr = sorted((set(after["retracted_sources"]) | set(after["retracted_refs"])) - prev_retr)
    changed_jobs = {
        jid: j for jid, j in after["terminal_jobs"].items()
        if before["terminal_jobs"].get(jid) != j
    }
    new_milestones = [m for m in after["sealed_milestones"] if int(m["event_id"]) > int(since_event_id)]
    return {
        "schema": "gx.v3.board_delta/1",
        "since_event_id": int(since_event_id),
        "latest_event_id": latest_eid,
        "new_observations": new_obs,
        "changed_observations": changed_obs,
        "changed_hypotheses": changed_hyps,
        "new_retractions": new_retr,
        "in_flight_jobs": after["in_flight_jobs"],
        "changed_terminal_jobs": changed_jobs,
        "new_milestones": new_milestones,
        "board_sha256": after["board_sha256"],
    }


def build_run_provenance(
    store: Store,
    artifacts: ArtifactStore,
    run_id: str,
    *,
    override_run_status: str | None = None,
    _json_cache: dict[tuple[int, str, str], Any] | None = None,
) -> dict[str, Any]:
    """Zero-copy complete run provenance snapshot covering 100% of jobs, exec outputs, derived edges, sources, filters & subagents."""
    run_row = store.get_run(run_id)
    jobs_out: list[dict[str, Any]] = []
    status_counts: dict[str, int] = {}
    rows = store.conn.execute(
        "SELECT job_id, op_id, attempt_id, status, science_key, resources_json, exec_json, admission_ref, completion_ref "
        "FROM jobs WHERE run_id=? ORDER BY rowid ASC",
        (run_id,),
    ).fetchall()
    for r in rows:
        st = str(r["status"])
        status_counts[st] = status_counts.get(st, 0) + 1
        entry: dict[str, Any] = {
            "job_id": str(r["job_id"]),
            "op_id": str(r["op_id"]),
            "attempt_id": int(r["attempt_id"]),
            "status": st,
            "science_key": r["science_key"],
            "admission_ref": r["admission_ref"],
            "completion_ref": r["completion_ref"],
        }
        try:
            adm = _read_json_cached(artifacts, str(r["admission_ref"]), run_id=run_id, cache=_json_cache)
            entry["capability_version"] = adm.get("capability_version")
            entry["inputs"] = [
                {"role": i.get("role"), "ref": i.get("artifact_ref") or i.get("ref"), "origin_run": i.get("origin_run") or run_id}
                for i in (adm.get("inputs") or ()) if isinstance(i, Mapping)
            ]
        except Exception:
            entry["admission_corrupt"] = True
        try:
            ex = strict_json_loads(r["exec_json"], require_object=True)
            if ex.get("cpu_cores"):
                entry["cpu_cores"] = ex["cpu_cores"]
            if ex.get("unknown_reason"):
                entry["unknown_reason"] = ex["unknown_reason"]
        except Exception:
            pass
        if r["completion_ref"]:
            try:
                comp = _read_json_cached(artifacts, str(r["completion_ref"]), run_id=run_id, cache=_json_cache)
                entry["scientific_verdict"] = comp.get("scientific_verdict")
                entry["verification_receipt_ref"] = comp.get("verification_receipt_ref")
                entry["actual_usage"] = comp.get("actual_usage")
                for dk in ("exit_code", "timed_out", "cancelled", "guard_abort", "reason"):
                    if comp.get(dk) is not None and comp.get(dk) is not False:
                        entry[dk] = comp.get(dk)
                entry["outputs"] = {
                    k: {"artifact_ref": v.get("artifact_ref"), "sha256": v.get("sha256"), "bytes": v.get("bytes")}
                    for k, v in (comp.get("outputs") or {}).items() if isinstance(v, Mapping)
                }
            except Exception:
                entry["completion_corrupt"] = True
        jobs_out.append(entry)

    evs = scan_all_events(store, run_id)
    sources = [e["payload"] for e in evs if e["kind"] == "source.acquired"]
    retractions = [e["payload"] for e in evs if e["kind"] == "source.retracted"]
    filters = [e["payload"] for e in evs if e["kind"] == "filter.applied"]
    reuses = [e["payload"] for e in evs if e["kind"] == "job.reused"]
    subagents = [e["payload"] for e in evs if e["kind"] == "subagent.completed"]
    exec_outputs = [
        {"event_id": int(e["event_id"]), "returncode": e["payload"].get("returncode"), "sealed_outputs": e["payload"].get("sealed_outputs") or [], **({"lineage_warnings": e["payload"]["lineage_warnings"]} if e["payload"].get("lineage_warnings") else {})}
        for e in evs if e["kind"] == "exec.completed" and (e["payload"].get("sealed_outputs") or e["payload"].get("lineage_warnings"))
    ]
    derived_lineage = [
        {"event_id": int(e["event_id"]), "ref": e["payload"].get("ref"), "parent_edges": e["payload"].get("parent_edges") or []}
        for e in evs if e["kind"] == "source.derived"
    ]
    return {
        "schema": "gx.v3.provenance/1",
        "run_id": run_id,
        "project_ref": run_row["project_ref"],
        "run_status": override_run_status or run_row["status"],
        "pins": run_row.get("pins") or {},
        "job_counts": {"total": len(jobs_out), **status_counts},
        "jobs": jobs_out,
        "exec_outputs": exec_outputs,
        "derived_lineage": derived_lineage,
        "sources": sources,
        "retractions": retractions,
        "filters": filters,
        "reuses": reuses,
        "subagents": subagents,
    }


def compact_publish_receipt(res: Mapping[str, Any]) -> dict[str, Any]:
    """Compact <1 KB model-facing receipt for MCP & AgentLoop (bounded previews; full records live at sealed refs)."""
    if not res.get("sealed"):
        blks = list(res.get("blockers") or ())
        compact_blks: list[dict[str, Any]] = []
        for b in blks[:3]:
            if isinstance(b, Mapping):
                cb = dict(b)
                if isinstance(cb.get("sources"), list) and len(cb["sources"]) > 2:
                    cb["sources_count"] = len(cb["sources"])
                    cb["sources"] = cb["sources"][:2]
                if isinstance(cb.get("detail"), str) and len(cb["detail"]) > 120:
                    cb["detail"] = cb["detail"][:117] + "..."
                compact_blks.append(cb)
        out_b: dict[str, Any] = {
            "sealed": False,
            "status": res.get("status", "BLOCKED"),
            "issue": res.get("issue"),
            "claim_verdict": res.get("claim_verdict"),
            "verification_tier": res.get("verification_tier"),
            "blockers_count": len(blks),
            "blockers": compact_blks,
            "counts": {
                "valid": len(res.get("valid_observations") or ()),
                "retracted": len(res.get("retracted_observations") or ()),
                "contradicted": len(res.get("contradicted_observations") or ()),
                "unassessed": len(res.get("unassessed_observations") or ()),
            },
        }
        while len(out_b["blockers"]) > 1 and len(strict_json_dumps(out_b).encode("utf-8")) > 950:
            out_b["blockers"].pop()
        return out_b
    et = res.get("evidence_table") if isinstance(res.get("evidence_table"), Mapping) else {}
    endorsed = list(res.get("endorsed_hypotheses") or ())
    out_r: dict[str, Any] = {
        "sealed": True,
        "status": res.get("status", "SEALED"),
        "event_id": res.get("event_id"),
        "issue": res.get("issue"),
        "final": bool(res.get("final", False)),
        "claim_verdict": res.get("claim_verdict"),
        "verification_tier": res.get("verification_tier"),
        "endorsed_hypotheses": endorsed[:12],
        "report_ref": res.get("report_ref"),
        "evidence_table_ref": res.get("evidence_table_ref"),
        "provenance_ref": res.get("provenance_ref"),
        "counts": {
            "valid": len(et.get("valid_observations") or ()),
            "supporting": len(et.get("valid_supporting_observations") or ()),
            "refuting": len(et.get("valid_refuting_observations") or ()),
            "neutral": len(et.get("valid_neutral_observations") or ()),
            "retracted": len(et.get("retracted_observations") or ()),
            "contradicted": len(et.get("contradicted_observations") or ()),
            "unassessed": len(et.get("unassessed_observations") or ()),
        },
        "hint": "Use gx_find(ref=...) to inspect full report, evidence_table, or provenance.",
    }
    if len(endorsed) > 12:
        out_r["endorsed_hypotheses_count"] = len(endorsed)
    while out_r["endorsed_hypotheses"] and len(strict_json_dumps(out_r).encode("utf-8")) > 950:
        out_r["endorsed_hypotheses"].pop()
        out_r["endorsed_hypotheses_count"] = len(endorsed)
    return out_r


_RAW_INPUT_OBJECT_TYPES = frozenset({"gx.local_input/1", "gx.fetched/1", "gx.continuation_data/1"})
_DERIVED_EVIDENCE_OBJECT_TYPES = frozenset({
    "gx.work_output/1", "gx.tool_result/1", "gx.blind_submission/1", "gx.post_filter_result/1",
    "gx.v3.report/1", "gx.v3.evidence_table/1", "gx.v3.provenance/1",
})


def _is_raw_input_artifact(store: Store, artifacts: ArtifactStore, run_id: str, ref: str) -> bool:
    """Distinguish untouched raw inputs (FASTA/PDB/CSV/fetched files) from derived analysis/job evidence."""
    cur_run, cur_ref = run_id, ref
    for _ in range(16):
        try:
            art = artifacts.describe(cur_ref, run_id=cur_run)
        except Exception:
            return False
        oref = str(art.origin_ref or "")
        if oref.startswith("continued:"):
            parts = oref.split(":", 2)
            if len(parts) == 3:
                cur_run, cur_ref = parts[1], parts[2]
                continue
        if oref.startswith("reused:"):
            return False
        if oref and store.conn.execute("SELECT 1 FROM jobs WHERE job_id=?", (oref,)).fetchone():
            return False
        if art.object_type in _DERIVED_EVIDENCE_OBJECT_TYPES:
            return False
        if art.object_type in _RAW_INPUT_OBJECT_TYPES or oref.startswith(("data:", "fetch:", "path:")):
            return True
        if store.conn.execute(
            "SELECT 1 FROM events WHERE run_id=? AND kind='source.acquired' AND subject_id=? LIMIT 1",
            (cur_run, cur_ref),
        ).fetchone():
            return True
        return False
    return False


def _inspect_job_output(
    store: Store,
    artifacts: ArtifactStore,
    run_id: str,
    *,
    job_id: str | None,
    out_ref: str | None,
    out_name: str | None,
    json_cache: dict[tuple[int, str, str], Any] | None = None,
) -> tuple[str, str]:
    """Return `(scientific_status, verification_tier)` for a job output.

    Authoritatively verifies that `out_ref` belongs to the actual producing job's `completion_ref`
    so a mismatched `job_id` can NEVER borrow another job's `VERIFIED` verdict!
    """
    actual_job_id: str | None = None
    if out_ref:
        try:
            art = artifacts.describe(out_ref, run_id=run_id)
            if art.origin_ref and art.origin_ref.startswith("continued:"):
                parts = art.origin_ref.split(":", 2)
                if len(parts) == 3:
                    _, orig_run, orig_ref = parts
                    try:
                        orig_art = artifacts.describe(orig_ref, run_id=orig_run)
                    except Exception:
                        return "UNASSESSED", "UNASSESSED"
                    if orig_art.sha256 == art.sha256:
                        return _inspect_job_output(store, artifacts, orig_run, job_id=None, out_ref=orig_ref, out_name=out_name, json_cache=json_cache)
                    return "UNASSESSED", "UNASSESSED"
            if art.origin_ref and art.origin_ref.startswith("reused:"):
                parts = art.origin_ref.split(":", 3)
                if len(parts) == 4:
                    _, orig_run, orig_job, orig_ref = parts
                    # Verify genuine engine reuse record AND exact SHA match against the original sealed artifact
                    ev_ok = store.conn.execute(
                        "SELECT 1 FROM events WHERE run_id=? AND kind='job.reused' AND actor='engine' AND subject_id=? LIMIT 1",
                        (run_id, out_ref),
                    ).fetchone()
                    if ev_ok is not None:
                        try:
                            orig_art = artifacts.describe(orig_ref, run_id=orig_run)
                        except Exception:
                            return "UNASSESSED", "UNASSESSED"
                        if orig_art.sha256 == art.sha256:
                            return _inspect_job_output(store, artifacts, orig_run, job_id=orig_job, out_ref=orig_ref, out_name=out_name, json_cache=json_cache)
                    return "UNASSESSED", "UNASSESSED"
            if art.origin_ref and store.conn.execute("SELECT 1 FROM jobs WHERE job_id=?", (art.origin_ref,)).fetchone():
                actual_job_id = str(art.origin_ref)
        except Exception:
            return "UNASSESSED", "UNASSESSED"
    if actual_job_id and job_id and actual_job_id != job_id:
        # Caller supplied a mismatched job_id; bind strictly to the real producing job of out_ref!
        job_id = actual_job_id
    elif not job_id and actual_job_id:
        job_id = actual_job_id
    if not job_id:
        return "EXPLORATORY", "EXPLORATORY_REPRODUCIBLE"
    row = store.conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    if row is None or not row["completion_ref"]:
        return "UNASSESSED", "UNASSESSED"
    try:
        _read_json_cached(artifacts, str(row["admission_ref"]), run_id=str(row["run_id"]), cache=json_cache)
        comp = _read_json_cached(artifacts, str(row["completion_ref"]), run_id=str(row["run_id"]), cache=json_cache)
    except Exception:
        return "UNASSESSED", "UNASSESSED"
    if comp.get("status") != "SUCCEEDED":
        return "UNASSESSED", "UNASSESSED"
    outputs_map = comp.get("outputs") if isinstance(comp.get("outputs"), Mapping) else {}
    if out_ref:
        matched_names = [
            str(k) for k, ent in outputs_map.items()
            if isinstance(ent, Mapping) and ent.get("artifact_ref") == out_ref
        ]
        if not matched_names:
            # out_ref is NOT one of this job's outputs (piggyback or cross-job mismatch!) -> UNASSESSED!
            return "UNASSESSED", "UNASSESSED"
        if out_name and out_name not in matched_names:
            return "UNASSESSED", "UNASSESSED"
        if not out_name:
            out_name = matched_names[0]
    elif out_name and out_name not in outputs_map:
        return "UNASSESSED", "UNASSESSED"
    elif not out_name and len(outputs_map) == 1:
        out_name = next(iter(outputs_map))
    rec_ref = comp.get("verification_receipt_ref")
    if not rec_ref:
        sv = str(comp.get("scientific_verdict") or "NOT_REQUIRED")
        if sv == "NOT_REQUIRED":
            return "EXPLORATORY", "EXPLORATORY_REPRODUCIBLE"
        return sv, "UNASSESSED"
    try:
        rec = _read_json_cached(artifacts, str(rec_ref), run_id=str(row["run_id"]), cache=json_cache)
    except Exception:
        return "UNASSESSED", "UNASSESSED"
    ov = str(rec.get("overall_scientific_verdict") or "UNASSESSED")
    if ov == "NOT_REQUIRED":
        return "EXPLORATORY", "EXPLORATORY_REPRODUCIBLE"
    elig = rec.get("consumption_eligibility")
    if isinstance(elig, list) and elig:
        if out_name:
            matched = [r for r in elig if isinstance(r, Mapping) and str(r.get("output_name") or "") == out_name]
            if not matched:
                return "UNASSESSED", "UNASSESSED"
        else:
            matched = [r for r in elig if isinstance(r, Mapping)]
            if not matched:
                return "UNASSESSED", "UNASSESSED"
        sts = [str(r.get("eligibility_status") or r.get("status") or "").upper() for r in matched]
        if any(s in ("INELIGIBLE_CONTRADICTED", "CONTRADICTED", "FAIL") for s in sts):
            return "CONTRADICTED", "INDEPENDENTLY_VERIFIED"
        if not all(s in ("ELIGIBLE", "PASS") for s in sts):
            return "UNASSESSED", "UNASSESSED"
    if ov == "VERIFIED":
        return "VERIFIED", "INDEPENDENTLY_VERIFIED"
    if ov == "CONTRADICTED":
        return "CONTRADICTED", "INDEPENDENTLY_VERIFIED"
    return "UNASSESSED", "UNASSESSED"


def _lookup_cached_publish(
    store: Store, run_id: str, eff_op: str, req_sha: str, heads_sha: str, *, final: bool, actor: str
) -> dict[str, Any] | None:
    row = store.conn.execute("SELECT request_sha, response_json FROM idempotency WHERE run_id=? AND op_id=?", (run_id, eff_op)).fetchone()
    if row is None:
        return None
    if row["request_sha"] != req_sha:
        raise IdempotencyConflict(f"op_id {eff_op!r} reused with different payload")
    if row["response_json"]:
        cached = strict_json_loads(row["response_json"], require_object=True)
        if cached.get("_heads_sha") == heads_sha and not (final and actor == "lead" and store.get_run(run_id)["status"] == "ACTIVE"):
            return cached
    return None


def publish_milestone(
    store: Store,
    artifacts: ArtifactStore,
    run_id: str,
    *,
    issue: str = "default",
    report: str,
    refs: Sequence[str] = (),
    actor: str = "lead",
    final: bool = False,
    claim_verdict: str | None = None,
    claimed_hypothesis_ids: Sequence[str] = (),
    require_verified: bool = False,
    op_id: str | None = None,
    related_stores: Sequence[tuple[Store, str]] = (),
    related_artifacts: Mapping[str, ArtifactStore] | None = None,
) -> dict[str, Any]:
    """Zero-regex, transparent publication gate."""
    if not report or not report.strip():
        raise SchemaInvalid("publish requires non-empty report")
    if claim_verdict is not None and claim_verdict not in VALID_VERDICTS:
        raise SchemaInvalid(f"invalid claim_verdict: {claim_verdict!r}")

    graph = collect_provenance_graph(
        store, artifacts, [run_id], related_stores=related_stores, related_artifacts=related_artifacts
    )
    primary_evs = graph["primary_evs_by_run"].get(run_id, [])
    watermark_h = int(primary_evs[-1]["event_id"]) if primary_evs else 0
    all_evs, run_heads = graph["all_evs"], graph["run_heads"]
    store_by_run, art_by_run, json_cache = graph["store_by_run"], graph["art_by_run"], graph["json_cache"]

    req_sha = canonical_sha256({
        "issue": issue, "actor": actor, "final": bool(final), "claim_verdict": claim_verdict, "report": report,
        "refs": list(refs), "claimed_hypothesis_ids": list(claimed_hypothesis_ids), "require_verified": bool(require_verified),
    })
    heads_sha = canonical_sha256(run_heads)
    eff_op = op_id or f"pub:{issue}:{canonical_sha256({'heads': run_heads, 'req': req_sha})[:20]}"
    cur_run_status = store.get_run(run_id)["status"] if (final and actor == "lead") else None
    cached_pub = _lookup_cached_publish(store, run_id, eff_op, req_sha, heads_sha, final=final, actor=actor)
    if cached_pub is not None:
        return cached_pub
    if final and actor == "lead" and cur_run_status != "ACTIVE":
        return {"sealed": False, "status": "BLOCKED", "issue": issue, "claim_verdict": claim_verdict or "INCONCLUSIVE", "verification_tier": "NONE", "blockers": [{"code": "run_already_completed", "run_id": run_id, "run_status": cur_run_status}]}

    board = fold(all_evs, watermark_event_id=watermark_h, primary_run_id=run_id)
    retracted_sources, retracted_refs, derived_parents, derived_row_parents = decode_retraction_graph(board)
    iss = board["issues"].get(issue) or {"hypotheses": {}, "observations": {}, "filters": []}

    valid_obs: list[dict[str, Any]] = []
    retracted_obs: list[dict[str, Any]] = []
    contradicted_obs: list[dict[str, Any]] = []
    unassessed_obs: list[dict[str, Any]] = []
    valid_supporting_by_hyp: dict[str, list[dict[str, Any]]] = {}
    refuting_by_hyp: dict[str, list[str]] = {}
    blockers: list[dict[str, Any]] = []

    for obs in sorted(iss["observations"].values(), key=lambda o: (int(o["event_id"]), o["observation_id"])):
        if obs["retraction_status"] == "RETRACTED":
            retracted_obs.append(obs)
            continue
        if obs["retraction_status"] == "UNASSESSED":
            unassessed_obs.append(obs)
            continue
        # Verify physical blob integrity of output_ref if present
        if obs.get("output_ref"):
            try:
                art_by_run.get(obs["run_id"], artifacts).verify(str(obs["output_ref"]), run_id=obs["run_id"])
            except Exception as exc:
                unassessed_obs.append({**obs, "error": str(exc)})
                continue
        sci_st, tier = _inspect_job_output(
            store_by_run.get(obs["run_id"], store),
            art_by_run.get(obs["run_id"], artifacts),
            obs["run_id"],
            job_id=obs.get("job_id"),
            out_ref=obs.get("output_ref"),
            out_name=obs.get("output_name"),
            json_cache=json_cache,
        )
        # Also inspect any artifact cited via `source_edges` if `output_ref` was omitted (prevents bypassing verified-job UNASSESSED/CONTRADICTED via source_edges!)
        if not obs.get("output_ref") and not obs.get("job_id") and obs.get("source_edges"):
            for ed in obs.get("source_edges") or ():
                if not isinstance(ed, Mapping) or not ed.get("ref"):
                    continue
                erun = str(ed.get("origin_run") or obs["run_id"])
                est, etier = _inspect_job_output(
                    store_by_run.get(erun, store),
                    art_by_run.get(erun, artifacts),
                    erun,
                    job_id=None,
                    out_ref=str(ed["ref"]),
                    out_name=None,
                    json_cache=json_cache,
                )
                if est == "CONTRADICTED":
                    sci_st, tier = "CONTRADICTED", "INDEPENDENTLY_VERIFIED"
                    break
                if est == "UNASSESSED":
                    sci_st, tier = "UNASSESSED", "UNASSESSED"
                elif est == "VERIFIED" and sci_st == "EXPLORATORY":
                    sci_st, tier = "VERIFIED", etier
        if obs.get("verdict") == "CONTRADICTED" or sci_st == "CONTRADICTED":
            contradicted_obs.append({**obs, "scientific_status": "CONTRADICTED", "verification_tier": tier})
            if normalize_relation(obs.get("relation")) != "context":
                for hid in set(obs.get("hypothesis_ids") or ()) | set(obs.get("supports") or ()) | set(obs.get("refutes") or ()):
                    refuting_by_hyp.setdefault(str(hid), []).append(obs["observation_id"])
            continue
        if obs.get("verdict") == "UNASSESSED" or sci_st == "UNASSESSED":
            unassessed_obs.append({**obs, "scientific_status": "UNASSESSED", "verification_tier": "UNASSESSED"})
            continue
        enriched = {**obs, "scientific_status": sci_st, "verification_tier": tier}
        valid_obs.append(enriched)
        # Resolve refutations first so an obs failing H's prediction NEVER also endorses H!
        obs_refutes_h: set[str] = set()
        for hid in obs.get("refutes") or ():
            shid = str(hid)
            obs_refutes_h.add(shid)
            if obs["observation_id"] not in refuting_by_hyp.get(shid, ()):
                refuting_by_hyp.setdefault(shid, []).append(obs["observation_id"])
        for hid in dict.fromkeys([*(obs.get("hypothesis_ids") or ()), *(obs.get("supports") or ())]):
            shid = str(hid)
            h = iss["hypotheses"].get(shid)
            if h and obs["observation_id"] in h["refuting_obs"]:
                obs_refutes_h.add(shid)
                if obs["observation_id"] not in refuting_by_hyp.get(shid, ()):
                    refuting_by_hyp.setdefault(shid, []).append(obs["observation_id"])
        # Per-hypothesis support (discriminating obs supporting A & refuting B cleanly supports A; self-conflicting obs does NOT!)
        for hid in obs.get("supports") or ():
            shid = str(hid)
            if shid not in obs_refutes_h and enriched not in valid_supporting_by_hyp.get(shid, ()):
                valid_supporting_by_hyp.setdefault(shid, []).append(enriched)
        for hid in obs.get("hypothesis_ids") or ():
            shid = str(hid)
            h = iss["hypotheses"].get(shid)
            if h and obs["observation_id"] in h["supporting_obs"] and shid not in obs_refutes_h:
                if enriched not in valid_supporting_by_hyp.get(shid, ()):
                    valid_supporting_by_hyp.setdefault(shid, []).append(enriched)

    # Audit directly cited refs
    cited_evidence: list[dict[str, Any]] = []
    for ref in refs:
        try:
            art = artifacts.verify(ref, run_id=run_id)
        except Exception as exc:
            blockers.append({"code": "cited_ref_invalid", "ref": ref, "detail": str(exc)})
            continue
        rstat, rreasons = resolve_retraction([{"origin_run": run_id, "ref": ref}], retracted_sources, retracted_refs, derived_parents, derived_row_parents=derived_row_parents)
        sci_st, tier = _inspect_job_output(store, artifacts, run_id, job_id=None, out_ref=ref, out_name=None, json_cache=json_cache)
        is_raw = _is_raw_input_artifact(store, artifacts, run_id, ref)
        cited_evidence.append({
            "ref": ref, "sha256": art.sha256, "retraction_status": rstat, "retracted_sources": rreasons,
            "scientific_status": sci_st, "verification_tier": tier, "is_raw_input": is_raw,
        })

    # Smart honest default verdict: strictly separate supporting, refuting, and neutral/context observations!
    all_supporting_ids = {o["observation_id"] for obs_list in valid_supporting_by_hyp.values() for o in obs_list}
    all_refuting_ids = {oid for oids in refuting_by_hyp.values() for oid in oids}
    supporting_valid_obs = [
        o for o in valid_obs
        if (o["observation_id"] in all_supporting_ids)
        or (normalize_relation(o.get("relation")) == "supports" and o["observation_id"] not in all_refuting_ids and not o.get("refutes"))
    ]
    supporting_id_set = {o["observation_id"] for o in supporting_valid_obs}
    refuting_only_obs = [
        o for o in valid_obs
        if o["observation_id"] not in supporting_id_set
        and (o["observation_id"] in all_refuting_ids or bool(o.get("refutes")) or normalize_relation(o.get("relation")) == "refutes")
    ]
    refuting_only_id_set = {o["observation_id"] for o in refuting_only_obs}
    neutral_valid_obs = [
        o for o in valid_obs
        if o["observation_id"] not in supporting_id_set and o["observation_id"] not in refuting_only_id_set
    ]

    has_positive_obs = bool(supporting_valid_obs)
    has_any_support = has_positive_obs or any(
        not c.get("is_raw_input") and c["retraction_status"] == "VALID" and c["scientific_status"] in ("VERIFIED", "EXPLORATORY")
        for c in cited_evidence
    )
    eff_verdict = claim_verdict
    if eff_verdict is None:
        if claimed_hypothesis_ids:
            eff_verdict = "SUPPORTED"
        elif has_any_support:
            all_ver = all(o["verification_tier"] == "INDEPENDENTLY_VERIFIED" for o in supporting_valid_obs) and bool(supporting_valid_obs)
            eff_verdict = "SUPPORTED" if all_ver else "EXPLORATORY"
        elif refuting_by_hyp or any(normalize_relation(o.get("relation")) != "context" for o in contradicted_obs):
            eff_verdict = "REFUTED"
        else:
            eff_verdict = "INCONCLUSIVE"

    # Enforce ONLY the 3 indisputable scientific falsehood rules (zero prose regexes, zero blocking exploratory scripts!)
    if eff_verdict == "SUPPORTED":
        if not has_any_support:
            blockers.append({"code": "no_valid_supporting_evidence", "detail": "affirmative SUPPORTED requires at least one valid supporting observation or artifact"})
        for ce in cited_evidence:
            if ce["retraction_status"] == "RETRACTED":
                blockers.append({"code": "cited_ref_retracted", "ref": ce["ref"], "sources": ce["retracted_sources"]})
            elif ce["retraction_status"] == "UNASSESSED":
                blockers.append({"code": "cited_ref_unassessed", "ref": ce["ref"], "sources": ce["retracted_sources"]})
            elif ce["scientific_status"] == "CONTRADICTED":
                blockers.append({"code": "cited_ref_contradicted", "ref": ce["ref"]})
            elif ce["scientific_status"] == "UNASSESSED":
                blockers.append({"code": "cited_ref_unassessed", "ref": ce["ref"]})
        for hid in claimed_hypothesis_ids:
            sup = valid_supporting_by_hyp.get(str(hid)) or []
            if not sup:
                blockers.append({"code": "claimed_hypothesis_unsupported", "hypothesis_id": str(hid)})
            elif require_verified and not any(o["verification_tier"] == "INDEPENDENTLY_VERIFIED" for o in sup):
                blockers.append({"code": "claimed_hypothesis_not_independently_verified", "hypothesis_id": str(hid)})
        if require_verified:
            has_indep = any(o["verification_tier"] == "INDEPENDENTLY_VERIFIED" for o in supporting_valid_obs) or any(
                c["retraction_status"] == "VALID" and c["verification_tier"] == "INDEPENDENTLY_VERIFIED" for c in cited_evidence
            )
            if not has_indep:
                blockers.append({"code": "independent_verification_required"})

    # Determine overall verification tier honestly
    tiers = {o["verification_tier"] for o in valid_obs} | {
        c["verification_tier"] for c in cited_evidence if not c.get("is_raw_input") and c["retraction_status"] == "VALID"
    }
    if "INDEPENDENTLY_VERIFIED" in tiers and tiers == {"INDEPENDENTLY_VERIFIED"}:
        overall_tier = "INDEPENDENTLY_VERIFIED"
    elif tiers:
        overall_tier = "MIXED_VERIFIED_AND_EXPLORATORY" if "INDEPENDENTLY_VERIFIED" in tiers else "EXPLORATORY_REPRODUCIBLE"
    else:
        overall_tier = "NONE"

    if blockers:
        return {
            "sealed": False, "status": "BLOCKED", "issue": issue, "claim_verdict": eff_verdict,
            "verification_tier": overall_tier, "blockers": blockers,
            "valid_observations": [o["observation_id"] for o in valid_obs],
            "retracted_observations": [o["observation_id"] for o in retracted_obs],
            "contradicted_observations": [o["observation_id"] for o in contradicted_obs],
            "unassessed_observations": [o["observation_id"] for o in unassessed_obs],
        }
    contested_hyps = sorted(h for h, sup in valid_supporting_by_hyp.items() if sup and refuting_by_hyp.get(h))
    endorsed = (
        sorted(
            {str(h) for h in claimed_hypothesis_ids if valid_supporting_by_hyp.get(str(h))}
            if claimed_hypothesis_ids
            else {h for h, sup in valid_supporting_by_hyp.items() if sup and not refuting_by_hyp.get(h)}
        )
        if eff_verdict in ("SUPPORTED", "EXPLORATORY")
        else []
    )
    post_hoc_flts = [f for f in iss["filters"] if f.get("effective_post_hoc")]
    appendix_lines = [
        "\n\n---\n## Auto-Audited Evidence Summary (GX v3)",
        f"- **Issue**: `{issue}` | **Verdict**: `{eff_verdict}` | **Verification Tier**: `{overall_tier}`",
        f"- **Endorsed Hypotheses**: `{endorsed}`",
        f"- **Valid Supporting Observations ({len(supporting_valid_obs)})**: `{[o['observation_id'] for o in supporting_valid_obs]}`",
        *([f"- **Contested Hypotheses (Both Supporting & Refuting Evidence)**: `{contested_hyps}`"] if contested_hyps else []),
        *([f"- **Valid Refuting Observations ({len(refuting_only_obs)})**: `{[o['observation_id'] for o in refuting_only_obs]}`"] if refuting_only_obs else []),
        *([f"- **Valid Neutral / Context Observations ({len(neutral_valid_obs)})**: `{[o['observation_id'] for o in neutral_valid_obs]}`"] if neutral_valid_obs else []),
        *([f"- **Refuting / Discriminating Counterevidence**: `{dict(sorted(refuting_by_hyp.items()))}`"] if refuting_by_hyp else []),
        *([f"- **Excluded Retracted Observations ({len(retracted_obs)})**: `{[o['observation_id'] for o in retracted_obs]}`"] if retracted_obs else []),
        *([f"- **Post-Hoc Filter Shifts**: `{[f.get('criteria_version') for f in post_hoc_flts]}`"] if post_hoc_flts else []),
    ]
    rendered = report.rstrip() + "\n" + "\n".join(appendix_lines) + "\n"
    evidence_table = {
        "schema": "gx.v3.evidence_table/1", "issue": issue, "claim_verdict": eff_verdict,
        "verification_tier": overall_tier, "endorsed_hypotheses": endorsed, "contested_hypotheses": contested_hyps,
        "valid_observations": [o["observation_id"] for o in valid_obs],
        "valid_supporting_observations": [o["observation_id"] for o in supporting_valid_obs],
        "valid_refuting_observations": [o["observation_id"] for o in refuting_only_obs],
        "valid_neutral_observations": [o["observation_id"] for o in neutral_valid_obs],
        "refuting_by_hypothesis": dict(sorted(refuting_by_hyp.items())),
        "retracted_observations": [o["observation_id"] for o in retracted_obs],
        "contradicted_observations": [o["observation_id"] for o in contradicted_obs],
        "unassessed_observations": [o["observation_id"] for o in unassessed_obs],
        "cited_evidence": cited_evidence, "post_hoc_filters": [f.get("criteria_version") for f in post_hoc_flts],
    }
    provenance_doc = build_run_provenance(
        store, artifacts, run_id,
        override_run_status="COMPLETED" if (final and actor == "lead") else None,
        _json_cache=json_cache,
    )
    # Collect ALL effective evidence dependencies (supporting, refuting, bare job_id, row-level & cited refs)
    # so downstream linked Runs citing this report/evidence/provenance inherit every retraction accurately!
    milestone_parent_edges: list[dict[str, Any]] = []
    seen_m_edges: set[tuple[str, str, str, str]] = set()
    def _add_m_edge(orun: str, mref: str, msid: str = "", mrow: str = "") -> None:
        key = (orun, msid, mref, mrow)
        if (mref or msid) and key not in seen_m_edges:
            seen_m_edges.add(key)
            ed_m: dict[str, Any] = {"origin_run": orun}
            if msid:
                ed_m["source_id"] = msid
            if mref:
                ed_m["ref"] = mref
            if mrow:
                ed_m["row_id"] = mrow
            milestone_parent_edges.append(ed_m)
    # Include valid observations AND decision-contributing contradicted observations; preserve named-output specificity!
    effective_dep_obs = [*valid_obs, *(co for co in contradicted_obs if normalize_relation(co.get("relation")) != "context")]
    for o in effective_dep_obs:
        orow_id = str(o.get("row_id") or "")
        if o.get("output_ref"):
            _add_m_edge(str(o.get("output_origin_run") or o["run_id"]), str(o["output_ref"]), mrow=orow_id)
        elif o.get("job_id"):
            jrow_m = store.conn.execute("SELECT run_id FROM jobs WHERE job_id=?", (str(o["job_id"]),)).fetchone()
            jrun_m = str(jrow_m["run_id"]) if jrow_m else o["run_id"]
            if o.get("output_name"):
                _add_m_edge(jrun_m, f"job:{o['job_id']}:{o['output_name']}", mrow=orow_id)
            else:
                _add_m_edge(jrun_m, f"job:{o['job_id']}", mrow=orow_id)
        for ed in o.get("source_edges") or ():
            if isinstance(ed, Mapping) and (ed.get("ref") or ed.get("source_id")):
                _add_m_edge(str(ed.get("origin_run") or o["run_id"]), str(ed.get("ref") or ""), str(ed.get("source_id") or ""), str(ed.get("row_id") or orow_id))
    for ce in cited_evidence:
        if ce.get("ref"):
            _add_m_edge(run_id, str(ce["ref"]))

    rep_blob = artifacts.prepare_bytes(rendered.encode("utf-8"))
    et_blob = artifacts.prepare_bytes(strict_json_dumps(evidence_table).encode("utf-8"))
    prov_blob = artifacts.prepare_bytes(strict_json_dumps(provenance_doc).encode("utf-8"))
    with store.tx():
        cached_tx = _lookup_cached_publish(store, run_id, eff_op, req_sha, heads_sha, final=final, actor=actor)
        if cached_tx is not None:
            return cached_tx
        if final and actor == "lead" and store.get_run(run_id)["status"] != "ACTIVE":
            return {"sealed": False, "status": "BLOCKED", "issue": issue, "claim_verdict": eff_verdict, "verification_tier": overall_tier, "blockers": [{"code": "run_already_completed", "run_id": run_id}]}
        if not has_concurrent_evidence_change(store, run_heads):
            rep_art = artifacts.register_prepared(run_id, rep_blob, media_type="text/markdown", object_type="gx.milestone_report/1", origin_ref=f"publish:{issue}")
            et_art = artifacts.register_prepared(run_id, et_blob, media_type="application/json", object_type="gx.v3.evidence_table/1", origin_ref=f"publish:{issue}")
            prov_art = artifacts.register_prepared(run_id, prov_blob, media_type="application/json", object_type="gx.v3.provenance/1", origin_ref=f"publish:{issue}")
            if milestone_parent_edges:
                for mart in (rep_art, et_art, prov_art):
                    store.append(
                        run_id, "source.derived", "engine",
                        {"origin_run": run_id, "ref": mart.ref, "parent_edges": milestone_parent_edges, "milestone_artifact": True},
                        subject_id=mart.ref,
                    )
            eid = store.append(
                run_id,
                "milestone.sealed",
                actor,
                {
                    "issue": issue, "final": bool(final), "claim_verdict": eff_verdict,
                    "verification_tier": overall_tier, "report_ref": rep_art.ref,
                    "evidence_table_ref": et_art.ref, "provenance_ref": prov_art.ref, "refs": list(refs),
                    "endorsed_hypotheses": endorsed,
                },
                subject_id=rep_art.ref,
            )
            if final and actor == "lead":
                store.conn.execute("UPDATE runs SET status='COMPLETED' WHERE run_id=? AND status='ACTIVE'", (run_id,))
            res = {
                "sealed": True,
                "status": "SEALED",
                "event_id": eid,
                "issue": issue,
                "final": bool(final),
                "claim_verdict": eff_verdict,
                "verification_tier": overall_tier,
                "report_ref": rep_art.ref,
                "evidence_table_ref": et_art.ref,
                "provenance_ref": prov_art.ref,
                "endorsed_hypotheses": endorsed,
                "rendered_report": rendered,
                "valid_observations": evidence_table["valid_observations"],
                "retracted_observations": evidence_table["retracted_observations"],
                "evidence_table": evidence_table,
                "_heads_sha": heads_sha,
            }
            store.conn.execute(
                "INSERT OR REPLACE INTO idempotency (run_id, op_id, request_sha, response_json) VALUES (?, ?, ?, ?)",
                (run_id, eff_op, req_sha, strict_json_dumps(res)),
            )
            return res
    # Concurrent retraction detected inside write lock -> re-evaluate from scratch!
    return publish_milestone(
        store, artifacts, run_id,
        issue=issue, report=report, refs=refs, actor=actor, final=final,
        claim_verdict=claim_verdict, claimed_hypothesis_ids=claimed_hypothesis_ids,
        require_verified=require_verified, op_id=op_id,
        related_stores=related_stores, related_artifacts=related_artifacts,
    )
