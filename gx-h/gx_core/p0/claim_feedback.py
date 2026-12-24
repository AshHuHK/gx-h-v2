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

    Strictly scoped to already-authorized ``evidence_refs`` whose delivery is confirmed for
    ``binding['thread_id']``. For ``module_report_bundle`` sources, ONLY explicit endpoint
    receipts (``v623_exposure.received`` keyed by ``(report_ref, metric_ref)``) qualify
    (partial byte pages never suffice). For other artifacts, requires either an explicit
    endpoint receipt or confirmed full-JSON delivery (``unit='json'``). Never probes
    unauthorized artifacts, never auto-fills values, and omits any ``metric_id`` that
    collides across multiple distinct measurements (``metric_ref`` / unit / source / scope).
    """
    from . import v621_metrics, v623_exposure

    run_id = binding.get("run_id")
    thread_id = binding.get("thread_id")
    if not run_id or not thread_id or not evidence_refs:
        return []
    cited_list = list(dict.fromkeys(r for r in evidence_refs if isinstance(r, str) and r))
    if not cited_list:
        return []
    cited_set = set(cited_list)
    marks = ",".join("?" for _ in cited_list)
    art_kinds = {
        r[0]: r[1]
        for r in conn.execute(
            f"SELECT artifact_ref, kind FROM artifacts WHERE run_id=? AND artifact_ref IN ({marks})",
            (run_id, *sorted(cited_list)),
        ).fetchall()
    }
    received_eps = set()
    if binding.get("task_id") and binding.get("lease_id") and binding.get("turn_id"):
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
        if r[0] in cited_set
    }
    pairs = []
    if metrics is None:
        cache = {}
        for ref in cited_list:
            try:
                entries = v621_metrics._cited(conn, run_id, [ref], cache)
            except Exception:
                continue
            for m in entries:
                pairs.append((ref, m))
    else:
        for m in metrics:
            if not isinstance(m, dict):
                continue
            src = m.get("source_ref") or m.get("artifact_ref")
            if isinstance(src, str) and src in cited_set:
                pairs.append((src, m))
            elif len(cited_list) == 1:
                pairs.append((cited_list[0], m))
    if not pairs:
        return []
    # Track uniqueness across ALL cited valid metrics so collisions (even with unreceived copies) are omitted.
    all_sig_by_id = {}
    ambiguous = set()
    received_by_id = {}
    for cited_ref, m in pairs:
        if not isinstance(m, dict) or m.get("schema") != v621_metrics.SCHEMA:
            continue
        mid = m.get("metric_id")
        if not (isinstance(mid, str) and v621_metrics.NAME.fullmatch(mid)):
            continue
        mref = m.get("metric_ref")
        unit = m.get("unit") if isinstance(m.get("unit"), str) else None
        identity = (
            ("mref", mref)
            if isinstance(mref, str) and mref
            else ("sig", unit, m.get("artifact_ref") or cited_ref, m.get("scope"), m.get("object_id") or m.get("candidate_id"))
        )
        if mid in all_sig_by_id and all_sig_by_id[mid] != identity:
            ambiguous.add(mid)
        else:
            all_sig_by_id[mid] = identity
        via_ep = isinstance(mref, str) and (cited_ref, mref) in received_eps
        via_full_json = art_kinds.get(cited_ref) != "module_report_bundle" and cited_ref in full_json_delivered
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
            if leaves and leaves.keys() <= visible and derived_handoff.immediate_refs(conn, binding, [ref]):
                return "analysis", None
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
    extra = {"missing_full_body": missing_offsets} if missing_offsets else {}
    raise explain(ScopeDenied("claim cites evidence outside the presented context"),
                  "claim_references", "evidence_refs", references=rows, omitted_count=len(refs) - len(rows), **extra)
