"""Replay a scoped close after a conflicting, valid assessment is added to its archive."""
import hashlib
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.jobs.service import JobService
from gx_core.p0 import evidence_audit_closeout, manifest, molecule_adjudication, research_report, v6_jobs
from .test_phase1_commit1c import _run_real_job_settle
from .test_track25_consensus_families import criteria


class ScopedCloseSnapshot(unittest.TestCase):
    def test_late_conflict_does_not_change_a_scoped_closing_decision(self):
        from .test_track25_evaluation_roles import RoleEvidenceExport
        fixture = RoleEvidenceExport()
        self.addCleanup(fixture.doCleanups)
        study, work = fixture.study()
        assets = ArtifactService(study.conn)
        subject = "gauge-pair"

        def publish_role(name, kind, doc):
            ref = fixture.publish(study, name + ".json", fixture.validate(doc), kind)
            return pin(name, ref)

        def pin(role, ref):
            meta = assets.describe(ref)
            return {"role": role, "artifact_ref": ref, "sha256": meta["sha256"], "bytes": meta["bytes"]}

        target = publish_role("target_spec", "gx_target_spec", {"schema": "gx.target_spec/2", "target_id": "TEST",
            "entities": [{"chain": "A", "role": "target"}], "hotspot_origin": "pi_specified"})
        rule = dict(criteria(1, False, False), target_id="TEST", target_spec_sha256=target["sha256"],
                    divergence_adjudication_policy="conformer_scoped_unanimous")
        rule["dimensions"]["site_contact"].update(required=True, min_hotspot_hits=1)
        frozen = publish_role("evaluation_criteria", "gx_evaluation_criteria", rule)

        def settle(job, method, inputs, outputs):
            files = {name: (json.dumps(data).encode() if isinstance(data, dict) else data)
                     for name, (_, data) in outputs.items()}
            real_settle = JobService._settle

            def send_runner_receipt(service, row, outcome):
                # Only the detached runner is scripted. _settle publishes the files and seals the actual manifest.
                receipts = [{"path": name, "sha256": hashlib.sha256(data).hexdigest()} for name, data in files.items()]
                return real_settle(service, row, {**outcome, "files": receipts})

            with patch.object(JobService, "_settle", send_runner_receipt):
                result = _run_real_job_settle(study.conn, assets, run_id=study.run_id, job_id=job,
                    capability_id=method, capability_version="27", admission_inputs=inputs,
                    outputs_contract=[{"name": name, "kind": kind, "required": True} for name, (kind, _) in outputs.items()],
                    staged_files=files)
            self.assertEqual(result["status"], "SUCCEEDED", dict(result))
            sealed = manifest.read_manifest(study.conn, job)["completion"]["outputs"]
            self.assertTrue(all(o["runner_sha256"] == o["sha256"] for o in sealed))
            return {o["output_name"]: o["artifact_ref"] for o in sealed}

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
        generated = settle("fixture-archive", "macrocycle-boltzgen-generate", [target, frozen],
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
            return settle(job, method, [target, frozen, coordinate, parent],
                {"assessment.json": ("gx_candidate_cohort", fixture.cohort([row])),
                 "model.pdb": ("pdb_structure", model)})["assessment.json"]

        methods = ("af2-macrocycle-cofold-eval", "macrocycle-boltz2-cofold-eval")
        assessment("read-a1", methods[0], "A", True)
        assessment("read-a2", methods[1], "A", True)
        assessment("read-b1", methods[1], "B", False)
        conn, run = study.conn, study.run_id
        accepted = [{"member_id": "A", "conformer_structure_sha256": digest["A"]}]
        native, = molecule_adjudication.report(conn, run)["unique_molecules"]
        self.assertEqual(native["promoted_conformers"], accepted)
        self.assertCountEqual(native["evaluation_ids"], ["read-a1", "read-a2", "read-b1"])
        close = study.call(study.lead, "gx_close_run", {"conclusion": "The fixed observations are archived.",
            "evidence_refs": study.materials, "unresolved": []}, "close")
        self.assertEqual(close["outcome"], "adopted")
        v6_jobs.advance(conn, run)

        def export(label):
            paths = research_report.export(conn, run, work / label, {"test": label})
            result = json.loads(Path(paths["result"]).read_bytes())
            self.assertEqual(result["goal_status"], "CLOSED")
            return result, Path(paths["report"]).read_text()

        archived, first_page = export("scoped-at-close")
        late_ref = assessment("read-a3-late", methods[0], "A", False)
        late_event, = conn.execute("SELECT event_id FROM events WHERE run_id=? AND kind='artifact.published' AND subject_id=?",
                                   (run, late_ref)).fetchone()
        self.assertGreater(late_event, archived["closure"]["closed_event"])
        revised, = molecule_adjudication.report(conn, run)["unique_molecules"]
        self.assertEqual(revised["promoted_conformers"], [])
        self.assertTrue(revised["has_within_conformer_conflict"])
        replay, second_page = export("scoped-after-late-conflict")
        self.assertEqual(replay["evidence_table"], archived["evidence_table"])
        self.assertEqual(replay["grounded_presentation"], archived["grounded_presentation"])
        self.assertEqual(first_page, second_page)
        self.assertEqual(replay["promotable_candidates"], [subject])
        ruling, = replay["molecule_adjudications"]
        self.assertEqual(ruling["molecule_verdict"], "PROMOTABLE")
        self.assertEqual(ruling["promoted_conformers"], accepted)
        self.assertEqual(ruling["adjudication_basis"], "pre_frozen:conformer_scoped_unanimous")
        for page in (first_page, second_page):
            self.assertIn("**PROMOTABLE**", page)
            self.assertIn(subject, page)
            self.assertTrue(any("A" in line and digest["A"][:12] in line for line in page.splitlines()))
        latest, = conn.execute("SELECT max(event_id) FROM events WHERE run_id=?", (run,)).fetchone()
        current = evidence_audit_closeout.build_evidence_table(conn, run, through_event=latest)
        self.assertEqual(current["summary_facts"]["promotable_candidates"], [])
        self.assertTrue(any(r["source_artifact_ref"] == late_ref for r in current["rows"]))
