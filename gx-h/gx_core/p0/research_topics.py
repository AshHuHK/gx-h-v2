"""Topic exchange between native researchers. The GX event log owns messages and read cursors."""
import json
import sqlite3

from ..domain import ids
from ..errors import SchemaInvalid, ScopeDenied
from ..persistence import store

MESSAGE = "research.topic.message"
SUBSCRIBE = "research.topic.subscribed"
CONSUMED = "research.topic.consumed"
NOTICE = "research.topic.notice"
PAGE_SIZE = 16


def isolated(member):
    return json.loads(member["grant_json"]).get("communication") == "isolated"


def _append(conn, actor, member, kind, subject, payload):
    return store.append_event(conn, run_id=member["run_id"], kind=kind, actor=actor,
                              subject_kind="research_topic", subject_id=subject,
                              payload={"goal_version":member["goal_version"], **payload},
                              evidence_level="EXECUTION_OBSERVED")


def _subscriptions(conn, member):
    """One stable subscription per (Run, Goal version, module, topic)."""
    rows = conn.execute("""SELECT kind,payload_json FROM events WHERE run_id=? AND subject_kind='research_topic'
        AND subject_id=? AND kind IN (?,?) AND json_extract(payload_json,'$.goal_version')=? ORDER BY event_id""",
        (member["run_id"],member["scope"],SUBSCRIBE,CONSUMED,member["goal_version"]))
    result = {}
    for row in rows:
        value = json.loads(row["payload_json"])
        name = value["topic"]
        if row["kind"] == SUBSCRIBE:
            result[name] = {
                "high_water": value["high_water"],
                "cursor": 0,
                "active_hints": None,
                "ever_delivered": set(),
                "batch": None,
            }
        else:
            sub = result[name]
            sub["cursor"] = value["cursor"]
            if "active_hint_ids" in value and isinstance(value["active_hint_ids"], list):
                active = set(value["active_hint_ids"])
                sub["active_hints"] = active
                sub["ever_delivered"].update(active)
            if "cleared_hint_ids" in value and isinstance(value["cleared_hint_ids"], list):
                sub["ever_delivered"].update(value["cleared_hint_ids"])
            if "batch_end_cursor" in value:
                sub["batch"] = {
                    "start_cursor": value["batch_start_cursor"],
                    "end_cursor": value["batch_end_cursor"],
                    "page_index": int(value.get("batch_page_index", 1)),
                    "replay": bool(value.get("batch_replay", False)),
                }
            else:
                sub["batch"] = None
    return result


def subscribed_topics(conn, member):
    if isolated(member):
        return []
    return sorted(_subscriptions(conn, member))


def _messages(conn, rid, version, topic=None):
    sql = """SELECT event_id,subject_id,payload_json FROM events WHERE run_id=? AND kind=?
             AND json_extract(payload_json,'$.goal_version')=?"""
    args = [rid,MESSAGE,version]
    if topic is not None:
        sql += " AND subject_kind='research_topic' AND subject_id=?"
        args.append(topic)
    return [{**json.loads(row["payload_json"]), "event_id":row["event_id"], "topic":row["subject_id"]}
            for row in conn.execute(sql + " ORDER BY event_id", args)]


def _view(message):
    return {key:value for key,value in message.items() if key not in ("visibility_refs","goal_version")}


def _retired(messages):
    retired = {m["replaces"] for m in messages if m.get("replaces")}
    dependencies = {}
    for message in messages:
        parents = message["parent_hint_ids"]
        # Replacing the author's old wording inherits its scientific grounds, not its
        # superseded revision. Withdrawing any of those grounds retires derived work.
        rep = message.get("replaces")
        dependencies[message["hint_id"]] = (
            dependencies[rep] if rep and rep in dependencies else parents
        )
        if retired.intersection(dependencies[message["hint_id"]]):
            retired.add(message["hint_id"])
    return retired


def _chain_roots(messages):
    """Map each hint_id to the root of its `replaces` chain (never via origin_hint_ids)."""
    by_id = {m["hint_id"]: m for m in messages}
    roots = {}
    for message in messages:
        hid = message["hint_id"]
        cur = message
        seen = {hid}
        while cur.get("replaces") and cur["replaces"] in by_id:
            nxt_id = cur["replaces"]
            if nxt_id in seen:
                break
            seen.add(nxt_id)
            if nxt_id in roots:
                cur = by_id[roots[nxt_id]]
                break
            cur = by_id[nxt_id]
        roots[hid] = cur["hint_id"]
    return roots


def _effective_view(messages, visible, reader=None, *, fold_cross_topic=False, roots=None):
    """Compute the reader's effective visible entries at the cut represented by `messages`."""
    retired = _retired(messages)
    if roots is None:
        roots = _chain_roots(messages)
    forwards = {}
    forwarded_origin = {}
    entries = []
    for message in messages:
        if message["action"] in ("withdrawn", "retract"):
            continue
        if message["action"] == "forward" and (not message.get("forwarded_from_topic") or fold_cross_topic):
            if message["hint_id"] not in retired and set(message["visibility_refs"]) <= visible:
                parent = message["parent_hint_ids"][0]
                original = forwarded_origin.get(parent, parent)
                forwarded_origin[message["hint_id"]] = original
                forwards.setdefault(original, []).append(message)
            continue
        if message["sender_scope"] == reader or message["hint_id"] in retired:
            continue
        if not set(message["visibility_refs"]) <= visible:
            continue
        entries.append(_view(message))
    by_root = {}
    for entry in entries:
        if entry["hint_id"] in forwards:
            chain = forwards[entry["hint_id"]]
            entry["forwarded_by"] = [m["sender_scope"] for m in chain]
            entry["forward_hint_ids"] = [m["hint_id"] for m in chain]
        by_root[roots[entry["hint_id"]]] = entry
    return entries, by_root


