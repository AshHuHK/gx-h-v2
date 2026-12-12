"""Deterministic readiness test with a real Driver, two JSONL pipes and an isolated GX store."""
from contextlib import closing
import json
import os
from pathlib import Path
import select
import tempfile
import threading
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
