"""Recover receipt namespaces from frozen transport identities, including ambiguous same-ID archives."""
import json
import tempfile
import unittest
from pathlib import Path

from gx_core.p0 import evidence_delivery as delivery, schema
from gx_core.p0.roots import Roots
from gx_core.persistence import records, store


class HistoricalPoolReceipts(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.conn = store.open_store(self.tmp / "gx.db")
        self.addCleanup(self.conn.close)
        schema.install(self.conn)
        self.run = records.create_run(self.conn, objective="Read a bibliography", project_ref="test", actor="test")

    def root(self, thread, provider, pool=None):
        self.conn.execute("""INSERT INTO p0_roots(root_key,run_id,thread_id,cwd,role,model,effort,brief,state,provider,pool_id)
            VALUES(?,?,?,?,'main','fixture','low','','archived_main',?,?)""",
                          (thread, self.run, thread, str(self.tmp / thread), provider, pool))

    def receipt(self, thread, call, **extra):
        store.append_event(self.conn, run_id=self.run, subject_kind=delivery.SUBJECT, subject_id="gxa_notice",
            kind=delivery.EVENT, actor=thread,
            payload=dict(recipient_id=thread, recipient_seat="LEAD", turn_id="turn", call_id=call,
                         delivery_kind="DOCUMENT", **extra))

    def calls(self, pool=None):
        return {f["call_id"]: f["pool_id"] for f in delivery.receipt_metadata(
            self.conn, self.run, 99999, "LEAD", "gxa_notice", pool_id=pool)}

    def test_explicit_transport_and_root_or_child_provider_recovery(self):
        self.root("oauth-reader", "openai")
        self.root("module", "kimi")
        self.conn.execute("""INSERT INTO p0_native_child_meters(child_id,run_id,root_id,parent_id,owner_turn)
            VALUES('reader',?,'module','module','turn')""", (self.run,))
        self.receipt("reader", "child")
        self.receipt("oauth-reader", "root")
        self.receipt("orphan", "direct", pool_id="kimi")
        self.assertEqual(self.calls("kimi"), {"child": "kimi", "direct": "kimi"})
        self.assertEqual(self.calls("oauth"), {"root": "oauth"})

    def test_pre_pool_frozen_policy_recovers_only_proven_single_home(self):
        for provider, expected in (("openai","oauth"), ("kimi","kimi")):
            with self.subTest(provider=provider):
                policy = {"p0_role_profiles": {"main": {"provider": provider}, "planner": {"provider": provider}}}
                self.conn.execute("UPDATE runs SET agent_policy_json=? WHERE run_id=?", (json.dumps(policy), self.run))
                self.assertEqual(delivery.receipt_pool(self.conn, self.run, "archived-reader"), expected)
        policy["p0_role_profiles"]["main"]["provider"] = "openai"
        self.conn.execute("UPDATE runs SET agent_policy_json=? WHERE run_id=?", (json.dumps(policy), self.run))
        self.assertEqual(delivery.receipt_pool(self.conn, self.run, "archived-reader"), "UNKNOWN")

    def test_colliding_bare_id_does_not_give_either_pool_a_legacy_receipt(self):
        self.root("reader", "openai", "oauth")
        self.root("kimi:reader", "kimi", "kimi")
        self.receipt("reader", "unmarked")
        self.receipt("kimi:reader", "namespaced")
        self.receipt("reader", "direct", pool_id="oauth")
        self.assertEqual(self.calls(), {"unmarked": "UNKNOWN", "namespaced": "kimi", "direct": "oauth"})
        self.assertEqual(self.calls("oauth"), {"direct": "oauth"})
        self.assertEqual(self.calls("kimi"), {"namespaced": "kimi"})
        self.assertEqual(self.calls("UNKNOWN"), {"unmarked": "UNKNOWN"})

    def test_recovery_preserves_observation_without_defaulting_to_a_live_client(self):
        roots = Roots(self.conn, run_id=self.run, cwd=self.tmp)
        self.root("shared", "openai")
        self.root("kimi:shared", "kimi", "kimi")
        item = {"type":"agent_message", "recipient":"/root", "author":"/root/reader", "id":"amsg_1",
                "content":[{"type":"input_text","text":"The source was reviewed."}]}
        root = {"run_id": self.run, "thread_id":"shared", "task_id":None}
        self.assertIsNone(roots.pool_for_thread("shared"))
        self.assertEqual(roots.pool_for_thread("kimi:shared"), "kimi")
        for pool in (None,None,"kimi","oauth"):
            roots.delivery.native_item(root, "historical-turn", item, pool_id=pool)
        events = self.conn.execute("SELECT json_extract(payload_json,'$.pool_id') FROM events WHERE kind=?",
                                   (delivery.NATIVE_RECEIVED,))
        self.assertCountEqual([r[0] for r in events], ["UNKNOWN", "kimi", "oauth"])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM events WHERE kind=?", (delivery.EVENT,)).fetchone()[0], 0)
