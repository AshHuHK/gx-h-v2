import json
import unittest
from pathlib import Path

from gx_core.p0 import research_report, upgrade_flags, v6_jobs
from .test_wave3_integrated_upgrade import _open_fresh_study, _insert_published_json_artifact


class ControlRoleExportTests(unittest.TestCase):
    def export_cohort(self, tag, batch_role, rows):
        study, work = _open_fresh_study(self, run_key=tag, goal="Audit candidate and control observations.")
        from .test_wave3_integrated_upgrade import _attach_run_flags
        _attach_run_flags(study.conn, study.run_id, {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True})
        def publish(name,kind,doc):
            return _insert_published_json_artifact(study.conn, study.run_id, filename=name,kind=kind,payload=doc)
        publish("criteria.json","gx_evaluation_criteria",{"schema":"gx.evaluation_criteria/2",
                "min_independent_architectures":1,"dimensions":{"pose_preservation":{"max_rmsd_angstrom":2.0}}})
        candidates = [{"candidate_id": key, "chemistry":"linear", "evaluation_id":"meas-"+key,
                       "raw_measurements":{"complex_binder_pose_rmsd_angstrom":1.25}, **fields}
                      for key,fields in rows]
        cohort = {"schema":"gx.candidate_cohort/4","cohort_id":tag,"target_id":"SYNTHETIC",
                  "candidates":candidates}
        if batch_role:
            cohort["eval_role"] = batch_role
        source = publish("evaluation.json","gx_candidate_cohort",cohort)
        study.call(study.lead,"gx_close_run",{"conclusion":"Completed source inventory.",
                   "evidence_refs":study.materials[:1],"unresolved":["No experimental validation."]},"close")
        v6_jobs.advance(study.conn,study.run_id)
        self.assertEqual(study.conn.execute("SELECT status FROM v6_goals WHERE run_id=?",(study.run_id,)).fetchone()[0],"CLOSED")
        exported = research_report.export(study.conn,study.run_id,work,{"test":True})
        return json.loads(Path(exported["result"]).read_text()), source

    def test_passing_controls_and_mixed_batch_reach_export(self):
        cases = [
            ("batch","positive_control",[("C",{})],[],["C"]),
            ("row",None,[("C",{"eval_role":"positive_control"})],[],["C"]),
            ("mixed","positive_control",[("C",{}),("N",{"eval_role":"candidate_eval"})],["N"],["C"]),
            ("baseline","parent_baseline",[("P",{})],[],["P"]),
        ]
        for tag,role,rows,new,controls in cases:
            with self.subTest(tag=tag):
                result, source = self.export_cohort(tag,role,rows)
                table = result["evidence_table"]
                self.assertEqual(sorted(result["promotable_candidates"]),new)
                self.assertEqual(table["summary_facts"]["total_candidates"],len(new))
                self.assertEqual(sorted(row["candidate"] for row in table["control_results"]),controls)
                for row in table["control_results"]:
                    self.assertEqual(row["source_artifact_ref"],source)
                    self.assertEqual(row["metrics"][0]["status"],"MET")

    def test_conflicting_role_evidence_keeps_both_original_locations(self):
        result, source = self.export_cohort("conflict",None,[
            ("C",{"eval_role":"candidate_eval","evaluation_lineage":{"stage":"evaluate","evaluation_id":"meas-C",
                                                                    "control_role":"positive_control"}})])
        row = result["evidence_table"]["evaluation_records"][0]
        self.assertEqual({(s["role"],s["source_ref"],s["pointer"]) for s in row["eval_role_conflict"]},
                         {("candidate_eval",source,"/candidates/0/eval_role"),
                          ("positive_control",source,"/candidates/0/evaluation_lineage/control_role")})
