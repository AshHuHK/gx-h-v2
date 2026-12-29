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
    ∩ live module `visible_refs` & `recipe_holdout` (when scope is `module:*`)
    \\ retracted primary sources
- Batched server-attested type lookup via `artifacts.service.authorized_object_type_records(..., include_derived=True)`:
  lists declared non-derived objects (`derived=False`, `type_source='method_contract'|'declared'`) alongside
  verified published derived transforms (`derived=True`, `type_source='self_declared'|'undeclared'`),
  while legacy untyped non-derived artifacts keep existing read paths.
- Cursor-exact job status: replays `events` strictly `<= as_of_seq` (never leaks post-cursor settlement).
- Single-predicate reuse hint: delegates exclusively to `v6_jobs.reusable_public_job_outputs(..., through_cursor=as_of_seq)`
  and emits `whole_job_reusable: true` ONLY when that single authoritative predicate affirms the exact
  `artifact_ref` (omitted otherwise — zero parallel eligibility logic).
- Keyset continuation cursor (`(last_published_event_id, last_artifact_ref)` + 16-hex filter digest):
  compact (<160 bytes regardless of filter text length), stable against mid-pagination revocation,
  and NEVER trusted as an authorization basis (every page recomputes live authorization intersection
  and clamps `snapshot_seq <= task_cursor`).
- Never calls `object_envelope.project_run_objects` per ref and NEVER exposes cross-seat
  `same_content_siblings`, raw filesystem paths (`rel_path`), or full lineage graphs.
