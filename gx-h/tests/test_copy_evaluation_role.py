"""A transform is a new activity. Its mechanism does not set the next evaluation's role."""
import json
from pathlib import Path
import tempfile
import unittest

from gx_core.artifacts import ArtifactService
from gx_core.p0 import python_transform, upgrade_flags
from tests.test_resolved_project_closure import pair_coordinates
from tests.test_track25_consensus_families import criteria
from tests import test_track25_evaluation_roles as roles
from tests.test_phase1_commit1c import _run_real_job_settle
from tests.test_wave3_integrated_upgrade import _attach_run_flags, _open_fresh_study


class CopyEvaluationRole(unittest.TestCase):
    def test_original_copy_and_declared_reference_creation(self):
        fixture = roles.RoleEvidenceExport()
        self.addCleanup(fixture.doCleanups)
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = tmp / "coordinates.cif"
        source.write_text(pair_coordinates())
        study, work = _open_fresh_study(self, run_key="role", goal="Review each registered observation.",
                                       input_files=[{"role": "structure", "path": str(source)}])
        _attach_run_flags(study.conn, study.run_id, {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True})
        rule = fixture.publish(study, "frozen.json", fixture.validate(criteria(1, False, False)), "gx_evaluation_criteria")
        original, = study.materials
        assets = ArtifactService(study.conn)
        copied = study.call(study.lead, "gx_python_transform", {
            "inputs": [original], "output_filename": "relayed.cif",
            "code": "from pathlib import Path\nPath(OUTPUT_PATH).write_bytes(Path(INPUTS[0]['path']).read_bytes())",
        }, "relay")["artifact_ref"]
        self.assertNotEqual(original, copied)
        self.assertEqual(assets.describe(original)["sha256"], assets.describe(copied)["sha256"])
        self.assertEqual(python_transform.transform_record(study.conn, study.run_id, copied)["parent_artifact_refs"], [original])
        carrier = assets.publish_bytes(namespace=f"{study.run_id}/input", rel_path="coordinates.cif",
            kind="sequence_carrier", data=source.read_bytes(), media_type="chemical/x-cif", run_id=study.run_id)
        for name, ref, role in (("Original", original, None), ("Copy", copied, None),
                                ("Reference", copied, "reference_creation"), ("Carrier", carrier.artifact_ref, None)):
            row = fixture.row(name, "eval-" + name, role)
            inputs = [{"role": key, "artifact_ref": art, "sha256": assets.describe(art)["sha256"]}
                      for key, art in (("structure", ref), ("evaluation_criteria", rule))]
            job = _run_real_job_settle(study.conn, assets, run_id=study.run_id, job_id="job-"+name,
                capability_id="instrument", capability_version="1", admission_inputs=inputs,
                outputs_contract=[{"kind": "gx_candidate_cohort", "name": "results.json", "required": True}],
                staged_files={"results.json": json.dumps(fixture.cohort([row])).encode()})
            self.assertEqual(job["status"], "SUCCEEDED")
        result, _ = fixture.export(study, work)
        self.assertCountEqual(result["promotable_candidates"], ["Original", "Copy"])
        self.assertEqual({r["candidate"]: r["eval_role"] for r in result["evidence_table"]["evaluation_records"]},
                         {"Original": "candidate_eval", "Copy": "candidate_eval",
                          "Reference": "reference_creation", "Carrier": "reference_creation"})
