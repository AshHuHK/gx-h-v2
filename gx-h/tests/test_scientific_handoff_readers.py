"""One admitted review, read back through the Lead, PI and exported research report."""
import hashlib
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from gx_core.p0 import manifest, research_report, v6_goal
from gx_core.web import research
from tests import test_handoff_and_inflight_claims as fixture
from tests import test_v62_outputs as series


class ScientificHandoffReaders(unittest.TestCase):
    def exercise(self, *, extra_cohort=False, edit=""):
        pipeline = fixture.HandoffAndInflightClaims()
        self.addCleanup(pipeline.doCleanups)
        start = series.start_series_goal

        def install(case, conn, tmp, **options):
            pkg = series.FIXTURE
            worker = pkg / "handoff.py"
            with worker.open("a") as f:
                if edit:
                    f.write("p=Path(sys.argv[-1])/'remeasured.cif'\n" + edit + "\n")
                if extra_cohort:
                    rules = json.loads((pkg / "handoff.json").read_bytes())
                    outputs = rules["manifest"]["outputs"]
                    outputs.append(dict(outputs[0], name="sibling.json", kind="file:gx_candidate_cohort",
                                        media_type="application/json"))
                    _, as_body = fixture._build_two_candidate_cif()
                    frozen_sha = hashlib.sha256(Path(options["extra_files"][0]["path"]).read_bytes()).hexdigest()
                    doc = fixture.cohort("AS", 2, frozen_sha, "MET")
                    candidate, = doc["candidates"]
                    candidate["evaluation_lineage"]["target_spec_sha256"] = json.loads(
                        Path(options["extra_files"][0]["path"]).read_bytes())["target_spec_sha256"]
                    candidate.update(sequence="AS", structure=dict(artifact_ref="sibling.cif",
                        sha256=hashlib.sha256(as_body.encode()).hexdigest(), format="mmcif"))
                    outputs.append(dict(outputs[0], name="sibling.cif"))
                    (pkg / "handoff.json").write_text(json.dumps(rules))
                    f.write(f"(Path(sys.argv[-1])/'sibling.cif').write_text({as_body!r})\n")
                    f.write(f"(Path(sys.argv[-1])/'sibling.json').write_text({json.dumps(doc)!r})\n")
            return start(case, conn, tmp, **options)

        with patch.object(series, "start_series_goal", install):
            tmp, db, rid, src, _, _, _, reviewer, sha = pipeline._run_pipeline()
        v6_goal.ensure_task(db, rid)
        saved = db.execute("SELECT snapshot_json FROM research_contexts WHERE run_id=? ORDER BY event_cursor DESC LIMIT 1",
                           (rid,)).fetchone()
        packet = json.loads(saved[0])
        admission = manifest.read_manifest(db, reviewer["job_id"])["admission"]
        bound = admission["science_contract"]["claim_bindings"]["independent_check"]
        result = pipeline._close_and_export(tmp, db, rid, src)
        cursor = result["report_view"]["as_of_seq"]
        paths = research_report.export(db, rid, tmp, {}, as_of_seq=cursor)
        # Rebuild the ordinary Lead packet at the same cursor against the closed immutable facts.
        run = db.execute("SELECT * FROM runs WHERE run_id=?", (rid,)).fetchone()
        goal = db.execute("SELECT * FROM v6_goals WHERE run_id=?", (rid,)).fetchone()
        current = v6_goal._brief(db, run, goal, packet["head"], [], cursor, None)
        pi = research.basis(tmp, run["project_ref"], rid, {"before_event": [str(cursor)]})
        def claim(rows):
            return next(r for r in rows if r.get("job_id") == reviewer["job_id"] and r["dimension"] == "independent_check")
        def settlement(view):
            return claim(r for job in view["scientific_settlements"] for r in job.get("required_claim_assessments", []))
        self.assertEqual((reviewer["status"], result["goal_status"]), ("SUCCEEDED", "CLOSED"))
        return dict(binding=bound, original_sha=sha, input=next(i for i in admission["inputs"] if i["role"]=="structure"),
                    saved=settlement(packet), lead=settlement(current), formal=claim(result["evidence_table"]["rows"]),
                    pi=pi, cursor=cursor, report=Path(paths["report"]).read_text(), promoted=result["promotable_candidates"])

    def verify_original(self, **opts):
        res = self.exercise(**opts)
        original, = res["binding"]["subjects"]
        self.assertEqual(original["conformer_structure_sha256"], res["original_sha"])
        self.assertEqual(original["cohort_pointer"], "/candidates/0")
        pi = res["pi"]
        self.assertEqual(pi["through_event"], res["cursor"])
        pi_row, = [r for r in pi["evidence_table"]["rows"] if r.get("claim_binding_id")==res["binding"]["binding_id"]]
        for row in (res["saved"], res["lead"], res["formal"], pi_row):
            self.assertEqual(row["claim_binding_id"], res["binding"]["binding_id"])
            self.assertEqual(row["bound_evaluations"], [original])
            self.assertEqual((row["measured_state"], row["status"], row["affects_promotion"]), ("UNMET", "UNMET", True))
        for token in (res["binding"]["binding_id"], original["cohort_ref"], "/candidates/0", "UNMET"):
            self.assertIn(token, res["report"])
        self.assertEqual(res["promoted"], ["AS"])
        return res

    def test_sibling_cohort_does_not_rebind_the_review(self):
        self.verify_original(extra_cohort=True)

    def test_comment_and_equivalent_connection_id_preserve_bound_conformer(self):
        res = self.verify_original(extra_cohort=True, edit="p.write_text(p.read_text().replace('edge_p ', 'same_link ')+'\\n# deposited comment\\n')")
        self.assertNotEqual(res["original_sha"], res["input"]["sha256"])

    def test_coordinate_and_connection_changes_get_distinct_conformers(self):
        for old, new in (("2.4 4.3 1", "2.6 4.3 1"), ("covale ", "hydrog ")):
            with self.subTest(change=new):
                res = self.exercise(edit=f"p.write_text(p.read_text().replace({old!r},{new!r}))")
                self.assertNotEqual(res["original_sha"], res["input"]["sha256"])
                self.assertEqual(res["formal"]["conformer_relation"], "new_conformer")
                self.assertFalse(res["formal"]["affects_promotion"])
                self.assertEqual(set(res["promoted"]), {"AG", "AS"})
