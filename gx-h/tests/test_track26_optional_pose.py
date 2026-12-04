"""Close controlled runs with identical evaluator output under different frozen pose rules."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from gx_core.artifacts import ArtifactService
from gx_core.p0 import evidence_audit_closeout, research_report, sci_verification, upgrade_flags, v6_jobs
from .test_phase1_commit1c import _run_real_job_settle
from .test_track25_consensus_families import cohort, criteria, ec3_report
from .test_wave3_integrated_upgrade import _attach_run_flags, _insert_published_json_artifact, _open_fresh_study


POSE = "complex_binder_pose_rmsd_angstrom"


class FrozenPoseTests(unittest.TestCase):
    def valid(self, obj):
        check = sci_verification.validate_science_io_document(obj)
        self.assertEqual(check["validator"], "jsonschema.Draft202012Validator")
        self.assertTrue(check["valid"], check["errors"])
        return obj

    def study(self, tag, required, *, include_failure=False, consensus=True, unobserved_site=False):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        note = tmp / "inventory.txt"
        note.write_text("Synthetic evaluator readings for a software test.")
        study, work = _open_fresh_study(self, run_key=tag, goal="Audit published pose observations.",
                                        input_files=[{"path": str(note), "role": "inventory"}])
        conn, run = study.conn, study.run_id
        _attach_run_flags(conn, run, {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True})
        assets = ArtifactService(conn)
        rule = criteria(1, consensus)
        rule["dimensions"]["pose_preservation"]["required"] = required
        if not include_failure:
            del rule["dimensions"]["inter_model_consensus"]["max_inter_model_rmsd_angstrom"]
        else:
            rule["dimensions"]["site_contact"].update(required=True, min_hotspot_hits=1)
        if unobserved_site:
            rule["dimensions"]["site_contact"].update(required=True, min_hotspot_hits=1)
        pin_ref = _insert_published_json_artifact(conn, run, filename="criteria.json", kind="gx_evaluation_criteria",
                                                  payload=self.valid(rule))
        pin = assets.describe(pin_ref)["sha256"]
        admission = [{"role": "evaluation_criteria", "artifact_ref": pin_ref, "sha256": pin}]
        models = {"alphafold2": {}}
        coordinate = b"ATOM      1  CA  GLY A   1       1.000   2.000   3.000  1.00 20.00           C\nEND\n"
        candidates = {"below": 1, "above": 3, "missing": None, "divergent": 1}
        if not include_failure:
            candidates.update(missing_score=None, missing_structure=None, missing_unbound=None, empty=None)
        else:
            candidates = {"other_failure": 3, "contradiction": 3, "site_failure": 3}
        for name, value in candidates.items():
            doc = cohort(name, 0, pin, "CONTRADICTED" if name == "contradiction" else "MET")
            # The instrument ran and measured a separate raw quantity even where it had no reference pose.
            doc["candidates"][0]["raw_measurements"] = {"mean_plddt": 80}
            if name in ("missing_score", "missing_structure", "missing_unbound", "empty"):
                entry = doc["candidates"][0]
                entry["raw_measurements"] = {}
                if name == "missing_score":
                    entry["scores"] = [{"metric": "other_observed_score", "value": 80, "capability": "alphafold2@1"}]
                if name in ("missing_structure", "missing_unbound"):
                    bound_sha = hashlib.sha256(coordinate).hexdigest() if name == "missing_structure" else "f" * 64
                    entry["structure"] = {"sha256": bound_sha, "format": "pdb"}
            if include_failure:
                doc["candidates"][0]["scores"] = [{"metric": "hotspot_hits", "value": int(name != "site_failure"),
                                                   "capability": "alphafold2@1"}]
            if value is not None:
                doc["candidates"][0]["raw_measurements"][POSE] = value
            models["alphafold2"][name + ".json"] = self.valid(doc)
        if not include_failure:
            second = cohort("divergent", 1, pin, "UNMET")
            models["boltz2"] = {"alternative.json": self.valid(second)}
        else:
            models["fixture-consensus-reader"] = {"failed-consensus.json": ec3_report("other_failure", pin, "UNMET")}
        for cap, docs in models.items():
            kind = "json_report" if cap == "fixture-consensus-reader" else "gx_candidate_cohort"
            job_id = "fixture-" + cap
            contracts = [{"name": name, "kind": kind, "required": True} for name in docs]
            staged = {name: json.dumps(doc).encode() for name, doc in docs.items()}
            if cap == "alphafold2" and not include_failure:
                staged["observed.pdb"] = coordinate
                contracts.append({"name": "observed.pdb", "kind": "pdb_structure", "required": True})
            settled = _run_real_job_settle(
                conn, assets, run_id=run, job_id=job_id, capability_id=cap, capability_version="1",
                admission_inputs=admission, outputs_contract=contracts, staged_files=staged,
            )
            self.assertEqual(settled["status"], "SUCCEEDED")
        study.call(study.lead, "gx_close_run", {"conclusion": tag, "evidence_refs": study.materials,
                   "unresolved": ["No experimental measurements."]}, "close")
        v6_jobs.advance(conn, run)
        paths = research_report.export(conn, run, work, {"test": tag})
        result = json.loads(Path(paths["result"]).read_bytes())
        self.assertEqual(result["goal_status"], "CLOSED")
        return result, Path(paths["report"]).read_text(), pin

    def test_three_readings_and_divergence_follow_the_bound_rule(self):
        for required in (True, False):
            with self.subTest(required=required):
                result, md, pin = self.study("pose-required" if required else "pose-optional", required)
                table = result["evidence_table"]
                self.assertEqual(table["molecule_adjudications"], result["molecule_adjudications"])
                names = ["below"] if required else ["above", "below", "divergent", "missing", "missing_score", "missing_structure"]
                self.assertEqual(result["promotable_candidates"], names)
                self.assertEqual(table["summary_facts"]["promotable_candidates"], names)
                self.assertEqual(table["summary_facts"]["divergent_candidates"], ["divergent"] if required else [])
                self.assertEqual(table["summary_facts"]["unmet_checks_count"], 2 if required else 0)
                self.assertEqual(table["summary_facts"]["overall_gate_status"],
                                 "DIVERGENT" if required else "UNMET_OR_UNASSESSED")
                by_name = {r["candidate"]: r for r in result["molecule_adjudications"]}
                for name, value, raw_status in (("above", 3, "UNMET"), ("below", 1, "MET"), ("missing", None, "UNASSESSED")):
                    readings = [r for r in table["rows"] if r["candidate"] == name and r["metric_id"] == POSE]
                    if required and value is None:
                        # A binding pose comparison now reports its missing measurement once.
                        missing, = readings
                        self.assertEqual((missing["value"], missing["threshold"], missing["criteria_sha256"]), (None, 2, pin))
                        self.assertEqual(missing["status"], "UNASSESSED")
                        self.assertEqual(by_name[name]["molecule_verdict"], "UNASSESSED")
                        continue
                    row, = readings
                    self.assertEqual((row["value"], row["threshold"], row["status"], row["criteria_sha256"]),
                                     (value, 2, raw_status, pin))
                    self.assertIs(row.get("affects_promotion", True), required)
                    atomic, = [r for r in table["evaluation_records"] if r["candidate"] == name]
                    metric, = [m for m in atomic["metrics"] if m["metric_id"] == POSE]
                    self.assertIs(metric.get("affects_promotion", True), required)
                    self.assertEqual(metric["status"], raw_status)
                    adjudication = by_name[name]
                    expected = raw_status if required and raw_status != "MET" else "PROMOTABLE"
                    self.assertEqual(adjudication["molecule_verdict"], expected)
                    md_row = next(line for line in md.splitlines() if line.startswith(f"| {name} |") and POSE in line)
                    self.assertIn("<= 2.0 angstrom", md_row)
                    self.assertIn(row["source_artifact_ref"], md_row)
                    self.assertIn(raw_status, md_row)
                    self.assertEqual("reference only" in md_row, not required)
                if not required:
                    chinese = evidence_audit_closeout.render_evidence_table_markdown(table, zh=True)
                    above = next(line for line in chinese.splitlines() if line.startswith("| above |") and POSE in line)
                    self.assertIn("3 angstrom", above)
                    self.assertIn("<= 2.0 angstrom（仅供参考）", above)
                    self.assertEqual(by_name["missing_structure"]["orthogonality"]["qualified_families"], ["alphafold2"])
                    for name in ("empty", "missing_unbound"):
                        self.assertEqual(by_name[name]["orthogonality"]["qualified_families"], [])
                        self.assertEqual(by_name[name]["molecule_verdict"], "UNASSESSED")
                    self.assertNotIn("UNMET: above", result["grounded_presentation"]["summary"])

    def test_optional_pose_preserves_independent_failure_and_contradiction(self):
        result, md, _ = self.study("pose-negative-controls", False, include_failure=True)
        table = result["evidence_table"]
        records = {r["candidate"]: r for r in result["molecule_adjudications"]}
        self.assertEqual(records["other_failure"]["molecule_verdict"], "UNMET")
        self.assertEqual(records["contradiction"]["molecule_verdict"], "CONTRADICTED")
        self.assertEqual(records["site_failure"]["molecule_verdict"], "UNMET")
        self.assertEqual(table["summary_facts"]["unmet_checks_count"], 2)
        self.assertEqual(table["summary_facts"]["contradicted_checks_count"], 1)
        self.assertEqual(table["summary_facts"]["overall_gate_status"], "CONTRADICTED")
        self.assertIn("coordinate_verification_contradiction", md)
        self.assertIn("direct_inter_model_ligand_rmsd_angstrom", md)

    def test_qualified_family_alone_cannot_establish_other_binding_criteria(self):
        result, _, _ = self.study("pose-unobserved-site", False, unobserved_site=True)
        adjudications = {r["candidate"]: r for r in result["molecule_adjudications"]}
        self.assertEqual(adjudications["above"]["orthogonality"]["qualified_families"], ["alphafold2"])
        self.assertEqual(adjudications["above"]["molecule_verdict"], "UNASSESSED")
        self.assertEqual(result["promotable_candidates"], [])

    def test_optional_pose_alone_is_insufficient(self):
        result, _, _ = self.study("pose-reference-only", False, consensus=False)
        self.assertEqual(result["promotable_candidates"], [])
        facts = result["evidence_table"]["summary_facts"]
        self.assertFalse(facts["has_unmet"])
        self.assertFalse(facts["has_molecular_promotion_criteria"])
        self.assertEqual(facts["overall_gate_status"], "NON_MOLECULAR_TASK")

    def test_implicit_historical_pose_cutoff_remains_binding(self):
        parsed = evidence_audit_closeout._parse_criteria_doc({"dimensions": {"pose": {"max_rmsd_angstrom": 2}}})
        self.assertEqual(parsed["pose_rmsd_max_angstrom"], 2)
        self.assertTrue(parsed.get("pose_required", True))
        legacy_false = evidence_audit_closeout._parse_criteria_doc(
            {"dimensions": {"pose": {"required": False, "max_rmsd_angstrom": 2}}}
        )
        self.assertTrue(legacy_false.get("pose_required", True))
