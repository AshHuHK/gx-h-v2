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

from collections import deque
from collections.abc import Iterable, Mapping, Sequence
import math
from pathlib import Path
import sqlite3
from typing import Any

from ..errors import IdempotencyConflict, SchemaInvalid
from ..v2.artifacts import ArtifactStore
from ..v2.store import Store, canonical_sha256, strict_json_dumps, strict_json_loads

VALID_VERDICTS = frozenset({"SUPPORTED", "REFUTED", "INCONCLUSIVE", "NEGATIVE", "EXPLORATORY"})
_OBS_RESERVED_KEYS = frozenset({"retraction_status", "retracted_sources", "scientific_status", "verification_tier"})


def normalize_relation(raw: Any) -> str | None:
    if raw is None: return None
    s = str(raw).strip().lower()
    return ("supports" if s in ("support", "supports", "supporting") else "refutes" if s in ("refute", "refutes", "refuting", "contradict", "contradicts") else "context" if s in ("context", "background", "neutral", "info") else "unclassified" if s in ("unclassified", "none", "clear") else None)


def decode_retraction_graph(board: Mapping[str, Any]) -> tuple[set[tuple[str, str]], set[tuple[str, str]], dict[tuple[str, str], list[dict[str, Any]]], dict[tuple[str, str, str], list[dict[str, Any]]]]:
    return (
        {tuple(s.split("::", 1)) for s in board.get("retracted_sources") or ()},
        {tuple(s.split("::", 1)) for s in board.get("retracted_refs") or ()},
        {tuple(k.split("::", 1)): v for k, v in (board.get("derived_parents") or {}).items()},
        {tuple(k.split("::", 2)): v for k, v in (board.get("derived_row_parents") or {}).items()},
    )


def _check_ext_head_changed(ext_key: str, old_head: int, *, kinds_sql: str) -> bool:
    """Fail-closed check whether an external SQLite run (`ext:<db>::<run_id>[::<item>]`) gained new events or disappeared."""
    parts = ext_key[4:].split("::")
    if len(parts) < 2 or int(old_head) == -1: return True
    db_p, rr, eff_old = Path(parts[0]), parts[1], (-(int(old_head) + 2) if int(old_head) <= -2 else int(old_head))
    if not db_p.is_file(): return True
    ro: sqlite3.Connection | None = None
    try:
        ro = sqlite3.connect(f"file:{db_p}?mode=ro", uri=True, timeout=5.0)
        ro.row_factory = sqlite3.Row
        row_h = ro.execute(f"SELECT MAX(event_id) AS mx FROM events WHERE run_id=? AND kind IN ({kinds_sql})", (rr,)).fetchone()
        return bool(row_h and row_h["mx"] is not None and int(row_h["mx"]) > eff_old)
    except Exception:
        return True
    finally:
        if ro is not None: ro.close()


def _has_concurrent_events(store: Store, run_heads: Mapping[str, int], kinds_sql: str) -> bool:
    for rr_k, old_head in run_heads.items():
        if rr_k.startswith("ext:"):
            if _check_ext_head_changed(rr_k, int(old_head), kinds_sql=kinds_sql):
                return True
            continue
        row_h = store.conn.execute(f"SELECT MAX(event_id) AS mx FROM events WHERE run_id=? AND kind IN ({kinds_sql})", (rr_k,)).fetchone()
        if row_h and row_h["mx"] is not None and int(row_h["mx"]) > int(old_head):
            return True
    return False


def has_concurrent_retraction(store: Store, run_heads: Mapping[str, int]) -> bool:
    return _has_concurrent_events(store, run_heads, "'source.retracted'")


def has_concurrent_evidence_change(store: Store, run_heads: Mapping[str, int]) -> bool:
    return _has_concurrent_events(store, run_heads, "'source.retracted', 'observation.recorded', 'hypothesis.noted', 'filter.applied'")


# Case-sensitive biological/physical units (`nM` = nanomolar != `nm` = nanometer; `mWh` != `MWh`!)
_UNIT_FACTORS_EXACT: dict[str, tuple[str, float]] = {
    "mWh": ("energy_kwh", 1e-6), "Wh": ("energy_kwh", 1e-3), "kWh": ("energy_kwh", 1.0), "MWh": ("energy_kwh", 1e3),
    "J": ("energy_kwh", 1.0 / 3_600_000.0), "kJ": ("energy_kwh", 1.0 / 3_600.0),
    "fM": ("conc_nm", 1e-6), "pM": ("conc_nm", 1e-3), "nM": ("conc_nm", 1.0),
    "uM": ("conc_nm", 1e3), "µM": ("conc_nm", 1e3), "μM": ("conc_nm", 1e3), "mM": ("conc_nm", 1e6), "M": ("conc_nm", 1e9),
    "A": ("length_a", 1.0), "Å": ("length_a", 1.0), "angstrom": ("length_a", 1.0), "nm": ("length_a", 10.0),
    "um": ("length_a", 1e4), "µm": ("length_a", 1e4), "μm": ("length_a", 1e4), "mm": ("length_a", 1e7),
    "s": ("time_s", 1.0), "ms": ("time_s", 1e-3), "min": ("time_s", 60.0), "h": ("time_s", 3600.0),
    "kcal/mol": ("energy_kcal", 1.0), "kJ/mol": ("energy_kcal", 1.0 / 4.184),
}
_UNIT_FACTORS_CI: dict[str, tuple[str, float]] = {
    "kwh": ("energy_kwh", 1.0), "wh": ("energy_kwh", 1e-3), "kj": ("energy_kwh", 1.0 / 3_600.0), "j": ("energy_kwh", 1.0 / 3_600_000.0),
    "angstrom": ("length_a", 1.0), "angstroms": ("length_a", 1.0), "kcal/mol": ("energy_kcal", 1.0), "kj/mol": ("energy_kcal", 1.0 / 4.184),
    "sec": ("time_s", 1.0), "seconds": ("time_s", 1.0), "minutes": ("time_s", 60.0), "hours": ("time_s", 3600.0),
}
_AMBIGUOUS_UNITS = frozenset({"m", "nm", "nM", "mM", "mm", "M", "MWh", "mWh", "pM", "pm", "uM", "um", "fM", "fm"})


def _lookup_unit(unit: str | None) -> tuple[str, float] | None:
    u = (unit or "").strip()
    if not u:
        return None
    if u in _UNIT_FACTORS_EXACT:
        return _UNIT_FACTORS_EXACT[u]
    return None if u in _AMBIGUOUS_UNITS else _UNIT_FACTORS_CI.get(u.lower())


def convert_unit(value: float, from_unit: str | None, to_unit: str | None, *, strict_missing: bool = False) -> tuple[float | None, bool]:
    fu, tu = (from_unit or "").strip(), (to_unit or "").strip()
    if strict_missing and bool(fu) != bool(tu):
        return None, False
    if not fu or not tu or fu == tu:
        return float(value), True
    fi, ti = _lookup_unit(fu), _lookup_unit(tu)
    return (None, False) if (fi is None or ti is None or fi[0] != ti[0]) else (float(value) * (fi[1] / ti[1]), True)


_DIRECTION_OPS: dict[str, Any] = {
    "le": lambda v, t: v <= t, "<=": lambda v, t: v <= t, "nonpositive": lambda v, t: v <= t, "non_positive": lambda v, t: v <= t, "non-positive": lambda v, t: v <= t, "at_most": lambda v, t: v <= t,
    "lt": lambda v, t: v < t, "<": lambda v, t: v < t, "negative": lambda v, t: v < t, "less": lambda v, t: v < t, "lower": lambda v, t: v < t, "below": lambda v, t: v < t, "decrease": lambda v, t: v < t,
    "ge": lambda v, t: v >= t, ">=": lambda v, t: v >= t, "nonnegative": lambda v, t: v >= t, "non_negative": lambda v, t: v >= t, "non-negative": lambda v, t: v >= t, "at_least": lambda v, t: v >= t,
    "gt": lambda v, t: v > t, ">": lambda v, t: v > t, "positive": lambda v, t: v > t, "greater": lambda v, t: v > t, "higher": lambda v, t: v > t, "above": lambda v, t: v > t, "increase": lambda v, t: v > t,
    "eq": lambda v, t: v == t, "==": lambda v, t: v == t, "=": lambda v, t: v == t,
    "abs_le": lambda v, t: abs(v) <= t, "abs_lt": lambda v, t: abs(v) < t, "abs_ge": lambda v, t: abs(v) >= t, "abs_gt": lambda v, t: abs(v) > t,
}


def _compare_optional(val: float, direction: Any, threshold: float) -> bool | None:
    """Compare numeric value against threshold; return None when direction is missing or qualitative (closes F2)."""
    ds = str(direction or "").strip().lower()
    if not ds:
        return None
    fn = _DIRECTION_OPS.get(ds)
    return bool(fn(val, threshold)) if fn is not None else None


def _compare(val: float, direction: str, threshold: float) -> bool:
    res = _compare_optional(val, direction, threshold)
    if res is None:
        raise SchemaInvalid(f"unsupported comparison direction: {direction!r}")
    return res


_EXCLUDED_ROW_STATUSES = frozenset({"FAILED", "RETRACTED", "UNASSESSED", "INELIGIBLE", "ERROR", "REJECTED"})


def _is_truthy_flag(v: Any) -> bool:
    return v if isinstance(v, bool) else ((v != 0 and math.isfinite(float(v))) if isinstance(v, (int, float)) else (isinstance(v, str) and v.strip().lower() in ("true", "1", "yes", "y")))


def _is_falsy_flag(v: Any) -> bool:
    return (not v) if isinstance(v, bool) else ((v == 0) if isinstance(v, (int, float)) else (isinstance(v, str) and v.strip().lower() in ("false", "0", "no", "n")))


