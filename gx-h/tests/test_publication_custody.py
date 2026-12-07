"""Custody at the real observe, supplement, cohort, withdrawal and successor boundaries."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from hypothesis import settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule

from gx_core.artifacts import ArtifactService
from gx_core.domain import ids
from gx_core.p0 import consumption_gate as gate, conversation, conversation_delivery, intent, v6_goal, v62_outputs, v62_sources, v621_policy
from gx_core.persistence import store
from tests.selected_cohort_fixture import SelectedCohortRun, settle_selection
from tests.evidence_reference_model import EvidenceHistory
from tests.test_wave2_brain_autonomy import _open_wave25_study


class ProductionStudy(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cohort_file = self.directory / "candidate-cohort.json"
        notice = self.directory / "notice.txt"
        notice.write_text("The inventory contains a counter.")
        self.member_sha = hashlib.sha256(notice.read_bytes()).hexdigest()
        self.candidates = [{"member_id": "A", "structure_sha256": self.member_sha},
                           {"member_id": "B", "structure_sha256": hashlib.sha256(b"sibling").hexdigest()}]
        self.cohort_file.write_text(json.dumps({"candidates": self.candidates}))
        twin = self.directory / "second-candidate-cohort.json"
        twin.write_bytes(self.cohort_file.read_bytes())
        self.study = _open_wave25_study(self, input_files=[
            {"role": "source", "path": str(notice)}, {"role": "input", "path": str(self.cohort_file)},
            {"role": "input", "path": str(twin)}])
        self.conn = self.study.conn
        self.rid = self.study.run_id
        self.parent, self.cohort, self.twin = self.study.materials
        self.assets = ArtifactService(self.conn)
        self.study.call(self.study.lead, "gx_read_source", {"source_ref":self.parent,"segment_id":"p1"}, "read-initial")
        self.sid = self.conn.execute("SELECT source_id FROM sources WHERE blob_artifact_ref=?", (self.parent,)).fetchone()[0]

    def assess(self, ref, cursor=None, rid=None):
        rid = rid or self.rid
        return v62_sources.EvidenceQuery(self.conn, rid, self.cursor() if cursor is None else cursor,
                                         v621_policy.pinned(self.conn, rid), "LEAD").source(ref)

    def cursor(self):
        return v62_sources.head_seq(self.conn)

    def observe(self, label, acquisition=None):
        raw = self.directory / "readout.json"
        raw.write_text('{"count": 7}')
        metadata = self.directory / "descriptor.json"
        metadata.write_text(json.dumps({"acquisition": acquisition or label, "source": "counter"}))
        return v62_outputs.ingest_measurement(self.conn, self.rid, source=label, scope="run", path=raw,
                    metadata_path=metadata, actor="operator")["artifact_ref"]

    def note(self, label, parent=None):
        action = dict(kind="supplement", text="A note from the operator.")
        if parent:
            action["source_ref"] = parent
        return intent._apply_local(self.conn, self.rid, label, action)["artifact_ref"]

    def record_members(self, cohort, purpose, link_member=False):
        digest = self.assets.describe(cohort)["sha256"]
        gate.ensure_tables(self.conn)
        if not self.conn.execute("""SELECT 1 FROM p0_consumption_eligibility_log WHERE downstream_purpose=?
                                    AND cohort_artifact_ref=?""", (purpose, cohort)).fetchone():
            receipts = [{
                "member_id": candidate["member_id"], "structure_sha256": candidate["structure_sha256"],
                "artifact_ref": self.parent if i == 0 and link_member else cohort, "downstream_purpose": purpose,
                "eligibility_status": "ELIGIBLE" if i == 0 else "INELIGIBLE_REJECTED", "reason": "measured",
            } for i, candidate in enumerate(self.candidates)]
            with store.transaction(self.conn):
                gate.record_receipt_and_eligibility(
                    self.conn, run_id=self.rid, job_id=cohort, capability="inventory@1",
                    receipt_artifact_ref=None, receipt_sha256=ids.sha256_of_obj(receipts), settlement_event_id=self.cursor(),
                    receipt_doc={"overall_scientific_verdict": "VERIFIED", "consumption_eligibility": receipts},
                    published_by_name={"candidate-cohort.json": {"artifact_ref": cohort, "sha256": digest}})
    def slice(self, writer=False, purpose=None, as_dict=False, cohort=None, link_member=False):
        purpose = purpose or gate.PURPOSE_GENERAL
        cohort = cohort or self.cohort
        self.record_members(cohort, purpose, link_member)
        answer = gate.check_artifact_consumable(self.conn, self.rid, cohort, consumer_capability="inspect@1",
                                                 consumption_path="named_port", explicit_purpose=purpose)
        self.assertTrue(answer["mixed_cohort_requires_slicing"])
        if as_dict:
            answer = json.loads(json.dumps(answer))
        if writer:
            with store.transaction(self.conn), patch.object(ArtifactService, "stage_bytes", side_effect=AssertionError("stage under writer")), patch.object(ArtifactService, "read_json", side_effect=AssertionError("read under writer")):
                return gate.materialize_filtered_cohort_if_needed(self.conn, self.rid, cohort, answer)
        return gate.materialize_filtered_cohort_if_needed(self.conn, self.rid, cohort, answer)

    def close(self):
        s = self.study
        s.call(s.lead,"gx_close_run",{"conclusion":"The inventory was inspected.","evidence_refs":[self.parent],
               "stop_reason":"SCIENTIFIC_COMPLETION","unresolved":[]},"close")
        s.advance()
        return self.conn.execute("SELECT event_id FROM events WHERE run_id=? AND kind='v6.run.closed'",
                                 (self.rid,)).fetchone()[0]

    def successor(self):
        text = "Review the previously registered material."
        key = "new-" + str(self.cursor())
        conversation.send(self.conn,self.rid,text,key,successor={"parent_material_refs":[self.parent]})
        payload = self.conn.execute("SELECT successor_json FROM p0_conversation_messages WHERE message_id=?",
                                    (key,)).fetchone()[0]
        rid = conversation_delivery.start_successor(self.conn, self.study.state, self.rid, key, text,
                        json.loads(payload), native_owner=True)["run_id"]
        doc = self.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()[0]
        return rid, json.loads(doc)["files"][0]["artifact_ref"]

    def withdraw(self, path):
        if path == "transition":
            with store.transaction(self.conn):
                store.transition(self.conn,machine="source",subject_id=self.sid,to_state="RETRACTED",actor="operator")
        else:
            fields = {"status":"status='RETRACTED'","flag":"retraction_status='RETRACTED'",
                      "both":"status='RETRACTED',retraction_status='RETRACTED'"}[path]
            self.conn.execute("UPDATE sources SET "+fields+" WHERE source_id=?", (self.sid,))

    def count_withdrawals(self):
        return self.conn.execute("SELECT count(*) FROM events WHERE subject_id=? AND kind='evidence.withdrawal.observed'",
                                 (self.sid,)).fetchone()[0]


class PublicationCustody(ProductionStudy):
    def test_acquisition_retries_new_activities_and_repackaging(self):
        a = self.observe("counter", "collection-a")
        b = self.observe("counter", "collection-b")
        self.assertEqual(self.observe("counter", "collection-a"), a)
        self.assertNotEqual(a, b)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM events WHERE run_id=? AND kind='v6.observation.added' AND subject_id='counter'", (self.rid,)).fetchone()[0], 2)
        one, two = self.assess(a), self.assess(b)
        self.assertEqual((one.status,two.status),("ELIGIBLE","ELIGIBLE"))
        self.assertNotEqual(one.provenance_basis["lineage"][0]["activity_id"],two.provenance_basis["lineage"][0]["activity_id"])
        self.assertEqual(self.assets.describe(a)["sha256"],self.assets.describe(b)["sha256"])
        note = self.note("summary-a", a)
        self.assertEqual(self.assess(note).provenance_basis["lineage"][0]["parents"],[a])

    def test_observe_existing_intake_only_certifies_it_from_the_acquisition_event(self):
        pending = self.assets.publish_bytes(namespace=self.rid, run_id=self.rid, rel_path="pending.txt",
                   kind="instrument_measurement", media_type="text/plain", data="counter 3", origin="INGEST")
        before = self.cursor()
        descriptor = self.directory / "counter3.json"
        descriptor.write_text(json.dumps({"source": "counter", "acquisition": "reading3"}))
        result = v62_outputs.ingest_measurement(self.conn, self.rid, scope="run", source="counter", actor="operator",
            path=None, metadata_path=descriptor, artifact_ref=pending.artifact_ref, expected_sha256=pending.sha256)
        self.assertEqual(self.assess(pending.artifact_ref, before).status, "UNKNOWN")
        self.assertEqual(self.assess(pending.artifact_ref, result["event_id"]).status, "ELIGIBLE")

    def test_operator_and_indexed_supplements_have_distinct_origins(self):
        own = self.note("authored")
        self.assertEqual(self.assess(own).provenance_basis["lineage"][0]["kind"],"PRIMARY_ACQUIRED")
        ref = v6_goal.supplement(self.conn,self.rid,self.sid)["artifact_ref"]
        self.assertEqual(self.assess(ref).provenance_basis["lineage"][0]["parents"], [self.parent])

    def test_first_slice_inside_writer_and_cached_slice(self):
        ref = self.slice(writer=True, as_dict=True)
        self.assertEqual(self.slice(),ref)
        self.assertEqual(self.slice(writer=True),ref)
        self.assertEqual(self.assess(ref).provenance_basis["lineage"][0]["parents"], [self.cohort])
        self.assertEqual(self.assets.read_json(ref)["candidates"], self.candidates[:1])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM events WHERE subject_id=? AND kind='artifact.published'",
                                          (ref,)).fetchone()[0],1)
        raw = self.assets.read_bytes(self.cohort)
        sid = v62_sources.persist_index(self.conn,self.rid,self.cohort,self.assets.describe(self.cohort)["sha256"],
                    "cohort.json","json",len(raw),{},v62_sources.document_index(raw,"json"))
        self.conn.execute("UPDATE sources SET status='RETRACTED' WHERE source_id=?", (sid,))
        self.assertEqual(self.assess(ref).reason_code, "SOURCE_RETRACTED")
        with self.assertRaises(gate.ConsumptionEligibilityBlocked):
            self.slice(as_dict=True)

    def test_real_dependency_bind_reopens_plan_on_another_writer_and_retries_rollback(self):
        study = SelectedCohortRun(self)
        parent = settle_selection(self, study=study)["candidate-cohort.json"]
        database = study.conn.execute("PRAGMA database_list").fetchone()[2]
        materialize = gate.materialize_filtered_cohort_if_needed
        first_bind = []

        def adopt(conn, rid, parent, decision, **kwargs):
            self.assertFalse(conn.in_transaction)
            selection = json.loads(json.dumps(decision))
            with closing(store.connect(database)) as other:
                with patch.object(ArtifactService, "stage_bytes", side_effect=AssertionError("stage under writer")), \
                     patch.object(ArtifactService, "read_bytes", side_effect=AssertionError("read under writer")):
                    with self.assertRaisesRegex(ValueError, "undo"):
                        with store.transaction(other):
                            first_bind.append(materialize(other, rid, parent, selection, **kwargs))
                            raise ValueError("undo")
                    self.assertIsNone(other.execute("SELECT artifact_ref FROM artifacts WHERE artifact_ref=?",
                                                    (first_bind[0],)).fetchone())
                    other.execute("BEGIN IMMEDIATE")
                    rolled_back = materialize(other, rid, parent, selection, **kwargs)
                    other.rollback()
                    self.assertIsNone(other.execute("SELECT 1 FROM events WHERE subject_id=?", (rolled_back,)).fetchone())
                    other.execute("BEGIN IMMEDIATE")
                    committed = materialize(other, rid, parent, selection, **kwargs)
                    other.commit()
                    return committed

        with patch.object(gate, "materialize_filtered_cohort_if_needed", side_effect=adopt):
            bound, job = study.dispatch(parent, "first")
        self.assertNotEqual(bound, first_bind[0])
        self.assertEqual(study.assessment(bound).provenance_basis["lineage"][0]["parents"], [parent])
        self.assertEqual(study.dispatch(parent, "second"), (bound, job))
        self.assertFalse(list(study.assets.staging_root().rglob("prepared-*")))

    def test_equal_bytes_different_parent_and_withdrawn_member(self):
        layer = self.slice(writer=False, link_member=True)
        independent = self.slice(writer=True, as_dict=True, cohort=self.twin)
        self.assertNotEqual(layer, independent)
        self.assertEqual(self.assets.describe(self.cohort)["sha256"], self.assets.describe(self.twin)["sha256"])
        self.assertEqual(self.assess(layer).status, "ELIGIBLE")
        self.assertEqual(self.assess(independent).status, "ELIGIBLE")
        self.withdraw("both")
        self.assertEqual(self.assess(layer).reason_code, "SOURCE_RETRACTED")
        self.assertEqual(self.assess(independent).status, "ELIGIBLE")
        with self.assertRaises(gate.ConsumptionEligibilityBlocked) as blocked:
            gate.check_artifact_consumable(self.conn, self.rid, layer, consumer_capability="inspect@1",
                consumption_path="default_result_ref", explicit_purpose=gate.PURPOSE_GENERAL)
        self.assertEqual(blocked.exception.details["reason"], "SOURCE_RETRACTED")
        self.assertTrue(gate.check_artifact_consumable(self.conn, self.rid, independent, consumer_capability="inspect@1",
                consumption_path="default_result_ref", explicit_purpose=gate.PURPOSE_GENERAL)["eligible"])

    def test_source_traces_across_close_and_followup(self):
        close = self.close()
        rid, child = self.successor()
        checkpoint = self.cursor()
        self.assertEqual(self.assess(child, checkpoint, rid).status, "ELIGIBLE")
        self.withdraw("flag")
        self.assertEqual(self.assess(child, rid=rid).reason_code, "SOURCE_RETRACTED")
        self.assertEqual(self.assess(child, checkpoint, rid).status, "ELIGIBLE")
        self.assertEqual(self.assess(self.parent, close).status, "ELIGIBLE")

    def test_status_edges_and_postclose_checkpoint(self):
        close = self.close()
        cursor = store.append_event(self.conn,run_id=self.rid,kind="audit.checkpoint",actor="test",payload={})
        self.assertEqual(self.assess(self.parent,cursor).status,"ELIGIBLE")
        for field in ("status","flag","both","transition"):
            with self.subTest(field=field):
                self.conn.execute("SAVEPOINT trial")
                try:
                    self.withdraw(field)
                    self.assertEqual(self.count_withdrawals(),1)
                    self.assertGreater(self.cursor(),cursor)
                    self.assertEqual(self.assess(self.parent).reason_code,"SOURCE_RETRACTED")
                    for check in (close,cursor):
                        self.assertEqual(self.assess(self.parent,check).status,"ELIGIBLE")
                    self.withdraw("both")
                    self.assertEqual(self.count_withdrawals(),1)
                finally:
                    self.conn.execute("ROLLBACK TO trial")
                    self.conn.execute("RELEASE trial")
                self.assertEqual((self.count_withdrawals(),self.cursor()),(0,cursor))

    def test_unproven_internal_publication_records_uncertainty(self):
        item = self.assets.publish_bytes(run_id=self.rid,namespace=self.rid,rel_path="internal.txt",
                                         data="unproven",kind="attachment")
        self.assertEqual(self.assess(item.artifact_ref).reason_code,"ORIGIN_UNPROVEN")
        payload = self.conn.execute("SELECT payload_json FROM events WHERE subject_id=? AND kind='artifact.published'",
                                    (item.artifact_ref,)).fetchone()[0]
        self.assertEqual(json.loads(payload)["evidence_origin"]["reason_code"],"ORIGIN_UNPROVEN")

class ProductionCustodyMachine(RuleBasedStateMachine):
    """The oracle consumes actions; GX supplies only instance handles and the corresponding event positions."""
    def __init__(self):
        super().__init__()
        self.site = ProductionStudy()
        self.site.setUp()
        self.oracle = EvidenceHistory()
        self.entities = {}
        self.checkpoints = []
        self.closed = False
        self.counter = 0
        for ref in (self.site.parent, self.site.cohort):
            self.published(ref, [], ref)

    def teardown(self):
        self.site.doCleanups()

    def published(self, ref, parents, activity=None, rid=None):
        if ref not in self.entities:
            seq, = self.site.conn.execute(
                "SELECT event_id FROM events WHERE subject_id=? AND kind='artifact.published'", (ref,)).fetchone()
            self.entities[ref] = rid or self.site.rid
            self.oracle.add(seq, "publish", ref, parents, activity, True)
        return ref

    @precondition(lambda self: not self.closed)
    @rule(sample=st.sampled_from(("first", "second", "first")))
    def collect(self, sample):
        ref = self.site.observe("counter", sample)
        activity = "acquisition:" + ids.sha256_of_obj([["counter"], [sample]])
        self.published(ref, [], activity)

    @precondition(lambda self: not self.closed)
    @rule(cited=st.booleans())
    def supplement(self, cited):
        self.counter += 1
        label = f"supplement-{self.counter}"
        ref = self.site.note(label, self.site.parent if cited else None)
        # Independently identify the operator-authored activity from the accepted input.
        sid = self.site.conn.execute("SELECT source_id FROM sources WHERE json_extract(provenance_json,'$.client_message_id')=?",
                                     (label,)).fetchone()[0]
        self.published(ref, [self.site.parent] if cited else [], None if cited else sid)

    @precondition(lambda self: not self.closed)
    @rule(writer=st.booleans(), copied=st.booleans())
    def filter_cohort(self, writer, copied):
        self.published(self.site.slice(writer=writer, as_dict=copied), [self.site.cohort])

    @rule(path=st.sampled_from(("transition", "status", "flag", "both")), rollback=st.booleans())
    def revoke(self, path, rollback):
        if self.site.count_withdrawals() and path == "transition":
            path = "status"
        before = self.site.cursor()
        was_withdrawn = self.site.count_withdrawals()
        class Undo(Exception):
            pass
        try:
            with store.transaction(self.site.conn):
                self.site.withdraw(path)
                if rollback:
                    raise Undo
        except Undo:
            assert self.site.cursor() == before
        if not rollback and not was_withdrawn:
            event, = self.site.conn.execute("""SELECT event_id FROM events WHERE subject_id=?
                 AND kind='evidence.withdrawal.observed'""", (self.site.sid,)).fetchone()
            self.oracle.add(event, "withdraw", self.site.parent)

    @rule()
    def checkpoint(self):
        self.checkpoints.append(self.site.cursor())

    @precondition(lambda self: not self.closed)
    @rule()
    def close_and_transfer(self):
        self.checkpoints.append(self.site.close())
        self.closed = True
        rid, child = self.site.successor()
        self.published(child, [self.site.parent], rid=rid)

    @invariant()
    def origin_and_history_agree(self):
        for cursor in set(self.checkpoints + [self.site.cursor()]):
            for ref, rid in self.entities.items():
                status, _, roots, _ = self.oracle.at(cursor, ref, "LEAD")
                result = self.site.assess(ref, cursor, rid)
                actual = {n["activity_id"] for n in result.provenance_basis["lineage"]
                          if n.get("kind") in ("PRIMARY_ACQUIRED", "DERIVED_NEW_EVALUATION")}
                assert (result.status, actual) == (status, roots), (ref, cursor, result, roots)


TestProductionCustody = ProductionCustodyMachine.TestCase
TestProductionCustody.settings = settings(max_examples=12, stateful_step_count=8, deadline=None,
                                         derandomize=True, database=None)
