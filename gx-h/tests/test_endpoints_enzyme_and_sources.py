"""Science endpoint provenance, structured enzyme attribution and prospective holdout on CPU."""
from contextlib import closing
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.p0 import research_report, v6_decisions, v6_goal, v6_jobs, v62_sources
from gx_core.persistence import store
from tests import test_review_claim_dependencies as activity, test_v62_outputs as series
from tests.test_enzyme_pipeline_v3 import _admit_study, _run_review_node, lead, native_state
from tests.test_v62_modules_publication import Scenario, draft
from tests.test_v6_decisions import bind_native_fixture, branch, draft as revision
from tests import test_v6_named_ports as named_ports
from acceptance.v622.test_close import close_decision


def withdraw(db, run, ref, fmt):
    assets = ArtifactService(db)
    raw = assets.read_bytes(ref)
    with store.transaction(db):
        sid = v62_sources.persist_index(db, run, ref, assets.describe(ref)["sha256"], "record", fmt,
                                        len(raw), {}, v62_sources.document_index(raw, fmt))
        store.transition(db, machine="source", subject_id=sid, to_state="RETRACTED", actor="archive")


def export(db, run, folder):
    paths = research_report.export(db, run, folder / "reports", {})
    return json.loads(Path(paths["result"]).read_bytes()), Path(paths["report"]).read_text()


class EndpointSources(unittest.TestCase):
    def assert_withdrawal(self, db, run, directory, state, output, raw, fmt, key, expected):
        v6_goal.ensure_task(db, run)
        call = lead(db, run, state)
        response = call("gx_read_artifact", {"ref": output, "endpoint_offset": 0})
        endpoint, = [x for x in response["endpoint_rows"] if x["id"] == key]
        decision = close_decision([output])
        decision["metric_refs"] = [f"{output}#{endpoint['key']}"]
        call("gx_decide_revision", {"decision": decision})
        v6_jobs.advance(db, run)
        before, before_md = export(db, run, directory)
        row, = [x for x in before["formal_readings"] if x["metric_id"] == key]
        self.assertEqual(row["value"], expected)
        with self.subTest(metric=key, property="source classification"):
            self.assertEqual(row["source_type"], "derived_analysis")
        self.assertIn(key, before_md)
        withdraw(db, run, raw, fmt)
        after, after_md = export(db, run, directory)
        self.assertEqual(after["goal_status"], "CLOSED")
        self.assertNotIn(key, {x["metric_id"] for x in after["formal_readings"]})
        hidden, = after["final_decision"]["withheld_readings"]
        self.assertEqual((hidden["metric_id"], hidden["reason_code"]), (key, "SOURCE_RETRACTED"))
        self.assertIn("SOURCE_RETRACTED", after_md)
        return row

    def test_single_input_derived_analysis_does_not_become_an_experiment(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(native_state(directory))
        db = self.enterContext(closing(store.open_store(directory / "gx.db")))
        package = shutil.copytree(series.FIXTURE, directory / "double")
        method = package / "series.json"
        data = json.loads(method.read_bytes())
        decl = data["manifest"]["outputs"][0]
        decl["metric_specs"] = {"measured_difference": {"reader": "json/1", "op": "decimal/1", "unit": "1",
                                                        "pointer": "/value", "places": 0}}
        data["manifest"]["outputs"] = [decl]
        method.write_text(json.dumps(data))
        (package / "measure.py").write_text(
            "import json, sys\nfrom pathlib import Path\nraw, target = map(Path, sys.argv[1:])\n"
            "(target/'mean.json').write_text(json.dumps({'value': json.loads(raw.read_bytes())['value']*2}))\n")
        self.enterContext(patch.object(series, "FIXTURE", package))
        (directory / "release").mkdir()
        (directory / "release/contracts").symlink_to(Path(series.__file__).resolve().parents[1] / "contracts")
        run, source = series.start_series_goal(self, db, directory, readings={"value": 7})
        self.run = run
        node = dict(op="add_node", node="local:double", branch="local:b", capability=series.METHOD,
                    inputs=[source], parameters={}, depends_on=[], question="Double the source value.")
        decision = v6_decisions.adopt(db, **bind_native_fixture(db, run, directory),
                                      decision=revision({**branch("b"), "budget_limits": {"cpu_seconds": 60, "job_submissions": 1}}, node))
        nid = decision["aliases"]["local:double"]
        job = named_ports.NamedOutputs.settle(self, [nid], db)[nid]
        self.assertEqual(job["status"], "SUCCEEDED")
        row = self.assert_withdrawal(db, run, directory, directory, job["result_ref"], source, "json",
                                     "measured_difference", 14)
        self.assertEqual(row["source_type"], "derived_analysis")

    def test_deposited_6eqe_single_structure_withdrawal(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cif = Path(__file__).resolve().parents[2] / "examples/ispetase-immobilization/materials/6EQE.cif"
        state, run = _admit_study(directory, run_key="record", goal="Audit the deposited structure.",
                                  input_files=[{"role": "structure", "path": str(cif)}],
                                  extra_spec={"capabilities": ["deposited-polymer-record-qc@1"]})
        self.enterContext(native_state(state))
        db = self.enterContext(closing(store.open_store(state / "gx.db")))
        source = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0])["files"][0]["artifact_ref"]
        node = _run_review_node(db, run, state, capability="deposited-polymer-record-qc@1",
                                inputs=[source], branch_name="audit", node_name="polymer")
        self.assertEqual(node["status"], "SUCCEEDED")
        self.assert_withdrawal(db, run, directory, state, node["result_ref"], source, "text", "alt_positions", 25)


