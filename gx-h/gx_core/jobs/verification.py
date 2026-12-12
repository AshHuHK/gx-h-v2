"""Bind trusted, in-process verification results to an actual staged Job.

The backend supplies the callable and pins its version. A Job's own documents
are inputs to the verifier, never a source of verifier code or authority.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping

from ..domain import ids

RECEIPT_SCHEMA = "gx.sci_verification_receipt/1"


@dataclass(frozen=True)
class NotApplicable:
    reason: str


@dataclass(frozen=True)
class Receipt:
    document: dict[str, Any]
    data: bytes


@dataclass(frozen=True)
class OutputVerifier:
    operator_version: str
    evaluate: Callable[..., Mapping[str, Any] | NotApplicable]

    def assess(self, *, run_id, job_id, capability, staged_files, **context) -> Receipt | NotApplicable:
        """Check the full output inventory, including repeated content under distinct names."""
        identity = dict(job_id=job_id, run_id=run_id, capability=capability)
        pin = dict(identity, operator_version=self.operator_version, schema=RECEIPT_SCHEMA)
        try:
            # Copy the map before handing it over. Keep the original staged names
            # and digests authoritative even if the verifier filters or reorders it.
            result = self.evaluate(**identity, staged_files=dict(staged_files), **context)
            if isinstance(result, NotApplicable):
                if not result.reason:
                    raise ValueError("missing reason for skipping verification")
                return result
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
            doc["schema_validation"] = {"valid": None, "checked_count": 0, **validation}
            valid = doc["schema_validation"]["valid"]
            if valid is not None and type(valid) is not bool:
                raise ValueError("invalid schema validation result")
            rows = doc.setdefault("consumption_eligibility", [])
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise ValueError("invalid consumption eligibility rows")
            if doc.get("evaluation_error"):
                doc.update(overall_scientific_verdict="UNASSESSED", consumption_eligibility=[])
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
