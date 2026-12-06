"""Audit the mandatory direct comparison through controlled job settlement and public closeout."""
import json
from pathlib import Path
import tempfile
import unittest

from gx_core.artifacts import ArtifactService
from gx_core.p0 import evidence_audit_closeout, research_report, sci_verification, upgrade_flags, v6_jobs
from .test_phase1_commit1c import _run_real_job_settle
from .test_track25_consensus_families import cohort, criteria, ec3_report
from .test_wave3_integrated_upgrade import _attach_run_flags, _insert_published_json_artifact, _open_fresh_study


class DirectConsensusExport(unittest.TestCase):
    def test_direct_threshold_boundaries_in_archived_criteria(self):
        for required, limit, active in (
            (True, 2, True), (True, None, False), (True, 0, False), (True, -1, False), (True, True, False),
            (True, float("nan"), False), (True, float("inf"), False), (False, 2, False), (None, 2, False),
        ):
            with self.subTest(required=required, limit=limit):
                dimension = {"max_inter_model_rmsd_angstrom": limit}
                if required is not None:
                    dimension["required"] = required
                parsed = evidence_audit_closeout._parse_criteria_doc({"dimensions":{"inter_model_consensus":dimension}})
                self.assertIs(bool(parsed.get("direct_rmsd_required")), active)

    def test_direct_comparison_requires_a_matching_report_only_when_frozen(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        note = tmp / "inventory.txt"
        note.write_text("Controlled measurement records for a closeout audit.")
        s, work = _open_fresh_study(self, run_key="direct", goal="Audit provenance of direct measurements.",
                                    input_files=[{"path": str(note), "role": "inventory"}])
        _attach_run_flags(s.conn, s.run_id, {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True})
        assets = ArtifactService(s.conn)
        pins = {}
        criteria_refs = {}
        for name, direct in (("bound", True), ("family", False), ("older", True), ("implicit", True)):
            rule = criteria(3, True)
            if not direct:
                del rule["dimensions"]["inter_model_consensus"]["max_inter_model_rmsd_angstrom"]
            rule["criteria_version"] = name
            if name == "implicit":
                del rule["dimensions"]["inter_model_consensus"]["required"]
            valid = sci_verification.validate_science_io_document(rule)
            self.assertTrue(valid["valid"], valid["errors"])
            ref = _insert_published_json_artifact(s.conn, s.run_id, filename=f"{name}.json",
                                                  kind="gx_evaluation_criteria", payload=rule)
            pins[name] = assets.describe(ref)["sha256"]
            criteria_refs[name] = ref
        # All subjects have the same three distinct evaluator families and receive the same
        # control measurements, except for the explicitly failed/refuted individual observations.
        cases = {
            "absent": ("bound", "MET", "UNASSESSED"), "explicit": ("bound", "MET", "UNASSESSED"),
            "numeric_unassessed": ("bound", "MET", "UNASSESSED"), "passed": ("bound", "MET", "PROMOTABLE"),
            "wide": ("bound", "MET", "UNMET"), "failed_other": ("bound", "UNMET", "UNMET"),
            "refuted_other": ("bound", "CONTRADICTED", "CONTRADICTED"), "families": ("family", "MET", "PROMOTABLE"),
            "family_reference": ("family", "MET", "PROMOTABLE"), "implicit": ("implicit", "MET", "PROMOTABLE"),
            "wrong_target": ("bound", "MET", "UNASSESSED"), "wrong_version": ("bound", "MET", "UNASSESSED"),
            "foreign_only": ("bound", "MET", "UNASSESSED"), "clean": ("bound", "MET", "PROMOTABLE"),
            "receipt_mismatch": ("bound", "MET", "UNASSESSED"), "foreign_structures": ("bound", "MET", "UNASSESSED"),
        }
        def settle(job, capability, kind, docs, inputs=()):
            result = _run_real_job_settle(
                s.conn, assets, run_id=s.run_id, job_id=job, capability_id=capability, capability_version="1",
                admission_inputs=list(inputs), outputs_contract=[{"name": n, "kind": kind, "required": True} for n in docs],
                staged_files={n: json.dumps(d).encode() for n, d in docs.items()})
            self.assertEqual(result["status"], "SUCCEEDED")
            return {Path(r[0]).name:r[1] for r in s.conn.execute(
                "SELECT rel_path,artifact_ref FROM artifacts WHERE job_id=? AND kind=? AND published=1", (job, kind))}

        for seed, family in enumerate(("alphafold2", "boltz2", "protenix")):
            docs = {f"{name}.json": cohort(name, seed, pins[version], outcome) for name,(version,outcome,_) in cases.items()}
            # The same subject has a different known pair of structures under the older lock.
            current = docs["foreign_structures.json"]["candidates"][0]
            current["structure"] = {"sha256":"abc"[seed] * 64}
            other = cohort("foreign_structures", seed+10, pins["older"], "MET")
            other["candidates"][0]["structure"] = {"sha256":"239"[seed] * 64}
            docs["older-structures.json"] = other
            for doc in docs.values():
                valid = sci_verification.validate_science_io_document(doc)
                self.assertTrue(valid["valid"], valid["errors"])
            settle(f"measure-{seed}", family, "gx_candidate_cohort", docs)
        reports = {}
        for label, subject, pin, target, status, value in (
            ("explicit", "explicit", "bound", "1", "UNASSESSED", None),
            ("numeric", "numeric_unassessed", "bound", "1", "UNASSESSED", 1.1),
            ("valid", "passed", "bound", "1", "MET", 1.3), ("wide", "wide", "bound", "1", "MET", 3.2),
            ("family-ref", "family_reference", "family", "1", "UNASSESSED", None),
            ("other-target", "wrong_target", "bound", "4", "MET", 1.2),
            ("other-version", "wrong_version", "older", "1", "MET", 1.2),
            ("other-subject", "unrelated", "bound", "1", "MET", 1.2),
            ("clean", "clean", "bound", "1", "MET", 1.2),
            ("foreign-unassessed", "clean", "older", "1", "UNASSESSED", None),
            ("borrowed-structures", "foreign_structures", "bound", "1", "MET", 1.2),
        ):
            report = ec3_report(subject, pins[pin], status)
            item, = report["molecules"]
            item["target_spec_sha256"] = target * 64
            if value is not None:
                item["direct_inter_model_ligand_rmsd_angstrom"] = value
            if label == "wide":
                item["inter_model_rmsd_threshold_angstrom"] = 9
            reports[label + ".json"] = report
        refs = settle("compare", "fixture-consensus-reader", "json_report", reports)
        mismatched = ec3_report("receipt_mismatch", pins["older"], "MET")
        mismatched["molecules"][0]["direct_inter_model_ligand_rmsd_angstrom"] = 1.2
        refs.update(settle("pinned-compare", "fixture-pinned-consensus-reader", "json_report",
                           {"pinned.json": mismatched}, [{"role":"evaluation_criteria", "artifact_ref":criteria_refs["bound"],
                                                         "sha256":pins["bound"]}]))
        s.call(s.lead, "gx_close_run", {"conclusion":"Compared the recorded model measurements.",
               "evidence_refs":s.materials, "unresolved":["No physical binding measurements."]}, "close")
        v6_jobs.advance(s.conn, s.run_id)
        paths = research_report.export(s.conn, s.run_id, work, {"test": True})
        result = json.loads(Path(paths["result"]).read_bytes())
        self.assertEqual(result["goal_status"], "CLOSED")
        markdown = Path(paths["report"]).read_text()
        table = result["evidence_table"]
        self.assertEqual(result["molecule_adjudications"], table["molecule_adjudications"])
        for name, (version, _, expected) in cases.items():
            with self.subTest(name=name):
                adj, = [r for r in table["molecule_adjudications"] if r["candidate"] == name
                        and r["criteria_sha256"] == pins[version] and r["target_spec_sha256"] == "1"*64]
                self.assertEqual(len(adj["orthogonality"]["qualified_families"]), 3)
                self.assertEqual(adj["molecule_verdict"], expected)
                self.assertTrue(result["promotable_candidates_scope_required"])
                self.assertEqual(result["promotable_candidates"], [])
                self.assertEqual(adj["scope_label"] in table["summary_facts"]["promotable_scope_labels"],
                                 expected == "PROMOTABLE")
                self.assertTrue(any(line.startswith(f"| {name} |") and "**" + expected + "**" in line
                                    for line in markdown.splitlines()))
                if version == "bound" and name in ("absent", "explicit", "wrong_target", "wrong_version", "foreign_only", "passed", "wide"):
                    row, = [r for r in table["rows"] if r["candidate"] == name and r["metric_id"] == "direct_inter_model_ligand_rmsd_angstrom"
                            and r["criteria_sha256"] == pins[version] and r["target_spec_sha256"] == "1"*64]
                    self.assertEqual(row["threshold"], 2)
                    self.assertEqual(row["status"], {"passed":"MET", "wide":"UNMET"}.get(name, "UNASSESSED"))
                    if name in ("absent", "wrong_target", "wrong_version", "foreign_only"):
                        self.assertIsNone(row["source_artifact_ref"])
                    else:
                        self.assertEqual(row["source_artifact_ref"], refs[{"passed":"valid"}.get(name, name)+".json"])
        for ref in refs.values():
            self.assertIn(ref, markdown)