class LiteratureEvidence(unittest.TestCase):
    def evidence_case(self, direction, verdict, positive, *, abstract):
        paragraph = "An extract of the preparation had a reported turnover of 3 per second."
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        paper = directory / "paper.md"
        paper.write_text(("# Abstract\n\n" if abstract else "") + paragraph)
        study = self.enterContext(Scenario(directory / "run", spec_updates={
            "research_effort": "deep", "research_modules": ["scholarly_investigation@1"],
            "plugins": ["org.gx.scholarly-sources@1.0.0"], "capabilities": [],
            "evidence_policy": "gx.evidence/6.2.4", "input_files": [{"path": str(paper), "role": "literature"}]}))
        ref, = study.materials
        segment = {"source_ref": ref, "segment_id": "p2" if abstract else "p1"}
        read = study.call(study.lead, "gx_read_source", segment, "read")
        self.assertEqual(read["text"], paragraph)
        r = study.call(study.lead, "gx_extract_evidence", dict(
            segment, receipt_id=read["receipt_id"], claim_grain="NUMERIC_VALUE", data="3 per second",
            claim=paragraph, quote=paragraph, direction=direction, applicability="single_enzyme_initial_rate_kinetics",
            confidence_basis="The abstract states the reported turnover."), "extract")
        self.assertTrue(r.get("accepted"), r)
        extraction = r["evidence_ref"]
        if abstract:
            self.assertEqual(ArtifactService(study.conn).read_json(extraction)["source_coverage"], "ABSTRACT_ONLY")
        study.call(study.lead, "gx_decide_revision", {"decision": draft(evidence=[extraction])}, "publish")
        v6_goal.record_observation(study.conn, study.run_id, ref, source="review")
        reviewer = study.next_actor("run")
        reread = study.call(reviewer, "gx_read_source", segment, "reread")
        review = study.call(reviewer, "gx_review_evidence", {
            "evidence_ref": extraction, "receipt_id": reread["receipt_id"],
            "quote_sha256_seen": read["text_sha256"], "verdict": verdict, "note": "Review of the assayed preparation."},
            "review")["review_ref"]
        study.call(reviewer, "gx_decide_revision", {"decision": close_decision([ref, review])}, "close")
        study.advance()
        doc, md = export(study.conn, study.run_id, directory)
        summary = doc["enzyme_formal_summary"]
        rows = summary["literature_attributions"]
        self.assertEqual({r["evidence_ref"] for r in rows}, {extraction, review})
        self.assertEqual({r["supports_single_enzyme_kinetics"] for r in rows}, {positive})
        self.assertEqual({r["extraction_ref"] for r in rows}, {extraction})
        self.assertEqual({r["disputed"] for r in rows}, {verdict == "OVERSTATED"})
        self.assertIn(direction, md)
        self.assertIn(verdict, md)

    def test_abstract_author_reported_numeric_observation(self):
        self.evidence_case("supports", "SUPPORTED", True, abstract=True)

    def test_opposition_and_review_dispute_preserve_direction(self):
        for direction, verdict, positive in [("supports", "SUPPORTED", True), ("opposes", "SUPPORTED", False),
                                             ("supports", "OVERSTATED", False)]:
            with self.subTest(direction=direction, verdict=verdict):
                self.evidence_case(direction, verdict, positive, abstract=False)


