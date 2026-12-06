"""Publish controlled model records, close their run and check both formal exports."""
import json
from pathlib import Path
import tempfile
import unittest

from gx_core.artifacts import ArtifactService
from gx_core.p0 import evidence_audit_closeout, research_report, sci_verification, upgrade_flags, v6_jobs
from .test_phase1_commit1c import _run_real_job_settle
from .test_wave3_integrated_upgrade import _attach_run_flags, _insert_published_json_artifact, _open_fresh_study


def criteria(minimum, required, direct=True):
    return {
        "schema": "gx.evaluation_criteria/2", "criteria_version": "audit",
        "frozen_at_goal_version": 1, "frozen_at_branch_revision": "audit",
        "target_spec_sha256": "1" * 64, "applicable_scope": "complex_pose_targeted",
        "confidence_gates": [], "divergence_adjudication_policy": "unanimous_pass",
        "dimensions": {
            "geometry": {"required": False, "closure_required": False},
            "site_contact": {"required": False, "hotspot_origin": "pi_specified",
                             "contact_cutoff_angstrom": 4, "min_hotspot_hits": 0, "min_hotspot_coverage": 0},
            "pose_preservation": {"required": True, "max_pose_rmsd_angstrom": 2},
            "inter_model_consensus": {"required": required, "min_independent_families": minimum,
                                      **({"max_inter_model_rmsd_angstrom": 2} if direct else {})},
        },
    }


def cohort(name, seed, pin, observation):
    record = {
        "candidate_id": name, "chemistry": "linear", "eval_role": "candidate_eval", "evaluation_id": f"{name}-{seed}",
        "lineage_chain": [{"capability": "fixture-source", "stage_role": "generation",
                           "architecture_family": "alphafold2" if name == "generator_overlap" else "fixture_source"}],
        "evaluation_lineage": {"stage": "evaluate", "evaluation_id": f"{name}-{seed}",
                               "evaluation_criteria_sha256": pin, "seed": seed},
        "raw_measurements": {"complex_binder_pose_rmsd_angstrom": 3 if observation == "UNMET" else 1},
    }
    if observation == "CONTRADICTED":
        record["verdicts"] = {"overall_verdict": "CONTRADICTED", "passed_all": False}
    return {"schema": "gx.candidate_cohort/4", "target_id": "audit-fixture", "cohort_id": name, "candidates": [record]}


def ec3_report(name, pin, status):
    item = {
        "canonical_entity_key": name, "candidate": name, "chemistry": "linear",
        "primary_structure_sha256": "2" * 64, "secondary_structure_sha256": "3" * 64,
        "inter_model_rmsd_status": status,
    }
    if status == "UNMET":
        item.update(direct_inter_model_ligand_rmsd_angstrom=3, consensus_disposition="CONSENSUS_REJECTED")
    return {"schema": "gx.eval_card_consensus/3", "evaluation_criteria_sha256": pin, "molecules": [item]}