def _retiring_event_id(messages, target_hint_id, *, default):
    """Find the event_id in `messages` whose replacement/retraction retired `target_hint_id`."""
    retired = set()
    dependencies = {}
    for message in messages:
        rep = message.get("replaces")
        if rep:
            retired.add(rep)
        parents = message["parent_hint_ids"]
        dependencies[message["hint_id"]] = (
            dependencies[rep] if rep and rep in dependencies else parents
        )
        if retired.intersection(dependencies[message["hint_id"]]):
            retired.add(message["hint_id"])
        # Re-check transitive dependents already registered when an upstream ancestor retires.
        changed = True
        while changed:
            changed = False
            for hid, deps in dependencies.items():
                if hid not in retired and retired.intersection(deps):
                    retired.add(hid)
                    changed = True
        if target_hint_id in retired:
            return message["event_id"]
    return default


def _diff_views(
    messages_h,
    held_by_root,
    effective_h_by_root,
    visible,
    reader,
    *,
    head_event_id=0,
    by_id=None,
    roots=None,
):
    """Compute minimal per-chain incremental transitions transforming `held_by_root` into `effective_h_by_root`."""
    if by_id is None:
        by_id = {m["hint_id"]: m for m in messages_h}
    if roots is None:
        roots = _chain_roots(messages_h)
    retired_h = _retired(messages_h)
    chain_msgs = {}
    for message in messages_h:
        chain_msgs.setdefault(roots[message["hint_id"]], []).append(message)
    entries = []
    narrowed_ids = set()
    for root in set(held_by_root) | set(effective_h_by_root):
        old_raw = held_by_root.get(root)
        new_view = effective_h_by_root.get(root)
        if old_raw is None and new_view is None:
            continue
        if old_raw is None and new_view is not None:
            entry = dict(new_view)
            rep_id = entry.get("replaces")
            if rep_id is not None:
                rep_msg = by_id.get(rep_id)
                if rep_msg is None or not set(rep_msg["visibility_refs"]) <= visible:
                    entry.pop("replaces", None)
                    if entry.get("parent_hint_ids") == [rep_id]:
                        entry["parent_hint_ids"] = []
            entries.append(entry)
            continue
        if old_raw is not None and new_view is not None:
            if old_raw["hint_id"] == new_view["hint_id"]:
                continue
            entry = dict(new_view)
            orig_replaces = entry.get("replaces")
            if orig_replaces != old_raw["hint_id"]:
                # Multi-hop replacement: project an atomic replacement targeting the reader's
                # held revision without mutating raw events or leaking hidden intermediates.
                entry["replaces"] = old_raw["hint_id"]
                chain_ids = {m["hint_id"] for m in chain_msgs.get(root, ())}
                raw_parents = list(entry.get("parent_hint_ids") or ())
                if raw_parents == [orig_replaces]:
                    entry["parent_hint_ids"] = [old_raw["hint_id"]]
                elif raw_parents:
                    remapped = []
                    for pid in raw_parents:
                        mapped = (
                            old_raw["hint_id"]
                            if pid in chain_ids and pid != old_raw["hint_id"]
                            else pid
                        )
                        if mapped not in remapped:
                            remapped.append(mapped)
                    entry["parent_hint_ids"] = remapped
            entries.append(entry)
            continue
        # old_raw is not None and new_view is None: held revision disappeared at H.
        c_msgs = chain_msgs.get(root, ())
        last = c_msgs[-1] if c_msgs else old_raw
        if (last["action"] == "retract"
                and last.get("replaces") == old_raw["hint_id"]
                and set(last["visibility_refs"]) <= visible
                and last["sender_scope"] != reader):
            entries.append(_view(last))
            continue
        if last["hint_id"] != old_raw["hint_id"]:
            ev_id = last["event_id"]
        elif old_raw["hint_id"] in retired_h:
            ev_id = _retiring_event_id(
                messages_h, old_raw["hint_id"], default=max(head_event_id, old_raw["event_id"])
            )
        else:
            # Permission narrowing with no superseding topic message: keep the item's own
            # event_id rather than borrowing an unrelated global head from other topics.
            ev_id = old_raw["event_id"]
            narrowed_ids.add(old_raw["hint_id"])
        entries.append({
            "event_id": ev_id,
            "topic": old_raw["topic"],
            "action": "withdrawn",
            "replaces": old_raw["hint_id"],
        })
    entries.sort(key=lambda e: (
        e["event_id"],
        0 if e["action"] in ("withdrawn", "retract") else 1,
        e.get("hint_id") or e.get("replaces") or "",
    ))
    return entries, narrowed_ids


def _apply_entries(held_by_root, entries, by_id, roots):
    """Apply a page of projected delta entries to the reader's held state."""
    updated = dict(held_by_root)
    for entry in entries:
        if entry.get("action") in ("withdrawn", "retract"):
            target = entry.get("replaces")
            if target:
                updated.pop(roots.get(target, target), None)
        else:
            hid = entry.get("hint_id")
            if hid and hid in by_id:
                updated[roots.get(hid, hid)] = by_id[hid]
    return updated