def run_post_filter(
    rows: Sequence[Mapping[str, Any]], *, criteria_version: str, metric: str, threshold: float,
    direction: str = "le", id_field: str = "id", missing_rule: str = "exclude",
    post_hoc: bool = False, prior_criteria_version: str | None = None,
) -> dict[str, Any]:
    """Deterministic 0-GPU OpenDDE-style post_filter keeping full denominator visible and excluding failed/retracted rows."""
    thr = float(threshold)
    if not math.isfinite(thr):
        raise SchemaInvalid(f"post_filter threshold must be finite, got {threshold!r}")
    passed, failed, missing, invalid, excluded = [], [], [], [], []
    for r in rows:
        rid = str(r.get(id_field, ""))
        row_status = str(r.get("status") or "").strip().upper()
        if _is_truthy_flag(r.get("retracted")) or _is_falsy_flag(r.get("eligible")) or row_status in _EXCLUDED_ROW_STATUSES:
            excluded.append(rid)
            continue
        v = r.get(metric)
        if v is None or (isinstance(v, str) and v.strip() == ""):
            missing.append(rid)
            if missing_rule == "include":
                passed.append(rid)
            continue
        if isinstance(v, bool):
            invalid.append(rid)
            continue
        try:
            fv = float(v)
        except (TypeError, ValueError):
            invalid.append(rid)
            continue
        if math.isnan(fv):
            missing.append(rid)
            if missing_rule == "include":
                passed.append(rid)
            continue
        if not math.isfinite(fv):
            invalid.append(rid)
            continue
        (passed if _compare(fv, direction, thr) else failed).append(rid)
    return {
        "criteria_version": criteria_version, "prior_criteria_version": prior_criteria_version,
        "metric": metric, "threshold": thr, "direction": direction, "id_field": id_field,
        "missing_rule": missing_rule, "post_hoc": bool(post_hoc), "total_count": len(rows),
        "passed_ids": passed, "failed_ids": failed, "missing_ids": missing, "invalid_ids": invalid, "excluded_ids": excluded,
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
    edges: Sequence[Mapping[str, Any]], retracted_sources: set[tuple[str, str]], retracted_refs: set[tuple[str, str]],
    derived_parents: Mapping[tuple[str, str], list[dict[str, Any]]], *,
    derived_row_parents: Mapping[tuple[str, str, str], list[dict[str, Any]]] | None = None, lineage_missing: bool = False,
) -> tuple[str, list[str]]:
    """Trace provenance edges by (origin_run, source_id, ref, row_id?) — NEVER by physical SHA!"""
    if lineage_missing:
        return "UNASSESSED", ["lineage_manifest_missing_or_corrupt"]
    if not edges:
        return "VALID", []
    visited: set[tuple[str, str, str, str]] = set()
    queue: deque[dict[str, Any]] = deque(dict(e) for e in edges)
    reasons: list[str] = []
    unverified = False
    while queue:
        e = queue.popleft()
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
        # Traverse BOTH common parents AND row-specific parents (fail closed on unknown row_id in row-tracked tables; closes F8 & P0-06!)
        if orun and ref:
            if rid and derived_row_parents:
                if (orun, ref, rid) in derived_row_parents:
                    queue.extend(derived_row_parents[(orun, ref, rid)])
                elif any(r_run == orun and r_ref == ref for (r_run, r_ref, _) in derived_row_parents):
                    unverified = True
                    reasons.append(f"unknown_row_id:{orun}::{ref}::{rid}")
            if derived_parents.get((orun, ref)):
                queue.extend(derived_parents[(orun, ref)])
            if not rid and derived_row_parents:
                for (r_run, r_ref, _r_id), r_pars in derived_row_parents.items():
                    if r_run == orun and r_ref == ref:
                        queue.extend(r_pars)
    if reasons and not unverified:
        return "RETRACTED", sorted(set(reasons))
    if unverified:
        real_r = [r for r in reasons if not r.startswith(("corrupt_edge:", "unknown_row_id:"))]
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
    subagents: dict[str, dict[str, Any]] = {}
    last_msg_by_ctx: dict[tuple[str, str, str], dict[str, Any]] = {}
    last_hyp_by_ctx: dict[tuple[str, str, str], dict[str, Any]] = {}

    def _iss(name: str) -> dict[str, Any]:
        k = name or "default"
        if k not in issues:
            issues[k] = {"issue": k, "hypotheses": {}, "observations": {}, "filters": [], "refolds": [], "adoptions": [], "propagated_insights": []}
        return issues[k]

    def _hyp(iss: dict[str, Any], hid: str, eid: int, text: str = "", parent: str | None = None) -> dict[str, Any]:
        if hid not in iss["hypotheses"]:
            iss["hypotheses"][hid] = {
                "id": hid, "parent": parent, "text": text, "predictions": [],
                "supporting_obs": [], "refuting_obs": [], "retracted_supporting_obs": [],
                "status": "OPEN", "explicit_status": None, "lessons": [], "checkpoint": None,
                "failure_kind": None, "reopened_by_retraction": False, "reopen_candidate": False,
                "source_event": eid, "last_event": eid,
            }
        elif parent and not iss["hypotheses"][hid].get("parent"):
            iss["hypotheses"][hid]["parent"] = parent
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
            sender = str(p.get("from") or ev.get("actor") or "")
            dest = str(p.get("to") or "").lower()
            if dest == "board":
                board_notes.append({
                    "event_id": eid, "from": sender, "issue": str(p.get("issue") or "default"),
                    "text": str(p.get("text") or "")[:400], "refs": list(p.get("refs") or ()),
                })
            if sender and sender.lower() not in ("lead", "pi", "host", "engine") and dest in ("lead", "all", "board"):
                srec = subagents.setdefault(sender, {"seat_id": sender, "blind": False, "status": "ACTIVE", "opened_event_id": 0, "replies": []})
                cur_open = int(srec.get("opened_event_id") or 0)
                p_open = p.get("opened_event_id")
                if p_open is None or cur_open <= 0 or int(p_open) == cur_open:
                    srec["replies"].append({"event_id": eid, "to": dest, "text": str(p.get("text") or "")[:1200], "refs": list(p.get("refs") or ())})
        elif kind in ("subagent.spawned", "module.opened"):
            sid = str(p.get("seat_id") or p.get("module_id") or ev.get("subject_id") or "")
            if sid:
                prev_s = subagents.get(sid) or {}
                prev_all = [*list(prev_s.get("prior_replies") or ()), *list(prev_s.get("replies") or ())]
                is_res = p.get("session_mode") == "resume"
                subagents[sid] = {
                    "seat_id": sid, "blind": bool(p.get("blind") or prev_s.get("blind")), "status": "RUNNING",
                    "question": str(p.get("question") or "")[:300], "opened_event_id": eid,
                    "replies": prev_all if is_res else [],
                    **({"prior_replies": prev_all} if (prev_all and not is_res) else {}),
                    **({"base_checkpoint": p.get("base_checkpoint"), "work_dir": p.get("work_dir")} if p.get("base_checkpoint") or p.get("work_dir") else {}),
                }
        elif kind == "subagent.completed":
            sid = str(p.get("seat_id") or ev.get("subject_id") or "")
            if sid:
                srec = subagents.setdefault(sid, {"seat_id": sid, "opened_event_id": 0, "replies": []})
                cur_open = int(srec.get("opened_event_id") or 0)
                p_open = p.get("opened_event_id")
                gen_ok = (int(p_open) == cur_open) if (p_open is not None and cur_open > 0) else (eid > cur_open)
                if gen_ok:
                    srec.update({
                        "blind": bool(p.get("blind") or srec.get("blind")),
                        "status": "COMPLETED" if not p.get("error") and int(p.get("returncode") or 0) == 0 else "FAILED",
                        "completed_event_id": eid, "returncode": p.get("returncode"), "error": p.get("error"),
                        "output_tail": str(p.get("output_tail") or "")[:800],
                        **({"exit_checkpoint": p.get("exit_checkpoint"), "changed_files": p.get("changed_files")} if p.get("exit_checkpoint") else {}),
                        **({"codex_thread_id": p.get("codex_thread_id")} if p.get("codex_thread_id") else {}),
                    })
        elif kind == "hypothesis.noted":
            iss = _iss(str(p.get("issue") or "default"))
            hid = str(p.get("id") or f"hyp:{eid}")
            h = _hyp(iss, hid, eid, text=str(p.get("text") or ""), parent=(str(p["parent"]) if p.get("parent") else None))
            h["last_event"] = eid
            if p.get("text") and not h["text"]:
                h["text"] = str(p["text"])
            if p.get("checkpoint"):
                h["checkpoint"] = str(p["checkpoint"])
            if p.get("failure_kind"):
                h["failure_kind"] = str(p["failure_kind"])
            rel_low = str(p.get("relation") or "").strip().lower()
            st_map = {"prune": "DEAD_END", "dead_end": "DEAD_END", "falsified": "FALSIFIED", "superseded": "SUPERSEDED", "leading": "LEADING", "parked": "PARKED"}
            raw_st = str(p.get("status") or st_map.get(rel_low) or "").strip().upper()
            if raw_st in ("OPEN", "LEADING", "PARKED", "DEAD_END", "FALSIFIED", "SUPERSEDED"):
                h["explicit_status"] = raw_st
                if raw_st in ("DEAD_END", "FALSIFIED") and not h.get("failure_kind"):
                    h["failure_kind"] = "scientific_negative"
            lesson_txt = str(p.get("insight") or p.get("lesson") or (p.get("text") if rel_low in ("insight", "propagate", "prune", "dead_end", "falsified") else "") or "").strip()
            if lesson_txt:
                l_ent = {"event_id": eid, "text": lesson_txt[:200], "refs": list(p.get("refs") or ())}
                h["lessons"].append(l_ent)
                if rel_low in ("insight", "propagate") or p.get("propagate_to"):
                    iss["propagated_insights"].append({"hypothesis_id": hid, "parent": h.get("parent"), "target": str(p.get("propagate_to") or "root"), **l_ent})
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
            rec = {**(prev_rec or {}), **{ek: ev_v for ek, ev_v in p.items() if ek not in _OBS_RESERVED_KEYS}}
            prev_sup, prev_ref = list(rec.get("supports") or ()), list(rec.get("refutes") or ())
            new_norm_rel = normalize_relation(p.get("relation")) if ("relation" in p and p.get("relation") is not None) else None
            eff_sup = (
                list(p["supports"] or ()) if "supports" in p
                else ([] if (prev_rec is not None and new_norm_rel in ("context", "unclassified", "refutes"))
                      else ([x for x in prev_sup if str(x) not in {str(y) for y in p["refutes"]}] if (prev_rec is not None and p.get("refutes")) else prev_sup))
            )
            eff_ref = (
                list(p["refutes"] or ()) if "refutes" in p
                else ([] if (prev_rec is not None and new_norm_rel in ("context", "unclassified", "supports"))
                      else ([x for x in prev_ref if str(x) not in {str(y) for y in p["supports"]}] if (prev_rec is not None and p.get("supports")) else prev_ref))
            )
            rec.update({
                "observation_id": oid, "run_id": rid, "event_id": eid, "issue": iss["issue"],
                "hypothesis_ids": list(p["hypothesis_ids"] or ()) if "hypothesis_ids" in p else list(rec.get("hypothesis_ids") or ()),
                "supports": eff_sup, "refutes": eff_ref,
                **{fk: p.get(fk, rec.get(fk)) for fk in ("relation", "job_id", "output_name", "output_ref", "verdict", "metric", "value", "unit", "row_id")},
                "source_edges": [dict(e) for e in (p.get("source_edges") if "source_edges" in p else rec.get("source_edges") or ())],
                "lineage_missing": bool(p.get("lineage_missing", rec.get("lineage_missing", False))),
            })
            norm_rel = normalize_relation(rec.get("relation"))
            paired_hid: str | None = None
            if prev_rec is None and norm_rel is None and not rec["supports"] and not rec["refutes"] and not any(k in p for k in ("relation", "supports", "refutes", "hypothesis_ids")):
                ctx = (rid, str(ev.get("actor") or ""), iss["issue"])
                ph, pm = last_hyp_by_ctx.get(ctx), last_msg_by_ctx.get(ctx)
                if ph and pm and ph["event_id"] == eid - 1 and pm["event_id"] == eid - 2 and not str(ph["id"]).startswith("hyp:") and pm["text"] == ph["text"] and pm["refs"] == ph["refs"] and ph["refs"]:
                    ph_rel = normalize_relation(ph.get("relation"))
                    obs_refs = {str(e.get("ref") or "") for e in rec["source_edges"] if e.get("ref")}
                    if ph_rel in ("refutes", "context") and set(ph["refs"]) == obs_refs:
                        rec["relation"], norm_rel, paired_hid = ph_rel, ph_rel, str(ph["id"])
                        if paired_hid not in rec["hypothesis_ids"]:
                            rec["hypothesis_ids"].append(paired_hid)
            if norm_rel in ("supports", "refutes") and not rec["supports"] and not rec["refutes"] and rec["hypothesis_ids"]:
                rec[norm_rel] = [paired_hid] if paired_hid else list(rec["hypothesis_ids"])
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

    for iss in issues.values():
        for oid, obs in iss["observations"].items():
            eff_edges = [{**dict(e), **({"row_id": str(obs["row_id"])} if obs.get("row_id") and not e.get("row_id") else {})} for e in (obs.get("source_edges") or ())]
            if obs.get("output_ref"):
                out_edge = {"origin_run": str(obs.get("output_origin_run") or obs["run_id"]), "ref": str(obs["output_ref"]), **({"row_id": str(obs["row_id"])} if obs.get("row_id") else {})}
                if out_edge not in eff_edges:
                    eff_edges.append(out_edge)
            elif obs.get("job_id"):
                j_base = {"origin_run": obs["run_id"], "ref": f"job:{obs['job_id']}"}
                if obs.get("output_name"):
                    j_named = {"origin_run": obs["run_id"], "ref": f"job:{obs['job_id']}:{obs['output_name']}"}
                    if j_named not in eff_edges:
                        eff_edges.append(j_named)
                    if (obs["run_id"], j_named["ref"]) not in derived_parents and j_base not in eff_edges:
                        eff_edges.append(j_base)
                elif j_base not in eff_edges:
                    eff_edges.append(j_base)
            rstat, rreasons = resolve_retraction(eff_edges, retracted_sources, retracted_refs, derived_parents, derived_row_parents=derived_row_parents, lineage_missing=bool(obs.get("lineage_missing")))
            obs["retraction_status"], obs["retracted_sources"] = rstat, rreasons
            if rstat != "VALID":
                for hid in obs.get("supports") or ():
                    h = _hyp(iss, str(hid), int(obs["event_id"]))
                    if oid not in h["retracted_supporting_obs"]:
                        h["retracted_supporting_obs"].append(oid)
                continue
            for field_k, target_k in (("supports", "supporting_obs"), ("refutes", "refuting_obs")):
                for hid in obs.get(field_k) or ():
                    h = _hyp(iss, str(hid), int(obs["event_id"]))
                    if oid not in h[target_k]:
                        h[target_k].append(oid)
            if normalize_relation(obs.get("relation")) != "context" and obs.get("metric") is not None and isinstance(obs.get("value"), (int, float)) and not isinstance(obs.get("value"), bool):
                for hid in dict.fromkeys([*(obs.get("hypothesis_ids") or ()), *(obs.get("supports") or ())]):
                    h = _hyp(iss, str(hid), int(obs["event_id"]))
                    for pred in h["predictions"]:
                        if pred.get("metric") != obs["metric"] or pred.get("threshold") is None or int(obs["event_id"]) < int(pred.get("event_id", 0)):
                            continue
                        if (pred.get("scope") or "").strip() != (obs.get("scope") or "").strip():
                            continue
                        try:
                            thr = float(pred["threshold"])
                        except (TypeError, ValueError):
                            continue
                        if not math.isfinite(thr):
                            continue
                        cval, uok = convert_unit(float(obs["value"]), obs.get("unit"), pred.get("unit"), strict_missing=True)
                        ok = _compare_optional(cval, pred.get("direction"), thr) if (uok and cval is not None) else None
                        if ok is False:
                            if oid not in h["refuting_obs"]:
                                h["refuting_obs"].append(oid)
                            if oid in h["supporting_obs"]:
                                h["supporting_obs"].remove(oid)
                        elif ok is True and hid in (obs.get("supports") or ()) and oid not in h["supporting_obs"] and oid not in h["refuting_obs"]:
                            h["supporting_obs"].append(oid)
        earliest_flt: dict[str, dict[str, Any]] = {}
        for flt in iss["filters"]:
            m, prev = str(flt.get("metric") or ""), earliest_flt.get(str(flt.get("metric") or ""))
            eff_ph = bool(flt.get("post_hoc")) or (prev is not None and (prev.get("threshold"), prev.get("direction")) != (flt.get("threshold"), flt.get("direction")))
            if prev is None and m:
                earliest_flt[m] = flt
            flt["effective_post_hoc"] = eff_ph
        for h in iss["hypotheses"].values():
            exp_st = h.get("explicit_status")
            h["status"] = exp_st if exp_st in ("DEAD_END", "FALSIFIED", "SUPERSEDED", "PARKED", "LEADING") else ("CONTESTED" if h["refuting_obs"] else "OPEN")
            if h["retracted_supporting_obs"] and not h["supporting_obs"]:
                h["reopened_by_retraction"] = True
        for ad in iss["adoptions"]:
            hid, v = str(ad.get("hypothesis_id") or ""), str(ad.get("verdict") or "")
            if hid in iss["hypotheses"] and v:
                ev_ids = [str(x) for x in (ad.get("evidence_obs_ids") or ())]
                if ev_ids and not any(iss["observations"].get(x, {}).get("retraction_status") == "VALID" for x in ev_ids):
                    iss["hypotheses"][hid]["reopened_by_retraction"] = True
                else:
                    iss["hypotheses"][hid]["status"] = v
        # R15 backtrack signal: restrict reopen_candidate to surviving siblings of an invalidated hypothesis!
        collapsed_parents = {h.get("parent") for h in iss["hypotheses"].values() if h.get("reopened_by_retraction")}
        if collapsed_parents:
            for h in iss["hypotheses"].values():
                if not h.get("reopened_by_retraction") and h.get("parent") in collapsed_parents and h["status"] in ("PARKED", "OPEN", "LEADING") and h["supporting_obs"] and not h["refuting_obs"]:
                    h["reopen_candidate"] = True
        # Filter BOTH hypothesis lessons and propagated insights through the exact same R15 live retraction resolver!
        def _note_valid(entry: Mapping[str, Any]) -> bool:
            irefs = [str(r) for r in (entry.get("refs") or ()) if str(r)]
            return not (irefs and all(resolve_retraction([{"origin_run": primary_run_id or "", "ref": r}], retracted_sources, retracted_refs, derived_parents, derived_row_parents=derived_row_parents)[0] != "VALID" for r in irefs))
        for h in iss["hypotheses"].values():
            if h.get("lessons"):
                h["lessons"] = [le for le in h["lessons"] if _note_valid(le)]
        iss["propagated_insights"] = [ins for ins in iss["propagated_insights"] if _note_valid(ins)][-12:]

    # Compute unit-normalized cross-hypothesis prediction divergence where >=2 hypotheses share (metric, scope) (closes F1!)
    hyp_divergences: list[dict[str, Any]] = []
    for iss in issues.values():
        by_ms: dict[tuple[str, str], list[tuple[str, float, str, str]]] = {}
        for hid, h in iss["hypotheses"].items():
            for pr in h["predictions"]:
                if pr.get("metric") and isinstance(pr.get("threshold"), (int, float)) and not isinstance(pr.get("threshold"), bool):
                    fv = float(pr["threshold"])
                    if math.isfinite(fv):
                        by_ms.setdefault((str(pr["metric"]), str(pr.get("scope") or "")), []).append(
                            (hid, fv, str(pr.get("direction") or ""), str(pr.get("unit") or "").strip())
                        )
        for (m, sc), items in sorted(by_ms.items()):
            distinct_h = {hid: (v, d, u) for hid, v, d, u in items}
            if len(distinct_h) < 2:
                continue
            ref_unit = next((u for _, _, u in distinct_h.values() if u), "")
            norm_branches: dict[str, dict[str, Any]] = {}
            norm_vals: list[float] = []
            dirs: set[str] = set()
            compatible = True
            for k, (v, d, u) in sorted(distinct_h.items()):
                cv, ok_u = convert_unit(v, u or None, ref_unit or None, strict_missing=bool(ref_unit))
                if not ok_u or cv is None:
                    compatible = False
                    break
                norm_vals.append(cv)
                if d:
                    dirs.add(d)
                norm_branches[k] = {"value": v, "direction": d, **({"unit": u} if u else {}), **({"normalized_value": round(cv, 6)} if ref_unit and u != ref_unit else {})}
            if not compatible:
                continue
            spread = max(norm_vals) - min(norm_vals)
            if spread > 1e-12 or len(dirs) > 1:
                hyp_divergences.append({
                    "issue": iss["issue"], "metric": m, "scope": sc or None,
                    **({"unit": ref_unit} if ref_unit else {}),
                    "spread": round(spread, 6),
                    "branches": norm_branches,
                })
    hyp_divergences.sort(key=lambda x: -float(x["spread"]))

    body = {
        "schema": "gx.v3.board/1", "watermark_event_id": watermark_event_id, "issues": issues,
        "board_notes": board_notes[-30:], "subagents": subagents, "prediction_divergences": hyp_divergences[:12],
        "sources": sources, "in_flight_jobs": in_flight_jobs, "terminal_jobs": terminal_jobs,
        "sealed_milestones": sealed_milestones,
        "retracted_sources": sorted(f"{r}::{s}" for r, s in retracted_sources),
        "retracted_refs": sorted(f"{r}::{x}" for r, x in retracted_refs),
        "derived_parents": {f"{r}::{x}": v for (r, x), v in sorted(derived_parents.items())},
        "derived_row_parents": {f"{r}::{x}::{row}": v for (r, x, row), v in sorted(derived_row_parents.items())},
    }
    return {**body, "board_sha256": canonical_sha256(body)}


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


