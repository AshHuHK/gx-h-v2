"""Reapply a Lead's accepted analysis to fresh observations in the same Run."""
from hashlib import sha256
import json
import unittest

from acceptance.v621 import test_claim_publication as publication
from acceptance.v62a.interleavings_fixture import draft
from acceptance.v622.test_close import actual_packet
from gx_core.artifacts import ArtifactService
from gx_core.errors import IdempotencyConflict, SchemaInvalid, ScopeDenied
from gx_core.p0 import python_transform, v62_sources
from gx_core.persistence import store
from tests.test_science_claim_recovery import ClaimStudy, DIFFERENCES


class AnalysisReuse(ClaimStudy):
    opening_observation = True

    def setUp(self):
        super().setUp()
        self.original = self.transform()
        self.ref = self.original["artifact_ref"]
        self.assertEqual(self.s.read_json_artifact(self.lead, self.ref, "check")["deltas"], [2, 2])

    def advance_with(self, source, ref, name, readings, *other_refs):
        previous_thread = self.lead.thread
        result = self.call("gx_decide_revision", {"decision": draft(evidence=[source, ref, *other_refs])}, "accept-" + name)
        self.assertEqual(result["task_status"], "ACCEPTED")
        cli = publication.ClaimPublication()
        cli.gx, cli.folder = self.s, self.work
        later = cli.observe(name, {"readings": readings}, data=[])
        self.next_lead()
        self.assertNotEqual(self.lead.thread, previous_thread)
        self.assertEqual(self.s.read_json_artifact(self.lead, later, "read-" + name)["readings"], readings)
        return later

    def reuse(self, key, source, **overrides):
        args = dict(inputs=[source], reuse_code_from=self.ref, output_filename="delta.json")
        return self.call("gx_python_transform", {**args, **overrides}, key)

    def test_one_script_two_decisions_distinct_inputs_and_replay(self):
        later = self.advance_with(self.source, self.ref, "later", [8, 7, 10])
        packet = actual_packet(self.s, self.lead)["packet"]
        self.assertIn({"reuse_code_from": self.ref, "output_filename": "delta.json", "inputs": [self.source]},
                      packet["analysis_methods"])
        self.assertNotIn(DIFFERENCES, json.dumps(packet["analysis_methods"]))
        run = self.reuse("apply", later, operation_key="second")
        ref = run["artifact_ref"]
        self.assertNotEqual(ref, self.ref)
        self.assertEqual(self.s.read_json_artifact(self.lead, ref, "review")["deltas"], [-1, 3])
        digest = sha256(DIFFERENCES.encode()).hexdigest()
        self.assertEqual(run["script_sha256"], digest)
        self.assertEqual(self.original["script_sha256"], digest)
        provenance = json.loads(self.db.execute(
            "SELECT provenance_json FROM artifacts WHERE artifact_ref=?", (ref,)).fetchone()[0])
        self.assertEqual(provenance["reuse_code_from"], self.ref)
        for item in (run, provenance, python_transform.transform_record(self.db, self.run_id, ref)):
            self.assertEqual(item["parent_artifact_refs"], [later])
            self.assertEqual(set(item["parent_sha256s"]), {later})
            self.assertEqual(item["script_sha256"], digest)
        replay = self.reuse("retry", later, operation_key="second")
        self.assertEqual((replay["artifact_ref"], replay["transform_id"]), (ref, run["transform_id"]))
        with self.assertRaises(IdempotencyConflict):
            self.reuse("different", self.source, operation_key="second")
        self.assertEqual(len(self.s.rows("SELECT transform_id FROM p0_derived_transforms")), 2)
        self.assertEqual(self.s.rows("SELECT job_id FROM jobs"), [])

    def test_reuse_needs_one_accepted_direct_script_with_matching_arity(self):
        legacy = python_transform.tool_spec()["inputSchema"]
        self.assertNotIn("reuse_code_from", legacy["properties"])
        self.assertIn("code", legacy["required"])
        self.assertIn("reuse_code_from", python_transform.tool_spec(allow_reuse=True)["inputSchema"]["properties"])
        # Phase 20A: same-task direct author may immediately reuse their own committed transform before task acceptance.
        same_task = self.reuse("same-task-immediate", self.source)
        self.assertEqual(same_task["reuse_code_from"], self.ref)
        self.assertEqual(same_task["script_sha256"], self.original["script_sha256"])
        self.assertEqual(same_task["input_binding_mode"], "exact_same_inputs")
        later = self.advance_with(self.source, self.ref, "later", [8, 7, 10])
        with self.assertRaises(SchemaInvalid):
            self.call("gx_python_transform", dict(inputs=[later], output_filename="empty.json"), "neither")
        for key, changes in (("both", {"code": DIFFERENCES}), ("arity", {"inputs": [later, self.source]}),
                             ("raw", {"reuse_code_from": self.source}), ("unknown", {"reuse_code_from": "unknown"})):
            with self.subTest(key=key), self.assertRaises((ScopeDenied, SchemaInvalid)):
                self.reuse(key, later, **changes)
        self.assertEqual(len(self.s.rows("SELECT transform_id FROM p0_derived_transforms")), 2)

    def test_preview_preserves_slot_order_when_a_new_block_replaces_an_operand(self):
        later = self.advance_with(self.source, self.ref, "later", [8, 7, 10])
        pair = """from pathlib import Path
import json
left, right = [json.loads(Path(x['path']).read_text())['readings'] for x in INPUTS]
Path(OUTPUT_PATH).write_text(json.dumps({'gap': left[0] - right[0]}))
"""
        first_inputs = [later, self.source]
        direct = self.call("gx_python_transform", dict(inputs=first_inputs, code=pair,
                                                      output_filename="gap.json"), "contrast")["artifact_ref"]
        self.assertEqual(self.s.read_json_artifact(self.lead, direct, "read-gap")["gap"], 7)
        third = self.advance_with(later, direct, "third", [10, 12, 11], self.source)
        methods = actual_packet(self.s, self.lead)["packet"]["analysis_methods"]
        self.assertIn(dict(reuse_code_from=direct, output_filename="gap.json", inputs=first_inputs), methods)
        new_inputs = [third, later]
        result = self.call("gx_python_transform", dict(inputs=new_inputs, reuse_code_from=direct,
                                                      output_filename="gap.json"), "next-contrast")
        self.assertEqual(result["parent_artifact_refs"], new_inputs)
        self.assertEqual(self.s.read_json_artifact(self.lead, result["artifact_ref"], "review-gap")["gap"], 2)

    def test_same_script_bytes_do_not_make_code_sources_interchangeable_for_replay(self):
        other = self.call("gx_python_transform", dict(inputs=[self.source], output_filename="other.json",
                                                        code=DIFFERENCES), "alternative")
        other_ref = other["artifact_ref"]
        self.assertNotEqual(other_ref, self.ref)
        self.assertEqual(other["script_sha256"], self.original["script_sha256"])
        self.s.read_json_artifact(self.lead, other_ref, "review-alternative")
        later = self.advance_with(self.source, self.ref, "later", [8, 7, 10], other_ref)
        self.reuse("apply", later, operation_key="same-script")
        with self.assertRaises(IdempotencyConflict):
            self.reuse("swap", later, reuse_code_from=other_ref, operation_key="same-script")
        self.assertEqual(len(self.s.rows("SELECT transform_id FROM p0_derived_transforms")), 3)

    def test_retraction_after_delivery_prevents_use_as_a_method(self):
        assets = ArtifactService(self.db)
        raw = assets.read_bytes(self.source)
        with store.transaction(self.db):
            v62_sources.persist_index(self.db, self.run_id, self.source, assets.describe(self.source)["sha256"],
                "series.json", "text", len(raw), {}, v62_sources.document_index(raw, "text"))
        later = self.advance_with(self.source, self.ref, "later", [8, 7, 10])
        preview = actual_packet(self.s, self.lead)["packet"]["analysis_methods"]
        self.assertIn(self.ref, {row["reuse_code_from"] for row in preview})
        with store.transaction(self.db, transaction_owner="test", operation="retract", run_id=self.run_id):
            sid, = self.db.execute("SELECT source_id FROM sources WHERE blob_artifact_ref=?", (self.source,)).fetchone()
            store.transition(self.db, machine="source", subject_id=sid, to_state="RETRACTED", actor="observer")
        with self.assertRaises((ScopeDenied, SchemaInvalid)):
            self.reuse("withdrawn", later)
        self.assertEqual(len(self.s.rows("SELECT transform_id FROM p0_derived_transforms")), 1)

    def test_accepted_reapplication_cannot_be_a_new_code_source(self):
        later = self.advance_with(self.source, self.ref, "later", [8, 7, 10])
        second = self.reuse("apply", later)["artifact_ref"]
        self.s.read_json_artifact(self.lead, second, "review")
        third = self.advance_with(later, second, "third", [10, 12, 11])
        preview = actual_packet(self.s, self.lead)["packet"].get("analysis_methods", [])
        self.assertNotIn(second, {row["reuse_code_from"] for row in preview})
        with self.assertRaises((ScopeDenied, SchemaInvalid)):
            self.reuse("relay", third, reuse_code_from=second)
        self.assertEqual(len(self.s.rows("SELECT transform_id FROM p0_derived_transforms")), 2)

    def test_digest_mismatch_is_refused_before_rerunning_the_analysis(self):
        thread = self.lead.thread
        later = self.advance_with(self.source, self.ref, "later", [8, 7, 10])
        changed = self.db.execute("""UPDATE p0_v6_native_calls SET request_json=json_set(
            request_json,'$.arguments.code',?) WHERE thread_id=? AND call_id='delta'""",
            (DIFFERENCES + "# edited", thread))
        self.assertEqual(changed.rowcount, 1)
        self.assertIn("reuse_code_from", python_transform.tool_spec(allow_reuse=True)["inputSchema"]["properties"])
        with self.assertRaises((ScopeDenied, SchemaInvalid)):
            self.reuse("invalid", later)
        self.assertEqual(len(self.s.rows("SELECT transform_id FROM p0_derived_transforms")), 1)


if __name__ == "__main__":
    unittest.main()
