"""Proofs for explicitly chosen transformations. These functions never grant a reference."""

from ..domain import ids
from ..errors import ScopeDenied
from . import evidence_delivery, python_transform, v62_sources


def _unavailable():
    return ScopeDenied("A transformed source cannot be established for this use. Check its original materials.",
                       details={"reason": "derived_origin_unavailable"})


def owned_transform(conn, identity, ref):
    """Only the producing root. A read grant or reuse by operation_key alone proves no authorship."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_derived_transforms'").fetchone():
        return None
    # Recovery can replace a lease in-place on the same task and native thread. Compare
    # transaction order as well as the binding, even when both wall clocks agree.
    return conn.execute("""
        SELECT t.artifact_sha256 FROM p0_derived_transforms t
        JOIN p0_roots r ON r.run_id=t.run_id AND r.task_id=t.task_id AND r.thread_id=t.thread_id
        JOIN leases l ON l.lease_id=r.lease_id AND l.task_id=t.task_id AND l.issued_at<=t.created_at
        JOIN v6_decision_tasks d ON d.run_id=t.run_id AND d.task_id=t.task_id AND d.scope=t.scope
        JOIN p0_root_artifact_reads g ON g.root_key=r.root_key AND g.artifact_ref=t.artifact_ref
        JOIN p0_root_calls c ON c.thread_id=t.thread_id AND c.turn_id=t.turn_id AND c.call_id=t.call_id
        JOIN p0_v6_native_calls n ON n.thread_id=c.thread_id AND n.turn_id=c.turn_id AND n.call_id=c.call_id
        JOIN artifacts a ON a.run_id=t.run_id AND a.artifact_ref=t.artifact_ref AND a.task_id=t.task_id
        JOIN events e ON e.event_id=json_extract(c.result_json,'$.event_id') AND e.run_id=t.run_id
            AND e.subject_id=t.artifact_ref AND e.actor=t.thread_id AND e.kind=?
        WHERE t.run_id=? AND t.task_id=? AND r.lease_id=? AND r.thread_id=?
          AND t.artifact_ref=? AND a.kind=? AND a.published=1 AND a.sha256=t.artifact_sha256
          AND json_extract(n.request_json,'$.tool')=? AND json_extract(c.result_json,'$.actor_kind')='root'
          AND json_extract(c.result_json,'$.thread_id')=t.thread_id
          AND json_extract(c.result_json,'$.transform_id')=t.transform_id
          AND json_extract(c.result_json,'$.artifact_ref')=t.artifact_ref
          AND json_extract(c.result_json,'$.sha256')=t.artifact_sha256
          AND json_extract(e.payload_json,'$.transform_id')=t.transform_id
          AND json_extract(e.payload_json,'$.sha256')=t.artifact_sha256
          AND json_extract(e.payload_json,'$.actor_kind')='root'
          AND json_extract(a.provenance_json,'$.actor_kind')='root'
          AND json_extract(a.provenance_json,'$.thread_id')=t.thread_id
          AND json_extract(a.provenance_json,'$.turn_id')=t.turn_id
          AND json_extract(a.provenance_json,'$.call_id')=t.call_id
          AND NOT EXISTS (SELECT 1 FROM events h WHERE h.run_id=r.run_id AND h.subject_kind='lease'
              AND h.subject_id=r.lease_id AND h.kind='p0.transport.lease_reissued' AND h.event_id>=e.event_id)
          AND json_extract(a.provenance_json,'$.pi_private_branch') IS NULL""",
        (python_transform.EVENT_COMPLETED, identity["run_id"], identity["task_id"], identity["lease_id"],
         identity["thread_id"], ref, python_transform.ARTIFACT_KIND, python_transform.TOOL_NAME)).fetchone()


def missing_full_body_offset(conn, ref, receipts):
    """Return (covered, next_offset, total_bytes) for confirmed full-body coverage.

    Metadata-only byte reads, endpoint pages, JSON index/pointer views never establish full-body coverage.
    """
    row = conn.execute("SELECT bytes FROM artifacts WHERE artifact_ref=?", (ref,)).fetchone()
    total_bytes = int(row["bytes"]) if row is not None and row["bytes"] is not None else None
    for f in receipts:
        if f.get("delivery_kind") == "DOCUMENT":
            rs = f.get("range_spec")
            if f.get("parser_version") == "gx.artifact.json/1" and isinstance(rs, dict) and rs.get("unit") == "json":
                return True, None, total_bytes
    if total_bytes is None:
        return False, 0, None
    if total_bytes == 0:
        ok = any(
            f.get("delivery_kind") == "RAW_SPAN"
            and isinstance(f.get("range_spec"), dict)
            and f["range_spec"].get("unit") == "bytes"
            and isinstance(f["range_spec"].get("text_sha256"), str)
            and bool(f["range_spec"].get("text_sha256"))
            for f in receipts
        )
        return (True, None, 0) if ok else (False, 0, 0)
    spans = []
    for f in receipts:
        if f.get("delivery_kind") != "RAW_SPAN":
            continue
        rs = f.get("range_spec")
        if (isinstance(rs, dict) and rs.get("unit") == "bytes"
                and isinstance(rs.get("text_sha256"), str) and rs["text_sha256"]):
            start, end = rs.get("start"), rs.get("end")
            if type(start) is int and type(end) is int and end > start >= 0:
                spans.append((start, end))
    if not spans:
        return False, 0, total_bytes
    spans.sort()
    covered_end = 0
    for s, e in spans:
        if s > covered_end:
            return False, covered_end, total_bytes
        if e > covered_end:
            covered_end = e
        if covered_end >= total_bytes:
            return True, None, total_bytes
    return (True, None, total_bytes) if covered_end >= total_bytes else (False, covered_end, total_bytes)


def _covers_full_body(conn, ref, receipts):
    """True iff confirmed same-reader/same-turn receipts deliver complete JSON or full byte range [0, bytes)."""
    covered, _, _ = missing_full_body_offset(conn, ref, receipts)
    return covered


def immediate_refs(conn, identity, requested):
    """Require confirmed full-body delivery on this task/lease/thread (reusable across turns on the same lease)."""
    if not requested:
        return ()
    run, thread = identity["run_id"], identity["thread_id"]
    pending = []
    for ref in requested:
        owned = owned_transform(conn, identity, ref)
        if not owned:
            # Unknown and inaccessible inputs follow the same ordinary refusal.
            return ()
        receipts = evidence_delivery.receipt_metadata(
            conn, run, v62_sources.head_seq(conn), thread, ref, kinds=("DOCUMENT", "RAW_SPAN"),
            pool_id=evidence_delivery.receipt_pool(conn, run, thread))
        matched = [
            f for f in receipts
            if f["reader_id"] == f["recipient_id"] == thread
            and f["task_id"] == identity["task_id"]
            and f["sha256"] == owned[0]
            and f["observed_stage"] == "TOOL_OUTPUT_CONFIRMED"
        ]
        covered, next_off, total_b = missing_full_body_offset(conn, ref, matched)
        if not matched or not covered:
            pending.append({"ref": ref, "next_offset": next_off if next_off is not None else 0,
                            **({"total_bytes": total_b} if total_b is not None else {})})
    if pending:
        hint = ", ".join(f"{item['ref']} (offset={item['next_offset']})" for item in pending[:4])
        raise ScopeDenied(
            f"Confirm full-body bytes of each new transform with gx_read_artifact before citing or handing off "
            f"(pointer/index views browse only; missing: {hint}).",
            details={"reason": "derived_delivery_required", "missing_full_body": pending},
        )
    return requested


def owned_handoff_refs(conn, identity, requested):
    """Verify authorship, publish state, and digest for handoff without forcing full-body read delivery.

    Strictly for module handoff / pass-through (never formal claim citation, which continues to call
    `immediate_refs`). Never creates or signs any read receipt.
    Returns `(admitted_refs, unreviewed_refs)` or `((), ())` if any ref is not an owned transform.
    """
    if not requested:
        return (), ()
    run, thread = identity["run_id"], identity["thread_id"]
    unreviewed = []
    ordered = tuple(requested)
    for ref in ordered:
        owned = owned_transform(conn, identity, ref)
        if not owned:
            return (), ()
        receipts = evidence_delivery.receipt_metadata(
            conn, run, v62_sources.head_seq(conn), thread, ref, kinds=("DOCUMENT", "RAW_SPAN"),
            pool_id=evidence_delivery.receipt_pool(conn, run, thread))
        matched = [
            f for f in receipts
            if f["reader_id"] == f["recipient_id"] == thread
            and f["task_id"] == identity["task_id"]
            and f["sha256"] == owned[0]
            and f["observed_stage"] == "TOOL_OUTPUT_CONFIRMED"
        ]
        covered, _, _ = missing_full_body_offset(conn, ref, matched)
        if not matched or not covered:
            unreviewed.append(ref)
    return ordered, tuple(unreviewed)


def require_origins(conn, run_id, refs, *, recipient="LEAD", owner=None, visible=()):
    """Return private leaf pins for the caller's policy. Never expand a recipient's inputs.

    Check current withdrawals, including indirect ones, even for an already frozen result.
    The publication event freezes the parent identities. The transform receipt additionally
    pins each edge's digest. Requiring strictly earlier parents also excludes rooted cycles.
    """
    with v62_sources.evidence_read(conn):
        roots = [r[0] for r in conn.execute("""
            SELECT a.artifact_ref FROM json_each(?) chosen JOIN artifacts a ON a.artifact_ref=chosen.value
            WHERE a.run_id=? AND a.kind=?""", (ids.canonical_json(list(refs)), run_id, python_transform.ARTIFACT_KIND))]
        if not roots:
            return {}
        query = v62_sources.EvidenceQuery.current(conn, run_id, recipient)
        nodes = {}
        for ref in roots:
            result = query.source(ref)
            if result.status != "ELIGIBLE":
                raise _unavailable()
            nodes.update((n["artifact_ref"], n) for n in result.provenance_basis["lineage"])
        leaves, seen = {}, set()
        while roots:
            ref = roots.pop()
            if ref in seen:
                continue
            seen.add(ref)
            node = nodes[ref]
            meta = conn.execute("""SELECT kind FROM artifacts WHERE run_id=? AND artifact_ref=? AND published=1
                AND sha256=? AND json_extract(provenance_json,'$.pi_private_branch') IS NULL""",
                (run_id, ref, node["blob_sha"])).fetchone()
            if not meta:
                raise _unavailable()
            if meta[0] != python_transform.ARTIFACT_KIND:
                leaves[ref] = node["blob_sha"]
                continue
            if owner and ref not in visible and not owned_transform(conn, owner, ref):
                raise _unavailable()
            try:
                record = python_transform.transform_record(conn, run_id, ref)
            except (ValueError, TypeError) as exc:
                raise _unavailable() from exc
            parents = node.get("parents")
            if (not record or not parents or node["kind"] != "DERIVED_SAME_SOURCE"
                    or record["transform_id"] != node.get("activity_id") or record["artifact_sha256"] != node["blob_sha"]
                    or not isinstance(record["parent_sha256s"], dict)
                    or record["parent_artifact_refs"] != parents or set(record["parent_sha256s"]) != set(parents)):
                raise _unavailable()
            for parent in parents:
                if (parent not in nodes or nodes[parent]["published_seq"] >= node["published_seq"]
                        or record["parent_sha256s"][parent] != nodes[parent]["blob_sha"]):
                    raise _unavailable()
            roots.extend(parents)
        return leaves