def _delivered_from_receipts(conn, member, topic, by_id, roots):
    """Recover proven delivered hints for a legacy cursor from committed delivery receipts."""
    if conn is None or member is None:
        return {}, set(), False
    try:
        rows = conn.execute(
            """SELECT c.result_json
               FROM p0_root_calls c
               JOIN p0_roots r ON r.thread_id = c.thread_id
               JOIN v6_decision_tasks dt ON dt.run_id = r.run_id AND dt.task_id = r.task_id
               WHERE r.run_id = ? AND dt.scope = ? AND dt.goal_version = ?
               ORDER BY c.rowid""",
            (member["run_id"], member["scope"], member["goal_version"]),
        ).fetchall()
    except sqlite3.OperationalError:
        return {}, set(), False
    held = {}
    ever_delivered = set()
    found = False
    for row in rows:
        try:
            body = json.loads(row["result_json"])
        except (TypeError, ValueError):
            continue
        if not isinstance(body, dict):
            continue
        pages = []
        if (body.get("topic") == topic
                and isinstance(body.get("entries"), list)
                and "cursor" in body
                and "high_water" in body):
            pages.append(body)
        elif isinstance(body.get("research_topics"), list):
            for pg in body["research_topics"]:
                if (isinstance(pg, dict)
                        and pg.get("topic") == topic
                        and isinstance(pg.get("entries"), list)
                        and "cursor" in pg):
                    pages.append(pg)
        for pg in pages:
            found = True
            entries = pg["entries"]
            for entry in entries:
                if isinstance(entry, dict) and isinstance(entry.get("hint_id"), str):
                    ever_delivered.add(entry["hint_id"])
            held = _apply_entries(held, entries, by_id, roots)
    return held, ever_delivered, found


def _held_state_for_topic(conn, member, messages, topic, sub, visible):
    """Reconstruct `(held_by_root, ever_delivered, needs_refresh)` for `topic`.

    - Modern subscriptions (`active_hints` recorded on `CONSUMED`) use exact persisted state.
    - Legacy pre-Stage-2A.2 subscriptions (`active_hints is None` with `cursor > 0`) recover
      proven delivered hints from committed delivery receipts first; if no receipts exist to
      prove prior private delivery, only strictly public (`visibility_refs == []`) items are
      assumed held and private IDs are NEVER guessed from today's grant.
    """
    by_id = {m["hint_id"]: m for m in messages}
    roots = _chain_roots(messages)
    reader = member["scope"] if member is not None else None
    if sub["active_hints"] is not None:
        held = {}
        for hid in sub["active_hints"]:
            msg = by_id.get(hid)
            if msg is not None and msg["topic"] == topic:
                held[roots[hid]] = msg
        return held, set(sub["ever_delivered"]), False
    cursor = sub["cursor"]
    if cursor <= 0:
        return {}, set(sub["ever_delivered"]), False
    proven_held, proven_ever, found_receipts = _delivered_from_receipts(conn, member, topic, by_id, roots)
    if found_receipts:
        return proven_held, set(sub["ever_delivered"]) | proven_ever, False
    # Unproven legacy cursor (no committed receipts available): never guess private hint_ids.
    cutoff = sub["high_water"] if cursor < sub["high_water"] else cursor
    msgs_cut = [m for m in messages if m["event_id"] <= cutoff]
    _, eff_pub = _effective_view(msgs_cut, set(), reader)
    public_held = {
        root: by_id[entry["hint_id"]]
        for root, entry in eff_pub.items()
        if entry["topic"] == topic and entry["event_id"] <= cursor
    }
    has_unproven_private = any(
        m["topic"] == topic
        and m["event_id"] <= cursor
        and m["sender_scope"] != reader
        and bool(m["visibility_refs"])
        for m in messages
    )
    return public_held, set(sub["ever_delivered"]), has_unproven_private


def _active_window_end(sub):
    """Return pinned upper bound H of an unfinished batch or initial replay, else None (live)."""
    batch = sub.get("batch")
    if batch is not None:
        return batch["end_cursor"]
    if sub["cursor"] < sub["high_water"]:
        return sub["high_water"]
    return None


def _real_delta_event_ids(delta, narrowed_ids):
    """Event IDs of real event-backed delta items (excluding synthetic narrowing withdrawals)."""
    return {
        entry["event_id"]
        for entry in delta
        if not (entry.get("action") == "withdrawn" and entry.get("replaces") in narrowed_ids)
    }


def _reader_topic_state(conn, member, messages, topic, sub, visible):
    """Single unified reader state for `_page`, `pending`, `_wake`, and `notice_due`.

    Respects any unfinished fixed batch window `H` before advancing to post-`H` changes.
    """
    reader = member["scope"]
    window_end = _active_window_end(sub)
    msgs_w = [m for m in messages if m["event_id"] <= window_end] if window_end is not None else list(messages)
    by_id_w = {m["hint_id"]: m for m in msgs_w}
    roots_w = _chain_roots(msgs_w)
    held, ever_delivered, needs_refresh = _held_state_for_topic(conn, member, msgs_w, topic, sub, visible)
    delta_w, narrowed_w = _topic_delta(msgs_w, topic, held, visible, reader, through=window_end)
    if window_end is not None:
        held_after_w = _apply_entries(held, delta_w, by_id_w, roots_w)
        later_delta, later_narrowed = _topic_delta(messages, topic, held_after_w, visible, reader, through=None)
    else:
        later_delta, later_narrowed = [], set()
    return {
        "window_end": window_end,
        "msgs_w": msgs_w,
        "by_id_w": by_id_w,
        "roots_w": roots_w,
        "held": held,
        "ever_delivered": ever_delivered,
        "needs_refresh": needs_refresh,
        "delta_w": delta_w,
        "narrowed_w": narrowed_w,
        "later_delta": later_delta,
        "later_narrowed": later_narrowed,
    }


def _pending_notice_event_ids(conn, payload):
    """Return unconsumed outbox NOTICE event_ids queued for this exact task and lease."""
    try:
        rows = conn.execute(
            """SELECT payload_json FROM outbox
               WHERE topic = ? AND consumed_at IS NULL
                 AND json_extract(payload_json, '$.run_id') = ?
                 AND json_extract(payload_json, '$.goal_version') = ?
                 AND json_extract(payload_json, '$.scope') = ?
                 AND json_extract(payload_json, '$.task_id') = ?
                 AND json_extract(payload_json, '$.lease_id') = ?""",
            (
                NOTICE,
                payload["run_id"],
                payload["goal_version"],
                payload["scope"],
                payload["task_id"],
                payload["lease_id"],
            ),
        ).fetchall()
    except sqlite3.OperationalError:
        return set()
    eids = set()
    for row in rows:
        try:
            doc = json.loads(row["payload_json"])
        except (TypeError, ValueError):
            continue
        if isinstance(doc, dict) and type(doc.get("event_id")) is int:
            eids.add(doc["event_id"])
    return eids


