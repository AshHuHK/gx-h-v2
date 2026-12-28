"""Lead visibility and delivery size for a Goal with research modules."""
from collections import Counter
from copy import deepcopy
import json

from ..artifacts import ArtifactService, document_origin
from ..domain import ids
from ..persistence import store


def measure_discovery_budget(packet: dict) -> dict:
    """Measure delivered first-screen discovery bytes, ordered entries/actions, and fold state using `_size`."""
    if not isinstance(packet, dict):
        return {
            "fold_state": "omitted",
            "module_catalog_bytes": 0,
            "capability_summary_bytes": 0,
            "combined_bytes": 0,
            "delivered_method_refs": [],
            "delivered_skill_refs": [],
            "delivered_recipe_refs": [],
            "delivered_module_refs": [],
            "delivered_actions": {},
            "delivered_entries": [],
        }
    from . import capability_summary as _cs

    mod_cat = packet.get("module_catalog")
    cap_sum = packet.get("capability_summary")
    mod_bytes = _size(mod_cat) if mod_cat is not None else 0
    cap_bytes = _size(cap_sum) if cap_sum is not None else 0

    method_refs: list[str] = []
    skill_refs: list[str] = []
    recipe_refs: list[str] = []
    module_refs: list[str] = []
    actions: dict[str, str] = {}
    delivered_entries: list[dict] = []
    seen_module_refs: set[str] = set()

    if not isinstance(cap_sum, dict) or not cap_sum:
        fold_state = "omitted"
    else:
        for kind, item in _cs.iter_summary_cards(cap_sum):
            ref = item.get("ref") or item.get("reference")
            if not ref:
                continue
            ref_s = str(ref)
            action_val = item.get("action") or item.get("entry")
            entry_val = item.get("entry") or item.get("action")
            if entry_val:
                actions[ref_s] = str(entry_val)
            if kind == "method":
                method_refs.append(ref_s)
            elif kind == "skill":
                skill_refs.append(ref_s)
            elif kind == "recipe":
                recipe_refs.append(ref_s)
            elif kind == "module":
                module_refs.append(ref_s)
                seen_module_refs.add(ref_s)
            rec = {
                "kind": kind,
                "ref": ref_s,
                **({"provider": str(item["provider"])} if item.get("provider") else {}),
                **({"digest": str(item["digest"])} if item.get("digest") else {}),
                "action": str(action_val) if action_val else "unknown",
                "material_state": str(item.get("mat") or item.get("material_state") or "unknown"),
            }
            delivered_entries.append(rec)
        fold_state = "full_cards" if _cs.summary_has_cards(cap_sum) else "entry_only"

    if isinstance(mod_cat, list):
        for item in mod_cat:
            if isinstance(item, dict):
                mid = item.get("module_id")
                mver = item.get("module_version") if item.get("module_version") is not None else item.get("version")
                if mid:
                    mref = f"{mid}@{mver}" if mver is not None else str(mid)
                    if mref not in seen_module_refs:
                        module_refs.append(mref)
                        seen_module_refs.add(mref)
                        delivered_entries.append({
                            "kind": "module",
                            "ref": mref,
                            "action": "gx_open_module",
                            "material_state": "unknown",
                        })

    return {
        "fold_state": fold_state,
        "module_catalog_bytes": mod_bytes,
        "capability_summary_bytes": cap_bytes,
        "combined_bytes": mod_bytes + cap_bytes,
        "delivered_method_refs": method_refs,
        "delivered_skill_refs": skill_refs,
        "delivered_recipe_refs": recipe_refs,
        "delivered_module_refs": module_refs,
        "delivered_actions": actions,
        "delivered_entries": delivered_entries,
    }


def measure_delivery_text(text: str) -> dict | None:
    """Parse an outbound PREFIX-encoded delivery payload and return its discovery telemetry without mutating it."""
    from . import v6_native
    if not isinstance(text, str) or not text.startswith(v6_native.PREFIX):
        return None
    try:
        doc = json.loads(text[len(v6_native.PREFIX):])
    except ValueError:
        return None
    if not isinstance(doc, dict):
        return None
    metrics = measure_discovery_budget(doc)
    metrics["scope"] = str(doc.get("scope") or "run")
    if metrics["fold_state"] == "entry_only":
        metrics["pack_omit_reason"] = "budget_folded_to_entry_only"
    elif metrics["fold_state"] == "omitted":
        metrics["pack_omit_reason"] = (
            "budget_omitted" if doc.get("full_brief_ref") else "no_capability_summary_in_brief"
        )
    return metrics


def internal_event(row, branches):
    """Module observations become Lead evidence when the owner releases their report."""
    p = store.loads(row, "payload_json")
    if row["kind"] == "v6.decision.superseded":
        return str(p.get("cause_scope", "")).startswith("module:")
    if row["kind"] == "v62.module.invalidated":
        return str(p.get("scope", "")).startswith("module:")
    if row["kind"] not in {"v6.node.settled", "v6.observation.added", "v6.claim.adopted"}:
        return False
    return p.get("branch_id") in branches or p.get("scope") in branches or str(p.get("scope", "")).startswith("module:")


def branch_ids(conn, run_id):
    return {row[0] for row in conn.execute("SELECT branch_id FROM v62_modules WHERE run_id=?", (run_id,))}


def attach_pinned_handoff_header(conn, brief, cursor=None, *, hypothesis_section=None):
    from . import seat_routing
    scope = brief.get("scope", "run")
    header = seat_routing.build_pinned_handoff_header(
        conn, brief["run_id"], scope, brief, through_cursor=cursor, hypothesis_section=hypothesis_section,
    )
    has_multi_pool = seat_routing.has_multi_pool_seats(conn, brief["run_id"])
    should_attach = bool(
        brief.get("module_reports")
        or brief.get("module_report_index")
        or brief.get("research_intents")
        or brief.get("research_topic_findings")
        or brief.get("quantitative_commitments")
        or header.get("signed_module_handoffs")
        or len(header.get("active_hypotheses") or ()) >= 2
        or bool(header.get("omitted_hypotheses_count"))
        or has_multi_pool
    )
    if should_attach:
        brief["pinned_handoff_header"] = header
        pinned_refs = [r for r in header.get("pinned_evidence_refs", ()) if isinstance(r, str) and r]
        if pinned_refs:
            brief["evidence_refs"] = list(dict.fromkeys([*brief.get("evidence_refs", ()), *pinned_refs]))


def attach_reports(conn, brief, cursor, policy):
    from . import v62_reports
    released = v62_reports.released_evidence_refs(conn, brief["run_id"], through_cursor=cursor)
    same_cursor_refs = set(brief["evidence_refs"]) | set(released)
    reports, report_index = v62_reports.report_views(conn, brief["run_id"], through_cursor=cursor,
                                                     per_report_bytes=policy["report_bytes"], total_bytes=policy["brief_bytes"],
                                                     lead_refs=same_cursor_refs)
    brief["module_reports"] = reports
    if report_index:
        brief["module_report_index"] = report_index
    short_answers = v62_reports.consultation_short_answers(conn, brief["run_id"], through_cursor=cursor)
    if short_answers:
        brief["consultation_answers"] = short_answers
    brief["evidence_refs"] = list(dict.fromkeys([*brief["evidence_refs"], *released]))
    escalations = v62_reports.subagent_rejection_escalations(conn, brief["run_id"])
    if escalations:
        brief["subagent_rejection_escalations"] = escalations
    return released


def _size(obj):
    return len(ids.canonical_json(obj).encode("utf-8"))


def _excerpt(value, limit):
    raw = value.encode("utf-8")
    return value if len(raw) <= limit else raw[:limit - 3].decode("utf-8", errors="ignore") + "…"


def describe_refresh(conn, brief, events):
    """Identify what changed since the replaced Lead brief in this frozen event view."""
    from . import v621_policy
    if brief.get("scope") != "run" or brief.get("evidence_policy") != v621_policy.VERSION:
        return
    marker = next((row for row in reversed(events) if row["kind"] == "v6.decision.superseded"), None)
    if not marker:
        return
    cause = store.loads(marker, "payload_json")
    if (cause.get("reason") not in {"close_context_changed", "convergence_context_changed", "comparison_context_changed"}
            or cause.get("scope") != "run" or cause.get("goal_version", brief["goal_version"]) != brief["goal_version"]):
        return
    # The previous accepted decision can be older than several consecutive stale attempts.
    # Use the replaced task's cursor and do not re-announce a previously delivered refresh.
    task = conn.execute("SELECT event_cursor FROM v6_decision_tasks JOIN research_contexts USING(context_ref) "
                        "WHERE task_id=? AND v6_decision_tasks.run_id=? AND scope='run' AND goal_version=?",
                        (marker["subject_id"], brief["run_id"], brief["goal_version"])).fetchone()
    through = brief["trigger"]["through_cursor"]
    if not task or conn.execute("SELECT 1 FROM v6_decision_tasks t JOIN research_contexts c USING(context_ref) "
            "WHERE t.run_id=? AND scope='run' AND goal_version=? AND c.event_cursor>=? AND c.event_cursor<? LIMIT 1",
            (brief["run_id"], brief["goal_version"], marker["event_id"], through)).fetchone():
        return
    after = task["event_cursor"]
    changes = {c["event_id"]: c for c in brief["trigger"]["changes"] if after < c["event_id"] <= through}
    visible = set(brief["evidence_refs"])
    current = {claim["hypothesis_id"]: claim for claim in brief["claims"]}
    for row in events:
        if row["kind"] != "v62.claim.reassessed" or row["event_id"] not in changes:
            continue
        data = store.loads(row, "payload_json")
        claim = current.get(row["subject_id"])
        if not claim or data.get("scope") != "run":
            continue
        item = changes[row["event_id"]]
        item.update({k: data[k] for k in ("before", "after", "direction", "previous_claim_ref") if k in data})
        revision = data.get("claim_revision_id")
        if revision in visible:
            item["claim_revision_id"] = revision
            if revision == claim["claim_revision_id"]:
                item["statement"] = _excerpt(claim["statement"], 192)
    # Use immutable event-time readings and verdicts; the compatibility evidence.status is mutable.
    sources = conn.execute("""SELECT x.event_id,x.kind,x.subject_id,
          json_extract(x.payload_json,'$.target_claim_ref') target, a.subject_id extraction_ref,
          s.blob_artifact_ref source_ref, json_extract(e.source_locator_json,'$.segment_id') segment_id,
          e.anchor_status,r.verdict
        FROM events x JOIN evidence e ON e.evidence_id=json_extract(x.payload_json,'$.evidence_id') AND e.run_id=x.run_id
        JOIN sources s ON s.source_id=e.source_id
        LEFT JOIN evidence_reviews r ON r.review_id=json_extract(x.payload_json,'$.review_id') AND r.evidence_id=e.evidence_id
        LEFT JOIN events a ON a.run_id=x.run_id AND a.kind='v62.source.extracted' AND a.event_id<=x.event_id
             AND json_extract(a.payload_json,'$.evidence_id')=e.evidence_id
        WHERE x.run_id=? AND x.event_id>? AND x.event_id<=? AND json_extract(x.payload_json,'$.scope')='run'
          AND x.kind IN ('v62.source.reviewed','v62.source.extracted')""", (brief["run_id"], after, through))
    for row in sources:
        if row["event_id"] not in changes or row["subject_id"] not in visible:
            continue
        item = changes[row["event_id"]]
        if row["kind"] == "v62.source.reviewed":
            item.update(review_ref=row["subject_id"], verdict=row["verdict"])
        if row["extraction_ref"] in visible:
            item.update(extraction_ref=row["extraction_ref"], anchor_status=row["anchor_status"])
        if row["source_ref"] in visible:
            item.update(source_ref=row["source_ref"], segment_id=row["segment_id"])
        if row["target"]:
            item["target_claim_ref"] = row["target"]
    late_kind = next((r["kind"] for r in events if r["event_id"] == cause.get("event_id")), None)
    if late_kind in ("research.pi.feedback", "research.pi.answered"):
        read_with = "Read the newly routed PI input in pi_dialogue when reconsidering this decision."
    else:
        read_with = ("Read review_ref via gx_read_artifact and its source with gx_read_source. "
                     "Use claim_revision_id for the resulting claim version. "
                     "Draft claims staged in the superseded task are not inherited; reassess and restage via gx_stage_claim if still supported.")
    brief["trigger"]["refresh"] = {
        "reason": cause["reason"], "after_cursor": after, "superseded_event": marker["event_id"],
        "first_late_event": cause.get("event_id"),
        "read_with": read_with,
    }


