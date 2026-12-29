"""Successful delivery of endpoint values to one Codex actor. All evidence survives a restart."""
import hashlib
import json

from ..domain import ids
from ..errors import SchemaInvalid
from ..persistence import store
from . import v621_policy, v623_endpoints as endpoints

EVENT = "v623.endpoints.received"


def _delivered(entry, ref):
    if not ref:
        return []
    proofs = [{"metric_ref": m["metric_ref"]} for m in entry.get("verified_metrics", ())
              if isinstance(m, dict) and m.get("schema") == "gx.verified_metric/1"]
    compact = [{"row": row} for row in entry.get("endpoint_rows", ())]
    return [dict(source_ref=ref, **proof) for proof in [*proofs, *compact]]


def _packet(conn, packet):
    from . import v623_chronology
    external = [{"source_ref": m["artifact_ref"], "external_endpoint": m}
                for m in v623_chronology.delivered_external(conn, packet, verified_packet=True)]
    return external + [p for key, source in (("module_reports", "report_ref"), ("observations", "artifact_ref"))
            for entry in packet.get(key, ()) for p in _delivered(entry, entry.get(source))]


def _save(conn, root, turn, key, kind, proofs, *, stage):
    if not proofs:
        return
    subject = ids.sha256_of_obj([root["thread_id"], turn, key, kind])
    if conn.execute("SELECT 1 FROM events WHERE run_id=? AND kind=? AND subject_id=?",
                    (root["run_id"], EVENT, subject)).fetchone():
        return
    store.append_event(conn, run_id=root["run_id"], kind=EVENT, actor=root["thread_id"],
                       subject_kind="endpoint_delivery", subject_id=subject,
                       payload=dict(task_id=root["task_id"], lease_id=root["lease_id"], thread_id=root["thread_id"],
                                    turn_id=turn, delivery_kind=kind, receipt=key, endpoints=proofs,
                                    observed_stage=stage, model_input_status="UNOBSERVED"))


def brief_ack(conn, root, delivery):
    from . import v6_native
    if delivery["method"] != "turn/start" or not root or "brief" not in root.keys():
        return
    if not (root["brief"] or "").startswith(v6_native.PREFIX):
        return
    if hashlib.sha256(root["brief"].encode()).hexdigest() != delivery["text_sha256"]:
        return
    packet = v6_native.brief(root)
    from . import evidence_delivery
    pinned = packet.get("pinned_handoff_header") or {}
    for report in (*packet.get("module_reports", ()), *packet.get("module_report_index", ()),
                   *packet.get("substantive_counterevidence", ()), *pinned.get("signed_module_handoffs", ())):
        evidence_delivery.record_report(conn, root, delivery["turn_id"], delivery["event_id"], report,
                                        stage="TURN_ACKNOWLEDGED")
    if any(packet.get(k) for k in ("substantive_counterevidence", "module_reports", "module_report_index")):
        from . import v62_reports
        v62_reports.record_brief_corrections(conn, root, delivery["turn_id"], delivery["event_id"], packet, stage="TURN_ACKNOWLEDGED")
    if packet.get("evidence_policy") in v621_policy.LIVE_SCIENCE:
        _save(conn, root, delivery["turn_id"], delivery["event_id"], "brief", _packet(conn, packet), stage="TURN_ACKNOWLEDGED")


def pending_reads(conn, run_id, thread_id, *, pool_id=None):
    from . import evidence_delivery
    unresolved = {r[0] for r in conn.execute("""SELECT json_extract(p.payload_json,'$.turn_id')
        FROM events p WHERE p.run_id=? AND p.actor=? AND p.kind=?
        AND (? IS NULL OR json_extract(p.payload_json,'$.pool_id')=?)
        AND EXISTS (SELECT 1 FROM v6_decision_tasks t WHERE t.run_id=p.run_id
            AND t.task_id=json_extract(p.payload_json,'$.task_id'))
        AND NOT EXISTS (SELECT 1 FROM events d WHERE d.run_id=p.run_id AND d.kind=? AND d.actor=p.actor
            AND d.subject_id=json_extract(p.payload_json,'$.artifact_ref')
            AND json_extract(d.payload_json,'$.via')=p.subject_id)""",
        (run_id, thread_id, evidence_delivery.PRODUCED, pool_id, pool_id, evidence_delivery.EVENT))}
    return unresolved | _pending_analytical_reads(conn, run_id, thread_id)


