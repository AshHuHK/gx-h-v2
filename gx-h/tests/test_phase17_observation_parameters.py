"""Observation matching uses the physical parameters of the signed numerical worker."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest

from gx_core.artifacts import ArtifactService
from gx_core.errors import SchemaInvalid
from gx_core.p0 import harness_policy, manifest, v6_decisions, v6_goal, v6_native
from gx_core.p0.roots import Roots
from gx_core.persistence import store
from tests import test_phase17_equivalence as angles, test_v62_outputs as series
from tests.test_v6_decisions import draft


class ObservationParameters(unittest.TestCase):
    def start(self, *, seconds, converted_first):
        case = angles.Observable()
        self.addCleanup(case.doCleanups)
        work = case.tmp = Path(case.enterContext(tempfile.TemporaryDirectory()))
        case.db = case.enterContext(closing(store.open_store(work / "gx.db")))
        case.assets = ArtifactService(case.db)
        sample, fixed = work / "angle-base", work / "angle-new"
        gate = work / "release-sample"
        gate.touch()
        # No scope pointer on the parameterized method. Its sealed argv is the
        # evidence for the window, independent of the reader's optional scope.
        angles.instrument(sample, "sample", angles.angle(conditions={"window_s": {"param": "win"}}, scope=None),
                          gate=gate)
        angles.instrument(fixed, "independent", angles.angle(conditions={"window_s": {"const": seconds}}),
                          measured_window=seconds)
        declaration = sample / "gx_plugin.json"
        plugin = json.loads(declaration.read_bytes())
        plugin["extensions"].append(dict(id="time-reader", contract="goal_method", version="1.0"))
        declaration.write_text(json.dumps(plugin))
        wrapper = sample / "plugin.py"
        wrapper.write_text('def describe(cap):\n    return {"parameter_units": {"win": "s"}}\n'
                           + wrapper.read_text() + '    ctx.goal_methods.register("sample@1", describe=describe)\n')
        source = work / "conditions.json"
        source.write_text(json.dumps({"schema": "gx.research_conditions/1", "conditions": {
            "win": {"role": "factor", "required_value": 60, "unit": "min"}}}))
        case.run, case.raw = series.start_series_goal(
            case, case.db, work, readings={"readings": [1, 3, 5]}, extra_plugins=[sample, fixed],
            extra_files=[dict(role="conditions", path=str(source), media_type="application/json")],
            extra_spec={"harness_policy": harness_policy.VERSION,
                        "plugins": ["org.example.instrument-series@1.0.0", "org.example.angle-base@1.0.0",
                                    "org.example.angle-new@1.0.0"],
                        "capabilities": [series.METHOD, "sample@1", "independent@1", "report@1"]})
        v6_goal.record_observation(case.db, case.run, case.raw, source="instrument", acquisition=series.acquired("s1"))
        case.ids = {}
        case.roots = Roots(case.db, run_id=case.run, cwd=work)
        case.bind()
        files = json.loads(case.db.execute("SELECT inputs_json FROM runs").fetchone()[0])["files"]
        condition_ref, = [f["artifact_ref"] for f in files if f["role"] == "conditions"]
        branch = dict(op="open_branch", branch="local:sample", hypothesis="stable angle",
                      alternative="sensor drift", method_family="instrument",
                      discriminating_observation="mean angle", stop_condition="compare two estimators",
                      budget_limits={"job_submissions": 2, "cpu_seconds": 120})
        plan = draft(branch, self.method(case, "B", converted_first))
        plan["rationale"] = "Measure the average angle in the selected time window."
        plan["adopt_governing_versions"] = [
            dict(role="research_conditions", branch="local:sample", artifact_ref=condition_ref)]
        receipt = v6_native.call(case.roots, dict(case.call, callId="original", arguments={"decision": plan}))
        case.ids.update({k.removeprefix("local:"): v for k, v in receipt["aliases"].items()})
        case.settle("B")
        self.assertEqual(case.state("B")["status"], "SUCCEEDED")
        if converted_first:
            self.assert_converted(case, "B")
        case.reconsider()
        candidate = self.method(case, "C", not converted_first)
        candidate["equivalent_to"] = case.ids["B"]
        return case, candidate

    @staticmethod
    def method(case, name, converted):
        node = case.add(name, "sample@1" if converted else "independent@1", None)
        node["inputs"][0]["role"] = "signal" if converted else "series"
        node["parameters"] = {"win": 60} if converted else {"precision": "fp64"}
        return node

    def assert_converted(self, case, name):
        node = case.state(name)
        self.assertEqual(json.loads(node["spec_json"])["parameters"]["win"], 60)
        sealed = manifest.read_manifest(case.db, node["job_id"])
        self.assertEqual(sealed["admission"]["parameters"]["win"], 3600)
        self.assertEqual(case.assets.read_json(node["result_ref"])["window_s"], 3600)

    def assert_incompatible(self, *, converted_first):
        case, candidate = self.start(seconds=60, converted_first=converted_first)
        head = v6_decisions.head(case.db, case.run)
        with self.assertRaises(SchemaInvalid) as error:
            case.decide(candidate)
        self.assertEqual(error.exception.details["reason"], "observation_incompatible")
        self.assertEqual(error.exception.details["field"], "ops[0].equivalent_to")
        self.assertEqual(v6_decisions.head(case.db, case.run), head)
        self.assertEqual(case.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)

    def assert_confirmed(self, *, converted_first):
        case, candidate = self.start(seconds=3600, converted_first=converted_first)
        case.decide(candidate)
        case.settle("C")
        self.assertEqual(case.state("C")["status"], "SUCCEEDED")
        if not converted_first:
            self.assert_converted(case, "C")
        self.assertEqual(case.settlement("C")["observation_equivalence"]["status"], "confirmed")

    def test_completed_sixty_minutes_rejects_sixty_seconds(self):
        self.assert_incompatible(converted_first=True)

    def test_candidate_sixty_minutes_rejected_against_sixty_seconds(self):
        self.assert_incompatible(converted_first=False)

    def test_completed_sixty_minutes_matches_3600_seconds(self):
        self.assert_confirmed(converted_first=True)

    def test_candidate_sixty_minutes_dispatches_as_3600_seconds(self):
        self.assert_confirmed(converted_first=False)
