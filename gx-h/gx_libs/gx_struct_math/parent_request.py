"""Bind an evaluation request to independently declared candidates by original coordinates."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .lineage import compare_declared_sequence


def read_optional_cohort(path: Path):
    """Existing standalone calls pass the TargetSpec in the optional cohort port."""
    if not path.is_file():
        return {}, None
    raw = path.read_bytes()
    try:
        doc = json.loads(raw)
    except (ValueError, UnicodeError):
        return {}, None
    if not isinstance(doc, dict) or not str(doc.get("schema", "")).startswith("gx.candidate_cohort/"):
        return {}, None
    return doc, hashlib.sha256(raw).hexdigest()


def assess_parent_request(cohort, parent_ref, parent_sha, input_sha, requested_member, fallback_id,
                          canonical_key, submitted_sequence, *, cyclic):
    """Return existing lineage fields and separately scoped evidence of submitted sequence identity."""
    records = []
    for candidate in cohort.get("candidates", ()):
        if not isinstance(candidate, dict):
            continue
        for member in candidate.get("conformer_members") or [candidate]:
            if not isinstance(member, dict):
                continue
            lineage = member.get("evaluation_lineage") or {}
            raw = (member.get("topology_evidence") or {}).get("raw_model_connectivity") or {}
            hashes = [(member.get("structure") or {}).get("sha256")]
            for source in (member, lineage, raw):
                hashes.extend(source.get(k) for k in
                              ("raw_structure_sha256", "annotated_structure_sha256", "conformer_structure_sha256"))
            member_id = member.get("member_id") or lineage.get("member_id") or member.get("candidate_id")
            if input_sha not in hashes or (requested_member and requested_member != member_id):
                continue
            declared = candidate.get("sequence")
            declared_sequences = [s for s in dict.fromkeys((declared, member.get("sequence"))) if s]
            comparisons = [compare_declared_sequence(s, submitted_sequence, cyclic=cyclic) for s in declared_sequences]
            keys = [s.get("canonical_entity_key") for s in (candidate, member, lineage) if s.get("canonical_entity_key")]
            if "MISMATCH" in comparisons or any(key != canonical_key for key in keys):
                status = "MISMATCH"
            elif "MATCH" in comparisons:
                status = "MATCH"
            elif "MATCH_CYCLIC_ROTATION" in comparisons:
                status = "MATCH_CYCLIC_ROTATION"
            else:
                status = "UNASSESSED"
            records.append({"member_id": member_id, "declared_sequences": declared_sequences, "identity": status,
                            "canonical_keys": keys, "evaluation_id": member.get("evaluation_id") or lineage.get("evaluation_id")})
    # Multiple members can genuinely share one coordinate file. Do not give a parent
    # attribution to whichever happened to be listed first.
    selected = records[0] if len(records) == 1 else None
    status = selected["identity"] if selected else "UNASSESSED"
    evidence = {"status": status, "submitted_sequence": submitted_sequence, "coordinate_sha256": input_sha,
                "parent_cohort_sha256": parent_sha, "declarations": records,
                "scope": "parent_and_request" if selected else "request_only"}
    lineage = {"parent_match_type": "standalone", "parent_match_evidence": None,
               "parent_cohort_artifact_ref": parent_ref if parent_sha else None, "parent_cohort_sha256": parent_sha,
               "member_id": requested_member or fallback_id}
    if selected and selected["canonical_keys"] and status != "MISMATCH":
        member = selected["member_id"] or fallback_id
        lineage.update(parent_match_type="exact_structure_sha256", member_id=member,
                       parent_match_evidence={"matched_sha256": input_sha, "canonical_entity_key": canonical_key,
                                              "member_id": member, "parent_evaluation_id": selected["evaluation_id"]})
    elif parent_sha:
        lineage["member_id"] = f"standalone-{input_sha[:16]}"
    return lineage, evidence


class ParentRequestMismatch(ValueError):
    """The submitted ligand conflicts with a uniquely bound parent declaration."""


def preflight_parent_request(cohort, parent_ref, parent_sha, input_sha, requested_member, fallback_id,
                             canonical_key, submitted_sequence, *, cyclic, out, request_source,
                             serialized_request=None):
    """Preserve the existing attribution and stop only a confirmed conflict before prediction."""
    lineage, evidence = assess_parent_request(
        cohort, parent_ref, parent_sha, input_sha, requested_member, fallback_id,
        canonical_key, submitted_sequence, cyclic=cyclic,
    )
    if evidence["status"] == "MISMATCH":
        declared = evidence["declarations"][0]
        reason = (f"MISMATCH: bound parent {parent_ref} ({parent_sha}), member {declared['member_id']}, "
                  f"declares sequences {declared['declared_sequences']} and keys {declared['canonical_keys']}. "
                  f"The submitted ligand at {request_source} has sequence {submitted_sequence!r} "
                  f"and key {canonical_key!r} (input structure {input_sha}).")
        receipt = dict(evidence, reason=reason, parent_cohort_artifact_ref=parent_ref,
                       request_source=request_source, submitted_canonical_entity_key=canonical_key)
        if serialized_request is not None:
            raw = serialized_request.read_bytes()
            (out / serialized_request.name).write_bytes(raw)
            receipt["serialized_request_sha256"] = hashlib.sha256(raw).hexdigest()
        (out / "parent-request-preflight.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
        raise ParentRequestMismatch(reason)
    return lineage, evidence
