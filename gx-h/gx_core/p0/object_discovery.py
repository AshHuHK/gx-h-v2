"""Read-only, permission-scoped on-demand typed object discovery for `gx_task_context(objects={...})`.

Design invariants:
- ZERO new SQLite tables and ZERO bytes added to default `gx_task_context` responses.
- Standalone query page (`context_view='objects_page'`): never enters or mutates
  `project_context_delta` baselines, never consumes `research_topics`, never expands
  artifact authorization, and never creates read or citation receipts.
- Strict authorization & watermark intersection:
    current run
    ∩ published at or before frozen task `event_cursor` (0 is valid)
    ∩ `v6_decision_tasks.visible_refs_json`
    ∩ `v6_native.authorized_readable_entries` (non-proof-only, non-foreign private branch)
    ∩ live module `visible_refs` (when scope is `module:*`)
    \\ retracted primary sources
- Batched declared-type lookup via `artifacts.service.object_types_for_refs(..., exclude_derived=True)`:
  legacy/untyped and derived artifacts are never guessed or returned (they keep existing read paths).
- Never calls `object_envelope.project_run_objects` per ref and NEVER exposes cross-seat
  `same_content_siblings`, raw filesystem paths (`rel_path`), or full lineage graphs.
- Separates discovery, readability, declared object_type, and `whole_job_reusable` (which delegates
  exclusively to `v6_jobs._completed_job_reusable` plus explicit independent-repeat / opt-out checks).
"""
from __future__ import annotations

import base64
import json
import sqlite3
from typing import Any

from ..artifacts import service as artifact_service
from ..capabilities import contract as capability_contract
from ..domain import ids
from ..errors import SchemaInvalid, ScopeDenied

SCHEMA = "gx.context.objects_page/1"
CONTEXT_VIEW = "objects_page"
DEFAULT_LIMIT = 12
MAX_LIMIT = 24
_ALLOWED_QUERY_KEYS = frozenset({"object_type", "producer_capability", "semantic_key", "cursor", "limit"})
_SEMANTIC_KEY_PROVENANCE_FIELDS = ("canonical_object_key", "entity_key", "semantic_key")

OBJECTS_PARAM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "object_type": {
            "type": "string",
            "minLength": 1,
            "maxLength": 128,
            "description": "Filter by declared semantic object_type '<namespace>.<name>/<major>'.",
        },
        "producer_capability": {
            "type": "string",
            "minLength": 1,
            "maxLength": 160,
            "description": "Filter by exact producing capability_id@version.",
        },
        "semantic_key": {
            "type": "string",
            "minLength": 1,
            "maxLength": 256,
            "description": "Filter by trusted provenance-declared semantic key (canonical_object_key/entity_key/semantic_key).",
        },
        "cursor": {
            "type": "string",
            "minLength": 1,
            "maxLength": 1024,
            "description": "Opaque next_cursor from a previous objects page (pins snapshot cursor and filters).",
        },
        "limit": {
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_LIMIT,
            "description": f"Page size (1..{MAX_LIMIT}, default {DEFAULT_LIMIT}).",
        },
    },
}