def _topic_delta(messages, topic, held_by_root, visible, reader, *, through=None):
    """Project global Goal messages up to `through`, diff against `held_by_root`, then filter to `topic`."""
    msgs_h = [m for m in messages if m["event_id"] <= through] if through is not None else list(messages)
    by_id = {m["hint_id"]: m for m in msgs_h}
    roots = _chain_roots(msgs_h)
    _, eff_h_all = _effective_view(msgs_h, visible, reader, roots=roots)
    eff_h_topic = {root: entry for root, entry in eff_h_all.items() if entry["topic"] == topic}
    head_eid = through if through is not None else max((m["event_id"] for m in msgs_h), default=0)
    return _diff_views(
        msgs_h,
        held_by_root,
        eff_h_topic,
        visible,
        reader,
        head_event_id=head_eid,
        by_id=by_id,
        roots=roots,
    )


def _project(messages, visible, cursor, reader=None, replay=False, *, fold_cross_topic=False):
    """Present effective interpretations (replay) or per-chain diff from `cursor` to head."""
    if replay:
        entries, _ = _effective_view(messages, visible, reader, fold_cross_topic=fold_cross_topic)
        if cursor > 0:
            return [e for e in entries if e["event_id"] > cursor]
        return entries
    by_id = {m["hint_id"]: m for m in messages}
    roots = _chain_roots(messages)
    msgs_c = [m for m in messages if m["event_id"] <= cursor]
    _, eff_c = _effective_view(msgs_c, visible, reader, fold_cross_topic=fold_cross_topic)
    held_by_root = {roots[entry["hint_id"]]: by_id[entry["hint_id"]] for entry in eff_c.values()}
    _, eff_h = _effective_view(messages, visible, reader, fold_cross_topic=fold_cross_topic, roots=roots)
    head_eid = max((m["event_id"] for m in messages), default=cursor)
    delta, _ = _diff_views(
        messages,
        held_by_root,
        eff_h,
        visible,
        reader,
        head_event_id=head_eid,
        by_id=by_id,
        roots=roots,
    )
    return delta


def _permitted_parent(messages, hint_id, visible):
    found = next((m for m in messages if m["hint_id"] == hint_id), None)
    if found is None or not set(found["visibility_refs"]) <= visible:
        raise ScopeDenied("The parent hint is unavailable in this researcher's Goal and material scope")
    return found


def visible_refs(conn, member):
    from . import v62_modules
    return set(v62_modules.visible_refs(conn,member))


def _available(messages, visible):
    return sorted({m["topic"] for m in _project(messages,visible,0,replay=True)})


def _originals(conn, run_id, refs):
    if not refs:
        return []
    marks = ",".join("?" for ref in refs)
    # Use only recorded source metadata; reading a topic never parses a paper or reruns a Job.
    rows = conn.execute(f"""SELECT a.artifact_ref,a.sha256,a.kind,a.job_id,
        json_extract(s.provenance_json,'$.parsing.publication_identifiers') AS publications
        FROM artifacts a LEFT JOIN sources s ON s.blob_artifact_ref=a.artifact_ref
          AND s.namespace=? AND s.blob_sha256=a.sha256
        WHERE a.artifact_ref IN ({marks}) ORDER BY a.artifact_ref""", (run_id,*refs))
    found = {}
    for row in rows:
        key = row["artifact_ref"]
        item = found.setdefault(key,{k:row[k] for k in ("artifact_ref","sha256","kind","job_id") if row[k]})
        if row["publications"]:
            item["publication_identifiers"] = sorted(set(item.get("publication_identifiers",[]))
                                                     | set(json.loads(row["publications"])))
    return list(found.values())


def _historical_goal_authorized(conn, run_id, goal_version, *, context_ref=None):
    """Authorize a historical snapshot read against frozen contexts (survives later Goal increments)."""
    if context_ref is not None:
        ctx_row = conn.execute(
            "SELECT snapshot_json FROM research_contexts WHERE context_ref=? AND run_id=?",
            (context_ref, run_id),
        ).fetchone()
        if not ctx_row or not ctx_row["snapshot_json"]:
            return None
        try:
            snap = json.loads(ctx_row["snapshot_json"])
        except (TypeError, ValueError):
            return None
        if not isinstance(snap, dict) or snap.get("goal_version") != goal_version:
            return None
        task_row = conn.execute(
            "SELECT visible_refs_json FROM v6_decision_tasks WHERE run_id=? AND context_ref=? LIMIT 1",
            (run_id, context_ref),
        ).fetchone()
        if task_row and task_row["visible_refs_json"]:
            try:
                return set(json.loads(task_row["visible_refs_json"]))
            except (TypeError, ValueError):
                pass
        refs = snap.get("evidence_refs")
        return set(refs) if isinstance(refs, list) else set()
    if conn.execute(
        "SELECT 1 FROM v6_goals WHERE run_id=? AND goal_version=?",
        (run_id, goal_version),
    ).fetchone():
        return True
    if conn.execute(
        "SELECT 1 FROM v6_decision_tasks WHERE run_id=? AND goal_version=? LIMIT 1",
        (run_id, goal_version),
    ).fetchone():
        return True
    if conn.execute(
        "SELECT 1 FROM research_contexts WHERE run_id=? AND json_extract(snapshot_json,'$.goal_version')=? LIMIT 1",
        (run_id, goal_version),
    ).fetchone():
        return True
    return None


