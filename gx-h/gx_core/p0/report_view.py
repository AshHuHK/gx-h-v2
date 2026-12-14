"""The evidence and authorship projected by the host for a single report."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

EVIDENCE_LAYERS_SCHEMA = "gx.evidence_layers/1"
RENDERER_VERSION = "gx.report_renderer/1"
_DIVERGENT_VERDICTS = frozenset({"CONTRADICTED", "REJECTED"})


def external_qualifiers(prediction):
    """Use the frozen dimensions in both displays. A label alone is not an identity."""
    from .v623_chronology import _dimensions
    endpoint = prediction.get("external_endpoint")
    return (_dimensions(endpoint) or {}) if isinstance(endpoint, dict) else {}


class ViewRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Interpretation(ViewRecord):
    author: Literal["Lead"] = "Lead"
    decision_ref: str
    conclusion: str
    rationale: str
    limitations: list[str]


class Reference(ViewRecord):
    source_ref: str
    source_sha256: str
    complete_paragraph: bool | None = None
    delivery_kind: Literal["RAW_SPAN", "SUMMARY", "DOCUMENT"]
    status: Literal["ELIGIBLE", "INELIGIBLE", "UNKNOWN"]
    reason_code: str
    reader_seat: str
    recipient_seat: str
    event_seq: int
    parser_version: str | None = None
    range_spec: dict[str, JsonValue] | None = None
    original_bytes: tuple[int, int] | None = None
    locator: str = ""
    quote: str | None = None
    summary: str | None = None


class ClaimLink(ViewRecord):
    claim: str
    source_ref: str
    source_sha256: str
    record_ref: str
    locator: str
    direction: str
    verdict: str | None = None


class Reading(BaseModel):
    """Keep domain-defined operands and units with the original metric row."""
    model_config = ConfigDict(frozen=True, extra="allow")
    metric_id: str
    value: JsonValue = None
    display: str | None = None
    unit: str | None = None
    source_ref: str | None = None
    cite: str | None = None


class Measurement(BaseModel):
    model_config = ConfigDict(frozen=True, extra="allow")
    metric_id: str
    status: str
    source_artifact_ref: str | None = None
    value: JsonValue = None
    raw_display: str | None = None


class EvidenceSections(ViewRecord):
    schema_version: Literal["gx.report_view/1"] = "gx.report_view/1"
    scope_id: str | None = None
    as_of_seq: int
    rule_version: str
    recipient_seat: Literal["LEAD"] = "LEAD"
    interpretation: Interpretation
    references: list[Reference] = Field(default_factory=list)
    claims: list[ClaimLink] = Field(default_factory=list)
    formal_summary: str = ""
    metrics: list[Reading] = Field(default_factory=list)
    measurements: list[Measurement] = Field(default_factory=list)
    inventory_summary: str = ""
    material_counts: dict[str, int] = Field(default_factory=dict)


class ExecutionRecord(ViewRecord):
    """Layer 1 — Process execution facts (separate from scientific verification)."""
    job_id: str
    capability: str
    status: str
    node_id: str | None = None
    output_refs: list[str] = Field(default_factory=list)


class VerificationRecord(ViewRecord):
    """Layer 2 — Independent backend / plugin verification verdict (separate from execution)."""
    job_id: str
    capability: str
    overall_verdict: str
    verifier_id: str | None = None
    verifier_digest: str | None = None
    verifier_scope: str | None = None
    operator_version: str | None = None
    receipt_ref: str | None = None
    receipt_sha256: str | None = None
    schema_valid: bool | None = None
    evaluation_error: dict[str, JsonValue] | None = None
    eligible_member_count: int = 0
    blocked_member_count: int = 0


class ExecutionLayer(ViewRecord):
    jobs: list[ExecutionRecord] = Field(default_factory=list)
    succeeded_count: int = 0
    failed_count: int = 0


class ScopeCorrectionRecord(ViewRecord):
    """Member-level review/scope correction preserved separately from job-level verdicts."""
    job_id: str
    member_id: str | None = None
    structure_sha256: str | None = None
    criteria_sha256: str | None = None
    downstream_purpose: str | None = None
    review_receipt_ref: str | None = None
    review_receipt_sha256: str | None = None
    effective_status: str | None = None
    effective_reason: str | None = None


class VerificationLayer(ViewRecord):
    receipts: list[VerificationRecord] = Field(default_factory=list)
    scope_corrections: list[ScopeCorrectionRecord] = Field(default_factory=list)
    verified_count: int = 0
    contradicted_count: int = 0
    unassessed_count: int = 0
    not_applicable_count: int = 0
    has_execution_verification_divergence: bool = False
    sealed_in_document: bool = True


class ObservationLayer(ViewRecord):
    """Layer 3 — Measured readings, formal measurements, and delivered original references."""
    readings: list[Reading] = Field(default_factory=list)
    measurements: list[Measurement] = Field(default_factory=list)
    eligible_references: list[Reference] = Field(default_factory=list)
    diagnostic_references: list[Reference] = Field(default_factory=list)
    material_counts: dict[str, int] = Field(default_factory=dict)
    formal_summary: str = ""
    inventory_summary: str = ""


class JudgmentLayer(ViewRecord):
    """Layer 4 — Authorial Lead interpretation, claims, and quarantine status."""
    interpretation: Interpretation
    claims: list[ClaimLink] = Field(default_factory=list)
    quarantined: bool = False
    overclaim_detected: bool = False
    decision_ref: str = ""


class EvidenceLayers(ViewRecord):
    """Read-only four-way semantic projection over existing immutable GX records.

    Strictly separates Execution, Verification, Observation, and Judgment without
    altering any archived report bytes or introducing parallel storage tables.
    """
    schema_version: Literal["gx.evidence_layers/1"] = EVIDENCE_LAYERS_SCHEMA
    renderer_version: str = RENDERER_VERSION
    scope_id: str | None = None
    as_of_seq: int
    rule_version: str
    execution: ExecutionLayer
    verification: VerificationLayer
    observation: ObservationLayer
    judgment: JudgmentLayer


def _job_capability_label(entry: dict[str, Any]) -> str:
    cap = entry.get("capability")
    if isinstance(cap, str) and cap:
        return cap
    method = entry.get("method")
    if isinstance(method, dict) and method.get("id") and method.get("version"):
        return f"{method['id']}@{method['version']}"
    cid = entry.get("capability_id") or ""
    cver = entry.get("capability_version") or ""
    return f"{cid}@{cver}" if cid and cver else str(cid or "")


def build_execution_and_verification_layers(
    exec_by_job: dict[str, ExecutionRecord],
    verif_by_job: dict[str, VerificationRecord],
    *,
    scope_corrections: list[ScopeCorrectionRecord] | None = None,
    sealed_in_document: bool = True,
) -> tuple[ExecutionLayer, VerificationLayer]:
    jobs_list = list(exec_by_job.values())
    receipts_list = list(verif_by_job.values())
    corrections_list = list(scope_corrections or ())
    exec_layer = ExecutionLayer(
        jobs=jobs_list,
        succeeded_count=sum(1 for j in jobs_list if j.status in ("SUCCEEDED", "REUSED")),
        failed_count=sum(1 for j in jobs_list if j.status in ("FAILED", "CANCELLED")),
    )
    divergent = any(
        (j := exec_by_job.get(r.job_id)) is not None
        and j.status in ("SUCCEEDED", "REUSED")
        and r.overall_verdict in _DIVERGENT_VERDICTS
        for r in receipts_list
    )
    verif_layer = VerificationLayer(
        receipts=receipts_list,
        scope_corrections=corrections_list,
        verified_count=sum(1 for r in receipts_list if r.overall_verdict in ("VERIFIED", "BACKBONE_ONLY_VERIFIED")),
        contradicted_count=sum(1 for r in receipts_list if r.overall_verdict in ("CONTRADICTED", "REJECTED")),
        unassessed_count=sum(1 for r in receipts_list if r.overall_verdict == "UNASSESSED"),
        not_applicable_count=sum(1 for r in receipts_list if r.overall_verdict == "NOT_APPLICABLE"),
        has_execution_verification_divergence=divergent,
        sealed_in_document=sealed_in_document,
    )
    return exec_layer, verif_layer


def _project_execution_and_verification(
    record: dict[str, Any],
) -> tuple[ExecutionLayer, VerificationLayer]:
    """Pure sealed-document projection of Execution and Verification (never queries custody)."""
    exec_by_job: dict[str, ExecutionRecord] = {}
    verif_by_job: dict[str, VerificationRecord] = {}
    has_sealed_verification_field = False

    # 1. Sealed jobs list.
    for item in record.get("jobs") or ():
        if not isinstance(item, dict) or not item.get("job_id"):
            continue
        jid = str(item["job_id"])
        cap = _job_capability_label(item)
        status = str(item.get("status") or "UNKNOWN")
        out_refs = [
            str(o["artifact_ref"])
            for o in (item.get("outputs") or ())
            if isinstance(o, dict) and o.get("artifact_ref")
        ]
        exec_by_job[jid] = ExecutionRecord(
            job_id=jid,
            capability=cap,
            status=status,
            node_id=item.get("node_id"),
            output_refs=out_refs,
        )
        receipt = item.get("sci_verification_receipt")
        skip = item.get("verification_skip")
        if isinstance(receipt, dict) and receipt.get("overall_scientific_verdict"):
            has_sealed_verification_field = True
            verif_by_job[jid] = VerificationRecord(
                job_id=jid,
                capability=cap,
                overall_verdict=str(receipt["overall_scientific_verdict"]),
                verifier_id=receipt.get("verifier_id"),
                verifier_digest=receipt.get("verifier_digest"),
                verifier_scope=receipt.get("verifier_scope"),
                operator_version=receipt.get("operator_version"),
                receipt_ref=receipt.get("artifact_ref"),
                receipt_sha256=receipt.get("sha256"),
                schema_valid=receipt.get("schema_valid") if type(receipt.get("schema_valid")) is bool else None,
                evaluation_error=receipt.get("evaluation_error") if isinstance(receipt.get("evaluation_error"), dict) else None,
                eligible_member_count=int(receipt.get("eligible_member_count") or 0),
                blocked_member_count=int(receipt.get("blocked_member_count") or 0),
            )
        elif isinstance(skip, dict) and skip.get("applicable") is False:
            has_sealed_verification_field = True
            verif_by_job[jid] = VerificationRecord(
                job_id=jid,
                capability=cap,
                overall_verdict="NOT_APPLICABLE",
                verifier_id=skip.get("verifier_id"),
                verifier_digest=skip.get("verifier_digest"),
                verifier_scope=skip.get("verifier_scope"),
                operator_version=skip.get("operator_version"),
            )

    # 1b. Sealed evidence_table.evaluation_records per-job scientific_receipt.
    ev_table = record.get("evidence_table")
    if isinstance(ev_table, dict):
        for rec in ev_table.get("evaluation_records") or ():
            if not isinstance(rec, dict) or not rec.get("job_id"):
                continue
            jid = str(rec["job_id"])
            if jid in verif_by_job:
                continue
            srec = rec.get("scientific_receipt")
            if not isinstance(srec, dict):
                continue
            summary = srec.get("summary") if isinstance(srec.get("summary"), dict) else {}
            verdict = summary.get("overall_scientific_verdict") or srec.get("overall_verdict")
            if not verdict:
                continue
            has_sealed_verification_field = True
            cap = str(rec.get("capability") or (exec_by_job[jid].capability if jid in exec_by_job else ""))
            sv = summary.get("schema_valid")
            err = summary.get("evaluation_error_detail")
            verif_by_job[jid] = VerificationRecord(
                job_id=jid,
                capability=cap,
                overall_verdict=str(verdict),
                verifier_id=summary.get("verifier_id") or srec.get("verifier_id"),
                verifier_digest=summary.get("verifier_digest") or srec.get("verifier_digest"),
                verifier_scope=summary.get("verifier_scope") or srec.get("verifier_scope"),
                operator_version=summary.get("operator_version") or srec.get("operator_version"),
                receipt_ref=srec.get("receipt_artifact_ref"),
                receipt_sha256=srec.get("receipt_sha256"),
                schema_valid=sv if type(sv) is bool else None,
                evaluation_error=err if isinstance(err, dict) else None,
                eligible_member_count=int(summary.get("eligible_member_count") or 0),
                blocked_member_count=int(summary.get("blocked_member_count") or 0),
            )

    # 1c. Sealed member-level structure_scope_corrections: keep at member granularity,
    # NEVER promote or collapse member corrections into a job-level overall_verdict!
    scope_corrections: list[ScopeCorrectionRecord] = []
    for corr in record.get("structure_scope_corrections") or ():
        if not isinstance(corr, dict) or not corr.get("job_id"):
            continue
        scope_corrections.append(
            ScopeCorrectionRecord(
                job_id=str(corr["job_id"]),
                member_id=str(corr["member_id"]) if corr.get("member_id") is not None else None,
                structure_sha256=str(corr["structure_sha256"]) if corr.get("structure_sha256") is not None else None,
                criteria_sha256=str(corr["criteria_sha256"]) if corr.get("criteria_sha256") is not None else None,
                downstream_purpose=str(corr["downstream_purpose"]) if corr.get("downstream_purpose") is not None else None,
                review_receipt_ref=str(corr["review_receipt_ref"]) if corr.get("review_receipt_ref") is not None else None,
                review_receipt_sha256=str(corr["review_receipt_sha256"]) if corr.get("review_receipt_sha256") is not None else None,
                effective_status=str(corr["effective_status"]) if corr.get("effective_status") is not None else None,
                effective_reason=str(corr["effective_reason"]) if corr.get("effective_reason") is not None else None,
            )
        )

    sealed = has_sealed_verification_field or bool(scope_corrections) or not exec_by_job
    return build_execution_and_verification_layers(
        exec_by_job,
        verif_by_job,
        scope_corrections=scope_corrections,
        sealed_in_document=sealed,
    )


class ReportView(ViewRecord):
    """One snapshot. The legacy envelope retains jobs, decisions and domain appendices."""
    sections: EvidenceSections
    record: dict[str, JsonValue]

    @classmethod
    def from_document(cls, document):
        record = dict(document)
        sections = record.pop("report_view", None)
        if sections is None:
            # An already exported record can still be read without constructing new evidence.
            final = record["final_decision"]
            rendered = final["rendered"]
            enzyme = record.get("enzyme_formal_summary") or {}
            grounded = record.get("grounded_presentation") or {}
            summary = "\n\n".join(dict.fromkeys(s for s in (enzyme.get("grounded_summary"),
                grounded.get("summary") if grounded.get("grounded_from_evidence_table") else None,
                (record.get("formal_reading_audit") or {}).get("formal_summary")) if s))
            sections = EvidenceSections(
                scope_id=record.get("run_id"), as_of_seq=record["closure"]["closed_event"], rule_version="archived",
                interpretation=Interpretation(decision_ref=final.get("decision_ref", ""),
                    conclusion=rendered["reason"], rationale=rendered["rationale"],
                    limitations=rendered.get("unresolved", [])),
                formal_summary=summary, measurements=(record.get("evidence_table") or {}).get("rows", []),
                metrics=record.get("formal_readings", []), inventory_summary=record.get("source_inventory_summary", ""),
                material_counts=record.get("source_record_counts", {}))
        return cls(record=record, sections=sections)

    def document(self):
        return {**self.record, "report_view": self.sections.model_dump(mode="json")}

    @property
    def quarantined_interpretation(self) -> bool:
        return bool((self.record.get("grounded_presentation") or {}).get("overclaim_detected"))

    def evidence_layers(
        self,
        *,
        renderer_version: str = RENDERER_VERSION,
    ) -> EvidenceLayers:
        """Project Execution, Verification, Observation, and Judgment strictly from this sealed document.

        Pure read-only renderer view: never queries the custody ledger and never mutates bytes.
        For cursor-exact live custody projections, use ``object_envelope.project_evidence_layers(conn, ...)``.
        """
        sec = self.sections
        execution, verification = _project_execution_and_verification(self.record)
        observation = ObservationLayer(
            readings=list(sec.metrics),
            measurements=list(sec.measurements),
            eligible_references=[r for r in sec.references if r.status == "ELIGIBLE"],
            diagnostic_references=[r for r in sec.references if r.status != "ELIGIBLE"],
            material_counts=dict(sec.material_counts),
            formal_summary=sec.formal_summary,
            inventory_summary=sec.inventory_summary,
        )
        overclaim = self.quarantined_interpretation
        judgment = JudgmentLayer(
            interpretation=sec.interpretation,
            claims=list(sec.claims),
            quarantined=overclaim,
            overclaim_detected=overclaim,
            decision_ref=sec.interpretation.decision_ref,
        )
        return EvidenceLayers(
            renderer_version=renderer_version,
            scope_id=sec.scope_id,
            as_of_seq=sec.as_of_seq,
            rule_version=sec.rule_version,
            execution=execution,
            verification=verification,
            observation=observation,
            judgment=judgment,
        )


def cold_read_report(
    result_file: Path,
    *,
    renderer_version: str = RENDERER_VERSION,
) -> tuple[ReportView, EvidenceLayers]:
    """Read a sealed exported result.json offline without querying custody or mutating any bytes."""
    document = json.loads(Path(result_file).read_bytes())
    view = ReportView.from_document(document)
    return view, view.evidence_layers(renderer_version=renderer_version)


def verify_export(view: ReportView, result_file: Path, report_file: Path, *, regions=None, files=None):
    """Check persisted data and the visible evidence sections, without querying the ledger."""
    result = json.loads(result_file.read_bytes())
    if ReportView.from_document(result) != view or "report_view" not in result:
        raise ValueError("Exported result differs from its ReportView")
    page = report_file.read_bytes().decode("utf-8")
    sections = view.sections

    def check(text, terms):
        for term in terms:
            if term is not None and str(term) and str(term) not in text:
                raise ValueError(f"Missing ReportView content in {report_file.name}: {str(term)[:80]}")

    if regions is None:
        from .research_page import page as render_page
        regions = {}
        files = {report_file.name: render_page(view, regions=regions), **(files or {})}

    def interval(key):
        if key not in regions:
            raise ValueError(f"Missing ReportView section {key}")
        return regions[key]

    def block(key):
        start, end = interval(key)
        return page[start:end]

    def ordered(keys, parent=None):
        cursor, stop = interval(parent) if parent else (0, len(page))
        for key in keys:
            start, end = interval(key)
            if not cursor <= start <= end <= stop:
                raise ValueError(f"Out of order ReportView section {key} in {parent or report_file.name}")
            cursor = end

    evidence = ("summaries", "diagnostic", "measurements")
    narrative_order = (*evidence, "lead") if view.quarantined_interpretation else ("lead", *evidence)
    ordered(("metrics", "sources", "claims", *narrative_order))
    for area, eligible in (("sources", True), ("diagnostic", False)):
        ordered((f"reference.{i}" for i, ref in enumerate(sections.references)
                 if (ref.status == "ELIGIBLE") == eligible), area)
    ordered((f"summary.{i}" for i, ref in enumerate(sections.references) if ref.summary), "summaries")
    ordered((f"claim.{i}" for i in range(len(sections.claims))), "claims")
    author = block("lead")
    check(author, (sections.interpretation.conclusion, sections.interpretation.rationale,
                   *sections.interpretation.limitations))
    for i, source in enumerate(sections.references):
        item = block(f"reference.{i}")
        check(item, (source.source_ref, source.source_sha256, source.locator, source.status, source.reason_code,
                     source.quote, source.parser_version, source.event_seq,
                     json.dumps(source.range_spec, sort_keys=True, ensure_ascii=False)))
        if source.summary:
            delivered = block(f"summary.{i}")
            check(delivered, [source.source_ref, source.reader_seat, source.summary])
    for i, link in enumerate(sections.claims):
        binding = block(f"claim.{i}")
        check(binding, (link.claim, link.record_ref, link.source_ref, link.source_sha256,
                        link.locator, link.direction, link.verdict))
    metrics = block("metrics")
    check(metrics, (sections.formal_summary, sections.inventory_summary))
    from .research_page import _cell
    lines = metrics.splitlines()
    for item in view.record["final_decision"].get("withheld_readings", ()):
        check(metrics, (f"{item['metric_id']} · {item['status']} / {item['reason_code']} · {item['source_ref']}",))
    for reading in sections.metrics:
        value = reading.display if reading.display is not None else reading.value
        cells = f"| {_cell(reading.metric_id)} | {_cell(value)} | {_cell(reading.unit or '')} |"
        cite = "`" + _cell(reading.cite or reading.source_ref or "") + "`"
        if not any(cells in line and cite in line for line in lines):
            raise ValueError(f"Formal reading {reading.metric_id} is absent or changed")
    for ref, count in sections.material_counts.items():
        if f"{ref} contains {count} records." not in metrics and f"{ref} 含 {count} 条记录。" not in metrics:
            raise ValueError(f"Missing material count for {ref}")
    from .evidence_audit_closeout import measurement_table_cells
    from .research_page import report_is_chinese
    if bool(sections.measurements) != ("measurement_rows" in regions):
        raise ValueError("The formal measurement table differs from its ReportView")
    ordered(("measurement_rows",) if sections.measurements else (), "measurements")
    body = block("measurement_rows") if sections.measurements else ""
    cursor = 0
    zh = report_is_chinese(view.record)
    for row in sections.measurements:
        cells = measurement_table_cells(row.model_dump(exclude_unset=True), zh=zh)
        line = "| " + " | ".join(cells) + " |\n"
        if not body.startswith(line, cursor):
            raise ValueError(f"Measurement {row.metric_id} is absent or changed in {report_file.name}")
        cursor += len(line)
    if cursor != len(body):
        raise ValueError("The formal measurement table contains additional rows")
    for filename, expected in (files or {}).items():
        if (report_file.parent / filename).read_bytes() != expected.encode("utf-8"):
            raise ValueError(f"Staged {filename} differs from the rendered report")