def _encode_cursor(snapshot_seq: int, offset: int, filters: dict[str, str]) -> str:
    payload = ids.canonical_json({"v": 1, "s": int(snapshot_seq), "o": int(offset), "f": filters}).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_cursor(token: str) -> tuple[int, int, dict[str, str]]:
    if not isinstance(token, str) or not token or len(token) > 1024:
        raise SchemaInvalid(
            "objects.cursor must be an opaque cursor string returned by a prior objects page",
            details={"reason": "invalid_pagination", "field": "objects.cursor"},
        )
    try:
        padded = token + "=" * (-len(token) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        doc = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise SchemaInvalid(
            "Invalid objects.cursor token",
            details={"reason": "invalid_pagination", "field": "objects.cursor"},
        ) from exc
    if (
        not isinstance(doc, dict)
        or doc.get("v") != 1
        or type(doc.get("s")) is not int
        or doc["s"] < 0
        or type(doc.get("o")) is not int
        or doc["o"] < 0
        or not isinstance(doc.get("f"), dict)
    ):
        raise SchemaInvalid(
            "Malformed objects.cursor payload",
            details={"reason": "invalid_pagination", "field": "objects.cursor"},
        )
    filt = doc["f"]
    if set(filt) - {"object_type", "producer_capability", "semantic_key"} or any(
        not isinstance(v, str) or not v for v in filt.values()
    ):
        raise SchemaInvalid(
            "Malformed objects.cursor filter state",
            details={"reason": "invalid_pagination", "field": "objects.cursor"},
        )
    return doc["s"], doc["o"], dict(filt)


def validate_objects_query(raw: Any) -> dict[str, Any]:
    """Validate and normalize `objects` argument dict for `gx_task_context(objects={...})`."""
    if not isinstance(raw, dict):
        raise SchemaInvalid(
            "objects must be a JSON object with optional filters (object_type, producer_capability, semantic_key, cursor, limit)",
            details={"reason": "invalid_parameter", "field": "objects"},
        )
    extra = sorted(set(raw) - _ALLOWED_QUERY_KEYS)
    if extra:
        raise SchemaInvalid(
            f"Unknown objects query parameter(s): {', '.join(extra)}",
            details={"reason": "invalid_parameter", "field": "objects"},
        )
    filters: dict[str, str] = {}
    if "object_type" in raw and raw["object_type"] is not None:
        ot = raw["object_type"]
        if not isinstance(ot, str) or not ot.strip():
            raise SchemaInvalid(
                "objects.object_type must be a nonempty '<namespace>.<name>/<major>' string",
                details={"reason": "invalid_object_type", "field": "objects.object_type"},
            )
        capability_contract.validate_object_type(ot, where="objects.object_type")
        filters["object_type"] = ot
    for key, max_len in (("producer_capability", 160), ("semantic_key", 256)):
        if key in raw and raw[key] is not None:
            val = raw[key]
            if not isinstance(val, str) or not val.strip() or len(val) > max_len:
                raise SchemaInvalid(
                    f"objects.{key} must be a nonempty string (<= {max_len} chars)",
                    details={"reason": "invalid_parameter", "field": f"objects.{key}"},
                )
            filters[key] = val.strip()

    limit = DEFAULT_LIMIT
    if "limit" in raw and raw["limit"] is not None:
        val = raw["limit"]
        if type(val) is not int or val < 1 or val > MAX_LIMIT:
            raise SchemaInvalid(
                f"objects.limit must be an integer between 1 and {MAX_LIMIT}",
                details={"reason": "invalid_pagination", "field": "objects.limit"},
            )
        limit = val

    cursor_token = raw.get("cursor")
    cursor_state = None
    if cursor_token is not None:
        snap_seq, offset, cursor_filters = _decode_cursor(cursor_token)
        if filters and filters != cursor_filters:
            raise SchemaInvalid(
                "objects.cursor filters do not match the current query parameters",
                details={"reason": "invalid_pagination", "field": "objects.cursor"},
            )
        if not filters:
            filters = cursor_filters
        cursor_state = (snap_seq, offset)

    return {"filters": filters, "limit": limit, "cursor_state": cursor_state}


def _task_event_cursor(conn: sqlite3.Connection, run_id: str, task_id: str | None) -> int | None:
    if not task_id:
        return None
    row = conn.execute(
        """SELECT rc.event_cursor
           FROM v6_decision_tasks dt
           JOIN research_contexts rc ON rc.context_ref = dt.context_ref AND rc.run_id = dt.run_id
           WHERE dt.run_id=? AND dt.task_id=? LIMIT 1""",
        (run_id, task_id),
    ).fetchone()
    if row is None or row["event_cursor"] is None:
        return None
    return int(row["event_cursor"])


def _authorized_ref_set(
    conn: sqlite3.Connection,
    row: dict[str, Any],
    *,
    module_instance: dict[str, Any] | None = None,
) -> tuple[str, str, set[str]]:
    from . import v62_modules, v62_sources, v6_native

    run_id = row["run_id"]
    packet = v6_native.brief(row)
    scope = str(packet.get("scope") or "run")
    task_visible = set(v6_native.task_refs(conn, row))
    readable = {
        ref
        for ref, _ in v6_native.authorized_readable_entries(
            conn, row, run_id=run_id, require_artifact_row=True,
        )
    }
    authorized = task_visible & readable
    if scope.startswith("module:"):
        inst = module_instance if module_instance is not None else v62_modules._module(conn, run_id, scope)
        if inst is None:
            return run_id, scope, set()
        authorized &= set(v62_modules.visible_refs(conn, inst))
        open_key = inst.get("open_key") if isinstance(inst, dict) else inst["open_key"]
        mod_id = inst.get("module_instance_id") if isinstance(inst, dict) else inst["module_instance_id"]
        if isinstance(open_key, str) and open_key.startswith("recipe-") and authorized:
            from . import recipe_holdout
            kept = set()
            for candidate_ref in authorized:
                try:
                    recipe_holdout.check_adopted_module(conn, run_id, open_key, mod_id, [candidate_ref])
                    kept.add(candidate_ref)
                except ScopeDenied:
                    continue
            authorized = kept
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sources'").fetchone():
        retracted = set(v62_sources.retracted_source_refs(conn, run_id))
        authorized -= retracted
    return run_id, scope, authorized


def _published_watermarks(
    conn: sqlite3.Connection,
    run_id: str,
    refs: set[str],
    *,
    as_of_seq: int,
) -> dict[str, int]:
    """Return `{artifact_ref: min_published_event_id}` strictly for refs published at `event_id <= as_of_seq`."""
    if not refs:
        return {}
    ordered = sorted(refs)
    marks = ",".join("?" for _ in ordered)
    rows = conn.execute(
        f"""SELECT subject_id, MIN(event_id) AS pub_seq
            FROM events
            WHERE run_id=? AND kind='artifact.published' AND event_id<=?
              AND subject_id IN ({marks})
            GROUP BY subject_id""",
        (run_id, int(as_of_seq), *ordered),
    ).fetchall()
    return {r["subject_id"]: int(r["pub_seq"]) for r in rows if r["subject_id"] and r["pub_seq"] is not None}


def _trusted_semantic_key(provenance: dict[str, Any]) -> str | None:
    if not isinstance(provenance, dict):
        return None
    for key in _SEMANTIC_KEY_PROVENANCE_FIELDS:
        val = provenance.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _job_reuse_info(
    conn: sqlite3.Connection,
    run_id: str,
    job_ids: set[str],
    *,
    as_of_seq: int,
    caller_branch_id: str | None = None,
    caller_isolated: bool = False,
) -> dict[str, dict[str, Any]]:
    """Batch-load producer capability and conservative whole-job reuse eligibility for `job_ids`."""
    if not job_ids:
        return {}
    from ..capabilities import registry as cap_registry
    from . import v6_jobs

    ordered = sorted(job_ids)
    marks = ",".join("?" for _ in ordered)
    jobs_meta: dict[str, dict[str, Any]] = {}
    for jrow in conn.execute(
        f"SELECT job_id, capability_id, capability_version, status FROM jobs WHERE run_id=? AND job_id IN ({marks})",
        (run_id, *ordered),
    ).fetchall():
        cap = f"{jrow['capability_id']}@{jrow['capability_version']}"
        jobs_meta[jrow["job_id"]] = {
            "producer_capability": cap,
            "job_status": jrow["status"],
            "whole_job_reusable": False,
        }

    # Check physical node metadata and reuse opt-outs / independent_repeat strictly <= as_of_seq.
    has_nodes = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v6_nodes'").fetchone())
    has_attempts = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v6_job_attempts'").fetchone())
    nodes_by_job: dict[str, list[dict[str, Any]]] = {}
    if has_nodes:
        if has_attempts:
            sql = (
                f"SELECT n.node_id, n.branch_id, n.job_id, n.status, n.spec_json, a.identity_json "
                f"FROM v6_nodes n LEFT JOIN v6_job_attempts a ON a.run_id=n.run_id AND a.node_id=n.node_id "
                f"WHERE n.run_id=? AND n.job_id IN ({marks})"
            )
        else:
            sql = (
                f"SELECT node_id, branch_id, job_id, status, spec_json, NULL AS identity_json "
                f"FROM v6_nodes WHERE run_id=? AND job_id IN ({marks})"
            )
        for nrow in conn.execute(sql, (run_id, *ordered)).fetchall():
            nodes_by_job.setdefault(nrow["job_id"], []).append(dict(nrow))

    settled_node_ids: set[str] = set()
    all_nids = [n["node_id"] for nlist in nodes_by_job.values() for n in nlist]
    if all_nids:
        nmarks = ",".join("?" for _ in all_nids)
        for erow in conn.execute(
            f"""SELECT subject_id, new_state FROM events
                WHERE run_id=? AND kind='v6.node.settled' AND event_id<=?
                  AND subject_id IN ({nmarks})""",
            (run_id, int(as_of_seq), *all_nids),
        ).fetchall():
            if erow["new_state"] in ("SUCCEEDED", "REUSED"):
                settled_node_ids.add(erow["subject_id"])

    disable_cache: dict[str, bool] = {}
    for jid, meta in jobs_meta.items():
        if meta["job_status"] != "SUCCEEDED":
            continue
        nlist = nodes_by_job.get(jid) or []
        if not nlist:
            continue
        cap = meta["producer_capability"]
        if cap not in disable_cache:
            try:
                method = cap_registry.candidate(conn, cap)
                disable_cache[cap] = bool(
                    method and capability_contract.manifest_disable_cross_node_reuse(method["manifest"])
                )
            except Exception:
                disable_cache[cap] = True
        if disable_cache[cap]:
            continue
        eligible_node = False
        for nrow in nlist:
            if nrow["node_id"] not in settled_node_ids:
                continue
            try:
                spec = json.loads(nrow["spec_json"] or "{}")
            except Exception:
                continue
            if spec.get("independent_repeat"):
                continue
            raw_ident = nrow.get("identity_json")
            if raw_ident:
                try:
                    ident = json.loads(raw_ident)
                except Exception:
                    continue
                if isinstance(ident, dict):
                    if "independent_node" in ident:
                        continue
                    if "private_branch" in ident and ident["private_branch"] != caller_branch_id:
                        continue
            if caller_isolated and nrow.get("branch_id") != caller_branch_id:
                continue
            eligible_node = True
            break
        if eligible_node and v6_jobs._completed_job_reusable(conn, jid):
            meta["whole_job_reusable"] = True
    return jobs_meta


def query_authorized_objects(
    conn: sqlite3.Connection,
    row: dict[str, Any],
    raw_query: Any,
    *,
    module_instance: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return one permission-scoped, cursor-pinned page of authorized declared typed objects."""
    parsed = validate_objects_query(raw_query)
    filters: dict[str, str] = parsed["filters"]
    limit: int = parsed["limit"]
    cursor_state = parsed["cursor_state"]

    run_id, scope, authorized = _authorized_ref_set(conn, row, module_instance=module_instance)
    task_cursor = _task_event_cursor(conn, run_id, row.get("task_id"))
    if task_cursor is None:
        as_of_seq = 0
        authorized = set()
    else:
        as_of_seq = task_cursor

    offset = 0
    if cursor_state is not None:
        snap_seq, offset = cursor_state
        if task_cursor is None or snap_seq > task_cursor:
            raise SchemaInvalid(
                "objects.cursor snapshot exceeds this task's frozen event cursor",
                details={"reason": "invalid_pagination", "field": "objects.cursor"},
            )
        as_of_seq = snap_seq

    published_seq = _published_watermarks(conn, run_id, authorized, as_of_seq=as_of_seq)
    published_refs = set(published_seq)
    attested_types = artifact_service.object_types_for_refs(
        conn, run_id, sorted(published_refs), exclude_derived=True,
    )

    items: list[dict[str, Any]] = []
    if attested_types:
        typed_refs = sorted(attested_types)
        marks = ",".join("?" for _ in typed_refs)
        art_rows = conn.execute(
            f"""SELECT artifact_ref, kind, media_type, bytes, origin, job_id, provenance_json
                FROM artifacts
                WHERE run_id=? AND published=1 AND artifact_ref IN ({marks})""",
            (run_id, *typed_refs),
        ).fetchall()
        job_ids = {r["job_id"] for r in art_rows if r["job_id"]}
        caller_branch_id = None
        caller_isolated = False
        if scope.startswith("module:"):
            from . import v62_modules
            inst = module_instance if module_instance is not None else v62_modules._module(conn, run_id, scope)
            if inst is not None:
                caller_branch_id = inst["branch_id"] if "branch_id" in inst.keys() else None
                try:
                    grant = json.loads(inst["grant_json"] or "{}")
                    caller_isolated = grant.get("communication") == "isolated"
                except Exception:
                    caller_isolated = True
        job_info = _job_reuse_info(
            conn, run_id, job_ids, as_of_seq=as_of_seq,
            caller_branch_id=caller_branch_id, caller_isolated=caller_isolated,
        )

        req_type = filters.get("object_type")
        req_cap = filters.get("producer_capability")
        req_skey = filters.get("semantic_key")

        for arow in art_rows:
            ref = arow["artifact_ref"]
            ot = attested_types.get(ref)
            if not ot:
                continue
            if req_type is not None and ot != req_type:
                continue
            try:
                prov = json.loads(arow["provenance_json"] or "{}")
            except Exception:
                prov = {}
            skey = _trusted_semantic_key(prov)
            if req_skey is not None and skey != req_skey:
                continue
            jid = arow["job_id"]
            jmeta = job_info.get(jid) if jid else None
            prod_cap = jmeta["producer_capability"] if jmeta else None
            if req_cap is not None and prod_cap != req_cap:
                continue
            source_summary: dict[str, Any] = {
                "origin": arow["origin"],
                "whole_job_reusable": bool(
                    arow["origin"] == "JOB_OUTPUT" and jmeta and jmeta.get("whole_job_reusable")
                ),
            }
            if prod_cap is not None:
                source_summary["producer_capability"] = prod_cap
            if jmeta and jmeta.get("job_status"):
                source_summary["job_status"] = jmeta["job_status"]
            if isinstance(prov.get("role"), str) and prov["role"].strip():
                source_summary["role"] = prov["role"].strip()
            entry: dict[str, Any] = {
                "artifact_ref": ref,
                "object_type": ot,
                "kind": arow["kind"],
                "media_type": arow["media_type"],
                "bytes": int(arow["bytes"]),
                "published_event_id": published_seq[ref],
                "source_summary": source_summary,
            }
            if jid is not None:
                entry["producer_job_id"] = jid
            if skey is not None:
                entry["semantic_key"] = skey
            items.append(entry)

    # Filter first (done above), then deterministic sort, then slice.
    items.sort(key=lambda item: (-int(item["published_event_id"]), item["artifact_ref"]))
    total = len(items)
    page_items = items[offset : offset + limit]
    next_cursor = (
        _encode_cursor(as_of_seq, offset + len(page_items), filters)
        if offset + len(page_items) < total
        else None
    )
    return {
        "schema": SCHEMA,
        "context_view": CONTEXT_VIEW,
        "scope": scope,
        "snapshot_event_cursor": as_of_seq,
        "query": dict(filters),
        "items": page_items,
        "returned": len(page_items),
        "total_authorized_matching": total,
        "next_cursor": next_cursor,
        "note": (
            "Lists only authorized, non-retracted, declared-type objects published at or before "
            "snapshot_event_cursor. Discovery does not read content, expand authority, or imply "
            "scientific equivalence; pass artifact_ref explicitly to read or bind."
        ),
    }


def check_live_receipt(
    conn: sqlite3.Connection,
    row: dict[str, Any],
    answer: Any,
    *,
    module_instance: dict[str, Any] | None = None,
) -> None:
    """Re-verify that every artifact_ref in a replayed objects_page remains authorized & non-retracted."""
    if not isinstance(answer, dict) or answer.get("context_view") != CONTEXT_VIEW:
        return
    _, _, authorized = _authorized_ref_set(conn, row, module_instance=module_instance)
    for item in answer.get("items") or ():
        ref = item.get("artifact_ref") if isinstance(item, dict) else None
        if not isinstance(ref, str) or ref not in authorized:
            raise ScopeDenied(
                "A previously listed object is no longer authorized in this scope",
                details={"reason": "artifact_not_authorized", "field": "objects"},
            )


__all__ = [
    "CONTEXT_VIEW",
    "DEFAULT_LIMIT",
    "MAX_LIMIT",
    "OBJECTS_PARAM_SCHEMA",
    "SCHEMA",
    "check_live_receipt",
    "query_authorized_objects",
    "validate_objects_query",
]