def lead_preview_page(
    conn,
    run_id,
    goal_version,
    visible_refs,
    *,
    snapshot_head_seq=None,
    before_event=None,
    topic=None,
    require_open=None,
    context_ref=None,
):
    """Project all Goal topics as of snapshot upper bound H, then filter by topic and page bound P."""
    from . import v62_sources

    committed_head = v62_sources.head_seq(conn, run_id)
    if snapshot_head_seq is None:
        resolved_head = committed_head
    else:
        if type(snapshot_head_seq) is not int or snapshot_head_seq < 0 or snapshot_head_seq > committed_head:
            raise SchemaInvalid(
                f"snapshot_head_seq {snapshot_head_seq!r} exceeds committed event head {committed_head}",
                details={
                    "reason": "future_snapshot_head_seq",
                    "snapshot_head_seq": snapshot_head_seq,
                    "committed_head_seq": committed_head,
                },
            )
        resolved_head = snapshot_head_seq

    if require_open is None:
        require_open = snapshot_head_seq is None
    effective_visible = set(visible_refs)
    if require_open:
        if not conn.execute(
            "SELECT 1 FROM v6_goals WHERE run_id=? AND goal_version=? AND status='OPEN'",
            (run_id, goal_version),
        ).fetchone():
            return {
                "findings": [],
                "snapshot_head_seq": resolved_head,
                "before_topic_event": None,
                "has_more": False,
                "topic": topic,
            }
    else:
        auth = _historical_goal_authorized(conn, run_id, goal_version, context_ref=context_ref)
        if auth is None:
            return {
                "findings": [],
                "snapshot_head_seq": resolved_head,
                "before_topic_event": None,
                "has_more": False,
                "topic": topic,
            }
        if isinstance(auth, set):
            effective_visible = effective_visible & auth

    # Always project all topics of the Goal up to H first so cross-topic parent chains,
    # corrections, withdrawals and visibility rules settle before topic/page slicing.
    messages = [m for m in _messages(conn, run_id, goal_version, None) if m["event_id"] <= resolved_head]
    findings = _project(messages, effective_visible, 0, replay=True, fold_cross_topic=(topic is None))
    if topic is not None:
        findings = [m for m in findings if m["topic"] == topic]
    if before_event is not None:
        findings = [m for m in findings if m["event_id"] < before_event]
    has_more = len(findings) > PAGE_SIZE
    page = findings[-PAGE_SIZE:]
    oldest = page[0]["event_id"] if page else None
    return {
        "findings": page,
        "snapshot_head_seq": resolved_head,
        "before_topic_event": oldest,
        "has_more": has_more,
        "topic": topic,
    }


def lead_preview(
    conn,
    run_id,
    goal_version,
    visible_refs,
    *,
    snapshot_head_seq=None,
    before_event=None,
    topic=None,
    require_open=None,
    context_ref=None,
):
    """Current or snapshot-pinned author interpretations, independent origins and cited materials."""
    return lead_preview_page(
        conn,
        run_id,
        goal_version,
        visible_refs,
        snapshot_head_seq=snapshot_head_seq,
        before_event=before_event,
        topic=topic,
        require_open=require_open,
        context_ref=context_ref,
    )["findings"]


def _page(conn, member, topic, sub, messages, visible, *, consume):
    reader = member["scope"]
    batch = sub.get("batch")
    state = _reader_topic_state(conn, member, messages, topic, sub, visible)
    window_end = state["window_end"]
    if batch is not None:
        batch_start = batch["start_cursor"]
        batch_end = batch["end_cursor"]
        replay = bool(batch.get("replay", False))
    elif sub["cursor"] < sub["high_water"]:
        batch_start = sub["cursor"]
        batch_end = sub["high_water"]
        replay = True
    else:
        batch_start = sub["cursor"]
        max_all = max((m["event_id"] for m in messages), default=0)
        batch_end = max(sub["cursor"], max_all)
        replay = False
    msgs_h = state["msgs_w"]
    by_id_h = state["by_id_w"]
    roots_h = state["roots_w"]
    held = state["held"]
    remaining = state["delta_w"]
    more = len(remaining) > PAGE_SIZE
    entries = remaining[:PAGE_SIZE]
    new_held = _apply_entries(held, entries, by_id_h, roots_h)
    new_active_ids = sorted(m["hint_id"] for m in new_held.values())
    cleared_ids = sorted({
        entry["replaces"]
        for entry in entries
        if entry.get("action") in ("withdrawn", "retract") and isinstance(entry.get("replaces"), str)
    })
    old_active_ids = sorted(sub["active_hints"]) if sub["active_hints"] is not None else None
    if more:
        last_eid = entries[-1]["event_id"]
        cursor = min(batch_end, last_eid) if replay else max(sub["cursor"], min(batch_end, last_eid))
        next_page_index = (batch["page_index"] + 1) if batch is not None else 1
        consumed_payload = {
            "topic": topic,
            "cursor": cursor,
            "active_hint_ids": new_active_ids,
            **({"cleared_hint_ids": cleared_ids} if cleared_ids else {}),
            "batch_start_cursor": batch_start,
            "batch_end_cursor": batch_end,
            "batch_page_index": next_page_index,
            "batch_replay": replay,
        }
    else:
        if entries or replay or batch is not None:
            cursor = max(batch_end, sub["cursor"])
        else:
            max_topic = max((m["event_id"] for m in msgs_h if m["topic"] == topic), default=sub["cursor"])
            cursor = max(max_topic, sub["cursor"])
        consumed_payload = {
            "topic": topic,
            "cursor": cursor,
            "active_hint_ids": new_active_ids,
            **({"cleared_hint_ids": cleared_ids} if cleared_ids else {}),
        }
    state_changed = (
        cursor != sub["cursor"]
        or batch is not None
        or more
        or old_active_ids is None
        or new_active_ids != old_active_ids
    )
    if consume and state_changed:
        _append(conn, "GX", member, CONSUMED, member["scope"], consumed_payload)
    if more:
        has_more = True
    elif window_end is not None:
        later_delta, _ = _topic_delta(messages, topic, new_held, visible, reader, through=None)
        has_more = bool(later_delta)
    else:
        has_more = False
    return {
        "topic": topic,
        "high_water": sub["high_water"],
        "cursor": cursor,
        "entries": entries,
        "has_more": has_more,
    }


