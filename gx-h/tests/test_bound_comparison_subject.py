"""A comparison's subject is proved by the admitted originals even under new slot names."""
import hashlib
import json
from pathlib import Path
import unittest

from gx_core.artifacts import ArtifactService
from gx_core.p0 import consumption_gate, conversation_science
from tests import test_track25_evaluation_roles as roles
from tests.test_phase1_commit1c import _run_real_job_settle
from tests.test_resolved_project_closure import pair_coordinates


class BoundComparisonSubject(unittest.TestCase):
    def test_renamed_subject_and_parent_reach_the_same_closed_evidence_table(self):
        fixture = roles.RoleEvidenceExport()
        self.addCleanup(fixture.doCleanups)
        study, work = fixture.study()
        assets = ArtifactService(study.conn)
        coordinates = assets.publish_bytes(namespace=f"{study.run_id}/inputs", rel_path="sample.cif",
            kind="mmcif_structure", data=pair_coordinates().encode(), media_type="chemical/x-cif", run_id=study.run_id)
        parent = fixture.publish(study, "parent.json", fixture.cohort([fixture.row("Parent", "initial")]))
        for name, subject_role, parent_role, matched in (
            ("Known", "structure", "parent_cohort", coordinates.sha256),
            ("Renamed", "primary_structure", "parent_cohort", coordinates.sha256),
            ("BothRenamed", "subject", "population", coordinates.sha256),
            ("Unresolved", "other_port", "population", "0" * 64)):
            row = fixture.row(name, "review-" + name)
            row["evaluation_lineage"].update(parent_cohort_sha256=assets.describe(parent)["sha256"],
                parent_match_type="exact_structure_sha256", parent_match_evidence={"matched_sha256": matched})
            inputs = [{"role": role, "artifact_ref": ref, "sha256": assets.describe(ref)["sha256"]}
                      for role, ref in ((parent_role, parent), (subject_role, coordinates.artifact_ref),
                                        ("evaluation_criteria", fixture.criteria))]
            result = _run_real_job_settle(study.conn, assets, run_id=study.run_id, job_id="job-" + name,
                capability_id="independent-comparison", capability_version="1", admission_inputs=inputs,
                outputs_contract=[{"kind":"gx_candidate_cohort", "name":"evaluation.json", "required":True}],
                staged_files={"evaluation.json":json.dumps(fixture.cohort([row])).encode()})
            self.assertEqual(result["status"], "SUCCEEDED")
        report, markdown = fixture.export(study, work)
        self.assertEqual(report["goal_status"], "CLOSED")
        records = {r["candidate"]:r for r in report["evidence_table"]["evaluation_records"]}
        cursor = report["report_view"]["as_of_seq"]
        pi = conversation_science.project(study.conn, study.run_id, before_event=cursor)
        self.assertEqual(pi["evidence_table"]["evaluation_records"], report["evidence_table"]["evaluation_records"])
        for name, role in (("Known","candidate_eval"), ("Renamed","candidate_eval"), ("BothRenamed","candidate_eval"), ("Unresolved","UNKNOWN")):
            with self.subTest(candidate=name):
                self.assertEqual(records[name]["eval_role"], role)
                self.assertIn(name, markdown)
        self.assertEqual(records["Unresolved"]["role_assessment"], "EVALUATION_ROLE_UNPROVEN")
        self.assertFalse(records["Unresolved"]["affects_promotion"])

    def test_an_unspecified_port_usage_does_not_assign_a_structural_purpose(self):
        self.assertEqual(consumption_gate.resolve_port_purpose("new-instrument@1", manifest_doc={}),
                         (consumption_gate.PURPOSE_GENERAL, False))

    def test_coordinate_input_does_not_identify_unbound_1qys_evaluation_rows(self):
        fixture = roles.RoleEvidenceExport()
        self.addCleanup(fixture.doCleanups)
        study, work = fixture.study()
        assets = ArtifactService(study.conn)
        crystal = Path(__file__).parent / "fixtures/phase1_portable/1qys/1qys.cif"
        coordinates = assets.publish_bytes(namespace=f"{study.run_id}/inputs", rel_path="sample.cif",
            kind="mmcif_structure", data=crystal.read_bytes(), media_type="chemical/x-cif", run_id=study.run_id)
        inputs = [dict(role="pin", artifact_ref=coordinates.artifact_ref, sha256=coordinates.sha256)]
        rows = [dict(candidate_id=f"historical-{i}", sequence="G" * 50, chemistry="linear",
                     scores=[dict(metric="ddg_reu", value=-22.5, unit="REU", capability="review@1")])
                for i in range(8)]
        baseline = dict(fixture.row("BASE", "parent"), origin_kind="parent_skeleton")
        direct = dict(fixture.row("DIRECT", "direct"), structure=dict(artifact_ref=coordinates.artifact_ref,
                      sha256=coordinates.sha256, format="mmcif"))
        generated = pair_coordinates().encode()
        new = dict(fixture.row("NEW", "new"), structure=dict(path="design.cif", format="mmcif",
                   sha256=hashlib.sha256(generated).hexdigest()))
        unbound = dict(fixture.row("UNBOUND", "unbound"), structure=dict(sha256="0" * 64, format="mmcif"))
        identified = dict(fixture.row("NAMED", None), evaluation_id="own-evaluation")
        cohort = fixture.cohort(rows + [baseline, direct, new, unbound, identified])
        result = _run_real_job_settle(study.conn, assets, run_id=study.run_id, job_id="review",
            capability_id="review", capability_version="1", admission_inputs=inputs,
            outputs_contract=[dict(kind="gx_candidate_cohort", name="evaluation.json", required=True),
                              dict(kind="mmcif_structure", name="design.cif", required=True)],
            staged_files={"evaluation.json": json.dumps(cohort).encode(), "design.cif": generated})
        self.assertEqual(result["status"], "SUCCEEDED")
        report, _ = fixture.export(study, work)
        table = report["evidence_table"]
        unknown = [r for r in table["evaluation_records"] if r["candidate"] == "G" * 50]
        self.assertEqual(len(unknown), 8)
        self.assertEqual({(r["eval_role"], r["origin_kind"], r["affects_promotion"]) for r in unknown},
                         {("UNKNOWN", "UNKNOWN", False)})
        self.assertEqual([(r["value"], r["unit"]) for r in table["rows"] if r["metric_id"] == "ddg_reu"],
                         [(-22.5, "REU")] * 8)
        self.assertEqual({r["candidate"]: r["eval_role"] for r in table["evaluation_records"]
                          if r["candidate"] in ("DIRECT", "BASE", "NEW", "UNBOUND", "NAMED")},
                         {"DIRECT":"candidate_eval", "BASE":"parent_baseline", "NEW":"candidate_eval",
                          "UNBOUND":"UNKNOWN", "NAMED":"candidate_eval"})
        self.assertEqual(table["summary_facts"]["total_candidates"], 3)
        self.assertNotIn("G" * 50, report["promotable_candidates"])
