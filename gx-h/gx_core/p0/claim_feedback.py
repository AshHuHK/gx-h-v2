"""Safe, transient guidance for the author of a rejected scientific claim."""
from dataclasses import dataclass

from ..errors import ScopeDenied


_HINTS = {
    "claim_fields": "Use the documented claim fields. Supply missing fields and remove unknown keys.",
    "claim_type": "Use the native JSON type shown. Reference arrays need distinct nonempty strings.",
    "claim_level": "Choose a documented level representing your scientific assessment.",
    "claim_prediction": "Check the prediction against the declared target, method, inputs and comparison rule.",
    "claim_grade": "Check the grade's named sources, their roles and required receipts.",
    "claim_scope": "Verify the population and conditions against the cited acquisitions. Preserve deliberate restrictions.",
    "claim_previous": "Review the current version of this same claim in the decision context and any new counterevidence before revising.",
    "claim_references": "Check each unavailable position against this decision's evidence. Keep the actual source of the calculation.",
    "claim_origin": "A derived source cannot support a new citation. Review its upstream evidence and any withdrawals before continuing.",
    "claim_ground": "Raw inputs and execution records cannot establish direction under the stated conditions. Keep exploratory interpretations open or cite applicable evidence.",
    "claim_number": "For a measured value cite a declared metric using {{metric:metric_id}}. Keep the source, unit and scope consistent.",
    "claim_metric": "Select a unique declared reading from the cited outputs. Check the metric name, value, unit and scope.",
    "claim_criterion": "Check the registered rule and threshold. Use {{criterion}} only with a structured prediction.",
}


@dataclass(frozen=True)
class Correction:
    reason: str
    field: str
    context: dict

    def reply(self, code):
        reasons = dict.fromkeys([self.reason, *(issue["reason"] for issue in self.context.get("issues", ()))])
        hints = {reason: _HINTS[reason] for reason in reasons}
        if "claim_number" in hints and self.context.get("issues") and not self.context.get("available_metrics"):
            hints["claim_number"] = (
                "No declared metric is available. Keep exploratory values in the cited analysis or rationale. "
                "Describe the rule in criteria and point to its thresholds in the analysis.")
        hint = " ".join(hints.values())
        if any(item["status"] == "own_unfrozen" for item in self.context.get("references", ())):
            hint += (" For own_unfrozen, read the missing full-body bytes with gx_read_artifact(ref, offset=<next_offset>) "
                     "in this turn (pointer/index reads browse only). After confirmed delivery cite it as analysis, "
                     "not as a separate observation. Do not repeat the calculation or create a job.")
        return dict(code=code, error=f"{code}: {hint}", reason=self.reason, field=self.field, **self.context)


def explain(error, reason, field, **context):
    # A typed annotation stays out of serialized GxError.details. Only validator-owned
    # field names, shapes, positions and declared metric IDs may enter this object.
    error.claim_correction = Correction(reason, field, context)
    return error


