"""Aggregated frozen rows retain the producing evaluations and the Lead's own visible scope."""
import json
from functools import partial
from unittest import TestCase
from unittest.mock import patch
from gx_core.artifacts import ArtifactService
from gx_core.p0 import manifest, v6_goal, v62_lead
from gx_core.web import research
from tests import test_handoff_and_inflight_claims as pipeline
from tests.test_phase1_commit1c import _run_real_job_settle


class AggregateDelivery(TestCase):
    def test_family_claim_and_missing_criterion_survive_full_and_compact_brief(self):
        host = pipeline.HandoffAndInflightClaims()
        self.addCleanup(host.doCleanups)
        make_criteria, make_cohort = pipeline.criteria, pipeline.cohort

        def frozen(*args, **kwargs):
            d = make_criteria(*args, **kwargs)
            d["dimensions"]["inter_model_consensus"] = {"required": True, "min_independent_families": 2}
            d["confidence_gates"] = [{"metric":"qc_confidence", "required":True, "scope":"complex",
                                      "threshold":0.75, "operator":"ge", "origin":"pi_specified"}]
            return d

        def publication(*args):
            doc = make_cohort(*args)
            doc["produced_by"] = {"capability": pipeline.GENERATOR, "env_id":"control-plane-python",
                                  "model_identity":{"architecture_family":"declared_family", "stage_role":"stage2"}}
            return doc

        medium = partial(pipeline.series.start_series_goal, effort="medium", module_policy={"brief_bytes": 16384})
        with patch.object(pipeline, "criteria", frozen), patch.object(pipeline, "cohort", publication), \
                patch.object(pipeline.series, "start_series_goal", medium):
            tmp, db, rid, src, inputs, _ = host._setup_workspace(outcome="pass")
        published, _ = host._dispatch(tmp, db, rid, pipeline.GENERATOR, inputs, local_name="measure")
        output = next(o for o in manifest.read_manifest(db, published["job_id"])["completion"]["outputs"]
                      if o["output_name"] == "cohort.json")
        task = v6_goal.ensure_task(db, rid)
        saved = db.execute("SELECT c.snapshot_json, c.event_cursor, t.input_json FROM v6_decision_tasks d "
                           "JOIN research_contexts c USING(context_ref) JOIN tasks t USING(task_id) "
                           "WHERE d.task_id=?", (task,)).fetchone()
        full = json.loads(saved["snapshot_json"])
        # The real packet may fit the configured budget. Exercise the same renderer at its compact boundary too.
        _, compact = v62_lead.deliver(db, full, 16384)
        self.assertIn("full_brief_ref", compact)
        run = db.execute("SELECT * FROM runs WHERE run_id=?", (rid,)).fetchone()
        pi = research.basis(tmp, run["project_ref"], rid, {"before_event": [str(saved["event_cursor"])]})

        def find(rows, name, metric):
            return next(r for r in rows if r.get("candidate") == name and r["metric_id"] == metric)

        actual_delivery = json.loads(saved["input_json"])["brief"]
        self.assertIn("full_brief_ref", actual_delivery)
        metrics = ("independent_evaluator_families", "qc_confidence")
        for name in metrics:
            formal = find(pi["evidence_table"]["rows"], "AG", name)
            self.assertEqual(formal["evaluation_sources"], [{"job_id":published["job_id"],"artifact_ref":output["artifact_ref"]}])
            self.assertEqual((formal["status"], formal["threshold"]), ("UNASSESSED", 2 if name == metrics[0] else 0.75))
            for view in (full, compact, actual_delivery):
                row = find(view["scientific_assessments"], "AG", name)
                for k in ("metric_id","status","threshold","source_artifact_ref","evaluation_sources"):
                    self.assertEqual(row[k], formal[k])
            if name == metrics[0]:
                self.assertEqual(find(compact["scientific_assessments"], "AG", name)["qualified_families"], ["declared_family"])
            else:
                self.assertEqual(formal["criteria_source_ref"], inputs[1])

        # A separate settled output is not among the Lead's released nodes or materials.
        # The PI sees its second architecture on AG. Its undisclosed participation must
        # neither leak into the Lead's combined row nor remove the independent AS row.
        assets = ArtifactService(db)
        private = assets.read_json(output["artifact_ref"])
        private["candidates"] = [c for c in private["candidates"] if c["candidate_id"] == "AG"]
        private["produced_by"]["model_identity"]["architecture_family"] = "independent_family"
        private["candidates"][0]["evaluation_lineage"]["evaluation_id"] = "independent-evaluation"
        private["candidates"][0]["evaluation_id"] = "independent-evaluation"
        real = _run_real_job_settle(db, assets, run_id=rid, job_id="private-independent", capability_id="private-reader",
                     capability_version="1", admission_inputs=manifest.read_manifest(db, published["job_id"])["admission"]["inputs"],
                     outputs_contract=[{"name":"result.json","kind":"gx_candidate_cohort","required":True}],
                     staged_files={"result.json": json.dumps(private).encode()})
        self.assertEqual(real["status"], "SUCCEEDED")
        cursor = db.execute("SELECT max(event_id) FROM events WHERE run_id=?", (rid,)).fetchone()[0]
        pi = research.basis(tmp, run["project_ref"], rid, {"before_event": [str(cursor)]})
        actual = find(pi["evidence_table"]["rows"], "AG", metrics[0])
        self.assertEqual((actual["value"], actual["status"]), (2, "MET"))
        self.assertEqual({p["job_id"] for p in actual["evaluation_sources"]}, {published["job_id"], "private-independent"})
        goal = db.execute("SELECT * FROM v6_goals WHERE run_id=?", (rid,)).fetchone()
        view = v6_goal._brief(db, run, goal, full["head"], [], cursor, None)
        for form in (view, v62_lead.deliver(db, view, 16384)[1]):
            rows = form["scientific_assessments"]
            self.assertFalse(any(r.get("candidate") == "AG" and r["metric_id"] in metrics for r in rows))
            self.assertEqual(find(rows, "AS", metrics[0])["qualified_families"], ["declared_family"])
        result = host._close_and_export(tmp, db, rid, src)
        self.assertEqual(result["goal_status"], "CLOSED")
        for metric in metrics:
            self.assertEqual(find(result["evidence_table"]["rows"], "AG", metric),
                             find(pi["evidence_table"]["rows"], "AG", metric))
