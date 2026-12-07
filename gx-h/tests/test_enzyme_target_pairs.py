"""Run the signed review on paired, unpaired, zero, and scale-equivalent observations."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest

from gx_core.artifacts import ArtifactService
from gx_core.p0 import v6_goal, v6_jobs
from gx_core.persistence import store
from tests import test_review_claim_dependencies as fixture
from tests.test_endpoints_enzyme_and_sources import export
from tests.test_enzyme_pipeline_v3 import _admit_study, _run_review_node, lead, native_state
from acceptance.v622.test_close import close_decision


class EnzymeTargetPairs(unittest.TestCase):
    def test_signed_worker_and_export_count_matching_pairs_and_effects(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        files = fixture._nth1_archived_files(directory)
        context = fixture._nth1_context_doc()
        conditions = {"preheat_temperature_c": 60, "preheat_ph": 7, "preheat_duration_minutes": 30,
                      "assay_temperature_c": 30, "assay_ph": 7, "assay_substrate_id": "CHEBI:16551"}
        endpoint = {"endpoint": "residual_activity_pct", "unit": "%", "measurement_stage": "post_preheat_residual_activity",
                    "conditions": conditions, "residual_reference": "unheated control"}
        context["target_endpoint"] = dict(endpoint, provenance={"source": "assay plan"})
        files["review_context"] = directory / "context.json"
        files["review_context"].write_text(json.dumps(context))
        source = json.loads(files["measurements"].read_bytes())
        cases = [
            ("percent", 100, 50, "%", "unheated control", (1, 1, 1)),
            ("fraction", 1, 0.5, "fraction", "unheated control", (1, 1, 1)),
            ("unpaired", None, 50, "%", "unheated control", (1, 0, 0)),
            ("zero", 100, 0, "%", "unheated control", (1, 1, 0)),
            ("different", 1, 0.5, "fraction", "other preparation", (0, 0, 0)),
        ]
        for label, wt, observation, unit, reference, _ in cases:
            cohort = dict(endpoint, source="instrument row", selection="observed",
                          variants={"F388M": observation}, wt=wt, unit=unit, residual_reference=reference)
            if unit == "fraction":
                cohort["endpoint"] = "residual_activity_fraction"
            files[label] = directory / (label + ".json")
            files[label].write_text(json.dumps(dict(source, cohorts=[], stage_cohorts=[cohort])))
        state, run = _admit_study(directory, run_key="pairs", goal="Review the observations at the declared endpoint.",
                 input_files=[{"role": k, "path": str(v)} for k, v in files.items()],
                 extra_spec={"capability_collections": ["enzyme_activity"]})
        self.enterContext(native_state(state))
        db = self.enterContext(closing(store.open_store(state / "gx.db")))
        raw = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0])
        refs = {r["role"]: r["artifact_ref"] for r in raw["files"]}
        config = Path(__file__).resolve().parents[1] / "config/version_routing.json"
        cap = next(t["glycosidase-activity-review"]["verified_default_version"]
                   for t in json.loads(config.read_text()).values() if "glycosidase-activity-review" in t)
        results = {}
        for label, wt, observation, unit, reference, counts in cases:
            inputs = [refs[label if k == "measurements" else k] for k in fixture.ReviewClaimDependencies.order]
            job = _run_review_node(db, run, state, capability=cap, inputs=inputs, branch_name=label, node_name="evaluate"+label)
            self.assertEqual(job["status"], "SUCCEEDED")
            results[label] = job["result_ref"]
        v6_goal.ensure_task(db, run)
        call = lead(db, run, state)
        decision = close_decision(list(results.values()))
        decision["metric_refs"] = []
        for ref in results.values():
            page = call("gx_read_artifact", {"ref": ref, "endpoint_offset": 0})
            decision["metric_refs"].append(ref + "#" + page["endpoint_rows"][0]["key"])
        call("gx_decide_revision", {"decision": decision})
        v6_jobs.advance(db, run)
        doc, md = export(db, run, directory)
        self.assertEqual(doc["goal_status"], "CLOSED")
        projected = {row["artifact_ref"]: row for row in doc["enzyme_formal_summary"]["reviews"]}
        for label, wt, observation, unit, reference, counts in cases:
            with self.subTest(label=label):
                ref = results[label]
                raw_doc = ArtifactService(db).read_json(ref)
                cohort, = raw_doc["stage_cohorts"]
                self.assertEqual(cohort["variants"]["F388M"], observation)
                self.assertEqual(cohort["n_paired"], int(wt is not None))
                self.assertEqual(cohort["observed_log2_ratio_to_wt"].get("F388M"),
                                 -1 if wt and observation else None)
                result = projected[ref]
                self.assertEqual(result["target_endpoint_status"], "ASSESSED" if counts[1] else "UNASSESSED")
                self.assertEqual(result["target_counts"], dict(zip(("absolute", "paired", "log2_effect"), counts)))
                self.assertIn(ref, md)