def _is_json_read_view(body):
    from . import evidence_delivery
    return isinstance(body, dict) and body.get("schema") in (
        *evidence_delivery.JSON_READ_VIEW_SCHEMAS,
        *evidence_delivery.TEXT_READ_VIEW_SCHEMAS,
    )


def _pending_analytical_reads(conn, run_id, thread_id):
    """Only unresolved analytical reads need official item-history reconciliation."""
    from . import evidence_delivery, v62_reports
    views = (*evidence_delivery.JSON_READ_VIEW_SCHEMAS, *evidence_delivery.TEXT_READ_VIEW_SCHEMAS)
    marks = ",".join("?" for _ in views)
    correction_turns = {r[0] for r in conn.execute(f"""SELECT c.turn_id FROM p0_root_calls c
        JOIN p0_v6_native_calls n USING(thread_id,turn_id,call_id)
        JOIN artifacts a ON a.artifact_ref=json_extract(n.request_json,'$.arguments.ref')
        WHERE n.thread_id=? AND a.run_id=? AND json_extract(n.request_json,'$.tool')='gx_read_artifact'
        AND coalesce(json_extract(c.result_json,'$.schema'),'') NOT IN ({marks})
        AND (a.kind='counterevidence_flag'
          OR (a.kind IN ('research_brief','module_report_bundle')
              AND json_extract(c.result_json,'$.sha256')=a.sha256
              AND json_extract(c.result_json,'$.metadata.artifact_ref')=a.artifact_ref AND json_type(c.result_json,'$.content')='text')
          OR (a.kind='research_brief' AND (json_array_length(c.result_json,'$.substantive_counterevidence')>0
               OR EXISTS (SELECT 1 FROM json_each(c.result_json,'$.module_reports')
                          WHERE json_array_length(value,'$.counterevidence')>0)))
          OR (a.kind='module_report_bundle' AND EXISTS (SELECT 1 FROM json_each(c.result_json,'$.findings')
               WHERE json_extract(value,'$.kind')='counterevidence')))
        AND NOT EXISTS (SELECT 1 FROM events e WHERE e.run_id=a.run_id AND e.actor=n.thread_id AND e.kind IN (?,?)
             AND json_extract(e.payload_json,'$.receipt')=n.call_id)""",
        (thread_id, run_id, *views, v62_reports.COUNTEREVIDENCE_RECEIVED, v62_reports.COUNTEREVIDENCE_PAGE))}
    flag_turns = {r[0] for r in conn.execute("""SELECT c.turn_id FROM p0_root_calls c
        JOIN p0_v6_native_calls n USING(thread_id,turn_id,call_id)
        JOIN artifacts a ON a.artifact_ref=json_extract(c.result_json,'$.flag_ref')
        WHERE n.thread_id=? AND a.run_id=? AND json_extract(n.request_json,'$.tool')=?
          AND json_extract(c.result_json,'$.flagged')=1 AND a.kind='counterevidence_flag'
          AND NOT EXISTS (SELECT 1 FROM events e WHERE e.run_id=a.run_id AND e.actor=n.thread_id
              AND e.kind=? AND json_extract(e.payload_json,'$.receipt')=n.call_id)""",
        (thread_id, run_id, v62_reports.FLAG_COUNTEREVIDENCE_TOOL, v62_reports.COUNTEREVIDENCE_RECEIVED))}
    if not v621_policy.live_science(conn, run_id):
        return correction_turns | flag_turns
    rows = conn.execute(f"""SELECT c.turn_id FROM p0_v6_native_calls n JOIN p0_root_calls c
        USING(thread_id,turn_id,call_id) JOIN artifacts a ON a.artifact_ref=json_extract(n.request_json,'$.arguments.ref')
        WHERE n.thread_id=? AND a.run_id=? AND json_extract(n.request_json,'$.tool')='gx_read_artifact'
        AND coalesce(json_extract(c.result_json,'$.schema'),'') NOT IN ({marks})
        AND length(CAST(c.result_json AS BLOB))<=? AND (
          (json_extract(n.request_json,'$.arguments.endpoint_offset') IS NOT NULL
            AND json_array_length(c.result_json,'$.endpoint_rows')>0) OR
          (a.kind='module_report_bundle' AND json_array_length(c.result_json,'$.verified_metrics')>0) OR
          (a.kind='research_brief' AND EXISTS (SELECT 1 FROM json_tree(c.result_json) WHERE
              key IN ('endpoint_rows','verified_metrics') AND type='array' AND json_array_length(value)>0)))
        AND NOT EXISTS(SELECT 1 FROM events e WHERE e.run_id=a.run_id AND e.actor=n.thread_id
          AND e.kind=? AND json_extract(e.payload_json,'$.receipt')=n.call_id)""",
        (thread_id, run_id, *views, endpoints.PAGE_BYTES*2, EVENT))
    return correction_turns | flag_turns | {r[0] for r in rows}


