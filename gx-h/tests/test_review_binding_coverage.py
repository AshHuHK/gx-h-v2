"""A wet-lab reading covers only the candidate and target measured in the original."""
import json
from pathlib import Path
import unittest

from gx_core.artifacts import ArtifactService
from gx_core.errors import StaleRevision
from gx_core.p0 import evidence_audit_closeout, v62_outputs
from tests import test_track25_evaluation_roles as roles


class ScopedBindingCoverage(unittest.TestCase):
    cohort = roles.RoleEvidenceExport.cohort
    validate = roles.RoleEvidenceExport.validate
    study = roles.RoleEvidenceExport.study
    publish = roles.RoleEvidenceExport.publish
    settle = roles.RoleEvidenceExport.settle
    export = roles.RoleEvidenceExport.export

    def test_unmeasured_candidate_cannot_borrow_other_candidate_or_target(self):
        self.audited_export(complete=False)

    def test_independent_acquisition_updates_its_candidate_target_and_criteria(self):
        self.audited_export(complete=True)

    def audited_export(self, *, complete):
        study, work = self.study()
        assets = ArtifactService(study.conn)
        rule = assets.describe(self.criteria)["sha256"]
        target = assets.read_json(self.criteria)["target_spec_sha256"]
        cases = [roles.RoleEvidenceExport.row(self, name, f"eval-{name}", "candidate_eval") for name in ("A", "B")]
        self.settle(study, "gxj_candidates", "colabfold-af2-fold", {"cohort.json": self.cohort(cases)})

        def observe(name, value, target_sha, unit="nM"):
            score = {"metric": "kd_nm", "value": value, "unit": unit, "capability": "binding-assay@1",
                     "scope": {"criteria_sha256": rule, "target_spec_sha256": target_sha}}
            document = self.cohort([{"candidate_id": name, "canonical_entity_key": name,
                                     "chemistry":"linear", "eval_role":"candidate_eval", "scores": [score]}])
            sample = work / f"record-{name}-{value}.json"
            sample.write_text(json.dumps(document))
            descriptor = work / "acquisition.json"
            descriptor.write_text(json.dumps({"source": "offline instrument", "acquisition": sample.stem}))
            return v62_outputs.ingest_measurement(study.conn, study.run_id, source=sample.stem,
                scope="run", path=sample, metadata_path=descriptor, actor="operator")["artifact_ref"]

        def in_scope(table):
            return {r["candidate"]: (r["status"], r["value"], r["source_artifact_ref"])
                    for r in table["rows"] if r["dimension"] == "experimental_binding_kd"
                    and (r["target_spec_sha256"], r["criteria_sha256"]) == (target, rule)}

        b = observe("B", 4.8, target)
        wrong = observe("A", 3.1, "e" * 64)
        length = observe("A", 0.75, target, unit="nm")
        table = evidence_audit_closeout.build_evidence_table(study.conn, study.run_id)
        self.assertEqual(in_scope(table), {"A": ("UNASSESSED", None, None), "B": ("OBSERVED_NO_THRESHOLD", 4.8, b)})
        self.assertTrue(any(r.get("source_artifact_ref") == wrong for r in table["rows"]))
        self.assertFalse(any(r.get("source_artifact_ref") == length for r in table["rows"]
                             if r["dimension"] == "experimental_binding_kd"))
        a = observe("A", 2.6, target) if complete else None
        # The instrument posted readings after delivery of the original Lead brief.
        # Resume from the fresh, acknowledged context containing those readings.
        with self.assertRaises(StaleRevision) as old:
            self.export(study, work)
        self.assertEqual(old.exception.details["reason"], "close_context_changed")
        study.next_actor("run")
        result, markdown = self.export(study, work)
        self.assertEqual(in_scope(result["evidence_table"]), {
            "A": ("OBSERVED_NO_THRESHOLD", 2.6, a) if a else ("UNASSESSED", None, None),
            "B": ("OBSERVED_NO_THRESHOLD", 4.8, b)})
        for name, value, ref in (("A", 2.6, a), ("B", 4.8, b)):
            lines = [ln for ln in markdown.splitlines() if ln.startswith(f"| {name} | experimental_binding_kd")]
            if ref:
                self.assertTrue(any(ref in line and f"{value} nM" in line for line in lines), lines)
            else:
                self.assertTrue(any("UNASSESSED" in line for line in lines), lines)
