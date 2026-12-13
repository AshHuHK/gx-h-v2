"""Two independent CSV publications may share bytes without sharing a passing receipt."""
from contextlib import closing
import json
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from gx_core.jobs.verification import RECEIPT_SCHEMA
from gx_core.p0 import consumption_gate as gate, cross_run_rsi, v62_sources


PASS = "ELIGIBLE"
GAP = "INELIGIBLE_UNASSESSED"
REJECT = "INELIGIBLE_REJECTED"
CONTRA = "INELIGIBLE_CONTRADICTED"
SHA = "a" * 64


class PublicationScope(unittest.TestCase):
    def setUp(self):
        self.db = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE runs(run_id, inputs_json);
            INSERT INTO runs VALUES('r', '{}'),('other', '{}');
            CREATE TABLE artifacts(run_id, artifact_ref, sha256, published, kind, job_id, rel_path,
                                   origin, put_by, provenance_json);
            CREATE TABLE events(event_id INTEGER PRIMARY KEY, run_id, kind, subject_id, payload_json);
        """)
        for ref in "ABF":
            self.db.execute("""INSERT INTO artifacts VALUES(?,?,?,1,'csv',?,?,'JOB_OUTPUT','meter','{}')""",
                            ("other" if ref == "F" else "r", ref, SHA, "j"+ref, ref+".csv"))
        gate.ensure_tables(self.db)
        self.withdrawals = {}

        def source(query, ref):
            gone = ref in self.withdrawals and self.withdrawals[ref] <= query.as_of_seq
            return SimpleNamespace(reason_code="SOURCE_RETRACTED" if gone else "OK", provenance_basis=[ref])

        self.enterContext(patch.object(v62_sources.EvidenceQuery, "source", source))

    def publish(self, ref, event, status=PASS, *, correction=None, failed=False, entity=None, criteria="", **extra):
        run, job = self.db.execute("SELECT run_id,job_id FROM artifacts WHERE artifact_ref=?", (ref,)).fetchone()
        outputs = {a["rel_path"]: dict(a) for a in self.db.execute(
            "SELECT * FROM artifacts WHERE run_id=? AND job_id=?", (run, job))}
        name = ref + ".csv"
        member = dict(output_name=name, member_id="meter", structure_sha256=outputs[name]["sha256"],
                      eligibility_status=status, member_entity_sha256=entity, criteria_sha256=criteria,
                      reason=f"reading-{event}", **extra)
        receipt = dict(schema=RECEIPT_SCHEMA, overall_scientific_verdict="VERIFIED",
                       schema_validation={"valid": True, "checked_count": 1},
                       consumption_eligibility=[member])
        if failed:
            receipt["evaluation_error"] = {"type": "test_failure"}
        if correction:
            receipt["scope_verifier_version"] = "gx.scoped_structure/1"
            member["scope_correction"] = dict(prior_receipt_ref=f"R{correction}",
                                              prior_receipt_sha256=str(correction)*64,
                                              prior_reason=f"reading-{correction}")
        self.db.execute("INSERT INTO events VALUES(?,?,'job.transition',?,'{}')", (event, run, job))
        gate.record_receipt_and_eligibility(
            self.db, run_id=run, job_id=job, capability="meter@1", receipt_artifact_ref=f"R{event}",
            receipt_sha256=str(event)*64, receipt_doc=receipt, published_by_name=outputs, settlement_event_id=event)
        self.db.commit()

    def withdraw(self, receipt, event):
        self.withdrawals[receipt] = event
        self.db.execute("INSERT INTO events VALUES(?,'r','withdraw',?,'{}')", (event, receipt))
        self.db.commit()

    def consume(self, ref="B", *, governed=True, **scope):
        return gate.check_artifact_consumable(
            self.db, "r", ref, consumer_capability="meter@2", consumption_path="named_port",
            resolved_use=(gate.PURPOSE_GENERAL, governed), **scope)

    def rows(self, ref="B", **scope):
        return gate._query_eligibility_rows(self.db, "r", artifact_ref=ref, **scope)

    def credit(self, ref, job, *, member_id=None):
        with patch.object(gate, "governed_structural_method", return_value=True):
            return cross_run_rsi.SiteRsiStore._evaluate_node_scientific_acceptance(
                self.db, "r", capability="meter@1", job_id=job, result_ref=ref, member_id=member_id)["status"]

    def test_ordinary_unassessed_file_is_unaffected_by_an_unrelated_pass(self):
        self.db.execute("UPDATE artifacts SET job_id=NULL, origin='INGEST' WHERE artifact_ref='B'")
        before = [self.consume(governed=g) for g in (True, False)]
        self.assertEqual([(r["eligible"], r["checked"]) for r in before], [(True, False)]*2)
        self.publish("A", 1)
        self.assertEqual([self.consume(governed=g) for g in (True, False)], before)
        self.assertEqual(self.credit("B", None), "UNKNOWN")
        self.assertTrue(self.consume("A")["checked"])
        self.assertEqual(self.credit("A", "jA"), "ACCEPTED")
        for scope in (dict(through_event=1), dict(criteria_sha256="c"*64)):
            with self.assertRaises(gate.ConsumptionEligibilityBlocked):
                self.consume(**scope)

    def test_one_job_does_not_certify_unexamined_outputs(self):
        self.db.execute("UPDATE artifacts SET job_id='jA' WHERE artifact_ref='B'")
        self.publish("A", 1)
        for digest in (SHA, "b"*64):
            with self.subTest(same_bytes=digest == SHA):
                self.db.execute("UPDATE artifacts SET sha256=? WHERE artifact_ref='B'", (digest,))
                self.assertEqual(self.rows(job_id="jA"), [])
                self.assertEqual(self.rows(job_id="jA", structure_sha256=digest), [])
                self.assertEqual(self.credit("B", "jA"), "UNKNOWN")
                with self.assertRaises(gate.ConsumptionEligibilityBlocked):
                    self.consume()
                self.assertFalse(self.consume(governed=False)["checked"])
                self.assertTrue(self.consume("A")["checked"])

    def test_only_local_grants_and_dimensions_can_supplement_missing_evidence(self):
        self.publish("B", 1, GAP, missing_dimensions=["range"])
        self.publish("A", 2, verified_dimensions=["range"])
        self.publish("B", 3)
        for scope in ({"ref": "B"}, {"ref": None, "job_id": "jB"}):
            with self.subTest(scope=scope):
                self.assertEqual([r["eligibility_status"] for r in self.rows(**scope)], [GAP])
        with self.assertRaises(gate.ConsumptionEligibilityBlocked):
            self.consume()
        self.assertEqual(self.credit("B", "jB"), "UNKNOWN")
        self.publish("B", 4, verified_dimensions=["range"])
        self.assertTrue(self.consume()["checked"])
        with self.assertRaises(gate.ConsumptionEligibilityBlocked):
            self.consume(through_event=3)

    def test_retraction_never_falls_back_to_peer_or_projection(self):
        self.publish("A", 1)
        self.publish("B", 2)
        self.withdraw("R2", 3)
        self.assertTrue(self.consume(through_event=2)["checked"])
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.credit("B", "jB"), "UNKNOWN")
        for scope in ({}, {"through_event": 3}):
            with self.assertRaises(gate.ConsumptionEligibilityBlocked):
                self.consume(**scope)
        self.assertTrue(self.consume("A")["checked"])

    def test_distinct_proven_entities_separate_negative_evidence(self):
        self.publish("A", 1, CONTRA, entity="1"*64)
        self.publish("B", 2, entity="2"*64)
        self.assertTrue(self.consume()["checked"])
        self.assertEqual(self.credit("B", "jB"), "ACCEPTED")
        self.assertEqual(self.credit("A", "jA"), "CONTRADICTED")

    def test_equal_or_unknown_entity_preserves_the_original_refutation(self):
        self.publish("A", 1, CONTRA, entity="1"*64)
        self.publish("B", 2, entity="1"*64)
        self.publish("B", 3)
        for cursor in (2, 3):
            with self.assertRaises(gate.ConsumptionEligibilityBlocked):
                self.consume(through_event=cursor)
            self.assertEqual({r["receipt_artifact_ref"] for r in self.rows(through_event=cursor)}, {"R1"})
        self.assertEqual(self.credit("B", "jB"), "CONTRADICTED")

    def test_external_correction_only_cancels_its_rejection(self):
        self.publish("A", 1, REJECT)
        self.publish("B", 2, GAP)
        self.publish("A", 3, correction=1)
        self.publish("B", 4)
        self.withdraw("R3", 5)
        for cursor, status, receipt in ((2, REJECT, "R1"), (3, GAP, "R2"), (4, PASS, "R4"), (5, REJECT, "R1")):
            with self.subTest(cursor=cursor):
                row, = self.rows(through_event=cursor)
                self.assertEqual((row["eligibility_status"], row["receipt_artifact_ref"]), (status, receipt))

    def test_failed_reassessment_cannot_cancel_a_rejection_or_supply_measurements(self):
        self.publish("A", 1, REJECT)
        self.publish("B", 2)
        self.publish("A", 3, GAP, failed=True, correction=1, verified_dimensions=["value"])
        self.withdraw("R3", 4)
        for cursor in (2, 3, 4):
            with self.subTest(cursor=cursor):
                row, = self.rows(through_event=cursor)
                self.assertEqual((row["eligibility_status"], row["receipt_artifact_ref"]), (REJECT, "R1"))
        logged = self.db.execute("""SELECT scope_correction_json, verified_dimensions_json
            FROM p0_consumption_eligibility_log WHERE receipt_artifact_ref='R3'""").fetchone()
        self.assertIsNone(logged[0])
        self.assertEqual(json.loads(logged[1]), [])

    def test_legacy_projection_keeps_one_complete_winning_row(self):
        self.publish("A", 1, REJECT)
        # A different rule starts another log group but competes for the same legacy key.
        self.publish("B", 2, criteria="c"*64)
        projected = self.db.execute("""SELECT job_id,artifact_ref,output_name,cohort_artifact_ref,
            eligibility_status,reason,receipt_artifact_ref,receipt_sha256 FROM p0_consumption_eligibility""").fetchone()
        self.assertEqual(tuple(projected), ("jA", "A", "A.csv", None, REJECT, "reading-1", "R1", "1"*64))

    def test_coalescing_an_unassessed_peer_never_splices_projection_sources(self):
        self.publish("A", 1)
        self.publish("B", 2, GAP)
        job, ref, output, status, rec = self.db.execute("""SELECT job_id,artifact_ref,output_name,
            eligibility_status,receipt_artifact_ref FROM p0_consumption_eligibility""").fetchone()
        self.assertEqual((job, ref, output, status, rec), ("jB", "B", "B.csv", GAP, "R2"))
        self.assertEqual(self.credit("B", "jB"), "UNKNOWN")
        with self.assertRaises(gate.ConsumptionEligibilityBlocked):
            self.consume()

    def test_empty_log_allows_exact_legacy_binding_without_reviving_a_withdrawal(self):
        self.publish("A", 1)
        self.db.execute("DELETE FROM p0_consumption_eligibility_log")
        self.assertTrue(self.consume("A")["checked"])
        self.assertEqual(self.credit("A", "jA"), "ACCEPTED")
        self.assertFalse(self.consume("B")["checked"])
        self.assertEqual(self.rows("B", structure_sha256=SHA, job_id="jA"), [])
        self.assertEqual(self.rows("A", through_event=1), [])
        self.withdraw("R1", 2)
        self.assertEqual(self.rows("A"), [])
        self.assertEqual(self.credit("A", "jA"), "UNKNOWN")

    def test_neither_log_nor_projection_can_identify_a_publication_from_null_refs(self):
        self.publish("A", 1)
        for table in ("p0_consumption_eligibility_log", "p0_consumption_eligibility"):
            self.db.execute(f"UPDATE {table} SET artifact_ref=NULL,cohort_artifact_ref=NULL")
        for source in ("log", "projection"):
            with self.subTest(source=source):
                if source == "projection":
                    self.db.execute("DELETE FROM p0_consumption_eligibility_log")
                self.assertEqual(self.rows("A", structure_sha256=SHA, job_id="jA"), [])
                self.assertEqual(self.credit("A", "jA"), "UNKNOWN")

    def test_legacy_mixed_row_must_match_its_recorded_sources(self):
        self.db.execute("UPDATE artifacts SET job_id='jA' WHERE artifact_ref='B'")
        self.publish("A", 1)
        self.db.execute("DELETE FROM p0_consumption_eligibility_log")
        # Simulate an old writer splicing B's output selector into A's grant.
        self.db.execute("UPDATE p0_consumption_eligibility SET artifact_ref='B',output_name='B.csv'")
        self.assertEqual(self.rows("B"), [])
        self.assertEqual(self.credit("B", "jA"), "UNKNOWN")

    def test_slice_parent_cannot_be_asserted_by_file_contents(self):
        self.publish("A", 1)
        self.db.execute("UPDATE artifacts SET kind='candidate_cohort',rel_path='channel.json' WHERE artifact_ref='B'")
        self.db.commit()
        for field in ("diagnostic_source", "slice_provenance"):
            body = json.dumps({field: {"parent_cohort_artifact_ref": "A", "parent_cohort_sha256": SHA}}).encode()
            with self.subTest(field=field), patch("gx_core.artifacts.ArtifactService") as service:
                service.return_value.read_bytes.return_value = body
                with self.assertRaises(gate.ConsumptionEligibilityBlocked):
                    self.consume(member_id="meter", through_event=1)

    def test_foreign_receipt_and_reference_are_not_local_evidence(self):
        self.publish("F", 1)
        self.assertEqual(self.rows("B", structure_sha256=SHA), [])
        self.assertEqual(self.credit("B", "jF"), "UNKNOWN")
        self.publish("A", 2)
        self.assertEqual(self.rows("F", structure_sha256=SHA, job_id="jA"), [])
        self.assertEqual(self.credit("F", "jA"), "UNKNOWN")
        self.assertTrue(self.consume("A")["checked"])

    def test_unknown_entity_cannot_dismiss_a_known_subjects_refutation(self):
        self.publish("A", 1, REJECT, entity="1"*64)
        self.publish("B", 2)
        self.assertEqual(self.credit("B", "jB"), "REJECTED")
        with self.assertRaises(gate.ConsumptionEligibilityBlocked):
            self.consume()

    def test_retracted_receipt_cannot_reappear_as_job_level_credit(self):
        self.publish("B", 1)
        self.withdraw("R1", 2)
        self.assertEqual(self.credit(None, "jB"), "UNKNOWN")
        self.assertEqual(self.credit("B", "jB"), "UNKNOWN")

    def test_cached_consumption_rechecks_the_bound_port(self):
        self.db.execute("UPDATE artifacts SET artifact_ref='gxa_B',job_id='jA' WHERE artifact_ref='B'")
        self.publish("A", 1)
        with self.assertRaises(gate.ConsumptionEligibilityBlocked):
            gate.check_cache_reuse_consumable(
                self.db, "r", source_node={}, consumer_capability="meter@2", input_refs=[], manifest_doc={},
                bound_entries=[dict(role="signal", artifact_ref="gxa_B", port_purpose=gate.PURPOSE_GENERAL,
                                    governed_port=True)])

    def test_correction_does_not_clear_an_unrelated_receipts_rejection(self):
        self.publish("A", 1, REJECT)
        self.publish("B", 2, REJECT)
        self.publish("A", 3, correction=1)
        self.publish("B", 4)
        rejection, = self.rows()
        self.assertEqual((rejection["eligibility_status"], rejection["receipt_artifact_ref"]), (REJECT, "R2"))

    def test_own_unassessed_result_cannot_borrow_a_later_positive_peer(self):
        self.publish("B", 1, GAP)
        self.publish("A", 2)
        with self.assertRaises(gate.ConsumptionEligibilityBlocked):
            self.consume()
        self.assertEqual(self.credit("B", "jB"), "UNKNOWN")
        self.assertEqual(self.credit("A", "jA"), "ACCEPTED")
        self.assertEqual([row["artifact_ref"] for row in self.rows(None, job_id="jB")], ["B"])

    def test_host_view_requires_local_parent_digest_purpose_selection_and_custody(self):
        self.publish("A", 1)
        self.publish("B", 2)
        self.publish("F", 3)

        def view(**changes):
            provenance = dict(parent_cohort_artifact_ref="A", parent_cohort_sha256=SHA,
                              downstream_purpose=gate.PURPOSE_GENERAL)
            provenance.update(changes)
            self.db.execute("""UPDATE artifacts SET kind='candidate_cohort',put_by='gx_consumption_gate',
                                provenance_json=? WHERE artifact_ref='B'""", (json.dumps(provenance),))
            self.db.commit()

        view()
        self.assertTrue(self.consume(member_id="meter")["checked"])
        with self.assertRaises(gate.ConsumptionEligibilityBlocked):
            self.consume(member_id="not-selected")
        for invalid in (dict(parent_cohort_artifact_ref="F"), dict(parent_cohort_sha256="e"*64),
                        dict(downstream_purpose=gate.PURPOSE_AUDIT_READONLY)):
            with self.subTest(invalid=invalid):
                view(**invalid)
                with self.assertRaises(gate.ConsumptionEligibilityBlocked):
                    self.consume(member_id="meter")
        view()
        self.withdraw("B", 4)
        with self.assertRaises(gate.ConsumptionEligibilityBlocked):
            self.consume(member_id="meter")

    def test_empty_entity_is_not_proof_of_an_independent_subject(self):
        self.publish("A", 1, CONTRA, entity="")
        self.publish("B", 2, entity="1"*64)
        with self.assertRaises(gate.ConsumptionEligibilityBlocked):
            self.consume()

    def legacy_job(self):
        self.publish("A", 1)
        self.db.execute("UPDATE p0_sci_verification_receipts SET summary_json='{}'")
        self.db.execute("DELETE FROM p0_consumption_eligibility_log")
        self.db.execute("DELETE FROM p0_consumption_eligibility")

    def test_old_job_only_receipt_is_limited_to_its_published_result(self):
        self.legacy_job()
        self.assertEqual(self.credit("A", "jA"), "ACCEPTED")
        self.assertEqual(self.credit("A", "jA", member_id="meter"), "UNKNOWN")
        self.db.execute("UPDATE artifacts SET job_id='jA' WHERE artifact_ref='F'")
        for ref in ("B", "F", "absent"):
            with self.subTest(ref=ref):
                self.assertEqual(self.credit(ref, "jA"), "UNKNOWN")
        self.db.execute("UPDATE artifacts SET published=0 WHERE artifact_ref='A'")
        self.assertEqual(self.credit("A", "jA"), "UNKNOWN")
        self.db.execute("UPDATE artifacts SET published=1 WHERE artifact_ref='A'")
        self.withdraw("R1", 2)
        self.assertEqual(self.credit("A", "jA"), "UNKNOWN")

    def test_old_publication_missing_job_needs_an_exact_successful_node(self):
        self.legacy_job()
        self.db.execute("UPDATE artifacts SET job_id=NULL WHERE artifact_ref='A'")
        self.assertEqual(self.credit("A", "jA"), "UNKNOWN")
        self.db.execute("CREATE TABLE v6_nodes(run_id,job_id,result_ref,status)")
        self.assertEqual(self.credit("A", "jA"), "UNKNOWN")
        self.db.executemany("INSERT INTO v6_nodes VALUES(?,?,?,?)", [
            ("other", "jA", "A", "SUCCEEDED"), ("r", "jB", "A", "SUCCEEDED"),
            ("r", "jA", "B", "SUCCEEDED"), ("r", "jA", "A", "FAILED")])
        self.assertEqual(self.credit("A", "jA"), "UNKNOWN")
        self.assertEqual(self.credit("B", "jA"), "UNKNOWN")  # explicit foreign job wins
        self.db.execute("INSERT INTO v6_nodes VALUES('r','jA','A','SUCCEEDED')")
        self.assertEqual(self.credit("A", "jA"), "ACCEPTED")

    def test_member_level_job_cannot_downgrade_to_legacy_job_acceptance(self):
        self.db.execute("UPDATE artifacts SET job_id='jA' WHERE artifact_ref='B'")
        self.publish("A", 1)
        self.db.execute("UPDATE p0_sci_verification_receipts SET summary_json='{}'")
        for table in ("p0_consumption_eligibility_log", "p0_consumption_eligibility"):
            with self.subTest(removed=table):
                self.db.execute("SAVEPOINT one_table")
                self.db.execute(f"DELETE FROM {table}")
                self.assertEqual(self.credit("B", "jA"), "UNKNOWN")
                self.db.execute("ROLLBACK TO one_table")
                self.db.execute("RELEASE one_table")
        self.db.execute("DELETE FROM p0_consumption_eligibility_log")
        self.db.execute("DELETE FROM p0_consumption_eligibility")
        for summary in ('{"member_sources":[]}', '{"schema_checked_count":null}'):
            self.db.execute("UPDATE p0_sci_verification_receipts SET summary_json=?", (summary,))
            self.assertEqual(self.credit("B", "jA"), "UNKNOWN")

    def test_two_host_views_require_a_valid_chain_to_the_original_publication(self):
        self.db.execute("INSERT INTO artifacts VALUES('r','C',?,1,'csv','jC','C.csv','JOB_OUTPUT','meter','{}')",
                        (SHA,))
        for event, ref in enumerate("ABC", 1):
            self.publish(ref, event)

        def bind(ref, parent, digest=SHA, purpose=gate.PURPOSE_GENERAL):
            pin = dict(parent_cohort_artifact_ref=parent, parent_cohort_sha256=digest, downstream_purpose=purpose)
            self.db.execute("""UPDATE artifacts SET kind='candidate_cohort', put_by='gx_consumption_gate',
                                provenance_json=? WHERE artifact_ref=?""", (json.dumps(pin), ref))
            self.db.commit()

        bind("C", "B")
        bind("B", "A")
        self.assertTrue(self.consume("C", member_id="meter")["checked"])
        for invalid in (dict(parent="A", digest="b"*64), dict(parent="A", purpose=gate.PURPOSE_AUDIT_READONLY),
                        dict(parent="F"), dict(parent="C")):
            with self.subTest(intermediate=invalid):
                bind("B", **invalid)
                with self.assertRaises(gate.ConsumptionEligibilityBlocked):
                    self.consume("C", member_id="meter")
        self.db.execute("UPDATE artifacts SET provenance_json='null' WHERE artifact_ref='B'")
        with self.assertRaises(gate.ConsumptionEligibilityBlocked):
            self.consume("C", member_id="meter")
        bind("B", "A")
        self.withdraw("B", 4)
        self.assertTrue(self.consume("C", member_id="meter", through_event=3)["checked"])
        with self.assertRaises(gate.ConsumptionEligibilityBlocked):
            self.consume("C", member_id="meter")