def context(conn, member):
    if isolated(member):
        return {"research_topics":[],"available_research_topics":[]}
    messages = _messages(conn,member["run_id"],member["goal_version"])
    visible = visible_refs(conn,member)
    return {"available_research_topics":_available(messages,visible),
            "research_topics":[_page(conn,member,k,v,messages,visible,consume=True)
                               for k,v in _subscriptions(conn,member).items()]}


def check_receipt(conn, member, tool, answer, *, thread_id=None, turn_id=None, call_id=None):
    """Replayed native callbacks still obey the live material and blind-review scope.

    For historical `gx_task_context` delta receipts whose topic/peer fields were replaced by
    unchanged markers, reconstructs the exact call-time full view via `v6_native.reconstruct_context_packet`
    for validation against current authorization, then returns the original `answer` dict untouched
    (preserving `result_sha256`). Unverifiable delta markers fail closed with `ScopeDenied`.
    """
    from . import harness_policy, research_handoff, v6_native
    if (tool == research_handoff.HINT and "topic" in answer and "hint_id" in answer
            and harness_policy.current(conn,member["run_id"])):
        if isolated(member):
            raise ScopeDenied("Peer communication is outside the current independent assignment")
        sent = _messages(conn,member["run_id"],member["goal_version"],answer["topic"])
        _permitted_parent(sent,answer["hint_id"],visible_refs(conn,member))
        return answer

    view = answer
    if tool == "gx_task_context" and isinstance(answer, dict) and answer.get("context_mode") == "delta":
        _topic_peer_keys = ("research_topics", "available_research_topics", "peer_hints", "open_peers")
        has_marker = any(
            isinstance(answer.get(k), dict) and answer[k].get("unchanged") is True
            for k in _topic_peer_keys
        )
        if has_marker:
            if not (isinstance(thread_id, str) and thread_id and isinstance(call_id, str) and call_id):
                raise ScopeDenied("Cannot verify historical delta receipt against current module scope")
            reconstructed = v6_native.reconstruct_context_packet(conn, member["run_id"], thread_id, call_id)
            if not isinstance(reconstructed, dict):
                raise ScopeDenied("Cannot verify historical delta receipt against current module scope")
            view = reconstructed

    topic_receipt = "entries" in view and "topic" in view
    if not topic_receipt and "research_topics" not in view:
        return answer
    if isolated(member):
        if topic_receipt or any(view.get(key) for key in ("research_topics","available_research_topics","peer_hints","open_peers")):
            raise ScopeDenied("Peer communication is outside the current independent assignment")
        return answer
    visible = visible_refs(conn,member)
    messages = _messages(conn,member["run_id"],member["goal_version"])
    required = {m["hint_id"]: set(m["visibility_refs"]) for m in messages}
    subs = _subscriptions(conn, member)
    pages = [view] if topic_receipt else view["research_topics"]
    if not isinstance(pages, list):
        raise ScopeDenied("Cannot verify malformed topic receipt against current module scope")
    for page in pages:
        if not isinstance(page, dict) or not isinstance(page.get("entries"), list):
            raise ScopeDenied("Cannot verify malformed topic receipt against current module scope")
        topic_name = page.get("topic")
        sub = subs.get(topic_name) if isinstance(topic_name, str) else None
        delivered = set(sub["ever_delivered"]) if sub else set()
        if sub is not None and sub["active_hints"] is None and isinstance(topic_name, str):
            by_id = {m["hint_id"]: m for m in messages}
            roots = _chain_roots(messages)
            _, proven_ever, _ = _delivered_from_receipts(conn, member, topic_name, by_id, roots)
            delivered.update(proven_ever)
        for entry in page["entries"]:
            if not isinstance(entry, dict):
                raise ScopeDenied("Cannot verify malformed topic entry against current module scope")
            if (entry.get("action") == "withdrawn"
                    and set(entry) <= {"event_id", "topic", "action", "replaces"}
                    and isinstance(entry.get("replaces"), str)
                    and entry["replaces"] in required):
                if required[entry["replaces"]] <= visible or entry["replaces"] in delivered:
                    continue
                raise ScopeDenied("The original receipt contains material outside the current grant")
            hint = entry.get("hint_id",entry.get("replaces"))
            hints = [hint,*entry.get("forward_hint_ids",[])]
            if any(i not in required or not required[i] <= visible for i in hints):
                raise ScopeDenied("The original receipt contains material outside the current grant")
    if tool == "gx_task_context":
        inbox = research_handoff.inbox(conn,member["run_id"],member["scope"])
        peer_hints = view.get("peer_hints", [])
        if not isinstance(peer_hints, list) or any(hint not in inbox for hint in peer_hints):
            raise ScopeDenied("The original receipt contains a private peer hint")
        names = {m["topic"] for m in messages if set(m["visibility_refs"]) <= visible}
        avail_topics = view.get("available_research_topics", [])
        if not isinstance(avail_topics, list) or not set(avail_topics) <= names:
            raise ScopeDenied("The original receipt names a topic outside the current grant")
    return answer


def pending(conn, member, *, after=0):
    """A scoped wake can advance a researcher while its own independent Jobs are in flight."""
    if isolated(member):
        return False
    subs = _subscriptions(conn, member)
    if not subs:
        return False
    messages = _messages(conn, member["run_id"], member["goal_version"])
    visible = visible_refs(conn, member)
    for name, sub in subs.items():
        state = _reader_topic_state(conn, member, messages, name, sub, visible)
        if state["needs_refresh"]:
            return True
        if state["narrowed_w"] or state["later_narrowed"]:
            return True
        delta_w = state["delta_w"]
        later_delta = state["later_delta"]
        if delta_w and (after <= 0 or any(entry["event_id"] > after for entry in delta_w)):
            return True
        if later_delta and (after <= 0 or any(entry["event_id"] > after for entry in later_delta)):
            return True
    return False