def _prediction_overview(brief):
    from . import object_envelope
    return object_envelope.project_claim_overview(brief)


def _prediction_detail(row, claim):
    m = claim["maturity"]
    pred = m["registration"]["prediction"]
    results = m.get("results", ())
    detail = {**row, "scope": claim["scope"], "result_count": len(results),
              "gap_kinds": sorted({g["kind"] for g in m.get("gaps", ())}),
              **{k: pred[k] for k in ("operator", "threshold", "data_refs") if k in pred}}
    # Never select a representative value from competing measurements or treat
    # an execution gap, retrospective reading or qualitative review as a test.
    if (len(results) == 1 and row["stage"] in ("tested", "replicated")
            and row["direction"] in ("opposed", "supported")
            and not row.get("disputed") and not row.get("preexisting_result")):
        result = results[0]
        measurement = result.get("measurement") or {}
        if (result.get("supports") is (row["direction"] == "supported")
                and result.get("artifact_ref") and measurement.get("metric_id") == row["metric_id"]
                and measurement.get("metric_ref") and measurement.get("unit")
                and measurement.get("comparison_value") is not None):
            detail.update(artifact_ref=result["artifact_ref"], **{
                k: measurement[k] for k in ("metric_ref", "comparison_value", "unit")})
    if "comparison_value" not in detail:
        detail["read_full_brief"] = True
    return detail


def _fit_predictions(overview, rows, room):
    """Fit the short rows first, then expand individual rows within the same byte budget."""
    remaining = room - _size(overview)
    # Reserve the smallest index row for each direction, in counterevidence
    # priority order. Then use spare bytes in the original deterministic order.
    sizes = [_size(row) for row, _ in rows]
    first = {}
    for i, (row, _) in enumerate(rows):
        direction = row["direction"]
        if direction not in first or sizes[i] < sizes[first[direction]]:
            first[direction] = i
    shown = set()
    for i in (*first.values(), *range(len(rows))):
        if i in shown:
            continue
        n = len(shown)
        cost = sizes[i] + bool(n) + len(str(n + 1)) - len(str(n))
        if cost <= remaining:
            remaining -= cost
            shown.add(i)
    overview["shown"] = len(shown)
    for i in sorted(shown):
        row, claim = rows[i]
        size = sizes[i]
        detail = _prediction_detail(row, claim)
        cost = _size(detail) - size
        if cost <= remaining:
            remaining -= cost
            row = detail
        overview["checks"].append(row)


def _attach_dropped_ce(packet, target, refs, room):
    """Attach as many dropped counterevidence identity refs as fit within ``room``."""
    target.pop("dropped_counterevidence_refs", None)
    if not refs:
        return
    kept = []
    for ref in refs:
        kept.append(ref)
        target["dropped_counterevidence_refs"] = kept
        if _size(packet) > room:
            kept.pop()
            if kept:
                target["dropped_counterevidence_refs"] = kept
            else:
                target.pop("dropped_counterevidence_refs", None)
            break


def _trim_continuity_context(packet, room):
    """Progressively trim duplicate rationale from continuity_context before dropping pending IDs or counterevidence.

    References top-level ``full_brief_ref`` via ``full_brief_available=True`` rather than duplicating the
    placeholder string, so staged ``install_refresh()`` never leaves an unbound placeholder inside nested sections.
    """
    orig = packet.get("continuity_context")
    if not isinstance(orig, dict):
        packet.pop("continuity_context", None)
        return

    def _ce_ref(item):
        if not isinstance(item, dict) or item.get("kind") != "substantive_counterevidence":
            return None
        return item.get("flag_ref") or item.get("report_ref") or item.get("fingerprint")

    all_ce_refs = []
    for item in orig.get("newly_arrived_answers") or ():
        ref = _ce_ref(item)
        if ref and ref not in all_ce_refs:
            all_ce_refs.append(ref)

    cc = dict(orig)
    cc["truncated"] = True
    cc["full_brief_available"] = True
    packet["continuity_context"] = cc

    # 1. Drop verbose/duplicate rationale prose first (full rationale lives at full_brief_ref).
    cc.pop("decision_rationale_and_evidence", None)
    if _size(packet) <= room:
        return
    if isinstance(cc.get("prior_decisions"), list):
        cc["prior_decisions"] = [
            {k: d[k] for k in ("decision_ref", "mode", "outcome") if k in d}
            for d in cc["prior_decisions"][-2:]
            if isinstance(d, dict)
        ]
        if _size(packet) <= room:
            return
        cc.pop("prior_decisions", None)
        cc.pop("readability_note", None)
        if _size(packet) <= room:
            return

    # 2. Compact newly_arrived_answers, preserving substantive_counterevidence first, then pending/settled IDs.
    if isinstance(cc.get("newly_arrived_answers"), list):
        ce_items = []
        other_items = []
        for item in cc["newly_arrived_answers"]:
            if not isinstance(item, dict):
                continue
            kind = item.get("kind")
            if kind == "substantive_counterevidence":
                ce_items.append({
                    "kind": kind,
                    **({"summary": _excerpt(str(item["summary"]), 120)} if item.get("summary") else {}),
                    **{k: item[k] for k in ("flag_ref", "report_ref", "fingerprint", "source_refs") if k in item},
                })
            elif kind == "settled_job":
                other_items.append({k: item[k] for k in ("kind", "node_id", "job_id", "status", "result_ref") if k in item})
            elif kind == "consultation_answer":
                other_items.append({k: item[k] for k in ("kind", "module_instance_id", "report_ref", "has_counterevidence") if k in item})
            elif kind == "guidance_reply":
                other_items.append({k: item[k] for k in ("kind", "guidance_id") if k in item})
            else:
                other_items.append({k: item[k] for k in ("kind", "node_id", "module_instance_id", "report_ref") if k in item})
        cc["newly_arrived_answers"] = ce_items + other_items
        if _size(packet) <= room:
            return
        while other_items and _size(packet) > room:
            other_items.pop()
            cc["newly_arrived_answers"] = ce_items + other_items
        if _size(packet) <= room:
            return

    # 3. Compact open_questions_to_verify to preserve pending IDs (including in_flight_job node_id/job_id)
    #    before trimming concise question excerpts. For module_report_gap items, attribution keys
    #    (report_ref, author_kind, evidence_status/gaps_attribution) travel ATOMICALLY with description
    #    and degrade to an attributed locator/count (zero raw prose) in the strict stage — never unattributed prose.
    if isinstance(cc.get("open_questions_to_verify"), list):
        id_keys = ("kind", "module_instance_id", "gap_ref", "node_id", "job_id", "branch_id", "status", "communication")
        gap_attr_keys = ("kind", "module_instance_id", "report_ref", "author_kind", "evidence_status", "gaps_attribution", "gaps_count", "pending_endpoints")
        compact_open = []
        for item in cc["open_questions_to_verify"]:
            if not isinstance(item, dict):
                continue
            is_report_authored_prose = (
                item.get("kind") == "module_report_gap"
                or (isinstance(item.get("report_ref"), str) and bool(item.get("report_ref")) and bool(item.get("description")))
            )
            if is_report_authored_prose:
                report_ref = item.get("report_ref")
                author_kind = item.get("author_kind")
                ev_status = item.get("evidence_status") or item.get("gaps_attribution")
                if not (isinstance(report_ref, str) and report_ref and isinstance(author_kind, str) and author_kind and isinstance(ev_status, str) and ev_status):
                    continue  # Never emit unattributed module-authored prose
                row = {k: item[k] for k in gap_attr_keys if k in item and item[k] is not None}
                row.setdefault("evidence_status", ev_status)
                if item.get("description") and not item.get("pending_endpoints"):
                    row["description"] = _excerpt(str(item["description"]), 96)
                compact_open.append(row)
                continue
            row = {k: item[k] for k in id_keys if k in item and item[k] is not None}
            if item.get("capability"):
                row["capability"] = item["capability"]
            if item.get("question"):
                row["question"] = _excerpt(str(item["question"]), 96)
            elif item.get("description"):
                row["description"] = _excerpt(str(item["description"]), 96)
            compact_open.append(row)
        cc["open_questions_to_verify"] = compact_open
        if _size(packet) <= room:
            return
        strict_id_keys = ("kind", "module_instance_id", "gap_ref", "node_id", "job_id", "status")
        id_only = []
        for item in compact_open:
            if item.get("kind") == "module_report_gap" or (isinstance(item.get("report_ref"), str) and item.get("report_ref")):
                # Degrade atomically to attributed locator/count with ZERO prose description
                loc = {k: item[k] for k in gap_attr_keys if k in item and item[k] is not None}
                if "gaps_count" not in loc:
                    loc["gaps_count"] = 1
                id_only.append(loc)
            else:
                id_only.append({k: item[k] for k in strict_id_keys if k in item and item[k] is not None})
        cc["open_questions_to_verify"] = id_only
        if _size(packet) <= room:
            return
        while id_only and _size(packet) > room:
            id_only.pop()
            cc["open_questions_to_verify"] = id_only
        if _size(packet) <= room:
            return

    # 4. Trim counterevidence summaries/source_refs to minimal IDs before dropping items,
    #    preserving bounded dropped_counterevidence_refs fingerprints when items cannot fit.
    if isinstance(cc.get("newly_arrived_answers"), list):
        minimal_ce = [
            {k: item[k] for k in ("kind", "flag_ref", "report_ref", "fingerprint") if k in item}
            for item in cc["newly_arrived_answers"]
            if isinstance(item, dict) and item.get("kind") == "substantive_counterevidence"
        ]
        cc["newly_arrived_answers"] = minimal_ce
        if _size(packet) <= room:
            return
        dropped_ce_rev = []
        while minimal_ce and _size(packet) > room:
            popped = minimal_ce.pop()
            ref = _ce_ref(popped)
            if ref and ref not in dropped_ce_rev:
                dropped_ce_rev.append(ref)
            cc["newly_arrived_answers"] = minimal_ce
            if dropped_ce_rev:
                cc["dropped_counterevidence_refs"] = list(reversed(dropped_ce_rev))
        if _size(packet) <= room:
            return
        if dropped_ce_rev:
            _attach_dropped_ce(packet, cc, list(reversed(dropped_ce_rev)), room)
            if _size(packet) <= room:
                return

    # 5. Last resort: keep minimal pointer stub (with bounded dropped counterevidence refs) if it fits, else pop.
    stub = {"scope": orig.get("scope"), "truncated": True, "full_brief_available": True}
    packet["continuity_context"] = stub
    if _size(packet) <= room:
        if all_ce_refs:
            _attach_dropped_ce(packet, stub, all_ce_refs, room)
        return
    packet.pop("continuity_context", None)


