"""A pose observation's own frozen version must agree with its evaluation job."""
from copy import deepcopy
import unittest

from gx_core.artifacts import ArtifactService
from .test_track25_consensus_families import criteria
from . import test_track25_evaluation_roles as fixtures


class BoundPoseExport(unittest.TestCase):
    def test_pose_readings_use_their_own_frozen_criteria(self):
        fixture = fixtures.RoleEvidenceExport()
        self.addCleanup(fixture.doCleanups)
        study, work = fixture.study()
        rule = criteria(1, True, direct=False)
        old_rule = dict(deepcopy(rule), criteria_version="older")
        old_rule["dimensions"]["pose_preservation"]["max_pose_rmsd_angstrom"] = 4
        old = fixture.publish(study, "old.json", fixture.validate(old_rule), "gx_evaluation_criteria")
        fixture.criteria = fixture.publish(study, "current.json", fixture.validate(rule), "gx_evaluation_criteria")
        assets = ArtifactService(study.conn)
        pin = assets.describe(fixture.criteria)["sha256"]
        old_pin = assets.describe(old)["sha256"]
        cases = {"confirmed": [(pin, 1.3), (old_pin, 3.2)], "only_old": [(old_pin, 1.3)],
                 "own_high": [(pin, 3.2)], "own_pass": [(pin, 1.3)]}
        reports = {}
        for name, readings in cases.items():
            for index, (version, value) in enumerate(readings):
                record = fixture.row(name, f"{name}-{index}", "candidate_eval")
                record["evaluation_lineage"]["evaluation_criteria_sha256"] = version
                record["raw_measurements"]["complex_binder_pose_rmsd_angstrom"] = value
                if version == old_pin:
                    record["verdicts"] = {"overall_verdict": "PROMOTABLE", "pose_preservation_verdict": "PASS"}
                reports[f"{name}-{index}.json"] = fixture.cohort([record])
        refs = fixture.settle(study, "pose-job", "colabfold-af2-fold", reports)
        result, markdown = fixture.export(study, work)
        self.assertEqual(result["goal_status"], "CLOSED")
        expected = {"confirmed": "PROMOTABLE", "only_old": "UNASSESSED", "own_high": "UNMET", "own_pass": "PROMOTABLE"}
        rulings = {r["candidate"]: r["molecule_verdict"] for r in result["molecule_adjudications"]}
        self.assertEqual(rulings, expected)
        self.assertEqual(result["promotable_candidates"], ["confirmed", "own_pass"])
        for name, verdict in expected.items():
            self.assertTrue(any(line.startswith(f"| {name} |") and line.endswith(f"**{verdict}** |")
                                for line in markdown.splitlines()))
        rows = [r for r in result["evidence_table"]["rows"] if r["metric_id"] == "complex_binder_pose_rmsd_angstrom"]
        for name, readings in cases.items():
            sample = [row for row in rows if row["candidate"] == name]
            missing = [row for row in sample if row["value"] is None]
            self.assertEqual(len(missing), int(name == "only_old"))
            for index, (version, value) in enumerate(readings):
                ref = refs[f"{name}-{index}.json"]
                row, = [r for r in sample if r.get("source_artifact_ref") == ref]
                self.assertEqual(row["value"], value)
                if version != pin:
                    self.assertIs(row["affects_promotion"], False)
                    self.assertTrue(any(old_pin in reason and pin in reason for reason in row["adjudication_exclusion"]))
                    self.assertEqual(row["reported_metric_status"], "PASS")
                    self.assertTrue(any(ref + "#/candidates/0" in line and old_pin in line and "Source verdict PASS" in line
                                        and str(value) in line for line in markdown.splitlines()))
