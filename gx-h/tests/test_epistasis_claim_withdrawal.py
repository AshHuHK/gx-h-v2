"""Exercise the signed epistasis worker and its projections at two evidence cursors."""
from contextlib import closing, contextmanager
import json
from pathlib import Path
import tempfile
import unittest

from gx_core.artifacts import ArtifactService
from gx_core.p0 import enzyme_report_projection, research_report, v6_decisions, v6_goal, v6_jobs, v62_sources
from gx_core.persistence import store
from tests.frozen_method_fixture import frozen_options
from test_enzyme_pipeline_v3 import _admit_study, _run_review_node, lead, native_state
from test_track22_batch1 import _write_epistasis_inputs


@contextmanager
def study(work):
    records = [{"variant_id": variant, "value": value, "row_id": str(i), "source_ref": "assay-plate",
                "stage": "initial_rate_kinetics", "condition_key": "one", "endpoint": "kcat", "unit": "s^-1"}
               for i, (variant, value) in enumerate((("WT", 1), ("A", 2), ("B", 2), ("AB", 1), ("AB", 8)))]
    paths = _write_epistasis_inputs(work / "inputs", {"records": records})
    state, rid = _admit_study(work, run_key="withdrawal", goal="Review the supplied observations and predictions.",
                              input_files=[{"role": role, "path": str(path)} for role, path in paths.items()],
                              extra_spec={"capability_collections": ["enzyme_activity"],
                                          "capability_options": frozen_options("enzyme-epistasis-review@4")})
    with native_state(state), closing(store.open_store(state / "gx.db")) as db:
        files = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()[0])["files"]
        refs = {entry["role"]: entry["artifact_ref"] for entry in files}
        source = refs["measurements"]
        assets = ArtifactService(db)
        data = assets.read_bytes(source)
        sid = v62_sources.persist_index(db, rid, source, assets.describe(source)["sha256"], "measurements.json",
                                        "json", len(data), {}, v62_sources.document_index(data, "json"))
        node = _run_review_node(db, rid, state, capability="enzyme-epistasis-review@4",
                                inputs=[refs[k] for k in paths], branch_name="review", node_name="experiment")
        assert node["status"] == "SUCCEEDED", node
        yield db, rid, state, refs, sid, node


def project(db, rid, ref, cursor):
    full = enzyme_report_projection.build_projection(db, rid, through_event=cursor, zh=False)
    run = db.execute("SELECT * FROM runs WHERE run_id=?", (rid,)).fetchone()
    goal = db.execute("SELECT * FROM v6_goals WHERE run_id=?", (rid,)).fetchone()
    events = [e for e in v6_goal._events(db, rid, 0) if e["event_id"] <= cursor]
    packet = v6_goal._brief(db, run, goal, v6_decisions.head(db, rid), events, cursor, None)
    return {"review": full["epistasis_reviews"][0], "homepage": full["grounded_summary"],
            "brief": packet.get("enzyme_endpoint_reviews", []),
            "settled": [o for o in packet["observations"] if o.get("artifact_ref") == ref]}


def exercise(work):
    with study(work) as (db, rid, state, refs, sid, node):
        ref = node["result_ref"]
        assets = ArtifactService(db)
        original = assets.read_bytes(ref)
        v6_goal.ensure_task(db, rid)
        call = lead(db, rid, state)
        offset = 0
        metric_refs = []
        while offset is not None:
            page = call("gx_read_artifact", {"ref": ref, "endpoint_offset": offset})
            metric_refs.extend(f"{ref}#{row['key']}" for row in page["endpoint_rows"])
            offset = page["next_endpoint_offset"]
        cursor = v62_sources.head_seq(db)
        old = project(db, rid, ref, cursor)
        with store.transaction(db):
            store.transition(db, machine="source", subject_id=sid, to_state="RETRACTED", actor="instrument")
        current = project(db, rid, ref, v62_sources.head_seq(db))
        replay = project(db, rid, ref, cursor)
        call("gx_decide_revision", {"decision": {"rationale": "Review completed.", "metric_refs": metric_refs,
             "evidence_refs": [ref], "ops": [{"op": "close_run", "reason": "Compare the available evidence.",
                                              "claim_refs": [], "unresolved": []}]}})
        v6_jobs.advance(db, rid)
        assert db.execute("SELECT status FROM v6_goals WHERE run_id=?", (rid,)).fetchone()[0] == "CLOSED"
        paths = research_report.export(db, rid, work / "export", {"command": "gx-p0 research"})
        assert assets.read_bytes(ref) == original
        return old, current, replay, json.loads(Path(paths["result"]).read_bytes()), Path(paths["report"]).read_text()


