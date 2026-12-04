import json
import tempfile
import unittest
from pathlib import Path

from .test_track24_binder_statistics import member


class StatisticsExport(unittest.TestCase):
    def test_default_job_publishes_brief_and_closed_report(self):
        from contextlib import closing
        from test_enzyme_pipeline_v3 import _admit_study, _run_review_node, lead, native_state
        from gx_core.p0 import v6_goal, v6_jobs, research_report
        from gx_core.persistence import store
        with tempfile.TemporaryDirectory() as temp:
            work=Path(temp)
            inp=work/"cohort.json"
            a=member("X","ev1","pose-a",11,0.86)
            b=member("Y","ev2","pose-b",27,0.42)
            for row in (a,b):
                row["evaluation_lineage"]={"evaluation_id":row["evaluation_id"],"stage":"evaluate","seed":row.pop("seed")}
                row["structure"]={"artifact_ref":row["structure"]["path"],"sha256":"a"*64,"format":"mmcif"}
            inp.write_text(json.dumps({"schema":"gx.candidate_cohort/4","cohort_id":"synthetic","target_id":"control","candidates":[a,b,a]}))
            state,rid=_admit_study(work,run_key="binder-eval",goal="Report observed readings.",
                                   input_files=[{"role":"report_json","path":str(inp)}],
                                   extra_spec={"capability_collections":["protein_design"]})
            with native_state(state), closing(store.open_store(state/"gx.db")) as conn:
                files=json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?",(rid,)).fetchone()[0])["files"]
                job=_run_review_node(conn,rid,state,capability="eval-protein-binder-standard",inputs=[files[0]["artifact_ref"]],
                                     branch_name="review",node_name="assess")
                self.assertEqual(job["status"],"SUCCEEDED",job)
                self.assertEqual(conn.execute("SELECT capability_version FROM jobs WHERE job_id=?",(job["job_id"],)).fetchone()[0],"4")
                v6_goal.ensure_task(conn,rid)
                call=lead(conn,rid,state)
                brief=json.loads(conn.execute("SELECT c.snapshot_json FROM research_context_heads h JOIN research_contexts c USING(context_ref) WHERE h.run_id=?", (rid,)).fetchone()[0])
                call("gx_read_artifact",{"ref":job["result_ref"],"endpoint_offset":0})
                call("gx_decide_revision",{"decision":{"rationale":"Finish the supplied review.","ops":[
                     {"op":"close_run","reason":"Review complete.","claim_refs":[],"unresolved":[]}]}})
                v6_jobs.advance(conn,rid)
                paths=research_report.export(conn,rid,work/"out",{"command":"gx-p0 research"})
                result=json.loads(Path(paths["result"]).read_bytes())
                out=next(o for j in result["jobs"] for o in j["outputs"] if o["artifact_ref"]==job["result_ref"])
                rate=out["evidence_summary"][0]
                self.assertEqual((rate["numerator"],rate["denominator"],rate["n_received"]),(1,2,3))
                self.assertEqual(rate["artifact_ref"],job["result_ref"])
                self.assertEqual(rate["pointer"],"/evidence_summary/0")
                text=Path(paths["report"]).read_text()
                for key in ("1/2", "pose-a.cif", "0.86", "pose-b.cif", "0.42", "/evidence_summary/0"):
                    self.assertIn(key,text)
                observation=next(o for o in brief["observations"] if o.get("artifact_ref")==job["result_ref"])
                self.assertEqual(observation["evidence_summary"][0],rate)
                self.assertNotIn("source_rows",rate)
                from gx_core.p0 import research_evidence
                publication=conn.execute("SELECT MIN(event_id) FROM events WHERE run_id=? AND kind='artifact.published' AND subject_id=?",
                                         (rid,job["result_ref"])).fetchone()[0]
                early=research_evidence.evidence(conn,rid,through_event=publication-1)
                self.assertFalse(any(o.get("evidence_summary") for j in early["jobs"] for o in j["outputs"]))
                from gx_core.p0 import v62_lead, v62_modules
                _, short=v62_lead.deliver(conn,brief,8192)
                self.assertLessEqual(len(json.dumps(short,separators=(",",":"),ensure_ascii=False).encode()),8192)
                self.assertTrue(any(o.get("evidence_summary") for o in short["observations"]))
                node=conn.execute("SELECT * FROM v6_nodes WHERE run_id=? AND node_id=?",(rid,job["node_id"])).fetchone()
                proof=v62_modules._verified_jobs(conn,{"run_id":rid},[node])
                output=next(o for o in proof[0]["outputs"] if o["artifact_ref"]==job["result_ref"])
                self.assertEqual(output["evidence_summary"][0],rate)

    def test_nontext_optional_explanation_does_not_break_a_published_statistic(self):
        from gx_core.p0 import evidence_statistics
        for extra in ({"independence":7},{"representative":{"member_id":"S1","selection_basis":True}}):
            row,=evidence_statistics.project({"evidence_summary":[{"statistic":"mean","value":3.5,**extra}]},"report")
            self.assertIn("3.5",evidence_statistics.describe(row,False))
            self.assertIn("report#/evidence_summary/0",evidence_statistics.describe(row,True))
