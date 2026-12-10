"""Stage cohorts of glycosidase-activity reviews @3 to @5, read with the counts @6 writes.

Those workers counted every observed variant of a stage cohort as paired, and kept a log2 ratio for each, None where
the cohort has no WT value. @6 counts observed and paired variants apart: they are paired only when the cohort has a
WT value. Each old cohort is read with @6's counts from what it recorded (upcasters), where review documents are
read, and is then counted like any other cohort.
"""
import json
import runpy
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from adapters.scientific import enzyme_claims
from gx_core.artifacts import ArtifactService
from gx_core.p0 import enzyme_report_projection, upcasters, v62_sources
from gx_core.persistence import store
from tests.test_enzyme_pipeline_v3 import (PLUGINS, _admit_study, _nth1_archived_files, _nth1_context_doc,
                                           _run_review_node, native_state)
from tests import test_review_claim_dependencies as review_claims

OLD_WORKERS = ("1.2.0", "1.3.0", "1.4.0")  # glycosidase-activity-review @3, @4, @5
SPLIT_WORKER = "1.5.0"  # @6
SPLIT = ("n_observed", "n_paired", "n_log2_effects", "observed_log2_ratio_to_wt")
STAGE = {"endpoint": "rate_at_timepoint", "unit": "s^-1", "measurement_stage": "continuous_reaction_timepoint_rate",
         "conditions": {"substrate_id": "CHEBI:16551", "temperature_c": 60, "ph": 7.0, "timepoint_minutes": 30},
         "source": "assay", "selection": "measured"}
PANEL = dict.fromkeys("ABCD", {})


def compare_cohort(version):
    """How one signed review worker version builds a stage cohort from a measured one."""
    compare = runpy.run_path(str(PLUGINS / f"org.gx.glycosidase-activity/{version}/job-scripts/review.py"))["compare_cohort"]
    return lambda cohort: compare(cohort, PANEL, {}, None, False, False, legacy_kinetic=False)


def measured(variants, **wt):
    return dict(STAGE, variants=variants, **wt)


class UnsplitStageCohorts(unittest.TestCase):
    def test_each_old_cohort_is_read_with_the_counts_the_split_worker_writes_for_the_same_measurement(self):
        split = compare_cohort(SPLIT_WORKER)
        for version in OLD_WORKERS:
            old = compare_cohort(version)
            for wt in ({}, {"wt": None}, {"wt": 0}, {"wt": 2.5}):
                for variants in ({"A": 4.2, "B": 0.0, "C": None, "D": 1.0}, {"A": 4.2}, {"C": None}, {}):
                    cohort = measured(variants, **wt)
                    recorded = old(cohort)
                    with self.subTest(version=version, wt=wt, variants=variants):
                        self.assertNotIn("n_observed", recorded)
                        read, = upcasters.unsplit_stage_cohorts({"stage_cohorts": [recorded]})["stage_cohorts"]
                        self.assertEqual({k: read[k] for k in SPLIT}, {k: v for k, v in split(cohort).items() if k in SPLIT})
                        # Nothing else of the recorded cohort changes.
                        self.assertEqual({k: v for k, v in read.items() if k not in SPLIT},
                                         {k: v for k, v in recorded.items() if k not in SPLIT})

    def test_without_a_wt_value_the_observed_variants_are_not_paired(self):
        recorded = compare_cohort("1.3.0")(measured({"A": 4.2, "B": 0.0}))
        self.assertEqual((recorded["n_paired"], recorded["observed_log2_ratio_to_wt"]), (2, {"A": None, "B": None}))
        read, = upcasters.unsplit_stage_cohorts({"stage_cohorts": [recorded]})["stage_cohorts"]
        self.assertEqual({k: read[k] for k in SPLIT}, {"n_observed": 2, "n_paired": 0, "n_log2_effects": 0,
                                                       "observed_log2_ratio_to_wt": {}})

    def test_documents_and_cohorts_that_recorded_split_counts_are_read_as_recorded(self):
        split = compare_cohort(SPLIT_WORKER)(measured({"A": 4.2}, wt=2.5))
        kinetic = {"endpoint": "kcat", "n_paired": 1, "observed_log2_ratio_to_wt": {"A": 1.0}}
        review = {"schema": "gx.glycosidase_activity_review/3", "cohorts": [kinetic], "stage_cohorts": [split]}
        read = upcasters.unsplit_stage_cohorts(review)
        self.assertEqual(read, review)
        self.assertIs(read["cohorts"], review["cohorts"])
        self.assertIs(read["stage_cohorts"][0], split)
        for document in ({"schema": "gx.glycosidase_activity_review/2", "cohorts": [kinetic]},
                         {"schema": "gx.glycosidase_activity_review/3", "stage_cohorts": None}):
            with self.subTest(document=document):
                self.assertIs(upcasters.unsplit_stage_cohorts(document), document)

    def test_old_and_split_cohorts_of_one_scope_count_their_distinct_members(self):
        old = compare_cohort("1.3.0")(measured({"A": 4.2, "B": 0.0}, wt=2.5))
        split = compare_cohort(SPLIT_WORKER)(dict(measured({"B": 0.0, "C": 1.0}, wt=2.5), source_row_id="later"))
        unpaired = compare_cohort("1.3.0")(dict(measured({"A": 4.2, "D": 1.0}),
                                                conditions=dict(STAGE["conditions"], temperature_c=20)))
        _, populations, paired = enzyme_claims.cohort_populations(upcasters.unsplit_stage_cohorts(
            {"schema": "gx.glycosidase_activity_review/3", "stage_cohorts": [old, split, unpaired]}))
        self.assertEqual({p["conditions"]["temperature_c"]: p["counts"] for p in populations},
                         {60: {"absolute": 3, "paired": 3, "log2_effect": 2},
                          20: {"absolute": 2, "paired": 0, "log2_effect": 0}})
        self.assertEqual(paired, {"rate_at_timepoint": 3})