def _wake(conn, sender, message):
    from . import v62_modules, v6_goal
    peers = conn.execute("""SELECT * FROM v62_modules WHERE run_id=? AND goal_version=?
        AND status='OPEN' AND scope!=?""",(sender["run_id"],sender["goal_version"],message["sender_scope"])).fetchall()
    messages = _messages(conn,sender["run_id"],sender["goal_version"])
    for peer in peers:
        sub = _subscriptions(conn,peer).get(message["topic"])
        if isolated(peer) or not sub:
            continue
        visible = visible_refs(conn, peer)
        state = _reader_topic_state(conn, peer, messages, message["topic"], sub, visible)
        real_eids = (
            _real_delta_event_ids(state["delta_w"], state["narrowed_w"])
            | _real_delta_event_ids(state["later_delta"], state["later_narrowed"])
        )
        if message["event_id"] not in real_eids:
            continue
        task = v62_modules._task(conn,peer)
        if not task or task["status"] not in v6_goal.ACTIVE_TASKS or not task["lease_id"]:
            continue   # The module tick uses the same unread cursor to schedule a fresh brief.
        key = f"{NOTICE}:{peer['module_instance_id']}:{message['hint_id']}"
        store.enqueue_outbox(conn,topic=NOTICE,idempotency_key=key,payload={
            "run_id":peer["run_id"], "goal_version":peer["goal_version"], "scope":peer["scope"],
            "task_id":task["task_id"], "lease_id":task["lease_id"], "event_id":message["event_id"]})


def notice_due(conn, payload):
    from . import v62_modules, v6_goal
    peer = conn.execute("""SELECT m.* FROM v62_modules m JOIN v6_goals g USING(run_id)
        WHERE m.run_id=? AND m.scope=? AND m.status='OPEN' AND g.status='OPEN'
        AND m.goal_version=g.goal_version AND m.goal_version=?""",
        (payload["run_id"], payload["scope"],payload["goal_version"])).fetchone()
    if not peer or isolated(peer):
        return False
    task = v62_modules._task(conn,peer)
    if not task or (task["task_id"],task["lease_id"]) != (payload["task_id"],payload["lease_id"]):
        return False
    if task["status"] not in v6_goal.ACTIVE_TASKS:
        return False
    # Coalesce wakes per active lease using actual unread state: only yield an older
    # notice to a strictly newer pending outbox notice for the same active lease (which
    # will re-check live unread state when processed, even if its own message was retracted).
    messages = _messages(conn, peer["run_id"], peer["goal_version"])
    visible = visible_refs(conn, peer)
    queued_eids = _pending_notice_event_ids(conn, payload)
    target_eid = payload["event_id"]
    subs = _subscriptions(conn, peer)
    states = {
        name: _reader_topic_state(conn, peer, messages, name, sub, visible)
        for name, sub in subs.items()
    }
    has_any_unread = any(
        st["delta_w"] or st["later_delta"] or st["narrowed_w"] or st["later_narrowed"] or st["needs_refresh"]
        for st in states.values()
    )
    if not has_any_unread:
        return False
    if target_eid in queued_eids:
        return not any(other > target_eid for other in queued_eids)
    if any(other > target_eid for other in queued_eids):
        return False
    # Fallback when outbox is bypassed/mocked: keep in-window fixed-batch notices independent
    # of out-of-window later events.
    for st in states.values():
        real_w = _real_delta_event_ids(st["delta_w"], st["narrowed_w"])
        real_later = _real_delta_event_ids(st["later_delta"], st["later_narrowed"])
        if target_eid in real_w:
            return not any(other > target_eid for other in real_w)
        if target_eid in real_later:
            return not any(other > target_eid for other in real_later)
    return False