def _completed_text(item):
    """The public typed item echoes the returned result as its first inputText part."""
    if item.get("type") == "dynamicToolCall" and item.get("status") == "completed" and item.get("success") is True:
        parts = item.get("contentItems") or ()
        if parts and parts[0].get("type") == "inputText" and isinstance(parts[0].get("text"), str):
            return parts[0]["text"]


def flag_completed(conn, root, turn, item, *, thread_id=None, pool_id=None):
    """Record confirmed delivery of a direct Run Lead's own gx_flag_counterevidence output."""
    from . import module_hierarchy, pools, v62_reports
    if not root or item.get("tool") != v62_reports.FLAG_COUNTEREVIDENCE_TOOL:
        return
    text = _completed_text(item)
    if text is None:
        return
    root = dict(root)
    thread = thread_id or root["thread_id"]
    if thread != root["thread_id"]:
        return
    bound_pool = root.get("pool_id") or pools.pool_for_provider(root.get("provider"))
    pool = pool_id or bound_pool
    if pool != bound_pool:
        return
    args = item.get("arguments")
    call = conn.execute(
        """SELECT c.result_json, n.request_json FROM p0_root_calls c
           JOIN p0_v6_native_calls n USING(thread_id,turn_id,call_id)
           WHERE c.thread_id=? AND c.turn_id=? AND c.call_id=?""",
        (thread, turn, item.get("id")),
    ).fetchone()
    if not call or call["result_json"] != text:
        return
    request = json.loads(call["request_json"])
    if request.get("tool") != item["tool"] or request.get("arguments") != args:
        return
    body = json.loads(call["result_json"])
    if not isinstance(body, dict) or body.get("flagged") is not True:
        return
    flag_ref = body.get("flag_ref")
    ev_id = body.get("event_id")
    fingerprint = body.get("fingerprint")
    if not isinstance(flag_ref, str) or type(ev_id) is not int or not isinstance(fingerprint, str):
        return
    task = conn.execute(
        "SELECT scope, goal_version FROM v6_decision_tasks WHERE run_id=? AND task_id=?",
        (root["run_id"], root["task_id"]),
    ).fetchone()
    if not task or task["scope"] != "run":
        return
    ev_row = conn.execute(
        """SELECT e.payload_json FROM events e
           JOIN artifacts a ON a.run_id=e.run_id AND a.artifact_ref=e.subject_id AND a.published=1
           WHERE e.run_id=? AND e.event_id=? AND e.kind=? AND e.subject_id=?
             AND a.kind='counterevidence_flag'""",
        (root["run_id"], ev_id, module_hierarchy.EVENT_COUNTEREVIDENCE_FLAGGED, flag_ref),
    ).fetchone()
    if not ev_row:
        return
    pl = store.loads(ev_row, "payload_json")
    if (
        not isinstance(pl, dict)
        or pl.get("origin_kind") != "lead"
        or pl.get("actor_thread_id") != root["thread_id"]
        or pl.get("parent_scope") != task["scope"]
        or pl.get("fingerprint") != fingerprint
    ):
        return
    proof = {k: pl[k] for k in ("summary", "affected_object", "fingerprint") if k in pl}
    proof["version"] = ev_id
    v62_reports.record_correction_receipt(
        conn, root, turn, item["id"], task["scope"], task["goal_version"], [proof],
        stage="TOOL_OUTPUT_CONFIRMED", ref=flag_ref,
    )


