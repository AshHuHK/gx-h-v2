"""Immutable per-route batch format and validation for submitted records."""

INPUT_SCHEMA = "gx.cohort-records/1"
OUTPUT_SCHEMA = "gx.candidate-cohort-batch/1"
TECHNICAL = ("succeeded", "failed", "not_run")
SCIENTIFIC = ("positive", "negative", "inconclusive", "unassessed")


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def normalize_batch(document, canonical_member, *, published=False):
    schema = OUTPUT_SCHEMA if published else INPUT_SCHEMA
    if (not isinstance(document, dict) or set(document) != {"schema", "route", "stage", "records"}
            or document["schema"] != schema):
        raise ValueError(f"A {schema} batch requires schema, route, stage and records")
    if not _text(document["route"]) or not _text(document["stage"]) or not isinstance(document["records"], list):
        raise ValueError("Supply route and stage labels and a records list")
    ids = set()
    records = []
    fields = {"record_id", "member", "technical_status", "scientific_status"}
    if published:
        fields.add("member_key")
    for i, row in enumerate(document["records"]):
        if not isinstance(row, dict) or set(row) != fields or not _text(row["record_id"]):
            raise ValueError(f"records[{i}] must have the documented fields and a nonempty record_id")
        identifier = row["record_id"]
        if identifier in ids:
            raise ValueError(f"Repeated record_id inside the same batch: {identifier}")
        technical, scientific = row["technical_status"], row["scientific_status"]
        if technical not in TECHNICAL or scientific not in SCIENTIFIC:
            raise ValueError(f"records[{i}] has an unknown technical or scientific status")
        if technical != "succeeded" and scientific != "unassessed":
            raise ValueError(f"records[{i}] cannot assign a scientific outcome to a failed or unrun record")
        try:
            key, member = canonical_member(row["member"])
        except ValueError as exc:
            raise ValueError(f"records[{i}].member: {exc}") from exc
        if published and row["member_key"] != key:
            raise ValueError(f"records[{i}].member_key differs from the supplied descriptor")
        ids.add(identifier)
        records.append({**row, "member_key": key, "member": member})
    return {"schema": OUTPUT_SCHEMA, "route": document["route"], "stage": document["stage"], "records": records}