def _trim_decision_delta(packet, room):
    """Progressively trim decision_delta under tight room with 2-tier eviction trace.

    Counterevidence/withdrawal items ALWAYS retain bounded identity refs (dropped_counterevidence_refs);
    routine low-priority changed items record omitted_changed_count + full_brief_available=True.
    """
    orig = packet.get("decision_delta")
    if not isinstance(orig, dict):
        packet.pop("decision_delta", None)
        return

    def _dd_ce_ref(item, *, require_priority=True):
        if not isinstance(item, dict) or (require_priority and item.get("priority") != 0):
            return None
        for k in ("flag_ref", "fingerprint", "report_ref", "subject_ref", "affected_object", "node_id"):
            if isinstance(item.get(k), str) and item[k]:
                return item[k]
        refs = item.get("evidence_refs") or ()
        return refs[0] if refs and isinstance(refs[0], str) else None

    all_ce_refs = list(dict.fromkeys(r for item in orig.get("changed_items") or () if (r := _dd_ce_ref(item))))

    dd = {
        "since_cursor": orig.get("since_cursor"),
        "through_cursor": orig.get("through_cursor"),
        "goal_version": orig.get("goal_version"),
        "affected_hypothesis_ids": list(orig.get("affected_hypothesis_ids") or ())[:6],
        "affected_question_ids": list(orig.get("affected_question_ids") or ())[:4],
        "changed_items": [],
        "generative_offers": [],
        "summary": {
            k: (orig.get("summary") or {}).get(k)
            for k in ("changed_count", "priority_zero_count", "counterevidence_count",
                      "adverse_verification_count", "open_competing_hypotheses",
                      "settled_succeeded", "settled_failed", "unexecuted_node_count", "has_actionable_delta")
            if k in (orig.get("summary") or {})
        },
        "truncated": True,
        "full_brief_available": True,
    }
    # Compact items preserving priority order (0=counterevidence/adverse_verification, 1=competing/joins/gaps/failures, 2=routine).
    ce_items, other_items = [], []
    for item in orig.get("changed_items") or ():
        if not isinstance(item, dict):
            continue
        compact = {
            k: item[k]
            for k in ("priority", "kind", "event_id", "flag_ref", "report_ref", "fingerprint",
                      "subject_ref", "affected_object", "question_id", "join_key", "node_id",
                      "branch_id", "job_id", "overall_verdict", "receipt_ref")
            if k in item and item[k] is not None
        }
        if item.get("evidence_refs"):
            compact["evidence_refs"] = list(item["evidence_refs"])[:2]
        if item.get("priority") == 0:
            ce_items.append(compact)
        else:
            other_items.append(compact)
    offers = [
        {
            **{
                k: off[k]
                for k in ("kind", "non_blocking", "question_ids", "affected_hypothesis_ids",
                          "remaining_budget_dimensions", "options")
                if k in off
            },
            **({"evidence_refs": list(off["evidence_refs"])[:4]} if off.get("evidence_refs") else {}),
        }
        for off in (orig.get("generative_offers") or ())[:2]
        if isinstance(off, dict)
    ]
    dd["changed_items"] = ce_items + other_items
    dd["generative_offers"] = offers
    packet["decision_delta"] = dd
    if _size(packet) <= room:
        return

    # 1. Drop routine items first, recording visible omitted_changed_count.
    omitted_routine = 0
    while other_items and _size(packet) > room:
        other_items.pop()
        omitted_routine += 1
        dd["changed_items"] = ce_items + other_items
        dd["omitted_changed_count"] = omitted_routine
    if _size(packet) <= room:
        return

    # 2. Trim generative_offers before touching counterevidence items.
    while offers and _size(packet) > room:
        offers.pop()
        dd["generative_offers"] = offers
    if not offers:
        dd.pop("generative_offers", None)
    if _size(packet) <= room:
        return

    # 3. Trim counterevidence items down to minimal IDs, leaving bounded dropped_counterevidence_refs trace.
    minimal_ce = [
        {k: item[k] for k in ("kind", "flag_ref", "report_ref", "fingerprint", "subject_ref", "affected_object", "node_id") if k in item}
        for item in ce_items
    ]
    dd["changed_items"] = minimal_ce
    if _size(packet) <= room:
        return
    dropped_ce_rev = []
    while minimal_ce and _size(packet) > room:
        popped = minimal_ce.pop()
        r = _dd_ce_ref(popped, require_priority=False)
        if r and r not in dropped_ce_rev:
            dropped_ce_rev.append(r)
        dd["changed_items"] = minimal_ce
        if dropped_ce_rev:
            dd["dropped_counterevidence_refs"] = list(reversed(dropped_ce_rev))
    if _size(packet) <= room:
        return
    if dropped_ce_rev:
        _attach_dropped_ce(packet, dd, list(reversed(dropped_ce_rev)), room)
        kept_ce_refs = len(minimal_ce) + len(dd.get("dropped_counterevidence_refs") or ())
        if _size(packet) <= room and kept_ce_refs >= len(all_ce_refs):
            return

    # 4. Last resort: compact summary stub preserving ALL bounded counterevidence identity refs
    #    ahead of verbose summary statistics so counterevidence identities are never dropped to [].
    stub = {
        "since_cursor": orig.get("since_cursor"),
        "through_cursor": orig.get("through_cursor"),
        "changed_count": int((orig.get("summary") or {}).get("changed_count") or len(orig.get("changed_items") or ())),
        "truncated": True,
        "full_brief_available": True,
    }
    packet["decision_delta"] = stub
    if _size(packet) <= room:
        if all_ce_refs:
            _attach_dropped_ce(packet, stub, all_ce_refs, room)
        return
    packet.pop("decision_delta", None)


def _order_module_catalog_for_cap(items, context_pkt: dict | None) -> list:
    """Sort `module_catalog` by relevance BEFORE capping so `_cap_module_catalog` drops the least-relevant tail."""
    if not items or len(items) <= 1 or not isinstance(context_pkt, dict):
        return list(items or ())
    from . import capability_summary as _cs
    signals = _cs.extract_discovery_signals(context_pkt)
    if not (signals.get("goal_words") or signals.get("discriminating_words") or signals.get("required_outputs") or signals.get("needed_roles")):
        return list(items)
    vis_mats = _cs.normalize_visible_materials(context_pkt)
    rows = []
    by_idx = {}
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        ref = f"{item.get('module_id', '')}@{item.get('version', '')}"
        rows.append({
            **item,
            "reference": ref,
            "kind": "module",
            "category": "module",
            "outputs": [item["output"]] if item.get("output") else [],
            "status": "available",
            "_orig_idx": idx,
        })
        by_idx[idx] = item
    if len(rows) != len(items):
        return list(items)
    ranked = _cs.rank_discovery_candidates(rows, signals, vis_mats, ranking_mode="a2", routing_families={})
    ordered = [by_idx[entry["row"]["_orig_idx"]] for entry in ranked]
    # Named research big modules rank ahead of `ad_hoc` because `ad_hoc_delegation: true`
    # already advertises ad-hoc delegation separately on the brief.
    named = [m for m in ordered if m.get("module_id") != "ad_hoc"]
    ad_hocs = [m for m in ordered if m.get("module_id") == "ad_hoc"]
    return [*named, *ad_hocs]


def _cap_module_catalog(items, *, cs_bytes: int, cap_limit: int, accept_fn=None, context_pkt: dict | None = None) -> list:
    """Keep leading `module_catalog` entries (sorted by relevance when context is provided) within `cap_limit`."""
    ordered = _order_module_catalog_for_cap(items, context_pkt) if context_pkt is not None else items
    kept: list = []
    for mod_item in ordered:
        if cs_bytes + _size(kept + [mod_item]) > cap_limit:
            break
        if accept_fn is not None and not accept_fn(mod_item):
            break
        kept.append(mod_item)
    return kept


def _fit_fast_discovery_area(out_pkt: dict) -> None:
    """Enforce the unified 1,536 B discovery ceiling on the fast path across all 5 capability_summary shapes.

    Covers: (1) missing/None summary, (2) empty `{}` summary, (3) `entry_only` summary,
    (4) legacy card summary, and (5) A3 unified summary containing modules.
    """
    from . import capability_summary as _cs

    cap_limit = _cs.MAX_SUMMARY_BYTES
    raw_cs = out_pkt.get("capability_summary")
    has_cs_dict = isinstance(raw_cs, dict)
    has_nonempty_cs = has_cs_dict and bool(raw_cs)
    has_mod_list = isinstance(out_pkt.get("module_catalog"), list)
    has_mods = has_mod_list and bool(out_pkt["module_catalog"])
    if not has_nonempty_cs and not has_mods:
        return
    if has_mods:
        out_pkt["module_catalog_available"] = True

    base_mod_overhead = _size([]) if has_mod_list else 0
    cs_is_unified = has_nonempty_cs and isinstance(raw_cs.get("discovery"), dict)
    cs_has_cards = _cs.summary_has_cards(raw_cs) if has_nonempty_cs else False
    # Reserve a fair slice inside the unified 1,536 B ceiling so relevant research big modules
    # are not starved to 0 cards by legacy capability_summary sections.
    mod_reserve = base_mod_overhead
    if has_mods and has_nonempty_cs and cs_has_cards and not cs_is_unified:
        ordered_mods = _order_module_catalog_for_cap(out_pkt["module_catalog"], out_pkt)
        one_mod_sz = _size(ordered_mods[:1]) if ordered_mods else base_mod_overhead
        two_mod_sz = _size(ordered_mods[:2]) if len(ordered_mods) >= 2 else one_mod_sz
        target_mod = two_mod_sz if (cap_limit - two_mod_sz) >= 1024 else one_mod_sz
        if target_mod <= cap_limit - 960:
            mod_reserve = max(base_mod_overhead, target_mod)
    if has_nonempty_cs and _size(raw_cs) + mod_reserve > cap_limit:
        raw_cs = _cs.fit_summary_to_budget(raw_cs, max(0, cap_limit - mod_reserve))
        out_pkt["capability_summary"] = raw_cs

    cs_is_unified = has_nonempty_cs and isinstance(raw_cs.get("discovery"), dict)
    cs_has_cards = _cs.summary_has_cards(raw_cs) if has_nonempty_cs else False
    if has_mods:
        if cs_is_unified or (has_nonempty_cs and not cs_has_cards):
            out_pkt["module_catalog"] = []
        else:
            cs_sz = _size(raw_cs) if has_cs_dict else 0
            out_pkt["module_catalog"] = _cap_module_catalog(
                out_pkt["module_catalog"], cs_bytes=cs_sz, cap_limit=cap_limit, context_pkt=out_pkt,
            )

    if has_nonempty_cs:
        mod_sz = _size(out_pkt["module_catalog"]) if out_pkt.get("module_catalog") is not None else 0
        if _size(out_pkt["capability_summary"]) + mod_sz > cap_limit:
            out_pkt["capability_summary"] = _cs.fit_summary_to_budget(
                out_pkt["capability_summary"], max(0, cap_limit - mod_sz),
            )


