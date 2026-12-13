"""Deterministic readiness test with a real Driver, two JSONL pipes and an isolated GX store."""
from contextlib import closing
import json
import os
from pathlib import Path
import select
import tempfile
import threading
import time
import unittest

from gx_core.hostobs.app_server_client import AppServerClient
from gx_core.p0 import driver, roots, schema
from gx_core.persistence import records, store


class Wire:
    def __init__(self):
        self.r, self.w = os.pipe()
        self.read_fds = (self.r,)
        self.buffer = bytearray()

    @property
    def has_buffered_stdout(self):
        return b"\n" in self.buffer

    def emit(self, data):
        os.write(self.w, json.dumps(data).encode() + b"\n")

    def write_line(self, data, timeout):
        self.handle(json.loads(data))

    def read_line(self, timeout):
        if not self.has_buffered_stdout:
            if not select.select(self.read_fds, (), (), timeout)[0]:
                raise TimeoutError("local pipe")
            self.buffer.extend(os.read(self.r, 4096))
        line, _, rest = self.buffer.partition(b"\n")
        self.buffer = rest
        return bytes(line) + b"\n"

    def close(self):
        os.close(self.r)
        os.close(self.w)


class PoolWait(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        db = self.enterContext(closing(store.open_store(directory / "gx.db")))
        schema.install(db)
        rid = records.create_run(db, objective="local", project_ref="fixture", actor="test")
        db.execute("UPDATE runs SET status='ACTIVE' WHERE run_id=?", (rid,))
        self.driver = driver.Driver(db, directory, rid)
        self.driver.offline = False
        self.roots = self.driver._native = roots.Roots(db, run_id=rid, cwd=directory)

    def exercise(self, primary, peer):
        slow, ready = Wire(), Wire()
        ack = threading.Event()
        order = []
        def worker(request):
            for i in range(3):
                ready.emit(dict(id=i, method="item/tool/call", params=dict(threadId="sibling", tool="fixture")))
            def answer():
                order.append("after" if ack.wait(.25) else "timeout")
                slow.emit({"id": request["id"], "result": {"goal": None}})
            thread = threading.Thread(target=answer)
            thread.start()
            self.addCleanup(thread.join)
        def handle(frame):
            self.assertFalse(self.driver.conn.in_transaction)
            self.assertEqual(frame.message["params"]["threadId"], "sibling")
            return {"success": True}
        def receive(response):
            self.assertTrue(response["result"]["success"])
            order.append(response["id"])
            if response["id"] == 2:
                ack.set()
        slow.handle, ready.handle = worker, receive
        pool = self.roots
        pool.clients = {primary: self.enterContext(AppServerClient(transport=slow, default_timeout=2)),
                        peer: self.enterContext(AppServerClient(transport=ready, default_timeout=2,
                                                                on_server_request=handle))}
        pool.client = pool.clients["oauth"]
        result = self.driver._native_call("connection", self.driver.rid,
            lambda r: r._request("thread/goal/get", {"threadId": "one"}, pool_id=primary))
        self.assertEqual(result, {"goal": None})
        self.assertEqual(order, [0, 1, 2, "after"])
        self.assertFalse(pool.clients[primary].pending_ids)
        self.assertEqual(pool.clients[peer].drain_events(), 3)

    def test_oauth_wait(self):
        self.exercise("oauth", "kimi")

    def test_kimi_wait(self):
        self.exercise("kimi", "oauth")

    def test_silent_timeout_is_attributed_to_original_rpc(self):
        from gx_core.hostobs.app_server_client import AppServerTimeout
        slow, ready = Wire(), Wire()
        slow.handle = lambda request: None
        client = self.enterContext(AppServerClient(transport=slow))
        other = self.enterContext(AppServerClient(transport=ready))
        with self.assertRaises(AppServerTimeout) as caught:
            client.request("thread/goal/get", {}, timeout=.025, peers=(other,))
        self.assertEqual(caught.exception.timeout_stage, "read")
        self.assertEqual(caught.exception.rpc_method, "thread/goal/get")
        self.assertEqual((caught.exception.request_id,), client.pending_ids)
        self.assertFalse(other.is_closed)

    def test_success_already_received_survives_peer_protocol_error(self):
        from gx_core.hostobs.app_server_client import AppServerProtocolError
        first, other = Wire(), Wire()
        def answer(request):
            first.emit(dict(id=request["id"], result={"ok": True}))
            other.emit({"id": 3, "result": "unsolicited"})
        first.handle = answer
        client = self.enterContext(AppServerClient(transport=first))
        peer = self.enterContext(AppServerClient(transport=other))
        self.assertEqual(client.request("thread/goal/get", {}, timeout=.5, peers=(peer,)), {"ok": True})
        self.assertFalse(client.pending_ids)
        with self.assertRaises(AppServerProtocolError):
            peer.pump_once(timeout=.5)

    def broken_pair(self, primary, peer, *, primary_ready=False, method="turn/start", bad_frame=False):
        from gx_core.hostobs.app_server_client import AppServerDisconnected

        first, other = Wire(), Wire()
        requests = []
        def send(request):
            requests.append(request)
            self.assertEqual(request["method"], method)
            other.emit({"method": "disconnect"})
            if primary_ready:
                first.emit(dict(id=request["id"], result={"accepted": True}))
        def disconnect(timeout):
            if not primary_ready:
                first.emit(dict(id=requests[0]["id"], result={"accepted": True}))
            if bad_frame:
                return b"invalid-frame\n"
            raise AppServerDisconnected("fixture EOF")
        first.handle, other.read_line = send, disconnect
        self.addCleanup(self.driver.close)
        self.driver._stack.push(self.roots)
        self.roots.clients = {
            primary: self.enterContext(AppServerClient(transport=first, default_timeout=.5)),
            peer: self.enterContext(AppServerClient(transport=other, default_timeout=.5)),
        }
        self.roots.client = self.roots.clients["oauth"]
        healthy, failed = self.roots.clients[primary], self.roots.clients[peer]
        result = self.driver._native_call("connection", self.driver.rid,
            lambda r: r._request(method, {"threadId": "one"}, pool_id=primary))
        self.assertEqual(result, {"accepted": True})
        if primary_ready:
            self.driver.conn.execute("UPDATE runs SET inputs_json=? WHERE run_id=?", (
                json.dumps({"inputs": {"p0": True, "p0_spec": {}}}), self.driver.rid))
            with closing(self.driver.passes(time.monotonic() + 5, shared=True)) as passes:
                next(passes)
                next(passes)
        self.assertIs(self.driver._native, self.roots)
        self.assertTrue(failed.is_closed)
        self.assertFalse(healthy.is_closed)
        self.assertEqual(self.driver.read_fds, first.read_fds)
        self.assertFalse(healthy.pending_ids)
        self.assertEqual(len(requests), 1)
        self.assertFalse(self.driver._backoff)
        self.assertNotIn(("connection", self.driver.rid), self.driver._waits)
        event, = self.driver.conn.execute("SELECT subject_id, reason, payload_json FROM events "
                                         "WHERE kind='p0.transport.pool_disconnected'")
        expected = "AppServerProtocolError" if bad_frame else "AppServerDisconnected"
        self.assertEqual((event["subject_id"], event["reason"]), (peer, expected))
        info = {"pool_id": peer}
        if bad_frame:
            info["io_stage"] = "read"
        self.assertEqual(json.loads(event["payload_json"]), info)

    def test_malformed_peer_does_not_interrupt_pending_rpc(self):
        self.broken_pair("oauth", "kimi", bad_frame=True)

    def test_idle_poll_quarantines_malformed_peer(self):
        self.broken_pair("kimi", "oauth", primary_ready=True, bad_frame=True)

    def test_single_pool_protocol_failure_still_propagates(self):
        from gx_core.hostobs.app_server_client import AppServerProtocolError

        d, r = self.driver, self.roots
        self.addCleanup(d.close)
        d._stack.push(r)
        r.client = self.enterContext(AppServerClient(transport=Wire()))
        r.clients = {"oauth": r.client}
        r.client.transport.handle = lambda req: os.write(r.client.transport.w, b"bad\n")

        def read(native):
            return native._request("thread/read", {}, pool_id="oauth")

        with self.assertRaises(AppServerProtocolError):
            d._native_call("connection", d.rid, read)
        self.assertTrue(r.client.is_closed)
        self.assertFalse(r._pool_retry_at)
        self.assertFalse(d._backoff)
        self.assertFalse(driver.native_waits(d.conn, d.rid))

    def test_oauth_request_survives_kimi_disconnect(self):
        self.broken_pair("oauth", "kimi")

    def test_kimi_request_survives_oauth_disconnect(self):
        self.broken_pair("kimi", "oauth", method="thread/goal/get")

    def test_idle_poll_isolates_disconnect_after_primary_reply(self):
        self.broken_pair("oauth", "kimi", primary_ready=True)

    def test_reconnect_deadlines_follow_pool_losses_not_callers(self):
        from unittest.mock import patch
        from gx_core.domain import clock
        from gx_core.hostobs.app_server_client import AppServerDisconnected, AppServerResponseError, ReceivedMessage

        d, r = self.driver, self.roots
        self.addCleanup(clock.reset)
        self.enterContext(patch.object(clock, "_source", return_value=clock.now()))
        active, lost = self.add_task("oauth"), self.add_task("kimi")
        self.broken_pair("oauth", "kimi")
        healthy = r.clients["oauth"]
        wire = healthy.transport
        wire.handle = lambda request: wire.emit({"id": request["id"], "result": {"ok": True}})

        def read(native):
            return native._request("thread/read", {"threadId": "kimi-thread"})

        starts = []
        def reopen(*, only_pool):
            self.assertEqual(only_pool, "kimi")
            starts.append(clock.now_iso())
            if len(starts) == 4:
                raise AppServerResponseError(ReceivedMessage(1, {"id": 1, "error": {"code": 1, "message": "init"}}))
            if len(starts) <= 7:
                raise OSError("fixture startup")
            reopened = Wire()
            reopened.handle = lambda request: reopened.emit({"id": request["id"], "result": {"turn_id": "continued"}})
            r.clients[only_pool] = self.enterContext(AppServerClient(transport=reopened))

        def dispatch(task_id, **kwargs):
            self.assertEqual(task_id, lost)
            return read(r)

        self.enterContext(patch.object(r, "_open_clients", reopen))
        self.enterContext(patch.object(r, "dispatch", dispatch))
        d.conn.execute("UPDATE runs SET inputs_json=? WHERE run_id=?", (
            json.dumps({"inputs": {"p0": True, "p0_spec": {}}}), d.rid))
        passes = self.enterContext(closing(d.passes(time.monotonic() + 10, shared=True)))
        next(passes)
        for i, seconds in enumerate((.5, 1, 2, 4, 8, 16, 30, 30)):
            due = clock.iso_after(seconds)
            self.assertEqual(r._pool_retry_at, {"kimi": due})
            wait, = driver.native_waits(d.conn, d.rid)
            self.assertEqual((wait["reference"], wait["next_retry_at"]), (lost, due))
            self.assertIs(d._native_call("connection", d.rid, read), driver._DEFERRED)
            next(passes)
            self.assertEqual(len(starts), i)
            self.assertIs(r.clients["oauth"], healthy)
            self.assertEqual(d._sent, {(active, 1): "turn"})
            self.assertEqual(d._native_call("task", active,
                lambda n: n._request("thread/read", {"threadId": "oauth-thread"})), {"ok": True})
            clock.advance(seconds)
            if i < 4:
                self.assertIs(d._native_call("connection", d.rid, read), driver._DEFERRED)
            else:
                next(passes)
        self.assertEqual(d._sent, {(active, 1): "turn", (lost, 1): "continued"})
        self.assertFalse(driver.native_waits(d.conn, d.rid))
        self.assertEqual(len(starts), 8)
        self.assertFalse(r._pool_retry_at)

        def new_loss(request):
            raise AppServerDisconnected("fixture EOF after recovery")
        r.clients["kimi"].transport.handle = new_loss
        self.assertIs(d._native_call("task", lost, read), driver._DEFERRED)
        self.assertEqual(r._pool_retry_at, {"kimi": clock.iso_after(.5)})
        count, = d.conn.execute("SELECT COUNT(*) FROM events WHERE kind='p0.transport.pool_disconnected'").fetchone()
        self.assertEqual(count, 9)

    def add_task(self, pool):
        db, run = self.driver.conn, self.driver.rid
        task = records.create_task(db, run_id=run, actor="test", kind="research_round",
            role="evidence_reviewer", task_input={}, required_artifacts=[], max_attempts=1)
        lease = store.issue_lease(db, task_id=task, attempt=1, seconds=3600, owner="gx:p0-dispatch",
                                  principal="reviewer", worker_role="evidence_reviewer")
        db.execute("UPDATE tasks SET status='CLAIMED',attempt=1,lease_id=?,owner=? WHERE task_id=?",
                   (lease["lease_id"], lease["owner"], task))
        thread = pool + "-thread"
        db.execute("""INSERT INTO p0_roots(root_key,run_id,task_id,attempt,lease_id,thread_id,cwd,role,model,
                   effort,brief,state,pool_id) VALUES(?,?,?,1,?,?,?,'evidence_reviewer','fixture',
                   'high','Check the measurement','bound',?)""",
                   (pool, run, task, lease["lease_id"], thread, str(self.driver.directory / pool), pool))
        self.driver._sent[task, 1] = "turn"
        self.driver._checked_costs.add((thread, False))
        self.roots.loaded.add(thread)
        self.roots.active_turns[thread] = "turn"
        return task

    def test_only_failed_attempt_deferred_and_only_failed_home_reopened(self):
        from unittest.mock import patch
        from gx_core.domain import clock

        d, r = self.driver, self.roots
        self.addCleanup(clock.reset)
        self.enterContext(patch.object(clock, "_source", return_value=clock.now()))
        active, lost = self.add_task("kimi"), self.add_task("oauth")
        terminal = r.terminal_products = roots.terminal_products.TerminalProducts(r)
        for pid in ("oauth", "kimi"):
            op = ("thread/goal/get", pid + "-thread", None, None)
            terminal.late_rpcs[pid, 5] = op
            terminal.retire_after[pid, 5] = 100
            terminal.late_results[op] = {}
            terminal.fresh[pid + "-thread", "turn"] = None
            terminal.due[pid + "-thread", "turn"] = 100
        self.broken_pair("kimi", "oauth")
        self.assertEqual(set(terminal.late_rpcs), {("kimi", 5)})
        self.assertEqual(set(terminal.retire_after), {("kimi", 5)})
        self.assertEqual(set(terminal.fresh), {("kimi-thread", "turn")})
        self.assertEqual(len(terminal.due), 2)
        self.assertEqual({k[1] for k in terminal.late_results}, {"kimi-thread"})
        healthy = r.clients["kimi"]
        self.assertEqual(d._sent, {(active, 1): "turn"})
        self.assertEqual(d._checked_costs, {("kimi-thread", False)})
        self.assertEqual(r.active_turns, {"kimi-thread": "turn"})
        self.assertEqual(r.loaded, {"kimi-thread"})
        wait, = driver.native_waits(d.conn, d.rid)
        self.assertEqual((wait["owner"], wait["reference"], wait["pool_id"]), ("task", lost, "oauth"))
        with closing(driver.Driver(d.conn, d.directory, d.rid)) as reopened:
            self.assertFalse(reopened._backoff)

        def read(native):
            return native._request("thread/read", {"threadId": "oauth-thread"})
        self.assertIs(d._native_call("task", lost, read), driver._DEFERRED)
        clock.advance(1)
        env, calls, _ = self.oauth_reopen_fixture()
        result = d._native_call("task", lost, read)
        self.assertEqual(result, {"thread": {"id": "oauth-thread"}})
        self.assertEqual(calls, ["initialize", "initialized", "account/read", "config/read", "thread/read"])
        self.assertEqual([c.args[0] for c in env.call_args_list], ["oauth"])
        self.assertIs(r.clients["kimi"], healthy)
        self.assertIs(r.client, r.clients["oauth"])
        self.assertFalse(driver.native_waits(d.conn, d.rid))

    def oauth_reopen_fixture(self):
        from unittest.mock import patch
        from gx_core.p0 import profiles

        r = self.roots
        r.run = {"agent_policy_json": json.dumps({"p0_role_profiles": {
            "main": {"provider": "openai", "pool_id": "oauth"},
            "planner": {"provider": "kimi", "pool_id": "kimi"}}})}
        self.enterContext(patch.object(roots.host_policy, "p0_provider_for_run", return_value="openai"))
        self.enterContext(patch.object(roots.host_policy, "require_p0_runtime", return_value={"test_mode": True}))
        self.enterContext(patch.object(profiles, "clash_env", return_value={}))
        self.enterContext(patch.object(profiles, "provider_endpoint", return_value="fixture"))
        self.enterContext(patch.object(profiles, "app_server_argv", return_value=["fixture"]))
        env = self.enterContext(patch.object(roots.pools, "pool_env", return_value={"CODEX_HOME": str(r.cwd)}))
        calls = []
        account = {"type": "chatgpt"}
        class ReopenedWire(Wire):
            frame_ready = Wire.has_buffered_stdout

            def __init__(self, *args, **kwargs):
                super().__init__()

            def handle(self, request):
                calls.append(request["method"])
                if "id" in request:
                    response = {"initialize": {"userAgent": "fixture/" + profiles.CODEX_VERSION},
                                "account/read": {"account": account}, "config/read": {"config": {}},
                                "thread/read": {"thread": {"id": "oauth-thread"}}}
                    self.emit({"id": request["id"], "result": response[request["method"]]})
        self.enterContext(patch("gx_core.hostobs.app_server_client.StdioTransport", ReopenedWire))
        return env, calls, account

    def test_denied_reopen_stays_isolated_until_authorized(self):
        from unittest.mock import patch
        from gx_core.domain import clock
        from gx_core.errors import ScopeDenied

        d, r = self.driver, self.roots
        self.addCleanup(clock.reset)
        self.enterContext(patch.object(clock, "_source", return_value=clock.now()))
        active, lost = self.add_task("kimi"), self.add_task("oauth")
        self.broken_pair("kimi", "oauth")
        wire = r.clients["kimi"].transport
        wire.handle = lambda request: wire.emit({"id": request["id"], "result": {"ok": True}})
        _, calls, account = self.oauth_reopen_fixture()
        account.clear()

        def write(native):
            return native._request("turn/start", {"threadId": "oauth-thread"})

        clock.advance(.5)
        for n, delay in enumerate((1, 2), 1):
            with self.assertRaisesRegex(ScopeDenied, "ChatGPT OAuth"):
                d._native_call("connection", d.rid, write)
            self.assertTrue(r.clients["oauth"].is_closed)
            self.assertEqual(r._pool_retry_at, {"oauth": clock.iso_after(delay)})
            wait, = driver.native_waits(d.conn, d.rid)
            self.assertEqual((wait["reference"], wait["next_retry_at"]), (lost, clock.iso_after(delay)))
            self.assertIs(d._native_call("connection", d.rid, write), driver._DEFERRED)
            self.assertFalse(d._backoff)
            self.assertEqual(calls, ["initialize", "initialized", "account/read"] * n)
            self.assertEqual(d._native_call("task", active,
                lambda native: native._request("thread/read", {"threadId": "kimi-thread"})), {"ok": True})
            clock.advance(delay)
        account["type"] = "chatgpt"
        self.assertEqual(d._native_call("task", lost,
            lambda native: native._request("thread/read", {"threadId": "oauth-thread"})),
            {"thread": {"id": "oauth-thread"}})
        self.assertNotIn("turn/start", calls)
        self.assertFalse(r._pool_retry_at)
        self.assertFalse(driver.native_waits(d.conn, d.rid))

    def test_direct_ambiguous_write_does_not_close_or_defer_peer(self):
        from gx_core.hostobs.app_server_client import AppServerDisconnected

        active, lost = self.add_task("oauth"), self.add_task("kimi")
        failed, healthy = Wire(), Wire()
        sent = []
        def break_write(request):
            sent.append(request)
            raise AppServerDisconnected("reply lost after write")
        failed.handle = break_write
        healthy.handle = lambda request: healthy.emit({"id": request["id"], "result": {"ok": True}})
        d, r = self.driver, self.roots
        self.addCleanup(d.close)
        d._stack.push(r)
        r.clients = {"oauth": self.enterContext(AppServerClient(transport=healthy)),
                     "kimi": self.enterContext(AppServerClient(transport=failed))}
        r.client = r.clients["oauth"]
        for _ in range(2):
            result = d._native_call("task", lost,
                lambda n: n._request("turn/start", {"threadId": "kimi-thread"}))
            self.assertIs(result, driver._DEFERRED)
        self.assertEqual(len(sent), 1)
        self.assertEqual(d._sent, {(active, 1): "turn"})
        self.assertEqual(d._native_call("task", active,
            lambda n: n._request("thread/read", {"threadId": "oauth-thread"})), {"ok": True})
        wait, = driver.native_waits(d.conn, d.rid)
        self.assertEqual((wait["owner"], wait["reference"], wait["pool_id"]), ("task", lost, "kimi"))

    def test_direct_bad_frame_defers_only_its_task_once(self):
        from unittest.mock import patch
        from gx_core.domain import clock

        self.enterContext(patch.object(clock, "_source", return_value=clock.now()))
        active, lost = self.add_task("oauth"), self.add_task("kimi")
        d, r = self.driver, self.roots
        self.addCleanup(d.close)
        d._stack.push(r)
        failed, healthy = Wire(), Wire()
        failed.handle = lambda request: os.write(failed.w, b"private-invalid-frame\n")
        healthy.handle = lambda request: healthy.emit({"id": request["id"], "result": {"ok": True}})
        r.clients = {"oauth": self.enterContext(AppServerClient(transport=healthy)),
                     "kimi": self.enterContext(AppServerClient(transport=failed))}
        r.client = r.clients["oauth"]

        def read(native):
            return native._request("thread/read", {"threadId": "kimi-thread"})

        for _ in range(2):  # The early retry must not register a second loss or attempt.
            self.assertIs(d._native_call("task", lost, read), driver._DEFERRED)
        self.assertTrue(r.clients["kimi"].is_closed)
        self.assertFalse(d._backoff)
        self.assertEqual(d._sent, {(active, 1): "turn"})
        self.assertEqual(d._native_call("task", active,
            lambda n: n._request("thread/read", {"threadId": "oauth-thread"})), {"ok": True})
        wait, = driver.native_waits(d.conn, d.rid)
        self.assertEqual((wait["owner"], wait["reference"], wait["pool_id"], wait["attempts"]),
                         ("task", lost, "kimi", 1))
        event, = d.conn.execute("SELECT subject_id, reason, payload_json FROM events "
                                "WHERE kind='p0.transport.pool_disconnected'")
        self.assertEqual((event["subject_id"], event["reason"]), ("kimi", "AppServerProtocolError"))
        self.assertEqual(json.loads(event["payload_json"])["io_stage"], "read")
        self.assertNotIn("private-invalid-frame", event["payload_json"])

    def test_only_successful_business_reply_resets_protocol_backoff(self):
        from unittest.mock import patch
        from gx_core.domain import clock
        from gx_core.hostobs import app_server_client

        d, r = self.driver, self.roots
        self.addCleanup(clock.reset)
        self.enterContext(patch.object(clock, "_source", return_value=clock.now()))
        active, lost = self.add_task("kimi"), self.add_task("oauth")
        self.addCleanup(d.close)
        d._stack.push(r)
        healthy = Wire()
        healthy.handle = lambda request: healthy.emit({"id": request["id"], "result": {"ok": True}})
        r.clients["kimi"] = self.enterContext(AppServerClient(transport=healthy))
        _, calls, _ = self.oauth_reopen_fixture()
        transport = app_server_client.StdioTransport
        normal = transport.handle
        responses = iter(("bad", "bad", "error", "bad", "ok", "bad"))

        def respond(wire, request):
            if request["method"] == "thread/read":
                reply = next(responses)
                if reply == "bad":
                    return os.write(wire.w, b"invalid-json\n")
                if reply == "error":
                    return wire.emit({"id": request["id"], "error": {"code": 1, "message": "rejected"}})
            return normal(wire, request)

        def read(native):
            return native._request("thread/read", {"threadId": "oauth-thread"})

        self.enterContext(patch.object(transport, "handle", respond))
        r._open_clients(only_pool="oauth")
        for i, delay in enumerate((.5, 1, 2, .5)):
            if i == 2:
                with self.assertRaises(app_server_client.AppServerResponseError):
                    read(r)
            if i == 3:
                self.assertEqual(d._native_call("task", lost, read), {"thread": {"id": "oauth-thread"}})
                self.assertFalse(driver.native_waits(d.conn, d.rid))
            self.assertIs(d._native_call("task", lost, read), driver._DEFERRED)
            self.assertEqual(r._pool_retry_at, {"oauth": clock.iso_after(delay)})
            self.assertEqual(calls.count("config/read"), i + 1)
            self.assertEqual(d._native_call("task", active,
                lambda n: n._request("thread/read", {"threadId": "kimi-thread"})), {"ok": True})
            clock.advance(delay)
