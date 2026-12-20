"""Durable binding, crash recovery, and trusted callbacks on a real GX database."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from gx_core.artifacts.service import ArtifactService
from gx_core.errors import OutcomeUnknown, ScopeDenied
from gx_core.hostobs.app_server_client import ReceivedMessage
from gx_core.p0 import schema, profiles
from gx_core.p0.roots import Roots, require_binding
from gx_core.persistence import records, store


class DurableRoots(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn = store.open_store(Path(self.tmp.name)/"test.db")
        self.addCleanup(self.conn.close)
        schema.install(self.conn)
        self.run = records.create_run(self.conn, objective="root receipts", project_ref="test", actor="test")
        self.conn.execute("UPDATE runs SET status='ACTIVE' WHERE run_id=?", (self.run,))
        self.task = records.create_task(self.conn, run_id=self.run, actor="test", kind="research_round",
                                        role="evidence_reviewer", task_input={"instruction":"read original"},
                                        required_artifacts=["science_assessment"], max_attempts=2)
        store.transition(self.conn, machine="task", subject_id=self.task, to_state="READY", actor="backend",
                         reason="fixture")
        self.roots = Roots(self.conn, run_id=self.run, cwd=self.tmp.name)
        tmp = patch("gx_core.p0.roots.tempfile.gettempdir", return_value=self.tmp.name)
        tmp.start()
        self.addCleanup(tmp.stop)
        for name,value in (("p0_role_for_run",{"model":"unit-model","effort":"xhigh"}),
                           ("p0_provider_for_run","unit")):
            pinned = patch("gx_core.hostobs.host_policy."+name, return_value=value)
            pinned.start()
            self.addCleanup(pinned.stop)
        self.roots.client = SimpleNamespace(transport=SimpleNamespace(process=SimpleNamespace(pid=os.getpid())))
        self.serial = 0

    def bind(self):
        row = self.roots._claim(self.task)
        thread = self.roots._materialize(row)
        self.roots.active_turns[thread] = "turn"
        binding = self.roots._binding(thread)
        with store.transaction(self.conn):
            eid = f"fixture-turn-{thread}"
            self.conn.execute(
                "INSERT OR IGNORE INTO p0_root_deliveries(run_id,event_id,thread_id,client_id,text_sha256,human,interrupt,state,method,turn_id) "
                "VALUES(?,?,?,?,?,0,0,'acknowledged','turn/start','turn')",
                (self.run, eid, thread, eid, "0" * 64),
            )
            store.append_event(
                self.conn, run_id=self.run, kind="gx.native_input.assigned", subject_kind="native_input",
                subject_id=eid, actor=thread,
                payload={"task_id": binding["task_id"], "attempt": binding["attempt"], "pool_id": None, "thread_id": thread},
            )
        return binding

    def fake(self, method, p):
        self.assertFalse(self.conn.in_transaction, method)
        if method == "thread/list":
            return {"data":[]}
        self.assertEqual(method,"thread/start")
        self.serial += 1
        tid = f"root-{self.serial}"
        return {"thread":{"id":tid,"sessionId":tid,"cwd":p["cwd"],"source":"appServer"},
                "model":p["model"],"modelProvider":"unit","reasoningEffort":"xhigh",
                "approvalPolicy":"never","sandbox":{"type":"readOnly","networkAccess":False}}

    def test_different_attempt_separate_root_and_lease(self):
        self.roots._request = self.fake
        first = self.bind()
        self.assertEqual(self.roots._claim(self.task)["thread_id"], first["thread_id"])
        with store.transaction(self.conn):
            store.release_lease(self.conn, first["lease_id"])
            store.transition(self.conn, machine="task",subject_id=self.task,to_state="READY",actor="backend",
                             reason="changed input",extra_updates={"owner":None,"lease_id":None})
        second = self.bind()
        self.assertNotEqual(first["thread_id"],second["thread_id"])
        self.assertEqual(second["attempt"],2)
        self.assertEqual(self.roots.thread_for_lease(self.task,first["lease_id"]),first["thread_id"])
        with self.assertRaises(ScopeDenied):
            require_binding(self.conn, self.run, first["thread_id"])
        self.assertEqual(require_binding(self.conn,self.run,second["thread_id"])["lease_id"],second["lease_id"])

    def test_only_current_root_and_actual_turn_can_write(self):
        self.roots._request = self.fake
        row = self.bind()
        self.roots.worker_tools.append({"name":"probe"})
        written = []
        def callback(binding,tool,args,envelope):
            written.append(binding["lease_id"])
            return {"turn":envelope["turn_id"]}
        self.roots.worker_call = callback
        def call(thread,turn,args=None):
            return self.roots._callback(ReceivedMessage(1,{"method":"item/tool/call","params":{
                "callId":"call","threadId":thread,"turnId":turn,"tool":"probe","arguments":args or {}}}))
        self.assertFalse(call("child","turn",{"thread_id":row["thread_id"]})["success"])
        self.assertFalse(call(row["thread_id"],"fake")["success"])
        for _ in range(2):
            self.assertTrue(call(row["thread_id"],"turn")["success"])
        self.assertFalse(call(row["thread_id"],"turn",{"replay":"conflict"})["success"])
        store.release_lease(self.conn, row["lease_id"])
        self.assertTrue(call(row["thread_id"], "turn")["success"])
        self.assertEqual(written,[row["lease_id"]])

    def child_research(self):
        assets = ArtifactService(self.conn)
        def publish(run, body, media):
            return assets.put(run_id=run, kind="source", media_type=media, content=body,
                              origin="HOST_PUT", put_by="fixture").artifact_ref
        self.original = "μ = 0.25\n" * 3200
        self.source = publish(self.run, self.original, "text/plain; charset=utf-8")
        self.index = publish(self.run, json.dumps({"source": self.source}), "application/json")
        foreign = records.create_run(self.conn, objective="other project", project_ref="other", actor="fixture")
        self.foreign = publish(foreign, "A different project's evidence.", "text/plain")
        self.conn.execute("UPDATE tasks SET input_json=? WHERE task_id=?",
                          (json.dumps({"ref": self.index, "other": self.foreign}), self.task))
        self.roots._request = self.fake
        self.parent = self.bind()
        self.pid = self.parent["thread_id"]
        self.roots.client.run_until = lambda *args, **kwargs: None

    def child_event(self, method, params):
        self.roots._observe(ReceivedMessage(1, {"method": method, "params": params}))

    def child_call(self, thread="child", turn="ct", tool="gx_read_artifact", args=None):
        p = {"threadId": thread, "turnId": turn, "callId": "call-" + tool,
             "tool": tool, "arguments": {"ref": self.index} if args is None else args}
        with patch.object(self.roots, "_request", side_effect=AssertionError("RPC inside callback")):
            response = self.roots._callback(ReceivedMessage(1, {"method": "item/tool/call", "params": p}))
        return response["success"], json.loads(response["contentItems"][0]["text"])

    def child_facts(self, name="child", parent=None):
        parent = parent or self.pid
        return {"id": name, "sessionId": self.pid, "parentThreadId": parent,
                "source": {"subAgent": {"thread_spawn": {"parent_thread_id": parent}}}}

    def child_spawn(self, child="child", parent=None, turn="turn"):
        self.child_event("item/started", {"threadId": parent or self.pid, "turnId": turn,
                         "item": {"type": "subAgentActivity", "kind": "started", "agentThreadId": child}})
        self.child_event("turn/started", {"threadId": child, "turn": {"id": "ct", "rootTurnId": "turn"}})

    def test_child_read_retries_after_verification_and_rechecks_scope_on_every_call(self):
        self.child_research()
        self.child_spawn()
        counts = lambda: tuple(self.conn.execute("SELECT count(*) FROM " + t).fetchone()[0] for t in ("tasks", "leases"))
        before = counts()
        success, result = self.child_call()
        self.assertFalse(success)
        self.assertIn("Retry", result["error"])
        def verify(method, params):
            self.assertFalse(self.conn.in_transaction)
            self.assertEqual((method, params["threadId"]), ("thread/read", "child"))
            return {"thread": {**self.child_facts(), "forkedFromId": self.pid}}
        self.roots._request = verify
        self.roots.poll()
        self.assertEqual(self.child_call(), (True, {"source": self.source}))
        # Reading the index as a child leaves the parent's list untouched.
        self.assertFalse(self.child_call(args={"ref": self.source})[0])
        self.assertTrue(self.child_call(thread=self.pid, turn="turn")[0])
        self.assertTrue(self.child_call(thread=self.pid, turn="turn", tool="gx_task_context", args={})[0])
        ok, page = self.child_call(args={"ref": self.source})
        self.assertTrue(ok)
        self.assertTrue(page["truncated"])
        ok, tail = self.child_call(args={"ref": self.source, "offset": page["metadata"]["next_offset"]})
        self.assertTrue(ok)
        self.assertEqual(page["content"] + tail["content"], self.original)
        self.conn.execute("INSERT INTO p0_root_artifact_reads VALUES(?,?)", (self.parent["root_key"], self.foreign))
        self.assertFalse(self.child_call(args={"ref": self.foreign})[0])
        self.assertFalse(self.child_call(args={"ref": self.source, "root_id": self.pid})[0])
        self.assertFalse(self.child_call(args={"ref": self.source, "offset": True})[0])
        self.assertTrue(self.child_call(tool="gx_task_context", args={})[0])
        for tool in ("gx_submit_product", "gx_wait_job", "custom_worker_write"):
            self.assertFalse(self.child_call(tool=tool, args={})[0])
        with patch.object(self.roots, "_tools_for", return_value=[]):
            self.assertFalse(self.child_call()[0])
        self.conn.execute("DELETE FROM p0_root_artifact_reads WHERE artifact_ref=?", (self.index,))
        self.assertFalse(self.child_call()[0])
        self.assertFalse(self.child_call(thread=self.pid, turn="turn")[0])
        self.conn.execute("UPDATE leases SET expires_at='2000-01-01T00:00:00Z' WHERE lease_id=?", (self.parent["lease_id"],))
        self.assertFalse(self.child_call(args={"ref": self.source})[0])
        self.assertFalse(self.child_call(thread=self.pid, turn="turn", tool="gx_task_context", args={})[0])
        self.conn.execute("UPDATE leases SET expires_at='2100-01-01T00:00:00Z' WHERE lease_id=?", (self.parent["lease_id"],))
        self.conn.execute("UPDATE tasks SET attempt=attempt+1 WHERE task_id=?", (self.task,))
        self.assertFalse(self.child_call(args={"ref": self.source})[0])
        self.assertEqual(counts(), before)
        self.assertIsNone(self.conn.execute("SELECT 1 FROM p0_root_calls WHERE thread_id='child'").fetchone())

    def test_default_json_page_preserves_original_offsets_and_index_references(self):
        from gx_core import contracts
        from gx_core.domain import ids

        self.child_research()
        assets = ArtifactService(self.conn)
        budget = contracts.response_limits()["max_response_bytes"]
        document = {"records": ['read "甲"\n'] * 4500, "source": self.source}
        original = ids.canonical_json(document)
        ref = assets.put(run_id=self.run, kind="source", media_type="application/example+json",
                         content=original, origin="HOST_PUT", put_by="fixture").artifact_ref
        self.roots._allow_refs(self.parent["root_key"], ref)
        page = self.roots._read_task_artifact(self.parent, {"ref": ref})
        parts = []
        start = 0
        while True:
            self.assertLessEqual(len(ids.canonical_json(page).encode()), budget)
            self.assertEqual(page["metadata"]["offset"], start)
            parts.append(page["content"])
            if not page["truncated"]:
                break
            start += len(page["content"].encode())
            self.assertEqual(page["metadata"]["next_offset"], start)
            page = self.roots._read_artifact(self.parent, {"ref": ref, "offset": start})
        self.assertEqual("".join(parts), original)
        self.assertTrue(self.roots._read_artifact(self.parent, {"ref": self.source})["content"])
        self.assertEqual(self.roots._read_artifact(self.parent, {"ref": self.index}), {"source": self.source})

        data_ref = assets.put(run_id=self.run, kind="analysis_program", media_type="application/json",
                              content=original, origin="HOST_PUT", put_by="fixture").artifact_ref
        self.roots._allow_refs(self.parent["root_key"], data_ref)
        with patch.object(ArtifactService, "read_json", side_effect=AssertionError("large data decoded")):
            self.assertTrue(self.roots._read_task_artifact(self.parent, {"ref": data_ref})["truncated"])

        # A compact physical number can grow during canonical serialization.
        numeric = "[" + ",".join(["1e2"] * (budget // 5)) + "]"
        ref = assets.put(run_id=self.run, kind="source", media_type="application/json",
                         content=numeric, origin="HOST_PUT", put_by="fixture").artifact_ref
        self.roots._allow_refs(self.parent["root_key"], ref)
        self.assertLess(len(numeric.encode()), budget)
        self.assertGreater(len(ids.canonical_json(json.loads(numeric)).encode()), budget)
        self.assertEqual(self.roots._read_artifact(self.parent, {"ref": ref})["content"], numeric)

    def test_cold_child_requires_parent_activity_metadata_and_current_turn(self):
        self.child_research()
        self.roots = Roots(self.conn, run_id=self.run, cwd=self.tmp.name)
        self.roots.client = SimpleNamespace(run_until=lambda *a, **kw: None)
        requested = []
        metadata = {"child": self.child_facts(), "fork": {**self.child_facts("fork"), "source": "appServer",
                    "forkedFromId": self.pid}, "unknown": self.child_facts("unknown", "different-root"),
                    "unannounced": self.child_facts("unannounced")}
        def official(method, params):
            requested.append((method, params["threadId"]))
            self.assertFalse(self.conn.in_transaction)
            if method == "thread/read":
                return {"thread": metadata[params["threadId"]]}
            if method == "thread/items/list":
                self.assertEqual(params["threadId"], self.pid)
                return {"data": [{"turnId": "turn", "item": {"type": "subAgentActivity", "kind": "started",
                                 "agentThreadId": "child"}}]}
            self.assertEqual((method, params["threadId"]), ("thread/turns/list", "child"))
            return {"data": [{"id": "ct", "rootTurnId": "turn", "status": "inProgress"}]}
        self.roots._request = official
        for name in ("child", "fork", "unknown", "unannounced"):
            self.assertFalse(self.child_call(thread=name)[0])
        self.roots.poll()
        self.assertEqual(self.child_call(), (True, {"source": self.source}))
        for name in ("fork", "unknown", "unannounced"):
            self.assertFalse(self.child_call(thread=name)[0])
        self.assertEqual(requested.count(("thread/read", "child")), 1)
        self.assertFalse(self.child_call(turn="old")[0])
        self.child_event("turn/completed", {"threadId": "child", "turn": {"id": "ct", "status": "completed"}})
        self.child_event("turn/started", {"threadId": "child", "turn": {"id": "ct", "rootTurnId": "turn"}})
        self.assertFalse(self.child_call()[0])
        self.child_spawn("grandchild", parent="child", turn="ct")
        self.assertFalse(self.child_call(thread="grandchild")[0])

    def test_lost_creation_checks_official_index_and_preserves_original_attempt(self):
        row = self.roots._claim(self.task)
        def lost(method,p):
            self.assertEqual(method,"thread/start")
            raise TimeoutError()
        self.roots._request = lost
        with self.assertRaises(TimeoutError):
            self.roots._materialize(row)
        self.roots._request = self.fake
        with self.assertRaises(OutcomeUnknown):
            self.roots._materialize(self.roots._row(row["root_key"]))
        self.conn.execute("UPDATE p0_root_creations SET host_pid=-1 WHERE cwd=?",(row["cwd"],))
        tid = self.roots._materialize(self.roots._row(row["root_key"]))
        self.assertEqual(self.roots._binding(tid)["lease_id"],row["lease_id"])
        self.assertEqual(self.conn.execute("SELECT outcome FROM p0_root_creations WHERE cwd=?",
                                           (row["cwd"],)).fetchone()[0],"orphan_before_input")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM p0_root_deliveries").fetchone()[0],0)

    def test_job_wait_reuses_lease_and_reconciles_wakeup(self):
        self.roots._request = self.fake
        row = self.bind()
        def job(job_id,lease):
            self.conn.execute("INSERT INTO jobs(job_id,run_id,task_id,lease_ref,capability_id,capability_version,"
                              "status,idempotency_key,submit_intent_json,input_manifest_ref,created_at)"
                              "VALUES(?,?,?,?, 'grid','1','RUNNING',?,'{}','ref','now')",
                              (job_id,self.run,self.task,lease,job_id))
        job("original",row["lease_id"])
        job("foreign","another-lease")
        with self.assertRaises(ScopeDenied):
            self.roots._park_job(row,"foreign")
        self.assertTrue(self.roots._park_job(row,"original")["waiting"])
        self.conn.execute("UPDATE leases SET expires_at='2000-01-01T00:00:00Z' WHERE lease_id=?",(row["lease_id"],))
        parked = self.roots.dispatch(self.task)
        self.assertEqual(parked["lease_id"],row["lease_id"])
        self.assertEqual(parked["wait_job_id"],"original")
        self.conn.execute("UPDATE jobs SET status='SUCCEEDED' WHERE job_id='original'")
        self.roots.active_turns.clear()
        goal_budget = []
        self.roots._goal_for_budget = lambda tid,budget: goal_budget.append((tid,budget))
        calls = []
        def deliver(thread,text,*,event_id,interrupt=False):
            calls.append(event_id)
            if len(calls)==1:
                raise TimeoutError("receipt pending")
            return {"turn_id":"wake","token_budget":50}
        self.roots.deliver=deliver
        with self.assertRaises(TimeoutError):
            self.roots.dispatch(self.task)
        self.assertEqual(self.roots._binding(row["thread_id"])["wait_job_id"],"original")
        wake=self.roots.dispatch(self.task)
        self.assertEqual(wake["turn_id"],"wake")
        self.assertIsNone(wake["wait_job_id"])
        self.assertEqual(calls[0],calls[1])
        self.assertEqual(wake["attempt"],1)
        self.assertEqual(goal_budget,[(row["thread_id"],50)])

    def test_start_digest_survives_resume_and_changes_with_same_name_different_shape(self):
        from gx_core.domain import ids
        row = self.roots._claim(self.task)
        sent = self.roots._settings(row, new=True)
        sent["dynamicTools"] = [{"name": "same", "inputSchema": {"type": "string"}}]
        response = self.fake("thread/start", sent)
        self.roots._verify_settings(row, response, sent)
        def observed():
            value = self.conn.execute("SELECT effective_profile_json FROM p0_roots WHERE root_key=?",
                                      (row["root_key"],)).fetchone()[0]
            return json.loads(value)["dynamic_tools_sha256"]
        original = ids.sha256_of_obj(sent["dynamicTools"])
        self.assertEqual(observed(), original)
        self.roots._verify_settings(row, response, self.roots._settings(row, new=False))
        self.assertEqual(observed(), original)
        sent["dynamicTools"][0]["inputSchema"]["type"] = "array"
        self.assertNotEqual(ids.sha256_of_obj(sent["dynamicTools"]), observed())

    def test_resume_checks_release_before_replan_or_unpause(self):
        from gx_core.hostobs import host_policy
        from gx_core.p0 import cli
        for version, digest in [("0.169.0", host_policy.p0_runtime_identity()),
                                (profiles.CODEX_VERSION, "different")]:
            with self.subTest(version=version):
                selection = dict(source=host_policy.P0_SOURCE, host_version=version, identity_sha256=digest)
                self.conn.execute("UPDATE runs SET host_json=?, status='PAUSED' WHERE run_id=?",
                                  (json.dumps(dict(kind="codex", policy_selection=selection)), self.run))
                row = self.conn.execute("SELECT * FROM runs WHERE run_id=?", (self.run,)).fetchone()
                before = self.conn.total_changes
                with patch("gx_core.p0.replan.prepare_replan") as prepare, \
                     patch.object(cli.service, "run_control") as control:
                    with self.assertRaisesRegex(ScopeDenied, "original GX"):
                        cli.change_state(self.conn, row, "continue")
                    prepare.assert_not_called()
                    control.assert_not_called()
                self.assertEqual(self.conn.total_changes, before)

    def test_other_release_does_not_resume_via_installed_binary(self):
        from gx_core.hostobs import host_policy
        for version, digest in [("0.169.0", host_policy.p0_runtime_identity()),
                                (profiles.CODEX_VERSION, "other")]:
            with self.subTest(version=version):
                selection = dict(source=host_policy.P0_SOURCE, host_version=version, identity_sha256=digest)
                self.conn.execute("UPDATE runs SET host_json=? WHERE run_id=?",
                                  (json.dumps(dict(kind="codex", policy_selection=selection)), self.run))
                with patch("gx_core.p0.roots.AppServerClient") as start:
                    with self.assertRaisesRegex(ScopeDenied, "original GX"):
                        with Roots(self.conn, run_id=self.run, cwd=self.tmp.name):
                            self.fail("wrong release started")
                    start.assert_not_called()

    def test_pool_child_environments_separate_credentials(self):
        from gx_core.p0 import pools
        env = dict(KIMI_API_KEY="fixture", OPENAI_API_KEY="unused", CODEX_API_KEY="unused",
                   GX_P0_KIMI_CODEX_HOME=str(Path(self.tmp.name) / "k"),
                   GX_P0_OAUTH_CODEX_HOME=str(Path(self.tmp.name) / "o"))
        oauth = pools.pool_env("oauth", env)
        kimi = pools.pool_env("kimi", env)
        self.assertNotIn("KIMI_API_KEY", oauth)
        self.assertNotIn("OPENAI_API_KEY", kimi)
        self.assertNotIn("CODEX_API_KEY", kimi)
        self.assertIn("KIMI_API_KEY", kimi)
        self.assertNotEqual(oauth["CODEX_HOME"], kimi["CODEX_HOME"])
        self.assertIn("OPENAI_API_KEY", env)

    def test_provider_admission_requires_pinned_version_and_oauth(self):
        for version,account in (("0.170.0","chatgpt"),("0.169.0","chatgpt"),(profiles.CODEX_VERSION,"apiKey"),(profiles.CODEX_VERSION,"chatgpt")):
            with self.subTest(version=version,account=account):
                client = MagicMock()
                replies = {"initialize":{"userAgent":f"gx_p0/{version} (Linux)"},
                           "account/read":{"account":{"type":account}}, "config/read":{"config":{}}}
                client.request.side_effect = lambda method,params:replies[method]
                with patch("gx_core.p0.roots.AppServerClient",return_value=client), \
                     patch("gx_core.p0.profiles.clash_env",return_value={}), \
                     patch("gx_core.hostobs.host_policy.p0_provider_for_run",return_value="openai"):
                    roots = Roots(self.conn,run_id=self.run,cwd=self.tmp.name,argv=["codex","app-server"])
                    if version==profiles.CODEX_VERSION and account=="chatgpt":
                        with roots:
                            pass
                    else:
                        with self.assertRaises(ScopeDenied):
                            with roots:
                                self.fail("unexpected provider admission")
                    self.assertTrue(client.close.called)
                    self.assertFalse(any(call.args[0]=="turn/start" for call in client.request.call_args_list))

    def test_main_has_no_worker_tools_or_goal(self):
        self.roots._request = self.fake
        tid = self.roots.ensure_main()
        row = self.roots._binding(tid)
        settings = self.roots._settings(row,new=True)
        self.assertFalse(settings["config"]["features.goals"])
        self.assertEqual(settings["dynamicTools"],[])
        self.assertEqual(settings["environments"],[])
        self.assertEqual(settings["sandbox"],"read-only")
        self.assertFalse(self.conn.execute("SELECT 1 FROM p0_root_deliveries").fetchone())

    def test_app_server_client_uses_expanded_inbound_frame_bound(self):
        client = MagicMock()
        replies = {"initialize":{"userAgent":f"gx_p0/{profiles.CODEX_VERSION} (Linux)"},
                   "account/read":{"account":{"type":"chatgpt"}}, "config/read":{"config":{}}}
        client.request.side_effect = lambda method,params: replies[method]
        with patch("gx_core.p0.roots.AppServerClient", return_value=client) as ctor, \
             patch("gx_core.p0.profiles.clash_env", return_value={}), \
             patch("gx_core.hostobs.host_policy.p0_provider_for_run", return_value="openai"):
            with Roots(self.conn, run_id=self.run, cwd=self.tmp.name, argv=["codex", "app-server"]):
                pass
        self.assertGreaterEqual(ctor.call_args.kwargs.get("max_inbound_message_bytes", 0), 128 * 1024 * 1024)
        retain = ctor.call_args.kwargs.get("retain_event")
        self.assertTrue(callable(retain))
        self.assertTrue(retain(ReceivedMessage(1, {"method": "turn/started", "params": {}})))
        self.assertTrue(retain(ReceivedMessage(2, {"method": "turn/completed", "params": {}})))
        self.assertFalse(retain(ReceivedMessage(3, {"method": "item/agentMessage/delta", "params": {}})))

    def test_poll_drains_events_and_services_multiple_pools_via_public_client_api(self):
        from collections import deque

        def fake_client(buffered_events, buffered_input):
            events = deque(buffered_events)
            inbound = deque(buffered_input)
            delivered = []

            class PublicClient:
                def __init__(self):
                    self.is_closed = False
                    self.transport = SimpleNamespace(read_fds=())

                @property
                def has_buffered_input(self):
                    return bool(inbound)

                def drain_events(self):
                    n = len(events)
                    events.clear()
                    return n

                def pump_once(self, *, timeout=None, poll_interval=None):
                    if inbound:
                        delivered.append(inbound.popleft())
                        return True
                    return False

            cli = PublicClient()
            return cli, events, inbound, delivered

        single, ev, inp, deliv = fake_client(range(5), ["d1", "d2", "d3"])
        self.roots.client = single
        self.roots.clients = {"oauth": single}
        self.assertTrue(self.roots.poll(0.001))
        self.assertEqual((len(ev), len(inp), deliv), (0, 0, ["d1", "d2", "d3"]))

        a, ev_a, inp_a, deliv_a = fake_client(range(3), ["a1", "a2"])
        b, ev_b, inp_b, deliv_b = fake_client(range(4), ["b1", "b2", "b3"])
        self.roots.client = a
        self.roots.clients = {"oauth": a, "kimi": b}
        self.assertTrue(self.roots.poll(0.001))
        self.assertEqual((len(ev_a), len(inp_a), deliv_a), (0, 0, ["a1", "a2"]))
        self.assertEqual((len(ev_b), len(inp_b), deliv_b), (0, 0, ["b1", "b2", "b3"]))

    def test_poll_services_ready_fd_while_another_pool_has_buffered_events(self):
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, read_fd)
        self.addCleanup(os.close, write_fd)
        os.write(write_fd, b"x")
        a = SimpleNamespace(is_closed=False, transport=SimpleNamespace(read_fds=()),
                            has_buffered_input=False, drain_events=lambda: 1)
        served = []
        def receive(*, timeout, poll_interval):
            self.assertGreater(timeout, 0)
            self.assertGreater(poll_interval, 0)
            served.append(os.read(read_fd, 1))
            return True
        b = SimpleNamespace(is_closed=False, transport=SimpleNamespace(read_fds=(read_fd,)),
                            has_buffered_input=False, drain_events=lambda: 0, pump_once=receive)
        self.roots.clients = {"a": a, "b": b}
        self.assertTrue(self.roots.poll(0.01))
        self.assertEqual(served, [b"x"])

    def test_main_gx_project_state_runs_outside_write_transaction(self):
        from gx_core.p0.v62_sources import permits_evidence_io

        self.roots._request = self.fake
        self.roots.main_tools = [{"type": "function", "name": "gx_project_state", "inputSchema": {"type": "object"}}]
        observed = []
        def main_call(tool, args, envelope):
            query_only = bool(self.conn.execute("PRAGMA query_only").fetchone()[0])
            observed.append((tool, query_only, permits_evidence_io(self.conn)))
            return {"run_id": self.run, "status": "ACTIVE"}
        self.roots.main_call = main_call
        tid = self.roots.ensure_main()
        self.roots.active_turns[tid] = "turn-main"

        def invoke(call_id="call-state"):
            return self.roots._callback(ReceivedMessage(1, {"method": "item/tool/call", "params": {
                "callId": call_id, "threadId": tid, "turnId": "turn-main",
                "tool": "gx_project_state", "arguments": {}}}))

        first = invoke()
        second = invoke()
        self.assertTrue(first["success"])
        self.assertTrue(second["success"])
        self.assertEqual(observed, [("gx_project_state", True, True)])


if __name__ == "__main__":
    unittest.main()
