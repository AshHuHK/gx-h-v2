"""Exercise input-scoped withdrawal through admission, the signed CPU worker, Lead and export."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest

from gx_core.artifacts import ArtifactService
from gx_core.p0 import manifest, research_report, v6_goal, v6_jobs, v62_sources
from gx_core.persistence import store
from tests.frozen_method_fixture import frozen_options
from test_enzyme_pipeline_v3 import _admit_study, _run_review_node, lead, native_state
from test_epistasis_claim_withdrawal import project
from test_track22_batch1 import _write_epistasis_inputs


def exercise(work, version, withdrawn, *, catapro_endpoint="kcat", empty=False, temperature=50, declared=True):
    records = [{"variant_id": variant, "value": value, "row_id": str(i), "source_ref": "assay",
                "stage": "initial_rate_kinetics", "condition_key": "one", "endpoint": "kcat", "unit": "s^-1"}
               for i, (variant, value) in enumerate((("WT", 1), ("A", 2), ("B", 2), ("AB", 4.5)))]
    conditions = {"substrate_id": "trehalose", "temperature_c": 50, "ph": 7, "duration_minutes": 30}
    if version == 6:
        records = [dict(row, source="instrument", conditions=dict(conditions, temperature_c=temperature)) for row in records]
    paths = _write_epistasis_inputs(work / "inputs", {"records": [] if empty else records})
    if version == 6:
        paths["assay"] = work / "inputs/assay.json"
        paths["assay"].write_text(json.dumps({"schema": "gx.enzyme_assay/2", "parent_id": "TEST_ENZ",
            **conditions, "substrate_smiles": "CO", "target_endpoint": {"endpoint": "kcat", "unit": "s^-1",
            "conditions": conditions, "measurement_stage": "initial_rate_kinetics", "source": "PI specification"} if declared else {}}))
    # The binder allows either activity method in either slot. Exercise the actual pin, not a typical slot name.
    paths["activity_a"], paths["activity_b"] = paths["activity_b"], paths["activity_a"]
    if catapro_endpoint != "kcat":
        document = json.loads(paths["activity_b"].read_bytes())
        document["units"] = {catapro_endpoint: "mM"}
        for row in document["rows"]:
            row["log2_ratio_to_wt"] = {catapro_endpoint: row["log2_ratio_to_wt"]["kcat"]}
        paths["activity_b"].write_text(json.dumps(document))
    state, rid = _admit_study(work, run_key="input-support", goal="Compare the supplied observations with predictions.",
        input_files=[{"role": role, "path": str(path)} for role, path in paths.items()],
        extra_spec={"capability_collections": ["enzyme_activity"],
                    "capability_options": frozen_options(f"enzyme-epistasis-review@{version}")})
    with native_state(state), closing(store.open_store(state / "gx.db")) as db:
        files = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()[0])["files"]
        refs = {entry["role"]: entry["artifact_ref"] for entry in files}
        assets = ArtifactService(db)
        source = refs[withdrawn]
        data = assets.read_bytes(source)
        sid = v62_sources.persist_index(db, rid, source, assets.describe(source)["sha256"], "source.json",
                                        "json", len(data), {}, v62_sources.document_index(data, "json"))
        node = _run_review_node(db, rid, state, capability=f"enzyme-epistasis-review@{version}",
                                inputs=[refs[k] for k in paths], branch_name="study", node_name="review")
        assert node["status"] == "SUCCEEDED", node
        ref = node["result_ref"]
        sealed = assets.read_bytes(ref)
        v6_goal.ensure_task(db, rid)
        call = lead(db, rid, state)
        metrics = call("gx_read_artifact", {"ref": ref, "endpoint_offset": 0})["endpoint_rows"]
        call("gx_decide_revision", {"decision": {"rationale": "Review complete.", "evidence_refs": [ref],
            "metric_refs": [f"{ref}#{m['key']}" for m in metrics], "ops": [
                {"op": "close_run", "reason": "Report the observations and the model comparison.", "claim_refs": [],
                 "unresolved": []}]}})
        v6_jobs.advance(db, rid)
        assert db.execute("SELECT status FROM v6_goals WHERE run_id=?", (rid,)).fetchone()[0] == "CLOSED"
        def export():
            paths = research_report.export(db, rid, work / "exports", {"command": "gx-p0 research"})
            return json.loads(Path(paths["result"]).read_bytes()), Path(paths["report"]).read_text()
        before_result, before_md = export()
        checkpoint = v62_sources.head_seq(db)
        before = project(db, rid, ref, checkpoint)
        with store.transaction(db):
            store.transition(db, machine="source", subject_id=sid, to_state="RETRACTED", actor="audit")
        current = project(db, rid, ref, v62_sources.head_seq(db))
        assert project(db, rid, ref, checkpoint) == before
        after_result, after_md = export()
        assert assets.read_bytes(ref) == sealed
        return before_result, before_md, current, after_result, after_md, manifest.read_manifest(db, node["job_id"])


class EpistasisBoundDependencies(unittest.TestCase):
    def test_scoped_target_withdrawal_preserves_unconditional_claims(self):
        for empty in (False, True):
            with self.subTest(empty=empty), tempfile.TemporaryDirectory() as directory:
                before, _, packet, _, _, receipt = exercise(Path(directory), 6, "assay", empty=empty)
                old, = before["enzyme_formal_summary"]["epistasis_reviews"]
                new = packet["review"]
                self.assertEqual((old["n_epistasis_quads"], old["n_target_observed_variants"]), (1, 0 if empty else 3))
                self.assertEqual(new["n_epistasis_quads"], 1)
                self.assertEqual(new["quads"][0]["model_predictions"], old["quads"][0]["model_predictions"])
                self.assertEqual(new["claim_support"]["target_endpoint"]["reason_code"], "SOURCE_RETRACTED")
                self.assertEqual(new["n_target_observed_variants"], 0 if empty else None)
                self.assertEqual(new["claim_support"]["paired_count"]["reason_code"],
                                 "PROVEN_EMPTY_POPULATION" if empty else "SOURCE_RETRACTED")
                self.assertEqual(new["claim_support"]["observations"]["status"], "ELIGIBLE")
                self.assertEqual({i["role"] for i in receipt["admission"]["inputs"]},
                                 {"panel", "activity_a", "activity_b", "temperature_model", "coupled_stability",
                                  "measurements", "assay"})

    def test_matching_stage_requires_matching_target_conditions(self):
        for declared, expected in ((True, 0), (False, None)):
            with self.subTest(declared=declared), tempfile.TemporaryDirectory() as directory:
                old, _, _, _, _, _ = exercise(Path(directory), 6, "assay", temperature=40, declared=declared)
                review, = old["enzyme_formal_summary"]["epistasis_reviews"]
                self.assertEqual(review["n_observed_variants"], 3)
                self.assertEqual(review["n_target_observed_variants"], expected)
                self.assertEqual(review["target_endpoint_status"], "UNASSESSED")

    def test_withdraw_one_activity_source_v4(self):
        with tempfile.TemporaryDirectory() as directory:
            old, _, packet, result, md, pin = exercise(Path(directory), 4, "activity_b")
        before, = old["enzyme_formal_summary"]["epistasis_reviews"]
        before_quad, = before["quads"]
        after, = result["enzyme_formal_summary"]["epistasis_reviews"]
        quad, = after["quads"]
        old_models = {m["method"]: m for m in before_quad["model_predictions"]}
        self.assertEqual(old_models.pop("catapro")["operands"]["ab"], 1.4)
        self.assertEqual({m["method"]: m for m in quad["model_predictions"]}, old_models)
        self.assertEqual(quad["experimental_measurements"], before_quad["experimental_measurements"])
        self.assertEqual(quad["experimental_measurements"][0]["operands"]["ab"], 4.5)
        self.assertEqual(after["target_endpoint_status"], "ASSESSED")
        self.assertEqual(quad["summary"]["adjudication"], before_quad["summary"]["adjudication"])
        self.assertEqual(quad["summary"]["model_ranking_status"], "UNASSESSED")
        self.assertEqual(quad["summary"]["model_ranking_reason_code"], "SOURCE_RETRACTED")
        self.assertIsNone(quad["summary"]["activity_kcat_beats_best_single_votes"])
        self.assertIsNone(quad["summary"]["any_activity_kcat_negative_epistasis"])
        self.assertNotIn("catapro · kcat", md)
        self.assertIn("SOURCE_RETRACTED", md)
        self.assertIn("ab=4.5", md)
        self.assertEqual(after, packet["review"])
        self.assertEqual(quad, packet["brief"][0]["quads"][0])
        self.assertNotIn("observation", packet["settled"][0])
        bound = pin["completion"]["outputs"][0]["claim_dependencies"]
        self.assertEqual({i["role"] for i in bound["model_prediction:catapro"]["inputs"]}, {"activity_b", "panel"})
        self.assertEqual({i["role"] for i in bound["model_ranking"]["inputs"]},
                         {"activity_a", "activity_b", "temperature_model", "panel"})

    def test_withdraw_a_model_that_did_not_vote(self):
        with tempfile.TemporaryDirectory() as directory:
            old, _, _, current, _, pin = exercise(Path(directory), 4, "activity_b", catapro_endpoint="Km")
        before = old["enzyme_formal_summary"]["epistasis_reviews"][0]["quads"][0]
        after = current["enzyme_formal_summary"]["epistasis_reviews"][0]["quads"][0]
        self.assertEqual(before["summary"]["activity_kcat_beats_best_single_votes"], "2/2")
        self.assertEqual(after["summary"], before["summary"])
        self.assertTrue(any(p["method"] == "catapro" and p["metric"] == "Km" for p in before["model_predictions"]))
        self.assertEqual([(m["method"], m["reason_code"]) for m in after["withheld_model_predictions"]],
                         [("catapro", "SOURCE_RETRACTED")])
        ranking = pin["completion"]["outputs"][0]["claim_dependencies"]["model_ranking"]
        self.assertNotIn("activity_b", {p["role"] for p in ranking["inputs"]})

    def test_unrelated_output_or_missing_port_does_not_acquire_the_review_contract(self):
        from adapters.scientific.enzyme_claims import MODEL_INPUT_ROLES, bound_epistasis_contract
        roles = {"panel", "measurements", "coupled_stability", *MODEL_INPUT_ROLES}
        def unexpected_read(role):
            self.fail(f"unrelated method opened input {role}")
        out = {"name": "other.json", "nature": "analysis", "kind": "file:other", "source_roles": sorted(roles)}
        self.assertEqual(bound_epistasis_contract([out], roles, unexpected_read), {})
        out.update(kind="file:enzyme_epistasis_review")
        self.assertEqual(bound_epistasis_contract([out], roles - {"measurements"}, unexpected_read), {})

    def test_withdraw_only_observations_v3(self):
        with tempfile.TemporaryDirectory() as directory:
            old, _, packet, result, md, _ = exercise(Path(directory), 3, "measurements")
        before, = old["enzyme_formal_summary"]["epistasis_reviews"]
        after, = result["enzyme_formal_summary"]["epistasis_reviews"]
        self.assertEqual((before["target_endpoint_status"], before["n_target_observed_variants"]), ("ASSESSED", 3))
        self.assertEqual((after["target_endpoint_status"], after["target_endpoint_reason_code"]),
                         ("UNASSESSED", "SOURCE_RETRACTED"))
        self.assertIsNone(after["n_target_observed_variants"])
        self.assertFalse(after["quads"][0]["experimental_measurements"])
        self.assertEqual(after["quads"][0]["model_predictions"], before["quads"][0]["model_predictions"])
        self.assertEqual(packet["brief"][0]["target_endpoint_status"], "UNASSESSED")
        self.assertNotIn("ab=4.5", md)
        self.assertNotIn("| n_target_observed_variants |", md)
        self.assertIn("SOURCE_RETRACTED", md)


if __name__ == "__main__":
    unittest.main()