def summarize_board(board: Mapping[str, Any], *, view: str = "summary") -> dict[str, Any]:
    """Decision-focused compact Board view (`summary` | `frontier` | `compare`) with exploration tree & split-aware comparison."""
    comparison: list[dict[str, Any]] = []
    propagated: list[dict[str, Any]] = []
    split_groups: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
    for iss_id, iss in sorted((board.get("issues") or {}).items()):
        obs_map = iss.get("observations") or {}
        filters_n = len(iss.get("filters") or ())
        propagated.extend(iss.get("propagated_insights") or ())
        for hid, h in sorted((iss.get("hypotheses") or {}).items(), key=lambda kv: (-int(kv[1].get("last_event") or 0), kv[0])):
            sup_ids = list(h.get("supporting_obs") or ())
            ref_ids = list(h.get("refuting_obs") or ())
            ret_ids = list(h.get("retracted_supporting_obs") or ())
            metrics_seen: dict[str, list[Any]] = {}
            splits_seen: dict[str, dict[str, list[Any]]] = {}
            for oid in dict.fromkeys([*sup_ids, *ref_ids]):
                ob = obs_map.get(oid) or {}
                if ob.get("metric") and ob.get("value") is not None:
                    m_k = str(ob["metric"])
                    metrics_seen.setdefault(m_k, []).append(ob["value"])
                    sp_k = str(ob.get("split") or "unspecified")
                    splits_seen.setdefault(sp_k, {}).setdefault(m_k, []).append(ob["value"])
                    split_groups.setdefault((iss_id, m_k, sp_k, str(ob.get("unit") or "")), []).append({
                        "issue": iss_id, "hypothesis_id": hid, "observation_id": oid, "value": ob["value"],
                        "relation": ob.get("relation"),
                        **({"checkpoint": ob.get("checkpoint") or h.get("checkpoint")} if (ob.get("checkpoint") or h.get("checkpoint")) else {}),
                        **({"output_ref": ob.get("output_ref")} if ob.get("output_ref") else {}),
                    })
            last_lesson = (h.get("lessons") or [{}])[-1].get("text") if h.get("lessons") else None
            comparison.append({
                "issue": iss_id, "hypothesis_id": hid, "status": h.get("status", "OPEN"),
                "valid_supports": len(sup_ids), "valid_refutes": len(ref_ids),
                "retracted_supports": len(ret_ids), "filters_applied": filters_n,
                "contested": bool(sup_ids and ref_ids) or h.get("status") == "CONTESTED",
                **({"parent": h["parent"]} if h.get("parent") else {}),
                **({"checkpoint": h["checkpoint"]} if h.get("checkpoint") else {}),
                **({"failure_kind": h["failure_kind"]} if h.get("failure_kind") else {}),
                **({"lesson": last_lesson} if last_lesson else {}),
                **({"reopen_candidate": True} if h.get("reopen_candidate") else {}),
                **({"metrics": metrics_seen} if metrics_seen else {}),
                **({"by_split": splits_seen} if any(k != "unspecified" for k in splits_seen) else {}),
            })
    if view == "frontier":
        dead_ends = [c for c in comparison if c["status"] in ("DEAD_END", "FALSIFIED", "SUPERSEDED")]
        active = [c for c in comparison if c["status"] not in ("DEAD_END", "FALSIFIED", "SUPERSEDED")]
        return {
            "schema": "gx.v3.board_frontier/1", "watermark_event_id": board.get("watermark_event_id"),
            "active_frontier": active[:10], "reopen_candidates": [c["hypothesis_id"] for c in active if c.get("reopen_candidate")],
            "propagated_insights": propagated[-6:], "dead_ends": dead_ends[:8],
            "prediction_divergences": list(board.get("prediction_divergences") or ())[:4],
            "retracted_refs_count": len(board.get("retracted_refs") or ()),
        }
    if view == "compare":
        groups = [
            {"issue": iss_k, "metric": m, "split": sp, **({"unit": u} if u else {}), "entries": ents}
            for (iss_k, m, sp, u), ents in sorted(split_groups.items())
        ]
        return {
            "schema": "gx.v3.board_compare/1", "watermark_event_id": board.get("watermark_event_id"),
            "comparison_groups": groups, "comparison_matrix": comparison,
            "note": "Groups with different splits or units are kept separate; no cross-split ranking is fabricated.",
        }
    out = {k: v for k, v in board.items() if k not in ("derived_parents", "derived_row_parents", "sources")}
    out["sources_count"] = len(board.get("sources") or ())
    out["derived_edges_count"] = len(board.get("derived_parents") or ()) + len(board.get("derived_row_parents") or ())
    if comparison:
        out["comparison_matrix"] = comparison
    if propagated:
        out["propagated_insights"] = propagated[-6:]
    out["full_board_hint"] = "Pass query='frontier', query='compare', or query='full'."
    return out