"""
from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
from typing import Any

from ..artifacts import canonical_json as canonical_json_mod
from ..artifacts import service as artifact_service
from ..capabilities import contract as capability_contract
from ..domain import ids
from ..errors import SchemaInvalid, ScopeDenied

SCHEMA = "gx.context.objects_page/1"
CONTEXT_VIEW = "objects_page"
DEFAULT_LIMIT = 12
MAX_LIMIT = 100
_PAGE_BYTE_HEADROOM = 1024
_ALLOWED_QUERY_KEYS = frozenset({"object_type", "producer_capability", "semantic_key", "cursor", "limit"})
_SEMANTIC_KEY_PROVENANCE_FIELDS = ("canonical_object_key",)

OBJECTS_PARAM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "object_type": {"type": "string", "minLength": 1, "maxLength": 128},
        "producer_capability": {"type": "string", "minLength": 1, "maxLength": 160},
        "semantic_key": {"type": "string", "minLength": 1, "maxLength": canonical_json_mod.MAX_SEMANTIC_KEY_LEN},
        "cursor": {"type": "string", "minLength": 1, "maxLength": 1024},
        "limit": {"type": "integer", "minimum": 1},
    },
}


def _filter_hash(filters: dict[str, str]) -> str:
    return hashlib.sha256(ids.canonical_json(filters).encode("utf-8")).hexdigest()[:16]


def _encode_cursor(snapshot_seq: int, last_pub_seq: int, last_ref: str, filters: dict[str, str]) -> str:
    """Encode an opaque keyset continuation token (unsigned; NEVER an authorization basis)."""
    payload = ids.canonical_json({
        "v": 2,
        "s": int(snapshot_seq),
        "p": int(last_pub_seq),
        "r": str(last_ref),
        "fh": _filter_hash(filters),
    }).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_cursor(token: str) -> tuple[int, int, str, str]:
    """Decode keyset cursor into `(snapshot_seq, last_pub_seq, last_ref, filter_hash)`.

    Security invariant: cursor payload is NEVER an authorization basis; callers always recompute
    live scope authorization and clamp `snapshot_seq <= task_cursor`.
    """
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
        or doc.get("v") != 2
        or type(doc.get("s")) is not int
        or doc["s"] < 0
        or type(doc.get("p")) is not int
        or doc["p"] < 0
        or not isinstance(doc.get("r"), str)
        or not doc["r"]
        or not isinstance(doc.get("fh"), str)
        or len(doc["fh"]) != 16
    ):
        raise SchemaInvalid(
            "Malformed objects.cursor payload",
            details={"reason": "invalid_pagination", "field": "objects.cursor"},
        )
    return doc["s"], doc["p"], doc["r"], doc["fh"]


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
    for key, max_len in (("producer_capability", 160), ("semantic_key", canonical_json_mod.MAX_SEMANTIC_KEY_LEN)):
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
        if type(val) is not int or val < 1:
            raise SchemaInvalid(
                "objects.limit must be a positive integer",
                details={"reason": "invalid_pagination", "field": "objects.limit"},
            )
        limit = min(val, MAX_LIMIT)

    cursor_token = raw.get("cursor")
    cursor_state = None
    if cursor_token is not None:
        snap_seq, last_pub_seq, last_ref, cursor_fh = _decode_cursor(cursor_token)
        if _filter_hash(filters) != cursor_fh:
            raise SchemaInvalid(
                "objects.cursor filters do not match the current query parameters",
                details={"reason": "invalid_pagination", "field": "objects.cursor"},
            )
        cursor_state = (snap_seq, last_pub_seq, last_ref)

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
        if authorized:
            # Shared per-instance retraction check covering local retractions, cross-Goal
            # transferred INGEST/JOB_OUTPUT retractions, admitted job-input retractions,
            # and derived transforms with retracted ancestors (preserving independent
            # same-SHA copies and zero-parent computations).
            eq = v62_sources.EvidenceQuery.current(conn, run_id, scope)
            mcache: dict[str, Any] = {}
            lcache: dict[str, set[str]] = {run_id: retracted}
            tcache: dict[str, bool] = {"sources": True}
            for ref in tuple(authorized):
                if v62_sources.instance_retracted(
                    conn, run_id, ref, scope=scope, eq=eq,
                    _manifest_cache=mcache, _local_retracted_cache=lcache, _table_cache=tcache,
                ):
                    authorized.discard(ref)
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


def _cursor_job_metadata(
    conn: sqlite3.Connection,
    run_id: str,
    job_ids: set[str],
    *,
    as_of_seq: int,
) -> dict[str, dict[str, Any]]:
    """Batch-load producer capability and cursor-exact job status strictly at `event_id <= as_of_seq`."""
    if not job_ids:
        return {}
    ordered = sorted(job_ids)
    marks = ",".join("?" for _ in ordered)
    jobs_meta: dict[str, dict[str, Any]] = {}
    for jrow in conn.execute(
        f"SELECT job_id, capability_id, capability_version FROM jobs WHERE run_id=? AND job_id IN ({marks})",
        (run_id, *ordered),
    ).fetchall():
        jobs_meta[jrow["job_id"]] = {
            "producer_capability": f"{jrow['capability_id']}@{jrow['capability_version']}",
            "job_status": None,
        }
    if not jobs_meta:
        return {}
    # Cursor-exact job status replay (mirrors object_envelope.load_run_fact_pack, never reads post-cursor jobs.status).
    for erow in conn.execute(
        f"""SELECT subject_id, kind, new_state
            FROM events
            WHERE run_id=? AND subject_kind='job' AND event_id<=?
              AND subject_id IN ({marks})
            ORDER BY event_id ASC""",
        (run_id, int(as_of_seq), *ordered),
    ).fetchall():
        meta = jobs_meta.get(erow["subject_id"])
        if meta is None:
            continue
        if meta["job_status"] is None:
            meta["job_status"] = "CREATED"
        if erow["kind"] == "job.transition" and erow["new_state"]:
            meta["job_status"] = str(erow["new_state"])
    return jobs_meta


def _authoritative_reusable_refs(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    scope: str,
    authorized_refs: set[str],
    as_of_seq: int,
) -> set[str]:
    """Single-predicate whole-job reuse lookup delegating exclusively to `v6_jobs.reusable_public_job_outputs`."""
    if not authorized_refs:
        return set()
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v6_job_attempts'").fetchone():
        return set()
    from . import v6_jobs
    rows = v6_jobs.reusable_public_job_outputs(
        conn,
        run_id,
        scope=scope,
        authorized_refs=authorized_refs,
        through_cursor=as_of_seq,
        limit=max(len(authorized_refs), 1),
    )
    return {
        item["result_ref"]
        for item in rows
        if isinstance(item, dict) and isinstance(item.get("result_ref"), str) and item.get("reusable_across_seats") is True
    }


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

    after_key: tuple[int, str] | None = None
    if cursor_state is not None:
        snap_seq, last_pub_seq, last_ref = cursor_state
        if task_cursor is None or snap_seq > task_cursor:
            raise SchemaInvalid(
                "objects.cursor snapshot exceeds this task's frozen event cursor",
                details={"reason": "invalid_pagination", "field": "objects.cursor"},
            )
        as_of_seq = snap_seq
        after_key = (last_pub_seq, last_ref)

    published_seq = _published_watermarks(conn, run_id, authorized, as_of_seq=as_of_seq)
    published_refs = set(published_seq)
    # Single-query server-attested classification: includes verified published derived transforms
    # AND ordinary published untyped artifacts (`type_source='undeclared'`) alongside typed objects,
    # while keeping malformed declarations and conflicted derived transforms excluded fail-closed.
    from . import workspace_objects
    allow_untyped = workspace_objects.workspace_api_version(conn, run_id) >= 1
    attested_records = artifact_service.authorized_object_type_records(
        conn, run_id, sorted(published_refs), include_derived=True, include_untyped=allow_untyped, as_of_seq=as_of_seq,
    )

    items: list[dict[str, Any]] = []
    if attested_records:
        typed_refs = sorted(attested_records)
        marks = ",".join("?" for _ in typed_refs)
        art_rows = conn.execute(
            f"""SELECT artifact_ref, kind, media_type, bytes, origin, job_id, provenance_json
                FROM artifacts
                WHERE run_id=? AND published=1 AND artifact_ref IN ({marks})""",
            (run_id, *typed_refs),
        ).fetchall()
        job_ids = {r["job_id"] for r in art_rows if r["job_id"]}
        job_meta = _cursor_job_metadata(conn, run_id, job_ids, as_of_seq=as_of_seq)
        reusable_refs = _authoritative_reusable_refs(
            conn, run_id, scope=scope, authorized_refs=authorized, as_of_seq=as_of_seq,
        )

        req_type = filters.get("object_type")
        req_cap = filters.get("producer_capability")
        req_skey = filters.get("semantic_key")

        for arow in art_rows:
            ref = arow["artifact_ref"]
            rec = attested_records.get(ref)
            if rec is None:
                continue
            ot = rec["object_type"]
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
            jmeta = job_meta.get(jid) if jid else None
            prod_cap = jmeta["producer_capability"] if jmeta else None
            if req_cap is not None and prod_cap != req_cap:
                continue
            source_summary: dict[str, Any] = {"origin": arow["origin"]}
            if prod_cap is not None:
                source_summary["producer_capability"] = prod_cap
            if jmeta and jmeta.get("job_status") is not None:
                source_summary["job_status"] = jmeta["job_status"]
            if not rec["derived"] and ref in reusable_refs:
                source_summary["whole_job_reusable"] = True
            if isinstance(prov.get("role"), str) and prov["role"].strip():
                source_summary["role"] = prov["role"].strip()
            entry: dict[str, Any] = {
                "artifact_ref": ref,
                **({"object_type": ot} if ot is not None else {}),
                "derived": bool(rec["derived"]),
                "type_source": rec["type_source"],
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

    # Filter first (above), then deterministic sort, then keyset continuation slice.
    items.sort(key=lambda item: (-int(item["published_event_id"]), item["artifact_ref"]))
    total = len(items)
    if after_key is not None:
        last_seq, last_ref = after_key
        remaining = [
            item for item in items
            if (int(item["published_event_id"]) < last_seq)
            or (int(item["published_event_id"]) == last_seq and item["artifact_ref"] > last_ref)
        ]
    else:
        remaining = items

    page_items = []
    from .. import contracts as _contracts
    raw_max = int(_contracts.response_limits()["max_response_bytes"])
    capped_max = min(24000, raw_max)
    byte_budget = max(256, capped_max - min(_PAGE_BYTE_HEADROOM, capped_max // 4))
    note_text = (
        "Lists only authorized, non-retracted, declared-type objects and verified derived transforms "
        "published at or before snapshot_event_cursor. Discovery does not read content, expand authority, "
        "or imply scientific equivalence; derived and type_source are server-attested, and "
        "whole_job_reusable is emitted only for non-derived outputs affirmed by GX's single reuse predicate. "
        "When paginating with next_cursor, repeat the same filter fields. Pass artifact_ref explicitly "
        "to read or bind."
    )

    def _build_page(items_slice: list[dict[str, Any]]) -> dict[str, Any]:
        has_more_now = len(remaining) > len(items_slice)
        nc = (
            _encode_cursor(
                as_of_seq,
                int(items_slice[-1]["published_event_id"]),
                items_slice[-1]["artifact_ref"],
                filters,
            )
            if has_more_now and items_slice
            else None
        )
        return {
            "schema": SCHEMA,
            "context_view": CONTEXT_VIEW,
            "scope": scope,
            "snapshot_event_cursor": as_of_seq,
            "query": dict(filters),
            "items": items_slice,
            "returned": len(items_slice),
            "total_authorized_matching": total,
            "next_cursor": nc,
            "note": note_text,
        }

    for entry in remaining[:limit]:
        candidate = [*page_items, entry]
        cand_page = _build_page(candidate)
        cand_bytes = len(ids.canonical_json(cand_page).encode("utf-8"))
        if cand_bytes > byte_budget:
            if page_items:
                break
            raise SchemaInvalid(
                "A single object discovery entry exceeds the response byte budget; narrow the query or read the artifact directly.",
                details={"reason": "invalid_pagination", "field": "objects.limit", "artifact_ref": entry.get("artifact_ref")},
            )
        page_items = candidate

    return _build_page(page_items)


def _is_objects_discovery_call(
    conn: sqlite3.Connection,
    call_key: tuple[str, str, str],
) -> bool | None:
    """Return True if p0_v6_native_calls recorded a gx_task_context(objects=...) call,
    False if it recorded a different tool or call shape (e.g. gx_read_artifact),
    or None if no parseable native call record exists (caller fails closed)."""
    rec = conn.execute(
        "SELECT request_json FROM p0_v6_native_calls WHERE thread_id=? AND turn_id=? AND call_id=?",
        call_key,
    ).fetchone()
    if rec is None:
        return None
    try:
        req = json.loads(rec[0])
    except Exception:
        return None
    if not isinstance(req, dict):
        return None
    tool = req.get("tool")
    args = req.get("arguments")
    return tool == "gx_task_context" and isinstance(args, dict) and "objects" in args


def check_live_receipt(
    conn: sqlite3.Connection,
    row: dict[str, Any],
    answer: Any,
    *,
    module_instance: dict[str, Any] | None = None,
    call_key: tuple[str, str, str] | None = None,
) -> None:
    """Re-verify that every artifact_ref in a replayed/redelivered objects_page remains authorized,
    non-retracted (including cross-Goal ancestry), and consistent with server-attested type records."""
    if not isinstance(answer, dict) or answer.get("context_view") != CONTEXT_VIEW:
        return
    if call_key is not None and _is_objects_discovery_call(conn, call_key) is False:
        return
    run_id, _, authorized = _authorized_ref_set(conn, row, module_instance=module_instance)
    listed_items = [item for item in (answer.get("items") or ()) if isinstance(item, dict)]
    listed_refs: list[str] = []
    for item in answer.get("items") or ():
        ref = item.get("artifact_ref") if isinstance(item, dict) else None
        if not isinstance(ref, str) or ref not in authorized:
            raise ScopeDenied(
                "A previously listed object is no longer authorized in this scope",
                details={"reason": "artifact_not_authorized", "field": "objects"},
            )
        listed_refs.append(ref)
    if listed_refs:
        raw_seq = answer.get("snapshot_event_cursor")
        snap_seq = raw_seq if type(raw_seq) is int and raw_seq >= 0 else None
        from . import workspace_objects
        allow_untyped = workspace_objects.workspace_api_version(conn, run_id) >= 1
        live_records = artifact_service.authorized_object_type_records(
            conn, run_id, listed_refs, include_derived=True, include_untyped=allow_untyped, as_of_seq=snap_seq,
        )
        for item in listed_items:
            ref = item["artifact_ref"]
            rec = live_records.get(ref)
            if rec is None:
                raise ScopeDenied(
                    "A previously listed object failed live server attestation",
                    details={"reason": "artifact_attestation_invalid", "field": "objects", "artifact_ref": ref},
                )
            if type(item.get("derived")) is not bool or item["derived"] is not bool(rec["derived"]):
                raise ScopeDenied(
                    "A previously listed object's derived attestation changed",
                    details={"reason": "artifact_attestation_invalid", "field": "objects", "artifact_ref": ref},
                )
            if type(item.get("type_source")) is not str or item["type_source"] != rec["type_source"]:
                raise ScopeDenied(
                    "A previously listed object's type_source attestation changed",
                    details={"reason": "artifact_attestation_invalid", "field": "objects", "artifact_ref": ref},
                )
            if item.get("object_type") != rec["object_type"]:
                raise ScopeDenied(
                    "A previously listed object's attested object_type changed",
                    details={"reason": "artifact_attestation_invalid", "field": "objects", "artifact_ref": ref},
                )
            if rec["derived"] and isinstance(item.get("source_summary"), dict) and "whole_job_reusable" in item["source_summary"]:
                raise ScopeDenied(
                    "A derived object cannot carry whole_job_reusable on replay",
                    details={"reason": "artifact_attestation_invalid", "field": "objects", "artifact_ref": ref},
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