class ConsensusFamilyExportTests(unittest.TestCase):
    def test_historical_unversioned_criteria_alias(self):
        parse = evidence_audit_closeout._parse_criteria_doc
        self.assertEqual(parse({"min_independent_architectures": 1})["min_independent_architectures"], 1)
        self.assertNotIn("consensus_required", parse({"min_independent_architectures": 1}))
        self.assertNotIn("consensus_required", parse({}))

    def test_frozen_family_counts_in_both_formal_exports(self):
        # Observed families, frozen threshold, binding, other metric, raw EC3, formal adjudication.
        cases = [
            ("zero_one", ["unknown"], 1, True, "MET", None, "UNASSESSED"),
            ("one_one", ["A"], 1, True, "MET", None, "PROMOTABLE"),
            ("one_two", ["A", "A", "unknown"], 2, True, "MET", None, "UNASSESSED"),
            ("two_two", ["A", "B"], 2, True, "MET", None, "PROMOTABLE"),
            ("two_three", ["A", "B"], 3, True, "MET", None, "UNASSESSED"),
            ("generator_overlap", ["A", "B"], 2, True, "MET", None, "UNASSESSED"),
            ("not_an_evaluator", ["generator"], 1, True, "MET", None, "UNASSESSED"),
            ("optional_pass", ["unknown"], 3, False, "MET", "UNMET", "PROMOTABLE"),
            ("optional_missing", ["A"], 3, False, "MET", "UNASSESSED", "PROMOTABLE"),
            ("optional_fail", ["unknown"], 3, False, "UNMET", "UNASSESSED", "UNMET"),
            ("optional_contradiction", ["unknown"], 3, False, "CONTRADICTED", "UNMET", "CONTRADICTED"),
            ("required_missing", ["A"], 1, True, "MET", "UNASSESSED", "UNASSESSED"),
            ("required_fail", ["A"], 1, True, "MET", "UNMET", "UNMET"),
        ]
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        note = tmp / "inventory.txt"
        note.write_text("Synthetic instrument observations. No structural inference was executed.")
        study, work = _open_fresh_study(self, run_key="family-evidence", goal="Audit evaluator provenance.",
                                        input_files=[{"path": str(note), "role": "inventory"}])
        conn, run = study.conn, study.run_id
        _attach_run_flags(conn, run, {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True})
        assets = ArtifactService(conn)
        capabilities = {"A": "alphafold2", "B": "boltz2", "unknown": "unspecified-reader",
                        "generator": "rfd4", "consensus": "fixture-consensus-reader"}
        outputs = {role: {} for role in capabilities}
        pins = {}
        for name, models, minimum, required, observation, ec3, _ in cases:
            key = (minimum, required, bool(ec3))
            if key not in pins:
                rule = criteria(*key)
                valid = sci_verification.validate_science_io_document(rule)
                self.assertTrue(valid["valid"], valid["errors"])
                ref = _insert_published_json_artifact(conn, run, filename=f"criteria-{name}.json",
                                                      kind="gx_evaluation_criteria", payload=rule)
                pins[key] = assets.describe(ref)["sha256"]
            for seed, role in enumerate(models):
                doc = cohort(name, seed, pins[key], observation)
                valid = sci_verification.validate_science_io_document(doc)
                self.assertTrue(valid["valid"], valid["errors"])
                outputs[role][f"{name}-{seed}.json"] = doc
                if name == "one_two" and seed == 0:
                    outputs[role]["duplicate-publication.json"] = doc
            if ec3:
                outputs["consensus"][f"{name}-ec3.json"] = ec3_report(name, pins[key], ec3)

        for role, documents in outputs.items():
            kind = "json_report" if role == "consensus" else "gx_candidate_cohort"
            job = "fixture-" + role
            settled = _run_real_job_settle(
                conn, assets, run_id=run, job_id=job, capability_id=capabilities[role], capability_version="1",
                admission_inputs=[], outputs_contract=[{"name": name, "kind": kind, "required": True} for name in documents],
                staged_files={name: json.dumps(doc).encode() for name, doc in documents.items()},
            )
            self.assertEqual(settled["status"], "SUCCEEDED")
            for name in documents:
                self.assertIsNotNone(conn.execute(
                    "SELECT artifact_ref FROM artifacts WHERE job_id=? AND rel_path=? AND kind=? AND published=1",
                    (job, "files/" + name, kind),
                ).fetchone())

        study.call(study.lead, "gx_close_run", {"conclusion": "Recorded the measurement provenance.",
                   "evidence_refs": study.materials, "unresolved": ["No experimental measurements."]}, "close")
        v6_jobs.advance(conn, run)
        self.assertEqual(conn.execute("SELECT status FROM v6_goals WHERE run_id=?", (run,)).fetchone()[0], "CLOSED")
        paths = research_report.export(conn, run, work, {"test": True})
        result = json.loads(Path(paths["result"]).read_bytes())
        markdown = Path(paths["report"]).read_text()
        table = result["evidence_table"]
        self.assertEqual(result["molecule_adjudications"], table["molecule_adjudications"])
        by_name = {row["candidate"]: row for row in table["molecule_adjudications"]}
        for name, models, minimum, required, _, ec3, verdict in cases:
            with self.subTest(candidate=name):
                adjudication = by_name[name]
                self.assertEqual(adjudication["molecule_verdict"], verdict)
                self.assertTrue(result["promotable_candidates_scope_required"])
                self.assertEqual(result["promotable_candidates"], [])
                self.assertEqual(adjudication["scope_label"] in table["summary_facts"]["promotable_scope_labels"],
                                 verdict == "PROMOTABLE")
                families = sorted({capabilities[m] for m in models if m in ("A", "B")} -
                                  ({"alphafold2"} if name == "generator_overlap" else set()))
                consensus = adjudication["orthogonality"]
                self.assertEqual(consensus["qualified_families"], families)
                self.assertEqual(consensus["min_independent_families"], minimum)
                self.assertIs(consensus["required"], required)
                for observation in consensus["per_evaluation"]:
                    if observation["evaluator_family"] in ("unknown", "gx_consensus", "rfd4"):
                        self.assertIsNone(observation["is_cross_architecture_orthogonal"])
                rows = {row["metric_id"]: row for row in table["rows"] if row["candidate"] == name}
                gate = rows["independent_evaluator_families"]
                self.assertEqual((gate["value"], gate["threshold"], gate["affects_promotion"]),
                                 (len(families), minimum, required))
                if ec3:
                    measurement = rows["direct_inter_model_ligand_rmsd_angstrom"]
                    self.assertEqual(measurement["status"], ec3)
                    self.assertIs(measurement.get("affects_promotion", True), required)
                report_row = next(line for line in markdown.splitlines() if line.startswith(f"| {name} |"))
                self.assertIn(f"{len(families)}/{minimum}", report_row)
                self.assertIn("required" if required else "reference only", report_row)
                self.assertIn(verdict, report_row)
                for family in families:
                    self.assertIn(family, report_row)