def _collect_job_provenance(
    store: Store, artifacts: ArtifactStore, run_id: str, *, events: Sequence[Mapping[str, Any]] | None = None,
    watermark_event_id: int | None = None, json_cache: dict[tuple[int, str, str], Any] | None = None,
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

        def _mark_outputs(edges_to_add: list[dict[str, Any]]) -> None:
            derived.setdefault((run_id, f"job:{jid}"), []).extend(edges_to_add)
            if isinstance(outputs, Mapping):
                for oname, ent in outputs.items():
                    if isinstance(ent, Mapping) and ent.get("artifact_ref"):
                        derived.setdefault((run_id, f"job:{jid}:{oname}"), []).extend(edges_to_add)
                        derived.setdefault((run_id, str(ent["artifact_ref"])), []).extend(edges_to_add)

        if not adm_ok:
            _mark_outputs([{"corrupt": True, "ref": jid}])
            continue
        if not isinstance(comp, Mapping) or comp.get("status") != "SUCCEEDED":
            _mark_outputs([*parents, {"corrupt": True, "ref": f"job_failed:{jid}"}])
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
        derived.setdefault((run_id, f"job:{jid}"), []).extend([*parents, *all_out_edges] if (parents or all_out_edges) else [{"origin_run": run_id, "ref": f"job_ok:{jid}"}])
    return derived, referenced_runs, job_inputs_only


def verify_external_origin_live(
    meta: Mapping[str, Any], *, require_job: bool = False, watermark_event_id: int | None = None,
    external_watermarks: Mapping[str, int] | None = None, _visited: set[tuple[str, str, str]] | None = None,
) -> tuple[str, list[str], dict[str, int]]:
    """Single fail-closed cross-project R15 validator returning `(VALID|RETRACTED|UNASSESSED, reasons, ext_heads)`."""
    src_db_raw, src_run = meta.get("source_db"), str(meta.get("source_run") or "")
    src_job, src_ref = str(meta.get("source_job") or ""), str(meta.get("source_ref") or "")
    want_skey = str(meta.get("science_key") or "")
    outs_meta = meta.get("outputs") if isinstance(meta.get("outputs"), Mapping) else None
    is_ref_origin = bool(not require_job and meta.get("source_kind") == "promoted_origin" and src_db_raw and src_run and src_ref and not src_job)
    if not is_ref_origin and not (src_db_raw and src_run and src_job and want_skey and outs_meta):
        return "UNASSESSED", ["external_origin_metadata_incomplete"], {}
    src_db = Path(str(src_db_raw))
    ek_self = f"ext:{src_db.resolve()}::{src_run}"
    ek_item = f"{ek_self}::{src_job or src_ref}"
    raw_wm = watermark_event_id if watermark_event_id is not None else (int(external_watermarks[ek_item]) if (external_watermarks and ek_item in external_watermarks) else (int(external_watermarks[ek_self]) if (external_watermarks and ek_self in external_watermarks) else None))
    if raw_wm == -1: return "UNASSESSED", [f"external_unavailable_at_watermark:{ek_self}"], {ek_item: -1}
    if not src_db.is_file() or not (src_db.parent / "objects" / "blobs").is_dir():
        if raw_wm is not None and raw_wm <= -2: return "RETRACTED", [f"external_retracted_at_watermark:{ek_self}"], {ek_item: raw_wm}
        if raw_wm is not None and raw_wm >= 0: return "VALID", [], {ek_item: raw_wm}
        return "UNASSESSED", [f"external_db_missing:{src_db}"], {ek_item: -1}
    eff_wm = -(raw_wm + 2) if (raw_wm is not None and raw_wm <= -2) else raw_wm
    visit_key, seen = (str(src_db.resolve()), src_run, src_job or src_ref), set(_visited or ())
    if visit_key in seen: return "UNASSESSED", [f"external_origin_cycle:{visit_key}"], {ek_item: -1}
    seen.add(visit_key)
    ro_conn: sqlite3.Connection | None = None
    def _pack_heads(rstat_v: str, rheads: Mapping[str, Any]) -> dict[str, int]:
        out_h, own_h = {k: int(v) for k, v in rheads.items() if k.startswith("ext:")}, int(rheads.get(src_run) or 0)
        out_h[ek_item] = -1 if rstat_v == "UNASSESSED" else (-(own_h + 2) if rstat_v == "RETRACTED" else own_h)
        return out_h
    try:
        ro_conn = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True, timeout=5.0)
        ro_conn.row_factory = sqlite3.Row
        src_store = Store(src_db, ro_conn)
        src_arts = ArtifactStore(src_store, src_db.parent / "objects")
        if is_ref_origin:
            src_arts.verify(src_ref, run_id=src_run)
            graph = collect_provenance_graph(src_store, src_arts, [src_run], watermark_event_id=eff_wm, external_watermarks=external_watermarks, _ext_visited=seen)
            r_src, r_ref, d_par, d_row = decode_retraction_graph(fold(graph["all_evs"], watermark_event_id=eff_wm, primary_run_id=src_run, watermark_all_runs=(eff_wm is not None)))
            rstat, rreasons = resolve_retraction([{"origin_run": src_run, "ref": src_ref}], r_src, r_ref, d_par, derived_row_parents=d_row)
            return rstat, rreasons, _pack_heads(rstat, graph.get("run_heads") or {})
        jrow = ro_conn.execute("SELECT status, science_key, admission_ref, completion_ref FROM jobs WHERE run_id=? AND job_id=?", (src_run, src_job)).fetchone()
        if not jrow or str(jrow["status"]) != "SUCCEEDED" or str(jrow["science_key"] or "") != want_skey or not jrow["admission_ref"] or not jrow["completion_ref"]:
            return "UNASSESSED", [f"external_job_invalid:{src_run}:{src_job}"], {ek_item: -1}
        src_adm, src_comp = src_arts.read_json(str(jrow["admission_ref"]), run_id=src_run), src_arts.read_json(str(jrow["completion_ref"]), run_id=src_run)
        if not isinstance(src_comp, Mapping) or src_comp.get("status") != "SUCCEEDED": return "UNASSESSED", [f"external_completion_invalid:{src_run}:{src_job}"], {ek_item: -1}
        comp_outs = src_comp.get("outputs") if isinstance(src_comp.get("outputs"), Mapping) else {}
        if set(comp_outs.keys()) != set(outs_meta.keys()): return "UNASSESSED", [f"external_outputs_mismatch:{src_run}:{src_job}"], {ek_item: -1}
        actual_out_refs: list[str] = []
        for oname, om in outs_meta.items():
            cent = comp_outs.get(oname)
            if not isinstance(cent, Mapping) or not isinstance(om, Mapping): return "UNASSESSED", [f"external_output_corrupt:{oname}"], {ek_item: -1}
            oref, csha = str(cent.get("artifact_ref") or ""), str(cent.get("sha256") or "")
            if not oref or not csha or csha != str(om.get("sha256") or ""): return "UNASSESSED", [f"external_output_sha_mismatch:{oname}"], {ek_item: -1}
            if src_arts.verify(oref, run_id=src_run).sha256 != csha: return "UNASSESSED", [f"external_blob_tampered:{oname}"], {ek_item: -1}
            actual_out_refs.append(oref)
        graph = collect_provenance_graph(src_store, src_arts, [src_run], watermark_event_id=eff_wm, external_watermarks=external_watermarks, _ext_visited=seen)
        r_src, r_ref, d_par, d_row = decode_retraction_graph(fold(graph["all_evs"], watermark_event_id=eff_wm, primary_run_id=src_run, watermark_all_runs=(eff_wm is not None)))
        check_edges = [{"origin_run": src_run, "ref": str(inp["artifact_ref"])} for inp in ((src_adm.get("inputs") or ()) if isinstance(src_adm, Mapping) else ()) if isinstance(inp, Mapping) and inp.get("artifact_ref")] + [{"origin_run": src_run, "ref": oref} for oref in actual_out_refs]
        rstat, rreasons = resolve_retraction(check_edges, r_src, r_ref, d_par, derived_row_parents=d_row)
        return rstat, rreasons, _pack_heads(rstat, graph.get("run_heads") or {})
    except Exception as exc:
        return "UNASSESSED", [f"external_origin_error:{type(exc).__name__}"], {ek_item: -1}
    finally:
        if ro_conn is not None:
            ro_conn.close()


