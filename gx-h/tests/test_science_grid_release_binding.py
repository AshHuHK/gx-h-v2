"""Exercise pinned workflow admission and custody through the released grid code."""
import json
import tempfile
import unittest
from pathlib import Path

from gx_core.artifacts import ArtifactService
from gx_core.orchestration import seams, service
from gx_core.p0 import science, v62_sources
from gx_core.persistence import records, store


class ScienceGridReleaseBinding(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.conn = store.open_store(Path(directory.name) / "gx.db")
        self.addCleanup(self.conn.close)

    def test_admission_checks_each_workflow_and_its_own_compatibility_hooks(self):
        workflows = seams.shipped_pins("workflows")
        hooks = seams.shipped_pins("workflow_compat_hooks")
        for version in ("1", "2", "3"):
            with self.subTest(version=version):
                ref = "science_grid@" + version
                name, admitted_version, flow, admission = service._admit_workflow(
                    self.conn, {"id": "science_grid", "version": version})
                self.assertEqual((name, admitted_version, flow.digest(), admission["admission"]),
                                 ("science_grid", version, workflows[ref], "SHIPPED"))
                if ref in hooks:
                    self.assertEqual(flow.hooks.digest(), hooks[ref])

    def test_builtin_control_and_evaluation_keep_individual_custody(self):
        run_id = records.create_run(self.conn, objective="Test the cutoff", project_ref="controls",
                                    actor="backend", workflow_id="science_grid", workflow_version="1")
        frozen = science.freeze_spec(self.conn, run_id, {"threshold": -0.25})
        cases = self.conn.execute("SELECT case_id,artifact_refs_json FROM eval_cases "
                                  "WHERE eval_spec_id=? AND version=?", (frozen["id"], frozen["version"])).fetchall()
        self.assertEqual(len(cases), 3)
        query = v62_sources.EvidenceQuery.current(self.conn, run_id, "lead")
        for case_id, refs in cases:
            control, evaluation = json.loads(refs)
            verdict = query.source(evaluation)
            self.assertEqual((verdict.status, verdict.reason_code), ("ELIGIBLE", "VERIFIED_ORIGIN"))
            derived, source = verdict.provenance_basis["lineage"]
            self.assertEqual((derived["source_role"], derived["activity_id"], derived["parents"]),
                             ("derived_evaluation", case_id, [control]))
            self.assertEqual((source["artifact_ref"], source["kind"], source["source_role"]),
                             (control, "PRIMARY_ACQUIRED", "synthetic_control"))

        # A score report naming the right input instance with the wrong digest cannot inherit it.
        assets = ArtifactService(self.conn)
        mismatched = dict(assets.read_json(evaluation), input_sha256="0" * 64)
        broken = assets.publish_bytes(run_id=run_id, namespace=f"{run_id}/science/evaluations",
                                     rel_path="mismatched.json", kind="score_evaluation",
                                     media_type="application/json", data=json.dumps(mismatched)).artifact_ref
        verdict = v62_sources.EvidenceQuery.current(self.conn, run_id, "lead").source(broken)
        self.assertEqual((verdict.status, verdict.reason_code), ("UNKNOWN", "ORIGIN_UNPROVEN"))