EVENT_WS_STATUS_DELIVERED = "v62.workspace_step_status.delivered"
_OWN_TERMINAL_FAIL_STATUSES = frozenset({"FAILED", "BLOCKED", "CANCELLED", "SKIPPED_UPSTREAM_EMPTY"})


def workspace_status_completed(conn, root, turn, item, *, thread_id=None, pool_id=None):
    """Record confirmed delivery of own terminal non-success workspace step statuses to Run Lead."""
    from . import pools, workspace_objects
    if not root or item.get("tool") not in ("gx_task_context", "gx_run_step"):
        return
    text = _completed_text(item)
    if text is None:
        return
    root = dict(root)
    thread = thread_id or root["thread_id"]
    if thread != root["thread_id"]:
        return  # Never attribute routed child tool calls to Run Lead.
    bound_pool = root.get("pool_id") or pools.pool_for_provider(root.get("provider"))
    pool = pool_id or bound_pool
    if pool != bound_pool:
        return
    args = item.get("arguments")
    call_id = item.get("id")
    call = conn.execute(
        """SELECT c.rowid AS call_rowid, c.result_json, n.request_json FROM p0_root_calls c
           JOIN p0_v6_native_calls n USING(thread_id,turn_id,call_id)
           WHERE c.thread_id=? AND c.turn_id=? AND c.call_id=?""",
        (thread, turn, call_id),
    ).fetchone()
    if not call or call["result_json"] != text:
        return
    try:
        request = json.loads(call["request_json"])
        body = json.loads(call["result_json"])
    except Exception:
        return
    if not isinstance(request, dict) or request.get("tool") != item["tool"] or request.get("arguments") != args:
        return
    if request.get("child_id") or (isinstance(request.get("arguments"), dict) and "_child_thread_id" in request["arguments"]):
        return
    if not isinstance(body, dict):
        return
    run_id = root["run_id"]
    task_id = root.get("task_id")
    lease_id = root.get("lease_id")
    if not task_id or not lease_id or not workspace_objects._table_exists(conn, "workspace_steps"):
        return
    # Require transactional assignment binding from the producing call so a stale callback
    # arriving after lease reissue is never credited to the replacement lease.
    if request.get("task_id") != task_id or request.get("lease_id") != lease_id:
        return
    task = conn.execute(
        """SELECT dt.scope, rc.event_cursor
           FROM v6_decision_tasks dt
           JOIN research_contexts rc
             ON rc.context_ref = dt.context_ref AND rc.run_id = dt.run_id
           WHERE dt.run_id=? AND dt.task_id=? LIMIT 1""",
        (run_id, task_id),
    ).fetchone()
    if not task or task["scope"] != "run":
        return

    candidates: list[tuple[int, str, str]] = []
    if item["tool"] == "gx_task_context":
        # Never infer settlement receipt from objects search or topic-only views.
        if body.get("context_view") in ("topic_page", "objects_page") or (isinstance(args, dict) and (set(args) - {"full"})):
            return
        raw_entries = body.get("own_terminal_workspace_steps")
        if not isinstance(raw_entries, list) or not raw_entries:
            return
        for ent in raw_entries:
            if (isinstance(ent, dict) and type(ent.get("event_id")) is int
                    and isinstance(ent.get("node_id"), str) and ent["node_id"]
                    and ent.get("status") in _OWN_TERMINAL_FAIL_STATUSES):
                candidates.append((ent["event_id"], ent["node_id"], ent["status"]))
    elif item["tool"] == "gx_run_step":
        st = body.get("status")
        nid = body.get("node_id")
        ev_id = body.get("settlement_event_id")
        if (st in _OWN_TERMINAL_FAIL_STATUSES and isinstance(nid, str) and nid
                and type(ev_id) is int and ev_id > int(task["event_cursor"] or 0)):
            candidates.append((ev_id, nid, st))
    if not candidates:
        return

    verified: list[dict] = []
    seen_keys: set[tuple[int, str, str]] = set()
    for ev_id, nid, st in candidates:
        key = (ev_id, nid, st)
        if key in seen_keys:
            continue
        ev_ok = conn.execute(
            """SELECT e.event_id FROM events e
               JOIN workspace_steps s ON s.run_id=e.run_id AND s.node_id=e.subject_id
               JOIN artifacts a ON a.run_id=s.run_id AND a.artifact_ref=s.activity_ref
               WHERE e.run_id=? AND e.event_id=? AND e.kind='v6.node.settled'
                 AND e.subject_id=? AND json_extract(e.payload_json,'$.status')=?
                 AND a.put_by=?
               LIMIT 1""",
            (run_id, ev_id, nid, st, thread),
        ).fetchone()
        if ev_ok is not None:
            seen_keys.add(key)
            verified.append({"event_id": ev_id, "node_id": nid, "status": st})
    if not verified:
        return

    subject_id = ids.sha256_of_obj([pool, thread, task_id, lease_id, turn, call_id, item["tool"]])
    if conn.execute(
        "SELECT 1 FROM events WHERE run_id=? AND kind=? AND subject_kind='workspace_status_delivery' AND subject_id=? LIMIT 1",
        (run_id, EVENT_WS_STATUS_DELIVERED, subject_id),
    ).fetchone():
        return
    store.append_event(
        conn,
        run_id=run_id,
        kind=EVENT_WS_STATUS_DELIVERED,
        actor=thread,
        subject_kind="workspace_status_delivery",
        subject_id=subject_id,
        evidence_level="EXECUTION_OBSERVED",
        payload={
            "thread_id": thread,
            "turn_id": turn,
            "task_id": task_id,
            "lease_id": root.get("lease_id"),
            "pool_id": pool,
            "tool": item["tool"],
            "call_id": call_id,
            "call_rowid": int(call["call_rowid"]),
            "delivered": verified,
        },
    )