def resolve_validity(
    store: Store, artifacts: ArtifactStore, seed_runs: Sequence[str], edges: Sequence[Mapping[str, Any]], *,
    watermark_event_id: int | None = None, graph: Mapping[str, Any] | None = None,
) -> tuple[str, list[str], dict[str, Any]]:
    """Unified single-source-of-truth validity projection (`VALID|RETRACTED|UNASSESSED`) for reuse, board, publish & memory."""
    g = dict(graph) if graph is not None else collect_provenance_graph(store, artifacts, seed_runs, watermark_event_id=watermark_event_id)
    brd = fold(g["all_evs"], watermark_event_id=watermark_event_id, primary_run_id=(str(seed_runs[0]) if seed_runs else None))
    r_src, r_ref, d_par, d_row = decode_retraction_graph(brd)
    st, reasons = resolve_retraction(edges, r_src, r_ref, d_par, derived_row_parents=d_row)
    return st, reasons, g


def collect_provenance_graph(
    store: Store, artifacts: ArtifactStore, seed_runs: Sequence[str], *, watermark_event_id: int | None = None,
    related_stores: Sequence[tuple[Store, str]] = (), related_artifacts: Mapping[str, ArtifactStore] | None = None,
    _json_cache: dict[tuple[int, str, str], Any] | None = None, _ext_visited: set[tuple[str, str, str]] | None = None,
    include_external_live: bool = True, external_watermarks: Mapping[str, int] | None = None,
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

    for obs_run, revs in primary_evs_by_run.items():
        merged_obs: dict[tuple[str, str], dict[str, Any]] = {}
        for ev in revs:
            if (watermark_event_id is not None and int(ev["event_id"]) > watermark_event_id) or ev.get("kind") != "observation.recorded":
                continue
            p = ev.get("payload") if isinstance(ev.get("payload"), Mapping) else {}
            rec = merged_obs.setdefault((str(p.get("issue") or "default"), str(p.get("observation_id") or f"obs:{obs_run}:{ev['event_id']}")), {})
            for fk in ("job_id", "output_name", "output_ref"):
                if fk in p:
                    rec[fk] = p[fk]
        for rec in merged_obs.values():
            jid = str(rec.get("job_id") or "")
            if not jid or rec.get("output_ref"):
                continue
            jrow = store.conn.execute("SELECT run_id FROM jobs WHERE job_id=?", (jid,)).fetchone()
            jrun = str(jrow["run_id"]) if jrow else obs_run
            jkey = f"job:{jid}:{rec['output_name']}" if rec.get("output_name") else f"job:{jid}"
            if (jrun, jkey) in job_derived:
                if jrun != obs_run:
                    job_derived.setdefault((obs_run, jkey), []).extend(job_derived[(jrun, jkey)])
            else:
                base_in = job_inputs_only.get((jrun, jid), []) if rec.get("output_name") else []
                miss = f"missing_job_output:{jid}:{rec['output_name']}" if rec.get("output_name") else f"missing_job:{jid}"
                job_derived.setdefault((obs_run, jkey), []).extend([*base_in, {"corrupt": True, "ref": miss}])

    for synth_eid, ((dr, oref), parents) in enumerate(sorted(job_derived.items()), start=1):
        all_evs.append({"event_id": -synth_eid, "run_id": dr, "kind": "source.derived", "actor": "engine", "payload": {"origin_run": dr, "ref": oref, "parent_edges": parents}})

    ext_synth_eid, ext_cache = -1_000_000, {}
    for ev in (list(all_evs) if include_external_live else ()):
        p = ev.get("payload") if (ev.get("kind") == "job.reused" and isinstance(ev.get("payload"), Mapping)) else None
        if not p or not p.get("reused_from_global_cache") or not p.get("ref") or (watermark_event_id is not None and int(ev.get("event_id") or 0) > watermark_event_id):
            continue
        ometa, ev_run, ev_ref = p.get("origin_meta"), str(ev.get("run_id") or ""), str(p["ref"])
        if not isinstance(ometa, Mapping):
            ext_synth_eid -= 1
            all_evs.append({"event_id": ext_synth_eid, "run_id": ev_run, "kind": "source.derived", "actor": "engine", "payload": {"origin_run": ev_run, "ref": ev_ref, "parent_edges": [{"corrupt": True, "ref": f"external_origin_missing:{ev_ref}"}]}})
            continue
        ext_wm: int | None = None
        if external_watermarks is not None and ometa.get("source_db") and ometa.get("source_run"):
            ew_base = f"ext:{Path(str(ometa['source_db'])).resolve()}::{ometa['source_run']}"
            ew_item = f"{ew_base}::{ometa.get('source_job') or ometa.get('source_ref') or ''}"
            if ew_item in external_watermarks:
                ext_wm = int(external_watermarks[ew_item])
            elif ew_base in external_watermarks:
                ext_wm = int(external_watermarks[ew_base])
        elif watermark_event_id is not None and ometa.get("source_head") is not None:
            ext_wm = int(ometa["source_head"])
        req_j = ometa.get("source_kind") != "promoted_origin"
        sub_wm = external_watermarks if external_watermarks is not None else (ometa.get("ext_heads") if (watermark_event_id is not None and isinstance(ometa.get("ext_heads"), Mapping)) else None)
        okey = (canonical_sha256(ometa), ext_wm, canonical_sha256(sub_wm) if sub_wm else "", req_j)
        if okey not in ext_cache:
            ext_cache[okey] = verify_external_origin_live(ometa, require_job=req_j, watermark_event_id=ext_wm, external_watermarks=sub_wm, _visited=_ext_visited)
        est, ereasons, eheads = ext_cache[okey]
        for hk, hv in eheads.items():
            prev_h = run_heads.get(hk)
            run_heads[hk] = int(hv) if (prev_h is None or int(hv) < 0) else (prev_h if int(prev_h) < 0 else max(int(prev_h), int(hv)))
        if est == "RETRACTED":
            ext_synth_eid -= 1
            all_evs.append({"event_id": ext_synth_eid, "run_id": ev_run, "kind": "source.retracted", "actor": "engine", "payload": {"origin_run": ev_run, "ref": ev_ref, "reason": f"external_origin_retracted:{','.join(ereasons[:3])}"}})
        elif est != "VALID":
            ext_synth_eid -= 1
            all_evs.append({"event_id": ext_synth_eid, "run_id": ev_run, "kind": "source.derived", "actor": "engine", "payload": {"origin_run": ev_run, "ref": ev_ref, "parent_edges": [{"corrupt": True, "ref": f"external_origin_unassessed:{ev_ref}"}]}})

    return {"all_evs": all_evs, "run_heads": run_heads, "seen_runs": seen_runs, "store_by_run": store_by_run, "art_by_run": art_by_run, "primary_evs_by_run": primary_evs_by_run, "json_cache": json_cache}


def fold_with_provenance(
    store: Store, artifacts: ArtifactStore, run_id: str, *, watermark_event_id: int | None = None,
    related_stores: Sequence[tuple[Store, str]] = (), related_artifacts: Mapping[str, ArtifactStore] | None = None,
) -> dict[str, Any]:
    """Unified Board projection sharing `collect_provenance_graph()` with publish & reuse (closes async-job lineage split)."""
    graph = collect_provenance_graph(store, artifacts, [run_id], watermark_event_id=watermark_event_id, related_stores=related_stores, related_artifacts=related_artifacts)
    return fold(graph["all_evs"], watermark_event_id=watermark_event_id, primary_run_id=run_id, watermark_all_runs=(watermark_event_id is not None))


def fold_board_delta(
    store: Store, artifacts: ArtifactStore, run_id: str, *, since_event_id: int | str,
    since_ext_heads: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Incremental Board view applying exact local + external event-id watermarks (zero duplicate fabricated deltas)."""
    ext_wm = dict(since_ext_heads) if since_ext_heads is not None else None
    if isinstance(since_event_id, str) and "|" in since_event_id:
        raw_id, raw_ext = since_event_id.split("|", 1)
        since_eid = int(raw_id.strip())
        if ext_wm is None and raw_ext.strip():
            ext_wm = {str(k): int(v) for k, v in strict_json_loads(raw_ext.strip(), require_object=True).items()}
    else:
        since_eid = int(since_event_id)
    shared_cache: dict[tuple[int, str, str], Any] = {}
    before_graph = collect_provenance_graph(store, artifacts, [run_id], watermark_event_id=since_eid, _json_cache=shared_cache, include_external_live=True, external_watermarks=ext_wm)
    after_graph = collect_provenance_graph(store, artifacts, [run_id], _json_cache=shared_cache)
    latest_eid = max((int(e["event_id"]) for e in after_graph["all_evs"] if int(e["event_id"]) > 0), default=0)
    ext_heads_after = {k: int(v) for k, v in sorted((after_graph.get("run_heads") or {}).items()) if k.startswith("ext:")}
    before = fold(before_graph["all_evs"], watermark_event_id=since_eid, primary_run_id=run_id, watermark_all_runs=True)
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
    new_milestones = [m for m in after["sealed_milestones"] if int(m["event_id"]) > since_eid]
    new_notes = [n for n in (after.get("board_notes") or ()) if int(n.get("event_id") or 0) > since_eid]
    new_reviews = [
        {"seat_id": sid, **rep}
        for sid, srec in sorted((after.get("subagents") or {}).items())
        for rep in (srec.get("replies") or ())
        if int(rep.get("event_id") or 0) > since_eid
    ]
    changed_subagents = {
        sid: srec for sid, srec in sorted((after.get("subagents") or {}).items())
        if (before.get("subagents") or {}).get(sid) != srec
    }
    next_cur = f"{latest_eid}|{strict_json_dumps(ext_heads_after)}" if ext_heads_after else str(latest_eid)
    return {
        "schema": "gx.v3.board_delta/1", "since_event_id": since_eid, "latest_event_id": latest_eid,
        "external_heads": ext_heads_after, "next_cursor": next_cur,
        "new_observations": new_obs, "changed_observations": changed_obs, "changed_hypotheses": changed_hyps,
        "new_board_notes": new_notes, "new_review_replies": new_reviews, "changed_subagents": changed_subagents,
        "prediction_divergences": after.get("prediction_divergences") or [], "new_retractions": new_retr,
        "in_flight_jobs": after["in_flight_jobs"], "changed_terminal_jobs": changed_jobs,
        "new_milestones": new_milestones, "board_sha256": after["board_sha256"],
    }


def build_run_provenance(
    store: Store, artifacts: ArtifactStore, run_id: str, *, override_run_status: str | None = None, _json_cache: dict[tuple[int, str, str], Any] | None = None
) -> dict[str, Any]:
    """Zero-copy complete run provenance snapshot covering 100% of jobs, exec outputs, derived edges, sources, filters & subagents."""
    run_row = store.get_run(run_id)
    jobs_out, status_counts = [], {}
    rows = store.conn.execute(
        "SELECT job_id, op_id, attempt_id, status, science_key, resources_json, exec_json, admission_ref, completion_ref FROM jobs WHERE run_id=? ORDER BY rowid ASC",
        (run_id,),
    ).fetchall()
    for r in rows:
        st = str(r["status"])
        status_counts[st] = status_counts.get(st, 0) + 1
        entry: dict[str, Any] = {
            "job_id": str(r["job_id"]), "op_id": str(r["op_id"]), "attempt_id": int(r["attempt_id"]),
            "status": st, "science_key": r["science_key"], "admission_ref": r["admission_ref"], "completion_ref": r["completion_ref"],
        }
        try:
            adm = _read_json_cached(artifacts, str(r["admission_ref"]), run_id=run_id, cache=_json_cache)
            entry["capability_version"] = adm.get("capability_version")
            entry["inputs"] = [{"role": i.get("role"), "ref": i.get("artifact_ref") or i.get("ref"), "origin_run": i.get("origin_run") or run_id} for i in (adm.get("inputs") or ()) if isinstance(i, Mapping)]
        except Exception:
            entry["admission_corrupt"] = True
        try:
            ex = strict_json_loads(r["exec_json"], require_object=True)
            for ek in ("cpu_cores", "unknown_reason"):
                if ex.get(ek):
                    entry[ek] = ex[ek]
        except Exception:
            pass
        if r["completion_ref"]:
            try:
                comp = _read_json_cached(artifacts, str(r["completion_ref"]), run_id=run_id, cache=_json_cache)
                for ck in ("scientific_verdict", "verification_receipt_ref", "actual_usage"):
                    entry[ck] = comp.get(ck)
                for dk in ("exit_code", "timed_out", "cancelled", "guard_abort", "reason"):
                    if comp.get(dk) not in (None, False):
                        entry[dk] = comp.get(dk)
                entry["outputs"] = {k: {"artifact_ref": v.get("artifact_ref"), "sha256": v.get("sha256"), "bytes": v.get("bytes")} for k, v in (comp.get("outputs") or {}).items() if isinstance(v, Mapping)}
            except Exception:
                entry["completion_corrupt"] = True
        jobs_out.append(entry)
    evs = scan_all_events(store, run_id)
    by_k = lambda k: [e["payload"] for e in evs if e["kind"] == k]
    return {
        "schema": "gx.v3.provenance/1", "run_id": run_id, "project_ref": run_row["project_ref"],
        "run_status": override_run_status or run_row["status"], "pins": run_row.get("pins") or {},
        "job_counts": {"total": len(jobs_out), **status_counts}, "jobs": jobs_out,
        "exec_outputs": [
            {"event_id": int(e["event_id"]), "returncode": e["payload"].get("returncode"), "sealed_outputs": e["payload"].get("sealed_outputs") or [], **({"lineage_warnings": e["payload"]["lineage_warnings"]} if e["payload"].get("lineage_warnings") else {})}
            for e in evs if e["kind"] == "exec.completed" and (e["payload"].get("sealed_outputs") or e["payload"].get("lineage_warnings"))
        ],
        "derived_lineage": [{"event_id": int(e["event_id"]), "ref": e["payload"].get("ref"), "parent_edges": e["payload"].get("parent_edges") or []} for e in evs if e["kind"] == "source.derived"],
        "sources": by_k("source.acquired"), "retractions": by_k("source.retracted"),
        "filters": by_k("filter.applied"), "reuses": by_k("job.reused"), "subagents": by_k("subagent.completed"),
    }


def compact_publish_receipt(res: Mapping[str, Any]) -> dict[str, Any]:
    """Compact <1 KB model-facing receipt for MCP & AgentLoop (bounded previews; full records live at sealed refs)."""
    if not res.get("sealed"):
        blks = list(res.get("blockers") or ())
        compact_blks = []
        for b in blks[:3]:
            if isinstance(b, Mapping):
                cb = dict(b)
                if isinstance(cb.get("sources"), list) and len(cb["sources"]) > 2:
                    cb["sources_count"], cb["sources"] = len(cb["sources"]), cb["sources"][:2]
                if isinstance(cb.get("detail"), str) and len(cb["detail"]) > 120:
                    cb["detail"] = cb["detail"][:117] + "..."
                compact_blks.append(cb)
        out_b: dict[str, Any] = {
            "sealed": False, "status": res.get("status", "BLOCKED"), "issue": res.get("issue"),
            "claim_verdict": res.get("claim_verdict"), "verification_tier": res.get("verification_tier"),
            "blockers_count": len(blks), "blockers": compact_blks,
            "counts": {k: len(res.get(f"{k}_observations") or ()) for k in ("valid", "retracted", "contradicted", "unassessed")},
        }
        while len(out_b["blockers"]) > 1 and len(strict_json_dumps(out_b).encode("utf-8")) > 950:
            out_b["blockers"].pop()
        return out_b
    et = res.get("evidence_table") if isinstance(res.get("evidence_table"), Mapping) else {}
    endorsed = list(res.get("endorsed_hypotheses") or ())
    out_r: dict[str, Any] = {
        "sealed": True, "status": res.get("status", "SEALED"), "event_id": res.get("event_id"),
        "issue": res.get("issue"), "final": bool(res.get("final", False)),
        "claim_verdict": res.get("claim_verdict"), "verification_tier": res.get("verification_tier"),
        "endorsed_hypotheses": endorsed[:12],
        **{k: res.get(k) for k in ("report_ref", "evidence_table_ref", "provenance_ref")},
        "counts": {
            "valid": len(et.get("valid_observations") or ()), "supporting": len(et.get("valid_supporting_observations") or ()),
            "refuting": len(et.get("valid_refuting_observations") or ()), "neutral": len(et.get("valid_neutral_observations") or ()),
            "retracted": len(et.get("retracted_observations") or ()), "contradicted": len(et.get("contradicted_observations") or ()),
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
    store: Store, artifacts: ArtifactStore, run_id: str, *, job_id: str | None, out_ref: str | None,
    out_name: str | None, json_cache: dict[tuple[int, str, str], Any] | None = None,
) -> tuple[str, str]:
    """Return `(scientific_status, verification_tier)` for a job output.

    Authoritatively verifies that `out_ref` belongs to the actual producing job's `completion_ref`
    so a mismatched `job_id` can NEVER borrow another job's `VERIFIED` verdict!
    """
    actual_job_id: str | None = None
    if out_ref:
        try:
            art = artifacts.describe(out_ref, run_id=run_id)
            oref = str(art.origin_ref or "")
            if oref.startswith("continued:") and len(parts := oref.split(":", 2)) == 3:
                try:
                    orig_art = artifacts.describe(parts[2], run_id=parts[1])
                except Exception:
                    return "UNASSESSED", "UNASSESSED"
                return _inspect_job_output(store, artifacts, parts[1], job_id=None, out_ref=parts[2], out_name=out_name, json_cache=json_cache) if orig_art.sha256 == art.sha256 else ("UNASSESSED", "UNASSESSED")
            if oref.startswith("reused:global_cache:"):
                ev_g = store.conn.execute("SELECT payload_json FROM events WHERE run_id=? AND kind='job.reused' AND actor='engine' AND subject_id=? ORDER BY event_id DESC LIMIT 1", (run_id, out_ref)).fetchone()
                gp = strict_json_loads(ev_g["payload_json"], require_object=True) if (ev_g and ev_g["payload_json"]) else {}
                if gp.get("reused_from_global_cache") and isinstance(gp.get("origin_meta"), Mapping) and verify_external_origin_live(gp["origin_meta"])[0] == "VALID":
                    return "EXPLORATORY", "EXPLORATORY_REPRODUCIBLE"
                return "UNASSESSED", "UNASSESSED"
            if oref.startswith("reused:") and len(parts := oref.split(":", 3)) == 4:
                if store.conn.execute("SELECT 1 FROM events WHERE run_id=? AND kind='job.reused' AND actor='engine' AND subject_id=? LIMIT 1", (run_id, out_ref)).fetchone():
                    try:
                        orig_art = artifacts.describe(parts[3], run_id=parts[1])
                    except Exception:
                        return "UNASSESSED", "UNASSESSED"
                    if orig_art.sha256 == art.sha256:
                        return _inspect_job_output(store, artifacts, parts[1], job_id=parts[2], out_ref=parts[3], out_name=out_name, json_cache=json_cache)
                return "UNASSESSED", "UNASSESSED"
            if oref and store.conn.execute("SELECT 1 FROM jobs WHERE job_id=?", (oref,)).fetchone():
                actual_job_id = oref
        except Exception:
            return "UNASSESSED", "UNASSESSED"
    job_id = actual_job_id or job_id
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
        matched_names = [str(k) for k, ent in outputs_map.items() if isinstance(ent, Mapping) and ent.get("artifact_ref") == out_ref]
        if not matched_names or (out_name and out_name not in matched_names):
            return "UNASSESSED", "UNASSESSED"
        out_name = out_name or matched_names[0]
    elif out_name and out_name not in outputs_map:
        return "UNASSESSED", "UNASSESSED"
    elif not out_name and len(outputs_map) == 1:
        out_name = next(iter(outputs_map))
    rec_ref = comp.get("verification_receipt_ref")
    if not rec_ref:
        sv = str(comp.get("scientific_verdict") or "NOT_REQUIRED")
        return ("EXPLORATORY", "EXPLORATORY_REPRODUCIBLE") if sv == "NOT_REQUIRED" else (sv, "UNASSESSED")
    try:
        rec = _read_json_cached(artifacts, str(rec_ref), run_id=str(row["run_id"]), cache=json_cache)
    except Exception:
        return "UNASSESSED", "UNASSESSED"
    ov = str(rec.get("overall_scientific_verdict") or "UNASSESSED")
    if ov == "NOT_REQUIRED":
        return "EXPLORATORY", "EXPLORATORY_REPRODUCIBLE"
    if isinstance(elig := rec.get("consumption_eligibility"), list) and elig:
        matched = [r for r in elig if isinstance(r, Mapping) and (not out_name or str(r.get("output_name") or "") == out_name)]
        if not matched:
            return "UNASSESSED", "UNASSESSED"
        sts = [str(r.get("eligibility_status") or r.get("status") or "").upper() for r in matched]
        if any(s in ("INELIGIBLE_CONTRADICTED", "CONTRADICTED", "FAIL") for s in sts):
            return "CONTRADICTED", "INDEPENDENTLY_VERIFIED"
        if not all(s in ("ELIGIBLE", "PASS") for s in sts):
            return "UNASSESSED", "UNASSESSED"
    return (ov, "INDEPENDENTLY_VERIFIED") if ov in ("VERIFIED", "CONTRADICTED") else ("UNASSESSED", "UNASSESSED")


def _lookup_cached_publish(
    store: Store, artifacts: ArtifactStore, run_id: str, eff_op: str, req_sha: str, heads_sha: str, *, final: bool, actor: str
) -> dict[str, Any] | None:
    row = store.conn.execute("SELECT request_sha, response_json FROM idempotency WHERE run_id=? AND op_id=?", (run_id, eff_op)).fetchone()
    if row is None:
        return None
    if row["request_sha"] != req_sha:
        raise IdempotencyConflict(f"op_id {eff_op!r} reused with different payload")
    if row["response_json"]:
        cached = strict_json_loads(row["response_json"], require_object=True)
        if cached.get("_heads_sha") == heads_sha and not (final and actor == "lead" and store.get_run(run_id)["status"] == "ACTIVE"):
            try:
                for rk in ("report_ref", "evidence_table_ref", "provenance_ref"):
                    if cached.get(rk):
                        artifacts.verify(str(cached[rk]), run_id=run_id)
            except Exception:
                return None
            return cached
    return None


def publish_milestone(
    store: Store, artifacts: ArtifactStore, run_id: str, *, issue: str = "default", report: str, refs: Sequence[str] = (),
    actor: str = "lead", final: bool = False, claim_verdict: str | None = None, claimed_hypothesis_ids: Sequence[str] = (),
    claimed_hypothesis_refs: Mapping[str, Sequence[str]] | None = None,
    retractions_applied: Sequence[Mapping[str, Any]] | None = None,
    retractions_sig: Sequence[Mapping[str, str]] | None = None,
    require_verified: bool = False, op_id: str | None = None, related_stores: Sequence[tuple[Store, str]] = (),
    related_artifacts: Mapping[str, ArtifactStore] | None = None,
) -> dict[str, Any]:
    """Zero-regex, transparent publication gate."""
    if not report or not report.strip():
        raise SchemaInvalid("publish requires non-empty report")
    if claim_verdict is not None and claim_verdict not in VALID_VERDICTS:
        raise SchemaInvalid(f"invalid claim_verdict: {claim_verdict!r}")
    graph = collect_provenance_graph(store, artifacts, [run_id], related_stores=related_stores, related_artifacts=related_artifacts)
    primary_evs = graph["primary_evs_by_run"].get(run_id, [])
    watermark_h = int(primary_evs[-1]["event_id"]) if primary_evs else 0
    all_evs, run_heads = graph["all_evs"], graph["run_heads"]
    store_by_run, art_by_run, json_cache = graph["store_by_run"], graph["art_by_run"], graph["json_cache"]
    req_sha = canonical_sha256({"issue": issue, "actor": actor, "final": bool(final), "claim_verdict": claim_verdict, "report": report, "refs": list(refs), "claimed_hypothesis_ids": list(claimed_hypothesis_ids), "claimed_hypothesis_refs": {str(k): list(v) for k, v in sorted((claimed_hypothesis_refs or {}).items())}, "retractions": [dict(x) for x in (retractions_sig or ())], "require_verified": bool(require_verified)})
    heads_sha = canonical_sha256(run_heads)
    eff_op = op_id or f"pub:{issue}:{canonical_sha256({'heads': run_heads, 'req': req_sha})[:20]}"
    cur_run_status = store.get_run(run_id)["status"] if (final and actor == "lead") else None
    cached_pub = _lookup_cached_publish(store, artifacts, run_id, eff_op, req_sha, heads_sha, final=final, actor=actor)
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
    unassessed_by_hyp: set[str] = set()
    contradicted_by_hyp: set[str] = set()
    blockers: list[dict[str, Any]] = []

    for obs in sorted(iss["observations"].values(), key=lambda o: (int(o["event_id"]), o["observation_id"])):
        if obs["retraction_status"] in ("RETRACTED", "UNASSESSED"):
            (retracted_obs if obs["retraction_status"] == "RETRACTED" else unassessed_obs).append(obs)
            continue
        if obs.get("output_ref"):
            try:
                art_by_run.get(obs["run_id"], artifacts).verify(str(obs["output_ref"]), run_id=obs["run_id"])
            except Exception as exc:
                unassessed_obs.append({**obs, "error": str(exc)})
                continue
        sci_st, tier = _inspect_job_output(store_by_run.get(obs["run_id"], store), art_by_run.get(obs["run_id"], artifacts), obs["run_id"], job_id=obs.get("job_id"), out_ref=obs.get("output_ref"), out_name=obs.get("output_name"), json_cache=json_cache)
        if not obs.get("output_ref") and not obs.get("job_id") and obs.get("source_edges"):
            for ed in obs.get("source_edges") or ():
                if not isinstance(ed, Mapping) or not ed.get("ref"):
                    continue
                erun = str(ed.get("origin_run") or obs["run_id"])
                est, etier = _inspect_job_output(store_by_run.get(erun, store), art_by_run.get(erun, artifacts), erun, job_id=None, out_ref=str(ed["ref"]), out_name=None, json_cache=json_cache)
                if est == "CONTRADICTED":
                    sci_st, tier = "CONTRADICTED", "INDEPENDENTLY_VERIFIED"
                    break
                if est == "UNASSESSED":
                    sci_st, tier = "UNASSESSED", "UNASSESSED"
                elif est == "VERIFIED" and sci_st == "EXPLORATORY":
                    sci_st, tier = "VERIFIED", etier
        if obs.get("verdict") == "CONTRADICTED" or sci_st == "CONTRADICTED":
            contradicted_obs.append({**obs, "scientific_status": "CONTRADICTED", "verification_tier": tier})
            for hid in set(obs.get("hypothesis_ids") or ()) | set(obs.get("supports") or ()) | set(obs.get("refutes") or ()):
                contradicted_by_hyp.add(str(hid))
                if normalize_relation(obs.get("relation")) != "context":
                    refuting_by_hyp.setdefault(str(hid), []).append(obs["observation_id"])
            continue
        if obs.get("verdict") == "UNASSESSED" or sci_st == "UNASSESSED":
            unassessed_obs.append({**obs, "scientific_status": "UNASSESSED", "verification_tier": "UNASSESSED"})
            for hid in set(obs.get("hypothesis_ids") or ()) | set(obs.get("supports") or ()):
                unassessed_by_hyp.add(str(hid))
            continue
        enriched = {**obs, "scientific_status": sci_st, "verification_tier": tier}
        valid_obs.append(enriched)
        obs_refutes_h: set[str] = set()
        for hid in dict.fromkeys([*(obs.get("refutes") or ()), *(obs.get("hypothesis_ids") or ()), *(obs.get("supports") or ())]):
            shid = str(hid)
            h = iss["hypotheses"].get(shid)
            if shid in (obs.get("refutes") or ()) or (h and obs["observation_id"] in h["refuting_obs"]):
                obs_refutes_h.add(shid)
                if obs["observation_id"] not in refuting_by_hyp.get(shid, ()):
                    refuting_by_hyp.setdefault(shid, []).append(obs["observation_id"])
        for hid in dict.fromkeys([*(obs.get("supports") or ()), *(obs.get("hypothesis_ids") or ())]):
            shid = str(hid)
            h = iss["hypotheses"].get(shid)
            if shid not in obs_refutes_h and (shid in (obs.get("supports") or ()) or (h and obs["observation_id"] in h["supporting_obs"])):
                if enriched not in valid_supporting_by_hyp.get(shid, ()):
                    valid_supporting_by_hyp.setdefault(shid, []).append(enriched)

    # Audit directly cited refs (global refs + any claim-scoped refs, while keeping global scope distinct!)
    global_ref_set = set(str(r) for r in refs)
    all_audit_refs = list(dict.fromkeys([*(str(r) for r in refs), *(str(cr) for crefs in (claimed_hypothesis_refs or {}).values() for cr in crefs)]))
    cited_evidence: list[dict[str, Any]] = []
    for ref in all_audit_refs:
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
    valid_derived_cited = [
        c for c in cited_evidence
        if not c.get("is_raw_input") and c["retraction_status"] == "VALID" and c["scientific_status"] in ("VERIFIED", "EXPLORATORY")
    ]
    valid_derived_global = [c for c in valid_derived_cited if str(c["ref"]) in global_ref_set]
    valid_derived_by_ref = {str(c["ref"]): c for c in valid_derived_cited}
    direct_supported_hyps: set[str] = set()
    if eff_verdict == "SUPPORTED":
        if not has_any_support:
            blockers.append({"code": "no_valid_supporting_evidence", "detail": "affirmative SUPPORTED requires at least one valid supporting observation or artifact"})
        for ce in cited_evidence:
            if ce["retraction_status"] in ("RETRACTED", "UNASSESSED"):
                blockers.append({"code": f"cited_ref_{ce['retraction_status'].lower()}", "ref": ce["ref"], "sources": ce["retracted_sources"]})
            elif ce["scientific_status"] in ("CONTRADICTED", "UNASSESSED"):
                blockers.append({"code": f"cited_ref_{ce['scientific_status'].lower()}", "ref": ce["ref"]})
        for hid in claimed_hypothesis_ids:
            shid = str(hid)
            sup = valid_supporting_by_hyp.get(shid) or []
            has_scope = claimed_hypothesis_refs is not None and shid in claimed_hypothesis_refs
            scoped_refs = list(claimed_hypothesis_refs[shid]) if has_scope else None
            cand_direct = [valid_derived_by_ref[str(r)] for r in scoped_refs if str(r) in valid_derived_by_ref] if scoped_refs is not None else valid_derived_global
            allow_direct = bool(cand_direct) and (shid not in refuting_by_hyp and shid not in unassessed_by_hyp and shid not in contradicted_by_hyp)
            if not sup and not allow_direct:
                blockers.append({"code": "claimed_hypothesis_unsupported", "hypothesis_id": shid})
            else:
                if allow_direct and not sup:
                    direct_supported_hyps.add(shid)
                if require_verified:
                    obs_ver = any(o["verification_tier"] == "INDEPENDENTLY_VERIFIED" for o in sup)
                    dir_ver = allow_direct and any(c["verification_tier"] == "INDEPENDENTLY_VERIFIED" for c in cand_direct)
                    if not (obs_ver or dir_ver):
                        blockers.append({"code": "claimed_hypothesis_not_independently_verified", "hypothesis_id": shid})
        if require_verified and not (any(o["verification_tier"] == "INDEPENDENTLY_VERIFIED" for o in supporting_valid_obs) or any(c["retraction_status"] == "VALID" and c["verification_tier"] == "INDEPENDENTLY_VERIFIED" for c in cited_evidence)):
            blockers.append({"code": "independent_verification_required"})

    tiers = {o["verification_tier"] for o in valid_obs} | {c["verification_tier"] for c in cited_evidence if not c.get("is_raw_input") and c["retraction_status"] == "VALID"}
    overall_tier = "INDEPENDENTLY_VERIFIED" if tiers == {"INDEPENDENTLY_VERIFIED"} else (("MIXED_VERIFIED_AND_EXPLORATORY" if "INDEPENDENTLY_VERIFIED" in tiers else "EXPLORATORY_REPRODUCIBLE") if tiers else "NONE")
    if blockers:
        return {
            "sealed": False, "status": "BLOCKED", "issue": issue, "claim_verdict": eff_verdict, "verification_tier": overall_tier, "blockers": blockers,
            "valid_observations": [o["observation_id"] for o in valid_obs], "retracted_observations": [o["observation_id"] for o in retracted_obs],
            "contradicted_observations": [o["observation_id"] for o in contradicted_obs], "unassessed_observations": [o["observation_id"] for o in unassessed_obs],
            **({"retractions_applied": [dict(x) for x in retractions_applied]} if retractions_applied else {}),
        }
    contested_hyps = sorted(h for h, sup in valid_supporting_by_hyp.items() if sup and refuting_by_hyp.get(h))
    endorsed = sorted({str(h) for h in claimed_hypothesis_ids if valid_supporting_by_hyp.get(str(h)) or str(h) in direct_supported_hyps} if claimed_hypothesis_ids else {h for h, sup in valid_supporting_by_hyp.items() if sup and not refuting_by_hyp.get(h)}) if eff_verdict in ("SUPPORTED", "EXPLORATORY") else []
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
        "schema": "gx.v3.evidence_table/1", "issue": issue, "claim_verdict": eff_verdict, "verification_tier": overall_tier,
        "endorsed_hypotheses": endorsed, "contested_hypotheses": contested_hyps,
        "valid_observations": [o["observation_id"] for o in valid_obs], "valid_supporting_observations": [o["observation_id"] for o in supporting_valid_obs],
        "valid_refuting_observations": [o["observation_id"] for o in refuting_only_obs], "valid_neutral_observations": [o["observation_id"] for o in neutral_valid_obs],
        "refuting_by_hypothesis": dict(sorted(refuting_by_hyp.items())), "retracted_observations": [o["observation_id"] for o in retracted_obs],
        "contradicted_observations": [o["observation_id"] for o in contradicted_obs], "unassessed_observations": [o["observation_id"] for o in unassessed_obs],
        "cited_evidence": cited_evidence, "post_hoc_filters": [f.get("criteria_version") for f in post_hoc_flts],
    }
    provenance_doc = build_run_provenance(store, artifacts, run_id, override_run_status="COMPLETED" if (final and actor == "lead") else None, _json_cache=json_cache)
    milestone_parent_edges: list[dict[str, Any]] = []
    seen_m_edges: set[tuple[str, str, str, str]] = set()
    def _add_m_edge(orun: str, mref: str, msid: str = "", mrow: str = "") -> None:
        key = (orun, msid, mref, mrow)
        if (mref or msid) and key not in seen_m_edges:
            seen_m_edges.add(key)
            milestone_parent_edges.append({"origin_run": orun, **({"source_id": msid} if msid else {}), **({"ref": mref} if mref else {}), **({"row_id": mrow} if mrow else {})})
    for o in [*valid_obs, *(co for co in contradicted_obs if normalize_relation(co.get("relation")) != "context")]:
        orow_id = str(o.get("row_id") or "")
        if o.get("output_ref"):
            _add_m_edge(str(o.get("output_origin_run") or o["run_id"]), str(o["output_ref"]), mrow=orow_id)
        elif o.get("job_id"):
            jrow_m = store.conn.execute("SELECT run_id FROM jobs WHERE job_id=?", (str(o["job_id"]),)).fetchone()
            jrun_m = str(jrow_m["run_id"]) if jrow_m else o["run_id"]
            _add_m_edge(jrun_m, f"job:{o['job_id']}:{o['output_name']}" if o.get("output_name") else f"job:{o['job_id']}", mrow=orow_id)
        for ed in o.get("source_edges") or ():
            if isinstance(ed, Mapping) and (ed.get("ref") or ed.get("source_id")):
                _add_m_edge(str(ed.get("origin_run") or o["run_id"]), str(ed.get("ref") or ""), str(ed.get("source_id") or ""), str(ed.get("row_id") or orow_id))
    for ce in cited_evidence:
        if ce.get("ref"):
            _add_m_edge(run_id, str(ce["ref"]))
    rep_blob, et_blob, prov_blob = artifacts.prepare_bytes(rendered.encode("utf-8")), artifacts.prepare_bytes(strict_json_dumps(evidence_table).encode("utf-8")), artifacts.prepare_bytes(strict_json_dumps(provenance_doc).encode("utf-8"))
    with store.tx():
        if (cached_tx := _lookup_cached_publish(store, artifacts, run_id, eff_op, req_sha, heads_sha, final=final, actor=actor)) is not None:
            return cached_tx
        if final and actor == "lead" and store.get_run(run_id)["status"] != "ACTIVE":
            return {"sealed": False, "status": "BLOCKED", "issue": issue, "claim_verdict": eff_verdict, "verification_tier": overall_tier, "blockers": [{"code": "run_already_completed", "run_id": run_id}]}
        if not has_concurrent_evidence_change(store, run_heads):
            rep_art = artifacts.register_prepared(run_id, rep_blob, media_type="text/markdown", object_type="gx.milestone_report/1", origin_ref=f"publish:{issue}")
            et_art = artifacts.register_prepared(run_id, et_blob, media_type="application/json", object_type="gx.v3.evidence_table/1", origin_ref=f"publish:{issue}")
            prov_art = artifacts.register_prepared(run_id, prov_blob, media_type="application/json", object_type="gx.v3.provenance/1", origin_ref=f"publish:{issue}")
            if milestone_parent_edges:
                for mart in (rep_art, et_art, prov_art):
                    store.append(run_id, "source.derived", "engine", {"origin_run": run_id, "ref": mart.ref, "parent_edges": milestone_parent_edges, "milestone_artifact": True}, subject_id=mart.ref)
            eid = store.append(run_id, "milestone.sealed", actor, {"issue": issue, "final": bool(final), "claim_verdict": eff_verdict, "verification_tier": overall_tier, "report_ref": rep_art.ref, "evidence_table_ref": et_art.ref, "provenance_ref": prov_art.ref, "refs": list(all_audit_refs), "endorsed_hypotheses": endorsed}, subject_id=rep_art.ref)
            if final and actor == "lead":
                store.conn.execute("UPDATE runs SET status='COMPLETED' WHERE run_id=? AND status='ACTIVE'", (run_id,))
            res = {
                "sealed": True, "status": "SEALED", "event_id": eid, "issue": issue, "final": bool(final),
                "claim_verdict": eff_verdict, "verification_tier": overall_tier, "report_ref": rep_art.ref,
                "evidence_table_ref": et_art.ref, "provenance_ref": prov_art.ref, "endorsed_hypotheses": endorsed,
                "rendered_report": rendered, "valid_observations": evidence_table["valid_observations"],
                "retracted_observations": evidence_table["retracted_observations"], "evidence_table": evidence_table, "_heads_sha": heads_sha,
                **({"retractions_applied": [dict(x) for x in retractions_applied]} if retractions_applied else {}),
            }
            store.conn.execute("INSERT OR REPLACE INTO idempotency (run_id, op_id, request_sha, response_json) VALUES (?, ?, ?, ?)", (run_id, eff_op, req_sha, strict_json_dumps(res)))
            return res
    return publish_milestone(store, artifacts, run_id, issue=issue, report=report, refs=refs, actor=actor, final=final, claim_verdict=claim_verdict, claimed_hypothesis_ids=claimed_hypothesis_ids, claimed_hypothesis_refs=claimed_hypothesis_refs, retractions_applied=retractions_applied, retractions_sig=retractions_sig, require_verified=require_verified, op_id=op_id, related_stores=related_stores, related_artifacts=related_artifacts)
