"""A selected series can move between researchers without sharing their parent material grants."""
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest

from gx_core.artifacts import ArtifactService
from gx_core.errors import ScopeDenied, StaleRevision
from gx_core.native_release import native_state
from gx_core.p0 import capability_views, derived_handoff, harness_policy, v62_modules, v62_sources
from gx_core.persistence import store
from tests.scripted_read_transport import ConfirmedCloseStudy
from tests.test_v62_outputs import start_series_goal


class DerivedHandoff(unittest.TestCase):
    def setUp(self):
        w = Path(self.enterContext(tempfile.TemporaryDirectory()))
        extra = w / "control.json"
        extra.write_text('{"readings":[1,3,5]}')
        with native_state(w / "state"), closing(store.open_store(w / "state/gx.db")) as conn:
            self.rid, self.src = start_series_goal(self, conn, w, effort="medium",
                extra_files=[dict(role="control", path=str(extra))],
                extra_spec=dict(objective="Can an increment be distinguished from a constant?",
                                discovery_policy=capability_views.DISCOVERY_POLICY,
                                harness_policy=harness_policy.VERSION))
            self.control = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?",
                                                   (self.rid,)).fetchone()[0])["files"][1]["artifact_ref"]
        self.s = self.enterContext(ConfirmedCloseStudy(w, reopen=True))
        self.db = self.s.conn
        self.lead = self.s.next_actor("run")
        pending = self.s.brief(self.lead).get("pi_method_scope", {}).get("status") == "pending"
        args = {"kind": "all", **({"pi_method_scope": []} if pending else {})}
        self.s.call(self.lead, "gx_query_catalog", args, "catalog")

    def transform(self, key, *refs, actor=None):
        return self.s.call(actor or self.lead, "gx_python_transform", dict(inputs=list(refs), code=(
            "from pathlib import Path\nPath(OUTPUT_PATH).write_bytes(Path(INPUTS[0]['path']).read_bytes())"),
            output_filename="copy.json"), key)

    @staticmethod
    def payload(ref):
        return dict(question="Are increments constant?", expected_output="Check equality and limits.", input_refs=[ref])

    def delegate(self, ref, key, actor=None):
        return self.s.call(actor or self.lead, "gx_open_module", self.payload(ref), key)

    def identity(self, actor):
        return dict(run_id=self.rid, task_id=actor.task_id, lease_id=actor.lease_id, thread_id=actor.thread,
                    turn_id=actor.turn)

    def read(self, actor, ref, key):
        self.assertEqual(self.s.read_json_artifact(actor, ref, key)["readings"], [1, 3, 5])

    def continue_turn(self, actor):
        new = replace(actor, turn="continuation")
        with store.transaction(self.db):
            self.db.execute("INSERT INTO p0_root_turn_usage(thread_id,turn_id,terminal_status) VALUES(?,?,'completed')",
                            (actor.thread, actor.turn))
            self.db.execute("""INSERT INTO p0_root_deliveries(run_id,event_id,thread_id,client_id,text_sha256,
                human,interrupt,state,method,turn_id) VALUES(?,?,?,?,?,0,0,'acknowledged','turn/start',?)""",
                (self.rid, new.turn, actor.thread, new.turn, "fixture", new.turn))
        self.s.roots.active_turns[actor.thread] = new.turn
        return new

    def index(self, source):
        assets = ArtifactService(self.db)
        raw = assets.read_bytes(source)
        with store.transaction(self.db):
            return v62_sources.persist_index(self.db, self.rid, source, assets.describe(source)["sha256"],
                                            "series.json", "text", len(raw), {}, v62_sources.document_index(raw, "text"))

    def retract(self, sid):
        with store.transaction(self.db):
            store.transition(self.db, machine="source", subject_id=sid, to_state="RETRACTED", actor="observer")

    def test_same_turn_two_hops_confirmed_then_replayed_without_expanding_either_grant(self):
        a = self.transform("first", self.src)
        mid = a["artifact_ref"]
        b = self.transform("second", mid)
        ref = b["artifact_ref"]
        self.assertEqual(a["sha256"], b["sha256"])
        self.assertEqual(len({mid, self.src, ref}), 3)
        # A result was produced without peer full-body confirmation:
        # Phase 23B-1 allows handoff (marked full_body_confirmed=False, zero read receipts signed)
        # while formal claim citation (`immediate_refs`) STILL requires confirmed full-body read!
        self.s.roots._call(dict(threadId=self.lead.thread, turnId=self.lead.turn, callId="unconfirmed",
                                tool="gx_read_artifact", arguments={"ref": ref}))
        with self.assertRaisesRegex(ScopeDenied, "gx_read_artifact"):
            derived_handoff.immediate_refs(self.db, self.identity(self.lead), (ref,))
        opened = self.delegate(ref, "open")
        self.assertEqual(self.delegate(ref, "open"), opened)
        self.assertEqual(self.delegate(ref, "again"), opened)
        grant, snapshot = self.db.execute("SELECT grant_json,snapshot_json FROM v62_modules").fetchone()
        self.assertEqual(json.loads(grant)["input_refs"], [ref])
        item, = json.loads(snapshot)["materials"]
        self.assertEqual(item["role"], "derived_transform")
        self.assertFalse(item.get("full_body_confirmed", True))
        self.assertEqual(item["publication"], {"derived_transform": b["transform_id"], "scope": "run", "sha256": b["sha256"]})
        # Confirming full-body read satisfies formal citation (`immediate_refs`).
        self.read(self.lead, ref, "confirm")
        self.assertEqual(derived_handoff.immediate_refs(self.db, self.identity(self.lead), (ref,)), (ref,))
        self.assertNotIn(ref, json.loads(self.db.execute("SELECT visible_refs_json FROM v6_decision_tasks "
                                                       "WHERE task_id=?", (self.lead.task_id,)).fetchone()[0]))
        worker = self.s.bind(opened["task_id"])
        self.read(worker, ref, "selected")
        for i, parent in enumerate((mid, self.src, self.control)):
            with self.assertRaises(ScopeDenied):
                self.read(worker, parent, "hidden-" + str(i))
        self.assertEqual(self.db.execute("SELECT count(*) FROM v62_modules").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)

    def test_continuation_reuses_same_lease_receipt_fences_old_turn_and_rejects_unread(self):
        ref = self.transform("first", self.src)["artifact_ref"]
        unread = self.transform("second-unread", self.src)["artifact_ref"]
        self.read(self.lead, ref, "first-read")
        resumed = self.continue_turn(self.lead)
        with self.assertRaises(ScopeDenied):
            self.delegate(ref, "late")
        # Formal citation (`immediate_refs`) STILL requires confirmed full-body gx_read_artifact!
        with self.assertRaisesRegex(ScopeDenied, "gx_read_artifact"):
            derived_handoff.immediate_refs(self.db, self.identity(resumed), (unread,))
        # Module handoff does NOT force full-body read (marks full_body_confirmed=False, no read receipt signed).
        opened_unread = self.delegate(unread, "unconfirmed", resumed)
        self.assertTrue(opened_unread["task_id"])
        snap_unread = json.loads(
            self.db.execute(
                "SELECT snapshot_json FROM v62_modules WHERE module_instance_id=?",
                (opened_unread["module_instance_id"],),
            ).fetchone()[0]
        )
        self.assertFalse(snap_unread["materials"][0].get("full_body_confirmed", True))
        # Formal citation STILL rejects unread even after handoff!
        with self.assertRaisesRegex(ScopeDenied, "gx_read_artifact"):
            derived_handoff.immediate_refs(self.db, self.identity(resumed), (unread,))
        # An already-confirmed full-body read from the prior turn on the SAME task/lease/thread passes both!
        self.assertEqual(derived_handoff.immediate_refs(self.db, self.identity(resumed), (ref,)), (ref,))
        self.assertTrue(self.delegate(ref, "ok", resumed)["task_id"])

    def test_replacement_lease_same_thread_does_not_inherit_instant_handoff(self):
        ref = self.transform("first", self.src)["artifact_ref"]
        a = self.lead
        with store.transaction(self.db):
            old = store.validate_lease(self.db, a.lease_id)
            store.release_lease(self.db, a.lease_id)
            lease = store.issue_lease(self.db, task_id=a.task_id, owner=old["owner"], principal=a.thread,
                                     worker_role=old["worker_role"], attempt=old["attempt"], seconds=600)
            new = lease["lease_id"]
            for table in ("tasks", "p0_roots"):
                self.db.execute(f"UPDATE {table} SET lease_id=? WHERE lease_id=?", (new, a.lease_id))
            store.append_event(self.db, run_id=self.rid, kind="p0.transport.lease_reissued", actor="gx",
                subject_kind="lease", subject_id=new, payload={"thread_id": a.thread, "task_id": a.task_id,
                    "turn_id": a.turn, "prior_lease": a.lease_id, "calls": [], "unconfirmed_calls": []})
        resumed = self.continue_turn(replace(a, lease_id=new))
        self.read(resumed, ref, "read-after-reissue")
        with self.assertRaises(ScopeDenied):
            self.delegate(ref, "reissued", resumed)

    def test_mixed_parents_retracted_between_selection_and_commit(self):
        sid = self.index(self.control)
        mid = self.transform("first", self.control)["artifact_ref"]
        ref = self.transform("second", self.src, mid)["artifact_ref"]
        self.read(self.lead, ref, "confirm")
        plan = v62_modules.prepare_open(self.db, **self.identity(self.lead), call_id="handoff", payload=self.payload(ref))
        self.retract(sid)
        with self.assertRaises(ScopeDenied):
            v62_modules.commit_open(self.db, plan)
        with self.assertRaises(ScopeDenied):
            self.delegate(ref, "after")
        self.assertEqual(self.db.execute("SELECT count(*) FROM v62_modules").fetchone()[0], 0)
        self.read(self.lead, ref, "diagnosis")

    def test_retraction_blocks_consultation_without_rewriting_preexisting_grant(self):
        sid = self.index(self.src)
        worker = self.s.bind(self.delegate(self.src, "stage")["task_id"])
        ref = self.transform("first", self.src, actor=worker)["artifact_ref"]
        self.read(worker, ref, "check")
        plan = v62_modules.prepare_open(self.db, **self.identity(worker), call_id="consult", payload=self.payload(ref))
        self.retract(sid)
        with self.assertRaises(ScopeDenied):
            v62_modules.commit_open(self.db, plan)
        self.assertEqual(self.db.execute("SELECT count(*) FROM v62_modules").fetchone()[0], 1)

    def test_changed_source_digest_unknown_source_and_private_material(self):
        mid = self.transform("first", self.src)["artifact_ref"]
        ref = self.transform("second", mid)["artifact_ref"]
        self.read(self.lead, ref, "check")
        for i, mutation in enumerate((
            "UPDATE p0_derived_transforms SET parent_sha256s_json='{}' WHERE artifact_ref=?",
            "UPDATE p0_derived_transforms SET parent_refs_json=json_array(artifact_ref) WHERE artifact_ref=?",
            "UPDATE artifacts SET published=0 WHERE artifact_ref=?",
            "UPDATE artifacts SET provenance_json=json_set(provenance_json,'$.pi_private_branch','restricted') WHERE artifact_ref=?"
        )):
            with self.subTest(case=i):
                self.db.execute("SAVEPOINT mutation")
                try:
                    self.db.execute(mutation, (mid,))
                    with self.assertRaises(ScopeDenied):
                        derived_handoff.require_origins(self.db, self.rid, [ref])
                finally:
                    self.db.execute("ROLLBACK TO mutation")
                    self.db.execute("RELEASE mutation")
        self.db.execute("DELETE FROM p0_root_artifact_reads WHERE artifact_ref=?", (ref,))
        with self.assertRaises(ScopeDenied) as revoked:
            self.delegate(ref, "no-access")
        with self.assertRaises(ScopeDenied) as unknown:
            self.delegate("gxa_absent", "unknown")
        self.assertEqual(str(revoked.exception), str(unknown.exception))

    def test_authenticated_read_cannot_replace_a_lost_producer_receipt_or_a_subagent_grant(self):
        ref = self.transform("first", self.src)["artifact_ref"]
        self.read(self.lead, ref, "check")
        self.db.execute("UPDATE artifacts SET provenance_json=json_set(provenance_json,'$.actor_kind',"
                        "'native_subagent') WHERE artifact_ref=?", (ref,))
        with self.assertRaises(ScopeDenied):
            self.delegate(ref, "not-root")
        self.db.execute("UPDATE artifacts SET provenance_json=json_set(provenance_json,'$.actor_kind',"
                        "'root') WHERE artifact_ref=?", (ref,))
        plan = v62_modules.prepare_open(self.db, **self.identity(self.lead), call_id="handoff", payload=self.payload(ref))
        self.db.execute("DELETE FROM p0_root_calls WHERE thread_id=? AND call_id='first'", (self.lead.thread,))
        with self.assertRaises(StaleRevision):
            v62_modules.commit_open(self.db, plan)
