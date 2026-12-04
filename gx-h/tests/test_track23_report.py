import json
import tempfile
import unittest
from pathlib import Path

from acceptance.v622.test_close import CloseStudy
from gx_core.artifacts import ArtifactService
from gx_core.p0 import evidence_audit_closeout as audit, research_page


class ReportEvidence(unittest.TestCase):
    def test_archived_structure_is_inventory_without_promotion_or_evaluation(self):
        with tempfile.TemporaryDirectory() as tmp, CloseStudy(Path(tmp)) as study:
            receipt = ArtifactService(study.conn).publish_bytes(
                namespace=study.run_id, rel_path="inventory.json", kind="json_report",
                data=json.dumps({"candidates": [{"candidate_id": "S1", "structure": {"path": "archive/s1.cif"}}]}),
                run_id=study.run_id, actor="test", provenance={})
            table = audit.build_evidence_table(study.conn, study.run_id)
            self.assertFalse(table["summary_facts"]["has_molecular_promotion_criteria"])
            self.assertEqual(table["evaluation_records"], [])
            self.assertEqual(table["molecule_adjudications"], [])
            page = audit.render_evidence_table_markdown(table)
            self.assertIn("S1", page)
            self.assertIn("archive/s1.cif", page)
            self.assertIn(receipt.artifact_ref, page)
            for wrong in ("可晋级", "EC4", "Kd"):
                self.assertNotIn(wrong, page)

    def test_zero_measurements_drive_first_paragraph_without_editing_lead_analysis(self):
        claim = "该变体已通过实验证实。"
        result = dict(goal="酵母酶研究", materials=[], jobs=[], claims=[], predictions=[], decisions=[], reports=[],
                      post_read_actions=[], rejected_decisions=[], revisions=[],
                      closure={"decision_ref": "d", "committed_event": 1, "closed_event": 2, "operation": {"unresolved": []}},
                      final_decision={"rendered": {"reason": claim, "rationale": "待补测", "unresolved": []}, "evidence_refs": []},
                      enzyme_formal_summary={"grounded_summary": "目标工况实测 0/3（UNASSESSED）。",
                                            "reviews": [], "epistasis_reviews": [], "literature_attributions": []})
        page = research_page.page(result)
        first = page.split("## ", 1)[0]
        self.assertIn("实测 0/3", first)
        self.assertNotIn(claim, first)
        self.assertIn(claim, page)

    def test_unused_criteria_attachment_does_not_select_a_promotion_objective(self):
        with tempfile.TemporaryDirectory() as tmp, CloseStudy(Path(tmp)) as study:
            assets = ArtifactService(study.conn)
            for filename, kind, doc in [
                ("optional.json", "gx_evaluation_criteria", {"schema":"gx.evaluation_criteria/2",
                    "dimensions":{"pose_preservation":{"max_rmsd_angstrom":2.0}}}),
                ("inventory.json", "json_report", {"candidates":[{"candidate_id":"S1",
                    "structure":{"path":"archive/s1.cif"}}]}),
            ]:
                artifact = assets.publish_bytes(namespace=study.run_id, rel_path=filename, kind=kind,
                    data=json.dumps(doc), run_id=study.run_id, actor="test", provenance={})
                if kind == "gx_evaluation_criteria":
                    reference_sha = artifact.sha256
            table = audit.build_evidence_table(study.conn, study.run_id)
            self.assertFalse(table["summary_facts"]["has_molecular_promotion_criteria"])
            self.assertEqual(table["rows"], [])
            rendered = audit.render_evidence_table_markdown(table)
            self.assertIn("archive/s1.cif", rendered)
            for irrelevant in ("EC4", "Kd", "可晋级"):
                self.assertNotIn(irrelevant, rendered)
            quality = dict(candidate="S1", dimension="file_integrity", criteria_sha256=reference_sha,
                           metric_id="readable_bytes", value=24,
                           operator=">=", threshold=1, source_artifact_ref=table["structure_inventory"][0]["source_artifact_ref"])
            observed = audit.build_evidence_table(study.conn, study.run_id, explicit_observations=[quality])
            self.assertEqual(observed["rows"][0]["status"], "MET")
            self.assertFalse(observed["summary_facts"]["has_molecular_promotion_criteria"])

    def test_formal_enzyme_result_precedes_inventory_and_retains_both_sources(self):
        with tempfile.TemporaryDirectory() as tmp, CloseStudy(Path(tmp)) as study:
            receipt = ArtifactService(study.conn).publish_bytes(namespace=study.run_id, rel_path="assets.json",
                kind="json_report", data=json.dumps({"candidates":[{"candidate_id":"S1","structure":{"path":"s1.cif"}}]}),
                run_id=study.run_id, actor="test", provenance={})
            table = audit.build_evidence_table(study.conn, study.run_id)
            claim = "该变体已通过实验证实。"
            grounded = audit.enforce_evidence_grounded_presentation(evidence_table=table, draft_title=None,
                draft_summary=claim, draft_rationale="待复测", zh=True)
            result = dict(goal="酶的热稳定性", materials=[], jobs=[], claims=[], predictions=[], decisions=[], reports=[],
                post_read_actions=[], rejected_decisions=[], revisions=[],
                closure={"decision_ref":"d","committed_event":1,"closed_event":2,"operation":{"unresolved":[]}},
                final_decision={"rendered":{"reason":claim,"rationale":"待复测","unresolved":[]},"evidence_refs":[]},
                grounded_presentation=grounded, evidence_table=table,
                enzyme_formal_summary={"grounded_summary":"目标工况配对实测 0/3（UNASSESSED）。", "reviews":[],
                                      "epistasis_reviews":[],"literature_attributions":[]})
            page = research_page.page(result)
            first = page.split("## ",1)[0]
            self.assertIn("配对实测 0/3", first)
            self.assertNotIn(claim, first)
            self.assertLess(first.index("配对实测 0/3"), first.index("候选结构附件"))
            self.assertIn(receipt.artifact_ref,page)
            self.assertIn(claim,page)

    def test_pinned_job_selects_criteria_before_results_only_after_admission(self):
        from gx_core.persistence import store
        from .test_phase1_commit1c import _open_temp_db, _seed_job_for_settle, _seed_run
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            conn, assets = _open_temp_db(work)
            self.addCleanup(conn.close)
            rid = "gxr_frozen_objective"
            _seed_run(conn, rid)
            rule = assets.publish_bytes(namespace=rid, rel_path="criteria.json", kind="gx_evaluation_criteria",
                data=json.dumps({"schema":"gx.evaluation_criteria/2","dimensions":{"pose":{"max_rmsd_angstrom":2}}}),
                run_id=rid,actor="test",provenance={})
            before = conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (rid,)).fetchone()[0]
            _seed_job_for_settle(conn, assets, run_id=rid, job_id="gxj_pending", capability_id="macrocycle-af2-cofold-eval",
                capability_version="1", admission_inputs=[{"role":"evaluation_criteria","sha256":rule.sha256,
                "artifact_ref":rule.artifact_ref}], outputs_contract=[], staging_dir=work/"staging",status="RUNNING")
            with store.transaction(conn):
                after = store.append_event(conn,run_id=rid,actor="test",subject_kind="job",subject_id="gxj_pending",
                    kind="job.created",new_state="CREATED",payload={})
            for cursor, expected in ((after, True), (before, False)):
                snapshot = audit.build_evidence_table(conn,rid,through_event=cursor)
                self.assertEqual(snapshot["summary_facts"]["has_molecular_promotion_criteria"], expected)
                self.assertEqual(snapshot["evaluation_records"], [])
                self.assertFalse(snapshot["ec4_independence"]["executed"])

    def test_missing_selected_digest_keeps_evaluation_unassessed_with_no_promotion_claim(self):
        with tempfile.TemporaryDirectory() as tmp, CloseStudy(Path(tmp)) as study:
            assets = ArtifactService(study.conn)
            locked = "ab" * 32
            cohort = {"schema":"gx.candidate_cohort/4", "candidates":[{"candidate_id":"S1",
                "evaluation_lineage":{"evaluation_criteria_sha256":locked},
                "raw_measurements":{"complex_binder_pose_rmsd_angstrom":3.5}}]}
            for filename, kind, doc in [("cohort.json","gx_candidate_cohort",cohort),
                ("unused.json","gx_evaluation_criteria",{"schema":"gx.evaluation_criteria/2",
                  "dimensions":{"pose":{"max_rmsd_angstrom":10}}})]:
                assets.publish_bytes(namespace=study.run_id, rel_path=filename, kind=kind, data=json.dumps(doc),
                                     run_id=study.run_id,actor="test",provenance={})
            table = audit.build_evidence_table(study.conn, study.run_id)
            self.assertFalse(table["summary_facts"]["has_molecular_promotion_criteria"])
            self.assertEqual(table["frozen_criteria"]["criteria_sha256"], locked)
            self.assertIsNone(table["frozen_criteria"]["pose_rmsd_max_angstrom"])
            self.assertEqual(table["ec4_independence"]["status"], "UNASSESSED")
            self.assertEqual(table["molecule_adjudications"][0]["molecule_verdict"], "UNASSESSED")
            self.assertFalse(any(row["status"]=="MET" for row in table["rows"]))
            self.assertNotIn("可晋级",audit.render_evidence_table_markdown(table))