def _brief_origin(conn, run_id, refs, *, through_cursor=None):
    """Build document_origin for a published research_brief using only verified in-run bindings.

    Resolves observation source aliases strictly via in-run non-module `v6.observation.added` events
    (at or before `through_cursor`) whose bound `artifact_ref` is ALREADY present in `refs` and
    published in `run_id`. Never parses arbitrary `#gxa_...` strings into new parent edges, never
    replaces a ref that is itself an artifact in `run_id` (real artifact identity takes precedence
    over any colliding source alias), and if an observation alias contains `#gxa_...`, requires
    that suffix to match its bound `artifact_ref`. Omits registered in-run `hypotheses` IDs
    (`gxh_...` / `gxh_...@rev`). Never promotes a non-empty ref list to PRIMARY_ACQUIRED if no
    artifact parent remains.
    """
    raw_refs = [r for r in (refs or ()) if isinstance(r, str) and r]
    if not raw_refs or conn is None:
        return document_origin(raw_refs)
    raw_set = set(raw_refs)
    in_run_artifacts: set[str] = set()
    in_run_published: set[str] = set()
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='artifacts'").fetchone():
        for art_ref, pub in conn.execute(
            "SELECT artifact_ref, published FROM artifacts WHERE run_id=? "
            "AND artifact_ref IN (SELECT value FROM json_each(?))",
            (run_id, ids.canonical_json(sorted(raw_set))),
        ):
            in_run_artifacts.add(art_ref)
            if pub:
                in_run_published.add(art_ref)
    claim_bases = set()
    gxh_candidates = [r.split("@", 1)[0] for r in raw_refs if r.startswith("gxh_") and r not in in_run_artifacts]
    if gxh_candidates and conn.execute("SELECT 1 FROM sqlite_master WHERE name='hypotheses'").fetchone():
        claim_bases = {
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT hypothesis_id FROM hypotheses "
                "WHERE run_id=? AND hypothesis_id IN (SELECT value FROM json_each(?))",
                (run_id, ids.canonical_json(list(dict.fromkeys(gxh_candidates)))),
            )
        }
    obs_map: dict[str, set[str]] = {}
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='events'").fetchone():
        mod_branches = branch_ids(conn, run_id)
        params = [run_id]
        cursor_clause = ""
        if through_cursor is not None:
            cursor_clause = " AND event_id<=?"
            params.append(int(through_cursor))
        for subj, art_ref, obs_scope in conn.execute(
            "SELECT subject_id, json_extract(payload_json,'$.artifact_ref'), "
            "coalesce(json_extract(payload_json,'$.scope'),'run') "
            f"FROM events WHERE run_id=? AND kind='v6.observation.added'{cursor_clause}",
            params,
        ):
            if not subj or not art_ref or subj not in raw_set or subj in in_run_artifacts:
                continue
            if obs_scope in mod_branches or str(obs_scope).startswith("module:"):
                continue
            if art_ref in in_run_published:
                obs_map.setdefault(subj, set()).add(art_ref)
    parents = []
    seen = set()
    for r in raw_refs:
        if r in in_run_artifacts:
            resolved = [r]
        elif r.startswith("gxh_") and r.split("@", 1)[0] in claim_bases:
            continue
        else:
            bound = obs_map.get(r)
            if bound:
                tail = r.rpartition("#")[2] if "#" in r else ""
                if tail.startswith("gxa_") and bound != {tail}:
                    # Embedded `#gxa_...` disagrees with the observation's bound artifact_ref: fail closed.
                    resolved = [r]
                else:
                    resolved = sorted(bound)
            else:
                resolved = [r]
        for item in resolved:
            if item not in seen:
                seen.add(item)
                parents.append(item)
    if not parents:
        return {"kind": "UNKNOWN", "reason_code": "ORIGIN_UNPROVEN", "history_complete": False}
    return document_origin(parents)


_REFRESH_ENDPOINT_SOFT_BUDGET_WITH_PREFIX = 19598


def _compact_refresh_capability(cap):
    """Keep invocation/schema fields on paginated refreshes; leave verbose purpose/outputs in full_brief_ref."""
    if not isinstance(cap, dict):
        return cap
    return {k: v for k, v in cap.items() if k not in ("purpose", "outputs")}


def _compact_refresh_node(node):
    """Compact active/failed node card for paginated refreshes; full outputs stay in full_brief_ref."""
    if not isinstance(node, dict):
        return node
    return {
        k: node[k]
        for k in ("node_id", "job_id", "branch_id", "status", "failure", "error", "verification")
        if k in node
    }


def _compact_refresh_observation(obs):
    """Compact non-endpoint post-cursor observation locator (never carries verified_metrics)."""
    if not isinstance(obs, dict):
        return obs
    card = {
        k: obs[k]
        for k in ("artifact_ref", "event", "event_id", "node_id", "branch_id", "source_job_id", "status", "sha256", "subject_ref")
        if k in obs
    }
    observed = obs.get("observation")
    if isinstance(observed, dict):
        warning = {k: observed[k] for k in ("warning", "warnings") if k in observed}
        if warning:
            card["observation"] = warning
    return card


