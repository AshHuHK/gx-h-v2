"""Phase 1 receipt boundary through the CPU-only instrument Goal and job collector."""
from contextlib import closing
import json
from pathlib import Path
from shutil import copytree
import tempfile
import unittest
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.jobs.service import JobService
from gx_core.jobs.verification import NotApplicable, OutputVerifier
from gx_core.p0 import consumption_gate, manifest, sci_verification, v6_decisions, v6_jobs
from gx_core.persistence import store
from tests import test_v62_outputs as series, test_v6_named_ports as graph
from tests.test_v6_decisions import bind_native_fixture, branch, draft


def instrument_receipt(**job):
    outputs = [{"output_name": name, "sha256": sha}
               for name, (_, sha) in sorted(job["staged_files"].items(), reverse=True)]
    return {
        "schema": "gx.sci_verification_receipt/1",
        "job_id": job["job_id"], "run_id": job["run_id"], "capability": job["capability"],
        "operator_version": sci_verification.sm.OPERATOR_VERSION,
        "published_outputs": outputs,
        "layer1_frozen_intent": {"coverage_scope": {"checked": ["mean.json"], "missing": ["next.json"]}},
        "layer2_model_actual_read": {}, "layer3_coordinate_recomputation": {},
        "schema_validation": {"valid": None, "checked_count": 0},
        "consumption_eligibility": [], "overall_scientific_verdict": "REJECTED",
    }


class VerificationSettlement(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "gx.db"
        db = self.enterContext(closing(store.open_store(self.path)))
        package = copytree(series.FIXTURE, self.root / "package")
        script = package / "measure.py"
        # Deliberately self-certifying method. Its output must never count as
        # a backend verification receipt, even when its claim is plausible.
        script.write_text(script.read_text().replace('"schema": "mean/1"',
                          '"schema": "mean/1", "overall_scientific_verdict": "VERIFIED"'))
        self.enterContext(patch.object(series, "FIXTURE", package))
        self.run, raw = series.start_series_goal(self, db, self.root)
        node = dict(op="add_node", node="local:test", branch="local:sample", capability=series.METHOD,
                    inputs=[raw], parameters={}, depends_on=[], question="What is the mean?")
        decision = draft({**branch(), "budget_limits": {"job_submissions": 1, "cpu_seconds": 60}}, node)
        adopted = v6_decisions.adopt(db, **bind_native_fixture(db, self.run, self.root), decision=decision)
        self.node_id = adopted["aliases"]["local:test"]
        v6_jobs.advance(db, self.run)
        db.close()

    def settle(self):
        with closing(store.open_store(self.path)) as db:
            row = graph.NamedOutputs.settle(self, [self.node_id], db)[self.node_id]
            self.assertEqual(row["status"], "SUCCEEDED")
            self.job_id = row["job_id"]
        self.db = self.enterContext(closing(store.open_store(self.path)))
        JobService(self.db).reconcile(self.run)
        return manifest.read_manifest(self.db, self.job_id)["completion"]

    def test_model_agnostic_receipt_survives_restart_and_redelivery(self):
        with patch.object(sci_verification, "should_run_scientific_verification", return_value=True), \
             patch.object(sci_verification, "verify_staged_job_outputs", side_effect=instrument_receipt) as verify:
            completion = self.settle()
        verify.assert_called_once()
        self.assertIn("sci_verification_receipt", completion)
        meta = completion["sci_verification_receipt"]
        self.assertEqual(meta["overall_scientific_verdict"], "REJECTED")
        receipt = json.loads(ArtifactService(self.db).read_bytes(meta["artifact_ref"], expected_sha256=meta["sha256"]))
        self.assertEqual(receipt["job_id"], self.job_id)
        self.assertEqual(receipt["layer1_frozen_intent"]["coverage_scope"]["missing"], ["next.json"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM p0_sci_verification_receipts WHERE job_id=?",
                                         (self.job_id,)).fetchone()[0], 1)

    def test_skip_is_explicit_and_method_cannot_issue_its_own_receipt(self):
        with patch.object(sci_verification, "verify_staged_job_outputs") as evaluate:
            completion = self.settle()
        evaluate.assert_not_called()
        self.assertNotIn("sci_verification_receipt", completion)
        mean = next(row for row in completion["outputs"] if row["output_name"] == "mean.json")
        claim = json.loads(ArtifactService(self.db).read_bytes(mean["artifact_ref"]))
        self.assertEqual(claim["overall_scientific_verdict"], "VERIFIED")
        outcome, = self.db.execute("SELECT outcome_json FROM jobs WHERE job_id=?", (self.job_id,)).fetchone()
        skip = json.loads(outcome)["verification_skip"]
        self.assertIs(skip["applicable"], False)
        self.assertTrue(skip["reason"])

    def test_interrupted_receipt_commit_replays_once_with_trusted_verifier(self):
        def evaluate(**job):
            self.assertFalse(job["conn"].in_transaction)
            receipt = instrument_receipt(**job)
            receipt.update(operator_version="fixture.meter/1", overall_scientific_verdict="UNASSESSED")
            return receipt

        verifier = OutputVerifier("fixture.meter/1", evaluate)
        with patch.object(sci_verification, "settlement_verifier", return_value=verifier):
            with closing(store.open_store(self.path)) as db:
                with patch.object(consumption_gate, "record_receipt_and_eligibility",
                                  side_effect=RuntimeError("interrupt settlement")), \
                     self.assertRaisesRegex(RuntimeError, "interrupt settlement"):
                    graph.NamedOutputs.settle(self, [self.node_id], db)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM artifacts WHERE kind='sci_verification_receipt'"
                                            ).fetchone()[0], 0)
            completion = self.settle()
        meta = completion["sci_verification_receipt"]
        self.assertEqual(meta["overall_scientific_verdict"], "UNASSESSED")
        doc = json.loads(ArtifactService(self.db).read_bytes(meta["artifact_ref"], expected_sha256=meta["sha256"]))
        self.assertNotIn("evaluation_error", doc)
        self.assertEqual(doc["operator_version"], "fixture.meter/1")
        self.assertEqual(doc["layer1_frozen_intent"]["coverage_scope"]["missing"], ["next.json"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM artifacts WHERE kind='sci_verification_receipt'"
                                         ).fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM events WHERE subject_id=? "
                                         "AND kind='job.transition' AND new_state='SUCCEEDED'",
                                         (self.job_id,)).fetchone()[0], 1)

    def test_wrong_digest_records_failure_without_failing_job_or_releasing_members(self):
        def faulty(**job):
            receipt = instrument_receipt(**job)
            receipt.update(overall_scientific_verdict="VERIFIED", consumption_eligibility=[{"member_id": "a"}])
            receipt["published_outputs"][0]["sha256"] = "f" * 64
            return receipt

        with patch.object(sci_verification, "should_run_scientific_verification", return_value=True), \
             patch.object(sci_verification, "verify_staged_job_outputs", side_effect=faulty):
            completion = self.settle()
        meta = completion["sci_verification_receipt"]
        self.assertEqual(meta["overall_scientific_verdict"], "UNASSESSED")
        doc = json.loads(ArtifactService(self.db).read_bytes(meta["artifact_ref"], expected_sha256=meta["sha256"]))
        self.assertIn("digests", doc["evaluation_error"]["message"])
        self.assertEqual(doc["consumption_eligibility"], [])
        self.assertEqual({o["output_name"]: o["sha256"] for o in doc["published_outputs"]},
                         {o["output_name"]: o["sha256"] for o in completion["outputs"]})

    def test_invalid_member_reference_is_withheld_in_receipt_summary_and_ledger(self):
        def faulty(**job):
            receipt = instrument_receipt(**job)
            name = "mean.json"
            member = dict(member_id="bad", output_name=name, structure_sha256=job["staged_files"][name][1],
                          eligibility_status="ELIGIBLE", artifact_ref="unpublished")
            receipt.update(overall_scientific_verdict="VERIFIED", consumption_eligibility=[member])
            return receipt

        with patch.object(sci_verification, "should_run_scientific_verification", return_value=True), \
             patch.object(sci_verification, "verify_staged_job_outputs", side_effect=faulty):
            completion = self.settle()
        meta = completion["sci_verification_receipt"]
        self.assertEqual(meta["overall_scientific_verdict"], "UNASSESSED")
        doc = json.loads(ArtifactService(self.db).read_bytes(meta["artifact_ref"], expected_sha256=meta["sha256"]))
        row, = doc["consumption_eligibility"]
        self.assertEqual(row["source_conflict"]["artifact_ref"], "unpublished")
        summary = json.loads(self.db.execute("SELECT summary_json FROM p0_sci_verification_receipts WHERE job_id=?",
                                             (self.job_id,)).fetchone()[0])
        self.assertEqual(summary["member_source_conflicts"], [0])
        self.assertEqual(summary["member_sources"][0]["refs"], [])
        log, = self.db.execute("SELECT * FROM p0_consumption_eligibility_log WHERE job_id=?", (self.job_id,))
        self.assertEqual(log["eligibility_status"], "INELIGIBLE_UNASSESSED")
        self.assertIsNone(log["artifact_ref"])


