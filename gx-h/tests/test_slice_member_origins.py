"""A slice keeps the member's source as of its creation, including ambiguous archived settlements."""
import json
from contextlib import closing
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.p0 import consumption_gate as gate, sci_verification, v62_sources
from gx_core.persistence import store
from tests.test_hotfix_1c1 import _settle_raw_job
from tests.test_publication_custody import ProductionStudy


class SliceMemberOrigins(ProductionStudy):
    def settle(self, *, name=None, explicit=None, complete=True):
        first = dict(self.candidates[0])
        if explicit:
            first["structure"] = {"artifact_ref": explicit, "sha256": self.member_sha}
        self.cohort_file.write_text(json.dumps({"candidates": [first, self.candidates[1]]}))
        original = self.assets.read_bytes(self.parent)
        structure = self.directory / "model.txt"
        structure.write_bytes(original)
        files = {"S1.txt": (structure, "text", "text/plain"),
                 "S2.txt": (structure, "text", "text/plain"),
                 "candidate-cohort.json": (self.cohort_file, "gx_candidate_cohort", "application/json")}
        rows = [{**candidate, "eligibility_status": status, "downstream_purpose": gate.PURPOSE_GENERAL}
                for candidate, status in zip(self.candidates, ("ELIGIBLE", "INELIGIBLE_REJECTED"))]
        if name:
            rows[0]["output_name"] = name
        receipt = {"overall_scientific_verdict": "VERIFIED", "consumption_eligibility": rows}
        transition = store.transition

        def historical_transition(conn, **kw):
            if not complete and kw.get("to_state") == "SUCCEEDED":
                kw["payload"].pop("outputs", None)
            return transition(conn, **kw)

        with patch.object(sci_verification, "should_run_scientific_verification", return_value=True), \
                patch.object(sci_verification, "verify_staged_job_outputs", return_value=receipt), \
                patch.object(store, "transition", historical_transition):
            _, refs, _ = _settle_raw_job(self.conn, self.assets, run_id=self.rid, tag="member_origin",
                capability_id="slice-inventory", capability_version="1", outputs_files=files)
        return refs

    def materialize(self, refs, *, legacy=False, writer=False):
        parent = refs["candidate-cohort.json"]
        if legacy:
            # The historical writer filled both columns by taking the first equal SHA.
            self.conn.execute("""UPDATE p0_sci_verification_receipts SET summary_json=json_remove(summary_json,
                '$.member_sources','$.settlement_event_id') WHERE run_id=?""", (self.rid,))
            self.conn.execute("""UPDATE p0_consumption_eligibility_log SET artifact_ref=?, output_name='S1.txt'
                WHERE cohort_artifact_ref=? AND member_id='A'""", (refs["S1.txt"], parent))
        decision = gate.check_artifact_consumable(self.conn, self.rid, parent, consumer_capability="inspect@1",
                        consumption_path="named_port", explicit_purpose=gate.PURPOSE_GENERAL)
        self.assertTrue(decision["mixed_cohort_requires_slicing"])
        publish = ArtifactService.register_materialized
        def register(assets, art, **kw):
            if legacy and kw.get("actor") == "gx_consumption_gate":
                kw["evidence_origin"] = {"kind": "DERIVED_SAME_SOURCE", "parents": [parent],
                                         "member_artifact_refs": [refs["S1.txt"]]}
            return publish(assets, art, **kw)
        with patch.object(ArtifactService, "register_materialized", register):
            if writer:
                with store.transaction(self.conn):
                    ref = gate.materialize_filtered_cohort_if_needed(self.conn, self.rid, parent, decision)
            else:
                ref = gate.materialize_filtered_cohort_if_needed(self.conn, self.rid, parent, decision)
        return ref, lambda: gate.materialize_filtered_cohort_if_needed(self.conn, self.rid, parent, decision)

    def retract(self, ref):
        data = self.assets.read_bytes(ref)
        sid = v62_sources.persist_index(self.conn, self.rid, ref, self.assets.describe(ref)["sha256"],
                 ref, "text", len(data), {}, v62_sources.document_index(data, "text"))
        self.conn.execute("UPDATE sources SET status='RETRACTED' WHERE source_id=?", (sid,))

    def verdict(self, ref, cursor=None):
        answer = self.assess(ref, cursor)
        return answer.status, answer.reason_code

    def test_legacy_guess_and_guessed_name_are_one_fact(self):
        refs = self.settle()
        ref, reuse = self.materialize(refs, legacy=True)
        checkpoint = self.cursor()
        self.assertEqual(self.verdict(ref), ("UNKNOWN", "ORIGIN_UNPROVEN"))
        self.retract(refs["S1.txt"])
        self.assertEqual(self.verdict(ref), ("UNKNOWN", "ORIGIN_UNPROVEN"))
        self.assertEqual(reuse(), ref)
        # A later, explicit assertion against the same member/bytes cannot change the old slice.
        with store.transaction(self.conn):
            later = store.append_event(self.conn, run_id=self.rid, actor="test", kind="audit.checkpoint", payload={})
            gate.record_receipt_and_eligibility(self.conn, run_id=self.rid, job_id="independent-review",
                capability="review@1", receipt_artifact_ref=None, receipt_sha256="f"*64, settlement_event_id=later,
                receipt_doc={"consumption_eligibility": [{"member_id": "A", "structure_sha256": self.member_sha,
                    "artifact_ref": self.parent, "eligibility_status": "ELIGIBLE"}]},
                published_by_name={"candidate-cohort.json": self.assets.describe(refs["candidate-cohort.json"])})
        self.retract(refs["S2.txt"])
        self.assertEqual(self.verdict(ref), ("INELIGIBLE", "SOURCE_RETRACTED"))
        with self.assertRaises(gate.ConsumptionEligibilityBlocked):
            reuse()
        self.assertEqual(self.verdict(ref, checkpoint), ("UNKNOWN", "ORIGIN_UNPROVEN"))

    def test_new_ambiguous_group_with_only_second_output_withdrawn(self):
        refs = self.settle()
        ref, reuse = self.materialize(refs)
        self.assertEqual(self.verdict(ref), ("UNKNOWN", "ORIGIN_UNPROVEN"))
        self.retract(refs["S2.txt"])
        self.assertEqual(self.verdict(ref), ("UNKNOWN", "ORIGIN_UNPROVEN"))
        self.assertEqual(reuse(), ref)
        self.retract(refs["S1.txt"])
        self.assertEqual(self.verdict(ref), ("INELIGIBLE", "SOURCE_RETRACTED"))

    def test_legacy_plan_rechecks_withdrawals_on_another_writer(self):
        refs = self.settle()
        parent = refs["candidate-cohort.json"]
        ref, _ = self.materialize(refs, legacy=True)
        decision = gate.check_artifact_consumable(self.conn, self.rid, parent, consumer_capability="inspect@1",
                        consumption_path="named_port", explicit_purpose=gate.PURPOSE_GENERAL)
        self.retract(refs["S1.txt"])
        database = self.conn.execute("PRAGMA database_list").fetchone()[2]
        with closing(store.connect(database)) as other, patch.object(ArtifactService, "read_bytes",
                                                                     side_effect=AssertionError("read under writer")):
            with store.transaction(other):
                self.assertEqual(gate.materialize_filtered_cohort_if_needed(other, self.rid, parent, decision), ref)
        # The second writer must use current withdrawals, not a cached eligibility answer.
        self.retract(refs["S2.txt"])
        with closing(store.connect(database)) as other, store.transaction(other), patch.object(
                ArtifactService, "read_bytes", side_effect=AssertionError("read under writer")):
            with self.assertRaises(gate.ConsumptionEligibilityBlocked):
                gate.materialize_filtered_cohort_if_needed(other, self.rid, parent, decision)

    def test_missing_historical_settlement_output_list_stays_unknown(self):
        refs = self.settle(complete=False)
        ref, reuse = self.materialize(refs, legacy=True)
        self.retract(refs["S1.txt"])
        self.retract(refs["S2.txt"])
        self.assertEqual(self.verdict(ref), ("UNKNOWN", "ORIGIN_UNPROVEN"))
        self.assertEqual(reuse(), ref)

    def test_original_named_receipt_beats_legacy_guessed_name(self):
        refs = self.settle(name="S2.txt")
        ref, reuse = self.materialize(refs, legacy=True)
        self.retract(refs["S1.txt"])
        self.assertEqual(self.verdict(ref), ("ELIGIBLE", "VERIFIED_ORIGIN"))
        self.assertEqual(reuse(), ref)
        self.retract(refs["S2.txt"])
        self.assertEqual(self.verdict(ref), ("INELIGIBLE", "SOURCE_RETRACTED"))

    def test_new_slice_uses_explicit_member_across_writer_and_cache(self):
        refs = self.settle(explicit=self.parent)
        ref, reuse = self.materialize(refs, writer=True)
        self.retract(refs["S1.txt"])
        self.retract(refs["S2.txt"])
        self.assertEqual(self.verdict(ref), ("ELIGIBLE", "VERIFIED_ORIGIN"))
        self.assertEqual(reuse(), ref)
        self.retract(self.parent)
        self.assertEqual(self.verdict(ref), ("INELIGIBLE", "SOURCE_RETRACTED"))
