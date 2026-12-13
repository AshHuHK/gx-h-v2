"""Numeric instrument receipts. A skipped measurement has no numeric value."""
import json
import unittest
from unittest.mock import patch

from gx_core.jobs.verification import OutputVerifier
from gx_core.p0 import consumption_gate as gate, cross_run_rsi, evidence_audit_closeout as closeout, sci_verification
from tests import test_phase1_verifier as meter, test_phase19_publication_scope as publisher


class Coverage(unittest.TestCase):
    def settle(self, validation, *, top=None, error=None, readings=None, sibling=None):
        case = meter.VerificationSettlement()
        self.addCleanup(case.doCleanups)
        case.setUp()

        def evaluate(**job):
            doc = meter.instrument_receipt(**job)
            doc.update(operator_version="coverage/1", overall_scientific_verdict="VERIFIED")
            if validation is None:
                del doc["schema_validation"]
            else:
                doc["schema_validation"] = validation
            if top is not None:
                doc["schema_valid"] = top
            if error is not None:
                doc["evaluation_error"] = error
            if readings is not None:
                doc["layer3_coordinate_recomputation"] = readings

            def member(name, status):
                return dict(output_name=name, member_id=name, structure_sha256=job["staged_files"][name][1],
                            eligibility_status=status)

            doc["consumption_eligibility"] = [member("mean.json", "ELIGIBLE")]
            if sibling:
                doc["consumption_eligibility"].append(member("next.json", sibling))
                doc["overall_scientific_verdict"] = sibling.removeprefix("INELIGIBLE_")
            return doc

        with patch.object(sci_verification, "settlement_verifier", return_value=OutputVerifier("coverage/1", evaluate)):
            completion = case.settle()  # reopens SQLite and reconciles the job
        self.db, self.run_id, self.job = case.db, case.run, case.job_id
        self.refs = {o["output_name"]: o["artifact_ref"] for o in completion["outputs"]}
        self.meta = completion["sci_verification_receipt"]
        outcome, = self.db.execute("SELECT outcome_json FROM jobs WHERE job_id=?", (self.job,)).fetchone()
        event, = self.db.execute("SELECT payload_json FROM events WHERE kind='job.transition' AND subject_id=? "
                                 "AND new_state='SUCCEEDED'", (self.job,)).fetchall()
        self.assertEqual(json.loads(outcome)["sci_verification_receipt"], self.meta)
        self.settlement = json.loads(event[0])["scientific_settlement"]
        self.assertEqual(self.settlement["receipt"], self.meta)
        row = self.db.execute("SELECT summary_json,schema_valid FROM p0_sci_verification_receipts WHERE job_id=?",
                              (self.job,)).fetchone()
        self.summary, self.compat_valid = json.loads(row[0]), row[1]
        self.assertEqual(self.readback()["summary"], self.summary)

    def readback(self):
        return closeout._load_sci_receipts_by_job(self.db, self.run_id)[self.job]

    def credit(self, name="mean.json"):
        with patch.object(gate, "governed_structural_method", return_value=True):
            return cross_run_rsi.SiteRsiStore._evaluate_node_scientific_acceptance(
                self.db, self.run_id, capability="meter@1", job_id=self.job, result_ref=self.refs[name],
                member_id=name)["status"]

    def check_schema(self, valid, count, errors):
        for row in (self.meta, self.summary):
            self.assertIs(row["schema_valid"], valid)
            self.assertEqual(row["schema_checked_count"], count)
        self.assertEqual(self.summary["schema_errors_count"], errors)
        self.assertEqual(self.compat_valid, int(valid is True))

    def test_measured_and_unmeasured_validation(self):
        for fields, valid, count, errors in (
                ({"valid": None, "checked_count": 0}, None, 0, None),
                ({"valid": True, "checked_count": 0, "errors": []}, None, 0, None),
                ({"valid": False, "checked_count": 1, "errors": ["bad"]}, False, 1, 1),
                ({"valid": True, "checked_count": 1, "errors": []}, True, 1, 0)):
            with self.subTest(fields=fields):
                self.settle(fields)
                self.assertEqual(self.credit(), "REJECTED" if valid is False else "ACCEPTED")
                self.check_schema(valid, count, errors)
                for field in ("chiral_inversion_count", "receptor_mutation_count", "origin_unplaced_sidechain_atoms",
                              "cross_interface_severe_clashes"):
                    self.assertIsNone(self.summary[field])

    def test_legacy_booleans_without_count_and_nested_precedence(self):
        for fields, top, valid in ((None, False, False), (None, True, True),
                                   ({"valid": True}, False, True), ({"valid": False}, True, False)):
            with self.subTest(fields=fields, top=top):
                self.settle(fields, top=top)
                self.assertEqual(self.credit(), "ACCEPTED" if valid else "REJECTED")
                self.check_schema(valid, None, None)

    def test_unknown_schema_does_not_penalize_a_healthy_member(self):
        for sibling in ("INELIGIBLE_UNASSESSED", "INELIGIBLE_CONTRADICTED"):
            with self.subTest(sibling=sibling):
                self.settle({}, sibling=sibling)
                self.assertEqual(self.meta["overall_scientific_verdict"], sibling.removeprefix("INELIGIBLE_"))
                self.assertEqual(self.credit(), "ACCEPTED")
                self.assertEqual(self.credit("next.json"),
                                 "UNKNOWN" if sibling == "INELIGIBLE_UNASSESSED" else "CONTRADICTED")
                self.check_schema(None, None, None)

    def test_failed_evaluation_cannot_reuse_residual_measurements(self):
        self.settle({"valid": True, "checked_count": 2, "errors": []}, error={"type": "Interrupted"},
                    readings={"total_chiral_inversions": 4, "total_receptor_mutations": 1,
                              "total_origin_unplaced_sidechain_atoms": 3, "total_cross_interface_severe_clashes": 0})
        self.assertEqual(self.credit(), "UNKNOWN")
        self.assertEqual(self.meta["overall_scientific_verdict"], "UNASSESSED")
        self.assertEqual(self.summary["eligible_member_count"], 0)
        self.assertIs(self.summary["evaluation_error"], True)
        self.check_schema(None, None, None)
        for field in ("chiral_inversion_count", "receptor_mutation_count", "origin_unplaced_sidechain_atoms",
                      "cross_interface_severe_clashes"):
            self.assertIsNone(self.summary[field])
        read = self.readback()
        self.assertIsNone(read["chiral_inversion_count"])
        self.assertIsNone(read["receptor_mutation_count"])
        self.assertEqual(read["contradicted_reasons"], [])

    def test_empty_error_object_is_visible_at_settlement(self):
        self.settle({"valid": True, "checked_count": 1}, error={})
        self.assertTrue(self.settlement["evaluation_error"])
        self.assertEqual(self.meta["overall_scientific_verdict"], "UNASSESSED")
        self.assertIs(self.summary["evaluation_error"], True)
        self.assertEqual(self.summary["eligible_member_count"], 0)
        self.assertEqual(self.credit(), "UNKNOWN")
        self.check_schema(None, None, None)

    def test_error_marker_blocks_grants_but_does_not_erase_a_refutation(self):
        self.settle({"valid": True, "checked_count": 1}, sibling="INELIGIBLE_CONTRADICTED")
        # Reassessment can encounter an existing ledger and a later error summary.
        self.db.execute("UPDATE p0_sci_verification_receipts SET summary_json=? WHERE job_id=?",
                        (json.dumps(dict(self.summary, schema_checked_count=None, schema_valid=None,
                                         evaluation_error=True)), self.job))
        self.assertEqual(self.credit(), "UNKNOWN")
        self.assertEqual(self.credit("next.json"), "CONTRADICTED")

    def test_readback_distinguishes_zero_missing_and_legacy_sql_counts(self):
        self.settle({"valid": True, "checked_count": 1},
                    readings={"total_chiral_inversions": 0, "total_receptor_mutations": 2})
        self.assertEqual(self.summary["chiral_inversion_count"], 0)
        self.assertIsNone(self.summary["cross_interface_severe_clashes"])
        self.assertEqual(self.readback()["contradicted_reasons"], ["receptor_mutations=2"])
        # Simulate an older summary that did not distinguish missing observations from zeros.
        self.db.execute("UPDATE p0_sci_verification_receipts SET schema_valid=0,chiral_inversion_count=5,"
                        "receptor_mutation_count=0,summary_json=? WHERE job_id=?",
                        (json.dumps({"schema_valid": True, "chiral_inversion_count": 0}), self.job))
        self.assertEqual(self.credit(), "REJECTED")
        old = self.readback()
        self.assertEqual(old["chiral_inversion_count"], 5)
        self.assertEqual(old["contradicted_reasons"], ["chiral_inversions=5"])


