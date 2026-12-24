"""Received evidence. All locators refer to a sealed instance and a specific recipient.

Read callbacks and acknowledged incoming messages add facts under the existing
subject index in the event log. A child's read and a subsequent transfer are
different events. Receipt queries are side-effect free, including on old stores.
"""
from __future__ import annotations

import codecs
import hashlib
import json
from pathlib import Path
import re

from ..artifacts import ArtifactService
from ..artifacts.service import artifact_text_encoding, parsed_content_type
from ..domain import clock, ids
from ..errors import GxError
from ..persistence import store
from . import pool_threads, pools, seat_routing

PRODUCED = "gx.evidence.tool_result_produced"
EVENT = "gx.evidence.delivered"
SUBJECT = "evidence_delivery"
BYTE_VIEW = "gx.artifact.text/1"
MESSAGE_VIEW = "gx.handoff.message/2"
ARTIFACT_REF = re.compile(r"\bgxa_[a-zA-Z0-9_-]+")


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_advisory(conn, run_id, recipient, artifact_ref):
    """Keep diagnosis outside the returned original, including parsed scalar JSON."""
    from . import v621_policy
    from .v62_sources import EvidenceQuery, evidence_read, head_seq
    with evidence_read(conn):
        use = EvidenceQuery(conn, run_id, head_seq(conn), v621_policy.pinned(conn, run_id), recipient)
        decision = use.assess(artifact_ref, "READ_OR_DIAGNOSE")
        basis = decision.provenance_basis
        status = basis.get("source_status", decision.status)
        if status != "ELIGIBLE":
            return {"artifact_ref": artifact_ref, "purpose": "READ_OR_DIAGNOSE",
                    "source_status": status, "source_reason": basis.get("source_reason", decision.reason_code),
                    "as_of_seq": use.as_of_seq}


def receipt_pool(conn, run, thread, explicit=None):
    """Resolve the receiving transport from persisted evidence, never from today's default client."""
    if explicit:
        return explicit
    raw = pool_threads.native_id(thread)
    names = (thread,) if raw != thread else (raw, f"{pools.OAUTH_POOL}:{raw}", f"{pools.KIMI_POOL}:{raw}")
    placeholders = ",".join("?" for _ in names)
    has_pool = seat_routing.roots_has_pool_columns(conn)
    column = "r.pool_id" if has_pool else "NULL"
    rows = conn.execute(f"""SELECT {column},r.provider FROM p0_roots r WHERE r.run_id=?
        AND (r.thread_id IN ({placeholders}) OR r.thread_id IN (
            SELECT root_id FROM p0_native_child_meters WHERE run_id=? AND child_id IN ({placeholders})))""",
                        (run, *names, run, *names))
    matched = {pid or (pools.pool_for_provider(provider) if provider else None) for pid, provider in rows}
    if matched - {None}:
        return next(iter(matched)) if len(matched) == 1 else "UNKNOWN"
    # An unmatched historical thread is attributable only if the frozen pre-pool
    # policy specified one process home for every role and observed seats agree.
    policy = conn.execute("""SELECT json_extract(agent_policy_json,'$.p0_role_profiles')
        FROM runs WHERE run_id=? AND json_type(agent_policy_json,'$.p0_provider_pools') IS NULL
            AND json_type(agent_policy_json,'$.p0_seat_rules') IS NULL""", (run,)).fetchone()
    if policy and policy[0]:
        routes = json.loads(policy[0]).values()
        homes = {pools.pool_for_provider(r["provider"]) if r.get("provider") else None for r in routes}
        homes.update(pid or pools.pool_for_provider(provider) for pid, provider in conn.execute(
            f"SELECT DISTINCT {column},r.provider FROM p0_roots r WHERE r.run_id=?", (run,)) if pid or provider)
        if seat_routing._has_table(conn, "p0_scope_seats"):
            homes.update(r[0] for r in conn.execute("SELECT DISTINCT pool_id FROM p0_scope_seats WHERE run_id=?", (run,)))
        if len(homes) == 1 and None not in homes:
            return homes.pop()
    return "UNKNOWN"


def _record(conn, run, ref, sha, reader, recipient, task_id, turn, call, kind, parser, locator,
            *, via=None, text=None, stage="PARENT_RECEIVED", native_receipt=None, pool_id=None,
            root_thread_id=None, delivery_identity=None):
    task = conn.execute("SELECT scope,goal_version FROM v6_decision_tasks WHERE run_id=? AND task_id=?",
                        (run, task_id)).fetchone()
    if not task:
        return
    is_root = recipient == root_thread_id if root_thread_id else bool(native_receipt or conn.execute(
        "SELECT 1 FROM p0_roots WHERE run_id=? AND task_id=? AND thread_id=?",
        (run, task_id, recipient)).fetchone())
    seat = "LEAD" if task["scope"] == "run" and is_root else "ASSISTANT"
    reader_seat = seat if reader == recipient else "ASSISTANT"
    fact = dict(scope_id=run, decision_scope=task["scope"], goal_version=task["goal_version"],
                task_id=task_id, reader_id=reader, reader_seat=reader_seat, recipient_id=recipient,
                recipient_seat=seat, turn_id=turn, call_id=call, artifact_ref=ref,
                sha256=sha, delivery_kind=kind, parser_version=parser, range_spec=locator)
    fact["pool_id"] = receipt_pool(conn, run, recipient, pool_id)
    if native_receipt:
        fact["native_receipt"] = native_receipt
    if via:
        fact["via"] = via
    if kind == "SUMMARY":
        fact["text"] = text
    # Recovery and repeated host notifications carry the same delivery identity.
    key = ids.sha256_of_obj([delivery_identity, ref, sha, fact["pool_id"], recipient, kind]
                            if delivery_identity is not None else fact)
    if text is not None:
        fact["text"] = text
    exists = conn.execute("""SELECT 1 FROM events WHERE subject_kind=? AND subject_id=? AND run_id=?
        AND kind=? AND actor=? AND json_extract(payload_json,'$.receipt_key')=? LIMIT 1""",
        (SUBJECT, ref, run, EVENT, recipient, key)).fetchone()
    if not exists:
        store.append_event(conn, run_id=run, kind=EVENT, subject_kind=SUBJECT, subject_id=ref,
                           actor=recipient, payload={**fact, "receipt_key": key, "observed_stage": stage,
                                                    "model_input_status": "UNOBSERVED"}, evidence_level="EXECUTION_OBSERVED")


def _source_view(parser, extractor):
    return f"{parser}; {extractor}" if extractor else parser


def read_identity(pool_id, thread, turn, call):
    return ids.sha256_of_obj([pool_id, thread, turn, call])


def read_produced(conn, root, request, answer, pool_id):
    """Freeze the effective native request and exact output, including a replayed operation."""
    thread, turn, call, tool = (request[k] for k in ("threadId", "turnId", "callId", "tool"))
    arguments = request["arguments"]
    key = read_identity(pool_id, thread, turn, call)
    if conn.execute("SELECT 1 FROM events WHERE subject_kind='tool_read' AND run_id=? AND kind=? AND subject_id=?",
                    (root["run_id"], PRODUCED, key)).fetchone():
        return
    store.append_event(conn, run_id=root["run_id"], kind=PRODUCED, actor=thread,
        subject_kind="tool_read", subject_id=key, payload=dict(
            observed_stage="TOOL_RESULT_PRODUCED", pool_id=pool_id, thread_id=thread,
            turn_id=turn, call_id=call, tool=tool, task_id=root["task_id"], parent_thread_id=root["thread_id"],
            arguments_sha256=ids.sha256_of_obj(arguments), result_sha256=ids.sha256_of_obj(answer),
            artifact_ref=answer["source_ref"] if tool == "gx_read_source" else arguments["ref"]),
        evidence_level="EXECUTION_OBSERVED")


JSON_INDEX_SCHEMA, JSON_PROJECTION_SCHEMA = "gx.artifact.json_index/1", "gx.artifact.json_projection/1"
JSON_READ_VIEW_SCHEMAS = (JSON_INDEX_SCHEMA, JSON_PROJECTION_SCHEMA)
TEXT_INDEX_SCHEMA = "gx.artifact.text_index/1"
TEXT_SEARCH_SCHEMA = "gx.artifact.text_search/1"
TEXT_SEARCH_BATCH_SCHEMA = "gx.artifact.text_search_batch/1"
TEXT_LINES_SCHEMA = "gx.artifact.text_lines/1"
TEXT_READ_VIEW_SCHEMAS = (TEXT_INDEX_SCHEMA, TEXT_SEARCH_SCHEMA, TEXT_SEARCH_BATCH_SCHEMA, TEXT_LINES_SCHEMA)
ALL_STRUCTURED_READ_VIEW_SCHEMAS = (*JSON_READ_VIEW_SCHEMAS, *TEXT_READ_VIEW_SCHEMAS)


def _walk_json_pointer(doc, pointer, *, fallback_missing=False):
    """Strict RFC 6901 pointer traversal returning (found, node, resolved_pointer, missing_segment)."""
    from ..errors import SchemaInvalid
    if not isinstance(pointer, str) or (pointer and not pointer.startswith("/")):
        raise SchemaInvalid("json_pointer must start with '/'", details={"field": "json_pointer", "reason": "invalid_parameter"})
    raw_tokens = pointer[1:].split("/") if pointer else ()
    decoded = []
    for raw_tok in raw_tokens:
        if "~" in raw_tok and re.search(r"~(?![01])", raw_tok):
            raise SchemaInvalid(f"Invalid RFC 6901 escape in {pointer!r}", details={"field": "json_pointer", "reason": "invalid_parameter"})
        decoded.append((raw_tok, raw_tok.replace("~1", "/").replace("~0", "~")))
    cur = doc
    matched_raw = []
    for raw_tok, tok in decoded:
        if isinstance(cur, dict) and tok in cur:
            cur = cur[tok]
            matched_raw.append(raw_tok)
        elif isinstance(cur, list) and re.fullmatch(r"0|[1-9][0-9]*", tok) and int(tok) < len(cur):
            cur = cur[int(tok)]
            matched_raw.append(raw_tok)
        else:
            if isinstance(cur, list) and tok.isdigit() and len(tok) > 1 and tok.startswith("0"):
                raise SchemaInvalid(f"Invalid RFC 6901 array index {tok!r}", details={"field": "json_pointer", "reason": "invalid_parameter"})
            if not fallback_missing:
                raise SchemaInvalid(f"json_pointer segment {tok!r} not found", details={"field": "json_pointer", "reason": "pointer_not_found"})
            parent_ptr = ("/" + "/".join(matched_raw)) if matched_raw else ""
            return False, cur, parent_ptr, tok
    return True, cur, pointer, None


def resolve_json_pointer(doc, pointer):
    """Strict RFC 6901 pointer resolver (empty allowed only for index root)."""
    _, target, _, _ = _walk_json_pointer(doc, pointer, fallback_missing=False)
    return target