class SignedOldReview(unittest.TestCase):
    """A review signed by @4, read where the brief and the report read reviews."""

    def test_stage_cohorts_of_a_signed_old_review_reach_the_report_with_split_counts(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        files = _nth1_archived_files(work)
        measurements = json.loads(files["measurements"].read_bytes())
        measurements["stage_cohorts"] = [
            measured({"K461E": 4.2, "F388M": 0.0}, wt=2.5),
            dict(measured({"K461E": 4.2, "F388M": 0.0}), conditions=dict(STAGE["conditions"], temperature_c=20))]
        files["measurements"] = work / "stages.json"
        files["measurements"].write_text(json.dumps(measurements))
        files["review_context"] = work / "context.json"
        files["review_context"].write_text(json.dumps(_nth1_context_doc()))
        state, run = _admit_study(work, run_key="old-stages", goal="Compare the measured stages with the predictions.",
                                  frozen_method="glycosidase-activity-review@4",
                                  input_files=[{"role": role, "path": str(path)} for role, path in files.items()],
                                  extra_spec={"capability_collections": ["enzyme_activity"]})
        self.enterContext(native_state(state))
        db = self.enterContext(closing(store.open_store(state / "gx.db")))
        refs = {f["role"]: f["artifact_ref"] for f in json.loads(
            db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0])["files"]}
        node = _run_review_node(db, run, state, capability="glycosidase-activity-review@4",
                                inputs=[refs[role] for role in review_claims.ReviewClaimDependencies.order],
                                branch_name="stages", node_name="review_stages")
        self.assertEqual(node["status"], "SUCCEEDED")
        signed = ArtifactService(db).read_json(node["result_ref"])
        self.assertEqual([(c["n_paired"], "n_observed" in c) for c in signed["stage_cohorts"]], [(2, False), (2, False)])
        summary = enzyme_report_projection.build_projection(db, run, through_event=v62_sources.head_seq(db))
        review, = summary["reviews"]
        self.assertEqual({p["conditions"]["temperature_c"]: p["counts"] for p in review["condition_populations"]},
                         {60: {"absolute": 2, "paired": 2, "log2_effect": 1},
                          20: {"absolute": 2, "paired": 0, "log2_effect": 0}})
        self.assertEqual(review["per_endpoint_paired"], {"rate_at_timepoint": 2})
        lines = enzyme_report_projection.render_markdown(summary).splitlines()
        for counts in ("2 / 2 / 1", "2 / 0 / 0"):
            self.assertEqual(len([line for line in lines if line.startswith("- rate_at_timepoint")
                                  and line.endswith("absolute / WT-paired / finite log₂: " + counts)]), 1, counts)


if __name__ == "__main__":
    unittest.main()
