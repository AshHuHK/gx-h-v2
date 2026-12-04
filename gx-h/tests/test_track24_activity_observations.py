"""Exercise raw P26208 review material and explicitly controlled follow-up observations."""
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

from gx_core.artifacts import ArtifactService
from gx_core.p0 import research_report, v6_jobs, v6_goal, version_routing
from gx_core.persistence import store
from test_enzyme_pipeline_v3 import _admit_study, _p26208_archived_files, _run_review_node, lead, native_state


class ActivityObservations(unittest.TestCase):
    def review(self, target_concentration, *, reverse=False, independent=False):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        work = Path(tmp)
        paths = _p26208_archived_files()
        measurement = json.loads(paths["measurements"].read_text())
        low = next(c for c in measurement["cohorts"] if c["endpoint"] == "kcat")
        low["variants"] = {"T105V": low["variants"]["T105V"]}
        low["conditions"]["substrate_concentration_mM"] = 20
        high = dict(deepcopy(low), source="fixture:independent-follow-up", locator="record-2", variants={"T105V": 200})
        copy = dict(deepcopy(low), **({"source": "fixture:different-assay", "locator": "record-3"} if independent else {}))
        readings = [low, copy, high]
        measurement["cohorts"] = readings[::-1] if reverse else readings
        paths["measurements"] = work / "controlled-measurements.json"
        paths["measurements"].write_text(json.dumps(measurement))
        conditions = {"temperature_c": 60, "ph": 5.5, "duration_minutes": 5, "substrate_id": "CHEBI:18411"}
        if target_concentration is not None:
            conditions["substrate_concentration"] = target_concentration
        paths["review_context"] = work / "context.json"
        model_methods = []
        for key, note in (("activity_a", "Not found in the training split; homologs were not checked."),
                          ("activity_b", "No exact match; homologs unaudited.")):
            model = json.loads(paths[key].read_text())
            model["metadata"]["training_overlap"] = note
            model_methods.append(model["method"])
            paths[key] = work / (key + ".json")
            paths[key].write_text(json.dumps(model))
        temp_method = json.loads(paths["temperature_model"].read_text())["method"]
        ctx = {"schema": "gx.enzyme_review_context/1", **{k: measurement[k] for k in ("parent_id", "panel_sha256", "assay_sha256")},
               "target_endpoint": {"measurement_stage": "initial_rate_kinetics", "endpoint": "kcat", "unit": "s^-1",
                                   "conditions": conditions, "provenance": {"source": "fixture:target"}},
               "training_overlap_evidence": {temp_method: {
                   "status": "exact_sequence_absent_homolog_unaudited", "evidence_sources": ["fixture:split-audit#row-7"]}}}
        paths["review_context"].write_text(json.dumps(ctx))
        ordered = ("activity_a", "activity_b", "temperature_model", "stability", "measurements", "review_context", "assay")
        state, rid = _admit_study(work, run_key="read-back", goal="Report the observations and their sources.",
                                  input_files=[{"role": k, "path": str(paths[k])} for k in ordered],
                                  extra_spec={"capability_collections": ["enzyme_activity"]})
        with native_state(state), closing(store.open_store(state / "gx.db")) as db:
            files = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()[0])
            refs = {m["role"]: m["artifact_ref"] for m in files["files"]}
            node = _run_review_node(db, rid, state, capability="glycosidase-activity-review", inputs=[refs[k] for k in ordered],
                                    branch_name="measure", node_name="compare")
            self.assertEqual(node["status"], "SUCCEEDED")
            result = json.loads(ArtifactService(db).read_bytes(node["result_ref"]))
            v6_goal.ensure_task(db, rid)
            call = lead(db, rid, state)
            call("gx_read_artifact", {"ref": node["result_ref"], "endpoint_offset": 0})
            call("gx_decide_revision", {"decision": {"rationale": "Record the full observations.", "ops": [
                {"op": "close_run", "reason": "Complete the evidence review.", "claim_refs": [], "unresolved": []}]}})
            v6_jobs.advance(db, rid)
            research_report.export(db, rid, work / "export", {"command": "gx-p0 research"})
            directory = work / "export/research" / rid
            report = (directory / "REPORT.md").read_text()
            projected = json.loads((directory / "result.json").read_text())["enzyme_formal_summary"]
            for m in model_methods:
                self.assertEqual(result["training_overlap_by_method"][m]["status"], "unconfirmed")
                self.assertTrue(result["training_overlap_by_method"][m]["recorded_note"])
                self.assertFalse(result["training_overlap_by_method"][m]["supports_prospective_holdout"])
            self.assertEqual(result["training_overlap_by_method"][temp_method]["evidence_sources"], ["fixture:split-audit#row-7"])
            reading = next(x for x in result["rows"] if x["id"] == "T105V")["observed_measurements"]["kcat"]
            return result["target_endpoint_evaluation"], reading, projected["reviews"][0]["evidence_summary"][0], report

    def test_target_specificity_and_retention_of_opposed_readings(self):
        missed, outcomes, summary, report = self.review({"value": 1, "unit": "mM"})
        self.assertEqual((missed["status"], missed["n_target_paired_variants"]), ("UNASSESSED", 0))
        self.assertEqual(missed["unmatched_cohorts"][0]["conditions"]["substrate_concentration_mM"], 20)
        self.assertEqual(outcomes["directions"], ["above", "below"])
        self.assertEqual({o["variant"] for o in outcomes["observations"]}, {93.3, 200})
        self.assertEqual((summary["n_received"], summary["n_used"], summary["min"], summary["max"]), (3, 2, 93.3, 200))
        self.assertEqual(summary["reference"]["value"], 152)
        self.assertIn("WT 152", report.split("## Formal Enzyme Facts")[0])
        self.assertIn("above, below", report.split("## Formal Enzyme Facts")[0])
        self.assertIn("fixture:independent-follow-up#record-2", report)
        ok, swapped, stats, _ = self.review({"value": 20000, "unit": "µM"}, reverse=True)
        self.assertEqual((ok["status"], ok["n_target_paired_variants"]), ("ASSESSED", 1))
        self.assertEqual((swapped, stats), (outcomes, summary))
        no_target, repeated, independent, _ = self.review(None, independent=True)
        self.assertEqual((no_target["status"], independent["n_used"], len(repeated["observations"])), ("ASSESSED", 3, 3))

    def test_old_explicit_route(self):
        family = "glycosidase-activity-review"
        scope = {"enabled": {family+"@3", family+"@4"}, "selectable": set(), "disabled": set(), "is_banned": lambda _: False}
        self.assertEqual(version_routing.resolve_with_receipt(family + "@3", scope)[0], family + "@3")