def received_metric_details(conn, binding, evidence_refs, metrics=None, *, limit=8):
    """Return uniquely-matched, already-received metric locators/units for this actor.

    Strictly scoped to already-authorized same-run ``evidence_refs`` whose artifact kind is
    verified in ``artifacts`` (fail-closed if missing or cross-run). For ``module_report_bundle``
    sources, ONLY explicit endpoint receipts (``v623_exposure.received`` with exact ``row_matches``
    or ``metric_ref`` match) qualify (partial byte pages never suffice). For other known-kind
    same-run artifacts, requires either an endpoint receipt or confirmed full-JSON delivery
    (``unit='json'``). Never parses or probes unrelated uncited sources, never auto-fills values,
    and omits any ``metric_id`` that collides across distinct measurements (including unavailable
    ``gx.metric_unavailable/1`` entries, matching ``v621_metrics`` ambiguity rules).
    """
    from . import v621_metrics, v623_endpoints, v623_exposure

    run_id = binding.get("run_id")
    thread_id = binding.get("thread_id")
    if not run_id or not thread_id or not evidence_refs:
        return []
    cited_list = list(dict.fromkeys(r for r in evidence_refs if isinstance(r, str) and r))
    if not cited_list:
        return []
    marks = ",".join("?" for _ in cited_list)
    art_kinds = {
        r[0]: r[1]
        for r in conn.execute(
            f"SELECT artifact_ref, kind FROM artifacts WHERE run_id=? AND artifact_ref IN ({marks})",
            (run_id, *sorted(cited_list)),
        ).fetchall()
    }
    valid_cited = [ref for ref in cited_list if ref in art_kinds]
    if not valid_cited:
        return []
    valid_cited_set = set(valid_cited)

    # Parse each authorized same-run cited source at most once, retaining both SCHEMA and MISSING rows.
    pairs = []
    schema_by_source = {ref: [] for ref in valid_cited}
    if metrics is None:
        cache = {}
        for ref in valid_cited:
            try:
                entries = v621_metrics._cited(conn, run_id, [ref], cache)
            except Exception:
                continue
            for m in entries:
                if not isinstance(m, dict):
                    continue
                pairs.append((ref, m))
                if m.get("schema") == v621_metrics.SCHEMA and isinstance(m.get("metric_ref"), str) and m.get("metric_ref"):
                    schema_by_source[ref].append(m)
    else:
        for m in metrics:
            if not isinstance(m, dict):
                continue
            src = m.get("source_ref") or m.get("artifact_ref")
            if isinstance(src, str) and src in valid_cited_set:
                target = src
            elif len(cited_list) == 1 and cited_list[0] in valid_cited_set:
                target = cited_list[0]
            else:
                continue
            pairs.append((target, m))
            if m.get("schema") == v621_metrics.SCHEMA and isinstance(m.get("metric_ref"), str) and m.get("metric_ref"):
                schema_by_source[target].append(m)
    if not pairs:
        return []

    # Build per-source compact-row lookup strictly for cited sources so v623_exposure.received
    # never touches unrelated sources while preserving exact row_matches verification.
    source_rows = {}
    for ref, entries in schema_by_source.items():
        if not entries:
            continue
        try:
            compact = v623_endpoints.compact_rows(entries)
            source_rows[ref] = {m["metric_ref"]: row for m, row in zip(entries, compact, strict=True)}
        except Exception:
            # Minimal entries (e.g. missing display) still allow explicit metric_ref matching without dropping other sources.
            source_rows[ref] = {m["metric_ref"]: None for m in entries}

    received_eps = set()
    if source_rows and binding.get("task_id") and binding.get("lease_id") and binding.get("turn_id"):
        try:
            received_eps = set(
                v623_exposure.received(
                    conn,
                    run_id=run_id,
                    task_id=binding["task_id"],
                    lease_id=binding["lease_id"],
                    thread_id=thread_id,
                    turn_id=binding["turn_id"],
                    by_source=True,
                    source_rows=source_rows,
                ).keys()
            )
        except Exception:
            received_eps = set()
    full_json_delivered = {
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT subject_id FROM events WHERE run_id=? AND kind='gx.evidence.delivered' "
            "AND json_extract(payload_json,'$.observed_stage')='TOOL_OUTPUT_CONFIRMED' "
            "AND json_extract(payload_json,'$.reader_id')=? "
            "AND json_extract(payload_json,'$.range_spec.unit')='json'",
            (run_id, thread_id),
        ).fetchall()
        if r[0] in valid_cited_set
    }

    # Track uniqueness across ALL cited SCHEMA and MISSING entries so ambiguity strictly matches
    # v621_metrics.py (where unavailable copies with the same metric_id still trigger ambiguity).
    all_sig_by_id = {}
    ambiguous = set()
    received_by_id = {}
    for cited_ref, m in pairs:
        if cited_ref not in art_kinds:
            continue
        m_schema = m.get("schema")
        if m_schema not in (v621_metrics.SCHEMA, v621_metrics.MISSING):
            continue
        mid = m.get("metric_id")
        if not (isinstance(mid, str) and v621_metrics.NAME.fullmatch(mid)):
            continue
        mref = m.get("metric_ref")
        unit = m.get("unit") if isinstance(m.get("unit"), str) else None
        identity = (
            ("mref", mref)
            if isinstance(mref, str) and mref
            else ("sig", m_schema, unit, m.get("artifact_ref") or cited_ref, m.get("scope"), m.get("object_id") or m.get("candidate_id"))
        )
        if mid in all_sig_by_id and all_sig_by_id[mid] != identity:
            ambiguous.add(mid)
        else:
            all_sig_by_id[mid] = identity
        if m_schema != v621_metrics.SCHEMA:
            continue
        via_ep = isinstance(mref, str) and (cited_ref, mref) in received_eps
        via_full_json = art_kinds[cited_ref] != "module_report_bundle" and cited_ref in full_json_delivered
        if via_ep or via_full_json:
            received_by_id.setdefault(mid, (unit, cited_ref))
    out = []
    for mid in sorted(received_by_id):
        if mid in ambiguous:
            continue
        unit, src = received_by_id[mid]
        entry = {"metric_id": mid, "source_ref": src}
        if unit:
            entry["unit"] = unit
        out.append(entry)
        if len(out) >= limit:
            break
    return out


