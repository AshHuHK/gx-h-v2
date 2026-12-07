"""Publish candidate cohorts, settle real jobs and check their formal closeout rows."""
import json
from pathlib import Path
import tempfile
import unittest

from gx_core.artifacts import ArtifactService
from gx_core.p0 import research_report, v6_jobs
from .test_track25_consensus_families import criteria
from . import test_track25_evaluation_roles as role_fixture
from .test_phase1_commit1c import _publish_file, _run_real_job_settle


class FrozenCohortReadings(unittest.TestCase):
    def setUp(self):
        self.f = role_fixture.RoleEvidenceExport()
        self.addCleanup(self.f.doCleanups)

    def freeze(self, study, rule):
        self.f.criteria = self.f.publish(study, "frozen.json", self.f.validate(rule), "gx_evaluation_criteria")

    def test_coverage_and_model_confidence_use_the_frozen_bounds(self):
        for confidence_min, coverage_min in ((0.8, 0.75), (0.75, 0.75), (0.15, 0.2)):
            with self.subTest(confidence=confidence_min, coverage=coverage_min):
                study, work = self.f.study()
                rule = criteria(1, False, False)
                rule["dimensions"]["site_contact"].update(required=True, min_hotspot_hits=1, min_hotspot_coverage=coverage_min)
                rule["confidence_gates"] = [{"metric": "iptm", "operator": "ge", "threshold": confidence_min,
                                             "scope": "complex", "required": True, "origin": "pi_specified"}]
                rule["confidence_gates"].append({"metric": "raw_diagnostic", "operator": "ge", "threshold": 0.8,
                                                 "scope": "all", "required": False, "origin": "researcher_explicit"})
                self.freeze(study, rule)
                rows = []
                for name, coverage, confidence in (("A", 0.25, 0.2), ("B", 0.9, 0.95)):
                    row = self.f.row(name, "evaluation-" + name, "candidate_eval")
                    row["scores"] = [{"metric": mid, "value": value, "capability": "instrument@25"}
                                     for mid, value in (("hotspot_hits", 2), ("hotspot_coverage", coverage),
                                                        ("unfrozen_diagnostic", 0.1))]
                    row["raw_measurements"].update(iptm=confidence, raw_diagnostic=0.1)
                    rows.append(row)
                self.f.settle(study, "cohort-job", "instrument", {"reading.json": self.f.cohort(rows)})
                decision = "Retain A as a research control."
                study.call(study.lead, "gx_close_run", {"conclusion": decision, "evidence_refs": study.materials[:1],
                           "unresolved": []}, "close")
                v6_jobs.advance(study.conn, study.run_id)
                paths = research_report.export(study.conn, study.run_id, work, {"test": True})
                result = json.loads(Path(paths["result"]).read_bytes())
                md = Path(paths["report"]).read_text()
                self.assertEqual(result["goal_status"], "CLOSED")
                self.assertIn(decision, md)
                table = result["evidence_table"]
                expected = "MET" if confidence_min < 0.2 else "UNMET"
                self.assertFalse(any(r["dimension"] == "interface_developability_ec4" for r in table["rows"]))
                self.assertEqual({r["candidate"]: r["molecule_verdict"] for r in result["molecule_adjudications"]},
                                 {"A": "PROMOTABLE" if expected == "MET" else "UNMET", "B": "PROMOTABLE"})
                for candidate in ("A", "B"):
                    readings = {r["metric_id"]: r for r in table["rows"] if r["candidate"] == candidate}
                    for mid, limit in (("iptm", confidence_min), ("hotspot_coverage", coverage_min)):
                        obs = readings[mid]
                        self.assertEqual((obs["status"], obs["threshold"], obs["criteria_source_ref"]),
                                         (expected if candidate == "A" else "MET", limit, self.f.criteria))
                        self.assertTrue(obs["source_pointer"].endswith("/iptm" if mid == "iptm" else "/value"))
                        self.assertIn(mid, md)
                    for diagnostic in ("raw_diagnostic", "unfrozen_diagnostic"):
                        self.assertEqual(readings[diagnostic]["status"], "OBSERVED_NO_THRESHOLD")

    def test_declared_model_families_and_weight_replicates(self):
        study, work = self.f.study()
        self.freeze(study, criteria(2, True, False))
        for index, (method, family, candidates) in enumerate((
            ("unrelated-wrapper", "fold_one", ("TWO", "REPEAT")),
            ("portable-cpu", "fold_two", ("TWO",)),
            ("auxiliary-boltz2-alphafold2", "fold_one", ("REPEAT",)),
            ("annotation-alphafold2", None, ("NO_FAMILY",)),
        )):
            rows = [self.f.row(c, f"evaluation-{index}-{c}", "candidate_eval") for c in candidates]
            doc = self.f.cohort(rows)
            if family:
                doc["produced_by"] = {"capability": method + "@25", "env_id": "control-plane-python",
                                      "model_identity": {"model_family": family, "weight_profile": "seed-" + str(index)}}
            self.f.settle(study, f"job-{index}", method, {"output.json": self.f.validate(doc)})
        result, md = self.f.export(study, work)
        by_candidate = {r["candidate"]: r for r in result["molecule_adjudications"]}
        for name, families, verdict in (("TWO", ["fold_one", "fold_two"], "PROMOTABLE"),
                                        ("REPEAT", ["fold_one"], "UNASSESSED"),
                                        ("NO_FAMILY", [], "UNASSESSED")):
            item = by_candidate[name]
            self.assertEqual((item["orthogonality"]["qualified_families"], item["molecule_verdict"]), (families, verdict))
            for family in families:
                self.assertIn(family, md)

    def test_external_input_filename_preserves_role(self):
        study, work = self.f.study()
        self.freeze(study, criteria(1, False, False))
        assets = ArtifactService(study.conn)
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = directory / "atoms"
        source.write_text("data_model\n_entry.id sample\n")
        rule = assets.describe(self.f.criteria)
        for name, fname in (("ONE", "acyl-carrier-protein.cif"), ("TWO", "sample.cif")):
            original = _publish_file(study.conn, assets, run_id=study.run_id, namespace=study.run_id,
                                     rel_path=fname, src=source, kind="mmcif_structure", origin="INGEST")
            doc = self.f.cohort([self.f.row(name, "eval-" + name)])
            job = _run_real_job_settle(study.conn, assets, run_id=study.run_id, job_id="job-" + name,
                capability_id="instrument", capability_version="1",
                admission_inputs=[{"role": role, "artifact_ref": artifact["artifact_ref"], "sha256": artifact["sha256"]}
                                  for role, artifact in (("structure", original), ("evaluation_criteria", rule))],
                outputs_contract=[{"kind": "gx_candidate_cohort", "name": "results.json", "required": True}],
                staged_files={"results.json": json.dumps(doc).encode()})
            self.assertEqual(job["status"], "SUCCEEDED")
        result, _ = self.f.export(study, work)
        records = result["evidence_table"]["evaluation_records"]
        self.assertEqual({r["candidate"]: r["eval_role"] for r in records},
                         {"ONE": "candidate_eval", "TWO": "candidate_eval"})
        self.assertEqual({r["candidate"]: r["molecule_verdict"] for r in result["molecule_adjudications"]},
                         {"ONE": "PROMOTABLE", "TWO": "PROMOTABLE"})