def deliver(conn, brief, limit, *, staged=None):
    """Keep the authoritative scope intact when a large frozen packet needs pagination.

    This is called after the WAL read snapshot. The referenced artifact contains exactly
    the authorized packet, including all of its released results. Its content digest
    makes concurrent preparation/retry converge on the same bytes.
    """
    from .v6_native import PREFIX, annotate_settlement_receipts_for_delivery, has_open_branch, has_recipe_source
    room = limit - len(PREFIX.encode("utf-8"))
    if _size(brief) <= room:
        # Always return an isolated copy so downstream packet formatting never mutates the full snapshot.
        out_pkt = deepcopy(brief)
        # Eliminate duplicate goal text in catalog_discovery (matches gx_task_context slimming)
        goal_txt = out_pkt.get("goal")
        if isinstance(out_pkt.get("catalog_discovery"), dict) and isinstance(goal_txt, str):
            out_pkt["catalog_discovery"] = {
                k: v for k, v in out_pkt["catalog_discovery"].items()
                if not ((k == "question" and v == goal_txt) or (k == "required_outputs" and v == [goal_txt]))
            }
        # Compact archived_charter_references on the fast path to match paginated delivery slimness
        if isinstance(out_pkt.get("archived_charter_references"), list):
            out_pkt["archived_charter_references"] = [
                {
                    "archive_id": c.get("archive_id"),
                    "charter_id": c.get("charter_id"),
                    "source_run_id": c.get("source_run_id"),
                    "preset_id": c.get("preset_id"),
                    "promotion_status": c.get("promotion_status"),
                    "advisory_only": True,
                    "governs_current_run": False,
                }
                for c in out_pkt["archived_charter_references"][:3]
                if isinstance(c, dict)
            ]
        _fit_fast_discovery_area(out_pkt)
        if conn is not None:
            annotated = annotate_settlement_receipts_for_delivery(conn, brief["run_id"], out_pkt)
            if _size(annotated) <= room:
                out_pkt = annotated
            else:
                compact_ann = annotate_settlement_receipts_for_delivery(
                    conn, brief["run_id"], out_pkt, include_summary_location=False
                )
                if _size(compact_ann) <= room:
                    out_pkt = compact_ann
                else:
                    out_pkt = None
        if out_pkt is not None and _size(out_pkt) <= room:
            return brief, out_pkt
    raw = ids.canonical_json(brief)
    sha = ids.sha256_of_obj(brief)
    publication = dict(
        namespace=brief["run_id"] + "/briefs", rel_path=sha + ".json", kind="research_brief",
        data=raw, expected_sha256=sha, media_type="application/json", run_id=brief["run_id"],
        evidence_origin=_brief_origin(
            conn,
            brief["run_id"],
            brief["evidence_refs"],
            through_cursor=brief.get("trigger", {}).get("through_cursor"),
        ),
        provenance={"goal_version": brief["goal_version"], "scope": "run", "through_cursor": brief["trigger"]["through_cursor"]},
    )
    if staged is None:
        ref = ArtifactService(conn).publish_bytes(**publication).artifact_ref
    else:
        # A competing lease may still win. Size the packet without publishing anything.
        staged.append(ArtifactService(conn).stage_bytes(**publication))
        ref = ids.new_id("artifact")
    full = {**brief, "full_brief_ref": ref, "evidence_refs": list(dict.fromkeys([*brief["evidence_refs"], ref]))}
    packet = {k: brief[k] for k in ("run_id", "scope", "goal_version", "head", "research_effort")}
    if "snapshot_head_seq" in brief and brief["snapshot_head_seq"] is not None:
        packet["snapshot_head_seq"] = brief["snapshot_head_seq"]
    if survey := brief.get("catalog_discovery"):
        packet["catalog_discovery"] = {
            k: survey[k]
            for k in ("state_key", "through_event", "survey_event", "opening_survey_event", "shown_in_brief", "queried_explicitly")
            if k in survey
        }
    if brief.get("explicit_module_calls"):
        packet["explicit_module_calls"] = True
    if brief.get("ad_hoc_delegation"):
        packet["ad_hoc_delegation"] = True
    if "pi_quantity_scope" in brief:
        scope = brief["pi_quantity_scope"]
        packet["pi_quantity_scope"] = {"status": scope["status"], "binding_count": len(scope["bindings"])}
    if "pi_method_scope" in brief:
        scope = brief["pi_method_scope"]
        packet["pi_method_scope"] = {k: scope[k] for k in ("policy", "status", "collections") if k in scope}
    if "working_plan" in brief:
        packet["working_plan"] = brief["working_plan"]
    if brief.get("pending_guidance_requests"):
        packet["pending_guidance_requests"] = brief["pending_guidance_requests"]
    if brief.get("consultation_answers"):
        packet["consultation_answers"] = brief["consultation_answers"]
    if "capability_view" in brief:
        packet["capability_view"] = brief["capability_view"]
    if brief.get("branch_delegation") is False:
        packet["branch_delegation"] = False
    packet.update(goal=_excerpt(brief["goal"], 512), full_brief_ref=ref, read_with="gx_read_artifact",
                  module_catalog_available=bool(brief.get("module_catalog_available") or brief.get("module_catalog")),
                  catalog_discovery_available=bool(
                      brief.get("catalog_discovery_available") or brief.get("catalog_discovery")
                  ),
                  **({"source_tools": brief["source_tools"]} if brief.get("source_tools") else {}),
                  budget=brief["budget"], previous_decision=None, evidence_refs=[ref],
                  trigger={k: brief["trigger"][k] for k in ("since_cursor", "through_cursor")})
    # Stage the fields used by the public decision tools even in the smallest supported packet.
    packet.update(materials=[], capabilities=[], branches=[], nodes=[], claims=[], observations=[],
                  intent={}, module_reports=[], module_catalog=[])
    if "research_evidence_version" in brief:
        packet["research_evidence_version"] = brief["research_evidence_version"]
    if "read_view_version" in brief:
        packet["read_view_version"] = brief["read_view_version"]
    if "prior_research" in brief:
        prior = brief["prior_research"]
        packet["prior_research"] = {k: prior[k] for k in (
            "parent_run_id", "parent_decision_ref", "parent_goal_version", "evidence_status")}
    for section in ("quantitative_commitments", "prior_pi_objectives", "withdrawn_goal_passages"):
        if brief.get(section):
            packet[section + "_count"] = len(brief[section])
    if brief.get("core_materials"):
        packet["core_material_count"] = len(brief["core_materials"])
    if brief.get("research_topic_findings"):
        packet["research_topic_findings_available"] = len(brief["research_topic_findings"])
    if brief.get("research_joins"):
        packet["research_joins_available"] = len(brief["research_joins"])
    if brief.get("recipe_decisions"):
        packet["recipe_decisions_available"] = len(brief["recipe_decisions"])
    if "prospective_opening" in brief:
        packet["prospective_opening"] = brief["prospective_opening"]
    if "report_presentation" in brief:
        packet["report_presentation"] = brief["report_presentation"]
    if "harness_policy" in brief:
        packet["harness_policy"] = brief["harness_policy"]
        from . import harness_policy
        if harness_policy.enabled(brief):
            if has_recipe_source(brief, True):
                packet["recipe_source_available"] = True
            if brief.get("branch_delegation", True) and has_open_branch(brief, True):
                packet["open_branch_available"] = True
    if "study_class" in brief:
        packet["study_class"] = brief["study_class"]
    if "evidence_policy" in brief:
        packet["evidence_policy"] = brief["evidence_policy"]
    progress = brief.get("research_progress")
    if progress:
        packet["research_progress"] = {k: progress[k] for k in (
            "phase", "no_progress_rounds", "consecutive_no_progress", "decision_options")}
        for key in ("guidance", "last_round_repeated_measurements"):
            if key in progress:
                packet["research_progress"][key] = progress[key]
        packet["research_progress"].update(open_gaps=[], open_gap_count=len(progress["open_gaps"]),
                                          waiting_for=[], waiting_count=len(progress["waiting_for"]))
    refresh = brief["trigger"].get("refresh")
    if refresh:
        trigger = packet["trigger"]
        rows = [c for c in brief["trigger"]["changes"] if c["event_id"] > refresh["after_cursor"]
                and c["event"] != "v6.decision.superseded"]
        trigger.update(refresh=refresh, changes=[], refresh_change_count=len(rows))
    # Reserve headers before any variable-length content is fitted. Opening a
    # new empty section on a full packet can itself exceed the native limit.
    pinned_source = brief.get("pinned_handoff_header")
    for section in ("quantitative_commitments", "prior_pi_objectives", "withdrawn_goal_passages", "core_materials", "research_joins", "research_topic_findings", "recipe_decisions", "research_intents",
                    "pi_dialogue", "comparisons"):
        if brief.get(section):
            packet[section] = []
    if brief.get("research_intents"):
        packet["research_intent_count"] = len(brief["research_intents"])
    report_index = brief.get("module_report_index", [])
    adverse_count = sum(bool(entry.get("counterevidence")) for entry in report_index)
    if adverse_count:
        packet["reports_with_counterevidence"] = adverse_count
    # Keep the current support and the original condition reading together on the
    # first page. The immutable full_brief_ref identifies this exact event cursor.
    condition_uses = brief.get("condition_uses", ())
    if condition_uses:
        packet["condition_use_count"] = len(condition_uses)
        packet["condition_uses"] = []
        changed = [use for use in condition_uses if use.get("current_evidence")]
        if changed:
            packet["condition_support_summary"] = {
                "affected_uses": len(changed), "example_job": changed[-1]["job_id"],
                "statuses": Counter(use["current_evidence"]["status"] for use in changed),
                "reasons": Counter(reason["reason_code"] for use in changed for reason in
                                   use["current_evidence"].get("unavailable_dependencies", {}).values()),
                "recorded_observation_scopes": Counter(field["observation_scope"] for use in changed
                                                       for field in use["conditions"].values()),
            }
    reviews = brief.get("enzyme_endpoint_reviews", ())
    if reviews:
        packet["endpoint_review_count"] = len(reviews)
        packet["enzyme_endpoint_reviews"] = []
    # Leave room for a late refutation even on the smallest supported Lead page.
    checks = sorted(reversed(brief.get("observation_equivalences", ())),
                    key=lambda item: item["current_status"] == "confirmed")
    if checks and checks[0]["current_status"] != "confirmed":
        packet["observation_equivalences"] = [checks.pop(0)]
    if _size(packet) > room:
        packet["budget"] = {"initial_job_limit": brief["budget"]["initial_job_limit"]} if "initial_job_limit" in brief["budget"] else {}
    # JSON escaping can expand the goal beyond its UTF-8 excerpt size.
    if _size(packet) > room:
        packet["goal"] = _excerpt(brief["goal"], 96)
    if _size(packet) > room and "consultation_answers" in packet:
        compact_answers = [
            {k: item[k] for k in ("module_instance_id", "report_ref", "has_counterevidence") if k in item}
            for item in packet["consultation_answers"]
            if isinstance(item, dict)
        ]
        packet["consultation_answers"] = compact_answers
        if _size(packet) > room:
            packet.pop("consultation_answers", None)
    if _size(packet) > room and packet.get("pending_guidance_requests"):
        # Keep actionable request ids on this page. Never shorten the archived full brief.
        packet["pending_guidance_requests"] = [
            {**request, "reason": _excerpt(request["reason"], 256)} if request.get("reason") else request
            for request in packet["pending_guidance_requests"]]
    def append(key, value, *, owner=packet):
        owner[key].append(value)
        if _size(packet) <= room:
            return True
        owner[key].pop()
        return False

    def _pack_pinned_header(*, max_floor):
        from . import seat_routing
        if not pinned_source:
            return
        if "pinned_handoff_header" not in packet:
            packet["pinned_handoff_header"] = {}
            if _size(packet) > room:
                packet.pop("pinned_handoff_header", None)
                return
        for pinned_ref in pinned_source.get("pinned_evidence_refs", ()):
            if isinstance(pinned_ref, str) and pinned_ref and pinned_ref not in packet["evidence_refs"]:
                append("evidence_refs", pinned_ref)
        base_without_pinned = _size(packet) - _size(packet["pinned_handoff_header"])
        pinned_budget = min(max_floor, max(0, room - base_without_pinned))
        fitted = seat_routing.fit_pinned_handoff_header(pinned_source, pinned_budget)
        packet["pinned_handoff_header"] = fitted
        if _size(packet) > room:
            extra = _size(packet) - room
            tight = max(64, _size(fitted) - extra)
            packet["pinned_handoff_header"] = seat_routing.fit_pinned_handoff_header(fitted, tight)
        if _size(packet) > room:
            # Never drop competing hypothesis identities or omitted counts on tight fallback.
            minimal = {
                "goal_version": pinned_source.get("goal_version"),
                "goal_excerpt": _excerpt(pinned_source.get("goal_excerpt") or "", 48),
                "active_hypotheses": [
                    {k: h[k] for k in ("id", "status", "kind", "branch_id") if k in h}
                    for h in (pinned_source.get("active_hypotheses") or ())[:4]
                    if isinstance(h, dict)
                ],
                **({"omitted_hypotheses_count": pinned_source["omitted_hypotheses_count"]}
                   if pinned_source.get("omitted_hypotheses_count") else {}),
                **({"omitted_counterevidence_hypothesis_ids": list(pinned_source["omitted_counterevidence_hypothesis_ids"])[:4]}
                   if pinned_source.get("omitted_counterevidence_hypothesis_ids") else {}),
                "pinned_evidence_refs": list(pinned_source.get("pinned_evidence_refs", ()))[:1],
                "signed_module_handoffs": [
                    {k: h[k] for k in ("module_instance_id", "report_ref", "handoff_state") if k in h}
                    for h in pinned_source.get("signed_module_handoffs", ())[:1]
                ],
            }
            packet["pinned_handoff_header"] = minimal
            if _size(packet) > room:
                packet["pinned_handoff_header"] = {
                    "goal_version": pinned_source.get("goal_version"),
                    "active_hypotheses": minimal["active_hypotheses"][:2],
                    **({"omitted_hypotheses_count": minimal["omitted_hypotheses_count"]}
                       if "omitted_hypotheses_count" in minimal else {}),
                }
                if _size(packet) > room:
                    packet.pop("pinned_handoff_header", None)

    # Reserve compact Tier-0 identities FIRST (counterevidence/change counts + competing hypothesis IDs)
    # BEFORE expanding verbatim substantive_counterevidence summaries or routine scientific_assessments,
    # so long correction text or routine cards can never erase H1/H2 identities or decision_delta!
    dd_orig = brief.get("decision_delta")
    dd_summary = (dd_orig.get("summary") or {}) if isinstance(dd_orig, dict) else {}
    dd_priority = bool(
        isinstance(dd_orig, dict) and (
            limit >= 16384
            or dd_summary.get("counterevidence_count")
            or dd_summary.get("critical_counterevidence_observed")
            or int(dd_summary.get("open_competing_hypotheses") or 0) >= 2
        )
    )
    dd_packed = False
    if dd_priority:
        base_before_dd = _size(packet)
        dd_allowance = 380 if limit < 16384 else min(max(room // 4, 1024), 4096)
        dd_cap = min(room, base_before_dd + dd_allowance)
        packet["decision_delta"] = dd_orig
        if _size(packet) > dd_cap:
            _trim_decision_delta(packet, dd_cap)
        dd_packed = True
    pin_priority = bool(
        pinned_source and (
            limit >= 16384
            or len(pinned_source.get("active_hypotheses") or ()) >= 2
            or pinned_source.get("omitted_hypotheses_count")
            or pinned_source.get("omitted_counterevidence_hypothesis_ids")
        )
    )
    if pin_priority:
        _pack_pinned_header(max_floor=520 if limit < 16384 else min(room // 4, 8192))

    # Pack verbatim substantive_counterevidence immediately after Tier-0 identities (prioritizing undelivered).
    # Trim verbose budget/goal if needed so verbatim corrections fit on page 1; oversized ones still record
    # their fingerprint in full["oversized_corrections"] for automatic verbatim turn/steer delivery.
    if brief.get("substantive_counterevidence"):
        from . import v62_reports
        items = brief["substantive_counterevidence"]
        missing = v62_reports.undelivered_corrections(conn, brief["run_id"], brief["scope"], brief["goal_version"], items)
        pending = {r["fingerprint"] for r in missing}
        ordered_ce = sorted(items, key=lambda r: r["fingerprint"] not in pending)
        compact_ce = [
            {
                **{k: item[k] for k in ("summary", "affected_object", "version", "fingerprint", "flag_ref", "report_ref") if k in item},
                "source_refs": item["source_refs"],
            }
            for item in ordered_ce
        ]
        if _size({**packet, "substantive_counterevidence": compact_ce[:1]}) > room:
            packet["budget"] = {"initial_job_limit": brief["budget"]["initial_job_limit"]} if "initial_job_limit" in brief["budget"] else {}
            if _size({**packet, "substantive_counterevidence": compact_ce[:1]}) > room:
                packet["goal"] = _excerpt(brief["goal"], 96)
        packet["substantive_counterevidence"] = []
        for item, correction in zip(ordered_ce, compact_ce):
            packet["substantive_counterevidence"].append(correction)
            if _size(packet) > room:
                packet["substantive_counterevidence"].pop()
                if (item["fingerprint"] in pending and
                        _size({**packet, "substantive_counterevidence": [correction]}) > room):
                    full.setdefault("oversized_corrections", []).append(item["fingerprint"])
        if not packet["substantive_counterevidence"]:
            packet.pop("substantive_counterevidence")

    overview, predictions = _prediction_overview(brief)
    if overview and _size({**packet, "claim_overview": overview}) <= room:
        packet["claim_overview"] = overview

    if brief.get("specifications"):
        packet["specifications"] = []
        for spec in brief["specifications"]:
            card = {k: spec[k] for k in ("artifact_ref", "name", "item_id", "feedback_id") if k in spec}
            packet["evidence_refs"].append(spec["artifact_ref"])
            if not append("specifications", card):
                packet["evidence_refs"].pop()
                break

    if brief.get("scientific_assessments"):
        packet["scientific_assessments"] = []
        for row in brief["scientific_assessments"]:
            card = {k: row[k] for k in ("claim_binding_id", "candidate", "dimension", "metric_id", "status", "value",
                    "operator", "threshold", "threshold_unit", "unit", "affects_promotion", "source_artifact_ref", "criteria_source_ref",
                    "frozen_clause", "evaluation_sources", "qualified_families", "missing_reasons") if k in row}
            if row.get("bound_evaluations"):
                card["bound_evaluations"] = [{k: subject[k] for k in ("cohort_ref", "cohort_pointer") if k in subject}
                                             for subject in row["bound_evaluations"]]
            if not append("scientific_assessments", card):
                break
        if not packet["scientific_assessments"]:
            packet.pop("scientific_assessments")
    # Put one scoped review ahead of routine inventory even when many uses share a job.
    for review in sorted(reversed(reviews), key=lambda r: r.get("target_endpoint_status") != "UNASSESSED"):
        card = {k: review[k] for k in ("artifact_ref", "target_endpoint", "target_endpoint_status",
                "target_endpoint_reason_code", "n_target_observed_variants", "target_counts", "n_variants") if k in review}
        if not append("enzyme_endpoint_reviews", card):
            break
    for use in sorted(reversed(condition_uses), key=lambda u: not u.get("current_evidence")):
        card = {k: use[k] for k in ("node_id", "branch_id", "job_id", "source_settlement_event_id",
                                     "conditions", "current_evidence") if k in use}
        if not append("condition_uses", card):
            # Long collections of dependencies and conditions are in the full packet.
            support = card.get("current_evidence") or {}
            compact = {"node_id": card["node_id"], "job_id": card["job_id"],
                       "source_settlement_event_id": card["source_settlement_event_id"],
                       "conditions": {name: {key: value for key, value in reading.items()
                                             if key in ("model_scope", "observation_scope")}
                                      for name, reading in card["conditions"].items()},
                       "status": support.get("status"),
                       "reason_codes": sorted({x["reason_code"] for x in
                                               support.get("unavailable_dependencies", {}).values()})}
            if not append("condition_uses", compact):
                break
    if brief.get("closure_assessments"):
        packet["frozen_closure_revision"] = brief["frozen_closure_revision"]
        if _size(packet) > room:
            packet.pop("frozen_closure_revision")
        packet["closure_assessments"] = []
        for claim in brief["closure_assessments"][:3]:
            card = {k: claim[k] for k in ("assessment_revision", "candidate", "chain", "value", "threshold",
                                          "unit", "status", "source_artifact_ref", "structure_ref")}
            if not append("closure_assessments", card):
                break
        if not packet["closure_assessments"]:
            packet.pop("closure_assessments")
    if brief.get("pending_closure_receipts"):
        packet["pending_closure_receipts"] = []
        for receipt in brief["pending_closure_receipts"][:3]:
            if not append("pending_closure_receipts", receipt):
                break
        if not packet["pending_closure_receipts"]:
            packet.pop("pending_closure_receipts")

    for section in ("quantitative_commitments", "prior_pi_objectives", "withdrawn_goal_passages"):
        allowance = room // 8
        for record in brief.get(section, []):
            # Keep complete verbatim requirements on the full_brief_ref if the
            # packet cannot fit them. A truncated quantity could change its meaning.
            allowance -= _size(record)
            if allowance < 0 or not append(section, record):
                break
    def _pack_capability_summary():
        if not brief.get("capability_summary"):
            return
        from . import capability_summary as _cs
        mod_overhead = _size(packet["module_catalog"]) if "module_catalog" in packet else 0
        discovery_cap = max(0, _cs.MAX_SUMMARY_BYTES - mod_overhead)
        base_size = _size(packet)
        # Estimate key overhead for `"capability_summary":` in canonical JSON (~22 bytes).
        avail_for_cs = room - base_size - 22
        if avail_for_cs <= 0:
            return
        fitted = _cs.fit_summary_to_budget(brief["capability_summary"], min(discovery_cap, avail_for_cs))
        packet["capability_summary"] = fitted
        if _size(packet) > room:
            extra = _size(packet) - room
            tight = _size(fitted) - extra
            if tight > 0:
                packet["capability_summary"] = _cs.fit_summary_to_budget(
                    brief["capability_summary"], min(discovery_cap, tight)
                )
        if _size(packet) > room:
            compact_cs = _cs._entry_only_summary(brief["capability_summary"])
            packet["capability_summary"] = compact_cs
            if _size(packet) > room:
                packet.pop("capability_summary", None)
    if brief.get("archived_charter_references"):
        compact_charters = [
            {
                "archive_id": c.get("archive_id"),
                "charter_id": c.get("charter_id"),
                "source_run_id": c.get("source_run_id"),
                "preset_id": c.get("preset_id"),
                "promotion_status": c.get("promotion_status"),
                "advisory_only": True,
                "governs_current_run": False,
                "operator_versions": c.get("operator_versions"),
                "applicability_scope": c.get("applicability_scope"),
            }
            for c in brief["archived_charter_references"][:3]
            if isinstance(c, dict)
        ]
        if compact_charters:
            packet["archived_charter_references"] = compact_charters
            if _size(packet) > room:
                packet.pop("archived_charter_references", None)
    if survey := brief.get("catalog_discovery"):
        preview = packet["catalog_discovery"]
        # Keep the current PI condition and a representative input/output on the first page.
        # The native query always receives the full frozen context.
        samples = {
            "pi_update": survey.get("pi_update") or "",
            "latest_input": (survey["available_inputs"] or [{}])[-1].get("artifact_ref", ""),
            "needed_output": (survey["required_outputs"] or [""])[0],
        }
        for key, value in samples.items():
            if value:
                preview[key] = _excerpt(value, 144)
                if _size(packet) > room:
                    del preview[key]
    if refresh:
        trigger = packet["trigger"]
        # Deduplicate settlement rows strictly against entries ACTUALLY RETAINED in packet["decision_delta"]
        # (post-trim) while ALWAYS preserving first_late_event and all non-settlement events.
        retained_dd = (packet.get("decision_delta") or {}).get("changed_items") or ()
        retained_settlements = {
            (ci.get("event_id"), ci.get("node_id"))
            for ci in retained_dd
            if isinstance(ci, dict) and ci.get("event_id") is not None and ci.get("node_id")
        }
        first_late = refresh.get("first_late_event")
        dedup_rows = [
            item for item in rows
            if item.get("event_id") == first_late
            or item.get("event") != "v6.node.settled"
            or (item.get("event_id"), item.get("subject_ref")) not in retained_settlements
        ]
        # Pack mandatory changes FIRST (first_late_event, then all non-settlement events such as
        # source reviews / counterevidence) up to full `room` so large bursts of routine settlements
        # NEVER evict required review locators via the optional `room // 3` cap.
        def _clean_change(item):
            ch = {k: v for k, v in item.items() if k not in {"matched_watches", "branch_watches"}}
            if ch.get("scope") == "run":
                ch.pop("scope")
            return ch

        mandatory_first = [item for item in dedup_rows if item.get("event_id") == first_late]
        mandatory_other = [
            item for item in dedup_rows
            if item.get("event_id") != first_late and item.get("event") != "v6.node.settled"
        ]
        optional_rows = [
            item for item in dedup_rows
            if item.get("event_id") != first_late and item.get("event") == "v6.node.settled"
        ]
        mandatory_items = [*mandatory_first, *mandatory_other]
        start = _size(packet)
        # Pass 1: Reserve compact 3-field locators for ALL mandatory changes FIRST (first_late_event
        # + all non-settlement events) so large mandatory bursts fit completely within `room`.
        packed_mandatory: list[tuple[dict, dict]] = []
        for item in mandatory_items:
            full_change = _clean_change(item)
            compact = {k: full_change[k] for k in ("event_id", "event", "subject_ref") if k in full_change}
            if append("changes", compact, owner=trigger):
                packed_mandatory.append((compact, full_change))
        # Pass 2: Enrich packed mandatory entries with their extra fields while `room` permits.
        for compact, full_change in packed_mandatory:
            for k, v in full_change.items():
                if k in compact:
                    continue
                compact[k] = v
                if _size(packet) > room:
                    del compact[k]
        # Pass 3: Pack optional non-deduped settlements in reverse chronological order within room // 3.
        for item in reversed(optional_rows):
            change = _clean_change(item)
            if _size(packet) - start + _size(change) > room // 3:
                change = {k: change[k] for k in ("event_id", "event", "subject_ref") if k in change}
            if _size(packet) - start + _size(change) > room // 3 or not append("changes", change, owner=trigger):
                break
        trigger["changes"].sort(key=lambda c: int(c.get("event_id") or 0))

    if brief.get("pi_dialogue"):
        dialogue_allowance = room // 6
        for item in reversed(brief["pi_dialogue"]):
            dialogue_allowance -= _size(item) + 1
            if dialogue_allowance < 0 or not append("pi_dialogue", item):
                break
    # Reserve space for adverse results and their durable citations ahead of routine inventory.
    if checks:
        packet.setdefault("observation_equivalences", [])
        for check in checks:
            if not append("observation_equivalences", check):
                break
        if not packet["observation_equivalences"]:
            del packet["observation_equivalences"]
    recent_failures = {item.get("node_id") for item in brief.get("observations", ())
                       if item.get("event") == "v6.node.settled" and item.get("status") == "FAILED"}
    shown_failures = set()
    if refresh:
        from . import v6_jobs
        for node in reversed(brief.get("nodes", ())):
            st = node.get("status")
            if st not in v6_jobs.NODE_TERMINAL or st == "FAILED" or (node.get("failure") and node.get("node_id") in recent_failures):
                if append("nodes", _compact_refresh_node(node)):
                    if node.get("node_id"):
                        shown_failures.add(node["node_id"])
    else:
        for node in reversed(brief.get("nodes", ())):
            if node.get("failure") and node["node_id"] in recent_failures:
                if append("nodes", {k: node[k] for k in ("node_id", "job_id", "branch_id", "status", "failure")}):
                    shown_failures.add(node["node_id"])
    previews = {entry["report_ref"]: entry for entry in brief.get("module_reports", [])}
    adverse = [{**previews.get(entry["report_ref"], {}), **entry,
                **({"pending_endpoints": previews[entry["report_ref"]].get("pending_endpoints", True)}
                   if "endpoint_total" in entry and entry["report_ref"] in previews else {})}
               for entry in reversed(report_index) if entry.get("counterevidence")]
    adverse_refs = {entry["report_ref"] for entry in adverse}
    ordinary = [entry for entry in reversed(brief.get("module_reports", [])) if entry["report_ref"] not in adverse_refs]
    from . import v621_policy, v623_endpoints as endpoints
    active = brief.get("evidence_policy") in v621_policy.LIVE_SCIENCE
    placed = {}
    refresh_deferred_obs_items = []
    refresh_preferred = {}
    if active:
        if brief.get("comparisons"):
            for item in reversed(brief["comparisons"]):
                if not append("comparisons", {k:item[k] for k in ("comparison_id", "branch") if k in item}):
                    break
        # Allocate compact verified values before report prose, catalogs or large proofs.
        # Every value is bound to its own parent reference, including colliding metric names.
        items = [("module_reports", item, "report_ref") for item in [*adverse, *ordinary]]
        if not refresh:
            items.extend(("observations", item, "artifact_ref") for item in reversed(brief.get("observations", ())))
        preferred = {row["report_ref"]: set(row.get("comparison_endpoint_keys", ())) for row in report_index}
        comparisons = brief.get("comparisons", ())
        for obs in brief.get("observations", ()):
            if comparisons and obs.get("verified_metrics"):
                preferred[obs["artifact_ref"]] = endpoints.comparison_keys(conn, obs["verified_metrics"], comparisons)
        if refresh:
            refresh_preferred = preferred
            refresh_deferred_obs_items = [
                ("observations", item, "artifact_ref")
                for item in reversed(brief.get("observations", ()))
                if item.get("endpoint_total")
            ]
            refresh_deferred_obs_items.sort(
                key=lambda item: not any(
                    row["key"] in preferred.get(item[1][item[2]], ())
                    for row in item[1].get("endpoint_rows", ())
                )
            )
        items.sort(key=lambda item: not any(row["key"] in preferred.get(item[1][item[2]], ())
                                            for row in item[1].get("endpoint_rows", ())))
        for group, original, key in items:
            if not original.get("endpoint_total"):
                continue
            ref = original[key]
            summary = {key:ref, "endpoint_total":original["endpoint_total"], "pending_endpoints":True}
            if not append(group, summary):
                packet["endpoints_available_in_full_brief"] = True
                if _size(packet) > room:
                    packet.pop("endpoints_available_in_full_brief")
                continue
            rows_ep = sorted(original.get("endpoint_rows", ()), key=lambda r: r["key"] not in preferred.get(ref, ()))
            endpoints.fit(summary, rows_ep, original["endpoint_total"], lambda: _size(packet) <= room)
            placed[ref] = summary
        for group, original, key in items:
            if (summary := placed.get(original.get(key))) is None:
                continue
            if original[key] not in packet["evidence_refs"]:
                append("evidence_refs", original[key])
            for name in ("status","module_instance_id","event_id","node_id","source_job_id","applicability","counterevidence"):
                if name in original and name not in summary:
                    summary[name] = original[name]
                    if _size(packet) > room:
                        del summary[name]
    if pinned_source and not pin_priority:
        _pack_pinned_header(max_floor=min(room // 4, 8192))
    if dd_orig and not dd_packed:
        packet["decision_delta"] = dd_orig
        if _size(packet) > room:
            _trim_decision_delta(packet, room)
    if brief.get("continuity_context"):
        cc_copy = json.loads(ids.canonical_json(brief["continuity_context"]))
        # Anti-laundering protection: if any report still has pending_endpoints in the final delivered
        # packet (or was omitted while pending_endpoints=True in report_index), ensure its module_report_gap
        # items carry ONLY an attributed locator/count (zero raw prose description!).
        pending_rep_refs = {
            r.get("report_ref")
            for r in packet.get("module_reports", ())
            if isinstance(r, dict) and r.get("pending_endpoints") and isinstance(r.get("report_ref"), str)
        }
        pending_rep_refs.update(
            e.get("report_ref")
            for e in report_index
            if isinstance(e, dict)
            and e.get("pending_endpoints")
            and isinstance(e.get("report_ref"), str)
            and (e["report_ref"] not in placed or placed[e["report_ref"]].get("pending_endpoints"))
        )
        if pending_rep_refs and isinstance(cc_copy.get("open_questions_to_verify"), list):
            sanitized_open = []
            seen_pending_reps: set[str] = set()
            for item in cc_copy["open_questions_to_verify"]:
                if isinstance(item, dict) and item.get("kind") == "module_report_gap" and item.get("report_ref") in pending_rep_refs:
                    rref = item["report_ref"]
                    if rref in seen_pending_reps:
                        continue
                    seen_pending_reps.add(rref)
                    idx_entry = next((e for e in report_index if isinstance(e, dict) and e.get("report_ref") == rref), {})
                    loc = {
                        "kind": "module_report_gap",
                        **({"module_instance_id": item["module_instance_id"]} if item.get("module_instance_id") else {}),
                        "report_ref": rref,
                        "author_kind": item.get("author_kind") or "MODULE",
                        "evidence_status": item.get("evidence_status") or "AUTHOR_INTERPRETATION",
                        "gaps_attribution": item.get("gaps_attribution") or "AUTHOR_INTERPRETATION",
                        "gaps_count": int(item.get("gaps_count") or idx_entry.get("gaps_count") or 1),
                        "pending_endpoints": True,
                    }
                    sanitized_open.append(loc)
                else:
                    sanitized_open.append(item)
            cc_copy["open_questions_to_verify"] = sanitized_open
        packet["continuity_context"] = cc_copy
        if _size(packet) > room:
            _trim_continuity_context(packet, room)
    for report in [*adverse, *ordinary]:
        if report["report_ref"] in placed:
            continue
        summary = {k: report[k] for k in ("module_instance_id", "status", "report_ref") if k in report}
        if report.get("applicability"):
            summary["applicability"] = report["applicability"]
        if report.get("short_answer"):
            summary["short_answer"] = report["short_answer"]
        contrary = report.get("counterevidence", [])
        if contrary:
            first = contrary[0]
            summary["counterevidence"] = [{**first, "text": _excerpt(first["text"], 256), "source_refs": first["source_refs"][:1]}]
        if append("module_reports", summary):
            if report["report_ref"] not in packet["evidence_refs"]:
                append("evidence_refs", report["report_ref"])
            if "verified_metrics" in report:
                proof_fields = ("verified_metrics", "source_quotations")
            else:
                proof_fields = ("metrics", "source_quotations")
            for field in proof_fields:
                if report.get(field):
                    summary[field] = []
                    for proof in report[field]:
                        if not append(field, proof, owner=summary):
                            break
                    if not summary[field]:
                        del summary[field]
    # Keep compact authorized handoff pointers & gap counts BEFORE researcher_message/read_guide,
    # strictly following: counterevidence/verified endpoints -> compact artifact_refs + gaps_count -> researcher_message/read_guide -> prose.
    from . import v62_reports as _v62_reports
    indexed_reports = {entry["report_ref"]: entry for entry in report_index}
    for row in packet["module_reports"]:
        original = indexed_reports.get(row["report_ref"], {})
        _v62_reports._fit_compact_handoff(row, original, lambda: _size(packet) <= room)
    for row in packet["module_reports"]:
        original = indexed_reports.get(row["report_ref"], {})
        if handoff := original.get("partial_handoff"):
            row["partial_handoff"] = handoff
            if _size(packet) > room:
                compact = {"reason": handoff["reason"], "read_full_brief": True}
                if isinstance(handoff.get("rejection_escalation"), dict):
                    esc = handoff["rejection_escalation"]
                    compact["escalated_to"] = esc.get("escalated_to", "run_lead")
                    compact["total_structural_rejections"] = esc.get("total_structural_rejections")
                row["partial_handoff"] = compact
                if _size(packet) > room:
                    del row["partial_handoff"]
        message = original.get("researcher_message")
        if message:
            row["researcher_message"] = message
            if _size(packet) > room:
                row["researcher_message"] = {"author_kind": message["author_kind"], "read_full_report": True}
                if _size(packet) > room:
                    del row["researcher_message"]
            if original.get("gx_facts"):
                row["gx_facts"] = original["gx_facts"]
                if _size(packet) > room:
                    del row["gx_facts"]
        if (
            original.get("read_guide")
            and "read_guide" not in row
            and (
                row.get("truncated")
                or row.get("pending_endpoints")
                or (isinstance(row.get("researcher_message"), dict) and row["researcher_message"].get("read_full_report"))
            )
        ):
            row["read_guide"] = original["read_guide"]
            if _size(packet) > room:
                del row["read_guide"]
    if "claim_overview" in packet:
        _fit_predictions(overview, predictions, room - _size(packet) + _size(overview))
    shown_statistics_observations = set()
    # Established counterevidence, report text and named endpoint priorities come first.
    for group, key in (("module_reports", "report_ref"), ("observations", "artifact_ref")):
        for original in reversed(brief.get(group, ())):
            if not original.get("evidence_summary"):
                continue
            ref = original[key]
            summary = next((r for r in packet[group] if r.get(key) == ref), None)
            if group == "observations" and ref not in placed:
                if not refresh and append(group, original):
                    placed[ref] = original
                    shown_statistics_observations.add(id(original))
                    continue
                summary = {name: original[name] for name in (
                    key, "event", "event_id", "node_id", "branch_id", "source_job_id", "status", "sha256"
                ) if name in original}
                if not append(group, summary):
                    continue
                placed[ref] = summary
                observed = original.get("observation")
                if isinstance(observed, dict):
                    warning = {k: observed[k] for k in ("warning", "warnings") if k in observed}
                    if warning:
                        summary["observation"] = warning
                        if _size(packet) > room:
                            del summary["observation"]
                shown_statistics_observations.add(id(original))
            elif summary is None:
                summary = {key: ref}
                if not append(group, summary):
                    continue
                if group == "observations":
                    placed[ref] = summary
            from . import evidence_statistics
            evidence_statistics.fit(summary, original["evidence_summary"], lambda: _size(packet) <= room)
            if not summary.get("evidence_summary") and len(summary) == 1:
                packet[group].remove(summary)
                if group == "observations" and placed.get(ref) is summary:
                    placed.pop(ref, None)
    if progress:
        projected = packet["research_progress"]
        for key in ("waiting_for", "open_gaps"):
            allowance = room // 8
            for row in progress[key]:
                item = {"gap_ref": row["gap_ref"]} if key == "open_gaps" else row
                allowance -= _size(item) + 1
                if allowance < 0 or not append(key, item, owner=projected):
                    break
    if brief.get("research_joins"):
        # Unresolved/WAITING research questions MUST precede discovery cards so recommendations
        # never evict an open question under tight packet budgets.
        rev_joins = list(reversed(brief["research_joins"]))
        waiting_joins = [r for r in rev_joins if str(r.get("state") or "").upper() == "WAITING"]
        other_joins = [r for r in rev_joins if str(r.get("state") or "").upper() != "WAITING"]
        for row in (*waiting_joins, *other_joins):
            summary = {k: row[k] for k in ("key", "state", "question", "outcome_event", "question_id") if k in row}
            if row.get("outcome"):
                summary.update({k: row["outcome"][k] for k in ("needed", "satisfied_count", "still_possible_count")})
            if not append("research_joins", summary):
                break
    # Discovery area (capped at 1,536 B including module_catalog) ALWAYS yields to
    # counterevidence, open questions/joins, dialogue, adverse reports, handoffs, and open gaps.
    if brief.get("capability_summary"):
        _pack_capability_summary()
    if brief.get("effort_guidance") and "effort_guidance" not in packet:
        packet["effort_guidance"] = brief["effort_guidance"]
        if _size(packet) > room:
            packet.pop("effort_guidance", None)
    for item in brief.get("core_materials", []):
        facts = {k:item[k] for k in ("question", "question_id", "goal_version", "material_id", "ref", "state") if k in item}
        # Preserve the ref and the observed incomplete status under a tight
        # packet budget. The full provider windows remain on the named artifact.
        if item.get("query_record") and append("core_materials", {**facts, "query_record":item["query_record"]}):
            continue
        if not append("core_materials", facts):
            break
    if brief.get("recipe_decisions"):
        for point in reversed(brief["recipe_decisions"]):
            if not append("recipe_decisions", point):
                break

    if escalations := brief.get("subagent_rejection_escalations"):
        packet["subagent_rejection_escalations"] = []
        for esc in escalations:
            compact_esc = {
                k: esc[k] for k in (
                    "module_instance_id", "open_key", "module_status", "report_ref",
                    "escalated_to", "categories", "total_structural_rejections",
                    "terminal_repair_limits_hit", "completed_result_refs",
                ) if k in esc
            }
            if esc.get("recent_rejections"):
                compact_esc["latest_rejection"] = esc["recent_rejections"][-1]
            if not append("subagent_rejection_escalations", compact_esc):
                break
        if not packet["subagent_rejection_escalations"]:
            packet.pop("subagent_rejection_escalations", None)

    if prereqs := brief.get("prerequisite_receipts"):
        packet["prerequisite_receipts"] = []
        for entry in prereqs:
            if not append("prerequisite_receipts", entry):
                compact = {
                    k: entry[k] for k in ("logical_key", "blocked", "retries_used", "max_retries")
                    if k in entry
                }
                rec = entry.get("receipt") or {}
                if rec.get("missing_prerequisite"):
                    compact["missing_prerequisite"] = rec["missing_prerequisite"]
                if not append("prerequisite_receipts", compact):
                    break
        if not packet["prerequisite_receipts"]:
            packet.pop("prerequisite_receipts", None)

    if findings := brief.get("research_topic_findings"):
        for finding in reversed(findings):
            if not append("research_topic_findings", finding):
                break
    if brief.get("research_intents"):
        allowance = room // 6
        for route in brief["research_intents"]:
            summary = {key: route[key] for key in ("intent", "revision", "phase", "binding_state")}
            summary["question"] = _excerpt(route["question"], 100)
            if wait := route.get("capability_wait"):
                summary["capability"] = wait["capability"]
            if ready := route.get("capability_ready"):
                summary.update(catalog_status=ready["status"], ready_event=ready["event_id"])
            allowance -= _size(summary)
            if allowance < 0 or not append("research_intents", summary):
                break

    has_brief_cs = bool(brief.get("capability_summary"))
    cs_in_pkt = packet.get("capability_summary") if isinstance(packet.get("capability_summary"), dict) else None
    from . import capability_summary as _cs_cap
    cs_has_cards = _cs_cap.summary_has_cards(cs_in_pkt)
    cs_is_unified = bool(cs_in_pkt is not None and isinstance(cs_in_pkt.get("discovery"), dict))
    backfill_keys = (
        ("module_catalog", "materials", "capabilities", "branches", "claims")
        if refresh
        else ("module_catalog", "materials", "capabilities", "branches", "nodes", "claims", "observations")
    )
    for key in backfill_keys:
        if key == "module_catalog":
            # Enforce the unified 1,536 B discovery ceiling unconditionally — EVEN when
            # capability_summary is absent or empty (cs_bytes=0) — and never double-append
            # when discovery yielded, folded to entry_only, or already packs modules in A3.
            if has_brief_cs and (not cs_has_cards or cs_is_unified):
                continue
            cs_bytes = _size(cs_in_pkt) if cs_in_pkt is not None else 0
            _cap_module_catalog(
                brief.get("module_catalog", []),
                cs_bytes=cs_bytes,
                cap_limit=_cs_cap.MAX_SUMMARY_BYTES,
                accept_fn=lambda item: append("module_catalog", item),
                context_pkt=brief,
            )
            continue
        if key == "claims" and predictions:
            # Keep complete proofs when they fit together. A prefix depends on
            # registration order and can silently hide the only adverse test.
            candidate = {**packet, "claims": brief["claims"]}
            candidate.pop("claim_overview", None)
            if _size(candidate) <= room:
                packet.pop("claim_overview", None)
                packet["claims"] = brief["claims"]
            continue
        for item in brief.get(key, []):
            if key == "nodes" and item.get("node_id") in shown_failures:
                continue
            if key == "observations" and (item.get("artifact_ref") in placed or id(item) in shown_statistics_observations):
                continue
            to_add = _compact_refresh_capability(item) if (refresh and key == "capabilities") else item
            if not append(key, to_add):
                break
    tail_keys = (
        ("analysis_methods", "analysis_methods_omitted_count", "previous_decision", "catalog_view", "module_catalog_view", "intent")
        if refresh
        else ("analysis_methods", "analysis_methods_omitted_count", "previous_decision", "catalog_view", "module_catalog_view",
              "research_progress", "intent", "trigger")
    )
    for key in tail_keys:
        if key not in brief:
            continue
        old = packet.get(key)
        packet[key] = brief[key]
        if _size(packet) > room:
            if old is None and key not in ("previous_decision",):
                packet.pop(key)
            else:
                packet[key] = old
    if refresh:
        # Paginated refresh: place compact observation handles (ZERO verified_metrics so deferred
        # readings never fabricate receipts), record exact omission counts, then fit endpoint rows
        # within the soft refresh budget (or full room for explicit comparison endpoints).
        after_cursor = int(refresh.get("after_cursor") or 0)
        ep_soft_room = min(room, max(0, _REFRESH_ENDPOINT_SOFT_BUDGET_WITH_PREFIX - len(PREFIX.encode("utf-8"))))
        for group, original, key in refresh_deferred_obs_items:
            ref = original[key]
            existing = placed.get(ref)
            if existing is not None:
                # Merge endpoint handle metadata INTO the single existing observation card
                # (never duplicate observation cards or double-emit exposure receipts!).
                for mkey, mval in (("endpoint_total", original["endpoint_total"]), ("pending_endpoints", True)):
                    if mkey not in existing:
                        existing[mkey] = mval
                        if _size(packet) > room:
                            del existing[mkey]
                for name in ("status", "module_instance_id", "event_id", "node_id", "source_job_id", "applicability", "counterevidence"):
                    if name in original and name not in existing:
                        existing[name] = original[name]
                        if _size(packet) > room:
                            del existing[name]
                if ref not in packet["evidence_refs"]:
                    append("evidence_refs", ref)
                continue
            summary = {key: ref, "endpoint_total": original["endpoint_total"], "pending_endpoints": True}
            if not append(group, summary):
                packet["endpoints_available_in_full_brief"] = True
                if _size(packet) > room:
                    packet.pop("endpoints_available_in_full_brief")
                continue
            placed[ref] = summary
            if ref not in packet["evidence_refs"]:
                append("evidence_refs", ref)
            for name in ("status", "module_instance_id", "event_id", "node_id", "source_job_id", "applicability", "counterevidence"):
                if name in original and name not in summary:
                    summary[name] = original[name]
                    if _size(packet) > room:
                        del summary[name]
        # Include compact locators for post-cursor non-endpoint observations that reference an artifact
        # (e.g. v62.source.reviewed) without copying multi-KB observation bodies or verified_metrics.
        for obs in reversed(brief.get("observations", ())):
            if int(obs.get("event_id") or 0) <= after_cursor:
                continue
            if obs.get("event") == "v6.decision.superseded":
                continue
            ref = obs.get("artifact_ref")
            if not ref or ref in placed or id(obs) in shown_statistics_observations:
                continue
            compact_obs = _compact_refresh_observation(obs)
            if append("observations", compact_obs):
                placed[ref] = compact_obs
                if ref not in packet["evidence_refs"]:
                    append("evidence_refs", ref)
        # Accurate omission counts distinguishing genuinely omitted items from compact handles.
        omitted_nodes = max(0, len(brief.get("nodes", ())) - len(packet["nodes"]))
        if omitted_nodes:
            packet["nodes_omitted_count"] = omitted_nodes
            if _size(packet) > room:
                packet.pop("nodes_omitted_count", None)
        omitted_obs = max(0, len(brief.get("observations", ())) - len(packet["observations"]))
        if omitted_obs:
            packet["observations_omitted_count"] = omitted_obs
            if _size(packet) > room:
                packet.pop("observations_omitted_count", None)
        # Fit endpoint rows into placed observation handles:
        # 1) Comparison-preferred endpoints may use up to full room;
        # 2) Routine endpoints fill up to ep_soft_room, leaving remaining rows deferred via pending_endpoints.
        for group, original, key in refresh_deferred_obs_items:
            ref = original[key]
            summary = placed.get(ref)
            if summary is None:
                continue
            pref_keys = refresh_preferred.get(ref, ())
            all_rows = sorted(original.get("endpoint_rows", ()), key=lambda r: r["key"] not in pref_keys)
            if pref_keys:
                pref_rows = [r for r in all_rows if r["key"] in pref_keys]
                other_rows = [r for r in all_rows if r["key"] not in pref_keys]
                endpoints.fit(summary, pref_rows, original["endpoint_total"], lambda: _size(packet) <= room)
                if other_rows and _size(packet) <= ep_soft_room:
                    already = list(summary.get("endpoint_rows", ()))
                    endpoints.fit(summary, [*already, *other_rows], original["endpoint_total"], lambda: _size(packet) <= ep_soft_room)
            else:
                if _size(packet) <= ep_soft_room:
                    endpoints.fit(summary, all_rows, original["endpoint_total"], lambda: _size(packet) <= ep_soft_room)
        if any(o.get("pending_endpoints") for o in packet["observations"]):
            packet["endpoints_available_in_full_brief"] = True
            if _size(packet) > room:
                packet.pop("endpoints_available_in_full_brief", None)
    # Optional headers and JSON escaping can exhaust even the reduced page.
    # Preserve the complete brief and its read handle when a card no longer fits.
    if "pending_guidance_requests" in packet and _size(packet) > room:
        requests = packet.pop("pending_guidance_requests")
        packet["pending_guidance_count"] = len(requests)
        packet["pending_guidance_requests"] = []
        for request in requests:
            if not append("pending_guidance_requests", {k: request[k] for k in
                    ("guidance_id", "module_instance_id", "reply_tool") if k in request}):
                break
    if "observation_equivalences" in packet and _size(packet) > room:
        del packet["observation_equivalences"]
        packet["observation_equivalences_in_full_brief"] = True
        if _size(packet) > room:
            del packet["observation_equivalences_in_full_brief"]
    if "claim_overview" in packet:
        # Old measurements can remain in a claim after the observation has
        # left this cursor window. The overview cannot confer a read receipt.
        delivered = {(entry.get(key), r.get("id"))
                     for group, key in (("observations", "artifact_ref"), ("module_reports", "report_ref"))
                     for entry in packet[group] for r in entry.get("endpoint_rows", ())}
        if any("comparison_value" in r and (r["artifact_ref"], r["metric_id"]) not in delivered
               for r in overview["checks"]):
            from .v623_endpoint_use import CITATION_HELP
            overview["citation_help"] = CITATION_HELP
            if _size(packet) > room:
                del overview["citation_help"]
    if conn is not None and "scientific_settlements" in packet:
        annotated = annotate_settlement_receipts_for_delivery(conn, brief["run_id"], packet)
        if _size(annotated) <= room:
            packet = annotated
        else:
            compact_ann = annotate_settlement_receipts_for_delivery(
                conn, brief["run_id"], packet, include_summary_location=False
            )
            if _size(compact_ann) <= room:
                packet = compact_ann
    return full, packet


def install_refresh(tx, prepared, full, packet, limit):
    """Bind the two known reference fields after winning the task CAS."""
    from .v6_native import PREFIX

    placeholder = full["full_brief_ref"]
    ref = ArtifactService(tx).install_prepared(prepared).artifact_ref
    if _size(ref) != _size(placeholder):
        raise RuntimeError("Changed reference width would invalidate Lead pagination")
    for doc in (full, packet):
        doc["full_brief_ref"] = ref
        refs = doc["evidence_refs"]
        refs[refs.index(placeholder)] = ref
        if placeholder in ids.canonical_json(doc):
            raise RuntimeError("Unbound Lead brief reference")
    if len(PREFIX.encode("utf-8")) + _size(packet) > limit:
        raise RuntimeError("Refreshed Lead packet exceeds its delivery limit")
