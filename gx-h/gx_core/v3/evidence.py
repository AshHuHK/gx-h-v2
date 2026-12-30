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

from ..errors import ArtifactHashMismatch, IdempotencyConflict, SchemaInvalid
from ..v2.artifacts import ArtifactStore
from ..v2.store import Store, canonical_sha256, strict_json_dumps, strict_json_loads

VALID_VERDICTS = frozenset({"SUPPORTED", "REFUTED", "INCONCLUSIVE", "NEGATIVE", "EXPLORATORY"})
VALID_RELATIONS = frozenset({"propose", "predict", "support", "refute", "recycle", "note", "unclassified"})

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


def _compare(val: float, direction: str, threshold: float) -> bool:
    d = str(direction or "le").strip().lower()
    if d in ("le", "<="):
        return val <= threshold
    if d in ("lt", "<"):
        return val < threshold
    if d in ("ge", ">="):
        return val >= threshold
    if d in ("gt", ">"):
        return val > threshold
    if d in ("eq", "==", "="):
        return val == threshold
    if d == "abs_le":
        return abs(val) <= threshold
    if d == "abs_lt":
        return abs(val) < threshold
    if d == "abs_ge":
        return abs(val) >= threshold
    if d == "abs_gt":
        return abs(val) > threshold
    raise SchemaInvalid(f"unsupported comparison direction: {direction!r}")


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


