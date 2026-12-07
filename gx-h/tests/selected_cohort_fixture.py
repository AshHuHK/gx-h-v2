"""A registered CPU consumer whose readings port selects eligible cohort members."""
from contextlib import closing
import json
from pathlib import Path
import shutil
import tempfile
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.p0 import consumption_gate as gate, manifest, sci_verification, v6_decisions, v6_goal, v62_sources, v621_policy
from gx_core.persistence import store
from tests.test_hotfix_1c1 import _settle_raw_job
from tests import test_v62_outputs as series, test_v6_named_ports as graph
from tests.test_v6_decisions import bind_native_fixture, branch, draft


def settle_selection(fixture, *, same_bytes=False, study=None):
    first, second = fixture.candidates
    if same_bytes:
        second = dict(second, structure_sha256=fixture.member_sha)
    fixture.cohort_file.write_text(json.dumps({"candidates": [first, second]}))
    structure = fixture.directory / "candidate.txt"
    structure.write_bytes(fixture.assets.read_bytes(fixture.parent))
    rows = [dict(first, eligibility_status="ELIGIBLE", output_name="S1.txt",
                 verified_dimensions=[gate.PURPOSE_RAW_COVALENT]),
            dict(second, eligibility_status="INELIGIBLE_REJECTED", output_name="S2.txt")]
    files = {"S1.txt": (structure, "text", "text/plain"), "S2.txt": (structure, "text", "text/plain"),
             "candidate-cohort.json": (fixture.cohort_file, "gx_candidate_cohort", "application/json")}
    receipt = {"overall_scientific_verdict": "VERIFIED", "consumption_eligibility": rows}
    with patch.object(sci_verification, "should_run_scientific_verification", return_value=True), \
         patch.object(sci_verification, "verify_staged_job_outputs", return_value=receipt):
        _, refs, _ = _settle_raw_job(study.conn if study else fixture.conn, study.assets if study else fixture.assets,
            run_id=study.run_id if study else fixture.rid, tag="selection",
            capability_id="slice-inventory", capability_version="1", outputs_files=files)
    return refs


class SelectedCohortRun:
    def __init__(self, case):
        self.case = case
        self.tmp = Path(case.enterContext(tempfile.TemporaryDirectory()))
        package = shutil.copytree(series.FIXTURE, self.tmp / "package")
        path = package / "series.json"
        bundle = json.loads(path.read_bytes())
        method = bundle["manifest"]
        method["applicable_domain"] = {"gx.science_handoff/1": {"port_purposes": {"readings": "general_downstream"}}}
        method["outputs"] = [dict(name="selection.json", kind="file:series_statistic", required=True,
                                  nature="analysis", source_roles=["readings"], media_type="application/json")]
        path.write_text(json.dumps(bundle))
        (package / "measure.py").write_text(
            "import shutil, sys\nfrom pathlib import Path\n"
            "shutil.copyfile(sys.argv[1], Path(sys.argv[2]) / 'selection.json')\n"
        )
        case.enterContext(patch.object(series, "FIXTURE", package))
        self.conn = case.enterContext(closing(store.open_store(self.tmp / "gx.db")))
        self.assets = ArtifactService(self.conn)
        self.run_id, self.root = series.start_series_goal(case, self.conn, self.tmp)
        self.case.run = self.run_id
        # The first decision's visibility was frozen before any test settlement.
        call = bind_native_fixture(self.conn, self.run_id, self.tmp)
        opening = draft({**branch(), "budget_limits": {"job_submissions": 4, "cpu_seconds": 60}})
        self.branch = v6_decisions.adopt(self.conn, **call, decision=opening)["aliases"]["local:sample"]

    def dispatch(self, parent, name):
        v6_goal.record_observation(self.conn, self.run_id, parent, source="Cohort for comparison")
        v6_goal.ensure_task(self.conn, self.run_id)
        call = bind_native_fixture(self.conn, self.run_id, self.tmp)
        plan = draft(dict(op="add_node", branch=self.branch, node="local:" + name,
            capability=series.METHOD, inputs=[parent], parameters={}, depends_on=[], question="Inspect the selected cohort."))
        aliases = v6_decisions.adopt(self.conn, **call, decision=plan)["aliases"]
        node = aliases["local:" + name]
        state = graph.NamedOutputs.settle(self.case, [node], self.conn)[node]
        self.case.assertIn(state["status"], ("SUCCEEDED", "REUSED"))
        entry, = manifest.read_manifest(self.conn, state["job_id"])["admission"]["inputs"]
        self.case.assertEqual(entry["role"], "readings")
        self.case.assertEqual(self.assets.read_json(entry["artifact_ref"]), self.assets.read_json(state["result_ref"]))
        return entry["artifact_ref"], state["job_id"]

    def assessment(self, ref):
        return v62_sources.EvidenceQuery(self.conn, self.run_id, v62_sources.head_seq(self.conn),
                                         v621_policy.pinned(self.conn, self.run_id), "LEAD").source(ref)

    def withdraw(self, ref):
        data = self.assets.read_bytes(ref)
        sid = v62_sources.persist_index(self.conn, self.run_id, ref, self.assets.describe(ref)["sha256"],
            ref, "text", len(data), {}, v62_sources.document_index(data, "text"))
        self.conn.execute("UPDATE sources SET status='RETRACTED' WHERE source_id=?", (sid,))
