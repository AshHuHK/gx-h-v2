"""Dependency binding must publish exactly the members and receipts selected by the gate."""
import json
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.domain import ids
from gx_core.persistence import store
from gx_core.p0 import consumption_gate as gate, sci_verification, v6_jobs, v62_sources
from tests.test_hotfix_1c1 import _settle_raw_job
from tests.test_publication_custody import ProductionStudy


class SelectedSliceReceipts(ProductionStudy):
    def settlement(self, *, same_bytes=False):
        first, second = self.candidates
        if same_bytes:
            second = dict(second, structure_sha256=self.member_sha)
        self.cohort_file.write_text(json.dumps({"candidates": [first, second]}))
        structure = self.directory / "candidate.txt"
        structure.write_bytes(self.assets.read_bytes(self.parent))
        rows = [dict(first, eligibility_status="ELIGIBLE", output_name="S1.txt",
                     verified_dimensions=[gate.PURPOSE_RAW_COVALENT]),
                dict(second, eligibility_status="INELIGIBLE_REJECTED", output_name="S2.txt")]
        files = {"S1.txt": (structure, "text", "text/plain"), "S2.txt": (structure, "text", "text/plain"),
                 "candidate-cohort.json": (self.cohort_file, "gx_candidate_cohort", "application/json")}
        receipt = {"overall_scientific_verdict": "VERIFIED", "consumption_eligibility": rows}
        with patch.object(sci_verification, "should_run_scientific_verification", return_value=True), \
             patch.object(sci_verification, "verify_staged_job_outputs", return_value=receipt):
            _, refs, _ = _settle_raw_job(self.conn, self.assets, run_id=self.rid, tag="selection",
                capability_id="slice-inventory", capability_version="1", outputs_files=files)
        return refs

    def bind(self, parent, purpose):
        answer = gate.check_artifact_consumable(self.conn, self.rid, parent, consumer_capability="inspect@1",
            consumption_path="named_port", explicit_purpose=purpose)
        return gate.materialize_filtered_cohort_if_needed(self.conn, self.rid, parent, answer)

    def retract(self, ref):
        data = self.assets.read_bytes(ref)
        sid = v62_sources.persist_index(self.conn, self.rid, ref, self.assets.describe(ref)["sha256"],
            ref, "text", len(data), {}, v62_sources.document_index(data, "text"))
        self.conn.execute("UPDATE sources SET status='RETRACTED' WHERE source_id=?", (sid,))

    def test_equal_bytes_on_rejected_sibling_preserve_the_selected_candidate(self):
        refs = self.settlement(same_bytes=True)
        args = self.conn, {"run_id": self.rid}, {"capability": "inspect@1", "depends_on": [],
                                                "inputs": [refs["candidate-cohort.json"]]}
        ref, = v6_jobs._dependencies(*args)
        self.assertEqual(self.assets.read_json(ref)["candidates"], self.candidates[:1])
        self.retract(refs["S2.txt"])
        self.assertEqual(self.assess(ref).reason_code, "VERIFIED_ORIGIN")
        self.assertEqual(v6_jobs._dependencies(*args), [ref])

    def test_native_and_projected_purposes_reuse_the_same_bound_receipt(self):
        refs = self.settlement()
        parent = refs["candidate-cohort.json"]
        self.assert_original_receipt_controls_reuse(refs, [self.bind(parent, purpose)
            for purpose in (gate.PURPOSE_GENERAL, gate.PURPOSE_RAW_COVALENT)])

    def assert_original_receipt_controls_reuse(self, refs, slices):
        self.retract(refs["S2.txt"])
        cursor = self.cursor()
        self.retract(refs["S1.txt"])
        for purpose, ref in zip((gate.PURPOSE_GENERAL, gate.PURPOSE_RAW_COVALENT), slices):
            with self.subTest(purpose=purpose):
                self.assertEqual(self.assess(ref, cursor).reason_code, "VERIFIED_ORIGIN")
                self.assertEqual(self.assess(ref).reason_code, "SOURCE_RETRACTED")
                with self.assertRaises(gate.ConsumptionEligibilityBlocked) as blocked:
                    self.bind(refs["candidate-cohort.json"], purpose)
                self.assertEqual(blocked.exception.details["reason"], "SOURCE_RETRACTED")

    def test_only_the_receipt_selected_after_reassessment_supplies_member_lineage(self):
        refs = self.settlement()
        parent = refs["candidate-cohort.json"]
        row = dict(self.candidates[0], eligibility_status="ELIGIBLE", output_name="S2.txt")
        receipt = {"consumption_eligibility": [row]}
        with store.transaction(self.conn):
            event = store.append_event(self.conn, run_id=self.rid, actor="test", kind="audit.checkpoint", payload={})
            gate.record_receipt_and_eligibility(self.conn, run_id=self.rid, job_id="reassessment",
                capability="review@1", receipt_artifact_ref=None, receipt_sha256=ids.sha256_of_obj(receipt),
                receipt_doc=receipt, settlement_event_id=event,
                published_by_name={name: self.assets.describe(refs[name]) for name in ("candidate-cohort.json", "S2.txt")})
        ref = self.bind(parent, gate.PURPOSE_GENERAL)
        self.retract(refs["S1.txt"])
        self.assertEqual(self.assess(ref).reason_code, "VERIFIED_ORIGIN")
        self.assertEqual(self.bind(parent, gate.PURPOSE_GENERAL), ref)
        self.retract(refs["S2.txt"])
        self.assertEqual(self.assess(ref).reason_code, "SOURCE_RETRACTED")

    def test_old_projected_slice_with_an_empty_origin_recovers_original_receipt(self):
        refs = self.settlement()
        parent = refs["candidate-cohort.json"]
        generic = self.bind(parent, gate.PURPOSE_GENERAL)
        publish = ArtifactService.register_materialized
        def historical(assets, material, **kwargs):
            if kwargs.get("actor") == "gx_consumption_gate":
                kwargs["evidence_origin"] = dict(kind="DERIVED_SAME_SOURCE", parents=[parent],
                                                 member_source_groups=[[]], member_artifact_refs=[])
            return publish(assets, material, **kwargs)
        with patch.object(ArtifactService, "register_materialized", historical):
            archived = self.bind(parent, gate.PURPOSE_RAW_COVALENT)
        self.assert_original_receipt_controls_reuse(refs, [generic, archived])
