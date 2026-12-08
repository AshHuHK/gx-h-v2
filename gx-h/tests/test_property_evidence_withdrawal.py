"""Losing one original withholds exactly the readings that depended on it; the rest of the study is still delivered."""
import itertools
import json
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.p0 import (enzyme_report_projection, manifest, research_report, v62_outputs, v62_sources, v621_policy,
                        v623_chronology, v623_exposure, v6_decisions, v6_goal, v6_jobs)
from gx_core.persistence import store
from tests import test_conjunctive_claim_support as comparison
from tests import test_external_endpoint_and_reviews as external
from tests import test_handoff_sources as located
from tests import test_science_first_endpoint_sources as literature
from tests import test_v62_outputs as series, test_v6_named_ports as named_ports
from tests.test_enzyme_pipeline_v3 import lead, native_state
from tests.test_v6_decisions import bind_native_fixture, branch, draft as revision


class LostOriginals(unittest.TestCase):
    def test_a_damaged_or_withdrawn_original_in_any_form_takes_only_its_own_readings(self):
        # A JSON original with or without a declared scale: damaged before the close, damaged after it, or withdrawn.
        # The CSV original of this scenario declares no scale and feeds one job, so it takes the withdrawal path.
        forms = [*itertools.product((None, "1"), (False, "before", "after"), (False,)), (None, False, True)]
        for scale, damage, table in forms:
            with self.subTest(scale=scale, damage=damage, csv=table):
                study = external.ExternalReading()
                try:
                    study.exercise_original(scale=scale, damage=damage, csv_original=table)
                finally:
                    study.doCleanups()

    def comparison(self, *, derived):
        """A job compares an original with a standard, reading the original itself or a copy derived from it."""
        case = unittest.TestCase()
        self.addCleanup(case.doCleanups)
        folder = Path(case.enterContext(TemporaryDirectory()))
        case.enterContext(native_state(folder))
        db = case.enterContext(closing(store.open_store(folder / "gx.db")))
        case.enterContext(patch.object(series, "FIXTURE", comparison.comparison_package(folder)))
        (folder / "release").mkdir()
        (folder / "release/contracts").symlink_to(Path(series.__file__).resolve().parents[1] / "contracts")
        standard = folder / "standard.json"
        standard.write_text('{"value": 7}')
        run, original = series.start_series_goal(case, db, folder, readings={"value": 4},
                                                 extra_files=[{"role": "reference", "path": str(standard)}])
        files = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0])["files"]
        reference = next(f["artifact_ref"] for f in files if f["role"] == "reference")
        assets = ArtifactService(db)
        opened = v6_decisions.adopt(db, **bind_native_fixture(db, run, folder), decision=revision(
            {**branch("b"), "budget_limits": {"cpu_seconds": 60, "job_submissions": 1}}))["aliases"]["local:b"]
        operand = original
        if derived:
            # The same custody record the host writes for a slice or a transform of an original.
            operand = assets.publish_bytes(
                namespace=f"{run}/derived", rel_path="copy.json", run_id=run, kind="file", origin="INGEST",
                actor="operator", media_type="application/json", data=json.dumps({"value": 4}, indent=1).encode(),
                evidence_origin={"kind": "DERIVED_SAME_SOURCE", "parents": [original]}).artifact_ref
        # The next decision sees the operand once it has been observed in the run.
        v6_goal.record_observation(db, run, operand, source="operand")
        v6_goal.ensure_task(db, run)
        node = dict(op="add_node", node="local:compare", branch=opened, capability=series.METHOD,
                    inputs=[operand, reference], parameters={}, depends_on=[], question="Compare the two readings.")
        answer = v6_decisions.adopt(db, **bind_native_fixture(db, run, folder), decision=revision(node))
        case.run = run
        nid = answer["aliases"]["local:compare"]
        state = named_ports.NamedOutputs.settle(case, [nid], db)[nid]
        self.assertEqual(state["status"], "SUCCEEDED", dict(state))
        result, = manifest.read_manifest(db, state["job_id"])["completion"]["outputs"]
        v6_goal.ensure_task(db, run)
        call = lead(db, run, folder)
        rows, offset = [], 0
        while offset is not None:
            page = call("gx_read_artifact", {"ref": result["artifact_ref"], "endpoint_offset": offset})
            rows.extend(page["endpoint_rows"])
            offset = page["next_endpoint_offset"]
        call("gx_decide_revision", {"decision": {
            "rationale": "Compared the instruments.", "evidence_refs": [result["artifact_ref"]],
            "metric_refs": [f"{result['artifact_ref']}#{row['key']}" for row in rows],
            "ops": [{"op": "close_run", "reason": "Retain the comparative readings.", "claim_refs": [], "unresolved": []}]}})
        v6_jobs.advance(db, run)
        closed = v62_sources.head_seq(db)

        def report(name):
            paths = research_report.export(db, run, folder / name, {}, as_of_seq=closed)
            document = json.loads(Path(paths["result"]).read_bytes())
            return (document["goal_status"], {m["metric_id"]: m["value"] for m in document["report_view"]["metrics"]},
                    {r["metric_id"]: r["reason_code"] for r in document["final_decision"].get("withheld_readings", ())})

        everything = {"sample": 4, "reference": 7, "difference": -3, "absolute_difference": 3}
        self.assertEqual(report("sealed"), ("CLOSED", everything, {}))
        info = assets.describe(original)
        path = assets.resolve_path(info["namespace"], info["rel_path"])
        path.write_bytes(path.read_bytes().replace(b"4", b"9"))
        lost = dict.fromkeys(("sample", "difference", "absolute_difference"), "ARTIFACT_HASH_MISMATCH")
        self.assertEqual(report("recheck"), ("CLOSED", {"reference": 7}, lost))

    def test_damaged_original_takes_the_readings_computed_from_it(self):
        self.comparison(derived=False)

    # Open at e217d76: only the operand itself is checked, so a damaged original behind a derived copy keeps its support.
    @unittest.expectedFailure
    def test_damaged_original_behind_a_derived_copy_takes_the_readings_computed_from_the_copy(self):
        self.comparison(derived=True)


