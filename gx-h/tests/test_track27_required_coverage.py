"""A formal closeout must prove each required comparison for the evaluated conformer."""
import hashlib
import json
from pathlib import Path
import unittest

from gx_core.artifacts import ArtifactService
from .test_phase1_commit1c import _run_real_job_settle
from .test_track25_consensus_families import criteria, ec3_report
from . import test_track25_evaluation_roles as fixtures


SITE = "effective_hotspot_hits"
POSE = "complex_binder_pose_rmsd_angstrom"


class RequiredCoverageTests(unittest.TestCase):
    def study(self, policy, *, site_required=True, pose_required=True, direct=False):
        fixture = fixtures.RoleEvidenceExport()
        self.addCleanup(fixture.doCleanups)
        study, work = fixture.study()
        comp = criteria(1, True)
        comp["target_id"] = "TEST"
        comp["divergence_adjudication_policy"] = policy
        comp["dimensions"]["site_contact"].update(required=site_required, min_hotspot_hits=1.0 if direct else 1)
        comp["dimensions"]["pose_preservation"]["required"] = pose_required
        if not direct:
            del comp["dimensions"]["inter_model_consensus"]["max_inter_model_rmsd_angstrom"]
        fixture.criteria = fixture.publish(study, "scope.json", fixture.validate(comp), "gx_evaluation_criteria")
        assets = ArtifactService(study.conn)
        pin = assets.describe(fixture.criteria)["sha256"]
        coordinates = {i: (f"ATOM      1  CA  GLY A   1       {i}.000   2.000   3.000  1.00 20.00           C\nEND\n").encode()
                       for i in (1, 2)}
        # Two independent job results for the same coordinate can complete one another.
        # Distinct coordinates and unsupported identical coordinate declarations cannot.
        cases = {
            "missing": [(1, 1, None)], "zero": [(1, 1, 0)], "two": [(1, 1, 2)], "no_pose": [(1, None, 2)],
            "split_missing": [(1, None, 2), (2, 1, None)], "split_failing": [(1, 3, 2), (2, 1, 0)],
            "same": [(1, None, 2), (1, 1, None)], "claimed_same": [(0, None, 2), (0, 1, None)],
            "missing_twice": [(1, 1, None), (2, 1, None)],
        }
        if direct:
            cases = {name: [(1, 3, hits), (2, 3, hits)] for name, hits in
                     (("missing", None), ("zero", 0), ("two", 2))}
        for index, cap in enumerate(("colabfold-af2-fold", "boltz2-fold")):
            rows = []
            for subject, specimens in cases.items():
                if index >= len(specimens):
                    continue
                coord, pose, hits = specimens[index]
                row = fixture.row(subject, subject + "-" + str(index), "candidate_eval")
                row["structure"] = {"format": "pdb", "sha256": hashlib.sha256(coordinates[coord]).hexdigest() if coord else "f" * 64}
                row["raw_measurements"] = {"mean_plddt": 80}
                if pose is not None:
                    row["raw_measurements"][POSE] = pose
                if hits is not None:
                    row["scores"] = [{"metric": "hotspot_hits", "value": hits, "capability": cap + "@1"}]
                rows.append(row)
            docs = {"cohort.json": json.dumps(fixture.cohort(rows)).encode(),
                    **{f"coordinate-{key}.pdb": data for key, data in coordinates.items()}}
            outputs = [{"name": name, "kind": "gx_candidate_cohort" if name.endswith(".json") else "pdb_structure",
                        "required": True} for name in docs]
            settled = _run_real_job_settle(study.conn, assets, run_id=study.run_id, job_id=cap, capability_id=cap,
                capability_version="1", admission_inputs=[{"role":"evaluation_criteria","artifact_ref":fixture.criteria,"sha256":pin}],
                outputs_contract=outputs, staged_files=docs)
            self.assertEqual(settled["status"], "SUCCEEDED")
        if direct:
            docs = {name + "-direct.json": ec3_report(name,pin,"MET") for name in cases}
            for doc in docs.values():
                doc["molecules"][0].update(direct_inter_model_ligand_rmsd_angstrom=1.0,
                                           primary_structure_sha256=hashlib.sha256(coordinates[1]).hexdigest(),
                                           secondary_structure_sha256=hashlib.sha256(coordinates[2]).hexdigest())
            settled = _run_real_job_settle(study.conn, assets, run_id=study.run_id, job_id="direct", capability_id="instrument-ec3",
                capability_version="1", admission_inputs=[{"role":"evaluation_criteria","artifact_ref":fixture.criteria,"sha256":pin}],
                outputs_contract=[{"name":k,"kind":"json_report","required":True} for k in docs],
                staged_files={name:json.dumps(doc).encode() for name,doc in docs.items()})
            self.assertEqual(settled["status"], "SUCCEEDED")
        result, md = fixture.export(study, work)
        return result, md, pin

    def test_required_site_and_pose_under_both_policies(self):
        for policy in ("unanimous_pass", "conformer_scoped_unanimous"):
            with self.subTest(policy=policy):
                result, md, pin = self.study(policy)
                table = result["evidence_table"]
                self.assertEqual(result["molecule_adjudications"], table["molecule_adjudications"])
                records = {r["candidate"]: r["molecule_verdict"] for r in table["molecule_adjudications"]}
                self.assertEqual(records, {"missing":"UNASSESSED", "zero":"UNMET", "two":"PROMOTABLE", "no_pose":"UNASSESSED",
                    "split_missing":"UNASSESSED", "split_failing":"UNMET", "same":"PROMOTABLE", "claimed_same":"UNASSESSED",
                    "missing_twice":"UNASSESSED"})
                self.assertEqual(result["promotable_candidates"], ["same","two"])
                for candidate, mid, limit in (("missing", SITE, 1), ("missing_twice", SITE, 1), ("no_pose", POSE, 2)):
                    raw, = [r for r in table["rows"] if r["candidate"] == candidate and r["metric_id"] == mid]
                    self.assertEqual((raw["value"],raw["status"],raw["threshold"],raw["criteria_sha256"]),
                                     (None, "UNASSESSED", limit, pin))
                    self.assertTrue(any(candidate in line and mid in line and "UNASSESSED" in line for line in md.splitlines()))
                actual, = [r for r in table["rows"] if r["candidate"] == "zero" and r["metric_id"] == "hotspot_hits"]
                self.assertEqual((actual["value"],actual["threshold"],actual["status"]),(0,1,"UNMET"))

    def test_required_site_does_not_depend_on_pose_switch(self):
        result, _, _ = self.study("unanimous_pass", pose_required=False, direct=True)
        direct_rows = [r for r in result["evidence_table"]["rows"] if r["metric_id"] == "direct_inter_model_ligand_rmsd_angstrom"]
        self.assertEqual([r["status"] for r in direct_rows], ["MET"] * 3)
        by_name = {r["candidate"]: r["molecule_verdict"] for r in result["molecule_adjudications"]}
        self.assertEqual((by_name["missing"],by_name["zero"],by_name["two"]), ("UNASSESSED","UNMET","PROMOTABLE"))

    def test_optional_site_creates_no_mandatory_placeholder(self):
        result, _, _ = self.study("unanimous_pass", site_required=False)
        by_name = {r["candidate"]: r["molecule_verdict"] for r in result["molecule_adjudications"]}
        self.assertEqual(by_name["missing"], "PROMOTABLE")
        self.assertFalse(any(r["metric_id"] == SITE and r["value"] is None for r in result["evidence_table"]["rows"]))
