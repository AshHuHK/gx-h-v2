"""Identical native IDs in two process homes are distinct GX identities."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from gx_core.p0 import evidence_delivery, schema
from gx_core.p0.roots import Roots
from gx_core.persistence import records, store


class PoolIsolation(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.conn = store.open_store(self.tmp / "gx.db")
        self.addCleanup(self.conn.close)
        schema.install(self.conn)
        self.run = records.create_run(self.conn, objective="Read two independent catalogues", project_ref="test", actor="test")
        self.roots = Roots(self.conn, run_id=self.run, cwd=self.tmp)
        self.ids = {}
        for pool in ("oauth", "kimi"):
            client = Mock()
            client.request.return_value = {"thread": {"id": "shared", "source": "appServer", "cwd": str(self.tmp / pool)}}
            self.roots.clients[pool] = client
            thread = self.roots._request("thread/start", {}, pool_id=pool)["thread"]
            self.ids[pool] = thread["id"]
            self.conn.execute("""INSERT INTO p0_roots(root_key,run_id,thread_id,cwd,role,model,effort,brief,state,pool_id)
                 VALUES(?,?,?,?, 'main','fixture','low','','archived_main',?)""",
                 (pool,self.run,thread["id"],thread["cwd"],pool))
            self.conn.execute("UPDATE p0_roots SET state='bound' WHERE root_key=?", (pool,))
            if pool == "oauth":
                # Two private task roots allow the same run to have multiple seats.
                task = records.create_task(self.conn,run_id=self.run,actor="test",kind="research_round",
                    role="evidence_reviewer",task_input={},required_artifacts=[],max_attempts=1)
                self.conn.execute("UPDATE p0_roots SET task_id=? WHERE root_key=?", (task,pool))

    def test_paged_items_go_to_the_bound_process(self):
        self.assertEqual(len(set(self.ids.values())),2)
        for pool, local in self.ids.items():
            client = self.roots.clients[pool]
            client.request.return_value = {"data": [{"turnId":"t","item":{"type":"subAgentActivity",
                                                   "agentThreadId":"shared"}}]}
            entry, = self.roots.delivery._turn_items(local, "t",pool)
            self.assertEqual(entry["item"]["agentThreadId"],local)
            self.assertEqual(client.request.call_args.args[1]["threadId"],"shared")
            self.assertIs(self.roots._client_for(thread_id=local),client)

    def test_each_recovery_reads_only_the_recipient_home(self):
        for pool in self.ids:
            home = self.tmp / pool
            folder = home / "sessions"
            folder.mkdir(parents=True)
            path = folder / "rollout.jsonl"
            item = {"type":"agent_message","recipient":"/root","author":"/root/reader","id":"amsg_same",
                    "content":[{"type":"input_text","text":pool}] ,
                    "internal_chat_message_metadata_passthrough":{"turn_id":"turn"}}
            rows = [{"type":"event_msg","payload":{"type":"thread_settings_applied","thread_id":"shared"}},
                    {"type":"response_item","payload":item}]
            path.write_text("".join(json.dumps(row)+"\n" for row in rows))
            with sqlite3.connect(home / "state_5.sqlite") as archive:
                archive.execute("CREATE TABLE threads(id TEXT,rollout_path TEXT)")
                archive.execute("INSERT INTO threads VALUES(?,?)",("shared",str(path)))
            self.roots._pool_homes[pool] = home
        for _ in range(2):
            for pool,local in self.ids.items():
                self.roots.delivery._archive_messages(local,pool)
        events = [json.loads(row[0]) for row in self.conn.execute("SELECT payload_json FROM events WHERE kind=?",
                                                                  (evidence_delivery.NATIVE_RECEIVED,))]
        self.assertCountEqual([(e["pool_id"],e["parent_thread_id"],e["text"]) for e in events],
                              [(pool,local,pool) for pool,local in self.ids.items()])

    def test_cold_first_observation_uses_the_acknowledged_turn_owner(self):
        root = self.roots._binding(self.ids["oauth"])
        task = root["task_id"]
        store.append_event(self.conn,run_id=self.run,kind="gx.native_input.assigned",
            subject_kind="native_input",subject_id="original",actor=root["thread_id"],payload={"task_id":task})
        self.conn.execute("""INSERT INTO p0_root_deliveries
            (run_id,event_id,thread_id,client_id,text_sha256,human,interrupt,state,method,turn_id)
            VALUES(?,?,?,'original','fixture',0,0,'acknowledged','turn/start','old-turn')""",
            (self.run,"original",root["thread_id"]))
        for turn in ("old-turn","without-owner"):
            item = {"type":"agent_message","recipient":"/root","author":"/root/reader","id":turn,
                    "content":[{"type":"input_text","text":"A short answer."}]}
            self.roots.delivery.native_item({**root,"task_id":"later"},turn,item,pool_id="oauth",historical=True)
        owners = dict(self.conn.execute("""SELECT json_extract(payload_json,'$.parent_turn_id'),
            json_extract(payload_json,'$.task_id') FROM events WHERE kind=?""",(evidence_delivery.NATIVE_RECEIVED,)))
        self.assertEqual(owners,{"old-turn":task,"without-owner":None})