def read_completed(conn, root, turn, item, *, thread_id=None, pool_id=None):
    """Confirm transport for both native read tools. Endpoint rules apply only to their own projection."""
    from . import evidence_delivery, pools
    if not root or item.get("tool") not in ("gx_read_source", "gx_read_artifact"):
        return
    text = _completed_text(item)
    if text is None:
        return
    encoded = text.encode()
    root = dict(root)
    thread = thread_id or root["thread_id"]
    bound_pool = root.get("pool_id") or pools.pool_for_provider(root.get("provider"))
    pool = pool_id or bound_pool
    if pool != bound_pool:
        return
    args = item.get("arguments")
    key = evidence_delivery.read_identity(pool, thread, turn, item.get("id"))
    pending = conn.execute("""SELECT payload_json FROM events WHERE subject_kind='tool_read' AND run_id=? AND kind=? AND subject_id=?""",
                           (root["run_id"], evidence_delivery.PRODUCED, key)).fetchone()
    if pending:
        fact = json.loads(pending[0])
        if (fact["tool"] != item["tool"] or fact["arguments_sha256"] != ids.sha256_of_obj(args)
                or fact["result_sha256"] != hashlib.sha256(encoded).hexdigest()):
            return
        with store.transaction(conn):
            evidence_delivery.confirm_read(conn, root["run_id"], key, fact, json.loads(text), args)
    # Historical endpoint-only material keeps its own size cap; real correction originals decouple from PAGE_BYTES*2.
    if thread != root["thread_id"] or item["tool"] != "gx_read_artifact":
        return
    call = conn.execute("""SELECT c.result_json,n.request_json FROM p0_root_calls c JOIN p0_v6_native_calls n
        USING(thread_id,turn_id,call_id) WHERE c.thread_id=? AND c.turn_id=? AND c.call_id=?""",
        (thread, turn, item.get("id"))).fetchone()
    if not call or call["result_json"] != text:
        return
    request = json.loads(call["request_json"])
    if request["tool"] != item["tool"] or request["arguments"] != args:
        return
    ref = args.get("ref")
    owned = conn.execute("SELECT kind,sha256 FROM artifacts WHERE run_id=? AND artifact_ref=?", (root["run_id"], ref)).fetchone()
    if not owned:
        return
    body = json.loads(call["result_json"])
    if not isinstance(body, dict) or _is_json_read_view(body):
        return
    from . import v62_reports
    v62_reports.record_correction_read(conn, root, turn, item["id"], args, owned, body, stage="TOOL_OUTPUT_CONFIRMED")
    if len(encoded) > endpoints.PAGE_BYTES * 2 or not v621_policy.live_science(conn, root["run_id"]):
        return
    if "endpoint_view" in args:
        # The host already compared the exact callback and persisted result bytes above.
        # Never promote a gap, a display-only row or a partially decoded page to a receipt.
        if (args["endpoint_view"] != "compact" or body.get("schema") != endpoints.COMPACT_PAGE
                or len(encoded) > endpoints.PAGE_BYTES or body.get("source_ref") != ref
                or body.get("endpoint_offset") != args.get("endpoint_offset")):
            return
        try:
            metrics = endpoints.restore_metrics(body)
        except SchemaInvalid:
            return
        proofs = _delivered(dict(verified_metrics=metrics, endpoint_rows=body["endpoint_rows"]), ref)
    elif "endpoint_offset" in args and body.get("schema") == endpoints.PAGE and body.get("source_ref") == ref:
        proofs = _delivered(body, ref)
    elif "offset" not in args and owned["kind"] == "module_report_bundle" and body.get("schema") == endpoints.REPORT:
        if not conn.execute("SELECT 1 FROM v62_module_reports WHERE run_id=? AND report_ref=?", (root["run_id"], ref)).fetchone():
            return
        proofs = _delivered(body, ref)
    elif "offset" not in args and owned["kind"] == "research_brief":
        if not conn.execute("""SELECT 1 FROM v6_decision_tasks t JOIN research_contexts c USING(context_ref)
             WHERE t.run_id=? AND json_extract(c.snapshot_json,'$.full_brief_ref')=? LIMIT 1""",
             (root["run_id"],ref)).fetchone():
            return
        proofs = _packet(conn, body)
    else:
        return
    _save(conn, root, turn, item["id"], "artifact_read", proofs, stage="TOOL_OUTPUT_CONFIRMED")


