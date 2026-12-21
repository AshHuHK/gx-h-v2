"""Step 19 (Phase 7) Track 7A-1 deterministic 8-group native-child lifecycle & ownership regression suite."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from gx_core.capabilities import shipped
from gx_core.domain import clock
from gx_core.errors import ScopeDenied
from gx_core.hostobs.app_server_client import AppServerClient, AppServerDeliveryPaused, AppServerResponseError, ReceivedMessage
from gx_core.p0 import evidence_delivery, response_attribution, roots as p0_roots
from gx_core.persistence import store
from tests import scripted_read_transport


class _MemoryTransport:
    """Deterministic in-memory wire transport for real AppServerClient pause_callbacks/resume_callbacks testing."""

    def __init__(self) -> None:
        self.incoming: list[bytes] = []
        self.outbound: list[dict] = []
        self.on_write = None
        self.closed = False

    @property
    def read_fds(self):
        return ()

    @property
    def has_buffered_input(self) -> bool:
        return bool(self.incoming)

    def push(self, msg: dict) -> None:
        self.incoming.append((json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8"))

    def write_line(self, line: bytes, _timeout: float) -> None:
        msg = json.loads(line.decode("utf-8"))
        self.outbound.append(msg)
        if self.on_write:
            self.on_write(msg)

    def read_line(self, _timeout: float) -> bytes:
        if not self.incoming:
            raise TimeoutError("empty")
        return self.incoming.pop(0)

    def close(self) -> None:
        self.closed = True


def _seed_child(conn, run_id, parent_thread, owner_turn, child_id, child_turn, *, verified=1, awaiting_call_id=None, seed_usage=True):
    with store.transaction(conn, transaction_owner="Step19Test", operation="seed_child", run_id=run_id):
        conn.execute(
            "INSERT OR REPLACE INTO p0_native_child_meters"
            "(child_id,run_id,root_id,parent_id,owner_turn,metadata_verified,awaiting_turn,awaiting_call_id) "
            "VALUES(?,?,?,?,?,?,0,?)",
            (child_id, run_id, parent_thread, parent_thread, owner_turn, verified, awaiting_call_id),
        )
        if seed_usage:
            conn.execute(
                "INSERT OR REPLACE INTO p0_native_child_usage(child_id,turn_id,owner_turn,prior_tokens,terminal) VALUES(?,?,?,0,0)",
                (child_id, child_turn, owner_turn),
            )


class Step19Phase7LifecycleTests(unittest.TestCase):
    def _open_study(self, tmp: Path):
        data_file = tmp / "obs.json"
        data_file.write_text(json.dumps({"series": [{"t": 0, "v": 1.0}, {"t": 1, "v": 2.5}], "meta": {"unit": "kWh"}}), encoding="utf-8")
        return ResearchStudy(tmp / "run", spec_updates={
            "input_files": [{"role": "raw_record", "path": str(data_file)}],
            "capabilities": [shipped.GRID],
        })

    # Group 1 + 2: Parent commit, rollback safety, reused Lead thread taking task B (7-receipt misattribution -> 0),
    #              AND Window #2 (produce_read after A->B rebind keeps PRODUCED & CONFIRMED strictly on A!)
    def test_01_commit_interrupt_rebind_zero_misattribution_and_window2_frozen_produced(self):
        with tempfile.TemporaryDirectory() as td:
            with self._open_study(Path(td)) as s:
                conn, rid, lead = s.conn, s.run_id, s.lead
                task_a = lead.task_id
                turn_a = lead.turn
                ref = s.materials[0]
                child_id, child_turn = "child-a", "ct-a1"
                _seed_child(conn, rid, lead.thread, turn_a, child_id, child_turn)
                s.roots._child_turns[child_id] = child_turn

                # 1. Legal read on task A succeeds & produces receipt attributed to task A
                res = scripted_read_transport.call(
                    s.roots, {"threadId": child_id, "turnId": child_turn, "callId": "ok-a1", "tool": "gx_read_artifact", "arguments": {"ref": ref}},
                )
                self.assertIn("series", res)

                # 2. Window #2 test: simulate parent rebinding to task B BETWEEN _perform_call (verified on A) and produce_read!
                task_b = "gxt_synthetic_task_b"
                orig_task = dict(conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_a,)).fetchone())
                orig_task["task_id"] = task_b
                cols = list(orig_task)
                with store.transaction(conn, transaction_owner="Step19Test", operation="seed_task_b", run_id=rid):
                    conn.execute(f"INSERT INTO tasks({','.join(cols)}) VALUES({','.join('?' * len(cols))})", [orig_task[c] for c in cols])
                orig_perform = s.roots._perform_call
                rebound_done = []

                def rebind_mid_call(p, *, pool_id=None, observation=None):
                    ans = orig_perform(p, pool_id=pool_id, observation=observation)
                    if not rebound_done:
                        rebound_done.append(True)
                        with store.transaction(conn, transaction_owner="Step19Test", operation="rebind_b", run_id=rid):
                            conn.execute("UPDATE p0_roots SET task_id=? WHERE thread_id=?", (task_b, lead.thread))
                    return ans

                with patch.object(s.roots, "_perform_call", side_effect=rebind_mid_call):
                    s.roots._call({"threadId": child_id, "turnId": child_turn, "callId": "win2-a", "tool": "gx_read_artifact", "arguments": {"ref": ref}})

                # Verify PRODUCED event for win2-a is attributed to task_a, NEVER task_b!
                prod_row = conn.execute(
                    "SELECT json_extract(payload_json, '$.task_id') FROM events "
                    "WHERE run_id=? AND kind='gx.evidence.tool_result_produced' AND json_extract(payload_json,'$.call_id')='win2-a'",
                    (rid,),
                ).fetchone()
                self.assertIsNotNone(prod_row)
                self.assertEqual(prod_row[0], task_a)

                # 3. Synthetic 7-receipt cross-task misattribution test: parent thread is now on task_b;
                #    7 old child calls MUST ALL fail with originating_task_ended & retryable=False, 0 attributed to task_b!
                for i in range(7):
                    with self.assertRaises(ScopeDenied) as ctx:
                        s.roots._call({"threadId": child_id, "turnId": child_turn, "callId": f"stale-{i}", "tool": "gx_read_artifact", "arguments": {"ref": ref}})
                    self.assertEqual(ctx.exception.details.get("reason"), "originating_task_ended")
                    self.assertIs(ctx.exception.details.get("retryable"), False)
                    status, projected = s.roots._project_refusal("gx_read_artifact", ctx.exception, "ERROR", {"path": "native_child"})
                    self.assertEqual(status, "SCOPE_DENIED")
                    self.assertEqual(projected["reason"], "originating_task_ended")
                    self.assertIs(projected["retryable"], False)
                    _, other_proj = s.roots._project_refusal("gx_read_artifact", ScopeDenied("other", details={"reason": "artifact_not_authorized", "retryable": True}), "ERROR", {"path": "native_child"})
                    self.assertNotIn("retryable", other_proj)
                    diag = json.loads(response_attribution._diagnostic(
                        {"path": "native_child", "code": status, "details": ctx.exception.details, "pool_id": "oauth"},
                        status, {"ref": ref},
                    ))
                    self.assertEqual(diag["reason"], "originating_task_ended")

                misattributed = conn.execute(
                    "SELECT COUNT(*) FROM events WHERE run_id=? AND kind IN ('gx.evidence.tool_result_produced','gx.evidence.delivered') "
                    "AND json_extract(payload_json,'$.task_id')=?",
                    (rid, task_b),
                ).fetchone()[0]
                self.assertEqual(misattributed, 0)

                # Restore binding to task_a and verify rollback sends nothing vs commit enqueues interrupt!
                with store.transaction(conn, transaction_owner="Step19Test", operation="restore_a", run_id=rid):
                    conn.execute("UPDATE p0_roots SET task_id=? WHERE thread_id=?", (task_a, lead.thread))
                try:
                    with store.transaction(conn, transaction_owner="Step19Test", operation="rollback_check", run_id=rid):
                        s.roots.delivery.enqueue_ended_child_interrupts(task_a, 1, thread_id=lead.thread)
                        raise RuntimeError("simulated rollback")
                except RuntimeError:
                    pass
                self.assertIsNone(conn.execute("SELECT 1 FROM p0_meter_interrupts WHERE thread_id=?", (child_id,)).fetchone())

                with store.transaction(conn, transaction_owner="Step19Test", operation="commit_check", run_id=rid):
                    s.roots.delivery.enqueue_ended_child_interrupts(task_a, 1, thread_id=lead.thread)
                int_row = conn.execute("SELECT reason, sent_at, ended_at FROM p0_meter_interrupts WHERE thread_id=? AND turn_id=?", (child_id, child_turn)).fetchone()
                self.assertEqual(tuple(int_row), ("originating_task_ended", None, None))

    # Group 3: v6_decisions-only negative test (MUST NOT authorize) + turn/start precedence over different-task turn/steer
    def test_02_v6_decisions_never_authorizes_and_start_wins_over_steer(self):
        with tempfile.TemporaryDirectory() as td:
            with self._open_study(Path(td)) as s:
                conn, rid, lead = s.conn, s.run_id, s.lead
                ref = s.materials[0]
                # Case A: ONLY v6_decisions matches orphan_turn (no p0_root_deliveries / assigned row) -> MUST NOT authorize!
                orphan_turn = "turn-decided-only"
                ctx_ref = conn.execute("SELECT context_ref FROM v6_decision_tasks WHERE task_id=?", (lead.task_id,)).fetchone()[0]
                with store.transaction(conn, transaction_owner="Step19Test", operation="seed_dec_only", run_id=rid):
                    conn.execute(
                        "INSERT INTO v6_decisions(decision_ref,run_id,task_id,context_ref,lease_id,thread_id,turn_id,call_id,request_json,receipt_json) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (ref, rid, lead.task_id, ctx_ref, lead.lease_id, lead.thread, orphan_turn, "c_dec", "{}", "{}"),
                    )
                _seed_child(conn, rid, lead.thread, orphan_turn, "child-dec-only", "ct-dec")
                s.roots._child_turns["child-dec-only"] = "ct-dec"
                self.assertIsNone(s.roots.delivery.turn_ownership(lead.thread, orphan_turn))
                with self.assertRaises(ScopeDenied) as ctx:
                    s.roots._call({"threadId": "child-dec-only", "turnId": "ct-dec", "callId": "c1", "tool": "gx_read_artifact", "arguments": {"ref": ref}})
                self.assertEqual(ctx.exception.details.get("reason"), "originating_task_ended")

                # Case B: turn/start for task A cannot be overwritten by a later turn/steer for task B!
                with store.transaction(conn, transaction_owner="Step19Test", operation="steer_conflict", run_id=rid):
                    conn.execute(
                        "INSERT INTO p0_root_deliveries(run_id,event_id,thread_id,client_id,text_sha256,human,interrupt,state,method,turn_id) "
                        "VALUES(?, 'steer-conflict', ?, 'c-steer', '00', 0, 0, 'acknowledged', 'turn/steer', ?)",
                        (rid, lead.thread, lead.turn),
                    )
                    store.append_event(conn, run_id=rid, kind="gx.native_input.assigned", subject_kind="native_input",
                                       subject_id="steer-conflict", actor=lead.thread,
                                       payload={"task_id": "gxt_other_task", "attempt": 1, "pool_id": "oauth", "thread_id": lead.thread})
                orig = s.roots.delivery.turn_ownership(lead.thread, lead.turn)
                self.assertIsNotNone(orig)
                self.assertEqual(orig["task_id"], lead.task_id)

    # Group 4 + 5 + 6: Same-task continuation allowed; attempt lapse fences old attempt; multi-turn meter drift cannot spoof
    def test_03_same_task_continuation_attempt_lapse_and_meter_drift_guard(self):
        with tempfile.TemporaryDirectory() as td:
            with self._open_study(Path(td)) as s:
                conn, rid, lead = s.conn, s.run_id, s.lead
                ref = s.materials[0]
                child_id, t1 = "child-cont", "ct-1"
                _seed_child(conn, rid, lead.thread, lead.turn, child_id, t1)
                s.roots._child_turns[child_id] = t1

                # Parent advances to a second turn T2 within the SAME (task_id, attempt=1, pool_id) -> child from T1 still allowed!
                s.roots.active_turns[lead.thread] = "turn-t2-same-task"
                res = s.roots._call({"threadId": child_id, "turnId": t1, "callId": "cont-ok", "tool": "gx_read_artifact", "arguments": {"ref": ref}})
                self.assertIn("series", res)

                # Multi-turn meter drift: meter.owner_turn moves to another turn with awaiting_call_id set;
                # unknown child turn ct-2 MUST NOT fall back to meter.owner_turn -> verifying_native_child!
                with store.transaction(conn, transaction_owner="Step19Test", operation="meter_drift", run_id=rid):
                    conn.execute("UPDATE p0_native_child_meters SET owner_turn='turn-moved', awaiting_call_id='call-wake' WHERE child_id=?", (child_id,))
                s.roots._child_turns[child_id] = "ct-2"
                with self.assertRaises(ScopeDenied) as drift_err:
                    s.roots._call({"threadId": child_id, "turnId": "ct-2", "callId": "drift-1", "tool": "gx_read_artifact", "arguments": {"ref": ref}})
                self.assertEqual(drift_err.exception.details.get("reason"), "verifying_native_child")
                self.assertIs(drift_err.exception.details.get("retryable"), True)

                # Meanwhile original t1 STILL uses its frozen p0_native_child_usage.owner_turn (= lead.turn), NOT meter's moved owner_turn!
                s.roots._child_turns[child_id] = t1
                res2 = s.roots._call({"threadId": child_id, "turnId": t1, "callId": "t1-still-ok", "tool": "gx_read_artifact", "arguments": {"ref": ref}})
                self.assertIn("series", res2)

                # Attempt lapse (attempt 1 -> attempt 2): old attempt-1 child rejected as originating_task_ended & queued by scan!
                with store.transaction(conn, transaction_owner="Step19Test", operation="lapse_attempt", run_id=rid):
                    conn.execute("UPDATE tasks SET attempt=2 WHERE task_id=?", (lead.task_id,))
                with self.assertRaises(ScopeDenied) as lapse_err:
                    s.roots._call({"threadId": child_id, "turnId": t1, "callId": "lapsed-1", "tool": "gx_read_artifact", "arguments": {"ref": ref}})
                self.assertEqual(lapse_err.exception.details.get("reason"), "originating_task_ended")
                with store.transaction(conn, transaction_owner="Step19Test", operation="scan_lapsed", run_id=rid):
                    s.roots.delivery.enqueue_ended_child_interrupts()
                self.assertIsNotNone(conn.execute("SELECT 1 FROM p0_meter_interrupts WHERE thread_id=? AND turn_id=? AND reason='originating_task_ended'", (child_id, t1)).fetchone())

    # Group 7: Real AppServerClient pause_callbacks / resume_callbacks burst test (12/12 verified + error release + positive unverified rejection)
    def test_04_pause_resume_callbacks_12_burst_error_release_and_unverified_control(self):
        # 1. 12 queued child tool calls deferred while targeted thread/read verification completes -> 12/12 authorized!
        for fail_verify in (False, True):
            with self.subTest(fail_verify=fail_verify):
                tr = _MemoryTransport()
                verified = [False]
                outcomes: list[bool] = []

                def on_notify(received):
                    if received.message.get("method") == "turn/started":
                        client.pause_callbacks()

                def on_request(received):
                    outcomes.append(bool(verified[0]))
                    return {"success": bool(verified[0]), "contentItems": []}

                client = AppServerClient(transport=tr, on_notification=on_notify, on_server_request=on_request, default_timeout=2.0)
                client.start()

                def responder(msg):
                    if msg.get("method") == "thread/read":
                        if fail_verify:
                            tr.push({"id": msg["id"], "error": {"code": -32000, "message": "boom"}})
                        else:
                            tr.push({"id": msg["id"], "result": {"thread": {"id": "c1"}}})

                tr.on_write = responder
                # Queue turn/started + 12 child tool callbacks before verification response arrives
                tr.push({"method": "turn/started", "params": {"threadId": "c1", "turn": {"id": "t1"}}})
                for i in range(12):
                    tr.push({"id": f"cb-{i}", "method": "item/tool/call", "params": {"threadId": "c1", "turnId": "t1", "callId": f"k-{i}", "tool": "gx_read_artifact", "arguments": {"ref": "r"}}})

                with self.assertRaises(AppServerDeliveryPaused):
                    client.pump_once(timeout=1.0)
                self.assertTrue(client.callbacks_paused)
                self.assertEqual(outcomes, [])
                try:
                    try:
                        client.request("thread/read", {"threadId": "c1"}, timeout=1.0)
                        verified[0] = True
                    except AppServerResponseError:
                        verified[0] = False
                finally:
                    client.resume_callbacks(timeout=1.0)
                self.assertFalse(client.callbacks_paused)
                self.assertEqual(len(outcomes), 12)
                self.assertEqual(sum(outcomes), 0 if fail_verify else 12)
                self.assertEqual(client.pending_ids, ())

        # 1b. End-to-end Roots.poll() wiring with real AppServerClient: spawn + 12 child tool callbacks -> 12/12 pass!
        with tempfile.TemporaryDirectory() as td:
            with self._open_study(Path(td)) as s:
                tr = _MemoryTransport()
                child_id, ct = "child-burst", "ct-burst"
                ref = s.materials[0]
                tool_replies: list[dict] = []

                client = AppServerClient(
                    transport=tr,
                    on_notification=lambda received: s.roots._observe(received),
                    on_server_request=lambda received: s.roots._callback(received),
                    default_timeout=2.0,
                )
                client.start()
                s.roots.client = client
                s.roots.clients = {}

                def responder(msg):
                    if "id" in msg and "method" not in msg:
                        tool_replies.append(msg)
                        return
                    m = msg.get("method")
                    if m == "thread/read":
                        tr.push({"id": msg["id"], "result": {"thread": {
                            "id": child_id, "parentThreadId": s.lead.thread, "sessionId": s.lead.thread,
                            "status": {"type": "active"},
                            "source": {"subAgent": {"thread_spawn": {"parent_thread_id": s.lead.thread, "depth": 1}}},
                            "turns": [{"id": ct, "rootTurnId": s.lead.turn, "status": "inProgress", "items": [], "itemsView": "full"}],
                        }}})
                    elif m == "thread/turns/list":
                        tr.push({"id": msg["id"], "result": {"data": [{"id": ct, "rootTurnId": s.lead.turn, "status": "inProgress"}]}})

                tr.on_write = responder
                # Parent spawns child -> turn/started + 12 immediate child gx_read_artifact calls arrive before verification!
                tr.push({"method": "item/completed", "params": {"threadId": s.lead.thread, "turnId": s.lead.turn, "item": {
                    "type": "collabAgentToolCall", "tool": "spawnAgent", "status": "completed",
                    "senderThreadId": s.lead.thread, "receiverThreadIds": [child_id], "id": "sp-1",
                }}})
                tr.push({"method": "turn/started", "params": {"threadId": child_id, "turn": {"id": ct, "rootTurnId": s.lead.turn}}})
                for i in range(12):
                    tr.push({"id": f"c-cb-{i}", "method": "item/tool/call", "params": {
                        "threadId": child_id, "turnId": ct, "callId": f"burst-{i}",
                        "tool": "gx_read_artifact", "arguments": {"ref": ref},
                    }})
                self.assertTrue(s.roots.poll(seconds=0.05))
                self.assertFalse(client.callbacks_paused)
                self.assertEqual(len(tool_replies), 12)
                self.assertTrue(all(r["result"].get("success") is True for r in tool_replies), tool_replies[:2])

        # 2. Positive control: unverified child (metadata_verified=0) MUST STILL be rejected!
        with tempfile.TemporaryDirectory() as td:
            with self._open_study(Path(td)) as s:
                _seed_child(s.conn, s.run_id, s.lead.thread, s.lead.turn, "unverified-child", "ut1", verified=0)
                s.roots._child_turns["unverified-child"] = "ut1"
                with self.assertRaises(ScopeDenied) as unv:
                    s.roots._call({"threadId": "unverified-child", "turnId": "ut1", "callId": "u1", "tool": "gx_read_artifact", "arguments": {"ref": s.materials[0]}})
                self.assertEqual(unv.exception.details.get("reason"), "verifying_native_child")
                self.assertIs(unv.exception.details.get("retryable"), True)

    # Group 8: Dual-pool isolation + positive child json_index & json_pointer read-event controls
    def test_05_dual_pool_isolation_and_child_structured_read_positive_controls(self):
        with tempfile.TemporaryDirectory() as td:
            with self._open_study(Path(td)) as s:
                conn, rid, lead = s.conn, s.run_id, s.lead
                ref = s.materials[0]
                child_id, ct = "child-v2", "ct-v2"
                _seed_child(conn, rid, lead.thread, lead.turn, child_id, ct)
                s.roots._child_turns[child_id] = ct

                # Cross-pool child callback MUST be rejected
                with self.assertRaises(ScopeDenied):
                    s.roots._call({"threadId": child_id, "turnId": ct, "callId": "xpool", "tool": "gx_read_artifact", "arguments": {"ref": ref}}, pool_id="kimi")

                # Positive controls: child json_index + json_pointer write BOTH v6.child.artifact_read.read_view AND gx.evidence.delivered.range_spec.unit!
                idx_ans = scripted_read_transport.call(
                    s.roots, {"threadId": child_id, "turnId": ct, "callId": "c-idx", "tool": "gx_read_artifact", "arguments": {"ref": ref, "view": "index"}},
                )
                self.assertEqual(idx_ans.get("schema"), "gx.artifact.json_index/1")
                ptr_ans = scripted_read_transport.call(
                    s.roots, {"threadId": child_id, "turnId": ct, "callId": "c-ptr", "tool": "gx_read_artifact", "arguments": {"ref": ref, "json_pointer": "/meta"}},
                )
                self.assertEqual(ptr_ans.get("schema"), "gx.artifact.json_projection/1")
                self.assertEqual(ptr_ans.get("value"), {"unit": "kWh"})

                read_views = [
                    json.loads(r[0]).get("read_view")
                    for r in conn.execute("SELECT payload_json FROM events WHERE run_id=? AND kind='v6.child.artifact_read' AND actor=? ORDER BY event_id", (rid, child_id)).fetchall()
                ]
                self.assertEqual(read_views, ["gx.artifact.json_index/1", "gx.artifact.json_projection/1"])

                units = [
                    (json.loads(r[0]).get("range_spec") or {}).get("unit")
                    for r in conn.execute("SELECT payload_json FROM events WHERE run_id=? AND kind='gx.evidence.delivered' AND actor=? ORDER BY event_id", (rid, child_id)).fetchall()
                ]
                self.assertEqual(units, ["json_index", "json_pointer"])

    # Group 9: Codex CoreCheck R01 — concurrent same-pool A+B (6+6 interleaved), B failure isolation, bounded pause (no page-2 while paused), dual-pool & exception release
    def test_06_concurrent_same_pool_children_bounded_pause_and_dual_pool_release(self):
        # 1 & 2. Same-pool spawn A, spawn B, started A, started B, interleaved 6 reads A + 6 reads B (both B valid and B genuinely invalid)
        for fail_b in (False, True):
            with self.subTest(fail_b=fail_b):
                with tempfile.TemporaryDirectory() as td:
                    with self._open_study(Path(td)) as s:
                        tr = _MemoryTransport()
                        ref = s.materials[0]
                        replies: list[dict] = []
                        rpcs: list[tuple[str, dict, bool]] = []
                        client = AppServerClient(
                            transport=tr,
                            on_notification=lambda received: s.roots._observe(received),
                            on_server_request=lambda received: s.roots._callback(received),
                            default_timeout=2.0,
                        )
                        client.start()
                        s.roots.client = client
                        s.roots.clients = {}

                        def responder(msg):
                            if "id" in msg and "method" not in msg:
                                replies.append(msg)
                                return
                            m, p = msg.get("method"), msg.get("params") or {}
                            rpcs.append((m, dict(p), bool(client.callbacks_paused)))
                            if m == "thread/read":
                                cid = p["threadId"]
                                if fail_b and cid == "child-B":
                                    tr.push({"id": msg["id"], "error": {"code": -32000, "message": "unknown thread"}})
                                else:
                                    # Also test turns=[] during pause: MUST NOT paginate turns/list or items/list while paused!
                                    tr.push({"id": msg["id"], "result": {"thread": {
                                        "id": cid, "parentThreadId": s.lead.thread, "sessionId": s.lead.thread,
                                        "status": {"type": "active"},
                                        "source": {"subAgent": {"thread_spawn": {"parent_thread_id": s.lead.thread, "depth": 1}}},
                                        "turns": [],
                                    }}})
                            elif m == "thread/turns/list":
                                cur = p.get("cursor")
                                if not cur:
                                    tr.push({"id": msg["id"], "result": {
                                        "data": [{"id": "ct-old-1", "rootTurnId": s.lead.turn, "status": "completed", "completedAt": 1}],
                                        "nextCursor": "p2",
                                    }})
                                else:
                                    tr.push({"id": msg["id"], "result": {
                                        "data": [{"id": "ct-old-2", "rootTurnId": s.lead.turn, "status": "completed", "completedAt": 2}],
                                    }})
                            elif m == "thread/items/list":
                                tr.push({"id": msg["id"], "result": {"data": []}})

                        tr.on_write = responder
                        for cid, sp_id in (("child-A", "sp-A"), ("child-B", "sp-B")):
                            tr.push({"method": "item/completed", "params": {"threadId": s.lead.thread, "turnId": s.lead.turn, "item": {
                                "type": "collabAgentToolCall", "tool": "spawnAgent", "status": "completed",
                                "senderThreadId": s.lead.thread, "receiverThreadIds": [cid], "id": sp_id,
                            }}})
                        tr.push({"method": "turn/started", "params": {"threadId": "child-A", "turn": {"id": "t-A", "rootTurnId": s.lead.turn}}})
                        tr.push({"method": "turn/started", "params": {"threadId": "child-B", "turn": {"id": "t-B", "rootTurnId": s.lead.turn}}})
                        for i in range(6):
                            tr.push({"id": f"a-{i}", "method": "item/tool/call", "params": {
                                "threadId": "child-A", "turnId": "t-A", "callId": f"ca-{i}",
                                "tool": "gx_read_artifact", "arguments": {"ref": ref},
                            }})
                            tr.push({"id": f"b-{i}", "method": "item/tool/call", "params": {
                                "threadId": "child-B", "turnId": "t-B", "callId": f"cb-{i}",
                                "tool": "gx_read_artifact", "arguments": {"ref": ref},
                            }})

                        self.assertTrue(s.roots.poll(seconds=0.05))
                        self.assertFalse(client.callbacks_paused)
                        # Every call replied strictly once
                        reply_ids = [r["id"] for r in replies]
                        self.assertEqual(len(reply_ids), 12)
                        self.assertEqual(len(set(reply_ids)), 12)
                        a_ok = [r["result"].get("success") is True for r in replies if r["id"].startswith("a-")]
                        b_ok = [r["result"].get("success") is True for r in replies if r["id"].startswith("b-")]
                        self.assertEqual(sum(a_ok), 6, f"A must succeed 6/6 regardless of fail_b={fail_b}")
                        if not fail_b:
                            self.assertEqual(sum(b_ok), 6, "B must succeed 6/6 in same poll")
                        else:
                            self.assertEqual(sum(b_ok), 0, "Invalid B must fail 6/6")
                            b_bodies = [json.loads(r["result"]["contentItems"][0]["text"]) for r in replies if r["id"].startswith("b-")]
                            self.assertTrue(all(body.get("reason") == "verifying_native_child" and body.get("retryable") is True for body in b_bodies))
                        # Zero turns/list or items/list history pagination while callbacks_paused was True!
                        paused_paginations = [x for x in rpcs if x[2] and x[0] in ("thread/turns/list", "thread/items/list")]
                        self.assertEqual(paused_paginations, [], f"Unbounded history pagination occurred while paused: {paused_paginations}")

        # 3. Missed-spawn thread/items/list pagination: page 2 (cursor='p2') MUST NOT run while callbacks_paused; runs AFTER pause released!
        with tempfile.TemporaryDirectory() as td:
            with self._open_study(Path(td)) as s:
                tr = _MemoryTransport()
                ref = s.materials[0]
                rpcs: list[tuple[str, dict, bool]] = []
                client = AppServerClient(
                    transport=tr,
                    on_notification=lambda received: s.roots._observe(received),
                    on_server_request=lambda received: s.roots._callback(received),
                    default_timeout=2.0,
                )
                client.start()
                s.roots.client = client
                s.roots.clients = {}

                def responder(msg):
                    if "id" in msg and "method" not in msg:
                        return
                    m, p = msg.get("method"), msg.get("params") or {}
                    rpcs.append((m, dict(p), bool(client.callbacks_paused)))
                    if m == "thread/read":
                        tr.push({"id": msg["id"], "result": {"thread": {
                            "id": "child-p2", "parentThreadId": s.lead.thread, "sessionId": s.lead.thread,
                            "status": {"type": "active"},
                            "source": {"subAgent": {"thread_spawn": {"parent_thread_id": s.lead.thread, "depth": 1}}},
                            "turns": [],
                        }}})
                    elif m == "thread/items/list":
                        if p.get("threadId") != s.lead.thread:
                            tr.push({"id": msg["id"], "result": {"data": []}})
                        elif not p.get("cursor"):
                            tr.push({"id": msg["id"], "result": {"data": [], "nextCursor": "p2"}})
                        else:
                            tr.push({"id": msg["id"], "result": {"data": [{
                                "turnId": s.lead.turn,
                                "item": {
                                    "type": "collabAgentToolCall", "tool": "spawnAgent", "status": "completed",
                                    "senderThreadId": s.lead.thread, "receiverThreadIds": ["child-p2"], "id": "sp-p2",
                                },
                            }]}})
                    elif m == "thread/turns/list":
                        tr.push({"id": msg["id"], "result": {"data": [{"id": "t-p2", "rootTurnId": s.lead.turn, "status": "inProgress"}]}})

                tr.on_write = responder
                # Missed spawn notification -> tool call directly triggers pause + discovery
                tr.push({"id": "p2-call", "method": "item/tool/call", "params": {
                    "threadId": "child-p2", "turnId": "t-p2", "callId": "cp2-1",
                    "tool": "gx_read_artifact", "arguments": {"ref": ref},
                }})
                self.assertTrue(s.roots.poll(seconds=0.05))
                self.assertFalse(client.callbacks_paused)
                # Page 2 MUST NOT have been requested while paused!
                self.assertEqual([x for x in rpcs if x[2] and x[1].get("cursor") == "p2"], [])
                # Next poll runs unpaused recovery at start of poll() and fetches cursor='p2' with callbacks_paused=False!
                tr.push({"method": "thread/noop", "params": {}})
                s.roots.poll(seconds=0.01)
                p2_calls = [x for x in rpcs if x[0] == "thread/items/list" and x[1].get("cursor") == "p2"]
                self.assertTrue(p2_calls, f"Expected unpaused page-2 recovery; rpcs={rpcs}")
                self.assertTrue(all(paused is False for _, _, paused in p2_calls))
                meter = s.roots._child_meter("child-p2")
                self.assertIsNotNone(meter)
                self.assertEqual(meter["metadata_verified"], 1)

        # 4. Dual-pool exception-release regression: if verify_descendants raises, ALL paused pool clients are released!
        with tempfile.TemporaryDirectory() as td:
            with self._open_study(Path(td)) as s:
                tr1, tr2 = _MemoryTransport(), _MemoryTransport()
                c1 = AppServerClient(transport=tr1, default_timeout=2.0).start()
                c2 = AppServerClient(transport=tr2, default_timeout=2.0).start()
                s.roots.client = c1
                s.roots.clients = {"oauth": c1, "kimi": c2}
                c1.pause_callbacks()
                c2.pause_callbacks()
                s.roots._pending_child_reads["child-err"] = (None, "oauth")
                _seed_child(s.conn, s.run_id, s.lead.thread, s.lead.turn, "child-err", "te", verified=0)
                orig_verify = s.roots.delivery.verify_descendants

                def boom(*args, **kwargs):
                    raise RuntimeError("injected verify error")

                s.roots.delivery.verify_descendants = boom
                try:
                    with self.assertRaises(RuntimeError):
                        s.roots._verify_child_reads(allow_repause=True)
                finally:
                    s.roots.delivery.verify_descendants = orig_verify
                self.assertFalse(c1.callbacks_paused)
                self.assertFalse(c2.callbacks_paused)
                self.assertFalse(s.roots._allow_callback_pause)

    # Group 10: Codex CoreCheck R02 — routine unpaused poll() recovers transient verify failures & missed child terminal
    def test_07_unpaused_poll_recovers_transient_verify_failure_and_missed_child_terminal(self):
        # 1. Transient thread/read failure -> parent attempt 1->2 -> routine unpaused poll() after 1s throttle verifies & queues interrupt ONCE
        from tests import test_p0_roots
        f = test_p0_roots.DurableRoots()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.child_research()
        f.child_spawn()
        calls = [0]

        def flaky(method, params):
            if method == "thread/read":
                calls[0] += 1
                if calls[0] == 1:
                    raise AppServerResponseError(ReceivedMessage(1, {"id": 1, "error": {"code": -32000, "message": "transient thread/read timeout"}}))
                return {"thread": {
                    **f.child_facts(),
                    "status": {"type": "active"},
                    "turns": [{"id": "ct", "rootTurnId": "turn", "status": "inProgress", "items": [], "itemsView": "full"}],
                }}
            if method == "turn/interrupt":
                return {}
            return {"data": []}

        f.roots._request = flaky
        # First poll hits transient error -> metadata_verified stays 0, _pending_child_reads drained
        f.roots.poll(seconds=0.01)
        self.assertEqual(calls[0], 1)
        self.assertEqual(f.roots._child_meter("child")["metadata_verified"], 0)
        self.assertEqual(f.roots._pending_child_reads, {})

        # Parent attempt advances 1 -> 2, and 1s verify throttle expires -> routine poll() with empty pending recovers & enqueues interrupt ONCE!
        with store.transaction(f.conn):
            f.conn.execute("UPDATE tasks SET attempt=2 WHERE task_id=?", (f.task,))
        f.roots.delivery._verify_after["child"] = time.monotonic() - 1.0
        f.roots.poll(seconds=0.01)
        self.assertEqual(calls[0], 2)
        self.assertEqual(f.roots._child_meter("child")["metadata_verified"], 1)
        ints = f.conn.execute(
            "SELECT reason, sent_at FROM p0_meter_interrupts WHERE thread_id='child' AND turn_id='ct'"
        ).fetchall()
        self.assertEqual(len(ints), 1)
        self.assertEqual(ints[0]["reason"], "originating_task_ended")

        # 2. Verified child misses turn/completed while parent reservation HELD -> routine unpaused poll() recovers terminal=1 & zero duplicate RPCs!
        with tempfile.TemporaryDirectory() as td:
            with self._open_study(Path(td)) as s:
                conn, rid, lead = s.conn, s.run_id, s.lead
                child_id, ct = "child-missed-end", "ct-end"
                _seed_child(conn, rid, lead.thread, lead.turn, child_id, ct, verified=1)
                s.roots._child_turns[child_id] = ct
                from gx_core import budgets
                bref = conn.execute("SELECT budget_ref FROM runs WHERE run_id=?", (rid,)).fetchone()[0]
                res_ref = budgets.reserve(conn, budget_ref=bref, subject_kind="native_turn", subject_id="test-held-child", amounts={"tokens": 100}, actor="test")["reservation_ref"]
                with store.transaction(conn):
                    conn.execute(
                        "UPDATE p0_root_deliveries SET reservation_ref=? WHERE run_id=? AND thread_id=? AND turn_id=?",
                        (res_ref, rid, lead.thread, lead.turn),
                    )
                s.roots.client = f.roots.client  # stub client with run_until=no-op
                s.roots.clients = {}
                read_calls = [0]

                def recover_end(method, params):
                    if method == "thread/read" and params.get("threadId") == child_id:
                        read_calls[0] += 1
                        return {"thread": {
                            "id": child_id, "parentThreadId": lead.thread, "sessionId": lead.thread,
                            "status": {"type": "idle"},
                            "source": {"subAgent": {"thread_spawn": {"parent_thread_id": lead.thread, "depth": 1}}},
                            "turns": [{"id": ct, "rootTurnId": lead.turn, "status": "completed", "completedAt": 12345, "items": [], "itemsView": "full"}],
                        }}
                    return {"data": []}

                s.roots._request = recover_end
                s.roots.delivery._verify_after.pop(child_id, None)
                self.assertTrue(s.roots.has_pending_children())
                # First unpaused poll recovers terminal=1 & has_pending_children=False!
                s.roots.poll(seconds=0.01)
                self.assertEqual(read_calls[0], 1)
                self.assertEqual(s.roots._child_usage(child_id, ct)["terminal"], 1)
                self.assertFalse(s.roots.has_pending_children())
                # Two immediate subsequent polls make zero duplicate RPCs!
                s.roots.poll(seconds=0.01)
                s.roots.poll(seconds=0.01)
                self.assertEqual(read_calls[0], 1)

    # Group 11: Claude CoreCheck R02 §4.1 — Phase 7 Core Batch 1 net LOC <= 100 & AST domain-import gate +0/-0
    def test_08_core_batch1_loc_cap_and_ast_import_gate(self):
        from tests.test_step18_phase6_stage61 import new_ast_import_violations, scan_gx_core_import_multiset

        repo_root = Path(__file__).resolve().parents[2]
        harness_root = repo_root / "gx-h"
        base_commit = "1ab28c57306f568e916d9afaf770d4bee55710ac"
        phase7_end_commit = "bc7fff9906e34714b1894f56eddfcf8e06f0f0e9"
        numstat = subprocess.check_output(
            ["git", "-C", str(repo_root), "diff", "--numstat", f"{base_commit}..{phase7_end_commit}", "--", "gx-h/gx_core"],
            text=True,
        )
        added = deleted = 0
        for line in numstat.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3 and parts[0].isdigit() and parts[1].isdigit():
                added += int(parts[0])
                deleted += int(parts[1])
        self.assertLessEqual(added - deleted, 100, f"Core Batch 1 net LOC exceeded +100 cap: +{added}/-{deleted} (net {added - deleted:+d})")
        _, observed, _ = scan_gx_core_import_multiset(harness_root / "gx_core")
        self.assertEqual(new_ast_import_violations(observed), {})
        self.assertEqual(list(harness_root.rglob("*.pyc")), [])


if __name__ == "__main__":
    unittest.main()
