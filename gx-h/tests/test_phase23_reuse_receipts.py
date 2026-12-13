"""Job-level reuse vetoes across default ports, corrections and withdrawal of the receipt."""
from contextlib import closing
import json
import sqlite3
import unittest
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.capabilities.input_domain import HANDOFF
from gx_core.domain import ids
from gx_core.p0 import consumption_gate as gate, v6_jobs
from tests import test_phase18_plugin_contract as numerical


def record(db, run, job, verdict, artifact=None):
    receipt = {"overall_scientific_verdict": verdict}
    with db:
        db.execute("BEGIN IMMEDIATE")
        gate.record_receipt_and_eligibility(
            db, run_id=run, job_id=job, capability=numerical.series.METHOD,
            receipt_artifact_ref=artifact.artifact_ref if artifact else None,
            receipt_sha256=artifact.sha256 if artifact else ids.sha256_of_obj(receipt),
            receipt_doc=receipt, published_by_name={})


class JobVeto(unittest.TestCase):
    def test_eligibility_tables_are_optional_and_other_runs_do_not_veto(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            record(db, "r", "j", "CONTRADICTED")
            db.execute("DROP TABLE p0_consumption_eligibility_log")
            db.execute("DROP TABLE p0_consumption_eligibility")
            for purpose in (gate.PURPOSE_GENERAL, gate.PURPOSE_AUDIT_READONLY, gate.PURPOSE_DIAGNOSTIC):
                with self.subTest(purpose=purpose):
                    def check(run):
                        return gate.check_cache_reuse_consumable(
                            db, run, source_node={"job_id": "j"}, input_refs=[], consumer_capability="meter@1",
                            manifest_doc={"port_purposes": {"default": purpose}})
                    self.assertTrue(check("another")["eligible"])
                    with self.assertRaises(gate.ConsumptionEligibilityBlocked):
                        check("r")


class CompletedJob(unittest.TestCase):
    def setUp(self):
        self.case = case = numerical.PluginContract()
        self.addCleanup(case.doCleanups)
        series = numerical.series
        start = series.start_series_goal

        def install(*args, **kwargs):
            path = series.FIXTURE / "series.json"
            spec = json.loads(path.read_text())
            spec["manifest"].setdefault("applicable_domain", {})[HANDOFF] = {
                "port_purposes": {"readings": "audit_readonly", "default": "audit_readonly"}}
            path.write_text(json.dumps(spec))
            return start(*args, **kwargs)

        with patch.object(series, "start_series_goal", install):
            case.start("return {}")
        self.db, self.run_id = case.db, case.run
        self.writer = self.enterContext(closing(sqlite3.connect(case.tmp / "gx.db", isolation_level=None)))
        owner = case.submit()
        self.assertEqual(owner["status"], "SUCCEEDED")
        self.job = owner["job_id"]

    def repeat(self, expected, concurrent=None):
        calls = []
        finish = v6_jobs._finish

        def commit(conn, node, status, **kwargs):
            if status == "REUSED":
                calls.append(status)
                self.assertFalse(conn.in_transaction)
                if concurrent:
                    concurrent()
            return finish(conn, node, status, **kwargs)

        with patch.object(v6_jobs, "_finish", commit):
            result = self.case.submit("again")
        self.assertEqual(result["status"], expected)
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)
        if expected == "REUSED":
            self.assertEqual(result["job_id"], self.job)
        self.assertEqual(len(calls), int(expected == "REUSED" or concurrent is not None))

    def test_readonly_default_does_not_hide_a_job_contradiction(self):
        record(self.writer, self.run_id, self.job, "CONTRADICTED")
        self.repeat("BLOCKED")

    def test_late_replacement_of_existing_receipt(self):
        record(self.writer, self.run_id, self.job, "VERIFIED")
        self.repeat("BLOCKED", lambda: record(self.writer, self.run_id, self.job, "CONTRADICTED"))

    def test_superseded_contradiction_does_not_veto_a_current_unassessed_receipt(self):
        record(self.writer, self.run_id, self.job, "CONTRADICTED")
        record(self.writer, self.run_id, self.job, "UNASSESSED")
        self.repeat("REUSED")

    def register_source(self, sid, artifact, legacy):
        self.writer.execute("""INSERT INTO sources
            (namespace,source_id,status,kind,blob_artifact_ref,blob_sha256,text_coverage,created_at)
            VALUES(?,?,?,'report',?,?,'full','now')""",
            (self.run_id, sid, "RETRACTED" if legacy else "REGISTERED", artifact.artifact_ref, artifact.sha256))
        if not legacy:
            self.writer.execute("UPDATE sources SET status='RETRACTED' WHERE source_id=?", (sid,))

    def publish(self, origin):
        artifact = ArtifactService(self.db).publish_bytes(
            run_id=self.run_id, namespace=self.run_id, job_id=self.job, kind="sci_verification_receipt",
            rel_path="verification/receipt.json", data='{"overall_scientific_verdict":"CONTRADICTED"}',
            evidence_origin=origin)
        record(self.writer, self.run_id, self.job, "CONTRADICTED", artifact)
        return artifact

    def withdraw(self, *, legacy=False):
        artifact = self.publish({"kind": "DERIVED_NEW_EVALUATION", "activity_id": self.job, "history_complete": True})
        self.register_source("s", artifact, legacy)

    def background(self):
        self.writer.execute("""INSERT INTO events(run_id,ts,kind,actor,subject_kind,subject_id,payload_json)
            VALUES(?,'now','unrelated','test','run',?,'{}')""", (self.run_id, self.run_id))

    def test_unrelated_writes_do_not_force_retry_of_dated_withdrawal(self):
        self.withdraw()
        self.repeat("REUSED", self.background)

    def test_unrelated_writes_do_not_force_retry_of_legacy_withdrawal(self):
        self.withdraw(legacy=True)
        self.repeat("REUSED", self.background)

    def test_cleared_legacy_flag_requires_recheck(self):
        self.withdraw(legacy=True)
        self.repeat("BLOCKED", lambda: self.writer.execute("UPDATE sources SET status='REGISTERED' WHERE source_id='s'"))

    def test_event_of_a_different_source_instance_does_not_lift_veto(self):
        self.withdraw()
        self.repeat("BLOCKED", lambda: self.writer.execute("UPDATE sources SET blob_sha256='other' WHERE source_id='s'"))

    def test_one_reinstated_alternative_invalidates_the_joint_withdrawal(self):
        refs = []
        for sid in ("left", "right"):
            part = ArtifactService(self.db).publish_bytes(
                run_id=self.run_id, namespace=self.run_id, kind="observation", rel_path=sid, data=sid,
                evidence_origin={"kind": "PRIMARY_ACQUIRED", "history_complete": True})
            refs.append(part.artifact_ref)
            self.register_source(sid, part, legacy=True)
        self.publish({"kind": "DERIVED_SAME_SOURCE", "parents": [], "member_source_groups": [refs]})
        self.repeat("BLOCKED", lambda: self.writer.execute(
            "UPDATE sources SET status='REGISTERED' WHERE source_id='right'"))

    def test_snapshot_witness_survives_unrelated_traffic(self):
        artifact = self.publish({"kind": "DERIVED_NEW_EVALUATION", "activity_id": self.job, "history_complete": True})
        self.writer.execute("""INSERT INTO events(run_id,ts,kind,actor,payload_json)
            VALUES(?,'now','v6.run.closed','test',?)""",
            (self.run_id, json.dumps({"retracted_source_refs": [artifact.artifact_ref]})))
        check = gate.check_cache_reuse_consumable(
            self.db, self.run_id, source_node={"job_id": self.job}, input_refs=[],
            consumer_capability=numerical.series.METHOD)
        self.background()
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.assertTrue(check["receipt_fence"].matches(self.db, self.run_id, self.job))

    def test_unrelated_withdrawn_artifact_cannot_excuse_a_contradiction(self):
        self.withdraw()
        self.writer.execute("UPDATE p0_sci_verification_receipts SET receipt_sha256=? WHERE job_id=?",
                            ("0" * 64, self.job))
        self.repeat("BLOCKED")