class ReceiptContract(unittest.TestCase):
    def assess(self, evaluate):
        job = dict(job_id="j", run_id="r", capability="meter@1",
                   staged_files={name: (Path(name), "a" * 64) for name in ("left", "right")})
        return OutputVerifier(sci_verification.sm.OPERATOR_VERSION, evaluate).assess(**job)

    def test_declared_output_identity_includes_name_even_when_digests_are_equal(self):
        def meter(**job):
            receipt = instrument_receipt(**job)
            return {k: v for k, v in dict(receipt, overall_scientific_verdict="VERIFIED").items()
                    if not k.startswith("layer") and k != "schema_validation"}
        verified = self.assess(meter).document
        self.assertEqual(verified["overall_scientific_verdict"], "VERIFIED")
        self.assertIsNone(verified["schema_validation"]["valid"])
        output = {"output_name": "left", "sha256": "a" * 64}
        for changed in (dict(published_outputs=[output]), dict(published_outputs=[output, output]),
                        dict(schema="unsupported/1"), dict(job_id="foreign"), dict(run_id="other"),
                        dict(capability="meter@2"), dict(operator_version="untrusted/1"),
                        dict(schema_validation={"valid": "false"}), dict(overall_scientific_verdict="UNKNOWN")):
            with self.subTest(changed=changed):
                result = self.assess(lambda **job: dict(meter(**job), **changed)).document
                self.assertEqual(result["overall_scientific_verdict"], "UNASSESSED")
                self.assertTrue(result["evaluation_error"])
                self.assertEqual(result["published_outputs"][1]["output_name"], "right")

    def test_no_answer_exception_and_explicit_skip_are_distinct(self):
        def crash(**job):
            raise LookupError("meter not available")

        self.assertEqual(self.assess(crash).document["evaluation_error"]["type"], "LookupError")
        self.assertEqual(self.assess(lambda **job: None).document["overall_scientific_verdict"], "UNASSESSED")
        self.assertIsInstance(self.assess(lambda **job: NotApplicable("no instrument")), NotApplicable)
