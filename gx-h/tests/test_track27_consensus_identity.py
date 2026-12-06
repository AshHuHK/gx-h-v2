"""Exercise source attribution through named job outputs and the public closeout exports."""
import json
from pathlib import Path
import unittest

from gx_core.artifacts import ArtifactService
from . import test_track25_evaluation_roles as fixtures
from .test_track25_consensus_families import criteria, ec3_report
from .test_phase1_commit1c import _run_real_job_settle


class ConsensusIdentityExport(unittest.TestCase):
    validate = fixtures.RoleEvidenceExport.validate
    cohort = fixtures.RoleEvidenceExport.cohort
    row = fixtures.RoleEvidenceExport.row
    study = fixtures.RoleEvidenceExport.study
    settle = fixtures.RoleEvidenceExport.settle
    publish = fixtures.RoleEvidenceExport.publish
    export = fixtures.RoleEvidenceExport.export

    def test_only_attributable_direct_measurements_can_satisfy_or_veto(self):
        s, work = self.study()
        assets = ArtifactService(s.conn)
        frozen = criteria(3, True)
        frozen["target_spec_sha256"] = "d"*64
        old = self.publish(s, "old-rule.json", self.validate(dict(frozen, criteria_version="older")), "gx_evaluation_criteria")
        self.criteria = self.publish(s, "bound-rule.json", self.validate(frozen), "gx_evaluation_criteria")
        pin = assets.describe(self.criteria)["sha256"]
        older = assets.describe(old)["sha256"]
        # Each entry specifies original report identity, original status, measured value.
        good = ("own", "MET", 1.3)
        bad = ("own", "UNMET", 3.2)
        refuted = ("own", "CONTRADICTED", 1.3)
        wrong = [(problem, status, value) for problem in ("hash", "version", "no_hash")
                 for status, value in (("MET", 1.3), ("UNMET", 3.2), ("CONTRADICTED", 1.3))]
        cases = {"clean":([good], "PROMOTABLE"), "mixed":([*wrong, good], "PROMOTABLE"),
                 "genuine_high":([good, bad], "UNMET"), "genuine_refutation":([good, refuted], "CONTRADICTED"),
                 "other_target":([good, ("other_target", "UNMET", 3.2)], "PROMOTABLE"),
                 "other_version":([good, ("separate_version", "CONTRADICTED", 1.3)], "PROMOTABLE"),
                 "engine_and_row":([("structure_alias", "UNMET", 3.2)], "UNASSESSED"),
                 "report_and_row":([good, ("rule_alias", "CONTRADICTED", 1.3)], "PROMOTABLE"),
                 "equivalent_case":([("uppercase", "MET", 1.3)], "PROMOTABLE"),
                 "trusted_partial":([good, ("own", "UNASSESSED", None)], "UNASSESSED"),
                 "trusted_unassessed":([("own", "UNASSESSED", None)], "UNASSESSED")}
        for problem, status, value in wrong:
            cases[f"only_{problem}_{status}"] = ([(problem, status, value)], "UNASSESSED")
        for seed, family in enumerate(("alphafold2", "boltz2", "protenix")):
            docs = {}
            for name in cases:
                row = self.row(name, f"upstream-{seed}", "candidate_eval", seed)
                row["structure"] = {"sha256":"abc"[seed] * 64}
                docs[name + ".json"] = self.cohort([row])
            self.settle(s, f"source-{seed}", family, docs)
        reports = {}
        older_reports = {}
        for name, (specs, _) in cases.items():
            for i, (problem, status, value) in enumerate(specs):
                doc = ec3_report(name, older if problem in ("version", "separate_version") else pin, status)
                mol, = doc["molecules"]
                mol.update(primary_structure_sha256="a"*64, secondary_structure_sha256=("f" if problem == "hash" else "b")*64)
                if problem == "no_hash":
                    del mol["secondary_structure_sha256"]
                if problem == "structure_alias":
                    mol["primary_engine"] = {"structure_sha256":"a"*64, "evaluation_criteria_sha256":pin}
                    mol["primary_structure_sha256"] = "f"*64
                if problem == "rule_alias":
                    mol["criteria_sha256"] = pin
                    doc["evaluation_criteria_sha256"] = older
                if problem == "uppercase":
                    mol["primary_engine"] = {"structure_sha256":"A"*64, "evaluation_criteria_sha256":pin.upper()}
                    mol["criteria_sha256"] = pin.upper()
                    mol["target_spec_sha256"] = "D"*64
                    doc["target_spec_sha256"] = "d"*64
                if problem == "other_target":
                    mol["target_spec_sha256"] = "4" * 64
                if value is not None:
                    mol["direct_inter_model_ligand_rmsd_angstrom"] = value
                if status == "CONTRADICTED":
                    mol["consensus_disposition"] = "CONTRADICTED"
                bucket = older_reports if problem == "separate_version" else reports
                bucket[f"{name}-{i}.json"] = doc
        refs = {}
        for job, docs, rule_ref, rule_pin in (("consensus", reports, self.criteria, pin), ("older-consensus", older_reports, old, older)):
            settled = _run_real_job_settle(
                s.conn, assets, run_id=s.run_id, job_id=job, capability_id=job + "-reader",
                capability_version="1", admission_inputs=[{"role":"evaluation_criteria", "artifact_ref":rule_ref, "sha256":rule_pin}],
                outputs_contract=[{"name":name, "kind":"json_report", "required":True} for name in docs],
                staged_files={name:json.dumps(doc).encode() for name,doc in docs.items()})
            self.assertEqual(settled["status"], "SUCCEEDED")
            refs.update({Path(path).name:ref for path,ref in s.conn.execute(
                "SELECT rel_path,artifact_ref FROM artifacts WHERE job_id=? AND kind='json_report' AND published=1", (job,))})
        result, markdown = self.export(s, work)
        table = result["evidence_table"]
        self.assertEqual(table["molecule_adjudications"], result["molecule_adjudications"])
        verdicts = {r["candidate"]:r for r in table["molecule_adjudications"]
                    if r["criteria_sha256"] == pin and r["target_spec_sha256"] == frozen["target_spec_sha256"]}
        direct = [r for r in table["rows"] if r["metric_id"] == "direct_inter_model_ligand_rmsd_angstrom"]
        for name, (specs, expected) in cases.items():
            with self.subTest(subject=name):
                adjudicated = verdicts[name]
                self.assertEqual(adjudicated["molecule_verdict"], expected)
                self.assertTrue(result["promotable_candidates_scope_required"])
                self.assertEqual(adjudicated["scope_label"] in table["summary_facts"]["promotable_scope_labels"],
                                 expected == "PROMOTABLE")
                self.assertTrue(any(line.startswith(f"| {name} |") and "**" + expected + "**" in line
                                    for line in markdown.splitlines()))
                source_rows = [r for r in direct if r["candidate"] == name]
                missing = [r for r in source_rows if not r.get("source_artifact_ref")]
                self.assertEqual(len(missing), int(not any(item[0] in ("own","uppercase") for item in specs)))
                self.assertTrue(all(r["status"] == "UNASSESSED" for r in missing))
                for i, (problem, status, value) in enumerate(specs):
                    ref = refs[f"{name}-{i}.json"]
                    row, = [r for r in source_rows if r.get("source_artifact_ref") == ref]
                    self.assertEqual((row["value"], row["status"]), (value, status))
                    line = next(line for line in markdown.splitlines() if line.startswith(f"| {name} |") and ref in line)
                    self.assertIn("**" + status + "**", line)
                    if value is not None:
                        self.assertIn(str(value), line)
                    if problem in ("own","uppercase"):
                        self.assertIsNot(row.get("affects_promotion"), False)
                    else:
                        self.assertIs(row.get("affects_promotion"), False)
                        self.assertIn(ref + "#/molecules/0", line)
                        self.assertEqual(row["reported_metric_status"], status)
                        if problem == "rule_alias":
                            record, = [rec for rec in table["evaluation_records"] if rec["source_artifact_ref"] == ref]
                            provenance = record["ec3_side_provenance"]
                            self.assertEqual(provenance["report_criteria_sha256"], older)
                            self.assertEqual(provenance["molecule_criteria_sha256"], pin)
                            self.assertEqual(record["criteria_sha256"], pin)
                        reasons = row["adjudication_exclusion"]
                        self.assertTrue(reasons)
                        self.assertTrue(all(reason in line for reason in reasons))
                if name == "mixed":
                    self.assertEqual(adjudicated["candidate_eval_count"], 4)
                    states = adjudicated["metric_state_counts"]
                    self.assertEqual((states["MET"], states["UNMET"], states["CONTRADICTED"], states["UNASSESSED"]), (4, 0, 0, 0))
        self.assertEqual(result["promotable_candidates"], [])
        self.assertEqual({name for name, rec in verdicts.items() if rec["molecule_verdict"] == "PROMOTABLE"},
                         {"clean", "mixed", "other_target", "other_version", "report_and_row", "equivalent_case"})
        self.assertEqual(table["summary_facts"]["unmet_checks_count"], 1)
        self.assertEqual(table["summary_facts"]["contradicted_checks_count"], 1)