class RegisteredCells(unittest.TestCase):
    """A received reading of a table cell is found again by its identifier alone, whichever way the cell was addressed."""

    def setUp(self):
        self.study = located.ExternalLocators()
        self.addCleanup(self.study.doCleanups)
        self.study.setUp()

    def check(self, name, text, pointer, elsewhere, value):
        study = self.study
        original = study.folder / name
        original.write_text(text)
        ref = v62_outputs.ingest_measurement(study.db, study.run, source=name, scope="run", path=original,
            media_type="text/csv; header=present", metadata_path=study.meta, actor="operator")["artifact_ref"]
        pin = ArtifactService(study.db).describe(ref)
        activity = v62_outputs.classify(study.db, study.run, ref)

        def resolve(*keys):
            return v623_chronology.bound_external_readings(study.db, study.run, pin, list(keys), activity,
                                                           v62_sources.head_seq(study.db))
        reading, = resolve(pointer)
        self.assertEqual(reading["value"], value)
        self.assertEqual(resolve(reading["metric_ref"]), [], "an identifier nobody received identifies nothing")
        # e217d76 has no delivery that records a table cell, so the receipt is written with the product's own recorder.
        seat = {"run_id": study.run, "thread_id": "lead", "task_id": "task", "lease_id": "lease"}
        with store.transaction(study.db):
            v623_exposure._save(study.db, seat, "turn", name, "brief", [{"source_ref": ref, "external_endpoint": reading}],
                                stage="TURN_ACKNOWLEDGED")
        self.assertEqual(resolve(reading["metric_ref"]), [reading])
        self.assertEqual(resolve(pointer, reading["metric_ref"]), [reading])
        self.assertEqual(resolve(elsewhere, reading["metric_ref"]), [])

    def test_named_field_of_a_single_record(self):
        self.check("record.csv", "count,other\n4,9\n", "/count", "/other", 4)

    # Open at e217d76: the view is chosen from the locators, so an identifier alone reads the table as one named record.
    @unittest.expectedFailure
    def test_row_and_column_of_a_single_record(self):
        self.check("positional.csv", "count,other\n5,8\n", "/rows/1/0", "/rows/1/1", 5)

    # Open at e217d76: same cause; a table with several records has no named record at all.
    @unittest.expectedFailure
    def test_row_and_column_of_a_table_with_several_records(self):
        self.check("table.csv", "sample,value\na,6\nb,7\n", "/rows/2/1", "/rows/1/1", 7)


class ReviewedLiterature(unittest.TestCase):
    setUp = literature.LiteratureAtCursor.setUp
    extract = literature.LiteratureAtCursor.extract

    # Open at e217d76: the history shows the paper's custody state, the attribution asks whether the reader may endorse it.
    @unittest.expectedFailure
    def test_review_history_shows_the_paper_with_the_judgment_its_attribution_used(self):
        s = self.study
        extraction = self.extract(s.lead)
        s.call(s.lead, "gx_decide_revision", {"decision": external.draft(evidence=[extraction])}, "publish-original")
        v6_goal.record_observation(s.conn, s.run_id, self.ref, source="review")
        reviewer = s.next_actor("run")
        seen = s.call(reviewer, "gx_read_source", self.segment, "read")
        review = s.call(reviewer, "gx_review_evidence", dict(
            evidence_ref=extraction, receipt_id=seen["receipt_id"], quote_sha256_seen=seen["text_sha256"],
            verdict="SUPPORTED", note="Check the original."), "judge")["review_ref"]
        s.call(reviewer, "gx_decide_revision", {"decision": external.draft(evidence=[review])}, "publish-review")
        cursor = v62_sources.head_seq(s.conn)
        endorsable = {}
        # The Lead received the paper. The second reader did not, so it cannot endorse it.
        for seat in ("LEAD", "reader-without-a-receipt"):
            query = v62_sources.EvidenceQuery(s.conn, s.run_id, cursor, v621_policy.pinned(s.conn, s.run_id), seat)
            view = enzyme_report_projection.build_projection(s.conn, s.run_id, through_event=cursor, evidence_query=query)
            judged = query.assess(self.ref, "ENDORSE_QUALITATIVE")
            endorsable[seat] = judged.status
            self.assertEqual(bool(view["literature_attributions"]), judged.status == "ELIGIBLE", seat)
            shown, = (row["source_ref"] for row in view["literature_review_history"])
            self.assertEqual((shown["status"], shown["reason_code"]), (judged.status, judged.reason_code), seat)
        self.assertEqual(endorsable, {"LEAD": "ELIGIBLE", "reader-without-a-receipt": "INELIGIBLE"})


if __name__ == "__main__":
    unittest.main()