def recovered_reads(conn, root, delivery, original_turn, call_ids, text):
    """Record reads from the exact recovery message acknowledged by the same native thread."""
    from . import v62_reports
    if (not root or delivery["state"] != "acknowledged" or delivery["thread_id"] != root["thread_id"]
            or delivery["run_id"] != root["run_id"] or delivery["method"] not in ("turn/start","turn/steer")
            or hashlib.sha256(text.encode()).hexdigest() != delivery["text_sha256"]):
        return
    entries = json.loads(text.rsplit("\n", 1)[-1])
    if [r["call_id"] for r in entries] != list(call_ids):
        return
    for entry in entries:
        row = conn.execute("""SELECT c.result_json,n.request_json,a.kind,a.sha256 FROM p0_root_calls c
            JOIN p0_v6_native_calls n USING(thread_id,turn_id,call_id)
            JOIN artifacts a ON a.artifact_ref=json_extract(n.request_json,'$.arguments.ref')
            WHERE c.thread_id=? AND c.turn_id=? AND c.call_id=? AND a.run_id=?
            AND json_extract(n.request_json,'$.tool')='gx_read_artifact'""",
            (root["thread_id"],original_turn,entry["call_id"],root["run_id"])).fetchone()
        if not row:
            continue
        body = json.loads(row["result_json"])
        if isinstance(body, dict) and not _is_json_read_view(body) and entry["result"] == body:
            v62_reports.record_correction_read(conn,root,delivery["turn_id"],entry["call_id"],
                                              json.loads(row["request_json"])["arguments"],row,body, stage="RECOVERY_INPUT_ACKNOWLEDGED")


