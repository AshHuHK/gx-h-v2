"""The evidence and authorship projected by the host for a single report."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue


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


def verify_export(view: ReportView, result_file: Path, report_file: Path):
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

    def block(key):
        start, marker, rest = page.partition(f"<!-- gx:{key} -->\n")
        content, end, _ = rest.partition(f"<!-- /gx:{key} -->")
        if not marker or not end:
            raise ValueError(f"Missing ReportView section {key}")
        return content

    author = block("lead")
    check(author, (sections.interpretation.conclusion, sections.interpretation.rationale,
                   *sections.interpretation.limitations))
    for i, source in enumerate(sections.references):
        area = block("sources" if source.status == "ELIGIBLE" else "diagnostic")
        item = block(f"reference.{i}")
        if item not in area:
            raise ValueError(f"Reference {source.source_ref} is in the wrong report section")
        check(item, (source.source_ref, source.source_sha256, source.locator, source.status, source.reason_code,
                     source.quote, source.parser_version, source.event_seq,
                     json.dumps(source.range_spec, sort_keys=True, ensure_ascii=False)))
        if source.summary:
            delivered = block(f"summary.{i}")
            if delivered not in block("summaries"):
                raise ValueError(f"Delivered summary for {source.source_ref} lacks attribution")
            check(delivered, [source.source_ref, source.reader_seat, source.summary])
    for i, link in enumerate(sections.claims):
        binding = block(f"claim.{i}")
        if binding not in block("claims"):
            raise ValueError(f"Unbound report claim {link.record_ref}")
        check(binding, (link.claim, link.record_ref, link.source_ref, link.source_sha256,
                        link.locator, link.direction, link.verdict))
    metrics = block("metrics")
    check(metrics, (sections.formal_summary, sections.inventory_summary))
    from .research_page import _cell
    lines = metrics.splitlines()
    for reading in sections.metrics:
        value = reading.display if reading.display is not None else reading.value
        cells = f"| {_cell(reading.metric_id)} | {_cell(value)} | {_cell(reading.unit or '')} |"
        cite = "`" + _cell(reading.cite or reading.source_ref or "") + "`"
        if not any(cells in line and cite in line for line in lines):
            raise ValueError(f"Formal reading {reading.metric_id} is absent or changed")
    for ref, count in sections.material_counts.items():
        if f"{ref} contains {count} records." not in metrics and f"{ref} 含 {count} 条记录。" not in metrics:
            raise ValueError(f"Missing material count for {ref}")
    from .evidence_audit_closeout import MEASUREMENT_TABLE_SEPARATOR, measurement_table_cells
    from .research_page import report_is_chinese
    measured = block("measurements")
    _, separator, body = measured.partition(MEASUREMENT_TABLE_SEPARATOR + "\n")
    if bool(sections.measurements) != bool(separator):
        raise ValueError("The formal measurement table differs from its ReportView")
    cursor = 0
    zh = report_is_chinese(view.record)
    for row in sections.measurements:
        cells = measurement_table_cells(row.model_dump(exclude_unset=True), zh=zh)
        line = "| " + " | ".join(cells) + " |\n"
        if not body.startswith(line, cursor):
            raise ValueError(f"Measurement {row.metric_id} is absent or changed in {report_file.name}")
        cursor += len(line)
    if body.startswith("| ", cursor):
        raise ValueError("The formal measurement table contains additional rows")