def build_json_read_view(doc, ref, sha, *, view=None, pointer=None, budget=8192, offset=0, fallback_missing=False):
    """Build explicit content-derived JSON index (with offset pagination) or RFC 6901 fragment projection."""
    from ..errors import SchemaInvalid
    size = lambda x: len(ids.canonical_json(x).encode("utf-8"))
    def _clip(text, limit=256):
        return text if not isinstance(text, str) or len(text) <= limit else text[:limit] + "...(truncated)"
    def _seal(obj):
        return {**obj, "fragment_sha256": ids.sha256_of_obj(obj)}
    def _index(val, ptr, fallback=None, start=0, extra=None):
        is_d = isinstance(val, dict)
        items = list(val.items()) if is_d else list(enumerate(val)) if isinstance(val, list) else None
        safe_extra = {k: _clip(v) if isinstance(v, str) else v for k, v in (extra or {}).items()}
        safe_ptr = _clip(ptr)
        base = {"schema": JSON_INDEX_SCHEMA, "artifact_ref": ref, "sha256": sha, "view": "index", "pointer": safe_ptr,
                "read_view_version": "2", "structure_kind": "content_derived", "container_type": type(val).__name__,
                **({"total_items": len(items), "offset": start} if items is not None else {"encoded_bytes": size(val), "note": "Use gx_read_artifact(ref=..., offset=0) for raw byte pagination."}),
                **({"fallback_reason": fallback} if fallback else {}),
                **safe_extra}
        if items is None:
            sealed = _seal(base)
            if size(sealed) <= budget:
                return sealed
            compact = {"schema": JSON_INDEX_SCHEMA, "artifact_ref": ref, "sha256": sha, "view": "index", "pointer": safe_ptr,
                       "read_view_version": "2", "structure_kind": "content_derived", "container_type": type(val).__name__,
                       "note": "Use gx_read_artifact(ref=..., offset=0) for raw byte pagination.",
                       **({"fallback_reason": fallback} if fallback else {})}
            return _seal(compact)
        entries, trunc = [], False
        for k, v in items[start:]:
            ent = {("key" if is_d else "index"): k, "type": type(v).__name__, "encoded_bytes": size(v), **({"length": len(v)} if isinstance(v, (dict, list, str)) else {})}
            cand = {**base, "entries": [*entries, ent], "truncated": True, "next_offset": start + len(entries) + 1, "fragment_sha256": "0" * 64}
            if size(cand) > budget:
                trunc = True
                break
            entries.append(ent)
        if trunc and not entries:
            # Even the first entry's key/metadata exceeds budget; emit bounded raw byte-paging guidance with no stuck cursor.
            compact = {**base, "entries": [], "truncated": True,
                       "note": "Entry metadata exceeds view budget; use gx_read_artifact(ref=..., offset=0) for raw byte pagination."}
            sealed = _seal(compact)
            if size(sealed) <= budget:
                return sealed
            minimal = {"schema": JSON_INDEX_SCHEMA, "artifact_ref": ref, "sha256": sha, "view": "index", "pointer": safe_ptr,
                       "read_view_version": "2", "structure_kind": "content_derived", "container_type": type(val).__name__,
                       "total_items": len(items), "offset": start, "entries": [], "truncated": True,
                       "note": "Use gx_read_artifact(ref=..., offset=0) for raw byte pagination.",
                       **({"fallback_reason": fallback} if fallback else {})}
            return _seal(minimal)
        out = {**base, "entries": entries, "truncated": trunc, **({"next_offset": start + len(entries)} if trunc else {})}
        return _seal(out)
    if view == "index":
        found, target, parent_ptr, missing_seg = _walk_json_pointer(doc, pointer or "", fallback_missing=fallback_missing)
        if not found:
            return _index(target, parent_ptr, fallback="pointer_not_found", start=0,
                          extra={"requested_pointer": pointer or "", "missing_segment": missing_seg})
        return _index(target, pointer or "", start=offset)
    if not pointer: raise SchemaInvalid("json_pointer must be a nonempty RFC 6901 path", details={"field": "json_pointer", "reason": "invalid_parameter"})
    found, target, parent_ptr, missing_seg = _walk_json_pointer(doc, pointer, fallback_missing=fallback_missing)
    if not found:
        return _index(target, parent_ptr, fallback="pointer_not_found", start=0,
                      extra={"requested_pointer": pointer, "missing_segment": missing_seg})
    projection = {"schema": JSON_PROJECTION_SCHEMA, "artifact_ref": ref, "sha256": sha, "view": "json_pointer",
                  "json_pointer": pointer, "read_view_version": "2", "value": target, "fragment_sha256": ids.sha256_of_obj(target)}
    if size(projection) <= budget:
        return projection
    return _index(target, pointer, fallback="value_exceeds_budget" if isinstance(target, (dict, list)) else "scalar_exceeds_budget")


def _detect_text_format(media_type=None, rel_path=None):
    mt = (media_type or "").lower()
    rp = (rel_path or "").lower()
    if rp.endswith(".csv") or "text/csv" in mt:
        return "csv"
    if rp.endswith(".tsv") or "tab-separated-values" in mt:
        return "tsv"
    if rp.endswith((".xml", ".nxml", ".jats")) or "xml" in mt:
        return "xml"
    if rp.endswith((".md", ".markdown")) or "markdown" in mt:
        return "markdown"
    if rp.endswith((".cif", ".mmcif")) or "cif" in mt:
        return "cif"
    if rp.endswith((".fa", ".fasta", ".faa", ".fna")):
        return "fasta"
    return "text"