class HoldoutAfterWithdrawal(unittest.TestCase):
    def test_remaining_overlap_independent_clearance_and_empty_denominator(self):
        cases = [(False, 60, "OVERLAP_CONTAMINATED", 0, 2),
                 (True, 60, "VERIFIED_HOLDOUT", 1, 2), (False, 20, "NO_PAIRED_OBSERVATIONS", 0, 0)]
        for cleared, temperature, status, n, total in cases:
            with self.subTest(cleared=cleared, temperature=temperature):
                case = activity.ReviewClaimDependencies()
                self.addCleanup(case.doCleanups)
                ctx = activity._nth1_context_doc()
                ctx["prospective_holdout"] = {"variant_evidence": {
                    "K461E": {"holdout_verified": True, "evidence_source": "blind-log", "model_overlap_cleared": cleared},
                    "F388M": {"holdout_verified": True, "evidence_source": "blind-log"}}}
                orig = activity._nth1_archived_files

                def model_files(directory):
                    files = orig(directory)
                    for role, audit in [("activity_a", "verified_disjoint"), ("activity_b", "confirmed_overlap")]:
                        data = json.loads(files[role].read_bytes())
                        data.setdefault("metadata", {})["training_overlap_evidence"] = {
                            "status": audit, "evidence_sources": ["split-" + role]}
                        path = directory / (role + ".json")
                        path.write_text(json.dumps(data))
                        files[role] = path
                    return files

                with patch.object(activity, "_nth1_context_doc", return_value=ctx), patch.object(
                        activity, "_nth1_archived_files", side_effect=model_files):
                    case.study(measured_temperature=temperature)
                before, _ = case.close()
                withdraw(case.db, case.run, case.refs["activity_a"], "json")
                current, md = case.export()
                rev, = current["enzyme_formal_summary"]["reviews"]
                original, = before["enzyme_formal_summary"]["reviews"]
                result = rev["prospective_holdout_evaluation"]
                self.assertEqual(result, original["prospective_holdout_evaluation"])
                self.assertEqual((result["status"], result["n_verifiable_holdout_variants"],
                                  result["n_paired_denominator"]), (status, n, total))
                self.assertEqual(rev["training_overlap_by_method"]["catpred-activity@2"]["status"], "confirmed_overlap")
                if total:
                    self.assertEqual(result["excluded_reasons"]["F388M"], "training_overlap_not_cleared")
                self.assertIn(status, md.read_text())


class StructuredStage(unittest.TestCase):
    def test_initial_rate_assignment_requires_a_structured_observation(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        files = activity._nth1_archived_files(directory)
        ctx = activity._nth1_context_doc()
        note = "Reported end point; not an initial rate."
        source = {"substrate_id": "CHEBI:16551", "temperature_c": 60, "ph": 7.0, "duration_minutes": 30, "duration_meaning": note}
        target = {"measurement_stage": "initial_rate_kinetics", "endpoint": "kcat", "unit": "s^-1",
                  "conditions": source, "provenance": {"source": "goal"}}
        ctx["target_endpoint"] = target
        context = directory / "context.json"
        context.write_text(json.dumps(ctx))
        files["review_context"] = context
        measurement = json.loads(files["measurements"].read_bytes())
        measurement["cohorts"] = []
        inputs = []
        for stage in (None, "initial_rate_kinetics"):
            cohort = {"endpoint": "kcat", "unit": "s^-1", "conditions": source, "source": "instrument:test-input",
                      "selection": "observed", "variants": {"F388M": 2.4}, "wt": 1.4}
            if stage:
                cohort["measurement_stage"] = stage
            path = directory / f"observations-{stage}.json"
            path.write_text(json.dumps(dict(measurement, stage_cohorts=[cohort])))
            role = "observed_" + (stage or "unspecified")
            inputs.append(role)
            files[role] = path
        routed = json.loads((Path(series.__file__).resolve().parents[1]/"config/version_routing.json").read_bytes())
        capability = next(t["glycosidase-activity-review"]["verified_default_version"] for t in routed.values()
                          if isinstance(t, dict) and "glycosidase-activity-review" in t)
        state, run = _admit_study(directory, run_key="stage", goal="Review the archived enzyme observations.",
                                  input_files=[{"role": k, "path": str(v)} for k, v in files.items()],
                                  extra_spec={"capability_collections": ["enzyme_activity"]})
        self.enterContext(native_state(state))
        db = self.enterContext(closing(store.open_store(state / "gx.db")))
        raw = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0])
        refs = {f["role"]: f["artifact_ref"] for f in raw["files"]}
        results = []
        for i, role in enumerate(inputs):
            slots = [refs[role if k == "measurements" else k] for k in activity.ReviewClaimDependencies.order]
            job = _run_review_node(db, run, state, capability=capability, inputs=slots,
                                   branch_name=f"stage{i}", node_name=f"assay{i}")
            self.assertEqual(job["status"], "SUCCEEDED")
            results.append(job["result_ref"])
        v6_goal.ensure_task(db, run)
        call = lead(db, run, state)
        decision = close_decision(results)
        decision["metric_refs"] = []
        for ref in results:
            page = call("gx_read_artifact", {"ref": ref, "endpoint_offset": 0})
            decision["metric_refs"].append(f"{ref}#{page['endpoint_rows'][0]['key']}")
        call("gx_decide_revision", {"decision": decision})
        v6_jobs.advance(db, run)
        doc, md = export(db, run, directory)
        self.assertEqual(doc["goal_status"], "CLOSED")
        projections = {r["artifact_ref"]: r for r in doc["enzyme_formal_summary"]["reviews"]}
        for ref, expected, count in zip(results, ("UNASSESSED", "ASSESSED"), (0, 1)):
            with self.subTest(expected=expected):
                raw_doc = ArtifactService(db).read_json(ref)
                cohort, = raw_doc["stage_cohorts"]
                self.assertEqual(cohort["conditions"]["duration_meaning"], note)
                self.assertEqual(cohort["variants"]["F388M"], 2.4)
                actual = projections[ref]
                self.assertEqual((actual["target_endpoint_status"], actual["n_target_observed_variants"]),
                                 (expected, count))
                self.assertIn(expected, md)


if __name__ == "__main__":
    unittest.main()
