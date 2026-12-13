"""Bind trusted, in-process verification results to an actual staged Job.

The backend supplies the callable and pins its version. A Job's own documents
are inputs to the verifier, never a source of verifier code or authority.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping

from ..domain import ids

RECEIPT_SCHEMA = "gx.sci_verification_receipt/1"
REFUTATION_STATUSES = frozenset({"INELIGIBLE_CONTRADICTED", "INELIGIBLE_REJECTED"})
NATIVE_EMPTY_STATUS = "NATIVE_EMPTY_COHORT"
BLOCKED_STATUSES = REFUTATION_STATUSES | {"INELIGIBLE_UNASSESSED", NATIVE_EMPTY_STATUS}


def measured_count(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def _valid_declaration(receipt):
    validation = receipt.get("schema_validation", {})
    if not isinstance(validation, Mapping):
        return False
    valid = validation.get("valid", receipt.get("schema_valid"))
    count = validation.get("checked_count")
    return (valid is None or type(valid) is bool) and (count is None or measured_count(count) is not None)


def evaluation_failed(receipt):
    """Direct reassessments must apply the same format checks as the host."""
    error = receipt.get("evaluation_error")
    return (error is not None and error is not False) or not _valid_declaration(receipt)


def schema_coverage(receipt):
    """The job event and the stored summary must describe the same coverage."""
    if evaluation_failed(receipt):
        return {"schema_valid": None, "schema_checked_count": None, "schema_errors_count": None}
    validation = receipt.get("schema_validation") or {}
    valid = validation.get("valid", receipt.get("schema_valid"))
    count = measured_count(validation.get("checked_count"))
    errors = validation.get("errors")
    if count == 0 or type(valid) is not bool:
        valid = None
    return {"schema_valid": valid, "schema_checked_count": count,
            "schema_errors_count": len(errors) if valid is not None and isinstance(errors, list) else None}


def member_output_matches(row, digest, *, container):
    """In receipt v1 the member digest can differ from its enclosing file's digest."""
    if not digest or any(row.get(key, digest) != digest for key in ("sha256", "output_sha256")):
        return False
    return container or row.get("structure_sha256") == digest


def unassessed_source(row, *, ambiguous=False):
    """Preserve the assertion for audit without granting it a binding or correction authority."""
    identity = {k: row[k] for k in ("member_id", "structure_sha256", "criteria_sha256",
                                    "downstream_purpose", "member_entity_sha256") if k in row}
    # A duplicate digest leaves the file instance unknown. It must not turn a
    # refutation of those bytes into a gap that a later grant can supersede.
    status = row.get("eligibility_status")
    if not ambiguous or status not in REFUTATION_STATUSES:
        status = "INELIGIBLE_UNASSESSED"
    return dict(identity, eligibility_status=status,
                reason="ambiguous_output_source" if ambiguous else "member_source_conflict",
                source_conflict=row)


def resolve_member_source(row, by_digest, *, versioned, selected, digest, container, container_digest):
    """Use staged names or published refs as instance keys. Never infer an explicit selector."""
    mid, sha = row.get("member_id"), row.get("structure_sha256")
    explicit = row.get("output_name") is not None or row.get("artifact_ref") is not None
    internal = explicit and selected is not None and selected == container
    if versioned:
        blocked = internal and sha == "" and row.get("eligibility_status") in BLOCKED_STATUSES
        if (not isinstance(mid, str) or not mid.strip()
                or not isinstance(sha, str) or (not sha.strip() and not blocked)):
            bad = unassessed_source(row)
            # Keep malformed values in the assertion only, never as ledger keys.
            if not isinstance(mid, str) or not mid.strip():
                bad.pop("member_id", None)
            if not isinstance(sha, str) or not sha.strip():
                bad.pop("structure_sha256", None)
            return bad, set()
    if explicit:
        if (selected is not None and "source_conflict" not in row
                and member_output_matches(row, digest, container=internal)):
            return row, {selected}
        return unassessed_source(row), set()

    choices = by_digest.get(sha, set())
    if not versioned and "source_conflict" not in row:
        return row, choices
    # A container can attest an internal member with different bytes.
    # Its declaration alone cannot identify an unnamed row.
    enclosed = (container is not None and container_digest
                and row.get("output_sha256") == container_digest)
    ambiguous = len(choices) > 1 or (enclosed and bool(choices - {container}))
    if "source_conflict" in row or ambiguous:
        ambiguous = ambiguous and ("source_conflict" not in row or row.get("reason") == "ambiguous_output_source")
        return unassessed_source(row, ambiguous=ambiguous), set()
    if enclosed and member_output_matches(row, container_digest, container=True):
        return row, {container}
    if len(choices) == 1 and member_output_matches(row, sha, container=False):
        return row, choices
    return unassessed_source(row), set()


@dataclass(frozen=True)
class NotApplicable:
    reason: str


@dataclass(frozen=True)
class Receipt:
    document: dict[str, Any]
    data: bytes


@dataclass(frozen=True)
class LegacyAssessment:
    """An unversioned, in-process member assessment. No document field grants this status."""
    document: Mapping[str, Any]


