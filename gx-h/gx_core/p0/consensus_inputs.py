"""Materialize the cohort representation actually consumed by the signed EC3 reader."""
from __future__ import annotations

from ..artifacts import ArtifactService, document_origin
from ..domain import ids
from . import manifest, science

READER = "eval-macrocycle-orthogonal-consensus@3"
ADAPTER = "gx.consensus_cohort_input/1"


def _producer(conn, source):
    receipt = manifest.read_manifest(conn, source["job_id"], missing_ok=True) if source["job_id"] else None
    completed = (receipt or {}).get("completion") or {}
    if completed.get("status") != "SUCCEEDED" or not any(
        entry["artifact_ref"] == source["artifact_ref"] and entry["sha256"] == source["sha256"]
        for entry in completed.get("outputs", ())
    ):
        return None
    return receipt


def _candidate_view(row, chain, parent, source_ref, ordinal):
    """Expose a producer assertion with its locator; a missing flag stays missing."""
    view = dict(row)
    raw = row["raw_measurements"] if isinstance(row.get("raw_measurements"), dict) else {}
    chem = row["chemical_identity"] if isinstance(row.get("chemical_identity"), dict) else {}
    verdicts = row["verdicts"] if isinstance(row.get("verdicts"), dict) else {}
    flag = raw.get("chemical_identity_confirmed_flag")
    if chem.get("confirmed") is None and not verdicts.get("chemical_identity_verdict") and flag in (0, 1):
        view["chemical_identity"] = {**chem, "confirmed": bool(flag), "basis": "producer_reported",
            "source_ref": source_ref, "pointer": f"/candidates/{ordinal}/raw_measurements/chemical_identity_confirmed_flag"}
    lineage = row["evaluation_lineage"] if isinstance(row.get("evaluation_lineage"), dict) else {}
    parent_sha = lineage.get("parent_cohort_sha256")
    parent_ref = lineage.get("parent_cohort_artifact_ref") or ""
    matches_parent = ((not parent_sha or parent_sha == parent.get("sha256"))
                      and (not str(parent_ref).startswith("gxa_") or parent_ref == parent.get("artifact_ref")))
    if chain and matches_parent and not (row.get("lineage_chain") or lineage.get("lineage_chain")):
        view["lineage_chain"] = chain
    return view


def bind_cohorts(conn, run_id, cap, bound, *, projections=None):
    """Keep original slot reconciliation and admission intact; pin worker-readable bytes."""
    if cap != READER:
        return bound
    from .evidence_audit_closeout import _trace_lineage_chain
    assets = ArtifactService(conn)
    resolved = dict(bound)
    for role in ("primary_cohort", "secondary_cohort"):
        ref = bound[role]
        source = assets.describe(ref)
        if source["kind"] not in ("candidate_cohort", "gx_candidate_cohort"):
            continue
        doc = assets.read_json(ref)
        if not isinstance(doc, dict) or not isinstance(doc.get("candidates"), list):
            continue
        source_pin = {"artifact_ref": ref, "sha256": source["sha256"], "schema": doc.get("schema")}
        original = source
        if source["namespace"] == f"{run_id}/filtered_views":
            trace = manifest._verify_cohort_lineage(conn, run_id, None, {**source_pin, "role": role})
            while trace.get("parent_lineage"):
                trace = trace["parent_lineage"]
            original = assets.describe(trace["artifact_ref"])
            source_pin["unfiltered_cohort"] = {"artifact_ref": original["artifact_ref"], "sha256": original["sha256"]}
        receipt = _producer(conn, original)
        chain = []
        parent = {}
        if receipt:
            admission = receipt["admission"]
            producer = admission["capability"]
            source_pin.update(job_id=original["job_id"], producer=producer, settlement_sha256=receipt["manifest_hash"])
            parent = next((i for i in admission["inputs"] if i["role"] == "parent_cohort"), {})
            chain = _trace_lineage_chain(conn, original["job_id"], f"{producer['id']}@{producer['version']}",
                                         explicit_chain=doc.get("lineage_chain"))
        rows = [_candidate_view(row, chain, parent, ref, i) if isinstance(row, dict) else row
                for i, row in enumerate(doc["candidates"])]
        if rows == doc["candidates"]:
            continue
        provenance = {"adapter": ADAPTER, "consumer": cap, "source": source_pin,
                      "parent_cohort_artifact_ref": ref, "parent_cohort_sha256": source["sha256"],
                      "subscribed_sha256": ids.sha256_of_obj(rows)}
        view = {**doc, "candidates": rows, "input_representation": provenance}
        resolved[role] = science._publish(conn, run_id, "worker-inputs", "consensus_input_view", view,
            schema_ref=doc.get("schema"), provenance=provenance, evidence_origin=document_origin([ref], activity_id=ADAPTER))
        if projections is not None:
            projections[role] = {"source_ref": ref, "source_sha256": source["sha256"],
                                 "artifact_ref": resolved[role], "sha256": assets.describe(resolved[role])["sha256"],
                                 "adapter": ADAPTER, "slice_sha256": provenance["subscribed_sha256"]}
    return resolved
