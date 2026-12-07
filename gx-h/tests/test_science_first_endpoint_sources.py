"""Endpoint support follows the sealed source relation through real CPU jobs and exports."""
import json
from contextlib import closing
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from acceptance.v622.test_close import close_decision
from gx_core.p0 import research_report, v6_decisions, v6_goal, v6_jobs, v62_sources
from gx_core.persistence import store
from tests import test_v62_outputs as series, test_v6_named_ports as ports
from tests.test_v6_decisions import branch, bind_native_fixture, draft as revision
from tests.test_enzyme_pipeline_v3 import lead, native_state
from tests import test_conjunctive_claim_support as comparison, test_endpoint_lineage_branches as branches
from tests.test_endpoints_enzyme_and_sources import withdraw
from tests import test_v62_modules_publication as publication
from tests.test_v62_modules_publication import Scenario, draft


class OutputDependencies(unittest.TestCase):
    def test_single_source_withdrawal_survives_claim_display_name_collision(self):
        for claim_name in ("source_reference", "double"):
            with self.subTest(claim_name=claim_name), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                package = shutil.copytree(series.FIXTURE, folder / "calculation")
                spec = json.loads((package / "series.json").read_bytes())
                output = spec["manifest"]["outputs"][0]
                output["metric_specs"] = {key: {"reader": "json/1", "op": "decimal/1", "pointer": "/" + key,
                                          "places": 0, "unit": "1"} for key in ("raw", "double")}
                spec["manifest"]["outputs"] = [output]
                (package / "series.json").write_text(json.dumps(spec))
                registration = json.loads((package / "gx_plugin.json").read_bytes())
                registration["extensions"].append({"id": "dependencies", "contract": "goal_method", "version": "1.0"})
                (package / "gx_plugin.json").write_text(json.dumps(registration))
                contract = {"version": "readout/1", "claim_dependencies": {"mean.json": {
                    claim_name: {"required_roles": ["readings"], "metrics": ["raw"]}}}}
                (package / "plugin.py").write_text("def contract(capability):\n    return " + repr(contract)
                    + '\ndef register(ctx):\n    ctx.capabilities.add_manifest("series.json")\n'
                    '    ctx.goal_methods.register("instrument-series@1", science_contract=contract)\n')
                (package / "measure.py").write_text("import json, sys\nfrom pathlib import Path\n"
                    "src, out = map(Path, sys.argv[1:])\nv = json.loads(src.read_bytes())['value']\n"
                    "(out/'mean.json').write_text(json.dumps({'raw':v,'double':2*v}))\n")
                case = unittest.TestCase()
                try:
                    case.enterContext(native_state(folder))
                    db = case.enterContext(closing(store.open_store(folder / "gx.db")))
                    case.enterContext(patch.object(series, "FIXTURE", package))
                    (folder / "release").mkdir()
                    (folder / "release/contracts").symlink_to(Path(series.__file__).resolve().parents[1] / "contracts")
                    run, source = series.start_series_goal(case, db, folder, readings={"value": 7})
                    case.run = run
                    node = dict(op="add_node", node="local:m", branch="local:b", capability=series.METHOD,
                                inputs=[source], parameters={}, depends_on=[], question="Report the doubled reading.")
                    aliases = v6_decisions.adopt(db, **bind_native_fixture(db, run, folder), decision=revision(
                        {**branch("b"), "budget_limits": {"cpu_seconds": 60, "job_submissions": 1}}, node))["aliases"]
                    settled = ports.NamedOutputs.settle(case, [aliases["local:m"]], db)[aliases["local:m"]]
                    self.assertEqual(settled["status"], "SUCCEEDED")
                    report = settled["result_ref"]
                    v6_goal.ensure_task(db, run)
                    call = lead(db, run, folder)
                    rows = call("gx_read_artifact", {"ref": report, "endpoint_offset": 0})["endpoint_rows"]
                    close = close_decision([report])
                    close["metric_refs"] = [f"{report}#{r['key']}" for r in rows]
                    call("gx_decide_revision", {"decision": close})
                    v6_jobs.advance(db, run)
                    def read_report():
                        result = research_report.export(db, run, folder, {})
                        return json.loads(Path(result["result"]).read_bytes())
                    initial = read_report()
                    self.assertEqual({r["metric_id"]: r["value"] for r in initial["formal_readings"]},
                                     {"raw": 7, "double": 14})
                    withdraw(db, run, source, "json")
                    current = read_report()
                    self.assertEqual(current["formal_readings"], [])
                    job_output, = [o for j in current["jobs"] for o in j["outputs"] if o["artifact_ref"] == report]
                    self.assertFalse(job_output["metrics"])
                    self.assertEqual({r["metric_id"] for r in job_output["withheld_metrics"]}, {"raw", "double"})
                finally:
                    case.doCleanups()
    def test_claim_name_is_not_a_metric_id_and_two_declared_inputs_both_count(self):
        factory = comparison.comparison_package
        for name in ("assay", "difference"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as td:
                def fixture(directory):
                    pkg = factory(directory)
                    claims = {name: {"required_roles": ["readings"], "metrics": ["sample"]},
                              "reference": {"required_roles": ["reference"], "metrics": ["reference"]}}
                    contract = {"version": "comparison/1", "claim_dependencies": {"mean.json": claims}}
                    plugin = pkg / "plugin.py"
                    body = plugin.read_text()
                    plugin.write_text("def contract(capability):\n    return " + repr(contract) + "\n" + body[body.index("def register"):])
                    return pkg
                with patch.object(comparison, "comparison_package", side_effect=fixture):
                    probe = unittest.TestCase()
                    try:
                        before, _, _, after, md, _, _, _ = comparison.exercise(probe, Path(td))
                    finally:
                        probe.doCleanups()
                values = lambda d: {r["metric_id"]: r["value"] for r in d["formal_readings"]}
                self.assertEqual(values(before), {"difference": -3, "absolute_difference": 3, "sample": 4, "reference": 7})
                self.assertEqual(values(after), {"sample": 4})
                self.assertEqual({row["metric_id"] for row in after["final_decision"]["withheld_readings"]},
                                 {"difference", "absolute_difference", "reference"})
                self.assertIn("SOURCE_RETRACTED", md.read_text())

    def test_shared_files_use_sealed_operand_sets_not_active_source_counts(self):
        factory = branches.package_at
        for explicit in (False, True):
            with self.subTest(explicit=explicit), tempfile.TemporaryDirectory() as td:
                def fixture(directory, *args):
                    pkg = factory(directory, *args)
                    plugin = pkg / "plugin.py"
                    text = plugin.read_text()
                    claims = {"common basis": {"required_roles": ["readings", "reference", "sibling"],
                                               "metrics": ["left", "right"]}}
                    if explicit:
                        claims["common basis"]["input_endpoints"] = {"readings": ["left", "right"]}
                    contract = {"version": "paired-series/1", "claim_dependencies": {"mean.json": claims}}
                    plugin.write_text('def contract(capability):\n    return ' + repr(contract) + '\n' + text[text.index('def validate'):])
                    return pkg
                with patch.object(branches, "package_at", side_effect=fixture):
                    before, after, md, _ = branches.exercise(self, Path(td), depth=2, withdrawn="ref_b", cite_all=False)
                self.assertEqual({r["metric_id"]: r["value"] for r in before["formal_readings"]}, {"left": -5, "right": 1})
                self.assertEqual(after["formal_readings"], [])
                self.assertEqual({r["reason_code"] for r in after["final_decision"]["withheld_readings"]}, {"SOURCE_RETRACTED"})
                self.assertIn("SOURCE_RETRACTED", md)

    def test_an_analysis_row_cannot_reclassify_a_computed_difference(self):
        factory = comparison.comparison_package
        def fixture(directory):
            pkg = factory(directory)
            worker = pkg / "measure.py"
            worker.write_text(worker.read_text().replace('dict(sample=sample', 'dict(source_type="experimental_measurement",sample=sample'))
            return pkg
        with tempfile.TemporaryDirectory() as td, patch.object(comparison, "comparison_package", side_effect=fixture):
            before, _, _, _, _, _, _, _ = comparison.exercise(self, Path(td))
        observed = {r["metric_id"]: (r["value"], r["source_type"]) for r in before["formal_readings"]}
        self.assertEqual(observed["difference"], (-3, "derived_analysis"))

    def test_mixed_report_points_back_to_original_observed_endpoint(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(native_state(folder))
        db = self.enterContext(closing(store.open_store(folder / "gx.db")))
        package = shutil.copytree(series.FIXTURE, folder / "mixed")
        spec = json.loads((package / "series.json").read_bytes())
        scalar = lambda ptr: {"reader": "json/1", "op": "decimal/1", "unit": "1", "places": 0, "pointer": ptr}
        spec["manifest"]["outputs"] = [
            {"name": "mean.json", "kind": "file:series_statistic", "required": True, "nature": "analysis",
             "source_roles": ["readings"], "metric_specs": {
                 "quoted": scalar("/cited/value"), "twice": scalar("/twice/value"),
                 "misquoted": scalar("/misquoted/value"), "sibling_copy": scalar("/sibling_copy/value")}},
            {"name": "original.json", "kind": "file:instrument_reading", "required": True, "nature": "observed",
             "source_roles": ["readings"], "metric_specs": {"count": scalar("/count"), "sibling": scalar("/sibling")}}]
        (package / "series.json").write_text(json.dumps(spec))
        metadata = json.loads((package / "gx_plugin.json").read_bytes())
        metadata["extensions"].append({"id": "dependencies", "contract": "goal_method", "version": "1.0"})
        (package / "gx_plugin.json").write_text(json.dumps(metadata))
        claims = {"copied sensor reading": {"metrics": ["quoted", "twice", "misquoted"], "required_roles": ["readings"],
                                            "input_endpoints": {"readings": "count"}},
                  "sibling instrument reading": {"metrics": ["sibling_copy"], "required_roles": ["readings"],
                                                 "input_endpoints": {"readings": "sibling"}}}
        contract = {"version": "cited-original/1", "claim_dependencies": {"mean.json": claims}}
        (package / "plugin.py").write_text("def contract(capability):\n    return " + repr(contract)
            + '\ndef register(ctx):\n    ctx.capabilities.add_manifest("series.json")\n'
              '    ctx.goal_methods.register("instrument-series@1", science_contract=contract)\n')
        (package / "measure.py").write_text("import json, sys\nfrom pathlib import Path\n"
            "src, out = map(Path, sys.argv[1:])\ncount = json.loads(src.read_bytes())['count']\n"
            "(out / 'original.json').write_text(json.dumps({'count':count,'sibling':count,'unit':'1'}))\n"
            "def row(v): return {'value':v,'source_type':'experimental_measurement'}\n"
            "(out / 'mean.json').write_text(json.dumps({'cited':row(count),"
            "'twice':row(count*2),'misquoted':dict(row(count),source_metric_ref='sibling'),"
            "'sibling_copy':dict(row(count),source_endpoint='sibling')}))\n")
        self.enterContext(patch.object(series, "FIXTURE", package))
        (folder / "release").mkdir()
        (folder / "release/contracts").symlink_to(Path(series.__file__).resolve().parents[1] / "contracts")
        run, src = series.start_series_goal(self, db, folder, readings={"count": 4})
        self.run = run
        first, second = [{"op": "add_node", "node": "local:"+name, "branch": "local:b", "capability": series.METHOD,
                          "inputs": [source], "parameters": {}, "depends_on": prereqs, "question": "Report the sensor reading."}
                         for name, source, prereqs in (("a",src,[]), ("relay","local:a",["local:a"]))]
        second["input_ports"] = [{"index": 0, "output": "original.json"}]
        decision = revision({**branch("b"), "budget_limits": {"cpu_seconds": 100, "job_submissions": 2}}, first, second)
        aliases = v6_decisions.adopt(db, **bind_native_fixture(db,run,folder), decision=decision)["aliases"]
        settled = ports.NamedOutputs.settle(self, [aliases["local:a"], aliases["local:relay"]], db)
        self.assertTrue(all(row["status"] == "SUCCEEDED" for row in settled.values()), list(map(dict, settled.values())))
        raw = db.execute("SELECT artifact_ref FROM artifacts WHERE job_id=? AND kind='instrument_reading'",
                         (settled[aliases["local:a"]]["job_id"],)).fetchone()[0]
        report = db.execute("SELECT artifact_ref FROM artifacts WHERE job_id=? AND kind='series_statistic'",
                            (settled[aliases["local:relay"]]["job_id"],)).fetchone()[0]
        v6_goal.ensure_task(db,run)
        call = lead(db,run,folder)
        rows = []
        offset = 0
        while offset is not None:
            page = call("gx_read_artifact", {"ref": report, "endpoint_offset": offset})
            rows.extend(page["endpoint_rows"])
            offset = page["next_endpoint_offset"]
        close = close_decision([report])
        close["metric_refs"] = [f"{report}#{r['key']}" for r in rows]
        call("gx_decide_revision", {"decision":close})
        v6_jobs.advance(db,run)
        files = research_report.export(db,run,folder,{})
        result = json.loads(Path(files["result"]).read_bytes())
        facts = {r["metric_id"]:r for r in result["formal_readings"]}
        self.assertEqual((facts["quoted"]["value"],facts["quoted"]["source_type"]), (4,"experimental_measurement"))
        self.assertEqual(facts["quoted"].get("source_endpoint", {}).get("artifact_ref"), raw)
        self.assertEqual(facts["quoted"]["source_endpoint"]["metric_id"],"count")
        self.assertEqual((facts["twice"]["value"], facts["twice"]["source_type"]), (8,"derived_analysis"))
        self.assertEqual((facts["misquoted"]["value"], facts["misquoted"]["source_type"]), (4,"derived_analysis"))
        self.assertNotIn("source_endpoint", facts["misquoted"])
        self.assertEqual((facts["sibling_copy"]["value"], facts["sibling_copy"]["source_type"]),
                         (4,"experimental_measurement"))
        self.assertEqual(facts["sibling_copy"]["source_endpoint"]["metric_id"], "sibling")


class LiteratureAtCursor(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paper = "Purified enzyme turnover was recorded for the sample."
        path = self.work / "paper.md"
        path.write_text(self.paper)
        self.study = self.enterContext(Scenario(self.work / "study", spec_updates={
            "research_effort": "deep", "research_modules": ["scholarly_investigation@1"],
            "plugins": ["org.gx.scholarly-sources@1.0.0"], "capabilities": [],
            "evidence_policy": "gx.evidence/6.2.4", "input_files": [{"path": str(path), "role": "literature"}]}))
        self.ref, = self.study.materials
        self.segment = {"source_ref": self.ref, "segment_id": "p1"}

    def extract(self, actor):
        read = self.study.call(actor, "gx_read_source", self.segment, "passage")
        fact = self.study.call(actor, "gx_extract_evidence", dict(self.segment, receipt_id=read["receipt_id"],
                   claim=self.paper, quote=self.paper, direction="supports", applicability="single_enzyme_initial_rate_kinetics",
                   confidence_basis="The original describes the assayed preparation."), "extract")
        return fact["evidence_ref"]

    def edition(self, cursor=None):
        files = research_report.export(self.study.conn, self.study.run_id, self.study.state, {}, as_of_seq=cursor)
        result = json.loads(Path(files["result"]).read_bytes())
        self.assertEqual(result["goal_status"], "CLOSED")
        return result.get("enzyme_formal_summary", {}).get("literature_attributions", [])

    def test_private_extraction_does_not_travel_with_its_paper(self):
        s = self.study
        actor = publication.ModulePublications.open_module(self, s, "scholarly_investigation", "Check assay conditions.", [self.ref])
        publication.ModulePublications.wait_for_reports(self, s)
        extraction = self.extract(actor)
        report = s.report(actor, self.ref, text=self.paper)
        receiver = s.next_actor("run")
        s.call(receiver, "gx_read_source", self.segment, "lead-read")
        s.call(receiver, "gx_decide_revision", {"decision": close_decision([self.ref, report["report_ref"]])}, "close")
        s.advance()
        self.assertIsNone(v62_sources.claim_ground(s.conn, s.run_id, extraction, "run", v62_sources.head_seq(s.conn)))
        self.assertEqual(self.edition(), [])

    def test_withdraw_review_then_extraction_keep_snapshot(self):
        s = self.study
        extraction = self.extract(s.lead)
        s.call(s.lead, "gx_decide_revision", {"decision": draft(evidence=[extraction])}, "publish")
        v6_goal.record_observation(s.conn, s.run_id, self.ref, source="review")
        reviewer = s.next_actor("run")
        seen = s.call(reviewer, "gx_read_source", self.segment, "reviewer-read")
        review = s.call(reviewer, "gx_review_evidence", dict(evidence_ref=extraction, receipt_id=seen["receipt_id"],
                        quote_sha256_seen=seen["text_sha256"], verdict="OVERSTATED", note="The paper lacks calibration."),
                        "review")["review_ref"]
        s.call(reviewer, "gx_decide_revision", {"decision": close_decision([self.ref, review])}, "close")
        s.advance()
        close = v62_sources.head_seq(s.conn)
        original = self.edition(close)
        self.assertEqual({x["evidence_ref"] for x in original}, {extraction, review})
        self.assertTrue(all(x["disputed"] and not x["supports_attribution"] for x in original))
        withdraw(s.conn, s.run_id, review, "json")
        active = self.edition()
        self.assertEqual([r["evidence_ref"] for r in active], [extraction])
        remaining = active[0]
        self.assertEqual(remaining["evidence_ref"], extraction)
        self.assertFalse(remaining["disputed"])
        self.assertFalse(remaining["supports_attribution"])
        withdraw(s.conn, s.run_id, extraction, "json")
        self.assertEqual(self.edition(), [])
        self.assertEqual(self.edition(close), original)


if __name__ == "__main__":
    unittest.main()