class CoverageInput(unittest.TestCase):
    """Direct reassessments and old projections share a two-file CSV fixture."""

    def publish(self, **fields):
        case = publisher.PublicationScope()
        self.addCleanup(case.doCleanups)
        case.setUp()
        write = gate.record_receipt_and_eligibility

        def direct(db, **kwargs):
            kwargs["receipt_doc"].update(fields)
            write(db, **kwargs)

        with patch.object(gate, "record_receipt_and_eligibility", direct):
            case.publish("A", 1)
        doc, = case.db.execute("SELECT summary_json FROM p0_sci_verification_receipts").fetchone()
        return case, json.loads(doc)

    def test_direct_invalid_coverage_cannot_turn_into_legacy_success(self):
        for fields in ({"evaluation_error": {}}, {"schema_validation": ["malformed"]},
                       {"schema_validation": ["malformed"], "evaluation_error": {"type": "failure"}},
                       {"schema_validation": {"valid": "true"}},
                       *({"schema_validation": {"valid": True, "checked_count": n}} for n in (-1, True, 2**63))):
            with self.subTest(fields=fields):
                case, summary = self.publish(**fields)
                self.assertIsNone(summary["schema_valid"])
                self.assertIsNone(summary["schema_checked_count"])
                self.assertIs(summary["evaluation_error"], True)
                self.assertEqual(summary["eligible_member_count"], 0)
                self.assertEqual(case.credit("A", "jA"), "UNKNOWN")

    def test_counter_outside_sqlite_range_does_not_interrupt_settlement(self):
        _, summary = self.publish(layer3_coordinate_recomputation={
            "total_chiral_inversions": 2**63, "total_receptor_mutations": 2**63 - 1})
        self.assertIsNone(summary["chiral_inversion_count"])
        self.assertEqual(summary["receptor_mutation_count"], 2**63 - 1)

    def test_broken_receipt_is_not_an_empty_legacy_receipt(self):
        case, _ = self.publish()
        for legacy_only in (False, True):
            if legacy_only:
                case.db.execute("DELETE FROM p0_consumption_eligibility_log")
            for data in ("{", "null", "[]", '{"member_sources":[null]}', "{}"):
                with self.subTest(data=data, legacy_only=legacy_only):
                    case.db.execute("UPDATE p0_sci_verification_receipts SET summary_json=?", (data,))
                    if legacy_only:
                        self.assertEqual(len(case.rows("A")), int(data == "{}"))
                    else:
                        self.assertEqual(case.credit("A", "jA"), "ACCEPTED" if data == "{}" else "UNKNOWN")
                        row = closeout._load_sci_receipts_by_job(case.db, "r")["jA"]
                        self.assertIsInstance(row["summary"], dict)
