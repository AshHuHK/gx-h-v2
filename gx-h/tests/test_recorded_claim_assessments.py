"""A job's required claims are assessed once, when it settles, and the answer is sealed with the job.

A job never fails to settle because its claims cannot be assessed. What is not sealed is assessed where it is read,
by the same function.
"""
import hashlib
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from gx_core.p0 import design_charter, upgrade_flags, v62_outputs, v6_decisions, v6_goal
from gx_core.persistence import store
from tests import test_v62_outputs as series
from tests import test_v6_named_ports as named_ports
from tests.test_v6_decisions import bind_native_fixture, branch, draft
from tests.test_wave3_integrated_upgrade import _attach_run_flags

RULE = {"metric_id": "value", "output_name": "mean.json", "operator": ">=", "threshold": 3}
WRITE_MEAN = '(output_dir / "mean.json").write_text(json.dumps(analysis))'


class RecordedClaimAssessments(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(closing(store.open_store(self.work / "gx.db")))

    def start(self, write_mean=WRITE_MEAN):
        package = shutil.copytree(series.FIXTURE, self.work / "package")
        script = package / "measure.py"
        self.assertIn(WRITE_MEAN, script.read_text())
        script.write_text(script.read_text().replace(WRITE_MEAN, write_mean))
        plugin = package / "gx_plugin.json"
        descriptor = json.loads(plugin.read_bytes())
        descriptor["extensions"].append({"id": "contract", "contract": "goal_method", "version": "1.0"})
        plugin.write_text(json.dumps(descriptor))
        contract = {"version": "fixture.instrument/1", "required_claims": {"instrument_mean": RULE}}
        (package / "plugin.py").write_text(
            f"def contract(capability):\n    return {contract!r}\n"
            'def register(ctx):\n    ctx.capabilities.add_manifest("series.json")\n'
            f'    ctx.goal_methods.register("{series.METHOD}", science_contract=contract)\n')
        self.enterContext(patch.object(series, "FIXTURE", package))
        (self.work / "release").mkdir()
        (self.work / "release/contracts").symlink_to(Path(series.__file__).resolve().parents[1] / "contracts")
        self.run, self.source = series.start_series_goal(self, self.db, self.work)
        _attach_run_flags(self.db, self.run, {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True})

    def measure(self):
        node = dict(op="add_node", node="local:mean", branch="local:b", capability=series.METHOD,
                    inputs=[self.source], parameters={}, depends_on=[], question="Measure this archived series.")
        operations = [{**branch("b"), "budget_limits": {"cpu_seconds": 60, "job_submissions": 3}}, node]
        v6_goal.ensure_task(self.db, self.run)
        result = v6_decisions.adopt(self.db, **bind_native_fixture(self.db, self.run, self.work),
                                    decision=draft(*operations))
        nid = result["aliases"]["local:mean"]
        return dict(named_ports.NamedOutputs.settle(self, [nid], self.db)[nid])

    def sealed(self, job):
        """The scientific settlement sealed in the job's terminal transition, or None."""
        sealed, = self.db.execute("""SELECT json_extract(payload_json, '$.scientific_settlement') FROM events
            WHERE kind='job.transition' AND subject_id=? AND new_state='SUCCEEDED'""", (job,)).fetchall()
        return json.loads(sealed[0]) if sealed[0] else None

    def read(self, job):
        """The job's claim rows as every reader of a run's settlements gets them (the research brief and the closeout
        read them through settlement_view), as (job, dimension, status, missing reasons)."""
        cursor, = self.db.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (self.run,)).fetchone()
        return [(s["job_id"], r["dimension"], r["status"], r.get("missing_reasons"))
                for s in design_charter.settlement_view(self.db, self.run, cursor, job_ids=[job])
                for r in s.get("required_claim_assessments", ())]

    def test_output_nested_deeper_than_its_reader_reads_is_sealed_as_an_unreadable_endpoint(self):
        depth = sys.getrecursionlimit() + 100
        self.assertRaises(RecursionError, json.loads, "[" * depth + "]" * depth)
        self.start('(output_dir / "mean.json").write_text(json.dumps(analysis)[:-1] + \', "detail": \''
                   f' + "[" * {depth} + "]" * {depth} + "}}")')
        job = self.measure()
        self.assertEqual(job["status"], "SUCCEEDED")
        # Like an output that is not JSON at all: the endpoint cannot be read.
        unreadable = [(job["job_id"], "instrument_mean", "UNASSESSED", ["scoped_endpoint_unavailable"])]
        self.assertEqual([(job["job_id"], r["dimension"], r["status"], r.get("missing_reasons"))
                          for r in self.sealed(job["job_id"])["required_claim_assessments"]], unreadable)
        self.assertEqual(self.read(job["job_id"]), unreadable)

    def test_job_whose_claims_cannot_be_assessed_settles_and_they_are_assessed_where_they_are_read(self):
        self.start()
        with patch.object(v62_outputs, "assess_required_claims", side_effect=RuntimeError("cannot be assessed")):
            job = self.measure()
        self.assertEqual(job["status"], "SUCCEEDED")
        self.assertNotIn("required_claim_assessments", self.sealed(job["job_id"]) or {})
        # The readings are 1, 3 and 5: their mean meets the threshold of 3.
        self.assertEqual(self.read(job["job_id"]), [(job["job_id"], "instrument_mean", "MET", None)])


class UnreadableCohort(unittest.TestCase):
    """A claim scoped to one conformer finds its subject in the job's cohort, read by the same reader."""

    def test_cohort_nested_deeper_than_its_reader_reads_leaves_the_claim_unassessed_and_unresolved(self):
        depth = sys.getrecursionlimit() + 100
        cohort = ('{"candidates": ' + "[" * depth + "]" * depth + "}").encode()
        self.assertRaises(RecursionError, json.loads, cohort)
        rule = {"metric_id": "pose_rmsd", "output_name": "evaluation.json", "operator": "<=", "threshold": 2}
        binding = {"binding_id": "pose", "reader": "output", "scope": {}, "scope_type": "conformer",
                   "cohort_outputs": ["evaluation.json"]}
        admission = {"job_id": "job", "capability": {"id": "review", "version": "1"}, "inputs": [],
                     "output_declarations": [{"name": "evaluation.json", "kind": "file:gx_candidate_cohort"}],
                     "science_contract": {"required_claims": {"pose": rule}, "claim_bindings": {"pose": binding}}}
        output = {"output_name": "evaluation.json", "declaration_name": "evaluation.json",
                  "sha256": hashlib.sha256(cohort).hexdigest()}
        row, = v62_outputs.assess_required_claims(admission, [(output, "application/json", lambda: cohort)])
        self.assertEqual((row["status"], row["missing_reasons"], row["bound_evaluations"]),
                         ("UNASSESSED", ["scoped_endpoint_unavailable", "candidate_scope_unresolved"], []))


if __name__ == "__main__":
    unittest.main()