def build_text_read_view(
    raw_bytes: bytes,
    ref: str,
    sha: str,
    *,
    media_type=None,
    rel_path=None,
    view=None,
    query=None,
    queries=None,
    start_line=None,
    end_line=None,
    offset: int = 0,
    budget: int = 24000,
):
    """Build bounded content-derived text index, literal search hits (single or batch), or exact verbatim line range."""
    from ..errors import SchemaInvalid
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SchemaInvalid(
            "This artifact is binary and cannot be indexed or line-searched as UTF-8 text; use raw offset pagination.",
            details={"field": "view" if view else ("queries" if queries is not None else ("query" if query else "start_line")), "reason": "artifact_not_text"},
        ) from exc

    raw_lines = raw_bytes.splitlines(keepends=True)
    lines = [ln.decode("utf-8") for ln in raw_lines]
    total_lines = len(lines)
    total_bytes = len(raw_bytes)
    byte_starts = []
    pos = 0
    for bl in raw_lines:
        byte_starts.append(pos)
        pos += len(bl)
    size = lambda x: len(ids.canonical_json(x).encode("utf-8"))

    if start_line is not None:
        if type(start_line) is not int or start_line < 1:
            raise SchemaInvalid("start_line must be a positive 1-indexed integer", details={"field": "start_line", "reason": "invalid_parameter"})
        if end_line is not None and (type(end_line) is not int or end_line < start_line):
            raise SchemaInvalid("end_line must be an integer >= start_line", details={"field": "end_line", "reason": "invalid_parameter"})
        if start_line > max(1, total_lines):
            out = {
                "schema": TEXT_LINES_SCHEMA, "artifact_ref": ref, "sha256": sha,
                "read_view_version": "2", "total_lines": total_lines, "total_bytes": total_bytes,
                "start_line": start_line, "end_line_returned": start_line - 1,
                "byte_start": total_bytes, "byte_end": total_bytes, "text": "", "truncated": False,
            }
            return {**out, "fragment_sha256": ids.sha256_of_obj(out)}
        req_end = min(total_lines, end_line if end_line is not None else min(total_lines, start_line + 199))
        selected, trunc, next_ln = [], False, None
        cur_end = start_line - 1
        byte_start = byte_starts[start_line - 1]
        byte_end = byte_start
        for idx in range(start_line - 1, req_end):
            cand_text = "".join(selected) + lines[idx]
            cand_end_b = byte_starts[idx] + len(raw_lines[idx])
            probe = {
                "schema": TEXT_LINES_SCHEMA, "artifact_ref": ref, "sha256": sha,
                "read_view_version": "2", "total_lines": total_lines, "total_bytes": total_bytes,
                "start_line": start_line, "end_line_returned": idx + 1,
                "byte_start": byte_start, "byte_end": cand_end_b,
                "text": cand_text, "truncated": True, "next_line": idx + 2, "fragment_sha256": "0" * 64,
            }
            if selected and size(probe) > budget:
                trunc = True
                next_ln = idx + 1
                break
            selected.append(lines[idx])
            cur_end = idx + 1
            byte_end = cand_end_b
            if size(probe) > budget:
                # Single line exceeds budget: truncate string cleanly and guide raw byte offset.
                clipped = lines[idx][: max(256, budget // 2)]
                selected[-1] = clipped
                byte_end = byte_start + len(clipped.encode("utf-8"))
                trunc = True
                next_ln = idx + 2 if idx + 1 < total_lines else None
                break
        if not trunc and cur_end < total_lines and end_line is None:
            trunc = True
            next_ln = cur_end + 1
        out = {
            "schema": TEXT_LINES_SCHEMA, "artifact_ref": ref, "sha256": sha,
            "read_view_version": "2", "total_lines": total_lines, "total_bytes": total_bytes,
            "start_line": start_line, "end_line_returned": cur_end,
            "byte_start": byte_start, "byte_end": byte_end,
            "text": "".join(selected), "truncated": trunc,
            **({"next_line": next_ln} if next_ln is not None else {}),
        }
        return {**out, "fragment_sha256": ids.sha256_of_obj(out)}

    if queries is not None:
        if not isinstance(queries, list) or not (1 <= len(queries) <= 12):
            raise SchemaInvalid("queries must be a list of 1 to 12 nonempty strings", details={"field": "queries", "reason": "invalid_parameter"})
        needles = []
        for q in queries:
            if not isinstance(q, str) or not q.strip() or len(q.strip()) > 200:
                raise SchemaInvalid("Each item in queries must be a nonempty string up to 200 characters", details={"field": "queries", "reason": "invalid_parameter"})
            needles.append(q.strip())
        lines_lower = [ln.lower() for ln in lines]
        per_q_budget = max(1400, min(4096, budget // max(1, len(needles))))
        results = []
        for needle in needles:
            nl = needle.lower()
            all_hits = [i for i, lnl in enumerate(lines_lower) if nl in lnl]
            matches, trunc = [], False
            for idx in all_hits[:12]:
                ent = {
                    "line": idx + 1,
                    "byte_offset": byte_starts[idx],
                    "preview": lines[idx].rstrip("\r\n")[:220],
                }
                probe_q = {"query": needle, "total_matches": len(all_hits), "matches": [*matches, ent], "truncated": True}
                if matches and size(probe_q) > per_q_budget:
                    trunc = True
                    break
                matches.append(ent)
            if len(matches) < len(all_hits):
                trunc = True
            cand_entry = {"query": needle, "total_matches": len(all_hits), "matches": matches, "truncated": trunc}
            probe_all = {
                "schema": TEXT_SEARCH_BATCH_SCHEMA, "artifact_ref": ref, "sha256": sha,
                "read_view_version": "2", "total_lines": total_lines, "total_bytes": total_bytes,
                "results": [*results, cand_entry], "fragment_sha256": "0" * 64,
            }
            if results and size(probe_all) > budget:
                # Fit summary-only counts for remaining queries cleanly without dropping any query
                cand_entry = {"query": needle, "total_matches": len(all_hits), "matches": matches[:2], "truncated": len(all_hits) > 2}
            results.append(cand_entry)
        out = {
            "schema": TEXT_SEARCH_BATCH_SCHEMA, "artifact_ref": ref, "sha256": sha,
            "read_view_version": "2", "total_lines": total_lines, "total_bytes": total_bytes,
            "results": results,
            "hint": "Read verbatim lines with gx_read_artifact(ref, start_line=..., end_line=...) or paginate one query with gx_read_artifact(ref, query=..., offset=...).",
        }
        return {**out, "fragment_sha256": ids.sha256_of_obj(out)}

    if query is not None:
        needle = query.strip()
        if not needle or len(needle) > 200:
            raise SchemaInvalid("query must be a nonempty string up to 200 characters", details={"field": "query", "reason": "invalid_parameter"})
        needle_l = needle.lower()
        all_hits = [i for i, ln in enumerate(lines) if needle_l in ln.lower()]
        view_budget = min(8192, budget)
        matches, trunc = [], False
        for idx in all_hits[offset: offset + 40]:
            ent = {
                "line": idx + 1,
                "byte_offset": byte_starts[idx],
                "preview": lines[idx].rstrip("\r\n")[:220],
            }
            if idx > 0:
                ent["prev_line"] = lines[idx - 1].rstrip("\r\n")[:120]
            if idx + 1 < total_lines:
                ent["next_line"] = lines[idx + 1].rstrip("\r\n")[:120]
            probe = {
                "schema": TEXT_SEARCH_SCHEMA, "artifact_ref": ref, "sha256": sha,
                "read_view_version": "2", "query": needle, "total_lines": total_lines,
                "total_bytes": total_bytes, "total_matches": len(all_hits), "offset": offset,
                "matches": [*matches, ent], "truncated": True, "next_offset": offset + len(matches) + 1,
                "fragment_sha256": "0" * 64,
            }
            if matches and size(probe) > view_budget:
                trunc = True
                break
            matches.append(ent)
        if offset + len(matches) < len(all_hits):
            trunc = True
        out = {
            "schema": TEXT_SEARCH_SCHEMA, "artifact_ref": ref, "sha256": sha,
            "read_view_version": "2", "query": needle, "total_lines": total_lines,
            "total_bytes": total_bytes, "total_matches": len(all_hits), "offset": offset,
            "matches": matches, "truncated": trunc,
            **({"next_offset": offset + len(matches)} if trunc else {}),
            "hint": "Read verbatim lines with gx_read_artifact(ref, start_line=..., end_line=...) or raw bytes with offset=byte_offset.",
        }
        return {**out, "fragment_sha256": ids.sha256_of_obj(out)}

    # view == "index"
    fmt = _detect_text_format(media_type, rel_path)
    entries = []
    if fmt in ("csv", "tsv") and lines:
        sep = "\t" if fmt == "tsv" else ","
        header_cols = [c.strip() for c in lines[0].rstrip("\r\n").split(sep)][:40]
        entries.append({"kind": "header", "line": 1, "byte_offset": 0, "columns": header_cols, "data_rows": max(0, total_lines - 1)})
        step = max(1, total_lines // 10)
        for idx in range(1, total_lines, step):
            entries.append({"kind": "sample_row", "line": idx + 1, "byte_offset": byte_starts[idx], "preview": lines[idx].rstrip("\r\n")[:160]})
    else:
        for idx, ln in enumerate(lines):
            s = ln.strip()
            if not s:
                continue
            hit = None
            if fmt == "markdown" and re.match(r"^#{1,6}\s+\S", s):
                hit = ("heading", s[:140])
            elif fmt == "xml" and re.search(r"<(?:sec|title|article-title|table-wrap|abstract|body|back)\b", s):
                hit = ("xml_section", re.sub(r"\s+", " ", s)[:140])
            elif fmt == "cif" and (s.startswith(("data_", "loop_", "save_")) or (s.startswith("_") and "." in s.split()[0] and (idx == 0 or not lines[idx - 1].strip().startswith(s.split(".")[0] + ".")))):
                hit = ("cif_block", s[:120])
            elif fmt == "fasta" and s.startswith(">"):
                hit = ("fasta_header", s[:140])
            elif fmt == "text" and (re.match(r"^(?:def |class |#{1,4}\s|[A-Z][A-Z0-9 _-]{3,40}:)", s)):
                hit = ("section", s[:140])
            if hit:
                entries.append({"kind": hit[0], "line": idx + 1, "byte_offset": byte_starts[idx], "label": hit[1]})
        if not entries and lines:
            step = max(1, total_lines // 12)
            for idx in range(0, total_lines, step):
                entries.append({"kind": "line_anchor", "line": idx + 1, "byte_offset": byte_starts[idx], "preview": lines[idx].rstrip("\r\n")[:140]})

    view_budget = min(8192, budget)
    packed, trunc = [], False
    for ent in entries[offset:]:
        probe = {
            "schema": TEXT_INDEX_SCHEMA, "artifact_ref": ref, "sha256": sha, "view": "index",
            "read_view_version": "2", "structure_kind": "content_derived", "format": fmt,
            "total_lines": total_lines, "total_bytes": total_bytes, "total_entries": len(entries),
            "offset": offset, "entries": [*packed, ent], "truncated": True,
            "next_offset": offset + len(packed) + 1, "fragment_sha256": "0" * 64,
        }
        if packed and size(probe) > view_budget:
            trunc = True
            break
        packed.append(ent)
    if offset + len(packed) < len(entries):
        trunc = True
    out = {
        "schema": TEXT_INDEX_SCHEMA, "artifact_ref": ref, "sha256": sha, "view": "index",
        "read_view_version": "2", "structure_kind": "content_derived", "format": fmt,
        "total_lines": total_lines, "total_bytes": total_bytes, "total_entries": len(entries),
        "offset": offset, "entries": packed, "truncated": trunc,
        **({"next_offset": offset + len(packed)} if trunc else {}),
        "hint": "Use gx_read_artifact(ref, query='...') to search or gx_read_artifact(ref, start_line=..., end_line=...) for verbatim lines.",
    }
    return {**out, "fragment_sha256": ids.sha256_of_obj(out)}


def confirm_read(conn, run, key, fact, body, arguments):
    """Project one exact typed completion into GX's existing scientific and seat receipts."""
    thread, turn, call = (fact[k] for k in ("thread_id", "turn_id", "call_id"))
    task, pool, ref = (fact[k] for k in ("task_id", "pool_id", "artifact_ref"))
    root = dict(run_id=run, task_id=task, thread_id=fact["parent_thread_id"], pool_id=pool)
    if fact["tool"] == "gx_read_source":
        from . import v62_sources
        now = clock.now_iso()
        for seg in v62_sources.source_read_segments(body):
            conn.execute("INSERT OR IGNORE INTO source_reads (receipt_id,source_id,segment_id,text_sha256,task_id,lease_id,principal,delivered_at) VALUES(?,?,?,?,?,?,?,?)",
                         (seg["receipt_id"], body["source_id"], seg["segment_id"], seg["text_sha256"], task, body["lease_id"], thread, now))
        record_source_read(conn, root, thread, turn, call, body, key=key)
        return
    from . import recipe_holdout, seat_routing, v6_goal
    meta = conn.execute("SELECT sha256,bytes,kind,media_type,rel_path FROM artifacts WHERE artifact_ref=?", (ref,)).fetchone()
    disclosed = None
    if meta["kind"] == "research_brief" and "endpoint_offset" not in arguments:
        prev = conn.execute("SELECT json_extract(payload_json,'$.range_spec.disclosed_refs'),json_extract(payload_json,'$.range_spec.unverified_exposure') FROM events WHERE subject_kind=? AND subject_id=? AND run_id=? AND kind=? AND actor=? AND json_extract(payload_json,'$.sha256')=? AND json_extract(payload_json,'$.via')=? LIMIT 1", (SUBJECT, ref, run, EVENT, thread, meta["sha256"], key)).fetchone()
        disclosed = ({"unverified_exposure": True} if prev[1] else {"disclosed_refs": json.loads(prev[0])}) if (prev and (prev[0] is not None or prev[1])) else recipe_holdout.brief_delivery_note(conn, ref, meta["sha256"], body, arguments)
    if isinstance(body, dict) and body.get("schema") in JSON_READ_VIEW_SCHEMAS:
        is_idx = body["schema"] == JSON_INDEX_SCHEMA
        bounds = {"pointer": body.get("pointer" if is_idx else "json_pointer", ""), "view_version": body.get("read_view_version", "2"),
                  "fragment_sha256": body.get("fragment_sha256"), **({"structure_kind": body.get("structure_kind", "content_derived")} if is_idx else {})}
        return record_artifact_read(conn, root, ref, meta["sha256"], thread, turn, call, body, view="json_index" if is_idx else "json_pointer", page_range=bounds, key=key, disclosed=disclosed)
    if isinstance(body, dict) and body.get("schema") in TEXT_READ_VIEW_SCHEMAS:
        sc = body["schema"]
        if sc == TEXT_LINES_SCHEMA:
            bounds = {
                "start": int(body.get("byte_start", 0)),
                "end": int(body.get("byte_end", 0)),
                "start_line": body.get("start_line"),
                "end_line": body.get("end_line_returned"),
                "text_sha256": _digest(body.get("text", "")),
                "view_version": body.get("read_view_version", "2"),
            }
            return record_artifact_read(conn, root, ref, meta["sha256"], thread, turn, call, body, view="text_lines", page_range=bounds, key=key, disclosed=disclosed)
        vname = "text_index" if sc == TEXT_INDEX_SCHEMA else "text_search"
        bounds = {"view_version": body.get("read_view_version", "2"), "fragment_sha256": body.get("fragment_sha256")}
        return record_artifact_read(conn, root, ref, meta["sha256"], thread, turn, call, body, view=vname, page_range=bounds, key=key, disclosed=disclosed)
    endpoint = "endpoint_offset" in arguments
    # A verified byte page identifies its original by content digest. This also
    # distinguishes a saved full JSON result delivered before default pagination.
    byte_page = ArtifactService.is_byte_page(body, ref, meta["sha256"])
    is_json = not endpoint and "offset" not in arguments and not byte_page and v6_goal._is_json_artifact(meta)
    if endpoint:
        view = "endpoint"
        bounds = dict(endpoint_offset=arguments["endpoint_offset"], endpoint_total=body.get("endpoint_total"),
                      returned_rows=len(body.get("endpoint_rows") or ()), next_endpoint_offset=body.get("next_endpoint_offset"),
                      eof=body.get("next_endpoint_offset") is None)
        full = False
    elif is_json:
        view, full = "json", True
        bounds = dict(offset=0, bytes=meta["bytes"], total_bytes=meta["bytes"], eof=True)
    else:
        view = "bytes"
        page = body["metadata"]
        full = page["offset"] == 0 and page["returned_bytes"] >= meta["bytes"] and not body["truncated"]
        bounds = dict(offset=page["offset"], bytes=page["returned_bytes"], total_bytes=meta["bytes"],
                      next_offset=page.get("next_offset"), eof=not body["truncated"] and page.get("next_offset") is None)
    record_artifact_read(conn, root, ref, meta["sha256"], thread, turn, call, body,
                         view=view, page_range=bounds if endpoint else None, key=key, disclosed=disclosed)
    if meta["kind"] == "module_report_bundle":
        scope = conn.execute("SELECT scope FROM v6_decision_tasks WHERE task_id=? AND run_id=?", (task, run)).fetchone()
        child = thread != root["thread_id"]
        actor = "native_subagent" if child else "lead" if scope and scope[0] == "run" else "module"
        seat_routing.record_explicit_body_read(conn, run, ref, actor_kind=actor, actor_id=thread, pool_id=pool,
            task_id=task, thread_id=thread, turn_id=turn, call_id=call, artifact_sha256=meta["sha256"],
            read_scope="full" if full else "partial", page_range=bounds,
            detail={"parent_thread_id":root["thread_id"]} if child else None)
        if is_json and not child and isinstance(body, dict):
            record_report(conn, root, turn, call, {**body, "report_ref":ref}, stage="TOOL_OUTPUT_CONFIRMED")


def record_source_read(conn, root, thread, turn, call, answer, *, key):
    from . import v62_sources
    parser_v = _source_view(answer["parser"], (answer.get("parsing") or {}).get("extractor"))
    segs = v62_sources.source_read_segments(answer)
    for kind, locator in ([("RAW_SPAN", {"unit": "segment", "id": s["segment_id"], "source_id": answer["source_id"], "text_sha256": s["text_sha256"], "receipt_id": s["receipt_id"]}) for s in segs]
                          or [("DOCUMENT", {"unit": "index", "segments": [s["segment_id"] for s in answer.get("segments", ())]})]):
        _record(conn, root["run_id"], answer["source_ref"], answer["source_sha256"], thread, thread, root["task_id"], turn, call, kind, parser_v, locator, via=key, pool_id=root["pool_id"], stage="TOOL_OUTPUT_CONFIRMED", root_thread_id=root["thread_id"])


def record_artifact_read(conn, root, ref, sha, thread, turn, call, body, *, view, page_range=None, key, disclosed=None):
    if not root or not thread:
        return
    locator = {"unit": view, **(page_range or {})}
    kind = "SUMMARY" if view in ("json_index", "json_pointer", "text_index", "text_search") else "DOCUMENT"
    if view == "bytes" and isinstance(body.get("content"), str):
        meta = body["metadata"]
        locator = dict(unit="bytes", start=meta["offset"], end=meta["offset"] + meta["returned_bytes"],
                       text_sha256=_digest(body["content"]))
        kind = "RAW_SPAN"
    elif view == "text_lines" and isinstance(body.get("text"), str):
        locator = {"unit": "bytes", **(page_range or {})}
        kind = "RAW_SPAN"
    locator.update(disclosed or {})
    parser = body["schema"] if view in ("endpoint", "json_index", "json_pointer", "text_index", "text_search", "text_lines") else "gx.artifact.json/1" if view == "json" else BYTE_VIEW
    raw_text = body.get("content") if view == "bytes" else body.get("text") if view == "text_lines" else None
    _record(conn, root["run_id"], ref, sha, thread, thread, root["task_id"], turn, call, kind, parser, locator,
            via=key, pool_id=root["pool_id"], stage="TOOL_OUTPUT_CONFIRMED", root_thread_id=root["thread_id"],
            text=raw_text if kind == "RAW_SPAN" and thread != root["thread_id"] else None)


def _segment(conn, receipt):
    loc = receipt["range_spec"]
    row = conn.execute("""SELECT g.text,s.parser,json_extract(s.provenance_json,'$.parsing.extractor') AS extractor
        FROM source_segments g JOIN sources s USING(source_id)
        WHERE s.namespace=? AND s.blob_artifact_ref=? AND s.blob_sha256=?
        AND g.source_id=? AND g.segment_id=? AND g.text_sha256=?""",
        (receipt["scope_id"], receipt["artifact_ref"], receipt["sha256"], loc["source_id"], loc["id"], loc["text_sha256"])).fetchone()
    if row is not None and _source_view(row["parser"], row["extractor"]) == receipt["parser_version"]:
        text = row[0]
        return text[slice(*loc["characters"])] if "characters" in loc else text


def _receipt_text(conn, receipt):
    loc = receipt["range_spec"]
    if receipt["delivery_kind"] != "RAW_SPAN":
        return receipt.get("text")
    if loc["unit"] == "segment":
        return _segment(conn, receipt)
    if loc["unit"] == "bytes":
        assets = ArtifactService(conn)
        meta = assets.describe(receipt["artifact_ref"])
        if meta["sha256"] == receipt["sha256"]:
            length = loc["end"] - loc["start"]
            page = assets.get(receipt["artifact_ref"], offset=loc["start"], limit=length, max_bytes=length)
            text = page["content"]
            if not isinstance(text, str):
                return
            if "text_sha256" in loc:
                if _digest(text) == loc["text_sha256"]:
                    return text[slice(*loc["characters"])] if "characters" in loc else text
                return None
            # Pre-delivery archives stored the returned page in the exact native callback.
            old = conn.execute("""SELECT json_extract(result_json,'$.content') FROM p0_root_calls
                WHERE thread_id=? AND turn_id=? AND call_id=?""", (receipt["recipient_id"], receipt["turn_id"],
                                                                  receipt["call_id"])).fetchone()
            if old and old[0] == text:
                return text


def _archived_reads(conn, run, cursor, recipient, ref):
    """Replay ordered, signed pre-close callbacks in archives without delivery events.

    Callback row order proves receipt *by* a committed decision. Never assign these old
    rows an earlier cursor, or attribute a child read to the parent task's holder.
    """
    boundary = conn.execute("""SELECT e.event_id,t.goal_version,c.rowid FROM v6_decisions d
        JOIN events e ON e.event_id=json_extract(d.receipt_json,'$.event_id') AND e.subject_id=d.decision_ref
        JOIN v6_decision_tasks t ON t.task_id=d.task_id JOIN p0_roots p ON p.task_id=t.task_id
        JOIN p0_root_calls c ON c.thread_id=d.thread_id AND c.call_id=d.call_id AND c.turn_id=d.turn_id
        AND c.thread_id=p.thread_id AND json_extract(c.result_json,'$.decision_ref')=d.decision_ref
        WHERE d.run_id=? AND e.kind='v6.decision.committed' AND e.event_id<=?
        ORDER BY e.event_id DESC,c.rowid LIMIT 1""", (run,cursor)).fetchone()
    if not boundary:
        return
    seq, version, decision_call = boundary
    # Select reading calls from their small requests before accessing the corresponding sealed result.
    for row in conn.execute("""SELECT t.scope,t.task_id,c.thread_id,c.call_id,c.turn_id,
        json_extract(n.request_json,'$.tool') AS tool,a.sha256,
        json_extract(c.result_json,'$.source_sha256') AS source_sha,
        json_extract(c.result_json,'$.parser') AS parser,json_extract(c.result_json,'$.parsing.extractor') AS extractor,
        json_extract(c.result_json,'$.receipt_id') AS receipt_id,json_extract(c.result_json,'$.principal') AS principal,
        json_extract(c.result_json,'$.source_id') AS source_id,json_extract(c.result_json,'$.segment_id') AS segment_id,
        json_extract(c.result_json,'$.text_sha256') AS text_sha,json_extract(c.result_json,'$.metadata.artifact_ref') AS page_ref,
        json_extract(c.result_json,'$.sha256') AS page_sha,json_type(c.result_json,'$.content') AS page_kind,
        json_extract(c.result_json,'$.metadata.offset') AS start,json_extract(c.result_json,'$.metadata.returned_bytes') AS length
        FROM artifacts a JOIN v6_decision_tasks t ON t.run_id=a.run_id AND t.goal_version=?
        JOIN p0_roots p ON p.task_id=t.task_id
        CROSS JOIN p0_v6_native_calls n ON n.thread_id=p.thread_id
        CROSS JOIN p0_root_calls c ON c.thread_id=n.thread_id AND c.call_id=n.call_id AND c.turn_id=n.turn_id AND c.rowid<?
        WHERE a.run_id=? AND a.artifact_ref=? AND json_extract(n.request_json,'$.tool') IN ('gx_read_source','gx_read_artifact')
        AND (c.thread_id=? OR t.scope=? OR ?=CASE WHEN t.scope='run'
        THEN 'LEAD' ELSE 'ASSISTANT' END) AND ((json_extract(n.request_json,'$.tool')='gx_read_source'
        AND json_extract(c.result_json,'$.source_ref')=a.artifact_ref) OR
        (json_extract(n.request_json,'$.tool')='gx_read_artifact' AND json_extract(n.request_json,'$.arguments.ref')=a.artifact_ref))
        AND NOT EXISTS (SELECT 1 FROM events p WHERE p.run_id=a.run_id AND p.actor=c.thread_id AND p.kind=?
              AND json_extract(p.payload_json,'$.turn_id')=c.turn_id AND json_extract(p.payload_json,'$.call_id')=c.call_id)
        ORDER BY c.rowid""", (version, decision_call, run,ref,recipient,recipient,recipient,PRODUCED)):
        kind, parser, loc = "DOCUMENT", BYTE_VIEW, {"unit":"document"}
        if row["tool"] == "gx_read_source":
            if row["source_sha"] != row["sha256"]:
                continue
            parser = _source_view(row["parser"], row["extractor"])
            if row["receipt_id"]:
                if row["principal"] != row["thread_id"]:
                    continue
                kind, loc = "RAW_SPAN", dict(unit="segment", source_id=row["source_id"], id=row["segment_id"],
                                             receipt_id=row["receipt_id"], text_sha256=row["text_sha"])
        elif row["page_sha"] == row["sha256"] and row["page_ref"] == ref and row["page_kind"] == "text":
            if type(row["start"]) is int and type(row["length"]) is int:
                kind, loc = "RAW_SPAN", dict(unit="bytes", start=row["start"], end=row["start"]+row["length"])
        seat = "LEAD" if row["scope"] == "run" else "ASSISTANT"
        yield dict(scope_id=run, decision_scope=row["scope"], goal_version=version, task_id=row["task_id"],
                   reader_id=row["thread_id"],reader_seat=seat,recipient_id=row["thread_id"],recipient_seat=seat,
                   call_id=row["call_id"], turn_id=row["turn_id"], event_seq=seq, sequence_basis="received_by_decision",
                   artifact_ref=ref, sha256=row["sha256"], delivery_kind=kind, parser_version=parser, range_spec=loc)


def receipt_metadata(conn, scope_id, as_of_seq, recipient_seat, artifact_ref, *, kinds=(), pool_id=None):
    """Instance-level receipt locators and coverage at the cursor. Never load original bytes."""
    facts = []
    for seq, payload in conn.execute("""SELECT event_id,json_remove(payload_json,'$.text') FROM events e
            WHERE subject_kind=? AND subject_id=? AND run_id=? AND kind=? AND event_id<=?
            AND (?=json_extract(payload_json,'$.recipient_seat') OR actor=? OR
                (json_extract(payload_json,'$.decision_scope')=? AND EXISTS (SELECT 1 FROM p0_roots p
                    WHERE p.run_id=e.run_id AND p.task_id=json_extract(e.payload_json,'$.task_id')
                    AND p.thread_id=e.actor))) ORDER BY event_id""",
            (SUBJECT, artifact_ref, scope_id, EVENT, as_of_seq, recipient_seat, recipient_seat, recipient_seat)):
        fact = json.loads(payload)
        fact["event_seq"] = seq
        facts.append(fact)
    # New registered instances have event-native history. Legacy signed callbacks are read-only.
    if conn.execute("""SELECT 1 FROM events WHERE subject_kind='artifact' AND subject_id=?
            AND run_id=? AND kind='artifact.published' AND event_id<=?
            AND json_type(payload_json,'$.evidence_origin') IS NULL""", (artifact_ref,scope_id,as_of_seq)).fetchone():
        known = {(fact["recipient_id"], fact["turn_id"], fact["call_id"]) for fact in facts}
        facts.extend(fact for fact in _archived_reads(conn, scope_id, as_of_seq, recipient_seat, artifact_ref)
                     if (fact["recipient_id"], fact["turn_id"], fact["call_id"]) not in known)
        facts.sort(key=lambda fact: fact["event_seq"])
    for fact in facts:
        if not fact.get("pool_id"):
            fact["pool_id"] = receipt_pool(conn, scope_id, fact["recipient_id"])
    return [fact for fact in facts if (not kinds or fact["delivery_kind"] in kinds)
            and (pool_id is None or fact["pool_id"] == pool_id)]


def process_reference_receipts(conn, run, goal_version, cited_refs):
    """Current Lead's receipt of an original or endpoint, for existing process citations."""
    from . import v623_exposure
    from .v62_sources import head_seq
    cursor = head_seq(conn)
    refs = list(dict.fromkeys(cited_refs))
    received = {ref for ref in refs if any(
        f["goal_version"] == goal_version and (f.get("range_spec") or {}).get("unit") != "json_index"
        for f in receipt_metadata(conn, run, cursor, "LEAD", ref))}
    # Purpose is document-level process attribution. An endpoint or a historical
    # untimed callback can support it without inventing a RAW_SPAN receipt.
    pending = json.dumps([ref for ref in refs if ref not in received])
    if len(received) == len(refs):
        return received
    rows = conn.execute("""SELECT DISTINCT json_extract(ep.value,'$.source_ref')
        FROM events e JOIN v6_decision_tasks t ON t.run_id=e.run_id
          AND t.task_id=json_extract(e.payload_json,'$.task_id'), json_each(e.payload_json,'$.endpoints') ep
        WHERE e.run_id=? AND e.kind=? AND e.event_id<=? AND t.scope='run' AND t.goal_version=?
          AND json_extract(ep.value,'$.source_ref') IN (SELECT value FROM json_each(?))
          AND EXISTS (SELECT 1 FROM p0_root_deliveries d WHERE d.run_id=e.run_id AND d.thread_id=e.actor
              AND d.turn_id=json_extract(e.payload_json,'$.turn_id') AND d.method='turn/start' AND d.state='acknowledged')
        UNION SELECT DISTINCT p.subject_id FROM events p JOIN p0_roots r ON r.run_id=p.run_id
        JOIN v6_decision_tasks t ON t.run_id=r.run_id AND t.task_id=r.task_id
        JOIN p0_v6_native_calls n ON n.thread_id=r.thread_id JOIN p0_root_calls c
          ON c.thread_id=n.thread_id AND c.turn_id=n.turn_id AND c.call_id=n.call_id
        WHERE p.run_id=? AND p.kind='artifact.published' AND p.subject_kind='artifact' AND p.event_id<=?
          AND p.subject_id IN (SELECT value FROM json_each(?)) AND json_type(p.payload_json,'$.evidence_origin') IS NULL
          AND t.scope='run' AND t.goal_version=? AND json_extract(n.request_json,'$.tool')='gx_read_artifact'
          AND json_extract(n.request_json,'$.arguments.ref')=p.subject_id AND json_type(c.result_json)='object'
          AND coalesce(json_extract(c.result_json,'$.schema'),'')<>'gx.artifact.json_index/1'
          AND coalesce(json_extract(c.result_json,'$.error'),0)=0
          AND coalesce(json_extract(c.result_json,'$.decision_refusal'),0)=0
          AND NOT EXISTS (SELECT 1 FROM events u WHERE u.run_id=p.run_id AND u.actor=c.thread_id AND u.kind=?
              AND json_extract(u.payload_json,'$.turn_id')=c.turn_id AND json_extract(u.payload_json,'$.call_id')=c.call_id)""",
        (run, v623_exposure.EVENT, cursor, goal_version, pending, run, cursor, pending, goal_version, PRODUCED))
    received.update(row[0] for row in rows)
    return received


def recipient_receipts(conn, scope_id, as_of_seq, recipient_seat, artifact_ref, *, metadata=None):
    """Resolve the text for presentation after checking the indexed instance-level facts."""
    facts = metadata if metadata is not None else receipt_metadata(conn, scope_id, as_of_seq, recipient_seat, artifact_ref)
    result = []
    for fact in facts:
        try:
            if fact["delivery_kind"] == "SUMMARY":
                row = conn.execute("SELECT json_extract(payload_json,'$.text') FROM events WHERE event_id=?",
                                   (fact["event_seq"],)).fetchone()
                content = row[0] if row else None
            else:
                content = _receipt_text(conn, fact)
        except (GxError, OSError):
            # A cold archive may have the delivery journal without its original blob.
            content = None
        if fact["delivery_kind"] == "RAW_SPAN" and content is None:
            continue
        if content is not None:
            fact["text"] = content
        result.append(fact)
    return result


def _covers(ranges, start, stop):
    position = start
    for left, right in sorted(ranges):
        if left > position:
            break
        position = max(position, right)
        if position >= stop:
            return True
    return False


def original_inspected(conn, scope, cursor, recipient, ref, segment=None, *, metadata=None):
    """Check actual coverage using indexed metadata. A summary is never an original read."""
    facts = metadata if metadata is not None else receipt_metadata(conn, scope, cursor, recipient, ref)
    return _covers_original(conn, scope, ref, segment, [f for f in facts if f["reader_id"] == f["recipient_id"]])


def _covers_original(conn, scope, ref, segment, facts):
    """Qualification of an actually delivered passage, including exact quotations forwarded to the recipient."""
    if not facts:
        return False
    if any(f["range_spec"]["unit"] == "json" for f in facts):
        return True
    byte_ranges = []
    segment_ranges = {}
    for fact in facts:
        loc = fact["range_spec"]
        if loc["unit"] == "bytes" and "characters" not in loc:
            byte_ranges.append((loc["start"], loc["end"]))
        elif loc["unit"] == "segment":
            segment_ranges.setdefault((loc["source_id"], loc["id"], loc["text_sha256"]), []).append(loc)
    size = conn.execute("SELECT bytes FROM artifacts WHERE run_id=? AND artifact_ref=?", (scope, ref)).fetchone()
    if size and _covers(byte_ranges, 0, size[0]):
        return True
    rows = conn.execute("""SELECT s.source_id,g.segment_id,g.text_sha256,g.char_count,
        json_extract(s.provenance_json,'$.parsing.segment_bytes."' || g.segment_id || '"') AS original_bytes
        FROM sources s JOIN source_segments g USING(source_id)
        WHERE s.namespace=? AND s.blob_artifact_ref=? AND (g.segment_id=?
        OR (? IS NULL AND (s.text_coverage!='FULL_TEXT' OR g.kind='body')))""", (scope, ref, segment, segment))
    for sid, seg, digest, chars, bounds in rows:
        locators = segment_ranges.get((sid, seg, digest), ())
        if _covers([loc.get("characters", (0, chars)) for loc in locators], 0, chars):
            return True
        if bounds and _covers(byte_ranges, *json.loads(bounds)):
            return True
    return False


def material_review(conn, scope, cursor, recipient, ref, segment):
    facts = receipt_metadata(conn, scope, cursor, recipient, ref)
    if _covers_original(conn, scope, ref, segment, facts):
        return "inspected"
    if segment is None and any(f["delivery_kind"] == "SUMMARY" and f["parser_version"] == MESSAGE_VIEW for f in facts):
        return "delegated_summary_received"


def _prose(meta):
    from . import v62_sources
    fmt = {v: k for k, v in v62_sources.MEDIA.items()}.get(parsed_content_type(meta["media_type"]).get_content_type())
    return fmt or v62_sources.FORMATS.get(Path(meta["rel_path"]).suffix.lower())


def _passage(fact, locator, text, spec, *, complete):
    return dict(source_ref=fact["artifact_ref"], source_sha256=fact["sha256"], quote=text, locator=locator,
                parser_version=fact["parser_version"], range_spec=spec, reader_seat=fact["reader_seat"],
                recipient_seat=fact["recipient_seat"], event_seq=fact["event_seq"], complete_paragraph=complete,
                reader_id=fact["reader_id"], recipient_id=fact["recipient_id"])


def _original_bytes(raw, encoding, boundaries):
    """Invert a small set of decoded character boundaries on the original byte stream."""
    decoder = codecs.getincrementaldecoder(encoding)()
    start = previous = 0
    offsets = {0: 0}
    for boundary in sorted(set(boundaries) - {0}):
        distance = boundary - previous
        state = decoder.getstate()

        def advance(length):
            decoder.setstate(state)
            return len(decoder.decode(raw[start:start+length], final=start+length == len(raw)))

        low, high = 0, min(len(raw)-start, distance)
        while high < len(raw)-start and advance(high) < distance:
            high = min(len(raw)-start, 2*high)
        while low < high:
            mid = (low+high)//2
            if advance(mid) < distance:
                low = mid+1
            else:
                high = mid
        if advance(low) == distance:
            start += low
            previous = boundary
            offsets[boundary] = start
        else:
            decoder.setstate(state)
    return offsets


def _text_original(conn, ref, sha):
    from . import v62_sources
    assets = ArtifactService(conn)
    meta = assets.describe(ref)
    fmt = _prose(meta)
    if fmt not in ("text", "markdown"):
        return None
    try:
        raw = assets.read_bytes(ref, expected_sha256=sha)
        encoding = artifact_text_encoding(meta["media_type"])
        document = raw.decode(encoding)
        _, blocks = v62_sources._blocks(document.encode("utf-8"), fmt)
    except (GxError, OSError, LookupError, UnicodeError, ValueError):
        return None
    paragraphs = {}
    offset = 0
    for ordinal, (_, _, text) in enumerate(blocks, 1):
        start = document.index(text, offset)
        offset = start + len(text)
        paragraphs[f"p{ordinal}"] = start, offset
    return raw, encoding, document, paragraphs


def _byte_passages(rows, original):
    if original is None:
        return []
    raw, encoding, document, paragraphs = original
    positions = {n for r in rows for n in (r["range_spec"]["start"], r["range_spec"]["end"])}
    # Use the stream's own byte order and shift state, including a possible BOM.
    decoder = codecs.getincrementaldecoder(encoding)()
    chars = {}
    prev = char = 0
    for pos in sorted(positions):
        char += len(decoder.decode(raw[prev:pos], final=pos == len(raw)))
        chars[pos] = (char, bool(decoder.getstate()[0]))
        prev = pos
    intervals = []
    for row in rows:
        start, end = row["range_spec"]["start"], row["range_spec"]["end"]
        if chars[start][1]:
            continue
        if "characters" in row["range_spec"]:
            a, b = (chars[start][0] + i for i in row["range_spec"]["characters"])
            offsets = _original_bytes(raw, encoding, (a, b))
            if a not in offsets or b not in offsets:
                continue
            start, end = offsets[a], offsets[b]
            chars[start], chars[end] = (a, False), (b, False)
        if document[chars[start][0]:chars[end][0]] != row["text"]:
            continue
        intervals.append((start, end, row))
    ranges = []
    for start, end, row in sorted(intervals, key=lambda item: item[:2]):
        if ranges and start <= ranges[-1][1]:
            left, right, earlier = ranges[-1]
            ranges[-1] = (left, max(right, end), max((earlier, row), key=lambda r: r["event_seq"]))
        else:
            ranges.append((start, end, row))
    output = []
    for para, (begin, offset) in paragraphs.items():
        for left, right, row in ranges:
            first, last = max(begin, chars[left][0]), min(offset, chars[right][0])
            if first >= last:
                continue
            label = f"{para} · read bytes [{left},{right})"
            spec = dict(unit="bytes", start=left, end=right, paragraph=para)
            output.append((_passage(row, label, document[first:last], spec, complete=(first,last) == (begin,offset)),
                           first, last))
    byte_at = _original_bytes(raw, encoding, [pos for _, a, b in output for pos in (a,b)])
    for item, a, b in output:
        item["range_spec"]["original_bytes"] = [byte_at[a], byte_at[b]]
    return [item for item, _, _ in output]


def source_passages(conn, receipts):
    """Project actual original spans separately from summaries, without interpreting Lead prose."""
    segments, pages, originals = {}, {}, {}
    for fact in receipts:
        if fact["delivery_kind"] != "RAW_SPAN" or not fact.get("text"):
            continue
        loc = fact["range_spec"]
        key = (fact["scope_id"], fact["artifact_ref"], fact["sha256"], fact["goal_version"],
               fact["recipient_id"], fact["reader_id"], fact["parser_version"])
        original_key = key[1:3]
        if original_key not in originals:
            originals[original_key] = _text_original(conn, *original_key)
        if loc["unit"] == "bytes":
            pages.setdefault(key, []).append(fact)
        elif loc["unit"] == "segment":
            segments.setdefault((*key, loc["source_id"], loc["id"].partition(".")[0]), []).append(fact)
    result = []
    for (_, ref, sha, _, _, _, _, sid, para), rows in segments.items():
        lengths = dict(conn.execute("SELECT segment_id,char_count FROM source_segments WHERE source_id=? "
                    "AND (segment_id=? OR segment_id GLOB ?) ORDER BY ordinal", (sid, para, para + ".*")))
        required = list(lengths)
        by_segment = {r["range_spec"]["id"]: r for r in rows if "characters" not in r["range_spec"]}
        items = []
        if required and all(seg in by_segment for seg in required):
            row = max((by_segment[s] for s in required), key=lambda r: r["event_seq"])
            items.append((_passage(row, para, "".join(by_segment[s]["text"] for s in required),
                dict(unit="segment", source_id=sid, segments=required), complete=True), 0))
        else:
            for row in rows:
                spec = dict(row["range_spec"])
                start = sum(lengths[s] for s in required[:required.index(spec["id"])])
                start += spec.get("characters", [0])[0]
                items.append((_passage(row, spec["id"], row["text"], spec, complete=False), start))
        original = originals[ref, sha]
        if original is not None and para in original[3]:
            raw, encoding, document, paragraphs = original
            located = [(i, paragraphs[para][0] + start, paragraphs[para][0] + start + len(i["quote"]))
                       for i, start in items]
            byte_at = _original_bytes(raw, encoding, [pos for _, a, b in located for pos in (a, b)])
            for item, a, b in located:
                if a in byte_at and b in byte_at and document[a:b] == item["quote"]:
                    item["range_spec"]["original_bytes"] = [byte_at[a], byte_at[b]]
        result.extend(item for item, _ in items)
    for (_, ref, sha, _, _, _, _), rows in pages.items():
        result.extend(_byte_passages(rows, originals[ref, sha]))
    # Two reader tools can establish the exact same passage. Keep the originals'
    # receipts in the journal and present one excerpt per recipient, reader and range.
    unique = {}
    for item in result:
        spec = item["range_spec"]
        place = tuple(spec.get("original_bytes", ())) or (item["parser_version"], item["locator"],
                                                           tuple(spec.get("characters", ())))
        unique.setdefault((item["source_ref"], item["reader_id"], item["recipient_id"], place), item)
    return list(unique.values())


def _block_label(line):
    """Return a block's leading source label and the content following it on this line."""
    line = line.lstrip()
    marker, space, body = line.partition(" ")
    if space and (marker in ("-", "*", "+") or marker[:-1].isdecimal() and marker[-1:] in (".", ")")):
        line = body.lstrip()
    parts = re.split("[:：]", line, maxsplit=1)
    label = parts[0].rstrip()
    for wrapper in ("**", "__", "`", "_", "*"):
        if label.startswith(wrapper) and label.endswith(wrapper):
            label = label[len(wrapper):-len(wrapper)]
            break
    if ARTIFACT_REF.fullmatch(label):
        return label, parts[1].strip() if len(parts) == 2 else ""
    return None, line


def _message_blocks(text):
    """Unwrap Markdown quote containers before identifying the single owner of a block."""
    lines, label, depth, has_content = [], None, 0, False
    for line in [*text.splitlines(), ""]:
        body, level = line, 0
        while body.lstrip(" ").startswith(">"):
            body = body.lstrip(" ")[1:].removeprefix(" ")
            level += 1
        next_label, content = _block_label(body)
        if lines and (not body.strip() or next_label or depth != level):
            block = "\n".join(lines)
            if has_content:
                yield block, {label} if label else set()
            lines, label, has_content = [], None, False
        if body.strip():
            lines.append(body)
            label = next_label or label
            has_content = has_content or bool(content.strip())
        depth = level


def _page_text(conn, fact):
    # Native child tool results have no p0_root_calls journal; the event keeps that page.
    row = conn.execute("""SELECT COALESCE(json_extract(e.payload_json,'$.text'),
            json_extract(c.result_json,'$.content')) FROM events e LEFT JOIN p0_root_calls c
            ON c.thread_id=? AND c.turn_id=? AND c.call_id=? WHERE e.event_id=?""",
            (fact["reader_id"], fact["turn_id"], fact["call_id"], fact["event_seq"])).fetchone()
    return row[0] if row and isinstance(row[0], str) and _digest(row[0]) == fact["range_spec"].get("text_sha256") else None


def _read_quotations(conn, meta, reads):
    """Locate the sender's paragraphs in the received tool result, without reading the blob again."""
    from . import v62_sources
    for fact in reads:
        loc = fact["range_spec"]
        if fact["delivery_kind"] != "RAW_SPAN" or fact["reader_id"] != fact["recipient_id"]:
            continue
        if loc["unit"] == "segment":
            text = _segment(conn, fact)
            if text:
                yield text, loc, fact
        elif loc["unit"] == "bytes" and _prose(meta) in ("text", "markdown"):
            text = _page_text(conn, fact)
            if not text:
                continue
            _, blocks = v62_sources._blocks(text.encode("utf-8"), _prose(meta))
            encoding = artifact_text_encoding(meta["media_type"], meta["rel_path"])
            # A verified whole page allows exact original byte ranges even for BOM/stateful encodings.
            try:
                encoded = text.encode(encoding) if loc["start"] == 0 else None
            except (LookupError, UnicodeError, TypeError):
                encoded = None
            entire = encoded is not None and hashlib.sha256(encoded).hexdigest() == fact["sha256"]
            positions, pos = [], 0
            for _, _, literal in blocks:
                pos = text.index(literal, pos)
                positions.append((pos, pos + len(literal), literal))
                pos += len(literal)
            byte_at = _original_bytes(encoded, encoding, [p for a,b,_ in positions for p in (a,b)]) if entire else {}
            for a, b, literal in positions:
                if a in byte_at and b in byte_at:
                    spec = dict(unit="bytes", start=byte_at[a], end=byte_at[b], text_sha256=_digest(literal))
                elif (a, b) == (0, len(text)):
                    spec = loc
                else:
                    spec = {**loc, "characters": [a, b]}
                yield literal, spec, fact


def _record_block(conn, root, turn, message_id, reader, text, refs, *, module_report, as_of_seq,
                  source_quotations, stage, allow_summary, module_scope=None):
    """Use the cited block or sealed finding as the common basis for both kinds of receipt."""
    run, recipient = root["run_id"], root["thread_id"]
    from .v62_sources import head_seq
    cursor = head_seq(conn) if as_of_seq is None else as_of_seq
    task = conn.execute("SELECT visible_refs_json FROM v6_decision_tasks WHERE run_id=? AND task_id=?",
                        (run, root["task_id"])).fetchone()
    if not task:
        return
    visible, cited = set(json.loads(task[0])), set(refs)
    # Uncited ordinary answers may still transmit a uniquely attributable complete read passage.
    candidates = cited or {row[0] for row in conn.execute("""SELECT DISTINCT subject_id FROM events
        WHERE run_id=? AND kind=? AND actor=? AND event_id<=?""", (run, EVENT, reader, cursor))}
    matches, summaries, inspected, source_readers = {}, {}, {}, {}
    for ref in sorted(candidates):
        if not module_report and ref not in visible:
            continue
        meta = conn.execute("SELECT sha256,media_type,rel_path FROM artifacts WHERE run_id=? AND artifact_ref=?",
                            (run,ref)).fetchone()
        if not meta:
            continue
        # A published module may have inspected the source in another pool or an earlier
        # module turn. Resolve the reader in the author's scope, at publication.
        reads = [r for r in receipt_metadata(conn, run, cursor, module_scope or reader, ref,
                                             pool_id=None if module_scope else root.get("pool_id"))
                 if r["reader_id"] == r["recipient_id"] and
                 (r["delivery_kind"] == "RAW_SPAN" or r["range_spec"]["unit"] == "json")]
        if module_scope and reads:
            by_reader = {}
            for row in reads:
                if row["decision_scope"] == module_scope:
                    by_reader.setdefault(row["reader_id"], []).append(row)
            readers = [who for who, facts in by_reader.items()
                       if original_inspected(conn, run, cursor, who, ref, metadata=facts)]
            if readers:
                source_readers[ref] = reader if reader in readers else readers[0]
        if reads:
            inspected[ref] = meta["sha256"]
        if ref in cited and (ref == module_report or (ref in source_readers if module_scope else reads)):
            summaries[ref] = meta["sha256"]
        if not module_report or source_quotations:
            matches.setdefault(ref, []).extend(_read_quotations(conn, meta, reads))
    if not module_report and not cited:
        # Without a label, use uniquely attributable words or the sole inspected original.
        owners = {ref for ref, quotes in matches.items() if any(words in text for words, _, _ in quotes)}
        if not owners:
            owners = set(ARTIFACT_REF.findall(text)) or inspected.keys()
        if len(owners) != 1:
            return
        owner, = owners
        if owner not in inspected:
            return
        summaries[owner] = inspected[owner]
        matches = {owner: matches[owner]}
    for literal, spec, fact in source_quotations:
        matches.setdefault(fact["artifact_ref"], []).append((literal, spec, fact))
    options_by_literal = {}
    for ref, quotes in matches.items():
        for literal, spec, fact in quotes:
            if literal in text:
                key = (ref, fact["parser_version"], ids.canonical_json({k:v for k,v in spec.items() if k != "receipt_id"}))
                options_by_literal.setdefault(literal, {}).setdefault(key, (fact, spec))
    for literal, options in options_by_literal.items():
        pinned = [(fact, spec) for words, spec, fact in source_quotations if words == literal]
        if module_report and not pinned:
            continue
        refs = {key[0] for key in options}
        if len(refs) > 1:
            # Native labels already selected the candidates. A signed finding can
            # additionally pinpoint a passage shared by distinct source instances.
            refs = {fact["artifact_ref"] for fact,_ in pinned if fact.get("evidence_ref")}
        for ref in refs:
            by_view = {}
            for (source, parser, _), (fact, spec) in options.items():
                if source == ref:
                    by_view.setdefault(parser, []).append((fact, spec))
            if any(len(positions) > 1 for positions in by_view.values()):
                # Only a source locator bound to this specific finding resolves a repeated passage.
                proven = [(fact,spec) for fact,spec in pinned if fact["artifact_ref"] == ref and fact.get("evidence_ref")]
                if len(proven) != 1:
                    continue
            else:
                proven = [positions[0] for positions in by_view.values()]
            for fact, spec in proven:
                if not module_report:
                    summaries[ref] = fact["sha256"]
                _record(conn, run, ref, fact["sha256"], fact["reader_id"], recipient, root["task_id"], turn, message_id,
                        "RAW_SPAN", fact["parser_version"], spec, via=spec.get("receipt_id") or fact["event_seq"], stage=stage,
                        native_receipt=root.get("native_receipt"), pool_id=root.get("pool_id"), root_thread_id=recipient)
    if not allow_summary:
        return
    for ref, sha in summaries.items():
        # ACK, replay and a later full read deliver the same signed finding's source
        # attribution to this recipient. Preserve the first observed arrival.
        identity = module_report if module_scope and ref != module_report else None
        locator = {"unit": "document"}
        if module_report and (dependencies := sorted(cited - {module_report})):
            locator.update(report_ref=module_report, finding_refs=dependencies)
        _record(conn, run, ref, sha, source_readers.get(ref, reader), recipient, root["task_id"], turn, message_id, "SUMMARY",
                MESSAGE_VIEW, locator, text=text, via=module_report, stage=stage,
                native_receipt=root.get("native_receipt"), pool_id=root.get("pool_id"), root_thread_id=recipient,
                delivery_identity=identity)


def record_message(conn, root, turn, message_id, reader, text, refs=(), *, module_report=None, as_of_seq=None,
                   source_quotations=(), stage="PARENT_RECEIVED", allow_summary=True, module_scope=None):
    """Native prose and the typed fields of a signed report use the same evidence ledger."""
    if not text or not reader or not root["task_id"]:
        return
    blocks = ((text, refs),) if module_report else _message_blocks(text)
    for body, sources in blocks:
        _record_block(conn, root, turn, message_id, reader, body, sources, module_report=module_report,
                      as_of_seq=as_of_seq, source_quotations=source_quotations, stage=stage,
                      allow_summary=allow_summary, module_scope=module_scope)


def _report_quotations(conn, run, scope, quotes):
    """The sealed report can pinpoint a verified reading, including one from an earlier module thread."""
    for quote in quotes:
        source = quote.get("source_ref")
        row = conn.execute("""SELECT r.principal,s.parser,s.source_id,g.segment_id,g.text,g.text_sha256,
            json_extract(s.provenance_json,'$.parsing.extractor') AS extractor
            FROM source_reads r JOIN sources s USING(source_id) JOIN source_segments g USING(source_id,segment_id,text_sha256)
            JOIN v6_decision_tasks t ON t.task_id=r.task_id AND t.run_id=s.namespace
            WHERE s.namespace=? AND t.scope=? AND s.blob_artifact_ref=? AND s.blob_sha256=?
            AND r.receipt_id=? AND g.segment_id=?""", (run,scope,source,quote.get("source_sha256"),
                                                    quote.get("receipt_id"),quote.get("segment_id"))).fetchone()
        if not row:
            continue
        bounds = quote.get("source_span")
        if not (isinstance(bounds, list) and len(bounds)==2 and all(type(v) is int for v in bounds)
                and 0 <= bounds[0] < bounds[1] <= len(row["text"])):
            continue
        literal = row["text"][slice(*bounds)]
        if _digest(literal) != quote.get("quote_sha256"):
            continue
        loc = dict(unit="segment", source_id=row["source_id"], id=row["segment_id"], text_sha256=row["text_sha256"],
                   receipt_id=quote["receipt_id"])
        if bounds != [0, len(row["text"])]:
            loc["characters"] = bounds
        yield literal, loc, dict(artifact_ref=source, sha256=quote["source_sha256"], reader_id=row["principal"],
                                  finding_index=quote.get("finding_index"), finding_span=quote.get("finding_span"), evidence_ref=quote.get("evidence_ref"),
                                  parser_version=_source_view(row["parser"], row["extractor"]))


def record_report(conn, root, turn, message_id, report, *, stage):
    """Bind only fields present in the acknowledged packet or returned sealed report."""
    ref = report.get("report_ref")
    owner = conn.execute("""SELECT m.scope,json_extract(r.receipt_json,'$.author.thread_id'),
        json_extract(r.receipt_json,'$.event_id') FROM v62_module_reports r
        JOIN v62_modules m USING(module_instance_id)
        WHERE r.run_id=? AND r.report_ref=?""", (root["run_id"], ref)).fetchone()
    if not owner:
        return
    # Multiple successive module threads may author a report. The specific quotation's receipt
    # identifies its reader. A summary is attributed to the delivered module report.
    short = report.get("short_answer") or {}
    findings = [*report.get("counterevidence", ()), *(report.get("qualitative_notes") or {}).get("findings", ())]
    preview = (report.get("researcher_message") or {}).get("finding") or {}
    messages = [(short.get("answer"), short.get("source_refs", ())),
                (preview.get("text"), preview.get("source_refs", ())),
                (report.get("finding_excerpt"), report.get("finding_source_refs", ())), (report.get("summary"), ())]
    messages.extend((f.get("text"), f.get("source_refs", ())) for f in findings)
    quotations = list(_report_quotations(conn, root["run_id"], owner[0], report.get("source_quotations", ())))
    fields = [(None, text, refs) for text, refs in messages]
    fields.extend((i, f.get("text"), f.get("source_refs", ())) for i,f in enumerate(report.get("findings", ())))
    for index, text, refs in fields:
        if not isinstance(text, str):
            continue
        # A report-wide proof cache can survive compaction even when its own finding did not.
        # Only the cited, indexed span of this transmitted finding inherits that locator.
        bound = []
        for words, spec, fact in quotations:
            span = fact["finding_span"]
            if (index is not None and fact["finding_index"] == index and fact["artifact_ref"] in refs and
                    (not fact["evidence_ref"] or fact["evidence_ref"] in refs) and
                    isinstance(span, list) and len(span) == 2 and all(type(v) is int for v in span) and
                    0 <= span[0] < span[1] <= len(text) and text[slice(*span)] == words):
                bound.append((words, spec, fact))
        citations = refs if owner[1] else ()
        record_message(conn, root, turn, message_id, owner[1] or owner[0], text, [ref, *citations],
                       module_report=ref, module_scope=owner[0], as_of_seq=owner[2], source_quotations=bound, stage=stage)


NATIVE_RECEIVED = "gx.native_message.received"
NATIVE_ATTRIBUTED = "gx.native_message.attributed"
CHILD_TURN = "gx.native.turn.observed"
CHILD_OUTPUT = "gx.native.output.observed"


def _native_event(conn, run, subject, key, kind):
    return conn.execute("""SELECT event_id,payload_json FROM events
        WHERE subject_kind=? AND subject_id=? AND run_id=? AND kind=? ORDER BY event_id LIMIT 1""",
        (subject, key, run, kind)).fetchone()


def _native_child(conn, receipt, *, require_verified=True):
    """Use the commission active at receipt. An outstanding named spawn may bind later."""
    from .v62_modules import NATIVE_COMMISSION
    parent, author, run = receipt["parent_thread_id"], receipt["author"], receipt["run_id"]
    cursor, pool = receipt["receipt_cursor"], receipt["pool_id"]
    if cursor is None or pool == "UNKNOWN":
        return
    legacy_pool = receipt_pool(conn, run, parent)
    named = author.startswith("/")
    name = author.rsplit("/", 1)[-1]
    field = "task_name" if named else "child"
    events = conn.execute(f"""SELECT event_id,payload_json FROM events WHERE run_id=? AND actor=? AND kind=?
        AND COALESCE(json_extract(payload_json,'$.pool_id'),?)=?
        AND json_extract(payload_json,'$.{field}')=? AND event_id<=?
        AND (json_extract(payload_json,'$.work_kind') IS NOT NULL OR json_extract(payload_json,'$.activity_call_id') IS NOT NULL
             OR json_extract(payload_json,'$.spawn_call_id') IS NOT NULL)
        ORDER BY event_id DESC LIMIT 1""", (run, parent, NATIVE_COMMISSION, legacy_pool, pool, name if named else author, cursor))
    record = next(iter(events), None)
    binding = json.loads(record[1]) if record else {}
    if named and not binding.get("child"):
        # Only a recorded assignment can be completed by a later binding.
        call = binding.get("work_call_id") or binding.get("spawn_call_id")
        if not call:
            return
        later = conn.execute("""SELECT payload_json FROM events WHERE run_id=? AND actor=? AND kind=? AND event_id>?
            AND COALESCE(json_extract(payload_json,'$.pool_id'),?)=? AND json_extract(payload_json,'$.task_name')=?
            AND json_extract(payload_json,'$.turn')=? AND json_extract(payload_json,'$.child') IS NOT NULL
            AND COALESCE(json_extract(payload_json,'$.work_call_id'),json_extract(payload_json,'$.activity_call_id'))=?
            ORDER BY event_id LIMIT 1""",
            (run, parent, NATIVE_COMMISSION, cursor, legacy_pool, pool, name, binding.get("turn"), call)).fetchone()
        binding = json.loads(later[0]) if later else binding
    child = binding.get("child") if named else author
    meter = conn.execute("""SELECT m.owner_turn FROM p0_native_child_meters m JOIN p0_roots r
        ON r.run_id=m.run_id AND r.thread_id=m.root_id
        WHERE m.run_id=? AND m.child_id=? AND m.parent_id=? AND (m.metadata_verified OR ?=0)
        AND COALESCE(r.pool_id,?)=?""", (run, child, parent, int(require_verified), legacy_pool, pool)).fetchone()
    if not meter:
        return
    return child, (binding.get("work_call_id") or binding.get("activity_call_id") or binding.get("spawn_call_id")), (
        binding.get("turn") or receipt.get("owner_turn") or meter[0])


def _child_turn_at(conn, receipt, child, assignment, owner_turn):
    run, pool, cursor = receipt["run_id"], receipt["pool_id"], receipt["receipt_cursor"]
    # The child and its successive work live in their own turn timeline. A parent may wait many times.
    row = conn.execute("""SELECT json_extract(payload_json,'$.child_turn_id') FROM events
        WHERE run_id=? AND subject_kind='native_child' AND subject_id=? AND kind IN (?,?)
          AND json_extract(payload_json,'$.pool_id')=? AND event_id<=?
          AND (? IS NULL OR json_extract(payload_json,'$.assignment')=?)
        ORDER BY event_id DESC LIMIT 1""", (run, child, CHILD_TURN, CHILD_OUTPUT, pool, cursor, assignment, assignment)).fetchone()
    if row:
        return row[0]
    # Pre-adapter native turns retain their owner in the metering ledger. Only a unique
    # work turn is a reliable fallback; a later, unrelated turn must not win by row order.
    turns = list(conn.execute("""SELECT turn_id FROM p0_native_child_usage
        WHERE child_id=? AND owner_turn=? LIMIT 2""", (child, owner_turn)))
    return turns[0][0] if len(turns)==1 else None


def _child_final(conn, run, pool, child, turn):
    from .codex_message_adapter import final_message
    terminal = conn.execute("""SELECT 1 FROM events WHERE run_id=? AND subject_kind='native_child' AND subject_id=?
        AND kind=? AND json_extract(payload_json,'$.pool_id')=? AND json_extract(payload_json,'$.child_turn_id')=?
        AND json_extract(payload_json,'$.status')='completed'""", (run,child,CHILD_TURN,pool,turn)).fetchone()
    if not terminal:
        return
    items = [json.loads(row[0]) for row in conn.execute("""SELECT payload_json FROM events
        WHERE run_id=? AND subject_kind='native_child' AND subject_id=? AND kind=?
          AND json_extract(payload_json,'$.pool_id')=? AND json_extract(payload_json,'$.child_turn_id')=?
        ORDER BY event_id""", (run, child, CHILD_OUTPUT, pool, turn))]
    return final_message(items)


def _assignment(conn, run, pool, child, parent):
    from .v62_modules import NATIVE_COMMISSION
    row = conn.execute("""SELECT COALESCE(json_extract(payload_json,'$.work_call_id'),
        json_extract(payload_json,'$.activity_call_id'),json_extract(payload_json,'$.spawn_call_id')) FROM events
        WHERE run_id=? AND kind=? AND actor=? AND COALESCE(json_extract(payload_json,'$.pool_id'),?)=?
        AND json_extract(payload_json,'$.child')=? AND COALESCE(json_extract(payload_json,'$.work_call_id'),
        json_extract(payload_json,'$.activity_call_id'),json_extract(payload_json,'$.spawn_call_id')) IS NOT NULL
        ORDER BY event_id DESC LIMIT 1""", (run, NATIVE_COMMISSION, parent, receipt_pool(conn, run, parent), pool, child)).fetchone()
    return row[0] if row else None


def record_child_item(conn, run, pool, child, turn, item):
    """Keep the public output identity and its content digest for a subsequent completion."""
    if item.get("type") != "agentMessage" or not item.get("id") or not (item.get("text") or "").strip():
        return
    parent = _child_observed(conn, run, pool, child, turn, CHILD_OUTPUT, item["id"],
                             dict(type="agentMessage", phase=item.get("phase"), text_sha256=_digest(item["text"])))
    if parent and _child_final(conn, run, pool, child, turn):
        resolve_native_messages(conn, run, pool, parent)


def _child_observed(conn, run, pool, child, turn, kind, item_id, fields):
    parent = conn.execute("""SELECT m.parent_id FROM p0_native_child_meters m JOIN p0_roots r
        ON r.run_id=m.run_id AND r.thread_id=m.root_id WHERE m.run_id=? AND m.child_id=?
        AND COALESCE(r.pool_id,?)=?""", (run, child, receipt_pool(conn, run, child), pool)).fetchone()
    if not parent or not turn:
        return
    key = ids.sha256_of_obj([pool,child,turn,item_id])
    exists = conn.execute("""SELECT 1 FROM events WHERE run_id=? AND subject_kind='native_child'
        AND subject_id=? AND kind=? AND json_extract(payload_json,'$.entry_id')=?""",(run,child,kind,key)).fetchone()
    if not exists:
        store.append_event(conn, run_id=run, kind=kind, subject_kind="native_child", subject_id=child,
            actor=child, payload=dict(pool_id=pool, child_turn_id=turn, entry_id=key,
                                      assignment=_assignment(conn,run,pool,child,parent[0]), **fields))
    return parent[0]


def record_child_turn(conn, run_id, pool_id, child_thread_id, turn):
    """Use public turn and output facts even when they arrive in separate notifications."""
    child, tid, status = child_thread_id, turn.get("id"), turn.get("status")
    if not tid or not status:
        return
    for item in turn.get("items", ()):
        record_child_item(conn,run_id,pool_id,child,tid,item)
    parent = _child_observed(conn,run_id,pool_id,child,tid,CHILD_TURN,status,dict(status=status))
    if parent and status in ("completed", "failed", "interrupted"):
        resolve_native_messages(conn, run_id, pool_id, parent)


def _project_native(conn, key, receipt):
    cursor = receipt["receipt_cursor"]
    if cursor is None or receipt["content_visibility"] != "plaintext" or not (receipt["payload"] or "").strip():
        return
    owner = _native_child(conn, receipt)
    if not owner:
        return
    child, assignment, owner_turn = owner
    run, pool = receipt["run_id"], receipt["pool_id"]
    child_turn = receipt.get("child_turn_id") or _child_turn_at(conn, receipt, child, assignment, owner_turn)
    phase = receipt["phase"]
    completed = phase == "completed"  # V1 reports per-child work status directly.
    if phase in ("FINAL_ANSWER", "unframed"):
        final = _child_final(conn, run, pool, child, child_turn)
        completed = final is not None and final["text_sha256"] == _digest(receipt["payload"])
        if phase == "FINAL_ANSWER" and not completed:
            return
    elif not completed and phase != "MESSAGE":
        return
    work = receipt.get("work_identity") or _work_id(receipt,child,assignment,child_turn,owner_turn)
    if phase == "completed" and receipt.get("work_identity"):
        first = conn.execute("""SELECT subject_id,payload_json FROM events WHERE run_id=? AND actor=? AND kind=?
            AND json_extract(payload_json,'$.work_identity')=? AND json_extract(payload_json,'$.phase')='completed'
            AND json_extract(payload_json,'$.receipt_cursor') IS NOT NULL ORDER BY event_id LIMIT 1""",
            (run,receipt["parent_thread_id"],NATIVE_RECEIVED,work)).fetchone()
        if first is not None and first[0] != key:
            _project_native(conn, first[0], json.loads(first[1]))
            return
    identity = receipt["native_item_id"] or (work if phase == "completed" else key)
    subject = ids.sha256_of_obj([pool,receipt["parent_thread_id"],child,identity])
    if _native_event(conn,run,"native_work_result",subject,NATIVE_ATTRIBUTED):
        return
    root = dict(run_id=run, task_id=receipt["task_id"], thread_id=receipt["parent_thread_id"],
                pool_id=pool, native_receipt=key)
    record_message(conn,root,receipt["parent_turn_id"],receipt["native_item_id"] or receipt["call_id"] or identity,child,receipt["text"],as_of_seq=cursor,
                   allow_summary=completed)
    if phase == "unframed" and not completed:
        # Its exact forwarded spans are deliverable now. A later native completion
        # may prove it was the final answer using the same frozen receipt.
        return
    refs = [r[0] for r in conn.execute("""SELECT DISTINCT subject_id FROM events WHERE run_id=? AND actor=?
        AND kind=? AND json_extract(payload_json,'$.native_receipt')=?""",(run, root["thread_id"], EVENT, key))]
    store.append_event(conn,run_id=run,kind=NATIVE_ATTRIBUTED,subject_kind="native_work_result",subject_id=subject,
        actor=root["thread_id"],payload=dict(observation_id=key, native_item_id=receipt["native_item_id"],
        pool_id=pool,work_identity=work,sender_thread_id=child,child_turn_id=child_turn,
        parent_thread_id=root["thread_id"],parent_turn_id=receipt["parent_turn_id"],task_id=root["task_id"],
        receipt_cursor=cursor,artifact_refs=refs))


def _work_id(receipt, child, assignment, child_turn, owner_turn):
    return ids.sha256_of_obj([receipt["pool_id"], receipt["parent_thread_id"], child,
                              assignment or child_turn or owner_turn])


def record_native_message(conn, root, turn, item, *, pool_id=None, receipt_cursor=None, historical=False,
                          observation_id=None):
    """Freeze the receiving task and reading checkpoint on the first provable parent delivery."""
    from .codex_message_adapter import observations
    from .v62_sources import head_seq
    parent, run = root["thread_id"], root["run_id"]
    pool = receipt_pool(conn, run, parent, pool_id or root.get("pool_id"))
    if root.get("pool_id") and root["pool_id"] != pool:
        return
    for obs in observations(parent, item):
        # No body-derived identities: id-less live observations are distinct facts.
        token = obs.native_item_id or obs.call_id or observation_id or ids.new_id("host_event")
        key = ids.sha256_of_obj([pool,parent,obs.sender if obs.call_id else None,
                                 turn if obs.call_id else None,token])
        old = _native_event(conn,run,"native_message",key,NATIVE_RECEIVED)
        if not old and (obs.native_item_id or obs.call_id):
            # An already-accounted pre-adapter item retains its original projection.
            # Its explicit transport ID is still trustworthy within the old pool-bound thread.
            legacy = conn.execute("""SELECT 1 FROM events WHERE run_id=? AND actor=? AND kind=?
                AND json_type(payload_json,'$.pool_id') IS NULL AND json_extract(payload_json,'$.message_id')=?
                AND (? IS NULL OR (json_extract(payload_json,'$.sender')=? AND json_extract(payload_json,'$.turn_id')=?))
                LIMIT 1""", (run,parent,NATIVE_RECEIVED,obs.native_item_id or obs.call_id,obs.call_id,obs.sender,turn)).fetchone()
            if legacy and receipt_pool(conn, run, parent) == pool:
                continue
        if old:
            receipt = json.loads(old[1])
        else:
            cursor = receipt_cursor if historical or receipt_cursor is not None else head_seq(conn)
            receipt = dict(pool_id=pool,native_item_id=obs.native_item_id,call_id=obs.call_id,observation_id=key,
                 run_id=run,task_id=root["task_id"],module_instance_id=root.get("module_instance_id"),
                 parent_thread_id=parent, parent_turn_id=turn, receipt_cursor=cursor,author=obs.sender,
                 phase=obs.phase,call_status=obs.call_status,content_visibility=obs.content_visibility,
                 text=obs.text,payload=obs.payload,content_sha256=_digest(obs.text) if obs.text is not None else None,
                 observed_stage="PARENT_RECEIVED",model_input_status="UNOBSERVED",
                 recipient=parent,turn_id=turn,message_id=obs.native_item_id or obs.call_id,sender=obs.sender)
            owner = _native_child(conn, receipt, require_verified=False)
            receipt.update(work_identity=None, child_turn_id=None, sender_thread_id=None, artifact_refs=[])
            if owner:
                child, assignment, owner_turn = owner
                child_turn = _child_turn_at(conn, receipt, child, assignment, owner_turn)
                receipt.update(sender_thread_id=child, child_turn_id=child_turn, owner_turn=owner_turn,
                               sender=child, work_identity=_work_id(receipt,child,assignment,child_turn,owner_turn))
            store.append_event(conn,run_id=run,kind=NATIVE_RECEIVED,subject_kind="native_message",subject_id=key,
                               actor=parent,payload=receipt)
        _project_native(conn,key,receipt)


def resolve_native_messages(conn, run_id, pool_id, parent_thread_id):
    """A verified binding or terminal item can complete a previously observed receipt."""
    for row in conn.execute("""SELECT e.subject_id,e.payload_json FROM events e WHERE e.run_id=? AND e.actor=?
        AND e.kind=? AND json_extract(e.payload_json,'$.pool_id')=?
        AND json_extract(e.payload_json,'$.content_visibility')='plaintext'
        AND json_extract(e.payload_json,'$.receipt_cursor') IS NOT NULL
        AND json_extract(e.payload_json,'$.phase') IN ('unframed','FINAL_ANSWER','completed','MESSAGE') AND NOT EXISTS
        (SELECT 1 FROM events a WHERE a.run_id=e.run_id AND a.kind=?
        AND json_extract(a.payload_json,'$.observation_id')=e.subject_id) ORDER BY e.event_id""",
        (run_id, parent_thread_id,NATIVE_RECEIVED,pool_id,NATIVE_ATTRIBUTED)):
        _project_native(conn, row[0], json.loads(row[1]))
