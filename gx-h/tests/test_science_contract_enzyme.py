"""Scientific contract slice B through registered query/bind, signed findings and recipient delivery."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from acceptance.v62a.interleavings_fixture import draft
from gx_core.capabilities import registry
from gx_core.errors import SchemaInvalid
from gx_core.p0 import catalog_index, v6_goal, v6_jobs, v6_native, v62_sources
from gx_core.persistence import store
from tests.test_wave2_brain_autonomy import _open_wave25_study


class EnzymeScienceContract(unittest.TestCase):
    def test_settled_review_exposes_predictions_and_the_paired_endpoint_gap_to_lead(self):
        from gx_core.native_release import native_state
        from tests.test_enzyme_pipeline_v3 import _admit_study, _nth1_archived_files, _nth1_context_doc, _run_review_node

        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        inputs = _nth1_archived_files(directory)
        inputs["context"] = directory / "context.json"
        inputs["context"].write_text(json.dumps(_nth1_context_doc()))
        state, run = _admit_study(directory, run_key="contract-endpoint", goal="Assess the paired timepoint rate.",
                                  frozen_method="glycosidase-activity-review@4",
                                  input_files=[{"role": role, "path": str(path)} for role, path in inputs.items()])
        self.enterContext(native_state(state))
        db = self.enterContext(closing(store.open_store(state / "gx.db")))
        recorded = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0])
        refs = {item["role"]: item["artifact_ref"] for item in recorded["files"]}
        roles = ["activity_a", "activity_b", "temperature_model", "stability", "measurements", "context", "assay"]
        node = _run_review_node(db, run, state, capability="glycosidase-activity-review@4",
                                inputs=[refs[role] for role in roles], branch_name="review", node_name="paired")
        self.assertEqual(node["status"], "SUCCEEDED")
        v6_goal.ensure_task(db, run)
        brief = json.loads(db.execute(
            "SELECT snapshot_json FROM research_contexts JOIN v6_decision_tasks USING(context_ref) "
            "WHERE v6_decision_tasks.run_id=? AND scope='run' ORDER BY event_cursor DESC LIMIT 1", (run,)).fetchone()[0])
        review, = brief["enzyme_endpoint_reviews"]
        self.assertEqual(review["artifact_ref"], node["result_ref"])
        self.assertEqual(review["method_version"], "glycosidase-activity-review@4")
        self.assertEqual((review["n_variants"], review["n_target_observed_variants"]), (6, 0))
        self.assertEqual(review["target_endpoint_status"], "UNASSESSED")
        self.assertTrue(review["changed_since_previous"])
        sources = {m["artifact_ref"]: m["used_conditions"] for m in review["model_sources"]}
        self.assertEqual(sources, {refs["activity_a"]: {}, refs["activity_b"]: {},
                                   refs["temperature_model"]: {"temperature_c": 60}})

    def test_revised_criterion_keeps_proposal_and_observation_roles(self):
        from gx_core import budgets
        from gx_core.artifacts import ArtifactService, document_origin
        from gx_core.p0 import intent, science_refresh
        from gx_core.persistence import records
        from workflows.science_grid import nodes

        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        db = self.enterContext(closing(store.open_store(folder / "gx.db")))
        run = records.create_run(db, actor="test", project_ref="test", objective="Review measured samples.",
              workflow_id="science_grid", workflow_version="3", inputs={"inputs": {"p0": True}},
              budget_ref=budgets.create_root(db, run_id=None, actor="test"))
        for state in ("AUDITING", "PLANNING", "ACTIVE"):
            store.transition(db, machine="run", subject_id=run, to_state=state, actor="test")
        assets = ArtifactService(db)
        intent.bind_main(db, run, "test-main")
        def criterion(version, value):
            mid = f"criterion:{version}"
            intent.stage_input(db, run, mid, {"kind": "change", "items": [
                {"item_id": "evaluation", "item_type": "evaluation_spec", "expected_version": version,
                 "value": {"threshold": value}}]})
            intent.accept_input(db, run, "test-main", "turn:" + mid, mid)
        criterion(0, -0.25)
        grid = {"synthetic": True, "method_id": "fixture-grid", "method_version": "1",
                "candidates": [{"candidate_id": "case", "x": 1.0}]}
        context = SimpleNamespace(conn=db, run_id=run, actor="GX", round=0, state={}, inputs={
            "p0": True, "objective": "Review one sample.", "max_rounds": 1,
            "proposal": {"paths": [{"id": "case", "prediction": "A sample crosses the threshold.", "grid": grid}],
                         "threshold": -0.25}})
        proposal_ref = nodes.proposal(context).outputs["proposal_ref"]
        original = assets.read_json(proposal_ref)
        observation = assets.publish_bytes(namespace=run, kind="observations", rel_path="observation.json",
            data='[{"score":0.3}]', run_id=run, evidence_origin=document_origin([], activity_id="instrument-test"))
        old_evidence = nodes.publish(context, "research_evidence", {"proposal_ref": proposal_ref,
                                     "routes": [{"observations_ref": observation.artifact_ref}]})
        criterion(1, 0.2)
        revision = science_refresh._new_review_inputs(db, run,
                    {"proposal_ref": proposal_ref, "evidence_refs": [old_evidence]}, original)
        query = v62_sources.EvidenceQuery.current(db, run, "LEAD")
        revised_ref, = revision["evidence_refs"]
        for ref in (proposal_ref, old_evidence, revision["proposal_ref"], revised_ref):
            self.assertEqual(query.source(ref).status, "ELIGIBLE", ref)
        fact = query.source(revised_ref).provenance_basis["lineage"][0]
        self.assertEqual(fact["parents"], [observation.artifact_ref])
        self.assertEqual(fact["method_refs"], [revision["proposal_ref"]])
        self.assertEqual(query.assess(revision["proposal_ref"], "REPORT_FORMAL_METRIC").reason_code,
                         "DOCUMENT_NOT_MEASUREMENT")
        self.assertNotEqual(original["evaluator"], assets.read_json(revision["proposal_ref"])["evaluator"])
        self.assertEqual(assets.read_json(proposal_ref), original)
        undocumented = nodes.publish(context, "research_evidence", {"description": "Old unbound attachment."})
        self.assertEqual(v62_sources.EvidenceQuery.current(db, run, "LEAD").source(undocumented).status, "UNKNOWN")

    def test_query_uses_released_binding_validator_even_when_only_browsing(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        conn = self.enterContext(closing(store.open_store(folder / "gx.db")))
        panel = {"schema":"gx.glycosidase_stability_panel/1", "parent_id":"P26208"}
        assay = {"schema":"gx.glycosidase_activity_assay/1", "parent_id":"P26208", "substrate_id":"CHEBI:18411",
                 "temperature_c":50, "duration_minutes":30, "ph":5.5}
        files = []
        for name, data in (("panel",panel), ("assay",assay), ("other",dict(assay,substrate_id="CHEBI:16551"))):
            path = folder / (name + ".json")
            path.write_text(json.dumps(data))
            files.append({"role":name, "path":str(path)})
        cap = "catapro-activity@1"
        run = v6_goal.start(conn, {"project":"enzyme", "mode":"goal", "objective":"Review kinetic proxy coverage.",
                            "research_effort":"medium", "capabilities":[cap],
                            "plugins":["org.gx.glycosidase-activity@1.0.0"], "input_files":files},
                            run_key="registered-pairs", current=None)["run_id"]
        data = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0])
        refs = {f["role"]: f["artifact_ref"] for f in data["files"]}
        def query(capability, keys):
            materials = [{"role":role,"artifact_ref":refs[key]} for role,key in keys]
            brief = {"run_id":run, "scope":"run","materials":materials}
            return catalog_index.query(conn, run, brief, {"kind":"method", "reference":capability}, data["inputs"])
        method = registry.candidate(conn, cap)
        for role, status in (("assay","supported"), ("other","unsupported")):
            keys = [("panel","panel"), ("assay",role)]
            answer = query(cap, keys)
            self.assertTrue(answer["execution_granted"])
            self.assertEqual(answer["input_coverage"]["domain"]["status"], status)
            args = [refs[r] for _,r in keys]
            if status == "supported":
                bound, _ = v6_jobs.bind_inputs(conn, run, cap, method, args, {}, writable=False)
                self.assertEqual(bound, dict(zip(("panel","assay"),args)))
            else:
                with self.assertRaisesRegex(SchemaInvalid, "No registered"):
                    v6_jobs.bind_inputs(conn, run, cap, method, args, {}, writable=False)
        self.assertEqual(query(cap,[("panel","panel")])["input_coverage"]["domain"]["status"], "unknown")
        survey = query("catpred-activity@1", [("panel","panel"), ("assay","assay")])
        self.assertFalse(survey["execution_granted"])
        self.assertEqual(survey["input_coverage"]["domain"]["status"],"supported")
        listing = catalog_index.query(conn, run, {"run_id": run, "scope": "run", "materials": []},
                    {"kind": "method", "query": cap, "required_outputs": ["n_scored", "paired_postheat_activity"]},
                    data["inputs"])
        method = next(item for item in listing["items"] if item["reference"] == cap)
        self.assertEqual(method["matching_output_evidence"]["n_scored"],
                         [{"output": "report.json", "nature": "model_prediction", "source_roles": ["panel", "assay"]}])
        self.assertEqual(method["required_outputs_missing"], ["paired_postheat_activity"])

    def test_signed_report_background_and_changes_to_required_data(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        files = []
        for name in ("reading-a","reading-b","background"):
            path = folder / (name + ".txt")
            path.write_text(f"Record for {name}.")
            files.append({"role":"source","path":str(path)})
        study = _open_wave25_study(self, input_files=files)
        conn, run = study.conn, study.run_id
        actual = study.call(study.lead, "gx_query_catalog",
            {"kind":"method","reference":"trehalase-parent-prepare@2"}, "exact-version")
        query = v62_sources.EvidenceQuery.current(conn, run, "LEAD")
        fact = query.source(actual["source_ref"]).provenance_basis["lineage"][0]
        self.assertEqual((fact["reference"],fact["release_sha256"],fact["source_role"]),
                         (actual["reference"],actual["spec"]["portable_sha256"],"method_specification"))
        self.assertEqual(fact["card_sha256"],fact["blob_sha"])
        self.assertEqual(query.assess(actual["source_ref"],"REPORT_FORMAL_METRIC").reason_code,"DOCUMENT_NOT_MEASUREMENT")
        guide = study.call(study.lead, "gx_query_catalog", {"kind": "skill",
                    "reference": "enzyme-discovery-design-playbook@1.0.0"}, "knowledge-spec")
        query = v62_sources.EvidenceQuery.current(conn, run, "LEAD")
        guide_source = query.source(guide["source_ref"]).provenance_basis["lineage"][0]
        self.assertEqual((guide_source["source_role"], guide_source["release_sha256"]),
                         ("knowledge_specification", guide["spec"]["digest"]))
        self.assertEqual(query.assess(guide["source_ref"], "REPORT_FORMAL_METRIC").reason_code, "DOCUMENT_NOT_MEASUREMENT")
        first, second, background = study.materials
        module = study.call(study.lead, "gx_open_module", {"question":"Compare the two independent observations.",
            "expected_output":"Findings for each observation.", "input_refs":study.materials,
            "seat_category":"compute_design"}, "review")
        worker = study.next_actor(module["scope"])
        for ref in study.materials:
            study.call(worker, "gx_read_source", {"source_ref":ref, "segment_id":"p1"}, "read-" + ref)
        study.call(study.lead, v6_native.DECIDE, {"decision":draft(watches=[{"event":"goal_changed","subject_ref":"run"}])}, "wait")
        report = study.report(worker, first, findings=[
            {"text":"The first observation is documented.", "source_refs":[first]},
            {"text":"The second observation is documented.", "source_refs":[second]}], artifact_refs=study.materials)
        study.next_actor("run")
        ref = report["report_ref"]
        status = lambda: v62_sources.EvidenceQuery.current(conn, run, "LEAD")
        self.assertEqual(status().source(ref).provenance_basis["lineage"][0]["background_refs"],[background])
        def withdraw(item):
            with store.transaction(conn):
                cur = conn.execute("UPDATE sources SET retraction_status='RETRACTED' WHERE namespace=? AND blob_artifact_ref=?",
                                   (run,item))
                self.assertEqual(cur.rowcount,1)
        withdraw(background)
        self.assertEqual(status().source(ref).status,"ELIGIBLE")
        withdraw(first)
        self.assertEqual(status().assess(ref,"ENDORSE_QUALITATIVE",finding_refs=[first]).reason_code,"SOURCE_RETRACTED")
        self.assertEqual(status().assess(ref,"ENDORSE_QUALITATIVE",finding_refs=[second]).status,"ELIGIBLE")


if __name__ == "__main__":
    unittest.main()
