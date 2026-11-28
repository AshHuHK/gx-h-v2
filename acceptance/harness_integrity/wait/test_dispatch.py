"""Resume a parked gauge route and consume the new provider's actual CPU output."""
from acceptance.harness_integrity.wait.test_future import FutureWater
from acceptance.harness_integrity.wait.test_wait import CAP
from acceptance.v622.test_close import SurveyedStudy
from gx_core.artifacts import ArtifactService
from gx_core.p0 import capability_wait, v62_outputs


class InstalledGaugeJob(FutureWater):
    def test_resume_dispatches_one_job_with_the_first_verified_provider(self):
        route = self.park()
        idle = self.project("research", "--timeout", "0.15", codes=(75,))
        self.assertEqual(idle["waiting_for"]["kind"], "WAITING_CAPABILITY")
        self.assertEqual(idle["invocation"]["added"], {"jobs": 0, "host_turns": 0})
        digest = self.install_approved()
        with SurveyedStudy(self.state.parent, reopen=True) as study:
            lead = study.next_actor("run")
            (wake,) = [change["capability_ready"] for change in study.brief(lead)["trigger"]["changes"]
                       if change["event"] == capability_wait.READY]
            self.assertEqual((wake["intent"], wake["provider_digest"]), (route, digest))
            study.call(lead, "gx_select_capability", {"action": "enable", "method": CAP, "revision": 0},
                       "select-gauge")
            decision = {"decision": {"rationale": "Measure the mean from the submitted gauge readings.", "ops": [
                {"op": "add_node", "node": "local:mean", "capability": CAP, "inputs": study.materials,
                 "question": "What is the average gauge reading?"},
                {"op": "bind_intent", "intent": route, "revision": wake["revision"], "nodes": ["local:mean"]}
            ]}}
            result = study.call(lead, "gx_decide_revision", decision, "dispatch-gauge")
            node = study.settle(result["aliases"]["local:mean"])
            output = next(row for row in v62_outputs.published_outputs(study.conn, self.rid, node["job_id"])
                          if row["output_name"] == "mean.json")
            self.assertEqual(ArtifactService(study.conn).read_json(output["artifact_ref"]),
                             {"schema": "mean/1", "value": 4})
            self.assertEqual(study.call(lead, "gx_decide_revision", decision, "dispatch-gauge"), result)
            self.assertEqual(study.rows("SELECT job_id FROM jobs"), [{"job_id": node["job_id"]}])