def attach_received_metrics(conn, binding, evidence_refs, correction):
    """Attach uniquely-matched received metric units/sources to an existing claim Correction."""
    if correction is None or not isinstance(correction.context, dict):
        return
    if not correction.context.get("available_metrics"):
        return
    details = received_metric_details(conn, binding, evidence_refs)
    if details:
        correction.context["received_metrics"] = details


def json_type(value):
    return {str: "string", list: "array", dict: "object", bool: "boolean", type(None): "null"}.get(type(value), "number")


def require_sources(conn, run, refs, thread):
    from . import derived_handoff, harness_policy
    if harness_policy.current(conn, run):
        try:
            derived_handoff.require_origins(conn, run, refs, recipient=thread)
        except ScopeDenied as exc:
            explain(exc, "claim_origin", "evidence_refs")
            raise


def require_references(conn, binding, scope, refs, visible):
    """Accept delivered analysis only for this citation. Keep the prediction and task scopes frozen."""
    from . import derived_handoff, harness_policy, python_transform, v621_policy, v62_maturity
    if set(refs) <= visible:
        return
    run = binding["run_id"]
    enabled = (scope == "run" and harness_policy.current(conn, run)
               and v621_policy.science_execution(conn, run) and v62_maturity.enrolled(conn, run))
    candidates = set(python_transform.scope_refs(conn, run, scope)) if enabled else set()

    def classify(ref):
        if ref in visible:
            return "presented", None
        if ref not in candidates:
            return "unavailable", None
        try:
            leaves = derived_handoff.require_origins(conn, run, [ref], recipient=binding["thread_id"],
                                                     owner=binding, visible=visible)
            if leaves and leaves.keys() <= visible:
                if derived_handoff.immediate_refs(conn, binding, [ref]):
                    return "analysis", None
                # Owned derived artifact has visible upstream origins but lacks full-body delivery receipt.
                from . import evidence_delivery, v62_sources
                receipts = evidence_delivery.receipt_metadata(
                    conn, run, v62_sources.head_seq(conn), binding["thread_id"], ref,
                    kinds=("DOCUMENT", "RAW_SPAN"),
                    pool_id=evidence_delivery.receipt_pool(conn, run, binding["thread_id"]),
                )
                matched = [
                    f for f in receipts
                    if (f.get("task_id"), f.get("lease_id"), f.get("thread_id"))
                    == (binding["task_id"], binding["lease_id"], binding["thread_id"])
                ]
                _, next_off, total_bytes = derived_handoff.missing_full_body_offset(conn, ref, matched)
                gap = {"ref": ref, "next_offset": 0 if next_off is None else next_off}
                if total_bytes is not None:
                    gap["total_bytes"] = total_bytes
                return "own_unfrozen", gap
        except ScopeDenied as exc:
            if (exc.details or {}).get("reason") == "derived_delivery_required":
                missing = (exc.details or {}).get("missing_full_body") or ()
                gap = next((m for m in missing if m.get("ref") == ref), None)
                return "own_unfrozen", gap
        return "unavailable", None

    classified = [classify(ref) for ref in refs]
    statuses = [st for st, _ in classified]
    accepted = {"presented", "analysis"}
    if set(statuses) <= accepted:
        return
    # Keep an actionable failure even after a long prefix of valid references.
    indices = sorted(range(len(refs)), key=lambda i: statuses[i] in accepted)[:8]
    rows = [dict(index=i, status=statuses[i]) for i in sorted(indices)]
    missing_offsets = []
    for i in sorted(indices):
        gap = classified[i][1]
        if isinstance(gap, dict):
            entry = {"index": i, "next_offset": gap.get("next_offset", 0)}
            if "total_bytes" in gap:
                entry["total_bytes"] = gap["total_bytes"]
            missing_offsets.append(entry)
    extra = {}
    if missing_offsets:
        extra["missing_full_body"] = missing_offsets
    if any(st == "unavailable" for st in statuses):
        extra["presented_evidence_count"] = len(visible)
    raise explain(ScopeDenied("claim cites evidence outside the presented context"),
                  "claim_references", "evidence_refs", references=rows, omitted_count=len(refs) - len(rows), **extra)
