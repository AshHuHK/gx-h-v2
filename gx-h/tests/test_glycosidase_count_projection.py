"""Drive the signed enzymatic review and compare host views with its emitted counts."""
import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from acceptance.v622.test_close import close_decision
from gx_core.artifacts import ArtifactService
from gx_core.p0 import enzyme_report_projection, v62_lead, v62_sources, v6_goal, v6_jobs
from gx_core.persistence import store
from tests import test_review_claim_dependencies as fixture
from tests.test_endpoints_enzyme_and_sources import export, withdraw
from tests.test_enzyme_pipeline_v3 import _admit_study, _run_review_node, lead, native_state


class SignedCohortCounts(unittest.TestCase):
    def test_worker_pair_counts_and_target_effects_reach_report_and_brief(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        files = fixture._nth1_archived_files(work)
        target = dict(endpoint="residual_activity_pct", unit="%", residual_reference="unheated control",
                      measurement_stage="post_preheat_residual_activity",
                      conditions=dict(preheat_temperature_c=60, preheat_ph=7, preheat_duration_minutes=30,
                                      assay_temperature_c=30, assay_ph=7, assay_substrate_id="CHEBI:16551"))
        files["review_context"] = work / "context.json"
        context = fixture._nth1_context_doc()
        context["target_endpoint"] = dict(target, provenance={"source": "assay plan"})
        files["review_context"].write_text(json.dumps(context))
        assay = json.loads(files["measurements"].read_bytes())
        reports = [("unpaired", None, 50, "%", (1, 0, 0)), ("zero", 100, 0, "%", (1, 1, 0)),
                   ("wtzero", 0, 10, "%", (1, 1, 0)), ("pct", 100, 50, "%", (1, 1, 1)), ("fraction", 1, .5, "fraction", (1, 1, 1)), ("mixed", 100, 50, "%", (1, 1, 1))]
        for label, wt, val, unit, _ in reports:
            row = dict(target, unit=unit, variants={"F388M": val}, wt=wt,
                       source="assay", source_row_id=label, selection="measured")
            if unit == "fraction":
                row["endpoint"] = "residual_activity_fraction"
            # Two independent determinations of the same variant still count one paired variant.
            rows = [row, dict(row, source_row_id="replicate")] if label == "pct" else [row]
            if label == "mixed":
                rows += [dict(row, endpoint="residual_activity_fraction", unit="fraction", wt=1,
                              variants={"F388M":.5}, source_row_id="fraction-form"),
                         dict(row, conditions=dict(row["conditions"], preheat_temperature_c=65), source_row_id="65C")]
            files[label] = work / (label + ".json")
            files[label].write_text(json.dumps(dict(assay, cohorts=[], stage_cohorts=rows)))
        state, rid = _admit_study(work, run_key="counts", goal="Review observed enzyme activity.",
                                 frozen_method="glycosidase-activity-review@6",
                                 input_files=[dict(role=k, path=str(p)) for k, p in files.items()],
                                 extra_spec={"capability_collections": ["enzyme_activity"]})
        self.enterContext(native_state(state))
        db = self.enterContext(closing(store.open_store(state / "gx.db")))
        inp = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()[0])
        refs = {f["role"]: f["artifact_ref"] for f in inp["files"]}
        outputs = {}
        for label, *_ in reports:
            ins = [refs[label if r == "measurements" else r] for r in fixture.ReviewClaimDependencies.order]
            job = _run_review_node(db, rid, state, capability="glycosidase-activity-review@6", inputs=ins,
                                   branch_name=label, node_name="review"+label)
            self.assertEqual(job["status"], "SUCCEEDED")
            outputs[label] = job["result_ref"]
        v6_goal.ensure_task(db, rid)
        brief = json.loads(db.execute("SELECT snapshot_json FROM research_contexts WHERE run_id=? "
                                      "ORDER BY event_cursor DESC LIMIT 1", (rid,)).fetchone()[0])
        # Exercise the shorter card seen on the next Lead turn.
        from gx_core.domain import ids
        from gx_core.p0.v6_native import PREFIX
        limit = len(ids.canonical_json(brief).encode()) + len(PREFIX.encode()) - 1
        _, compact = v62_lead.deliver(db, brief, limit)
        self.assertIn("full_brief_ref", compact)
        self.assertTrue(compact["enzyme_endpoint_reviews"])
        for card in compact["enzyme_endpoint_reviews"]:
            source = ArtifactService(db).read_json(card["artifact_ref"])["target_endpoint_evaluation"]
            self.assertEqual(card["target_counts"], dict(
                absolute=source["n_target_absolute_variants"], paired=source["n_target_paired_variants"],
                log2_effect=source["n_target_log2_effect_variants"]))
        call = lead(db, rid, state)
        decision = close_decision(list(outputs.values()))
        decision["metric_refs"] = []
        for ref in outputs.values():
            page = call("gx_read_artifact", {"ref": ref, "endpoint_offset": 0})
            decision["metric_refs"].append(ref+"#"+page["endpoint_rows"][0]["key"])
        call("gx_decide_revision", {"decision": decision})
        v6_jobs.advance(db, rid)
        doc, md = export(db, rid, work)
        self.assertEqual(doc["goal_status"], "CLOSED")
        projected = {row["artifact_ref"]: row for row in doc["enzyme_formal_summary"]["reviews"]}
        brief = enzyme_report_projection.endpoint_brief(db, rid, v62_sources.head_seq(db), [*refs.values(), *outputs.values()])
        cards = {card["artifact_ref"]: card for card in brief}
        for label, wt, raw, unit, expected in reports:
            ref = outputs[label]
            signed = ArtifactService(db).read_json(ref)
            with self.subTest(label=label):
                for c in signed["stage_cohorts"]:
                    self.assertEqual(tuple(c[k] for k in ("n_observed", "n_paired", "n_log2_effects")), expected)
                counts = dict(zip(("absolute", "paired", "log2_effect"), expected))
                self.assertEqual(projected[ref]["target_counts"], counts)
                self.assertEqual(cards[ref]["target_counts"], counts)
                self.assertEqual(projected[ref]["per_endpoint_paired"],
                                 {c["endpoint"]:expected[1] for c in signed["stage_cohorts"]})
                if label == "mixed":
                    populations = {g["conditions"]["preheat_temperature_c"]:g
                                   for g in projected[ref]["condition_populations"]}
                    self.assertEqual(set(populations), {60,65})
                    self.assertEqual(populations[60]["source_endpoints"],
                                     ["residual_activity_fraction","residual_activity_pct"])
                    self.assertEqual(populations[60]["scope_basis"], "WORKER_MATCHED_TARGET")
                    self.assertEqual(populations[65]["source_endpoints"], ["residual_activity_pct"])
                    self.assertEqual([g["counts"] for g in populations.values()], [counts, counts])
                self.assertIn(ref, md)
        withdraw(db, rid, refs["zero"], "json")
        current, _ = export(db, rid, work)
        withdrawn = {row["artifact_ref"]: row for row in current["enzyme_formal_summary"]["reviews"]}
        self.assertNotIn("target_counts", withdrawn[outputs["zero"]])
        self.assertEqual(withdrawn[outputs["zero"]]["per_endpoint_paired"], {})
        self.assertEqual(withdrawn[outputs["fraction"]]["target_counts"]["paired"], 1)
