"""Codex turn delivery, durable receipts and GX budget settlement."""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
import time
import uuid

from .. import budgets
from ..domain import clock, machines
from ..errors import (BudgetExceeded, HoldActive, IdempotencyConflict, LeaseExpired,
                      OutcomeUnknown, SchemaInvalid, ScopeDenied)
from ..hostobs.app_server_client import AppServerResponseError
from ..persistence import store
from . import activity, meter_limits, metering, research_window, response_attribution, team_admission, waits
from .profiles import CODEX_VERSION

ACTOR = "p0-root"
TERMINAL = frozenset({"completed", "failed", "interrupted"})


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _idle_refusal(error, method):
    return (error.message == f"no active turn to {method}"
            or (error.message.startswith("expected active turn id ") and " but found " in error.message))


def _token_count(value):
    return value if type(value) is int and value >= 0 else None


@dataclass
class _LiveReceipts:
    responses: dict = field(default_factory=dict)
    responses_at_snapshot: int = 0
    unpaired_snapshot: bool = False
    latest_total: int | None = None
    repeated_total: bool = False
    cancelled_submit_after: int | None = None

    def snapshot(self, total):
        # The pinned host can emit an unchanged count after receiving rate limits
        # for an interrupted request whose final provider usage never arrived.
        if self.responses_at_snapshot == len(self.responses):
            self.unpaired_snapshot = True
        self.responses_at_snapshot = len(self.responses)
        if self.latest_total is not None and total <= self.latest_total:
            self.repeated_total = True
        self.latest_total = total


def _queued_message(item):
    return (item.get("type") == "function_call" and item.get("namespace") == "collaboration"
            and item.get("name") == "send_message" and item.get("call_id"))


def _stored_child_session(thread, meter):
    # In 0.169.0 a stored, unloaded Thread summary uses its own id as the
    # sessionId. The session_meta of that exact official path retains the
    # original root session and spawn parent.
    if (thread.get("sessionId") != meter["child_id"] or (thread.get("status") or {}).get("type") != "notLoaded"
            or thread.get("cliVersion") != CODEX_VERSION or not thread.get("path")):
        return False
    try:
        with Path(thread["path"]).open("rb") as stream:
            header = json.loads(stream.readline())
        metadata = header["payload"]
        from .pool_threads import native_id
        spawn = metadata["source"]["subagent"]["thread_spawn"]
        return (header["type"] == "session_meta" and metadata["cli_version"] == CODEX_VERSION
                and metadata["id"] == native_id(meter["child_id"]) and metadata["session_id"] == native_id(meter["root_id"])
                and metadata["parent_thread_id"] == spawn["parent_thread_id"] == native_id(meter["parent_id"])
                and metadata.get("forked_from_id") == native_id(thread.get("forkedFromId")))
    except (OSError, ValueError, TypeError, KeyError):
        return False


def _cancelled_history_call(payload, thread_id, turn_id, call_id):
    item = payload.get("item") or {}
    return ((payload.get("thread_id"), payload.get("turn_id")) == (thread_id, turn_id)
            and item.get("type") == "DynamicToolCall" and item.get("tool") in response_attribution.FINAL_TOOLS
            and item.get("namespace") == "gx" and item.get("id") == call_id
            and item.get("status") == "failed" and item.get("success") is False and item.get("content_items") == []
            and item.get("error") == "dynamic tool call was cancelled before receiving a response")


def _terminal_history_marker(entry_type, kind, payload, thread_id, turn_id, call_id):
    # An interrupted direct submit can end between the scoped TokenUsageRecord and
    # its later TokenCount notification. Only these host bookkeeping records may
    # sit between that final response and the exact abort when the mirror is absent.
    if kind == "thread_goal_updated":
        return payload.get("threadId") == thread_id and (payload.get("goal") or {}).get("threadId") == thread_id
    if kind == "item_completed":
        return _cancelled_history_call(payload, thread_id, turn_id, call_id)
    metadata = payload.get("internal_chat_message_metadata_passthrough") or {}
    return (entry_type == "response_item" and payload.get("type") == "message" and payload.get("role") == "user"
            and metadata.get("turn_id") == turn_id and metadata.get("content_item_kinds") == ["generic.turn_aborted"])


def _recorded_usage(path, thread_id, turn_id, session_id, owner_turn, start, *, terminal_call=None, prior=None):
    """Corroborate a cold 0.169.0 snapshot with its exact official response records.

    A completed response emits a TokenCount even if its provider omitted usage.
    In that case Codex repeats the last cumulative value without a new
    TokenUsageRecord. Never turn this intermediate snapshot into a final bill.
    """
    from .pool_threads import native_id
    thread_id, session_id = native_id(thread_id), native_id(session_id)
    with path.open("rb") as stream:
        header = json.loads(stream.readline())
        if header.get("type") != "session_meta" or header["payload"].get("id") != thread_id:
            return None
        strict = terminal_call is not None
        if strict and (header["payload"].get("session_id") != session_id
                       or header["payload"].get("cli_version") != CODEX_VERSION or prior is None):
            return None
        if start:
            stream.seek(start)
        capture = False
        receipts = {}
        final_submit = False
        final_response_id = None
        unmirrored_submit = False
        cancelled = False
        reported_thread_total = None
        last_tokens = None
        cost = 0
        cumulative = None
        awaiting_count = False
        messages = set()
        for line in stream:
            entry = json.loads(line)
            payload = entry.get("payload") or {}
            entry_type = entry.get("type")
            kind = payload.get("type") if entry_type == "event_msg" else None
            if unmirrored_submit and entry_type != "token_usage_record" and kind not in ("turn_aborted", "token_count"):
                unmirrored_submit = final_response_id is not None and _terminal_history_marker(
                    entry_type, kind, payload, thread_id, turn_id, terminal_call)
            if kind in ("task_started", "turn_started"):
                if capture:
                    return None
                capture = payload.get("turn_id") == turn_id
                if capture and payload.get("root_turn_id") != owner_turn:
                    return None
            elif not capture:
                continue
            elif entry.get("type") == "response_item":
                if (strict and thread_id == session_id and payload.get("type") == "function_call"
                        and payload.get("namespace") == "gx" and payload.get("name") in response_attribution.FINAL_TOOLS
                        and payload.get("call_id") == terminal_call):
                    metadata = payload.get("internal_chat_message_metadata_passthrough") or {}
                    unmirrored_submit = not final_submit and metadata.get("turn_id") == turn_id
                    final_submit = True
                if call_id := _queued_message(payload):
                    messages.add(call_id)
            elif kind == "item_completed" and strict and thread_id == session_id:
                if final_submit and final_response_id and _cancelled_history_call(payload, thread_id, turn_id, terminal_call):
                    cancelled = True
            elif entry.get("type") == "token_usage_record":
                response_id = payload.get("response_id")
                tokens = _token_count((payload.get("usage") or {}).get("total_tokens"))
                if (awaiting_count or not response_id or response_id in receipts or tokens is None or
                        (payload.get("thread_id"), payload.get("turn_id"), payload.get("session_id"),
                         payload.get("root_turn_id")) != (thread_id, turn_id, session_id, owner_turn)):
                    return None
                if not isinstance(response_id, str) or (strict and final_response_id is not None):
                    return None
                receipts[response_id] = last_tokens = tokens
                if final_submit:
                    final_response_id = response_id
                cost += tokens
                if strict:
                    reported_thread_total = _token_count((payload.get("thread_token_usage") or {}).get("total_tokens"))
                    if reported_thread_total != prior + cost:
                        return None
                if (payload.get("turn_token_usage") or {}).get("total_tokens") != cost:
                    return None
                awaiting_count = True
            elif kind == "token_count":
                info = payload.get("info") or {}
                cumulative = _token_count((info.get("total_token_usage") or {}).get("total_tokens"))
                if not awaiting_count or cumulative is None:
                    return None
                if strict and (cumulative != reported_thread_total or
                        _token_count((info.get("last_token_usage") or {}).get("total_tokens")) != last_tokens):
                    return None
                awaiting_count = False
            elif kind in ("task_complete", "turn_complete", "turn_aborted"):
                # The cold root stopped while its committed direct call was awaiting a
                # reply. A completed child instead supplies its own terminal boundary.
                if strict and (payload.get("root_turn_id") != owner_turn or
                        (thread_id == session_id and (not cancelled or kind != "turn_aborted")) or
                        (thread_id != session_id and kind == "turn_aborted")):
                    return None
                if payload.get("turn_id") == turn_id and receipts:
                    if not awaiting_count and cumulative is not None:
                        return cost, cumulative, stream.tell(), messages, receipts
                    if unmirrored_submit and cancelled and kind == "turn_aborted" and payload.get("reason") == "interrupted":
                        return cost, reported_thread_total, stream.tell(), messages, receipts
                return None
    return None


def delivery_telemetry_rows(
    conn,
    run_id: str,
    *,
    event_id: str | None = None,
    task_id: str | None = None,
    scope: str | None = None,
) -> list[dict]:
    """Read confirmed/unknown out-of-band capability delivery telemetry recorded for a Run."""
    rows = conn.execute(
        "SELECT event_id AS seq, subject_id, actor, payload_json, ts FROM events "
        "WHERE run_id=? AND kind='gx.native_input.delivery_telemetry' ORDER BY event_id ASC",
        (run_id,),
    ).fetchall()
    out = []
    for r in rows:
        payload = store.loads(r, "payload_json")
        if not isinstance(payload, dict):
            continue
        if event_id is not None and payload.get("event_id") != event_id:
            continue
        if task_id is not None and payload.get("task_id") != task_id:
            continue
        if scope is not None and payload.get("scope") != scope:
            continue
        out.append({"seq": r["seq"], "ts": r["ts"], **payload})
    return out


