"""A scoped criteria document is proven by what its freezing job recorded, not by the name of that job's method."""
import hashlib
import json
import unittest
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.jobs.service import JobService
from gx_core.p0 import evidence_audit_closeout, manifest
from .test_phase1_commit1c import _run_real_job_settle
from .test_track25_consensus_families import criteria

SCOPED_BASIS = "pre_frozen:conformer_scoped_unanimous"


class FreezeByRecordedFacts(unittest.TestCase):
    def ruling(self, freeze_method, *, publishes_target, admits=None):
        """Freeze criteria in one job, generate two conformers without binding the criteria, and assess them."""
        from .test_track25_evaluation_roles import RoleEvidenceExport
        fixture = RoleEvidenceExport()
        self.addCleanup(fixture.doCleanups)
        study, _ = fixture.study()
        assets = ArtifactService(study.conn)
        subject = "gauge-pair"

        def pin(role, ref):
            meta = assets.describe(ref)
            return {"role": role, "artifact_ref": ref, "sha256": meta["sha256"], "bytes": meta["bytes"]}

        def ingest(role, name, kind, doc):
            return pin(role, fixture.publish(study, name, fixture.validate(doc), kind))

        def settle(job, method, inputs, outputs):
            files = {name: (json.dumps(data).encode() if isinstance(data, dict) else data)
                     for name, (_, data) in outputs.items()}
            real_settle = JobService._settle

            def send_runner_receipt(service, row, outcome):
                receipts = [{"path": name, "sha256": hashlib.sha256(data).hexdigest()} for name, data in files.items()]
                return real_settle(service, row, {**outcome, "files": receipts})

            with patch.object(JobService, "_settle", send_runner_receipt):
                result = _run_real_job_settle(study.conn, assets, run_id=study.run_id, job_id=job,
                    capability_id=method, capability_version="27", admission_inputs=inputs,
                    outputs_contract=[{"name": name, "kind": kind, "required": True} for name, (kind, _) in outputs.items()],
                    staged_files=files)
            self.assertEqual(result["status"], "SUCCEEDED", dict(result))
            return {o["output_name"]: o["artifact_ref"] for o in manifest.read_manifest(study.conn, job)["completion"]["outputs"]}

        target_doc = {"schema": "gx.target_spec/2", "target_id": "TEST", "entities": [{"chain": "A", "role": "target"}],
                      "hotspot_origin": "pi_specified"}
        target_bytes = json.dumps(fixture.validate(target_doc)).encode()
        target = None if publishes_target else ingest("target_spec", "target-spec.json", "gx_target_spec", target_doc)
        rule = dict(criteria(1, False, False), target_id="TEST", divergence_adjudication_policy="conformer_scoped_unanimous",
                    target_spec_sha256=target["sha256"] if target else hashlib.sha256(target_bytes).hexdigest())
        rule["dimensions"]["site_contact"].update(required=True, min_hotspot_hits=1)
        freeze_inputs = []
        if admits == "other":
            freeze_inputs.append(ingest("target_spec", "other-target.json", "gx_target_spec", dict(target_doc, target_id="OTHER")))
        elif admits == "same":
            freeze_inputs.append(target)
        outputs = {"criteria.json": ("gx_evaluation_criteria", fixture.validate(rule))}
        if publishes_target:
            outputs["target-spec.json"] = ("gx_target_spec", target_bytes)
        frozen_refs = settle("freeze", freeze_method, freeze_inputs, outputs)
        frozen = pin("evaluation_criteria", frozen_refs["criteria.json"])
        target = target or pin("target_spec", frozen_refs["target-spec.json"])
        self.assertEqual(target["sha256"], rule["target_spec_sha256"])

        coords = {member: (f"ATOM      1  CA  GLY A   1       {index}.000   2.000   3.000  1.00 20.00           C\nEND\n").encode()
                  for index, member in enumerate(("A", "B"), 1)}
        digest = {m: hashlib.sha256(data).hexdigest() for m, data in coords.items()}
        parents = []
        for m in coords:
            eid = "source-" + m
            parents.append({"candidate_id": subject, "canonical_entity_key": subject, "chemistry": "linear",
                "member_id": m, "evaluation_id": eid, "eval_role": "parent_baseline",
                "structure": {"format": "pdb", "sha256": digest[m]},
                "evaluation_lineage": {"evaluation_id": eid, "stage": "generation", "member_id": m,
                                       "raw_structure_sha256": digest[m], "canonical_entity_key": subject}})
        # The generator binds the target only: the criteria it ran under are proven by the freeze, or not at all.
        generated = settle("generate", "macrocycle-boltzgen-generate", [target],
            {"parent.json": ("gx_candidate_cohort", fixture.cohort(parents)),
             **{m + ".pdb": ("pdb_structure", data) for m, data in coords.items()}})
        parent = pin("parent_cohort", generated["parent.json"])

        def assessment(job, method, member, support):
            coordinate = pin("structure", generated[member + ".pdb"])
            model = ("REMARK  source " + job + "\n").encode() + coords[member]
            row = fixture.row(subject, job, "candidate_eval")
            row["member_id"] = member
            row["structure"] = {"format": "pdb", "sha256": hashlib.sha256(model).hexdigest()}
            row["raw_measurements"] = {"complex_binder_pose_rmsd_angstrom": 1.0 if support else 4.0}
            row["scores"] = [{"metric": "hotspot_hits", "value": 2 if support else 0, "capability": method + "@27"}]
            row["verdicts"] = {"overall_verdict": "PROMOTABLE" if support else "REJECTED", "passed_all": support}
            row["evaluation_lineage"].update(member_id=member, canonical_entity_key=subject,
                input_structure_sha256=digest[member], conformer_structure_sha256=digest[member],
                parent_cohort_artifact_ref=parent["artifact_ref"], parent_cohort_sha256=parent["sha256"],
                target_spec_sha256=target["sha256"], evaluation_criteria_sha256=frozen["sha256"],
                parent_match_type="exact_structure_sha256", parent_match_evidence={"member_id": member,
                    "matched_sha256": digest[member], "canonical_entity_key": subject, "parent_evaluation_id": "source-" + member})
            settle(job, method, [target, frozen, coordinate, parent],
                   {"assessment.json": ("gx_candidate_cohort", fixture.cohort([row])), "model.pdb": ("pdb_structure", model)})

        assessment("read-a1", "af2-macrocycle-cofold-eval", "A", True)
        assessment("read-a2", "macrocycle-boltz2-cofold-eval", "A", True)
        assessment("read-b1", "macrocycle-boltz2-cofold-eval", "B", False)
        ruling, = evidence_audit_closeout.build_evidence_table(study.conn, study.run_id)["molecule_adjudications"]
        return ruling, digest

    def test_a_freeze_that_published_the_target_and_the_criteria_proves_the_scope_whatever_its_name(self):
        ruling, digest = self.ruling("scope-freeze-next", publishes_target=True)
        self.assertEqual((ruling["molecule_verdict"], ruling.get("adjudication_basis")), ("PROMOTABLE", SCOPED_BASIS))
        self.assertEqual(ruling["promoted_conformers"], [{"member_id": "A", "conformer_structure_sha256": digest["A"]}])

    def test_a_freeze_that_admitted_exactly_this_target_proves_the_scope_whatever_its_name(self):
        ruling, digest = self.ruling("scope-freeze-next", publishes_target=False, admits="same")
        self.assertEqual((ruling["molecule_verdict"], ruling.get("adjudication_basis")), ("PROMOTABLE", SCOPED_BASIS))
        self.assertEqual(ruling["promoted_conformers"], [{"member_id": "A", "conformer_structure_sha256": digest["A"]}])

    def test_a_freeze_that_admitted_another_target_proves_nothing(self):
        ruling, _ = self.ruling("scope-freeze-next", publishes_target=False, admits="other")
        self.assertNotEqual(ruling.get("adjudication_basis"), SCOPED_BASIS)
        self.assertNotEqual(ruling["molecule_verdict"], "PROMOTABLE")
        self.assertFalse(ruling.get("promoted_conformers"))

    def test_the_installed_freezes_prove_the_scope_as_before(self):
        for method, form in (("macrocycle-target-prep", dict(publishes_target=True)),
                             ("eval-macrocycle-profile-freeze", dict(publishes_target=False, admits="same"))):
            with self.subTest(method=method):
                ruling, digest = self.ruling(method, **form)
                self.assertEqual((ruling["molecule_verdict"], ruling["adjudication_basis"]), ("PROMOTABLE", SCOPED_BASIS))
                self.assertEqual(ruling["promoted_conformers"],
                                 [{"member_id": "A", "conformer_structure_sha256": digest["A"]}])


if __name__ == "__main__":
    unittest.main()