@dataclass(frozen=True)
class OutputVerifier:
    operator_version: str
    evaluate: Callable[..., Mapping[str, Any] | LegacyAssessment | NotApplicable]

    def assess(self, *, run_id, job_id, capability, staged_files, **context) -> Receipt | NotApplicable:
        """Check the full output inventory, including repeated content under distinct names."""
        identity = dict(job_id=job_id, run_id=run_id, capability=capability)
        pin = dict(identity, operator_version=self.operator_version, schema=RECEIPT_SCHEMA)
        try:
            # Copy the map before handing it over. Keep the original staged names
            # and digests authoritative even if the verifier filters or reorders it.
            bindings = context.get("bound_outputs") or {}
            staged_refs = {name: item["artifact_ref"] for name, item in bindings.items()
                           if item.get("artifact_ref") and name in staged_files
                           and item.get("sha256") == staged_files[name][1] and item.get("run_id", run_id) == run_id}
            result = self.evaluate(**identity, staged_files=dict(staged_files), **context)
            if isinstance(result, NotApplicable):
                if not result.reason:
                    raise ValueError("missing reason for skipping verification")
                return result
            if isinstance(result, LegacyAssessment):
                # Keep the original absence of a schema across serialization and reassessment.
                # The host still binds identity and inventory. Never downgrade a supplied receipt.
                if not result.document.get("consumption_eligibility") or (
                        set(pin) | {"published_outputs"}).intersection(result.document):
                    raise ValueError("invalid legacy member assessment")
                doc = dict(result.document, **identity, operator_version=self.operator_version,
                           published_outputs=[{"output_name": name, "sha256": sha}
                                              for name, (_, sha) in sorted(staged_files.items())])
            else:
                doc = dict(result)
                for field, value in pin.items():
                    if doc.get(field) != value:
                        raise ValueError(f"verification receipt does not match {field}")
            outputs = [(item["output_name"], item["sha256"]) for item in doc["published_outputs"]]
            if sorted(outputs) != sorted((name, sha) for name, (_, sha) in staged_files.items()):
                raise ValueError("verification receipt does not match staged output names and digests")
            verdict = doc["overall_scientific_verdict"]
            if verdict not in {"VERIFIED", "REJECTED", "CONTRADICTED", "UNASSESSED",
                               "BACKBONE_ONLY_VERIFIED", "NATIVE_EMPTY_COHORT"}:
                raise ValueError("invalid verification verdict")
            # Fill the existing receipt slots for verifiers with no specialised
            # evidence. Unknown schema validation must not default to success.
            for field in ("layer1_frozen_intent", "layer2_model_actual_read",
                          "layer3_coordinate_recomputation", "schema_validation"):
                if not isinstance(doc.setdefault(field, {}), dict):
                    raise ValueError(f"invalid verification field {field}")
            validation = doc["schema_validation"]
            doc["schema_validation"] = {"valid": doc.get("schema_valid"), **validation}
            if not _valid_declaration(doc):
                raise ValueError("invalid schema validation declaration")
            rows = doc.setdefault("consumption_eligibility", [])
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise ValueError("invalid consumption eligibility rows")
            container = doc["layer1_frozen_intent"].get("cohort_output_name")
            digests = dict(outputs)
            by_digest = {}
            for name, sha in outputs:
                by_digest.setdefault(sha, set()).add(name)
            checked = []
            for row in rows:
                name, ref = row.get("output_name"), row.get("artifact_ref")
                # Fresh files get an artifact_ref only on installation. A verifier cannot
                # assert a future ID or substitute an existing file that has equal bytes.
                if not isinstance(name, str) or (ref is not None and staged_refs.get(name) != ref):
                    name = None
                row, _ = resolve_member_source(
                    row, by_digest, versioned="schema" in doc, selected=name, digest=digests.get(name),
                    container=container, container_digest=digests.get(container))
                if "source_conflict" in row and verdict in ("VERIFIED", "BACKBONE_ONLY_VERIFIED"):
                    doc["overall_scientific_verdict"] = "UNASSESSED"
                checked.append(row)
            doc["consumption_eligibility"] = checked
            if evaluation_failed(doc):
                error = doc.get("evaluation_error") or {"type": "EvaluationError", "message": "Unspecified error"}
                doc.update(overall_scientific_verdict="UNASSESSED", consumption_eligibility=[], evaluation_error=error)
            return Receipt(doc, ids.canonical_json(doc))
        except Exception as exc:
            # A defective response must never release members, fail the tool, or
            # pass through a mismatched body as measured evidence.
            doc = dict(pin, overall_scientific_verdict="UNASSESSED",
                       published_outputs=[{"output_name": name, "sha256": sha}
                                          for name, (_, sha) in sorted(staged_files.items())],
                       layer1_frozen_intent={}, layer2_model_actual_read={}, layer3_coordinate_recomputation={},
                       consumption_eligibility=[], schema_validation={"valid": None, "checked_count": 0},
                       evaluation_error={"type": type(exc).__name__, "message": str(exc)})
            return Receipt(doc, ids.canonical_json(doc))