def received(conn, *, run_id, task_id, lease_id, thread_id, turn_id, aliases=None, by_source=False, source_rows=None):
    """Resolve only trusted values on this actor's acknowledged native turns up to the requested turn.

    When ``source_rows`` is supplied (mapping ``source_ref -> {metric_ref: compact_row_or_None}``),
    only proofs whose ``source_ref`` appears in ``source_rows`` are examined, preserving exact
    ``endpoints.row_matches`` verification without reading or registering any unrelated sources.
    """
    result, cache = {}, {}
    query = """SELECT e.event_id,e.payload_json FROM events e WHERE e.run_id=? AND e.kind=? AND e.actor=?
        AND json_extract(e.payload_json,'$.task_id')=? AND json_extract(e.payload_json,'$.lease_id')=?
        AND EXISTS (SELECT 1 FROM p0_root_deliveries d WHERE d.thread_id=e.actor AND d.run_id=e.run_id
          AND d.turn_id=json_extract(e.payload_json,'$.turn_id') AND d.method='turn/start' AND d.state='acknowledged'
          AND d.rowid<=(SELECT MAX(rowid) FROM p0_root_deliveries WHERE run_id=e.run_id AND thread_id=e.actor
                       AND turn_id=? AND state='acknowledged' AND method='turn/start')) ORDER BY e.event_id"""
    for event in conn.execute(query, (run_id, EVENT, thread_id, task_id, lease_id, turn_id)):
        receipt = json.loads(event["payload_json"])
        for proof in receipt.pop("endpoints"):
            if not isinstance(proof, dict):
                continue
            source = proof.get("source_ref")
            if not isinstance(source, str) or not source:
                continue
            if source_rows is not None and source not in source_rows:
                continue
            delivery = {**receipt, "source_ref": source, "event_id": event["event_id"]}
            if external := proof.get("external_endpoint"):
                ref = external["metric_ref"]
                delivery["external_endpoint"] = external
            elif source_rows is not None:
                expected_rows = source_rows[source]
                ref = next(
                    (
                        r
                        for r, row in expected_rows.items()
                        if r == proof.get("metric_ref")
                        or (row is not None and endpoints.row_matches(row, proof.get("row")))
                    ),
                    None,
                )
            elif aliases is not None:
                # The decision owner resolved the visible immutable sources before the writer.
                ref = proof.get("metric_ref") or aliases.get(source + "#" + proof["row"]["key"])
            else:
                if source not in cache:
                    metrics = endpoints.registered(conn, run_id, source)
                    cache[source] = {m["metric_ref"]: row for m, row in zip(metrics, endpoints.compact_rows(metrics))}
                ref = next((r for r, row in cache[source].items()
                            if r == proof.get("metric_ref") or endpoints.row_matches(row, proof.get("row"))), None)
            if ref:
                key = (source, ref) if by_source else ref
                result[key] = delivery
    return result