class RootDelivery:
    def __init__(self, roots):
        self.roots = roots
        self.conn = roots.conn
        self.run_id = roots.run_id
        self.window = research_window.for_run(self.conn, self.run_id)
        self.attribution = response_attribution.Attribution(self.conn, self.run_id)
        self._verify_after = {}
        self._live = {}
        self.main_terminal_items = {}
        self._paths = {}
        self._read_at = {}
        self._checked = {}
        self._queued_messages = set()
        self._cancelled_products = {}
        self._live_suppressed_terminals = {}
        self._live_cancelled_terminals = {}
        self._live_terminal_completed = set()
        self.live_terminal_confirm_enabled = (
            os.environ.get("GX_P0_LIVE_TERMINAL_CONFIRM", "1").strip().lower() not in ("0", "false", "no", "off")
        )
        self._archive_seen = {}
        self._recovered_parent_turns = set()

    def record_live_suppressed_terminal(self, thread_id, turn_id, call_id):
        """Record an in-memory witness for a live suppressed GX_ACCEPTED FINAL_TOOLS reply."""
        if thread_id and turn_id and call_id:
            self._live_suppressed_terminals[(thread_id, turn_id)] = call_id

    def forget_pool(self, pool_id):
        """Clear connection-scoped live terminal witnesses for a disconnected pool."""
        def _belongs(tid):
            pid = self.roots.pool_for_thread(tid)
            return pid == pool_id or pid is None

        for mapping in (
            self._live_suppressed_terminals,
            self._live_cancelled_terminals,
            self._cancelled_products,
            self._live,
        ):
            for key in tuple(mapping):
                if _belongs(key[0]):
                    mapping.pop(key, None)
        for key in tuple(self._live_terminal_completed):
            if _belongs(key[0]):
                self._live_terminal_completed.discard(key)

    def _eligible_live_terminal_call(self, thread_id, turn_id):
        if not self.live_terminal_confirm_enabled:
            return None
        key = (thread_id, turn_id)
        if key not in self._live_terminal_completed:
            return None
        cand = self._live_cancelled_terminals.get(key)
        if cand and cand == self._live_suppressed_terminals.get(key) and self._terminal_call(thread_id, turn_id) == cand:
            return cand
        return None

    def _queued(self, sender, turn_id, owner_turn, call_id):
        self._queued_messages.add((sender, turn_id, call_id))
        self.conn.execute("UPDATE p0_native_child_meters SET awaiting_turn=0 WHERE run_id=? "
                          "AND parent_id=? AND owner_turn=? AND awaiting_call_id=?",
                          (self.run_id, sender, owner_turn, call_id))

    def _evidence(self, method, params, thread_id, turn_id):
        key = (thread_id, turn_id)
        if method == "turn/started":
            metering.observe_legacy_host_start(self.conn, self.run_id, thread_id, turn_id)
            self.attribution.start(thread_id, turn_id)
            self._live.setdefault(key, _LiveReceipts())
        elif method == "rawResponseItem/completed":
            self.attribution.item(thread_id, turn_id, params.get("item") or {})
            if call_id := _queued_message(params.get("item") or {}):
                owner = self.conn.execute("SELECT owner_turn FROM p0_native_child_usage WHERE child_id=? AND turn_id=?",
                                          key).fetchone()
                self._queued(thread_id, turn_id, owner["owner_turn"] if owner else turn_id, call_id)
        elif method == "rawResponse/completed":
            rid = params.get("responseId")
            tokens = _token_count((params.get("usage") or {}).get("totalTokens"))
            with store.transaction(
                self.conn, transaction_owner="Usage", operation="record_response", run_id=self.run_id,
            ):
                changed = metering.response(self.conn,thread_id,turn_id,rid,tokens)
                owner = self.conn.execute("SELECT root_id,metadata_verified FROM p0_native_child_meters WHERE child_id=?",
                                          (thread_id,)).fetchone()
                self.attribution.completed(owner["root_id"] if owner else thread_id, thread_id, turn_id, params)
                if changed and tokens is not None and metering.late_response(self.conn, thread_id, turn_id, child=bool(owner)):
                    if owner:
                        metering.recover_late_response_cost(self.conn, thread_id, turn_id, child=True)
                        scope = self.conn.execute("SELECT owner_turn FROM p0_native_child_usage WHERE child_id=? AND turn_id=?",
                                                  (thread_id, turn_id)).fetchone()
                        self._settle(owner["root_id"], scope[0])
                    else:
                        self._settle(thread_id, turn_id)
                if not owner or owner["metadata_verified"]:
                    meter_limits.check(self.conn,self.run_id,owner["root_id"] if owner else thread_id)
            if key not in self._live:
                return
            receipts = self._live[key].responses
            if not rid:
                receipts[rid] = None
            elif rid not in receipts or receipts[rid] is None:
                receipts[rid] = tokens
            elif tokens is not None and receipts[rid] != tokens:
                receipts[rid] = None

    def _live_end(self, thread_id, turn):
        self.attribution.end(thread_id, turn["id"])
        live = self._live.pop((thread_id, turn["id"]), None)
        if live is None:
            return None, 0
        if turn.get("status") != "completed" and live.unpaired_snapshot:
            return None, 1
        if live.responses and all(value is not None for value in live.responses.values()):
            return sum(live.responses.values()), 1
        return None, 1

    def attached(self, thread_id, thread):
        """Use the verified official resume response before consuming its queued snapshot."""
        if thread.get("id") != thread_id:
            raise OutcomeUnknown("Codex returned another thread for metering")
        if thread.get("path"):
            self._paths[thread_id] = Path(thread["path"])
            metering.remember_host_history(self.conn, self.run_id, thread_id, thread_id, thread)
        pending = self.conn.execute(
            "SELECT d.turn_id,d.state FROM p0_root_deliveries d LEFT JOIN budget_reservations r "
            "USING(reservation_ref) LEFT JOIN p0_meter_turns mt ON mt.reservation_ref=d.reservation_ref "
            "WHERE thread_id=? AND (r.status='HELD' OR d.state='sending' OR (r.status='RELEASED' AND EXISTS "
            "(SELECT 1 FROM p0_usage_releases x WHERE x.reservation_ref=r.reservation_ref AND x.confirmation_event_id IS NULL)) OR (mt.confidence='ESTIMATED' AND EXISTS "
            "(SELECT 1 FROM p0_root_terminals e WHERE e.thread_id=d.thread_id AND e.turn_id=d.turn_id)))",
            (thread_id,)).fetchall()
        from . import v623_exposure
        targets = {row["turn_id"] for row in pending} | v623_exposure.pending_reads(
            self.conn,self.run_id,thread_id,pool_id=self._pool(thread_id))
        with store.transaction(
            self.conn, transaction_owner="RootDelivery", operation="attach_thread", run_id=self.run_id,
        ):
            for turn in thread.get("turns", []):
                if turn["id"] in targets or None in targets:
                    self._history(thread_id, turn)

    def _pool(self, thread):
        resolver = getattr(self.roots, "pool_for_thread", None)
        return resolver(thread) if resolver else None

    def native_item(self, root, turn, item, *, pool_id=None, historical=False,
                    receipt_cursor=None, observation_id=None):
        from . import evidence_delivery
        if not root or item.get("type") not in ("collabAgentToolCall", "agent_message"):
            return
        if historical:
            # A reusable Lead thread may already be working on another task.
            owning = self.conn.execute("""SELECT json_extract(e.payload_json,'$.task_id') FROM p0_root_deliveries d
                JOIN events e ON e.run_id=d.run_id AND e.subject_kind='native_input'
                  AND e.subject_id=d.event_id AND e.kind='gx.native_input.assigned' AND e.actor=d.thread_id
                WHERE d.run_id=? AND d.thread_id=? AND d.turn_id=? AND d.state='acknowledged' AND d.method='turn/start'
                UNION SELECT task_id FROM v6_decisions WHERE run_id=? AND thread_id=? AND turn_id=?""",
                (self.run_id,root["thread_id"],turn)*2).fetchall()
            root = {**root, "task_id": owning[0][0] if len(owning)==1 else None}
        if root.get("task_id"):
            scope = self.conn.execute("SELECT scope FROM v6_decision_tasks WHERE run_id=? AND task_id=?",
                                      (self.run_id,root["task_id"])).fetchone()
            root = {**root, "module_instance_id": scope[0][7:] if scope and scope[0].startswith("module:") else None}
        with store.transaction(self.conn, transaction_owner="RootDelivery",
                               operation="received_agent_message", run_id=self.run_id):
            evidence_delivery.record_native_message(self.conn, root, turn, item,
                pool_id=pool_id, historical=historical,
                receipt_cursor=receipt_cursor, observation_id=observation_id)

    def _archive_messages(self, thread_id, pool_id):
        """Recover inbound messages from this parent's authorized local Codex history."""
        from ..hostobs import codex_dispatch, codex_opaque_dispatch
        from ..errors import GxError
        from .pool_threads import native_id
        import sqlite3
        home = getattr(self.roots, "_pool_homes", {}).get(pool_id)
        root = self.roots._binding(thread_id)
        if not home or not root:
            return
        tid = native_id(thread_id)
        try:
            path = codex_opaque_dispatch._path(home, tid)
            info = path.stat()
            stamp = (info.st_ino, info.st_size, info.st_mtime_ns)
            if self._archive_seen.get((pool_id, tid)) == stamp:
                return
            for line, entry in codex_dispatch._own_rows(path, tid):
                item = entry["payload"]
                if entry["type"] != "response_item" or item.get("type") != "agent_message":
                    continue
                meta = item.get("internal_chat_message_metadata_passthrough") or {}
                turn = meta.get("turn_id")
                if not turn or not item.get("id"):
                    continue
                ts = entry.get("timestamp")
                cursor = self._history_cursor(ts)
                self.native_item(root, turn, self.roots._from_pool(pool_id, item),
                    pool_id=pool_id, historical=True, receipt_cursor=cursor,
                    observation_id=f"rollout:{turn}:{item['id']}")
            self._archive_seen[pool_id, tid] = stamp
        except (OSError, ValueError, sqlite3.OperationalError, GxError):
            # Remote and compacted histories may expose only the public turn status.
            return

    def _history_cursor(self, ts):
        from datetime import datetime, timezone
        if isinstance(ts, (float, int)):
            ts = datetime.fromtimestamp(ts / 1000, timezone.utc).isoformat(timespec="milliseconds")
        if not isinstance(ts, str):
            return None
        try:
            parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                return None
            stamp = parsed.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        except ValueError:
            return None
        # Equal millisecond stamps cannot establish relative order.
        return self.conn.execute("SELECT max(event_id) FROM events WHERE run_id=? AND ts<?",
                                 (self.run_id, stamp)).fetchone()[0]

    def _terminal_call(self, root, turn):
        row = self.conn.execute("SELECT call_id FROM p0_root_terminals WHERE thread_id=? AND turn_id=?",
                                (root, turn)).fetchone()
        return row[0] if row else None

    def _recorded(self, thread_id, turn_id, session_id, owner_turn, prior):
        path = self._paths.get(thread_id)
        if not path or not metering.rollout_diagnostics(self.conn,self.run_id):
            return None
        terminal_call = self._terminal_call(session_id, owner_turn)
        if terminal_call and prior is None:
            return None
        key = thread_id, turn_id
        try:
            stat = path.stat()
            stamp = (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size, terminal_call, prior)
            checked = self._checked.get(key)
            if checked and checked[0] == stamp:
                result = checked[1]
            else:
                offset = self._read_at.get(thread_id, 0)
                result = _recorded_usage(path, thread_id, turn_id, session_id, owner_turn, offset,
                                         terminal_call=terminal_call, prior=prior)
                if result is None and offset:
                    result = _recorded_usage(path, thread_id, turn_id, session_id, owner_turn, 0,
                                             terminal_call=terminal_call, prior=prior)
                self._checked[key] = stamp, result
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            # Remote, compressed, incomplete, rotated or older histories may
            # not expose the required records. Their original hold stays open.
            return None
        if result and terminal_call:
            observed = self.conn.execute("SELECT turn_id,response_id,tokens,conflicting FROM p0_meter_responses "
                "WHERE thread_id=? AND (turn_id=? OR response_id IN (SELECT value FROM json_each(?)))",
                (thread_id, turn_id, json.dumps(list(result[4]))))
            for receipt in observed:
                if (receipt["turn_id"] != turn_id or receipt["conflicting"] or receipt["response_id"] not in result[4] or
                        (receipt["tokens"] is not None and result[4][receipt["response_id"]] != receipt["tokens"])):
                    return None
        if result and (prior is None or result[1] - prior == result[0]):
            for call_id in result[3]:
                self._queued(thread_id, turn_id, owner_turn, call_id)
            self._read_at[thread_id] = result[2]
            result = result[:2]
        else:
            result = None
        return result

    def _history(self, thread_id, turn):
        tid = turn["id"]
        if turn.get("itemsView") == "full":
            for item in turn.get("items", []):
                self.observe_descendant("item/completed", {"threadId": thread_id, "turnId": tid, "item": item})
                self._arrived(thread_id, tid, item)
            known = True
        else:
            known = False
        if turn.get("status") in TERMINAL:
            self._terminal(thread_id, turn, children_known=int(known), live_event=False)

    def _get(self, event_id):
        return self.conn.execute("SELECT * FROM p0_root_deliveries WHERE run_id=? AND event_id=?",
                                 (self.run_id, event_id)).fetchone()

    def active(self, thread_id):
        try:
            thread = self.roots._request("thread/read", {"threadId": thread_id})["thread"]
        except AppServerResponseError as exc:
            # A live, freshly created root can have a zero-byte rollout until it receives
            # its first input. GX knows whether any input was sent on this connection.
            known_empty = (exc.code == -32603 and exc.message.startswith("failed to read thread:")
                           and exc.message.endswith(" is empty") and ": rollout at " in exc.message
                           and thread_id in exc.message and thread_id in self.roots.loaded
                           and self.roots._binding(thread_id) and thread_id not in self.roots.active_turns)
            if known_empty and not self.conn.execute(
                    "SELECT 1 FROM p0_root_deliveries WHERE thread_id=? AND state<>'ready' UNION ALL "
                    "SELECT 1 FROM p0_root_turn_usage WHERE thread_id=? LIMIT 1", (thread_id,thread_id)).fetchone():
                return None
            raise
        if thread["id"] != thread_id:
            raise OutcomeUnknown("Codex returned a different thread")
        if thread.get("path"):
            self._paths[thread_id] = Path(thread["path"])
            metering.remember_host_history(self.conn, self.run_id, thread_id, thread_id, thread)
        status = thread["status"]["type"]
        if status == "idle":
            return None
        if status not in ("active", "systemError"):
            raise HoldActive(f"Codex thread is {status}, resume before delivery")
        page = self.roots._request("thread/turns/list", {"threadId": thread_id,
                                   "sortDirection": "desc", "itemsView": "notLoaded", "limit": 2})
        if status == "systemError":
            if activity.retryable_failed_thread(self.conn, self.roots._binding(thread_id), page["data"]):
                return None
            raise HoldActive("Codex thread is systemError, resume before delivery")
        turn = next((t for t in page["data"] if t["status"] == "inProgress"), None)
        if turn:
            return turn["id"]
        check = self.roots._request("thread/read", {"threadId": thread_id})["thread"]
        if check["id"] == thread_id and check["status"]["type"] == "idle":
            return None
        raise HoldActive("the active thread has not published a steerable turn ID")

    def _binding(self, thread_id, *, interrupt, human):
        binding = self.roots._binding(thread_id)
        if not binding or binding["run_id"] != self.run_id:
            raise ScopeDenied("only a bound root in this run may receive GX input")
        task_id = binding.get("task_id")
        if not task_id:
            if interrupt:
                raise ScopeDenied("a GX lease interruption requires its task root")
            return binding
        if human:
            raise ScopeDenied("human input must be delivered to the registered main thread")
        task = self.conn.execute("SELECT t.lease_id,t.attempt,t.status,r.status AS run_status FROM tasks t "
                                 "JOIN runs r ON r.run_id=t.run_id WHERE t.task_id=? AND t.run_id=?",
                                 (task_id, self.run_id)).fetchone()
        lease = self.conn.execute("SELECT released_at FROM leases WHERE lease_id=? AND task_id=?",
                                  (binding["lease_id"], task_id)).fetchone()
        current = (task and lease and lease["released_at"] is None and task["lease_id"] == binding["lease_id"]
                   and task["attempt"] == binding["attempt"] and task["status"] in ("CLAIMED", "RUNNING"))
        if interrupt:
            if current:
                raise ScopeDenied("commit the GX attempt fence before interrupting Codex")
        elif current:
            lease = store.validate_lease(self.conn, binding["lease_id"], task_id=task_id)
            if (lease["principal"] != thread_id or lease["attempt"] != binding["attempt"] or
                    task["run_status"] in ("PAUSED", *machines.terminal_states("run"))):
                raise ScopeDenied("GX no longer permits this root to execute its task")
        else:
            raise LeaseExpired("the root no longer holds the task attempt")
        return binding

    def _conversation_funding(self, run_ref, event_id):
        """A sealed Run has returned its allotment. PI readback can use its unused share."""
        sealed = self.conn.execute("""
            SELECT b.parent_ref,b.limits_json,b.spent_json FROM budgets b
            JOIN p0_workspace w ON w.budget_ref=b.parent_ref
            JOIN p0_workspace_runs member ON member.run_id=?
            JOIN budget_reservations f ON f.reservation_ref=?||b.budget_ref
            JOIN v6_goals g ON g.run_id=member.run_id
            JOIN p0_operator_messages m ON m.run_id=g.run_id AND ('human:'||m.message_id)=?
            WHERE b.budget_ref=? AND g.status='CLOSED' AND f.status<>?
              AND json_extract(m.action_json,'$.kind') IN ('text','proposal')
            """, (self.run_id, budgets.FUND_PREFIX, event_id, run_ref, budgets.HELD)).fetchone()
        if not sealed:
            return run_ref, None
        parent = sealed["parent_ref"]
        limits, spent = store.loads(sealed,"limits_json"), store.loads(sealed,"spent_json")
        # Prior conversation turns paid from the shared balance still count against the original Run.
        calls, tokens = self.conn.execute("""
            SELECT count(*),coalesce(sum(max(coalesce(d.observed_lower_bound,0),
                coalesce(d.settled_tokens,d.token_budget,0)
                + coalesce((SELECT sum(a.delta) FROM p0_meter_adjustments a
                             WHERE a.through_reservation=d.reservation_ref),0)
                + coalesce((SELECT sum(a.delta) FROM p0_meter_receipt_adjustments a
                             WHERE a.reservation_ref=d.reservation_ref),0))),0)
            FROM p0_meter_native_turns d WHERE d.run_id=? AND d.budget_ref=?
            """, (self.run_id, parent)).fetchone()
        remainder = {k: limits.get(k,0) - spent.get(k,0) - used
                     for k, used in (("tokens",tokens), ("api_calls",calls))}
        for key, available in remainder.items():
            if available < 1:
                raise BudgetExceeded("Archived Run has exhausted its conversation allowance",
                                     details={"key":key,"available":available,"reason":"budget_exhausted"})
        return parent, int(remainder["tokens"])

    def _reserve(self, thread_id, event_id, binding):
        # A retry gets a new thread as soon as its predecessor submits. That
        # predecessor can still be spending inside the already admitted turn.
        while True:
            pending = self.conn.execute(
                "SELECT d.thread_id,d.event_id,d.turn_id,d.reservation_ref,u.metering_reason FROM p0_root_deliveries d "
                "JOIN budget_reservations r USING(reservation_ref) LEFT JOIN p0_root_turn_usage u USING(thread_id,turn_id) "
                "WHERE d.run_id=? AND d.method='turn/start' AND r.status='HELD' AND d.thread_id IN "
                "(SELECT ? UNION ALL SELECT thread_id FROM p0_roots WHERE run_id=? AND task_id=? AND attempt<?) "
                "ORDER BY r.rowid LIMIT 1",
                (self.run_id, thread_id, self.run_id, binding.get("task_id"), binding.get("attempt"))).fetchone()
            if not pending:
                break
            if pending["reservation_ref"] and metering.settle_provisional_reservation(
                self.conn, self.run_id, pending["reservation_ref"], allow_pending_children=False
            ):
                continue
            details = {k: pending[k] for k in ("thread_id", "event_id", "turn_id", "metering_reason")}
            raise HoldActive("waiting for the preceding Codex turn's usage and descendants",
                             details={**details, "reason": "native_usage_pending"})
        previous = self.conn.execute("SELECT * FROM p0_meter_native_turns WHERE thread_id=? "
            "AND (budget_status='SETTLED' OR (budget_status='RELEASED' AND attribution='TURN')) "
            "ORDER BY sequence DESC LIMIT 1",(thread_id,)).fetchone()
        prev_end = metering.turn_root_endpoint(self.conn, previous) if previous else None
        if previous and previous["estimated_at"] is None and (
                previous["terminal_status"] is None or prev_end is None):
            raise HoldActive("the preceding charged turn lacks its cumulative baseline", details={
                "reason": "native_usage_pending", "thread_id": thread_id, "event_id": previous["event_id"],
                "turn_id": previous["turn_id"]})
        prior = prev_end if previous else 0
        if prior is None and previous["estimated_at"]:
            observed = self.conn.execute("SELECT observed_total FROM p0_meter_threads WHERE thread_id=?",
                                         (thread_id,)).fetchone()
            prior = (observed[0] if observed else None) or 0  # A provisional baseline; never an actual charge.
        # A completed host-created Turn can lie between two paid inputs. Its scoped
        # terminal high-water mark is the new baseline; its receipts stay unreserved.
        extra = metering.unreserved_root_turns(self.conn, thread_id)
        boundary = max((r["total_tokens"] for r in extra if r["terminal_status"] and r["total_tokens"] is not None),
                       default=None)
        if boundary is not None and (prior is None or boundary > prior):
            prior = boundary
        run_ref = budgets.budget_for(self.conn, run_id=self.run_id)
        ref = team_admission.team_funding(self.conn,self.run_id,binding.get("task_id"),run_ref)
        if binding.get("task_id"):
            from . import v6_native, v62_budget
            if v6_native.assigned(binding):
                ref = v62_budget.native_funding(self.conn, self.run_id, binding["task_id"], ref)
        conversation_tokens = None
        if not binding.get("task_id") and event_id.startswith("human:"):
            ref, conversation_tokens = self._conversation_funding(ref, event_id)
        risk_available = meter_limits.allowance(self.conn,self.run_id,ref,binding)
        # A module can draw native tokens from its Run without a local token ceiling.
        available = int(budgets.state(self.conn, ref)["available"].get("tokens", risk_available or 0))
        if risk_available is not None:
            available = min(available,risk_available)
        if conversation_tokens is not None:
            available = min(available,conversation_tokens)
        from . import v6_branch_budget
        available = v6_branch_budget.available_tokens(self.conn, self.run_id, binding, available)
        ceiling = self.roots.token_budget
        if ceiling is not None and (type(ceiling) is not int or ceiling <= 0):
            raise SchemaInvalid("the per-turn token allocation must be a positive integer")
        # Let the budget owner report *all* limiting lines, including API calls
        # and project-wide limits, even when no run tokens are currently free.
        tokens = max(1, available if ceiling is None else min(ceiling, available))
        while True:
            try:
                hold = budgets.reserve(self.conn, budget_ref=ref, subject_kind="native_turn", subject_id=event_id,
                                       amounts={"tokens": tokens, "api_calls": 1}, actor=ACTOR)
                if risk_available is not None and risk_available < 1:
                    # A funded leaf can have local units while sibling work ties up
                    # all of the workspace's real headroom. The admission savepoint rolls back this hold.
                    raise HoldActive("the shared native allowance is reserved by in-flight work",
                                     details={"reason":"budget_reserved","available":risk_available,"key":"tokens"})
                self.conn.execute("INSERT INTO p0_meter_turns(reservation_ref) VALUES(?)",(hold["reservation_ref"],))
                return hold["reservation_ref"], tokens, prior
            except BudgetExceeded as exc:
                # Use only an explicit positive smaller token allowance returned by the
                # budget owner, including a tighter project phase or Intent item.
                limits = exc.details.get("shortfalls") or ([exc.details] if "key" in exc.details else [])
                smaller = [int(line["available"]) for line in limits if line.get("key") == "tokens"
                           and 0 < int(line.get("available", 0)) < tokens]
                if smaller:
                    tokens = min(smaller)
                    continue
                if not limits:
                    raise
                details = {**exc.details, "shortfalls": limits}
                # Native admission can accept a smaller positive token allowance.
                # One token and one GX call must be possible on every limiting line.
                exhausted = next((line for line in limits if line.get("reserved", 0) <= 0
                                  or line.get("limit") is None or line["limit"] - line.get("spent", 0) < 1), None)
                local_team = self.conn.execute("SELECT team_id FROM p0_teams WHERE run_id=? AND budget_ref=?",
                                               (self.run_id,ref)).fetchone()
                if local_team and all("project_ref" not in line for line in limits):
                    raise HoldActive("the team's native budget has no available grant",details={
                        **details,"reason":"budget_reserved","team_id":local_team[0]}) from exc
                if exhausted is None:
                    raise HoldActive("native turn capacity is reserved by work in progress",
                                     details={**details, "reason": "budget_reserved"}) from exc
                message = (exc.message if len(limits) == 1 else
                           f"no admissible native turn remains under the {exhausted['key']} limit")
                raise BudgetExceeded(message, details={**details, "reason": "budget_exhausted",
                                                       "key": exhausted["key"]}) from exc

    def _prepare(self, thread_id, text, event_id, human, interrupt, client_id, active):
        with store.transaction(
            self.conn, transaction_owner="RootDelivery", operation="prepare_delivery", run_id=self.run_id,
        ):
            try:
                return self._try_prepare(thread_id, text, event_id, human, interrupt, client_id, active)
            except (BudgetExceeded, HoldActive) as exc:
                reason = exc.details.get("reason")
                reasons = {"budget_reserved":"budget","budget_exhausted":"budget","soft_budget":"budget",
                           "native_usage_pending":"metering","provider_backoff":"provider_backoff",
                           "team_capacity":"team_capacity","team_paused":"team_paused"}
                if reason not in reasons:
                    raise
                waits.begin_delivery(self.conn, thread_id, event_id,reasons[reason])
                denied = exc
        raise denied

    def _try_prepare(self, thread_id, text, event_id, human, interrupt, client_id, active):
        with store.transaction(
            self.conn, transaction_owner="RootDelivery", operation="reserve_delivery", run_id=self.run_id,
        ):
            row = self._get(event_id)
            if row:
                if (row["thread_id"], row["text_sha256"], row["client_id"], row["human"], row["interrupt"]) != (
                        thread_id, _digest(text), client_id, human, interrupt):
                    raise IdempotencyConflict("this event ID names another Codex delivery")
                if row["state"] != "ready":
                    return row, False
            if not interrupt:
                research_window.require_open(self.window)
                waits.prepare_delivery(self.conn, thread_id, event_id)
            binding = self._binding(thread_id, interrupt=interrupt, human=human)
            if not interrupt and binding.get("wait_job_id") and event_id != (
                    f"wake:{binding['lease_id']}:{binding['wait_job_id']}"):
                raise HoldActive("the worker is waiting for its original Job",details={"reason":"job_wait"})
            if self.conn.execute("SELECT 1 FROM p0_root_deliveries WHERE thread_id=? AND state='sending' "
                                 "AND event_id<>?", (thread_id, event_id)).fetchone() and not interrupt:
                raise HoldActive("another input to this thread still needs a delivery receipt")
            if human and active:
                raise HoldActive("a new operator message needs a distinct idle main-thread turn")
            if active and binding.get("task_id") and event_id.startswith("resume:"):
                raise HoldActive("the worker already has an active Codex turn")
            if not row:
                text_sha = _digest(text)
                self.conn.execute("INSERT INTO p0_root_deliveries(run_id,event_id,thread_id,client_id,text_sha256,"
                                  "human,interrupt,state) VALUES(?,?,?,?,?,?,?,'ready')",
                                  (self.run_id, event_id, thread_id, client_id, text_sha, human, interrupt))
                is_non_brief_event = (
                    str(event_id).startswith(("resume:", "wake:", "human:"))
                    or bool(human)
                    or bool(interrupt)
                )
                if not is_non_brief_event:
                    from . import v62_lead
                    pack_meta = v62_lead.measure_delivery_text(text)
                else:
                    pack_meta = None
                is_brief_delivery = bool(pack_meta is not None)
                if binding.get("task_id") and not interrupt and (not active or is_brief_delivery):
                    assign_payload = {
                        "task_id": binding["task_id"],
                        "pool_id": self._pool(thread_id),
                        "attempt": binding.get("attempt"),
                        "thread_id": thread_id,
                        "text_sha256": text_sha,
                        "is_brief_delivery": is_brief_delivery,
                    }
                    if pack_meta is not None:
                        assign_payload["scope"] = pack_meta["scope"]
                        assign_payload["pack_fold_state"] = pack_meta["fold_state"]
                        assign_payload["pack_combined_bytes"] = pack_meta["combined_bytes"]
                        if pack_meta.get("pack_omit_reason"):
                            assign_payload["pack_omit_reason"] = pack_meta["pack_omit_reason"]
                    store.append_event(self.conn, run_id=self.run_id, kind="gx.native_input.assigned",
                        subject_kind="native_input", subject_id=event_id, actor=thread_id,
                        payload=assign_payload)
            method = "turn/interrupt" if interrupt else "turn/steer" if active else "turn/start"
            if not interrupt:
                budgets.require_native_metering(self.conn, self.run_id)
            if method == "turn/start" or (method=="turn/steer" and event_id.startswith("wake:")):
                team_admission.require_capacity(self.conn,binding)
            ref, tokens, prior = self._reserve(thread_id, event_id, binding) if method == "turn/start" else (None, None, None)
            if method == "turn/start":
                activity.require_provider_capacity(self.conn,binding,event_id)
            state = "acknowledged" if interrupt and not active else "sending"
            self.conn.execute("UPDATE p0_root_deliveries SET method=?,target_turn=?,reservation_ref=?,token_budget=?,"
                              "prior_tokens=?,state=? WHERE run_id=? AND event_id=?",
                              (method, active, ref, tokens, prior, state, self.run_id, event_id))
            return self._get(event_id), True

    def _ack(self, event_id, turn_id):
        incoming = self._get(event_id)
        if incoming["state"] == "sending" and incoming["method"] == "turn/start":
            prior = self.conn.execute(
                "SELECT 1 FROM p0_root_deliveries WHERE thread_id=? AND turn_id=? AND method='turn/start' "
                "AND state='acknowledged' AND event_id<>?", (incoming["thread_id"], turn_id, event_id)).fetchone()
            if prior:
                # turn/start may steer when an independent client wins the idle race.
                budgets.release(self.conn, incoming["reservation_ref"], actor=ACTOR,
                                reason="Codex attached this input to an existing turn")
                self.conn.execute("UPDATE p0_root_deliveries SET method='turn/steer',reservation_ref=NULL,"
                                  "token_budget=NULL,prior_tokens=NULL WHERE run_id=? AND event_id=?",
                                  (self.run_id, event_id))
        self.conn.execute("UPDATE p0_root_deliveries SET state='acknowledged',turn_id=? "
                          "WHERE run_id=? AND event_id=? AND state='sending'", (turn_id, self.run_id, event_id))
        row = self._get(event_id)
        if row["turn_id"] != turn_id:
            raise OutcomeUnknown("Codex returned inconsistent turn receipts")
        binding = self.roots._binding(row["thread_id"])
        from . import v623_exposure
        v623_exposure.brief_ack(self.conn, binding, row)
        if row["method"] in ("turn/start", "turn/steer"):
            self._record_delivery_telemetry(row, binding, turn_id)
        if row["method"] == "turn/start" and binding:
            from . import seat_routing, v6_native
            if v6_native.assigned(binding) and (binding.get("brief") or "").startswith(v6_native.PREFIX):
                if _digest(binding["brief"]) == row["text_sha256"]:
                    brief = v6_native.brief(binding)
                    if brief.get("scope") == "run":
                        report_refs = []
                        pinned = brief.get("pinned_handoff_header") or {}
                        for entry in pinned.get("signed_module_handoffs", ()):
                            if isinstance(entry, dict) and entry.get("report_ref"):
                                report_refs.append(entry["report_ref"])
                        for ref in pinned.get("pinned_evidence_refs", ()):
                            if isinstance(ref, str) and ref:
                                report_refs.append(ref)
                        for entry in brief.get("module_reports", ()):
                            if isinstance(entry, dict) and entry.get("report_ref"):
                                report_refs.append(entry["report_ref"])
                        for entry in brief.get("module_report_index", ()):
                            if isinstance(entry, dict) and entry.get("report_ref"):
                                report_refs.append(entry["report_ref"])
                        for ref in brief.get("evidence_refs", ()):
                            if isinstance(ref, str) and ref:
                                report_refs.append(ref)
                        if report_refs:
                            seat_routing.record_summary_delivered(
                                self.conn,
                                self.run_id,
                                report_refs,
                                task_id=binding.get("task_id"),
                                thread_id=row["thread_id"],
                                turn_id=turn_id,
                                event_ref=row["event_id"],
                                seat_pool=binding.get("pool_id"),
                                brief_sha256=row["text_sha256"],
                            )
        self._settle(row["thread_id"], turn_id)

    def _record_delivery_telemetry(self, row, binding, turn_id):
        """Idempotently record out-of-band confirmed capability delivery telemetry for BOTH run & module scopes.

        Keyed strictly to `(run_id, event_id)` + `text_sha256`; never injects bytes into the model packet,
        never reverse-infers prior deliveries from a rebound latest Root, and explicitly logs `unknown`
        on missing assignment, missing binding, Root rebind, thread mismatch, or digest mismatch instead of
        silently skipping. Ordinary mid-turn steers (corrections, transport steers, resumes, wakes) have no
        brief assignment and are never counted in the first-screen denominator.
        """
        from . import v62_lead, v6_native

        already = self.conn.execute(
            "SELECT 1 FROM events WHERE run_id=? AND kind='gx.native_input.delivery_telemetry' "
            "AND subject_kind='native_input' AND subject_id=? LIMIT 1",
            (self.run_id, row["event_id"]),
        ).fetchone()
        if already is not None:
            return

        if bool(row["human"]) or bool(row["interrupt"]):
            return

        assign_row = self.conn.execute(
            "SELECT payload_json FROM events WHERE run_id=? AND kind='gx.native_input.assigned' "
            "AND subject_kind='native_input' AND subject_id=? ORDER BY event_id ASC LIMIT 1",
            (self.run_id, row["event_id"]),
        ).fetchone()
        assigned = store.loads(assign_row, "payload_json") if assign_row is not None else None
        ev_id_str = str(row["event_id"])
        delivered_via = "steer" if row["method"] == "turn/steer" else "turn_start"

        if isinstance(assigned, dict):
            if assigned.get("is_brief_delivery") is not True:
                return
            frozen_task_id = assigned.get("task_id")
            frozen_attempt = assigned.get("attempt")
            frozen_thread_id = assigned.get("thread_id")
            frozen_scope = assigned.get("scope")
            omit_reason = assigned.get("pack_omit_reason")
        else:
            # Missing assigned record: only confirmed first-turn delivery IDs belong to the
            # first-screen denominator. Never reverse-infer task/attempt/confirmed from live binding.
            if not ev_id_str.startswith(("start:", "lead_turn:", "module_turn:", "guidance:")):
                return
            store.append_event(
                self.conn,
                run_id=self.run_id,
                kind="gx.native_input.delivery_telemetry",
                actor=row["thread_id"],
                subject_kind="native_input",
                subject_id=row["event_id"],
                payload={
                    "status": "unknown",
                    "fold_state": "unknown",
                    "delivered_entries": "unknown",
                    "reason": "assigned_missing",
                    "delivered_via": delivered_via,
                    "event_id": row["event_id"],
                    "task_id": None,
                    "attempt": None,
                    "scope": None,
                    "thread_id": row["thread_id"],
                    "turn_id": turn_id,
                    "text_sha256": row["text_sha256"],
                },
            )
            return

        has_prefix_binding = bool(
            binding and v6_native.assigned(binding) and (binding.get("brief") or "").startswith(v6_native.PREFIX)
        )
        mismatch_reason = None
        if not has_prefix_binding:
            mismatch_reason = "binding_missing"
        elif frozen_thread_id is not None and row["thread_id"] != frozen_thread_id:
            mismatch_reason = "thread_mismatch"
        elif (
            (frozen_task_id is not None and binding.get("task_id") != frozen_task_id)
            or (frozen_attempt is not None and binding.get("attempt") != frozen_attempt)
        ):
            mismatch_reason = "root_rebound"
        elif _digest(binding["brief"]) != row["text_sha256"]:
            mismatch_reason = "digest_mismatch"

        if mismatch_reason is not None:
            store.append_event(
                self.conn,
                run_id=self.run_id,
                kind="gx.native_input.delivery_telemetry",
                actor=row["thread_id"],
                subject_kind="native_input",
                subject_id=row["event_id"],
                payload={
                    "status": "unknown",
                    "fold_state": "unknown",
                    "delivered_entries": "unknown",
                    "reason": mismatch_reason,
                    "delivered_via": delivered_via,
                    "event_id": row["event_id"],
                    "task_id": frozen_task_id,
                    "attempt": frozen_attempt,
                    "scope": frozen_scope,
                    "thread_id": row["thread_id"],
                    "turn_id": turn_id,
                    "text_sha256": row["text_sha256"],
                },
            )
            return

        brief_doc = v6_native.brief(binding)
        metrics = v62_lead.measure_discovery_budget(brief_doc)
        scope = str(brief_doc.get("scope") or frozen_scope or "run")
        if omit_reason is None and metrics["fold_state"] != "full_cards":
            omit_reason = (
                "budget_folded_to_entry_only"
                if metrics["fold_state"] == "entry_only"
                else ("budget_omitted" if brief_doc.get("full_brief_ref") else "no_capability_summary_in_brief")
            )
        try:
            from . import recipe_holdout
            disclosed_refs, brief_key_sha16 = recipe_holdout.packet_disclosure_summary(brief_doc)
        except Exception:
            disclosed_refs, brief_key_sha16 = None, {}
        payload = {
            "status": "confirmed",
            "is_brief_delivery": True,
            "delivered_via": delivered_via,
            "event_id": row["event_id"],
            "task_id": frozen_task_id,
            "attempt": frozen_attempt,
            "scope": scope,
            "thread_id": row["thread_id"],
            "turn_id": turn_id,
            "text_sha256": row["text_sha256"],
            **metrics,
            **({"omit_reason": omit_reason} if omit_reason and metrics["fold_state"] != "full_cards" else {}),
            **({"unverified_exposure": True} if disclosed_refs is None else {"disclosed_refs": disclosed_refs}),
            **({"brief_key_sha16": brief_key_sha16} if brief_key_sha16 else {}),
        }
        store.append_event(
            self.conn,
            run_id=self.run_id,
            kind="gx.native_input.delivery_telemetry",
            actor=row["thread_id"],
            subject_kind="native_input",
            subject_id=row["event_id"],
            payload=payload,
        )

    def _settle(self, thread_id, turn_id, *, live_terminal_call=None):
        metering.reconcile_turn(
            self.conn,
            thread_id,
            turn_id,
            live_terminal_call=live_terminal_call,
            allow_live_terminal_confirm=bool(getattr(self, "live_terminal_confirm_enabled", True)),
        )

    def _terminal_cost(self, thread, turn):
        call = self._cancelled_products.get((thread, turn))
        if not call or self._terminal_call(thread, turn) != call:
            return None
        return metering.terminal_response_cost(self.conn, thread, turn, call)

    def needs_terminal_snapshot(self, thread, turn):
        row = self.conn.execute("SELECT prior_tokens,total_tokens FROM p0_meter_native_turns WHERE thread_id=? "
            "AND turn_id=? AND terminal_status='interrupted' AND (budget_status IN ('HELD','RELEASED') OR confidence='ESTIMATED')",
            (thread, turn)).fetchone()
        if not row or row['prior_tokens'] is None:
            return False
        exact = self._terminal_cost(thread, turn)
        return exact is not None and (row['total_tokens'] is None or row['total_tokens'] < row['prior_tokens'] + exact)

    def _terminal(self, thread_id, turn, *, measured=None, children_known=0, live_event=False):
        meter_limits.ended(self.conn,thread_id,turn["id"],turn["status"])
        # A lost terminal notification can be recovered on the original connection.
        # Pair the native cancellation of the pending submit with the last raw
        # completion and its cumulative snapshot. Earlier/intermediate counts alone
        # cannot attest an interrupted turn. Keep live coverage until the pair arrives.
        live = self._live.get((thread_id, turn["id"]))
        if (measured is None and turn["status"] == "interrupted" and live and live.responses
                and live.cancelled_submit_after == live.responses_at_snapshot == len(live.responses)
                and not live.unpaired_snapshot and all(v is not None for v in live.responses.values())):
            measured, known = self._live_end(thread_id, turn)
            children_known = max(children_known, known)
        recovered_total = None
        if measured is None:
            held = self.conn.execute(
                "SELECT prior_tokens,total_tokens FROM p0_meter_native_turns WHERE thread_id=? AND turn_id=? "
                "AND (budget_status IN ('HELD','RELEASED') OR confidence='ESTIMATED')", (thread_id, turn["id"])).fetchone()
            if held and turn["status"] == "interrupted":
                public_cost = self._terminal_cost(thread_id, turn["id"])
                if (public_cost is not None and held["prior_tokens"] is not None
                        and held["total_tokens"] == held["prior_tokens"] + public_cost):
                    measured = public_cost
            if held and measured is None:
                proof = self._recorded(thread_id, turn["id"], thread_id, turn["id"], held["prior_tokens"])
                if proof and (held["total_tokens"] is None or held["total_tokens"] <= proof[1]):
                    measured = proof[0]
                    if self._terminal_call(thread_id, turn["id"]):
                        recovered_total = proof[1]
                        metering.observe(self.conn, self.run_id, thread_id, thread_id, turn["id"], recovered_total,
                                         source="official terminal response history")
        self.conn.execute(
            "INSERT INTO p0_root_turn_usage(thread_id,turn_id,terminal_status,measured_tokens,children_known,total_tokens) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(thread_id,turn_id) DO UPDATE SET terminal_status=excluded.terminal_status,"
            "total_tokens=coalesce(excluded.total_tokens,total_tokens),"
            "measured_tokens=CASE WHEN p0_root_turn_usage.measured_tokens IS NOT NULL AND EXISTS ("
            "SELECT 1 FROM p0_meter_native_turns m WHERE m.thread_id=p0_root_turn_usage.thread_id "
            "AND m.turn_id=p0_root_turn_usage.turn_id AND m.attribution='TURN' "
            "AND m.budget_status IN ('SETTLED','RELEASED')) THEN p0_root_turn_usage.measured_tokens "
            "ELSE coalesce(excluded.measured_tokens,p0_root_turn_usage.measured_tokens) END,"
            "children_known=max(children_known,excluded.children_known)",
            (thread_id, turn["id"], turn["status"], measured, children_known, recovered_total))
        self.conn.execute("UPDATE p0_root_deliveries SET state='acknowledged',turn_id=target_turn "
                          "WHERE run_id=? AND thread_id=? AND method='turn/interrupt' AND target_turn=? "
                          "AND state='sending'", (self.run_id, thread_id, turn["id"]))
        if live_event and turn.get("status") == "interrupted":
            self._live_terminal_completed.add((thread_id, turn["id"]))
        live_call = self._eligible_live_terminal_call(thread_id, turn["id"]) if turn.get("status") == "interrupted" else None
        self._settle(thread_id, turn["id"], live_terminal_call=live_call)
        metering.late_cumulative(self.conn,thread_id,turn["id"])
        meter_limits.check(self.conn,self.run_id,thread_id)

    def maintain(self):
        metering.maintain(self.conn,self.run_id)

    def turn_ownership(self, thread_id, turn_id):
        rows = self.conn.execute(
            "SELECT d.method,json_extract(e.payload_json,'$.task_id') AS t,json_extract(e.payload_json,'$.attempt') AS a,"
            "json_extract(e.payload_json,'$.pool_id') AS p FROM p0_root_deliveries d JOIN events e ON e.run_id=d.run_id "
            "AND e.subject_kind='native_input' AND e.subject_id=d.event_id AND e.kind='gx.native_input.assigned' AND e.actor=d.thread_id "
            "WHERE d.run_id=? AND d.thread_id=? AND d.turn_id=? AND d.state='acknowledged' AND d.method IN ('turn/start','turn/steer')",
            (self.run_id, thread_id, turn_id)).fetchall()
        uniq = {(r["t"], r["a"], r["p"]) for r in ([r for r in rows if r["method"] == "turn/start"] or rows) if r["t"]}
        return dict(zip(("task_id", "attempt", "pool_id"), next(iter(uniq)))) if len(uniq) == 1 else None

    def enqueue_ended_child_interrupts(self, task_id=None, attempt=None, *, thread_id=None):
        sql = ("SELECT m.child_id,m.root_id,u.turn_id,u.owner_turn FROM p0_native_child_meters m JOIN p0_native_child_usage u USING(child_id) "
               "WHERE m.run_id=? AND m.metadata_verified=1 AND u.terminal=0" + (" AND m.root_id=?" if thread_id is not None else ""))
        for c in self.conn.execute(sql, (self.run_id, thread_id) if thread_id is not None else (self.run_id,)).fetchall():
            orig = self.turn_ownership(c["root_id"], c["owner_turn"])
            if not orig or (task_id is not None and (orig["task_id"] != task_id or attempt not in (None, orig["attempt"]) and orig["attempt"] is not None)):
                continue
            if task_id is None:
                tr = self.conn.execute("SELECT status,attempt FROM tasks WHERE run_id=? AND task_id=?", (self.run_id, orig["task_id"])).fetchone()
                if tr and tr["status"] in ("CLAIMED", "RUNNING") and orig["attempt"] in (None, tr["attempt"]):
                    continue
            self.conn.execute("INSERT OR IGNORE INTO p0_meter_interrupts(thread_id,turn_id,run_id,reason,requested_at) VALUES(?,?,?,'originating_task_ended',?)",
                              (c["child_id"], c["turn_id"], self.run_id, clock.now_iso()))

    def _transient_interrupted_child(self, thread_id, turn):
        if turn.get("status") != "interrupted" or turn.get("completedAt") is not None:
            return False
        m = self.conn.execute("SELECT * FROM p0_native_child_meters WHERE run_id=? AND child_id=?", (self.run_id, thread_id)).fetchone()
        r = self.conn.execute("SELECT * FROM p0_native_child_usage WHERE child_id=? AND turn_id=?", (thread_id, turn["id"])).fetchone() if m else None
        owner = (r["owner_turn"] if r else None) or (m["owner_turn"] if m else None)
        return bool(m and owner and not (r and r["terminal"]) and self._recorded(thread_id, turn["id"], m["root_id"], owner, r["prior_tokens"] if r else 0) is None)

    def flush_interrupts(self):
        """Deliver a committed hard-budget or lifecycle interrupt outside callbacks and SQLite writes."""
        with store.transaction(self.conn, transaction_owner="RootDelivery", operation="scan_ended_children", run_id=self.run_id):
            self.enqueue_ended_child_interrupts()
        for row in self.conn.execute("SELECT * FROM p0_meter_interrupts WHERE run_id=? "
                "AND sent_at IS NULL AND ended_at IS NULL ORDER BY requested_at", (self.run_id,)).fetchall():
            thread,tid = row["thread_id"],row["turn_id"]
            try:
                if getattr(self.roots, "active_turns", {}).get(thread) != tid and getattr(self.roots, "_child_turns", {}).get(thread) != tid:
                    turns = self._pages("thread/turns/list", {"threadId":thread,"sortDirection":"desc",
                                                             "itemsView":"notLoaded","limit":16})
                    original = next((turn for turn in turns if turn["id"]==tid), None)
                    if not original:
                        continue
                    if original["status"] in TERMINAL:
                        if self._transient_interrupted_child(thread, original):
                            continue
                        with store.transaction(
                            self.conn, transaction_owner="RootDelivery", operation="reconcile_interrupt", run_id=self.run_id,
                        ):
                            meter_limits.ended(self.conn,thread,tid,original["status"])
                        continue
                    if original["status"] != "inProgress":
                        continue
                self.roots._request("turn/interrupt",{"threadId":thread,"turnId":tid})
            except AppServerResponseError as exc:
                if exc.code not in (-32600,-32602):
                    raise
                continue  # A racing completion is reconciled by its actual turn ID.
            with store.transaction(
                self.conn, transaction_owner="RootDelivery", operation="acknowledge_interrupt", run_id=self.run_id,
            ):
                self.conn.execute("UPDATE p0_meter_interrupts SET sent_at=coalesce(sent_at,?) "
                                  "WHERE thread_id=? AND turn_id=?", (clock.now_iso(),thread,tid))

    @staticmethod
    def _receipt(row):
        if row["human"] and row["method"] != "turn/start":
            raise ScopeDenied("the operator input was merged into an existing turn; use a distinct human turn")
        return {key: row[key] for key in ("event_id", "thread_id", "turn_id", "method", "state", "client_id",
                                           "reservation_ref", "token_budget")}

    def _arrived(self, thread_id, turn_id, item):
        if item.get("type") == "dynamicToolCall" and item.get("tool") in (
            "gx_read_source", "gx_read_artifact", "gx_flag_counterevidence",
            "gx_task_context", "gx_run_step",
        ):
            from . import v623_exposure
            root = self.roots._binding(thread_id)
            if not root:
                owner = self.conn.execute("SELECT root_id FROM p0_native_child_meters WHERE run_id=? "
                    "AND child_id=? AND metadata_verified=1",(self.run_id,thread_id)).fetchone()
                root = self.roots._binding(owner[0]) if owner else None
            if root:
                with store.transaction(self.conn):
                    if item.get("tool") == "gx_flag_counterevidence":
                        v623_exposure.flag_completed(
                            self.conn, root, turn_id, item,
                            thread_id=thread_id, pool_id=self._pool(thread_id),
                        )
                    elif item.get("tool") in ("gx_task_context", "gx_run_step"):
                        v623_exposure.workspace_status_completed(
                            self.conn, root, turn_id, item,
                            thread_id=thread_id, pool_id=self._pool(thread_id),
                        )
                    else:
                        v623_exposure.read_completed(
                            self.conn, root, turn_id, item,
                            thread_id=thread_id, pool_id=self._pool(thread_id),
                        )
        # The official history omits the native error string but retains the precise
        # canceled item and its failed/empty outcome. Match the GX commit separately.
        if (item.get('type') == 'dynamicToolCall' and item.get('namespace') == 'gx'
                and item.get('tool') in response_attribution.FINAL_TOOLS and item.get('status') == 'failed'
                and item.get('success') is False and item.get('contentItems') == []):
            self._cancelled_products[thread_id, turn_id] = item.get('id')
        if item.get("type") != "userMessage" or not isinstance(item.get("clientId"), str):
            return
        content = item.get("content")
        if not isinstance(content, list) or len(content) != 1:
            return
        part = content[0]
        if part.get("type") != "text" or not isinstance(part.get("text"), str) or part.get("text_elements"):
            return
        row = self.conn.execute("SELECT * FROM p0_root_deliveries WHERE thread_id=? AND client_id=? "
                                "AND state='sending' AND interrupt=0 AND run_id=?",
                                (thread_id, item["clientId"], self.run_id)).fetchone()
        if row and _digest(part["text"]) == row["text_sha256"] and row["target_turn"] in (None, turn_id):
            self._ack(row["event_id"], turn_id)

    def observe(self, method, params):
        """Called on the owning connection. Never initiate an RPC inside a callback."""
        if method not in ("turn/started", "rawResponse/completed", "rawResponseItem/completed", "item/started",
                          "item/completed", "thread/tokenUsage/updated", "turn/completed",
                          "thread/compacted", "thread/reverted", "thread/rolledBack"):
            return
        if method == "rawResponseItem/completed" and not response_attribution.is_tool_item(params.get("item") or {}):
            return
        thread_id = params.get("threadId") or (params.get("thread") or {}).get("id")
        turn_id = params.get("turnId") or (params.get("turn") or {}).get("id")
        if not thread_id or not self.roots._binding(thread_id):
            return
        is_compaction = (
            method in ("thread/compacted", "thread/reverted", "thread/rolledBack")
            or (method in ("item/started", "item/completed") and (params.get("item") or {}).get("type") == "contextCompaction")
        )
        if is_compaction:
            with store.transaction(
                self.conn, transaction_owner="RootDelivery", operation="observe_compaction", run_id=self.run_id,
            ):
                last_call = self.conn.execute(
                    "SELECT COALESCE(MAX(rowid), 0) FROM p0_root_calls WHERE thread_id=?",
                    (thread_id,),
                ).fetchone()[0]
                ev_kind = "p0.thread.reverted" if method in ("thread/reverted", "thread/rolledBack") else "p0.thread.compacted"
                store.append_event(
                    self.conn,
                    run_id=self.run_id,
                    kind=ev_kind,
                    actor=thread_id,
                    subject_kind="thread",
                    subject_id=thread_id,
                    payload={"method": method, "turn_id": turn_id, "last_call_rowid": int(last_call)},
                )
            if method in ("thread/compacted", "thread/reverted", "thread/rolledBack"):
                return
        if not turn_id:
            return
        if method in ("turn/started", "rawResponse/completed", "rawResponseItem/completed"):
            self._evidence(method, params, thread_id, turn_id)
            return
        with store.transaction(
            self.conn, transaction_owner="RootDelivery", operation="observe_root", run_id=self.run_id,
        ):
            if method in ("item/started", "item/completed"):
                item = params.get("item") or {}
                if (method == "item/completed" and item.get("type") == "dynamicToolCall"
                        and item.get("tool") in response_attribution.FINAL_TOOLS and item.get("status") == "failed"
                        and item.get("success") is False and item.get("contentItems") == []):
                    if live := self._live.get((thread_id, turn_id)):
                        live.cancelled_submit_after = len(live.responses)
                    if (item.get("namespace") == "gx"
                            and item.get("id") == self._live_suppressed_terminals.get((thread_id, turn_id))):
                        self._live_cancelled_terminals[(thread_id, turn_id)] = item.get("id")
                        if (thread_id, turn_id) in self._live_terminal_completed:
                            if live_call := self._eligible_live_terminal_call(thread_id, turn_id):
                                self._settle(thread_id, turn_id, live_terminal_call=live_call)
                                metering.late_cumulative(self.conn, thread_id, turn_id)
                                meter_limits.check(self.conn, self.run_id, thread_id)
                self._arrived(thread_id, turn_id, item)
            elif method == "thread/tokenUsage/updated":
                total = (params.get("tokenUsage") or {}).get("total", {}).get("totalTokens")
                earlier = self.conn.execute("SELECT total_tokens,terminal_status FROM p0_root_turn_usage "
                                            "WHERE thread_id=? AND turn_id=?",(thread_id,turn_id)).fetchone()
                metering.observe(self.conn,self.run_id,thread_id,thread_id,turn_id,total)
                if _token_count(total) is not None and (live := self._live.get((thread_id, turn_id))):
                    live.snapshot(total)
                if _token_count(total) is not None and not self.conn.execute(
                        "SELECT 1 FROM p0_meter_native_turns WHERE thread_id=? AND turn_id=? "
                        "AND budget_status='SETTLED' AND (estimated_at IS NULL OR attribution='TURN')",
                        (thread_id,turn_id)).fetchone():
                    self.conn.execute("INSERT INTO p0_root_turn_usage(thread_id,turn_id,total_tokens) VALUES(?,?,?) "
                                      "ON CONFLICT(thread_id,turn_id) DO UPDATE SET total_tokens="
                                      "max(coalesce(total_tokens,0),excluded.total_tokens)", (thread_id, turn_id, total))
                    if (earlier and earlier["terminal_status"] == "interrupted" and
                            ((live and live.cancelled_submit_after is not None) or (thread_id, turn_id) in self._cancelled_products)):
                        self._terminal(thread_id, {"id": turn_id, "status": "interrupted"})
                    else:
                        self._settle(thread_id, turn_id)
                    if (earlier and earlier["terminal_status"]=="completed" and earlier["total_tokens"] is not None
                            and total>earlier["total_tokens"]):
                        metering.settle_cumulative(self.conn,thread_id,turn_id)
                    metering.late_cumulative(self.conn,thread_id,turn_id)
                    meter_limits.check(self.conn,self.run_id,thread_id)
            elif method == "turn/completed" and params["turn"].get("status") in TERMINAL:
                from .codex_message_adapter import final_message
                if terminal_item := final_message(params["turn"].get("items", [])):
                    human = self.conn.execute("""SELECT 1 FROM p0_root_deliveries
                        WHERE run_id=? AND thread_id=? AND turn_id=? AND human=1""",
                        (self.run_id, thread_id, turn_id)).fetchone()
                    if human:
                        self.main_terminal_items[thread_id, turn_id] = terminal_item
                live = self._live.get((thread_id,turn_id))
                aggregate = (params["turn"]["status"]=="completed" and live and not live.responses
                             and live.latest_total is not None and not live.repeated_total)
                measured, known = self._live_end(thread_id, params["turn"])
                self._terminal(thread_id, params["turn"], measured=measured, children_known=known, live_event=True)
                if aggregate:
                    metering.settle_cumulative(self.conn,thread_id,turn_id)

    def _child_start(self, child, turn):
        owner_turn = turn.get("rootTurnId")
        if not owner_turn:
            return None
        if not self.conn.execute(
                "SELECT 1 FROM p0_root_deliveries WHERE thread_id=? AND turn_id=? AND method='turn/start' "
                "UNION ALL SELECT 1 FROM p0_native_child_meters WHERE child_id=? AND owner_turn=?",
                (child["root_id"], owner_turn, child["child_id"], owner_turn)).fetchone():
            return None
        current = self.conn.execute("SELECT * FROM p0_native_child_usage WHERE child_id=? AND turn_id=?",
                                    (child["child_id"], turn["id"])).fetchone()
        if not current:
            previous = self.conn.execute("SELECT terminal,total_tokens FROM p0_native_child_usage "
                                         "WHERE child_id=? ORDER BY rowid DESC LIMIT 1",
                                         (child["child_id"],)).fetchone()
            prior = (previous["total_tokens"] if previous["terminal"] else None) if previous else 0
            self.conn.execute("INSERT INTO p0_native_child_usage(child_id,turn_id,owner_turn,prior_tokens) "
                              "VALUES(?,?,?,?)", (child["child_id"], turn["id"], owner_turn, prior))
            self.conn.execute("UPDATE p0_native_child_meters SET awaiting_turn=0 WHERE child_id=? AND owner_turn=?",
                              (child["child_id"], owner_turn))
        elif current["owner_turn"] != owner_turn:
            return None
        return owner_turn

    def observe_descendant(self, method, params):
        """The parent activity identifies the child. The child's causal root turn identifies its charge."""
        sender = params.get("threadId")
        turn = params.get("turn") or {}
        tid = params.get("turnId") or turn.get("id")
        if not sender or not tid:
            return
        activity = method in ("item/started", "item/completed")
        item = params.get("item") or {}
        if method == "item/completed" and item.get("type") in ("collabAgentToolCall", "dynamicToolCall", "mcpToolCall"):
            if isinstance(item.get("id"), str) and isinstance(item.get("status"), str):
                self.attribution.model_outcome(sender, tid, item["id"], item["status"])
            if item.get("type") == "dynamicToolCall" and not self.roots._binding(sender):
                self._arrived(sender, tid, item)
        if activity and method == "item/completed" and item.get("type") == "agentMessage":
            from . import evidence_delivery
            if self.conn.execute("SELECT 1 FROM p0_native_child_meters WHERE child_id=? AND run_id=?",
                                 (sender, self.run_id)).fetchone():
                with store.transaction(self.conn):
                    evidence_delivery.record_child_item(self.conn, self.run_id, self._pool(sender), sender, tid, item)
        if activity:
            from ..hostobs.native_spawn import work_activity
            work = work_activity(item, sender)
            if not work:
                return
        elif method not in ("turn/started", "turn/completed", "thread/tokenUsage/updated",
                            "rawResponse/completed", "rawResponseItem/completed"):
            return
        child = self.conn.execute("SELECT * FROM p0_native_child_meters WHERE child_id=? AND run_id=?",
                                  (sender, self.run_id)).fetchone()
        if activity:
            work_kind, targets = work
            if not targets:
                return
            if self.roots._binding(sender):
                root_id, owner_turn = sender, tid
            elif child:
                parent = self.conn.execute("SELECT owner_turn FROM p0_native_child_usage WHERE child_id=? AND turn_id=?",
                                           (sender, tid)).fetchone()
                if not parent:
                    return
                root_id, owner_turn = child["root_id"], parent["owner_turn"]
            else:
                return
            for target in targets:
                if work_kind == "spawn":
                    added = self.conn.execute("INSERT OR IGNORE INTO p0_native_child_meters "
                                      "(child_id,run_id,root_id,parent_id,owner_turn) VALUES(?,?,?,?,?)",
                                      (target, self.run_id, root_id, sender, owner_turn))
                    if added.rowcount and (fn := getattr(self.roots, "_schedule_child_verify", None)):
                        fn(target, None, self._pool(root_id))
                elif (sender, tid, item.get("id")) not in self._queued_messages:
                    # The same child can be awakened in a later paid turn. Do not
                    # clear an earlier outstanding spawn, or relabel old usage.
                    self.conn.execute("UPDATE p0_native_child_meters SET awaiting_turn=NOT EXISTS "
                                      "(SELECT 1 FROM p0_native_child_usage WHERE child_id=? AND owner_turn=? AND terminal=0),"
                                      "owner_turn=?,awaiting_call_id=? WHERE child_id=? AND root_id=? AND parent_id=? "
                                      "AND awaiting_turn=0 AND awaiting_call_id IS NOT ?",
                                      (target, owner_turn, owner_turn, item.get("id"), target, root_id, sender, item.get("id")))
            return
        if not child:
            if (method == "turn/started" and not self.roots._binding(sender)
                    and sender not in getattr(self.roots, "_ordinary_forks", ())
                    and (fn := getattr(self.roots, "_schedule_child_verify", None))):
                fn(sender, tid, self._pool(sender))
            return
        with store.transaction(
            self.conn, transaction_owner="RootDelivery", operation="observe_descendant", run_id=self.run_id,
        ):
            if method in ("turn/started", "turn/completed"):
                from . import evidence_delivery
                evidence_delivery.record_child_turn(self.conn, self.run_id, self._pool(sender), sender, turn)
            if method == "turn/started":
                started = self._child_start(child, turn)
                if started:
                    self._evidence(method, params, sender, tid)
                    self.enqueue_ended_child_interrupts(thread_id=child["root_id"])
                if (not child["metadata_verified"] or not started) and (fn := getattr(self.roots, "_schedule_child_verify", None)):
                    fn(sender, tid, self._pool(child["root_id"]))
                return
            if method in ("rawResponse/completed", "rawResponseItem/completed"):
                self._evidence(method, params, sender, tid)
                return
            meter = self.conn.execute("SELECT * FROM p0_native_child_usage WHERE child_id=? AND turn_id=?",
                                      (sender, tid)).fetchone()
            if not meter:
                return
            if method == "thread/tokenUsage/updated":
                total = _token_count((params.get("tokenUsage") or {}).get("total", {}).get("totalTokens"))
                if total is not None:
                    if live := self._live.get((sender, tid)):
                        live.snapshot(total)
                    if child["metadata_verified"]:
                        metering.observe(self.conn,self.run_id,child["root_id"],sender,tid,total)
                    self.conn.execute("UPDATE p0_native_child_usage SET total_tokens=max(coalesce(total_tokens,0),?) "
                                      "WHERE child_id=? AND turn_id=?", (total, sender, tid))
                    metering.recover_late_response_cost(self.conn, sender, tid, child=True)
            elif turn.get("status") in TERMINAL:
                measured, known = self._live_end(sender, turn)
                meter_limits.ended(self.conn,sender,tid,turn["status"])
                self.conn.execute("UPDATE p0_native_child_usage SET terminal=1,"
                                  "measured_tokens=coalesce(?,measured_tokens),children_known=max(children_known,?) "
                                  "WHERE child_id=? AND turn_id=?", (measured, known, sender, tid))
            self._settle(
                child["root_id"],
                meter["owner_turn"],
                live_terminal_call=self._eligible_live_terminal_call(child["root_id"], meter["owner_turn"]),
            )
            metering.late_cumulative(self.conn,child["root_id"],meter["owner_turn"])
            meter_limits.check(self.conn,self.run_id,child["root_id"])

    def verify_descendants(self, requested=(), *, only_requested=False):
        """Verify accounting-only ancestry and recover terminal children without starting them."""
        clause = ("child_id IN (SELECT value FROM json_each(?))" if only_requested else
                  "(metadata_verified=0 OR awaiting_turn=1 OR child_id IN (SELECT value FROM json_each(?)) "
                  "OR EXISTS (SELECT 1 FROM p0_native_child_usage u WHERE u.child_id=m.child_id AND u.terminal=0) "
                  "OR EXISTS (SELECT 1 FROM p0_root_deliveries d "
                  "JOIN budget_reservations r USING(reservation_ref) "
                  "WHERE d.thread_id=m.root_id AND r.status='HELD' "
                  "AND (d.turn_id=m.owner_turn OR EXISTS (SELECT 1 FROM p0_native_child_usage u WHERE u.child_id=m.child_id AND u.owner_turn=d.turn_id))))")
        meters = self.conn.execute(f"SELECT m.* FROM p0_native_child_meters m WHERE run_id=? AND {clause} ORDER BY m.rowid",
                                   (self.run_id, json.dumps(list(requested)))).fetchall()
        for meter in meters:
            child_id = meter["child_id"]
            now = time.monotonic()
            if child_id not in requested and self._verify_after.get(child_id, 0) > now:
                continue
            self._verify_after[child_id] = now + 1
            thread = requested.get(child_id) if isinstance(requested, dict) else None
            if not thread:
                try:
                    params = {"threadId": child_id}
                    pid = self._pool(meter["root_id"])
                    thread = (self.roots._request_pool(pid, "thread/read", params)
                              if pid else self.roots._request("thread/read", params))["thread"]
                except AppServerResponseError:
                    continue
            source = thread.get("source")
            parent = source.get("subAgent") if isinstance(source, dict) else None
            facts = parent.get("thread_spawn") if isinstance(parent, dict) else None
            expected = meter["parent_id"]
            if (thread.get("id") != child_id or thread.get("parentThreadId") != expected
                    or thread.get("forkedFromId") not in (None, expected)
                    or not isinstance(facts, dict) or facts.get("parent_thread_id") != expected):
                continue
            pid = self._pool(meter["root_id"])
            if not only_requested and "turns" in thread and not thread["turns"]:
                turns = self._pages("thread/turns/list", {"threadId": child_id, "sortDirection": "desc",
                                    "itemsView": "notLoaded", "limit": 64}, pool_id=pid)
                recovered = []
                for turn in turns:
                    if turn.get("rootTurnId") != meter["owner_turn"] and not self.conn.execute(
                            "SELECT 1 FROM p0_native_child_usage WHERE child_id=? AND turn_id=?",
                            (child_id, turn["id"])).fetchone():
                        continue
                    items = self._turn_items(child_id, turn["id"], pid)
                    recovered.append({**turn, "itemsView": "full", "items": [e["item"] for e in items]})
                thread = {**thread, "turns": recovered}
            if thread.get("sessionId") != meter["root_id"]:
                # 0.169 reports the unloaded child's own ID as sessionId. Its
                # completed Turn still names the original GX-funded root Turn.
                if (thread.get("sessionId") != child_id or (thread.get("status") or {}).get("type") != "notLoaded"
                        or thread.get("cliVersion") != CODEX_VERSION or not self.conn.execute(
                            "SELECT 1 FROM p0_root_deliveries WHERE run_id=? AND thread_id=? AND turn_id=? "
                            "AND method='turn/start' AND state='acknowledged'",
                            (self.run_id, meter["root_id"], meter["owner_turn"])).fetchone()):
                    continue
                if not meter["metadata_verified"]:
                    closed_child = expected == meter["root_id"] and any(
                        turn.get("id") and turn.get("rootTurnId") == meter["owner_turn"]
                        and turn.get("status") in TERMINAL and type(turn.get("completedAt")) is int
                        for turn in thread.get("turns", []))
                    if not closed_child and not (metering.rollout_diagnostics(self.conn, self.run_id)
                                                 and _stored_child_session(thread, meter)):
                        continue
            with store.transaction(
                self.conn, transaction_owner="RootDelivery", operation="verify_descendant", run_id=self.run_id,
            ):
                self.conn.execute("UPDATE p0_native_child_meters SET metadata_verified=1 WHERE child_id=?", (child_id,))
                if thread.get("path"):
                    self._paths[child_id] = Path(thread["path"])
                    metering.remember_host_history(self.conn, self.run_id, meter["root_id"], child_id, thread)
                for turn in thread.get("turns", []):
                    from . import evidence_delivery
                    evidence_delivery.record_child_turn(self.conn, self.run_id, pid, child_id, turn)
                    owner = self._child_start(meter, turn)
                    if not owner or turn.get("status") not in TERMINAL:
                        continue
                    known = turn.get("itemsView") == "full"
                    if known:
                        for item in turn.get("items", []):
                            self.observe_descendant("item/completed", {"threadId": child_id,
                                                    "turnId": turn["id"], "item": item})
                    row = self.conn.execute("SELECT * FROM p0_native_child_usage WHERE child_id=? AND turn_id=?",
                                            (child_id, turn["id"])).fetchone()
                    proof = self._recorded(child_id, turn["id"], meter["root_id"], owner, row["prior_tokens"])
                    # Codex 0.169.0 can project a waking turn as interrupted before
                    # its live status arrives. That projection has no completion time.
                    if self._transient_interrupted_child(child_id, turn):
                        continue
                    measured, cumulative = proof or (None, None)
                    total = cumulative if cumulative is not None else row["total_tokens"]
                    metering.observe(self.conn,self.run_id,meter["root_id"],child_id,turn["id"],total,
                                     source="official child history")
                    meter_limits.ended(self.conn,child_id,turn["id"],turn["status"])
                    self.conn.execute("UPDATE p0_native_child_usage SET terminal=1,"
                                      "measured_tokens=coalesce(?,measured_tokens),total_tokens=CASE WHEN ? IS NULL "
                                      "THEN total_tokens ELSE max(coalesce(total_tokens,0),?) END,"
                                      "children_known=max(children_known,?) WHERE child_id=? AND turn_id=?",
                                      (measured, cumulative, cumulative, int(known), child_id, turn["id"]))
                    child_turns = getattr(self.roots, "_child_turns", None)
                    if isinstance(child_turns, dict) and child_turns.get(child_id) == turn["id"]:
                        child_turns.pop(child_id, None)
                self.enqueue_ended_child_interrupts(thread_id=meter["root_id"])
                from . import evidence_delivery
                evidence_delivery.resolve_native_messages(self.conn, self.run_id, pid, meter["parent_id"])
                for owner in self.conn.execute("SELECT DISTINCT owner_turn FROM p0_native_child_usage WHERE child_id=?",
                                               (child_id,)):
                    self._settle(
                        meter["root_id"],
                        owner["owner_turn"],
                        live_terminal_call=self._eligible_live_terminal_call(meter["root_id"], owner["owner_turn"]),
                    )
                    metering.late_cumulative(self.conn,meter["root_id"],owner["owner_turn"])

    def _pages(self, method, params, *, pool_id=None):
        seen = set()
        while True:
            if pool_id is not None and getattr(self.roots, "clients", None):
                page = self.roots._request(method, params, pool_id=pool_id)
            else:
                page = self.roots._request(method, params)
            yield from page["data"]
            cursor = page.get("nextCursor")
            if not cursor:
                return
            if cursor in seen:
                raise OutcomeUnknown("Codex returned an inconsistent history cursor")
            seen.add(cursor)
            params = {**params, "cursor": cursor}

    def _turn_items(self, thread, turn, pool_id):
        for entry in self._pages("thread/items/list", {"threadId": thread, "turnId": turn,
                "sortDirection": "asc", "limit": 8,
                "deferOutput": {"commandExecution": True, "mcpToolCall": True}}, pool_id=pool_id):
            if entry.get("turnId") != turn:
                raise OutcomeUnknown("Codex returned an item from a different turn")
            yield entry

    def reconcile(self, thread_id):
        """Recover exact input receipts and terminal turns from the official history."""
        rows = self.conn.execute(
            "SELECT d.* FROM p0_root_deliveries d LEFT JOIN budget_reservations r ON r.reservation_ref=d.reservation_ref "
            "LEFT JOIN p0_meter_turns mt ON mt.reservation_ref=d.reservation_ref WHERE d.run_id=? AND d.thread_id=? "
            "AND (d.state='sending' OR r.status='HELD' OR (mt.confidence='ESTIMATED' AND EXISTS "
            "(SELECT 1 FROM p0_root_terminals e WHERE e.thread_id=d.thread_id AND e.turn_id=d.turn_id "
            "AND e.goal_checked_at IS NULL)))",
            (self.run_id, thread_id)).fetchall()
        from . import v623_exposure
        pool_id = self._pool(thread_id)
        self._archive_messages(thread_id, pool_id)
        read_turns = v623_exposure.pending_reads(self.conn,self.run_id,thread_id,pool_id=pool_id)
        native_turns = {row[0] for row in self.conn.execute(
            "SELECT owner_turn FROM p0_native_child_meters WHERE run_id=? AND parent_id=? "
            "UNION SELECT u.owner_turn FROM p0_native_child_usage u JOIN p0_native_child_meters m "
            "USING(child_id) WHERE m.run_id=? AND m.parent_id=?",
            (self.run_id, thread_id, self.run_id, thread_id))
            if (thread_id, row[0]) not in self._recovered_parent_turns}
        open_children = {r[0] for r in self.conn.execute(
            "SELECT DISTINCT m.child_id FROM p0_native_child_meters m "
            "LEFT JOIN p0_native_child_usage u USING(child_id) "
            "WHERE m.run_id=? AND m.root_id=? AND (m.awaiting_turn=1 OR u.terminal=0)",
            (self.run_id, thread_id),
        )}
        if not rows and not read_turns and not native_turns:
            if open_children and (getattr(self.roots, "clients", None) or getattr(self.roots, "client", None)):
                self.verify_descendants(requested=open_children)
            return
        pending = {row["event_id"]: row["target_turn"] for row in rows if row["state"] == "sending"
                   and not row["interrupt"]}
        targets = {row["turn_id"] or row["target_turn"] for row in rows} - {None}
        targets |= read_turns | native_turns
        turns = self._pages("thread/turns/list", {"threadId": thread_id, "sortDirection": "desc",
                                                 "itemsView": "notLoaded", "limit": 64}, pool_id=pool_id)
        try:
            for turn in turns:
                tid = turn["id"]
                terminal = turn["status"] in TERMINAL
                inspect_items = tid in read_turns or tid in native_turns or tid in pending.values() or None in pending.values()
                if terminal and tid in targets:
                    inventory = self.conn.execute("SELECT children_known FROM p0_root_turn_usage "
                                                  "WHERE thread_id=? AND turn_id=?", (thread_id, tid)).fetchone()
                    inspect_items |= not inventory or not inventory["children_known"]
                if inspect_items:
                    for entry in self._turn_items(thread_id, tid, pool_id):
                        item = entry["item"]
                        self.native_item(self.roots._binding(thread_id), tid, item,
                            pool_id=pool_id, receipt_cursor=self._history_cursor(entry.get("completedAtMs")),
                            historical=True)
                        with store.transaction(
                            self.conn, transaction_owner="RootDelivery", operation="reconcile_item", run_id=self.run_id,
                        ):
                            self.observe_descendant("item/completed", {"threadId": thread_id, "turnId": tid, "item": item})
                            self._arrived(thread_id, tid, item)
                    pending = {eid: target for eid, target in pending.items() if self._get(eid)["state"] == "sending"}
                if terminal:
                    with store.transaction(
                        self.conn, transaction_owner="RootDelivery", operation="reconcile_turn", run_id=self.run_id,
                    ):
                        self._terminal(thread_id, turn, children_known=int(inspect_items))
                    if tid in native_turns:
                        self._recovered_parent_turns.add((thread_id, tid))
                targets.discard(tid)
                if not pending and not targets:
                    break
            if (native_turns or open_children) and (getattr(self.roots, "clients", None) or getattr(self.roots, "client", None)):
                children = open_children | {r[0] for r in self.conn.execute(
                    "SELECT child_id FROM p0_native_child_meters WHERE parent_id=? AND run_id=?",
                    (thread_id,self.run_id))}
                if children:
                    self.verify_descendants(requested=children)
        except AppServerResponseError as exc:
            if "not materialized yet" not in exc.message or "before first user message" not in exc.message:
                raise

    def _refused(self, event_id, *, reason="Codex refused the input"):
        with store.transaction(
            self.conn, transaction_owner="RootDelivery", operation="refuse_delivery", run_id=self.run_id,
        ):
            row = self._get(event_id)
            if row["state"] == "sending":
                if row["reservation_ref"]:
                    budgets.release(self.conn, row["reservation_ref"], actor=ACTOR, reason=reason)
                self.conn.execute("UPDATE p0_root_deliveries SET state='ready',reservation_ref=NULL,prior_tokens=NULL,"
                                  "token_budget=NULL WHERE run_id=? AND event_id=?", (self.run_id, event_id))

    def deliver(self, thread_id, text, *, event_id, interrupt=False, human=False, message_id=None):
        if self.conn.in_transaction:
            raise RuntimeError("commit the GX change before Codex delivery")
        if not isinstance(text, str) or not isinstance(event_id, str) or not event_id:
            raise SchemaInvalid("a Codex delivery requires a text body and stable event ID")
        if not interrupt:
            self.maintain()  # Commit due settlements independently of the next attempted grant.
        client_id = message_id or str(uuid.uuid5(uuid.NAMESPACE_URL, self.run_id + "/" + event_id))
        while True:
            row = self._get(event_id)
            active = None if row and row["state"] != "ready" else self.active(thread_id)
            row, fresh = self._prepare(thread_id, text, event_id, human, interrupt, client_id, active)
            if row["state"] == "acknowledged":
                return self._receipt(row)
            if not fresh:
                self.reconcile(thread_id)
                row = self._get(event_id)
                if row["state"] == "acknowledged":
                    return self._receipt(row)
                raise OutcomeUnknown("the Codex delivery is awaiting its original receipt", details={"event_id": event_id})
            method = row["method"]
            if interrupt:
                params = {"threadId": thread_id, "turnId": active}
            else:
                params = {"threadId": thread_id, "input": [{"type": "text", "text": text, "text_elements": []}],
                          "clientUserMessageId": client_id}
                if active:
                    params["expectedTurnId"] = active
            if not interrupt and self.window:
                # A writer or host read can consume the final seconds. No RPC has left GX yet.
                try:
                    research_window.require_open(self.window)
                except HoldActive:
                    self._refused(event_id, reason="Research admission closed before native send")
                    raise
            try:
                response = self.roots._request(method, params)
            except AppServerResponseError as exc:
                if method == "turn/start" and activity.rate_refusal(exc.data):
                    with store.transaction(
                        self.conn, transaction_owner="RootDelivery", operation="record_rate_refusal", run_id=self.run_id,
                    ):
                        latest = self._get(event_id)
                        if latest["state"] == "acknowledged":
                            return self._receipt(latest)
                        self._refused(event_id)
                        denied = activity.rejected_start(self.conn, self.roots._binding(thread_id), event_id, error=exc.data)
                    raise denied from exc
                if method == "turn/steer" and _idle_refusal(exc, "steer"):
                    # The protocol explicitly refused this input. The next iteration samples the live turn again.
                    self._refused(event_id)
                    if self.active(thread_id) == active:
                        raise HoldActive("Codex has not yet published the new active-turn state") from exc
                    continue
                if method == "turn/interrupt" and _idle_refusal(exc, "interrupt") and self.active(thread_id) != active:
                    response = {}
                else:
                    if exc.code in (-32600, -32601, -32602):
                        self._refused(event_id)
                    raise
            turn_id = (response.get("turn") or {}).get("id") if method == "turn/start" else response.get("turnId", active)
            if not turn_id or (active and turn_id != active):
                raise OutcomeUnknown("Codex did not return the expected turn receipt")
            with store.transaction(
                self.conn, transaction_owner="RootDelivery", operation="acknowledge_delivery", run_id=self.run_id,
            ):
                self._ack(event_id, turn_id)
            receipt = self._receipt(self._get(event_id))
            if receipt["method"] == "turn/start" and not human and self.roots._binding(thread_id).get("task_id"):
                self.roots._goal_for_budget(thread_id, receipt["token_budget"])
            return receipt
