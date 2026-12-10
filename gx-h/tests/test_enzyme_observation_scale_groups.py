"""A signed review groups equivalent scales only when their assay references agree."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest

from acceptance.v622.test_close import close_decision
from gx_core.artifacts import ArtifactService
from gx_core.p0 import v6_goal, v6_jobs
from gx_core.persistence import store
from tests import test_review_claim_dependencies as fixture
from tests.test_endpoints_enzyme_and_sources import export, withdraw
from tests.test_enzyme_pipeline_v3 import _admit_study, _run_review_node, lead, native_state


class EnzymeObservationScales(unittest.TestCase):
    def test_residual_activity_mean_uses_a_single_reference_and_scale(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        files = fixture._nth1_archived_files(directory)
        context = fixture._nth1_context_doc()
        conditions = {"preheat_temperature_c": 60, "preheat_ph": 7, "preheat_duration_minutes": 30,
                      "assay_temperature_c": 30, "assay_ph": 7, "assay_substrate_id": "CHEBI:16551"}
        target = {"endpoint": "residual_activity_pct", "unit": "%", "measurement_stage": "post_preheat_residual_activity",
                  "conditions": conditions, "residual_reference": "unheated control"}
        context["target_endpoint"] = dict(target, provenance={"source": "assay plan"})
        files["review_context"] = directory / "context.json"
        files["review_context"].write_text(json.dumps(context))
        table = dict(target, source="assay table", selection="observed", wt=100)
        samples = [
            dict(table, source_row_id="row_A", variants={"F388M": 20}),
            dict(table, source_row_id="row_B", variants={"F388M": 0.4}, wt=1, unit="fraction",
                 endpoint="residual_activity_fraction"),
            dict(table, source_row_id="row_C", variants={"F388M": 80}, residual_reference="other preparation"),
            dict(table, source_row_id="row_D", variants={"F388M": 35}, residual_reference="saturated control"),
            dict(table, source_row_id="row_D", variants={"F388M": 0.35}, wt=1, unit="fraction",
                 endpoint="residual_activity_fraction", residual_reference="saturated control"),
        ]
        doc = json.loads(files["measurements"].read_bytes())
        files["measurements"] = directory / "measurements.json"
        files["measurements"].write_text(json.dumps(dict(doc, cohorts=[], stage_cohorts=samples)))
        state, run = _admit_study(directory, run_key="observation-scales", goal="Review a residual activity table.",
                                  frozen_method="glycosidase-activity-review@6",
                                  input_files=[{"role": k, "path": str(v)} for k, v in files.items()],
                                  extra_spec={"capability_collections": ["enzyme_activity"]})
        self.enterContext(native_state(state))
        db = self.enterContext(closing(store.open_store(state / "gx.db")))
        inputs = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0])
        refs = {row["role"]: row["artifact_ref"] for row in inputs["files"]}
        job = _run_review_node(db, run, state, capability="glycosidase-activity-review@6",
                               inputs=[refs[k] for k in fixture.ReviewClaimDependencies.order],
                               branch_name="assay", node_name="compare")
        self.assertEqual(job["status"], "SUCCEEDED")
        result = job["result_ref"]
        worker = ArtifactService(db).read_json(result)
        v6_goal.ensure_task(db, run)
        call = lead(db, run, state)
        page = call("gx_read_artifact", {"ref": result, "endpoint_offset": 0})
        decision = close_decision([result])
        decision["metric_refs"] = [result + "#" + page["endpoint_rows"][0]["key"]]
        call("gx_decide_revision", {"decision": decision})
        v6_jobs.advance(db, run)
        exported, markdown = export(db, run, directory)
        review, = exported["enzyme_formal_summary"]["reviews"]
        self.assertEqual(exported["goal_status"], "CLOSED")
        self.assertIn(result, markdown)
        self.assertEqual(review["evidence_summary"], worker["evidence_summary"])
        self.assertEqual(review["target_counts"], {"absolute": 1, "paired": 1, "log2_effect": 1})
        self.assertEqual(len(review["evidence_summary"]), 3)
        stats = {stat["assay_reference"]["residual_reference"]: stat for stat in review["evidence_summary"]}
        for ref, mean, rows in [("unheated control", 0.3, {"row_A", "row_B"}),
                                ("other preparation", 0.8, {"row_C"}), ("saturated control", 0.35, {"row_D"})]:
            with self.subTest(reference=ref):
                summary = stats[ref]
                self.assertEqual(summary["unit"], "fraction")
                self.assertEqual(summary["reference"], {"subject": "WT", "value": 1, "unit": "fraction"})
                self.assertEqual(summary["n_used"], len(rows))
                self.assertEqual({item["row_id"] for item in summary["source_rows"]}, rows)
                self.assertAlmostEqual(summary["value"], mean)
                self.assertTrue(any(ref in line and all(row_id in line for row_id in rows)
                                    for line in markdown.splitlines()))
        self.assertEqual([c["variants"]["F388M"] for c in worker["stage_cohorts"]], [20, 0.4, 80, 35, 0.35])
        withdraw(db, run, refs["measurements"], "json")
        current, _ = export(db, run, directory)
        withdrawn, = current["enzyme_formal_summary"]["reviews"]
        self.assertEqual(withdrawn["evidence_summary"], [])
        self.assertNotIn("target_counts", withdrawn)
        self.assertEqual(withdrawn["target_endpoint_reason_code"], "SOURCE_RETRACTED")
