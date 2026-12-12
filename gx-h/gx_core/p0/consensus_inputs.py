"""Materialize the cohort representation actually consumed by the signed EC3 reader."""
from __future__ import annotations

from ..artifacts import ArtifactService, document_origin
from ..domain import ids
from . import manifest, science

from adapters.scientific.consensus_reader import candidate_view
from adapters.scientific.method_contracts import CONSENSUS_READER as READER, CONSENSUS_VIEW as ADAPTER


def _producer(conn, source):
    receipt = manifest.read_manifest(conn, source["job_id"], missing_ok=True) if source["job_id"] else None
    completed = (receipt or {}).get("completion") or {}
    if completed.get("status") != "SUCCEEDED" or not any(
        entry["artifact_ref"] == source["artifact_ref"] and entry["sha256"] == source["sha256"]
        for entry in completed.get("outputs", ())
    ):
        return None
    return receipt


def bind_cohorts(conn, run_id, cap, bound, *, projections=None, contract=None):
    """Keep original slot reconciliation and admission intact; pin worker-readable bytes."""
    from ..plugins.goal import science_contract
    views = (science_contract(None, cap) if contract is None else contract).get("input_views", {})
    roles = [role for role, view in views.items() if view == ADAPTER and role in bound]
    if not roles:
        return bound
    from .evidence_audit_closeout import _trace_lineage_chain
    assets = ArtifactService(conn)
    resolved = dict(bound)
    for role in roles:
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
                                         output_ref=original["artifact_ref"], explicit_chain=doc.get("lineage_chain"))
        rows = [candidate_view(row, chain, parent, ref, i) if isinstance(row, dict) else row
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


def confirmed_view(conn, run_id, cap, source, delivered, pin):
    """Check the adapter's receipt against the two immutable publications, without reading bodies."""
    if not pin or (source, delivered, ADAPTER) != (pin.get("source_ref"), pin.get("artifact_ref"), pin.get("adapter")):
        return False
    return bool(conn.execute("""SELECT 1 FROM artifacts a JOIN artifacts p ON a.run_id=p.run_id
        WHERE a.run_id=? AND a.artifact_ref=? AND a.sha256=? AND a.published=1
          AND a.namespace=? AND a.kind='consensus_input_view'
          AND p.artifact_ref=? AND p.sha256=? AND p.published=1
          AND json_extract(a.provenance_json,'$.consumer')=?
          AND json_extract(a.provenance_json,'$.adapter')=?
          AND json_extract(a.provenance_json,'$.parent_cohort_artifact_ref')=p.artifact_ref
          AND json_extract(a.provenance_json,'$.parent_cohort_sha256')=p.sha256
          AND json_extract(a.provenance_json,'$.subscribed_sha256')=?""",
        (run_id, delivered, pin.get("sha256"), f"{run_id}/science/worker-inputs",
         source, pin.get("source_sha256"), cap, ADAPTER, pin.get("slice_sha256"))).fetchone())