def fold(events: Iterable[Mapping[str, Any]], *, watermark_event_id: int | None = None, primary_run_id: str | None = None) -> dict[str, Any]:
    """Pure deterministic Hypothesis Board + R15 provenance projection."""
    evs = [
        e for e in events
        if watermark_event_id is None or (primary_run_id is not None and e.get("run_id") != primary_run_id) or int(e["event_id"]) <= watermark_event_id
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
        elif kind == "hypothesis.noted":
            iss = _iss(str(p.get("issue") or "default"))
            hid = str(p.get("id") or f"hyp:{eid}")
            h = _hyp(iss, hid, eid, text=str(p.get("text") or ""), parent=p.get("parent"))
            if p.get("text") and not h["text"]:
                h["text"] = str(p["text"])
            if isinstance(p.get("prediction"), Mapping):
                h["predictions"].append({"event_id": eid, **dict(p["prediction"])})
        elif kind == "observation.recorded":
            iss = _iss(str(p.get("issue") or "default"))
            oid = str(p.get("observation_id") or f"obs:{rid}:{eid}")
            rec = dict(iss["observations"].get(oid) or {})
            rec.update({
                "observation_id": oid, "run_id": rid, "event_id": eid, "issue": iss["issue"],
                "hypothesis_ids": list(p["hypothesis_ids"] or ()) if "hypothesis_ids" in p else list(rec.get("hypothesis_ids") or ()),
                "supports": list(p["supports"] or ()) if "supports" in p else list(rec.get("supports") or ()),
                "refutes": list(p["refutes"] or ()) if "refutes" in p else list(rec.get("refutes") or ()),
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
            # Automatically trace `output_ref` through derived provenance so brains never have to hand-copy `source_edges`!
            if obs.get("output_ref"):
                out_edge = {"origin_run": obs["run_id"], "ref": str(obs["output_ref"])}
                if obs.get("row_id"):
                    out_edge["row_id"] = str(obs["row_id"])
                if out_edge not in eff_edges:
                    eff_edges.append(out_edge)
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
            if obs.get("metric") is not None and isinstance(obs.get("value"), (int, float)) and not isinstance(obs.get("value"), bool):
                pred_hids = list(dict.fromkeys([*(obs.get("hypothesis_ids") or ()), *(obs.get("supports") or ())]))
                for hid in pred_hids:
                    h = _hyp(iss, str(hid), int(obs["event_id"]))
                    for pred in h["predictions"]:
                        if pred.get("metric") != obs["metric"] or pred.get("threshold") is None:
                            continue
                        cval, uok = convert_unit(float(obs["value"]), obs.get("unit"), pred.get("unit"))
                        if not uok or cval is None:
                            continue
                        ok = _compare(cval, str(pred.get("direction") or "le"), float(pred["threshold"]))
                        if not ok:
                            if oid not in h["refuting_obs"]:
                                h["refuting_obs"].append(oid)
                            if oid in h["supporting_obs"]:
                                h["supporting_obs"].remove(oid)
                        elif ok and oid not in h["supporting_obs"] and oid not in h["refuting_obs"]:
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

    body = {
        "schema": "gx.v3.board/1",
        "watermark_event_id": watermark_event_id,
        "issues": issues,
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


def _collect_job_provenance(
    store: Store,
    artifacts: ArtifactStore,
    run_id: str,
) -> tuple[dict[tuple[str, str], list[dict[str, Any]]], set[str]]:
    """Auto-derive artifact parent edges directly from ComputeEngine jobs (corrupt records fail closed as corrupt edges)."""
    derived: dict[tuple[str, str], list[dict[str, Any]]] = {}
    referenced_runs: set[str] = set()
    rows = store.conn.execute(
        "SELECT job_id, run_id, admission_ref, completion_ref FROM jobs WHERE run_id=? AND completion_ref IS NOT NULL",
        (run_id,),
    ).fetchall()
    for row in rows:
        try:
            comp = artifacts.read_json(str(row["completion_ref"]), run_id=run_id)
        except Exception:
            # Unreadable completion record: fail closed for any artifact produced by this job!
            for arow in store.conn.execute(
                "SELECT ref FROM artifacts WHERE run_id=? AND origin_ref=?",
                (run_id, str(row["job_id"])),
            ).fetchall():
                derived.setdefault((run_id, str(arow["ref"])), []).append({"corrupt": True, "ref": str(row["job_id"])})
            continue
        outputs = comp.get("outputs") if isinstance(comp, Mapping) else None
        if not isinstance(outputs, Mapping) or not outputs:
            continue
        try:
            adm = artifacts.read_json(str(row["admission_ref"]), run_id=run_id)
        except Exception:
            # Unreadable admission means required provenance is unavailable -> mark job outputs corrupt (UNASSESSED)!
            for ent in outputs.values():
                if isinstance(ent, Mapping) and ent.get("artifact_ref"):
                    derived.setdefault((run_id, str(ent["artifact_ref"])), []).append({"corrupt": True, "ref": str(row["job_id"])})
            continue
        parents: list[dict[str, Any]] = []
        for inp in (adm.get("inputs") or ()) if isinstance(adm, Mapping) else ():
            if not isinstance(inp, Mapping):
                continue
            iref = str(inp.get("ref") or inp.get("artifact_ref") or "")
            if not iref:
                continue
            orun = str(inp.get("origin_run") or run_id)
            referenced_runs.add(orun)
            parents.append({"origin_run": orun, "ref": iref, "role": inp.get("role")})
        if not parents:
            continue
        for ent in outputs.values():
            if isinstance(ent, Mapping) and ent.get("artifact_ref"):
                oref = str(ent["artifact_ref"])
                derived.setdefault((run_id, oref), []).extend(parents)
    return derived, referenced_runs


def collect_provenance_graph(
    store: Store,
    artifacts: ArtifactStore,
    seed_runs: Sequence[str],
    *,
    related_stores: Sequence[tuple[Store, str]] = (),
    related_artifacts: Mapping[str, ArtifactStore] | None = None,
) -> dict[str, Any]:
    """Single unified transitive provenance collector shared by publication and opt-in cross-run reuse."""
    all_evs: list[dict[str, Any]] = []
    run_heads: dict[str, int] = {}
    seen_runs: set[str] = set()
    job_derived: dict[tuple[str, str], list[dict[str, Any]]] = {}
    primary_evs_by_run: dict[str, list[dict[str, Any]]] = {}

    def _enqueue_from_events(evs: Sequence[Mapping[str, Any]], q: list[str]) -> None:
        for ev in evs:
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
        run_heads[rr] = max((int(e["event_id"]) for e in revs if e.get("kind") != "milestone.sealed"), default=0)
        _enqueue_from_events(revs, queue)
        jder_r, jruns_r = _collect_job_provenance(store, artifacts, rr)
        for k, v in jder_r.items():
            job_derived.setdefault(k, []).extend(v)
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
        jder_ext, _ = _collect_job_provenance(rs, rart, rr)
        for k, v in jder_ext.items():
            job_derived.setdefault(k, []).extend(v)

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
    }


def _inspect_job_output(
    store: Store,
    artifacts: ArtifactStore,
    run_id: str,
    *,
    job_id: str | None,
    out_ref: str | None,
    out_name: str | None,
) -> tuple[str, str]:
    """Return `(scientific_status, verification_tier)` for a job output.

    Authoritatively verifies that `out_ref` belongs to the actual producing job's `completion_ref`
    so a mismatched `job_id` can NEVER borrow another job's `VERIFIED` verdict!
    """
    actual_job_id: str | None = None
    if out_ref:
        try:
            art = artifacts.describe(out_ref, run_id=run_id)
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
                        orig_art = artifacts.describe(orig_ref, run_id=orig_run)
                        if orig_art.sha256 == art.sha256:
                            return _inspect_job_output(store, artifacts, orig_run, job_id=orig_job, out_ref=orig_ref, out_name=out_name)
                    return "UNASSESSED", "UNASSESSED"
            if art.origin_ref and store.conn.execute("SELECT 1 FROM jobs WHERE job_id=?", (art.origin_ref,)).fetchone():
                actual_job_id = str(art.origin_ref)
        except Exception:
            pass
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
    comp = artifacts.read_json(str(row["completion_ref"]), run_id=str(row["run_id"]))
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
        rec = artifacts.read_json(str(rec_ref), run_id=str(row["run_id"]))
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
    """Zero-regex, transparent publication gate.

    - Auto-appends structured evidence, refutations, retractions, post-hoc shifts & verification tiers.
    - NEVER blocks brain-authored reproducible scripts (`EXPLORATORY_REPRODUCIBLE`), unless `require_verified=True`.
    - Per-hypothesis counterevidence: discriminating obs (supports A, refutes B) cleanly supports A!
    - Never stamps `SUPPORTED` on an empty/zero-evidence session.
    """
    if not report or not report.strip():
        raise SchemaInvalid("publish requires non-empty report")
    if claim_verdict is not None and claim_verdict not in VALID_VERDICTS:
        raise SchemaInvalid(f"invalid claim_verdict: {claim_verdict!r}")

    # Collect primary + RECURSIVELY auto-discovered same-DB + explicit related stores via unified provenance graph
    graph = collect_provenance_graph(
        store, artifacts, [run_id], related_stores=related_stores, related_artifacts=related_artifacts
    )
    primary_evs = graph["primary_evs_by_run"].get(run_id, [])
    watermark_h = int(primary_evs[-1]["event_id"]) if primary_evs else 0
    all_evs = graph["all_evs"]
    run_heads = graph["run_heads"]
    store_by_run = graph["store_by_run"]
    art_by_run = graph["art_by_run"]

    # Idempotency check: bind BOTH default & explicit op_id to current provenance heads so a retraction NEVER replays stale SEALED!
    req_body = {
        "issue": issue, "final": bool(final), "claim_verdict": claim_verdict, "report": report,
        "refs": list(refs), "claimed_hypothesis_ids": list(claimed_hypothesis_ids), "require_verified": bool(require_verified),
    }
    req_sha = canonical_sha256(req_body)
    heads_sha = canonical_sha256(run_heads)
    eff_op = op_id or f"pub:{issue}:{canonical_sha256({'heads': run_heads, 'req': req_sha})[:20]}"
    row_idem = store.conn.execute("SELECT request_sha, response_json FROM idempotency WHERE run_id=? AND op_id=?", (run_id, eff_op)).fetchone()
    if row_idem is not None:
        if row_idem["request_sha"] != req_sha:
            raise IdempotencyConflict(f"op_id {eff_op!r} reused with different payload")
        if row_idem["response_json"]:
            cached = strict_json_loads(row_idem["response_json"], require_object=True)
            if cached.get("_heads_sha") == heads_sha:
                return cached

    # Prevent sealing a second final=True milestone on an already COMPLETED run!
    if final and actor == "lead":
        cur_run = store.get_run(run_id)
        if cur_run["status"] != "ACTIVE":
            return {
                "sealed": False, "status": "BLOCKED", "issue": issue,
                "claim_verdict": claim_verdict or "INCONCLUSIVE", "verification_tier": "NONE",
                "blockers": [{"code": "run_already_completed", "run_id": run_id, "run_status": cur_run["status"]}],
            }

    board = fold(all_evs, watermark_event_id=watermark_h, primary_run_id=run_id)
    retracted_sources = {tuple(s.split("::", 1)) for s in board["retracted_sources"]}
    retracted_refs = {tuple(s.split("::", 1)) for s in board["retracted_refs"]}
    derived_parents = {tuple(k.split("::", 1)): v for k, v in board["derived_parents"].items()}
    derived_row_parents = {tuple(k.split("::", 2)): v for k, v in board["derived_row_parents"].items()}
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
        # If obs cites job_id without output_ref, check job's own inputs/outputs for retraction too (closes job_id-only bypass!)
        if obs.get("job_id") and not obs.get("output_ref"):
            jrow = store.conn.execute("SELECT run_id, admission_ref, completion_ref FROM jobs WHERE job_id=?", (str(obs["job_id"]),)).fetchone()
            if jrow is not None:
                jrun = str(jrow["run_id"])
                jedges: list[dict[str, Any]] = []
                try:
                    jadm = art_by_run.get(jrun, artifacts).read_json(str(jrow["admission_ref"]), run_id=jrun)
                    for inp in (jadm.get("inputs") or ()) if isinstance(jadm, Mapping) else ():
                        if isinstance(inp, Mapping) and (inp.get("artifact_ref") or inp.get("ref")):
                            jedges.append({"origin_run": str(inp.get("origin_run") or jrun), "ref": str(inp.get("artifact_ref") or inp.get("ref"))})
                    if jrow["completion_ref"]:
                        jcomp = art_by_run.get(jrun, artifacts).read_json(str(jrow["completion_ref"]), run_id=jrun)
                        omap = jcomp.get("outputs") if isinstance(jcomp, Mapping) else {}
                        if isinstance(omap, Mapping):
                            if obs.get("output_name"):
                                ent_j = omap.get(str(obs["output_name"]))
                                if isinstance(ent_j, Mapping) and ent_j.get("artifact_ref"):
                                    jedges.append({"origin_run": jrun, "ref": str(ent_j["artifact_ref"])})
                            else:
                                # Bare job_id observation: trace ALL outputs of the job so output retraction is never bypassed!
                                for ent_j in omap.values():
                                    if isinstance(ent_j, Mapping) and ent_j.get("artifact_ref"):
                                        jedges.append({"origin_run": jrun, "ref": str(ent_j["artifact_ref"])})
                except Exception:
                    jedges.append({"corrupt": True, "ref": str(obs["job_id"])})
                if jedges:
                    jrstat, jrreasons = resolve_retraction(jedges, retracted_sources, retracted_refs, derived_parents, derived_row_parents=derived_row_parents)
                    if jrstat == "RETRACTED":
                        retracted_obs.append({**obs, "retraction_status": "RETRACTED", "retracted_sources": jrreasons})
                        continue
                    if jrstat == "UNASSESSED":
                        unassessed_obs.append({**obs, "retraction_status": "UNASSESSED", "retracted_sources": jrreasons})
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
        sci_st, tier = _inspect_job_output(store, artifacts, run_id, job_id=None, out_ref=ref, out_name=None)
        cited_evidence.append({"ref": ref, "sha256": art.sha256, "retraction_status": rstat, "retracted_sources": rreasons, "scientific_status": sci_st, "verification_tier": tier})

    # Smart honest default verdict: separate positive supporting evidence from refuting-only observations!
    all_supporting_ids = {o["observation_id"] for obs_list in valid_supporting_by_hyp.values() for o in obs_list}
    all_refuting_ids = {oid for oids in refuting_by_hyp.values() for oid in oids}
    supporting_valid_obs = [
        o for o in valid_obs
        if (o["observation_id"] in all_supporting_ids) or (o["observation_id"] not in all_refuting_ids and not o.get("refutes"))
    ]
    supporting_id_set = {o["observation_id"] for o in supporting_valid_obs}
    refuting_only_obs = [o for o in valid_obs if o["observation_id"] not in supporting_id_set]

    has_positive_obs = bool(supporting_valid_obs)
    has_any_support = has_positive_obs or any(
        c["retraction_status"] == "VALID" and c["scientific_status"] in ("VERIFIED", "EXPLORATORY")
        for c in cited_evidence
    )
    eff_verdict = claim_verdict
    if eff_verdict is None:
        if claimed_hypothesis_ids:
            eff_verdict = "SUPPORTED"
        elif has_any_support:
            all_ver = all(o["verification_tier"] == "INDEPENDENTLY_VERIFIED" for o in supporting_valid_obs) and bool(supporting_valid_obs)
            eff_verdict = "SUPPORTED" if all_ver else "EXPLORATORY"
        elif refuting_by_hyp or contradicted_obs:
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
    tiers = {o["verification_tier"] for o in valid_obs} | {c["verification_tier"] for c in cited_evidence if c["retraction_status"] == "VALID"}
    if "INDEPENDENTLY_VERIFIED" in tiers and tiers == {"INDEPENDENTLY_VERIFIED"}:
        overall_tier = "INDEPENDENTLY_VERIFIED"
    elif tiers:
        overall_tier = "MIXED_VERIFIED_AND_EXPLORATORY" if "INDEPENDENTLY_VERIFIED" in tiers else "EXPLORATORY_REPRODUCIBLE"
    else:
        overall_tier = "NONE"

    if blockers:
        return {
            "sealed": False,
            "status": "BLOCKED",
            "issue": issue,
            "claim_verdict": eff_verdict,
            "verification_tier": overall_tier,
            "blockers": blockers,
            "valid_observations": [o["observation_id"] for o in valid_obs],
            "retracted_observations": [o["observation_id"] for o in retracted_obs],
            "contradicted_observations": [o["observation_id"] for o in contradicted_obs],
            "unassessed_observations": [o["observation_id"] for o in unassessed_obs],
        }

    # Auto-render transparent Evidence & Caveats appendix (zero regex policing of author's prose!)
    # NEVER endorse hypotheses when verdict is REFUTED / NEGATIVE / INCONCLUSIVE!
    if eff_verdict in ("SUPPORTED", "EXPLORATORY"):
        endorsed = sorted(
            {str(h) for h in claimed_hypothesis_ids if valid_supporting_by_hyp.get(str(h))}
            if claimed_hypothesis_ids
            else {h for h, sup in valid_supporting_by_hyp.items() if sup}
        )
    else:
        endorsed = []
    post_hoc_flts = [f for f in iss["filters"] if f.get("effective_post_hoc")]
    appendix_lines = [
        "\n\n---\n## Auto-Audited Evidence Summary (GX v3)",
        f"- **Issue**: `{issue}` | **Verdict**: `{eff_verdict}` | **Verification Tier**: `{overall_tier}`",
        f"- **Endorsed Hypotheses**: `{endorsed}`",
        f"- **Valid Supporting Observations ({len(supporting_valid_obs)})**: `{[o['observation_id'] for o in supporting_valid_obs]}`",
    ]
    if refuting_only_obs:
        appendix_lines.append(f"- **Valid Refuting Observations ({len(refuting_only_obs)})**: `{[o['observation_id'] for o in refuting_only_obs]}`")
    if refuting_by_hyp:
        appendix_lines.append(f"- **Refuting / Discriminating Counterevidence**: `{dict(sorted(refuting_by_hyp.items()))}`")
    if retracted_obs:
        appendix_lines.append(f"- **Excluded Retracted Observations ({len(retracted_obs)})**: `{[o['observation_id'] for o in retracted_obs]}`")
    if post_hoc_flts:
        appendix_lines.append(f"- **Post-Hoc Filter Shifts**: `{[f.get('criteria_version') for f in post_hoc_flts]}`")
    rendered = report.rstrip() + "\n" + "\n".join(appendix_lines) + "\n"

    evidence_table = {
        "schema": "gx.v3.evidence_table/1",
        "issue": issue,
        "claim_verdict": eff_verdict,
        "verification_tier": overall_tier,
        "endorsed_hypotheses": endorsed,
        "valid_observations": [o["observation_id"] for o in valid_obs],
        "valid_supporting_observations": [o["observation_id"] for o in supporting_valid_obs],
        "valid_refuting_observations": [o["observation_id"] for o in refuting_only_obs],
        "refuting_by_hypothesis": dict(sorted(refuting_by_hyp.items())),
        "retracted_observations": [o["observation_id"] for o in retracted_obs],
        "contradicted_observations": [o["observation_id"] for o in contradicted_obs],
        "unassessed_observations": [o["observation_id"] for o in unassessed_obs],
        "cited_evidence": cited_evidence,
        "post_hoc_filters": [f.get("criteria_version") for f in post_hoc_flts],
    }

    rep_blob = artifacts.prepare_bytes(rendered.encode("utf-8"))
    et_blob = artifacts.prepare_bytes(strict_json_dumps(evidence_table).encode("utf-8"))
    with store.tx():
        # Atomic pre-commit freshness guard: detect concurrent retractions written on another connection before sealing!
        if final and actor == "lead" and store.get_run(run_id)["status"] != "ACTIVE":
            return {
                "sealed": False, "status": "BLOCKED", "issue": issue,
                "claim_verdict": eff_verdict, "verification_tier": overall_tier,
                "blockers": [{"code": "run_already_completed", "run_id": run_id}],
            }
        retracted_concurrently = False
        for rr_k, old_head in run_heads.items():
            if rr_k.startswith("ext:"):
                continue
            row_h = store.conn.execute(
                "SELECT MAX(event_id) AS mx FROM events WHERE run_id=? AND kind='source.retracted'",
                (rr_k,),
            ).fetchone()
            if row_h and row_h["mx"] is not None and int(row_h["mx"]) > int(old_head):
                retracted_concurrently = True
                break
        if retracted_concurrently:
            # Re-evaluate cleanly against the newly committed retraction!
            pass
        else:
            rep_art = artifacts.register_prepared(run_id, rep_blob, media_type="text/markdown", object_type="gx.milestone_report/1", origin_ref=f"publish:{issue}")
            et_art = artifacts.register_prepared(run_id, et_blob, media_type="application/json", object_type="gx.v3.evidence_table/1", origin_ref=f"publish:{issue}")
            eid = store.append(
                run_id,
                "milestone.sealed",
                actor,
                {
                    "issue": issue, "final": bool(final), "claim_verdict": eff_verdict,
                    "verification_tier": overall_tier, "report_ref": rep_art.ref,
                    "evidence_table_ref": et_art.ref, "refs": list(refs),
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