class EpistasisClaimWithdrawal(unittest.TestCase):
    def test_default_reexport_after_withdrawal_preserves_the_close_edition(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        db, rid, state, _, sid, node = self.enterContext(study(work))
        ref = node["result_ref"]
        original = ArtifactService(db).read_bytes(ref)
        v6_goal.ensure_task(db, rid)
        call = lead(db, rid, state)
        page = call("gx_read_artifact", {"ref": ref, "endpoint_offset": 0})
        call("gx_decide_revision", {"decision": {"rationale": "Review finished.", "evidence_refs": [ref],
             "metric_refs": [f"{ref}#{row['key']}" for row in page["endpoint_rows"]],
             "ops": [{"op": "close_run", "reason": "Retain the scoped observations.", "claim_refs": [], "unresolved": []}]}})
        v6_jobs.advance(db, rid)
        args = (db, rid, work / "export", {"command": "gx-p0 research"})
        old = research_report.export(*args)
        old_result, old_report = Path(old["result"]).read_bytes(), Path(old["report"]).read_bytes()
        measured, = json.loads(old_result)["enzyme_formal_summary"]["epistasis_reviews"]
        self.assertEqual(measured["target_endpoint_status"], "ASSESSED")
        self.assertEqual(measured["quads"][0]["experimental_measurements"][0]["operands"]["ab"], 4.5)
        with store.transaction(db):
            store.transition(db, machine="source", subject_id=sid, to_state="RETRACTED", actor="instrument")
        latest = research_report.export(*args)
        self.assertNotEqual(latest["report"], old["report"])
        current, = json.loads(Path(latest["result"]).read_bytes())["enzyme_formal_summary"]["epistasis_reviews"]
        self.assertEqual((current["target_endpoint_status"], current["target_endpoint_reason_code"]),
                         ("UNASSESSED", "SOURCE_RETRACTED"))
        self.assertEqual(current["quads"][0]["experimental_measurements"], [])
        self.assertNotIn("mean · 4.5 ·", Path(latest["report"]).read_text())
        self.assertEqual((Path(old["result"]).read_bytes(), Path(old["report"]).read_bytes()), (old_result, old_report))
        self.assertEqual(ArtifactService(db).read_bytes(ref), original)
        self.assertEqual(research_report.export(*args)["result"], latest["result"])

    def test_measurements_withdrawn_after_successful_epistasis_job(self):
        with tempfile.TemporaryDirectory() as directory:
            old, current, replay, result, markdown = exercise(Path(directory))
        self.assertEqual(replay, old)
        before = old["review"]
        self.assertEqual((before["target_endpoint_status"], before["n_target_observed_variants"]), ("ASSESSED", 3))
        old_quad, = before["quads"]
        self.assertEqual(old_quad["experimental_measurements"][0]["operands"]["ab"], 4.5)
        after = current["review"]
        final, = result["enzyme_formal_summary"]["epistasis_reviews"]
        self.assertEqual(final, after)
        self.assertEqual((after["target_endpoint_status"], after["target_endpoint_reason_code"]),
                         ("UNASSESSED", "SOURCE_RETRACTED"))
        self.assertIsNone(after["n_observed_variants"])
        self.assertIsNone(after["n_target_observed_variants"])
        self.assertEqual(after["evidence_summary"], [])
        quad, = after["quads"]
        self.assertTrue(old_quad["model_predictions"])
        self.assertEqual(quad["model_predictions"], old_quad["model_predictions"])
        self.assertEqual(quad["experimental_measurements"], [])
        self.assertEqual(quad["summary"]["experimental_target_stage_status"], "UNASSESSED")
        self.assertFalse(quad["summary"].get("experimental_outcomes_by_condition"))
        self.assertEqual(quad["summary"]["adjudication"], "UNASSESSED")
        card, = current["brief"]
        self.assertEqual(card["target_endpoint_status"], "UNASSESSED")
        self.assertEqual(card["target_endpoint_reason_code"], "SOURCE_RETRACTED")
        self.assertIsNone(card["n_target_observed_variants"])
        self.assertEqual(card["quads"], after["quads"])
        pins = card["claim_support"]["observations"]["inputs"]
        self.assertEqual({p["role"]: p["status"] for p in pins}, {"panel": "ELIGIBLE", "measurements": "INELIGIBLE"})
        settled, = current["settled"]
        self.assertNotIn("4.5", json.dumps(settled.get("evidence_summary", [])))
        self.assertFalse(any(r["id"] == "n_target_observed_variants" for r in settled.get("endpoint_rows", ())))
        self.assertNotIn("observation", settled)
        measured_before, = old["brief"]
        self.assertEqual(measured_before["n_target_observed_variants"], 3)
        self.assertIn("UNASSESSED", current["homepage"])
        self.assertNotIn("4.5", current["homepage"])
        for table in (result["formal_readings"], result["report_view"]["metrics"]):
            ids = {row["metric_id"] for row in table}
            self.assertTrue({"n_variants", "n_epistasis_quads"} <= ids)
            self.assertFalse({"n_observed_variants", "n_target_observed_variants"} & ids)
        self.assertIn("SOURCE_RETRACTED", markdown)
        self.assertNotIn("| n_target_observed_variants |", markdown)
        self.assertNotIn("ab=4.5", markdown)
        self.assertNotIn("mean · 4.5 ·", markdown)
        output, = result["jobs"][0]["outputs"]
        self.assertNotIn("evidence_summary", output)
        self.assertEqual(output["experimental_support"], {"status": "UNASSESSED", "reason_code": "SOURCE_RETRACTED"})


if __name__ == "__main__":
    unittest.main()
