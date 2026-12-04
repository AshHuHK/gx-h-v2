import unittest

from gx_core.persistence import store
from gx_core.artifacts import ArtifactService
from gx_core.p0 import evidence_audit_closeout, research_report, upgrade_flags, v6_jobs
from .test_phase1_commit1c import _seed_job_for_settle
from .test_wave3_integrated_upgrade import _open_fresh_study, _attach_run_flags, _insert_published_json_artifact


class PublicationAliases(unittest.TestCase):
    def test_same_evaluation_in_two_publications_and_distinct_jobs_and_seeds(self):
        import json
        from pathlib import Path
        study, work = _open_fresh_study(self, run_key="same-eval", goal="Report the observed evaluations.")
        conn, rid = study.conn, study.run_id
        _attach_run_flags(conn, rid, {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True})
        def publish(name, kind, doc, job=None):
            return _insert_published_json_artifact(conn, rid, filename=name, kind=kind, payload=doc, job_id=job)
        publish("criteria.json", "gx_evaluation_criteria", {"schema":"gx.evaluation_criteria/2",
                "min_independent_architectures":1,"dimensions":{"pose_preservation":{"max_rmsd_angstrom":2.0}}})
        candidate = {"candidate_id":"X","chemistry":"linear","evaluation_id":"A",
                     "structure":{"path":"a.cif","sha256":"a"*64},"seed":5,
                     "raw_measurements":{"complex_binder_pose_rmsd_angstrom":1.25}}
        cohort = {"schema":"gx.candidate_cohort/4","cohort_id":"c1","candidates":[candidate]}
        refs = []
        def settled(job):
            _seed_job_for_settle(conn, ArtifactService(conn), run_id=rid, job_id=job, capability_id="colabfold-af2-fold",
                                 capability_version="3", admission_inputs=[], outputs_contract=[], staging_dir=work/job, status="SUCCEEDED")
            with store.transaction(conn, transaction_owner="Test", operation="settle",run_id=rid) as tx:
                return store.append_event(tx,run_id=rid,kind="job.transition",actor="gx",subject_kind="job",subject_id=job,
                                          new_state="SUCCEEDED",payload={})
        settled("gxj_observed")
        refs.append(publish("first.json","gx_candidate_cohort",cohort,"gxj_observed"))
        cutoff = conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?",(rid,)).fetchone()[0]
        refs.append(publish("second.json","gx_candidate_cohort",dict(cohort,cohort_id="c2"),"gxj_observed"))
        def count(table):
            return table["molecule_adjudications"][0]["metric_state_counts"]["MET"]
        table = evidence_audit_closeout.build_evidence_table(conn,rid)
        self.assertEqual(count(table),1)
        self.assertEqual(table["evaluation_records"][0]["source_artifact_refs"],refs)
        self.assertEqual(next(r for r in table["rows"] if r["status"]=="MET")["source_artifact_refs"],refs)
        self.assertEqual(count(evidence_audit_closeout.build_evidence_table(conn,rid,through_event=cutoff)),1)
        for i,changes in enumerate([{"seed":6},{"evaluation_id":"B"},{"structure":{"path":"b.cif","sha256":"b"*64}}]):
            publish(f"independent-{i}.json","gx_candidate_cohort",dict(cohort,candidates=[dict(candidate,**changes)]),"gxj_observed")
        settled("gxj_repeated")
        publish("repeated.json","gx_candidate_cohort",cohort,"gxj_repeated")
        study.call(study.lead,"gx_close_run",{"conclusion":"Completed source inventory.",
                   "evidence_refs":study.materials[:1],"unresolved":["No experimental validation."]},"close")
        v6_jobs.advance(conn,rid)
        result=json.loads(Path(research_report.export(conn,rid,work,{"test":True})["result"]).read_text())
        self.assertEqual(count(result["evidence_table"]),5)
