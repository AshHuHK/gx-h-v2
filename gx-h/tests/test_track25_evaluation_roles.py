import json
from pathlib import Path
import tempfile
import unittest

from gx_core.artifacts import ArtifactService
from gx_core.p0 import research_report, sci_verification, v6_jobs, upgrade_flags
from gx_core.persistence import store
from .test_phase1_commit1c import _run_real_job_settle
from .test_wave3_integrated_upgrade import _attach_run_flags, _insert_published_json_artifact, _open_fresh_study


class RoleEvidenceExport(unittest.TestCase):
    def validate(self, doc):
        verdict = sci_verification.validate_science_io_document(doc)
        self.assertEqual(verdict["validator"], "jsonschema.Draft202012Validator")
        self.assertTrue(verdict["valid"], verdict["errors"])
        return doc

    def cohort(self, rows, role=None):
        return self.validate({"schema":"gx.candidate_cohort/4","cohort_id":"batch","target_id":"TEST",
                              "candidates":rows, **({"eval_role":role} if role else {})})

    def row(self, candidate, evaluation, role=None, seed=2):
        return {"candidate_id":candidate, "canonical_entity_key":candidate, "chemistry":"linear",
                **({"evaluation_id":evaluation,"evaluation_lineage":{"stage":"evaluate","evaluation_id":evaluation,
                                                                     "seed":seed}} if evaluation else {}),
                **({"eval_role":role} if role else {}), "raw_measurements":{"complex_binder_pose_rmsd_angstrom":1.25}}

    def study(self, source=None):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        inventory = directory / "inventory.txt"
        inventory.write_text("Synthetic evaluation records for a local role audit.")
        files = [{"role":"inventory", "path":str(inventory)}]
        if source:
            path = directory / "original-cohort.json"
            path.write_text(json.dumps(source))
            files = [{"role":"original_cohort","path":str(path)}]
        s, work = _open_fresh_study(self,run_key="roles",goal="Audit role declarations in the supplied records.",input_files=files)
        _attach_run_flags(s.conn,s.run_id,{upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT:True})
        criteria = json.loads((Path(__file__).parent/"fixtures/phase1_portable/7zkr/evaluation-criteria.json").read_bytes())
        criteria["target_id"] = "TEST"
        criteria["dimensions"]["inter_model_consensus"] = {"min_independent_families":2}
        self.criteria = self.publish(s,"criteria.json",self.validate(criteria),"gx_evaluation_criteria")
        return s, work

    def settle(self, study, job, family, outputs):
        assets = ArtifactService(study.conn)
        pin = {"role":"evaluation_criteria", "artifact_ref":self.criteria, "sha256":assets.describe(self.criteria)["sha256"]}
        result = _run_real_job_settle(study.conn, assets, run_id=study.run_id, job_id=job, capability_id=family,
                                      capability_version="25", admission_inputs=[pin],
                                      outputs_contract=[{"name":n, "kind":"gx_candidate_cohort", "required":True} for n in outputs],
                                      staged_files={n: json.dumps(d).encode() for n,d in outputs.items()})
        self.assertEqual(result["status"], "SUCCEEDED", dict(result))
        return {Path(row["rel_path"]).name:row["artifact_ref"] for row in study.conn.execute(
            "SELECT rel_path,artifact_ref FROM artifacts WHERE run_id=? AND job_id=? AND published=1",
            (study.run_id,job))}

    def publish(self, s, name, doc, kind="gx_candidate_cohort",job=None):
        return _insert_published_json_artifact(s.conn,s.run_id,filename=name,kind=kind,payload=doc,job_id=job)

    def export(self,s,work):
        s.call(s.lead,"gx_close_run",{"conclusion":"Completed the source review.","evidence_refs":s.materials[:1],
                                       "unresolved":["No experimental confirmation."]},"close")
        v6_jobs.advance(s.conn,s.run_id)
        out=research_report.export(s.conn,s.run_id,work,{"test":True})
        result=json.loads(Path(out["result"]).read_bytes())
        self.assertEqual(result["goal_status"],"CLOSED")
        return result,Path(out["report"]).read_text()

    def test_conflict_across_job_publications_excludes_only_that_evaluation(self):
        s,work=self.study()
        # This frozen rule also requires two site contacts. Supply the independent
        # measurement in each clean evaluation so this scenario still isolates the role conflict.
        clean = self.row("X", "different", "candidate_eval")
        clean["scores"] = [{"metric":"hotspot_hits","value":2,"capability":"colabfold-af2-fold@25"}]
        disputed = self.row("X","reused")
        second = dict(disputed, scores=[{"metric":"hotspot_hits","value":2,"capability":"boltz2-fold@25"}])
        control = dict(disputed,eval_role="positive_control")
        richer = self.cohort([control])
        richer["produced_by"] = {"capability":"colabfold-af2-fold@25", "env_id":"control-plane-python",
                                 "model_identity":{"description":"additional descriptive metadata"}}
        self.validate(richer)
        refs=self.settle(s,"gxj_first","colabfold-af2-fold",{
            "candidate.json":self.cohort([disputed], "candidate_eval"), "controls.json":richer,
            "clean.json":self.cohort([clean])})
        self.settle(s,"gxj_second","boltz2-fold",{
            "separate-job.json":self.cohort([second],"candidate_eval"),
            "standalone.json":self.cohort([self.row("C","standard","positive_control")])})
        first,second=refs["candidate.json"],refs["controls.json"]
        result,md=self.export(s,work)
        t=result["evidence_table"]
        x=next(m for m in t["molecule_adjudications"] if m["candidate"]=="X")
        self.assertEqual(x["candidate_eval_count"],2)
        self.assertEqual(x["metric_state_counts"]["MET"],4)
        self.assertEqual(result["promotable_candidates"],["X"])
        self.assertEqual([m["candidate"] for m in t["control_results"]],["C"])
        conflict,=t["role_conflicts"]
        self.assertEqual({(r["source_ref"],r["pointer"],r["role"]) for r in conflict["declarations"]},
                         {(first,"/eval_role","candidate_eval"),(second,"/candidates/0/eval_role","positive_control")})
        for ref in (first,second):
            self.assertIn(ref,md)
        self.assertIn("Conflicting evaluation roles",md)

    def test_independent_jobs_with_identical_output_count_as_two_sources_and_one_family(self):
        study, work = self.study()
        candidate = self.row("M", "reused-local-id", "candidate_eval")
        candidate["scores"] = [{"metric":"hotspot_hits", "value":2, "capability":"colabfold-af2-fold@25"}]
        cohort = self.cohort([candidate])
        refs = [self.settle(study, job, "colabfold-af2-fold", {"measurement.json": cohort})["measurement.json"]
                for job in ("gxj_independent_a", "gxj_independent_b")]
        assets = ArtifactService(study.conn)
        first, second = refs
        self.assertNotEqual(first, second)
        self.assertEqual(assets.read_bytes(first), assets.read_bytes(second))
        result, markdown = self.export(study, work)
        table = result["evidence_table"]
        rows = [r for r in table["rows"] if r["metric_id"] == "complex_binder_pose_rmsd_angstrom"]
        records = table["evaluation_records"]
        self.assertEqual({r["source_artifact_ref"] for r in rows}, set(refs))
        self.assertEqual({r["job_id"] for r in records}, {"gxj_independent_a", "gxj_independent_b"})
        self.assertFalse(any(r.get("role_assessment") for r in [*rows, *records]))
        adjudication, = result["molecule_adjudications"]
        self.assertEqual(adjudication["candidate_eval_count"], 2)
        self.assertEqual(adjudication["orthogonality"]["qualified_families"], ["alphafold2"])
        self.assertEqual(adjudication["molecule_verdict"], "UNASSESSED")
        self.assertIn("1/2", markdown)
        self.assertTrue(all(ref in markdown for ref in refs))

    def test_verified_original_record_links_two_jobless_transforms(self):
        s,work=self.study(self.cohort([self.row("M","original-eval","candidate_eval")]))
        origin=s.materials[0]
        transformed=[]
        for i,role in enumerate(("positive_control","candidate_eval","candidate_eval")):
            parent = transformed[0] if i == 2 else origin
            script=("import json\ndoc=json.load(open(INPUTS[0]['path']))\n"
                    f"doc['candidates'][0]['eval_role']={role!r}\n"
                    f"doc['candidates'][0]['raw_measurements']['complex_binder_pose_rmsd_angstrom']={2+i}.25\n"
                    "json.dump(doc,open(OUTPUT_PATH,'w'))")
            r=s.call(s.lead,"gx_python_transform",{"inputs":[parent],"output_filename":f"view-{i}.json","code":script},f"map-{i}")
            transformed.append(r["artifact_ref"])
            self.validate(json.loads(ArtifactService(s.conn).read_bytes(transformed[-1])))
        result,md=self.export(s,work)
        t=result["evidence_table"]
        self.assertEqual(result["promotable_candidates"],[])
        conflict,=t["role_conflicts"]
        self.assertEqual({r["source_ref"] for r in conflict["declarations"]},set([origin,*transformed]))
        self.assertTrue(all(r["pointer"]=="/candidates/0/eval_role" for r in conflict["declarations"]))
        self.assertTrue(all(ref in md for ref in [origin,*transformed]))
        self.assertFalse(t.get("control_results"))

    def test_unknown_copies_keep_disagreement_and_cannot_supply_independence(self):
        s,work=self.study()
        copy=self.row("U",None,"candidate_eval")
        contrary=dict(copy,raw_measurements={"complex_binder_pose_rmsd_angstrom":9.75})
        no_id=self.row("M",None,"candidate_eval")
        independent_a=dict(self.row("L","same","candidate_eval"),structure={"sha256":"a"*64})
        independent_b=dict(self.row("L","same","positive_control",seed=3),structure={"sha256":"b"*64})
        measurements = [self.row("I","local","candidate_eval") for _ in range(2)]
        for i, row in enumerate(measurements):
            row["evaluation_lineage"]["measurement_id"] = f"acquisition-{i}"
        sparse = self.row("Q","possibly-one-seed","candidate_eval")
        del sparse["evaluation_lineage"]["seed"]
        self.settle(s,"gxj_z","colabfold-af2-fold",{
            "first.json":self.cohort([copy, no_id, independent_a, measurements[0], sparse]),
            "seed-a.json":self.cohort([self.row("Q","possibly-one-seed","positive_control",seed=9)]),
            "seed-b.json":self.cohort([self.row("Q","possibly-one-seed","positive_control",seed=10)]),
            "second.json":self.cohort([contrary, no_id, independent_b, measurements[1]]),
            "reversed-a.json":self.cohort([dict(contrary, candidate_id="Z",canonical_entity_key="Z")]),
            "reversed-b.json":self.cohort([dict(copy, candidate_id="Z",canonical_entity_key="Z")])})
        result,md=self.export(s,work)
        t=result["evidence_table"]
        adj={m["candidate"]:m for m in t["molecule_adjudications"]}
        for c in ("U","Z"):
            self.assertEqual(adj[c]["candidate_eval_count"],0)
            self.assertEqual({r["status"] for r in t["rows"] if r["candidate"]==c and r.get("role_assessment")=="UNRESOLVED_IDENTITY"},
                             {"MET","UNMET"})
        self.assertEqual(adj["M"]["candidate_eval_count"],1)
        self.assertEqual(adj["L"]["candidate_eval_count"],1)
        self.assertEqual(adj["I"]["candidate_eval_count"],2)
        self.assertEqual(adj["Q"]["candidate_eval_count"],0)
        self.assertEqual(sum(r["candidate"]=="Q" for r in t["control_results"]),2)
        self.assertFalse(t.get("role_conflicts"))
        self.assertIn("Independent evaluation count unknown",md)
        self.assertIn("9.75",md)

    def test_jobless_manual_pins_bind_only_granted_unique_originals(self):
        s, work = self.study(self.cohort([self.row("M","eval","positive_control"),
                                          self.row("U",None,"candidate_eval"), self.row("U",None,"candidate_eval")]))
        source = s.materials[0]
        original_sha = ArtifactService(s.conn).describe(source)["sha256"]
        manual = self.row("M","eval","candidate_eval")
        manual["evaluation_lineage"].update(parent_cohort_artifact_ref=source, parent_cohort_sha256=original_sha)
        child = self.publish(s,"visible-review.json",self.cohort([manual]))
        hidden = self.publish(s,"unreleased.json",self.cohort([self.row("H","local","positive_control")]),kind="local_input")
        forged = self.row("H","local","candidate_eval")
        forged["evaluation_lineage"].update(parent_cohort_artifact_ref=hidden,
                                           parent_cohort_sha256=ArtifactService(s.conn).describe(hidden)["sha256"])
        self.publish(s,"manual-annotation.json",self.cohort([forged]))
        code = ("import json\ndoc=json.load(open(INPUTS[0]['path']))\n"
                "doc['candidates']=[doc['candidates'][1]]\njson.dump(doc,open(OUTPUT_PATH,'w'))")
        copied = s.call(s.lead,"gx_python_transform",{"inputs":[source],"output_filename":"unlocated.json","code":code},"ambiguous")
        result,md=self.export(s,work)
        table=result["evidence_table"]
        conflicts=table["role_conflicts"]
        self.assertEqual([r["candidate"] for r in conflicts],["M"])
        self.assertEqual({d["source_ref"] for d in conflicts[0]["declarations"]},{source,child})
        self.assertNotIn(hidden+"#/candidates/0/eval_role",md)
        self.assertFalse(any(hidden==d["source_ref"] for group in conflicts for d in group["declarations"]))
        unknown,=table["uncertain_evaluation_identities"]
        self.assertEqual(unknown["source_refs"],[copied["artifact_ref"],source])
        self.assertIsNone(unknown["independent_measurements"])
        self.assertEqual({r["pointer"] for r in unknown["possible_original_rows"]},{"/candidates/1","/candidates/2"})
    def test_single_disputed_job_evaluation_in_both_publication_orders(self):
        for first_role in ("candidate_eval", "positive_control"):
            with self.subTest(first_role=first_role):
                s, work = self.study()
                candidate = self.cohort([self.row("X", "one")], "candidate_eval")
                control_row = self.row("X", "one", "positive_control")
                control_row["raw_measurements"]["complex_binder_pose_rmsd_angstrom"] = 9.75
                control = self.cohort([control_row])
                ordered = ([candidate, control] if first_role == "candidate_eval" else [control, candidate])
                refs = self.settle(s, "gxj_one", "colabfold-af2-fold", dict(zip(("a.json", "b.json"), ordered)))
                publications = s.conn.execute("""SELECT subject_id FROM events WHERE kind='artifact.published'
                    AND subject_id IN (?,?) ORDER BY event_id""", (refs["a.json"], refs["b.json"])).fetchall()
                self.assertEqual([p[0] for p in publications], [refs["a.json"], refs["b.json"]])
                result, md = self.export(s, work)
                table = result["evidence_table"]
                self.assertFalse(result["promotable_candidates"])
                self.assertFalse(table.get("control_results"))
                self.assertEqual(sum(m["candidate_eval_count"] for m in table["molecule_adjudications"]), 0)
                conflict, = table["role_conflicts"]
                self.assertEqual(conflict["job_id"], "gxj_one")
                pointers = {r["role"]:(r["source_ref"], r["pointer"]) for r in conflict["declarations"]}
                self.assertEqual(pointers["candidate_eval"], (refs["a.json" if first_role == "candidate_eval" else "b.json"], "/eval_role"))
                self.assertEqual(pointers["positive_control"], (refs["b.json" if first_role == "candidate_eval" else "a.json"], "/candidates/0/eval_role"))
                for ref, pointer in pointers.values():
                    self.assertIn(ref + "#" + pointer, md)
                self.assertIn("9.75", md)
                self.assertNotIn("9.75", result["grounded_presentation"]["core_conclusion"])

    def test_same_subject_is_control_in_one_job_and_candidate_in_another(self):
        s, work = self.study()
        refs = {}
        for job, role in (("gxj_a", "positive_control"), ("gxj_b", "candidate_eval")):
            refs[role] = self.settle(s, job, "colabfold-af2-fold", {
                "eval.json":self.cohort([self.row("X", "same", role)])})["eval.json"]
        result, md = self.export(s, work)
        table = result["evidence_table"]
        self.assertFalse(table.get("role_conflicts"))
        x, = table["molecule_adjudications"]
        self.assertEqual((x["candidate"], x["candidate_eval_count"], x["excluded_non_candidate_evals"]["positive_control"]), ("X", 1, 1))
        control, = table["control_results"]
        self.assertEqual(control["source_artifact_ref"], refs["positive_control"])
        self.assertEqual({(r["eval_role"], r["source_artifact_ref"]) for r in table["rows"]
                          if r["candidate"] == "X" and r["metric_id"] == "complex_binder_pose_rmsd_angstrom"},
                         set(refs.items()))
        for ref in refs.values():
            self.assertIn(ref, md)

    def test_revised_readings_keep_every_value_and_count_one_evaluation_per_role(self):
        s, work = self.study()
        outputs = {}
        values = (1.25, 1.5, 9.75)
        for i, value in enumerate(values):
            rows = [self.row("X", "acquisition", "candidate_eval"), self.row("P", "standard", "positive_control")]
            for row in rows:
                row["raw_measurements"]["complex_binder_pose_rmsd_angstrom"] = value
            outputs[f"version-{i}.json"] = self.cohort(rows)
        refs = self.settle(s, "gxj_versions", "colabfold-af2-fold", outputs)
        result, md = self.export(s, work)
        table = result["evidence_table"]
        mols = {r["candidate"]:r for r in table["molecule_adjudications"]}
        self.assertEqual(mols["X"]["candidate_eval_count"], 1)
        self.assertEqual(mols["X"]["evaluation_ids"], ["acquisition"])
        self.assertEqual(len(mols["X"]["orthogonality"]["per_evaluation"]), 1)
        self.assertEqual(mols["X"]["molecule_verdict"], "UNMET")
        self.assertEqual(mols["X"]["metric_state_counts"]["MET"], 1)
        self.assertEqual(mols["X"]["metric_state_counts"]["UNMET"], 1)
        self.assertEqual(mols["P"]["excluded_non_candidate_evals"]["positive_control"], 1)
        control, = table["control_results"]
        self.assertEqual(set(control["source_artifact_refs"]), {refs[name] for name in outputs})
        for subject in ("X", "P"):
            readings = {(r["value"], r["status"], r["source_artifact_ref"]) for r in table["rows"]
                        if r["candidate"] == subject and r["metric_id"] == "complex_binder_pose_rmsd_angstrom"}
            self.assertEqual(readings, {(v, "UNMET" if v == 9.75 else "MET", refs[f"version-{i}.json"])
                                         for i, v in enumerate(values)})
        for i, value in enumerate(values):
            self.assertIn(str(value), md)
            self.assertIn(refs[f"version-{i}.json"], md)