def send(conn, member, args, native):
    from . import harness_policy, pi_materials
    if isolated(member):
        raise ScopeDenied("An isolated research assignment cannot exchange topic messages")
    topic, action = args.get("topic"), args.get("action")
    if not isinstance(topic,str) or not topic.strip() or len(topic) > 128 or topic.strip() != topic:
        raise SchemaInvalid("Use a nonempty research topic of up to 128 characters")
    choices = {"subscribe","publish","forward","correct","retract","history"}
    if not isinstance(action,str) or action not in choices:
        raise SchemaInvalid("Choose a research topic action: subscribe, publish, forward, correct, retract or history")
    visible = visible_refs(conn,member)
    all_messages = _messages(conn,member["run_id"],member["goal_version"])
    messages = [m for m in all_messages if m["topic"] == topic]
    if action == "history":
        parents = args.get("parent_hint_ids")
        if (set(args) != {"action","topic","parent_hint_ids"} or not isinstance(parents,list)
                or len(parents)!=1 or not isinstance(parents[0],str)):
            raise SchemaInvalid("Inspect one hint by its parent_hint_ids entry")
        target = _permitted_parent(messages,parents[0],visible)
        # Follow revision links, keeping separate interpretations of the same original distinct.
        chain = {target["hint_id"]}
        origin = target
        by_id = {m["hint_id"]:m for m in messages}
        while origin.get("replaces"):
            origin = by_id[origin["replaces"]]
            chain.add(origin["hint_id"])
        for message in messages:
            if message.get("replaces") in chain:
                chain.add(message["hint_id"])
        retired = _retired(all_messages)
        return {"topic":topic,"entries":[{**_view(m),"current":m["hint_id"] not in retired
                and m["action"] not in ("retract","withdrawn")} for m in messages if m["hint_id"] in chain
                and set(m["visibility_refs"]) <= visible]}
    if action == "subscribe":
        if set(args) != {"action","topic"}:
            raise SchemaInvalid("Topic subscriptions require action and topic")
        sub = _subscriptions(conn,member).get(topic)
        initial = sub is None
        if initial:
            high = conn.execute("SELECT coalesce(max(event_id),0) FROM events WHERE run_id=?",
                                (member["run_id"],)).fetchone()[0]
            sub = {
                "high_water": high,
                "cursor": 0,
                "active_hints": None,
                "ever_delivered": set(),
                "batch": None,
            }
            _append(conn,native["threadId"],member,SUBSCRIBE,member["scope"],{"topic":topic,"high_water":high})
        return _page(conn,member,topic,sub,all_messages,visible,consume=True)

    fields = {"action","topic","parent_hint_ids"}
    if action in ("publish","correct"):
        fields.update(("question","interpretation","source_refs"))
    if set(args)-fields:
        raise SchemaInvalid("Use question, interpretation and source_refs for original or corrected work; a forward or retraction names only its parent")
    for field in ("question","interpretation"):
        if field in args and (not isinstance(args[field],str) or not args[field].strip() or len(args[field])>600):
            raise SchemaInvalid("Provide a short nonempty research question or interpretation (up to 600 characters each)")
    parents, refs = args.get("parent_hint_ids",[]),args.get("source_refs",[])
    for field, values in (("parent_hint_ids",parents),("source_refs",refs)):
        if (not isinstance(values,list) or len(values)>8 or not all(isinstance(x,str) and x for x in values)
                or len(values)!=len(set(values))):
            raise SchemaInvalid(f"Use up to eight different references for {field}")
    if action in ("forward","correct","retract") and len(parents)!=1:
        raise SchemaInvalid("Forward, correct or retract one current hint")
    if action in ("publish","correct") and not any(args.get(k) for k in ("question","interpretation","source_refs")):
        raise SchemaInvalid("Provide an open question, an interpretation or an original evidence reference")
    if not set(refs) <= visible:
        raise ScopeDenied("Cited original is outside this researcher's materials")
    # Topics organize research subjects. Origin and disclosure follow the Goal and its material grants.
    combined = bool(parents) and harness_policy.current(conn,member["run_id"])
    if combined:
        messages = _messages(conn,member["run_id"],member["goal_version"])
    parent_messages = [_permitted_parent(messages,i,visible) for i in parents]
    retired = _retired(messages)
    if any(m["hint_id"] in retired or m["action"] in ("retract","withdrawn") for m in parent_messages):
        raise ScopeDenied("This parent has been withdrawn or replaced; inspect the current topic")
    replace = action in ("correct","retract")
    if replace and parent_messages[0]["sender_scope"] != member["scope"]:
        raise ScopeDenied("Only the author can correct or withdraw this hint")
    if replace and parent_messages[0]["topic"] != topic:
        raise ScopeDenied("Correct or retract this hint in its original topic")
    dependencies = set(refs) | (visible & pi_materials.private_originals(conn,member["run_id"]))
    for m in parent_messages:
        dependencies.update(m["visibility_refs"])
    hint = ids.new_id("team_message")
    roots = sorted({root for m in parent_messages for root in m["origin_hint_ids"]}) or [hint]
    original_refs = sorted(set(refs).union(*(m.get("original_source_refs",m["source_refs"]) for m in parent_messages)))
    message = {"hint_id":hint,"action":action,"sender_scope":member["scope"],"parent_hint_ids":parents,
               "origin_hint_id":roots[0] if len(roots)==1 else None,"origin_hint_ids":roots,
               "source_refs":refs,"original_source_refs":original_refs,
               "originals":_originals(conn,member["run_id"],original_refs),"question":args.get("question"),
               "interpretation":args.get("interpretation"),"visibility_refs":sorted(dependencies),
               "author":{k:native[k] for k in ("threadId","turnId","callId")}}
    cross_forward = action == "forward" and parent_messages[0]["topic"] != topic
    if cross_forward:
        parent = parent_messages[0]
        while parent["action"] == "forward" and not parent.get("forwarded_from_topic"):
            parent = _permitted_parent(messages,parent["parent_hint_ids"][0],visible)
        message.update(forwarded_from_topic=parent_messages[0]["topic"],
                       question=parent["question"],interpretation=parent["interpretation"])
    if replace:
        message["replaces"]=parents[0]
    eid = _append(conn,native["threadId"],member,MESSAGE,topic,message)
    if action != "forward" or cross_forward:
        _wake(conn,member,{**message,"topic":topic,"event_id":eid})
    if replace and combined:
        _withdraw_dependents(conn, member, messages, message, retired)
    return {"topic":topic,"hint_id":hint,"event_id":eid,"origin_hint_ids":roots,"parent_hint_ids":parents}


def _withdraw_dependents(conn, member, messages, revision, previously_retired):
    """Record an addressable cursor update in each affected reader's original topic."""
    affected = _retired([*messages, revision]) - previously_retired - {revision["replaces"]}
    for prior in messages:
        if prior["hint_id"] not in affected or prior["action"] in ("retract", "withdrawn"):
            continue
        if prior["action"] == "forward" and not prior.get("forwarded_from_topic"):
            continue  # Already folded into the original entry.
        # Do not identify the upstream correction; it can have a narrower audience.
        cancellation = {"hint_id":ids.new_id("team_message"), "action":"withdrawn", "sender_scope":"GX",
                        "parent_hint_ids":[prior["hint_id"]], "replaces":prior["hint_id"],
                        "origin_hint_id":prior["origin_hint_id"], "origin_hint_ids":prior["origin_hint_ids"],
                        "visibility_refs":prior["visibility_refs"], "source_refs":[], "original_source_refs":[],
                        "question":None, "interpretation":None, "author":{"kind":"GX"}}
        topic = prior["topic"]
        eid = _append(conn,"GX",member,MESSAGE,topic,cancellation)
        _wake(conn,member,{**cancellation, "topic":topic, "event_id":eid})
