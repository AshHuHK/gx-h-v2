"""Formal source citations and cohort populations survive equivalent presentation changes."""
import json
import tempfile
import tracemalloc
import unittest
from contextlib import closing
from pathlib import Path

from gx_core.artifacts import ArtifactService
from gx_core.p0 import enzyme_report_projection as enzymes, v62_outputs, v62_sources, v623_chronology
from gx_core.persistence import store
from tests import test_v62_outputs as series
from tests.test_enzyme_pipeline_v3 import native_state


class ExternalLocators(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(native_state(self.folder))
        self.db = self.enterContext(closing(store.open_store(self.folder / "gx.db")))
        self.run, self.ref = series.start_series_goal(
            self, self.db, self.folder, readings={"schema": "sensor/1", "count": 4, "other": 4})
        self.meta = self.folder / "acquisition.json"
        self.meta.write_text(json.dumps(series.acquired("sensor")))

    def acquire(self, ref):
        pin = ArtifactService(self.db).describe(ref)
        v62_outputs.ingest_measurement(self.db, self.run, source=ref, scope="run", path=None,
                                      artifact_ref=ref, expected_sha256=pin["sha256"], metadata_path=self.meta,
                                      actor="operator")
        activity = v62_outputs.classify(self.db, self.run, ref)
        return lambda *keys: v623_chronology.bound_external_readings(
            self.db, self.run, pin, list(keys), activity, v62_sources.head_seq(self.db))

    def test_direct_pointer_and_metric_id_identify_one_original(self):
        resolve = self.acquire(self.ref)
        original, = resolve("/count")
        self.assertEqual(resolve("/count", original["metric_ref"]), [original])
        self.assertEqual(resolve("/other", original["metric_ref"]), [])
        self.assertEqual(resolve(), [])

    def test_large_operand_digest_uses_bounded_memory_and_the_bound_sha(self):
        assets = ArtifactService(self.db)
        size = 16 * 1024 * 1024
        output = assets.publish_bytes(namespace=f"{self.run}/original", rel_path="large.bin", run_id=self.run,
            kind="file", origin="INGEST", actor="operator", data=b"x" * size,
            evidence_origin={"kind":"PRIMARY_ACQUIRED", "history_complete":True})
        pin = assets.describe(output.artifact_ref)
        query = v62_sources.EvidenceQuery.current(self.db, self.run, "LEAD")
        population = query.source(output.artifact_ref).provenance_basis["lineage"][0]
        tracemalloc.start()
        try:
            self.assertIsNone(query._original_integrity(pin, population))
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertLess(peak, size // 2)
        failed = query._original_integrity(dict(pin, sha256="0"*64), population)
        self.assertEqual((failed["reason_code"],failed["observed_sha256"]),
                         ("ARTIFACT_HASH_MISMATCH",pin["sha256"]))

    def test_csv_field_names_are_data_and_json_endpoint_declarations_remain_metadata(self):
        for name, media, text, expected, unit in [
            ("assay.csv", "text/csv; header=present",
             "endpoint,value,unit,index,schema,selection,rows\nresponse,4,8,7,3,2,6\n",
             {"/value":4,"/unit":8,"/index":7,"/schema":3,"/selection":2,"/rows":6,"/rows/1/1":4}, None),
            ("assay.json", "application/json",
             json.dumps({"schema":"assay/1","endpoint":{"unit":"nm","instrument":"sensor"},"value":4}),
             {"/value":4}, "nm"),
        ]:
            original = self.folder / name
            original.write_text(text)
            received = v62_outputs.ingest_measurement(self.db, self.run, source=name, scope="run", path=original,
                media_type=media, metadata_path=self.meta, actor="operator")
            ref = received["artifact_ref"]
            pin = ArtifactService(self.db).describe(ref)
            activity = v62_outputs.classify(self.db, self.run, ref)
            for key, value in expected.items():
                with self.subTest(name=name, pointer=key):
                    row, = v623_chronology.bound_external_readings(
                        self.db, self.run, pin, [key], activity, v62_sources.head_seq(self.db))
                    self.assertEqual((row["value"],row.get("unit")), (value,unit))

    def test_bound_csv_cell_and_unlocated_text(self):
        assets = ArtifactService(self.db)
        for name, media, content, value in [
            ("intake.csv", "text/csv; header=present", "count,other\n4,9\n", 4),
            ("notes.txt", "text/plain", "The count is 4.", None),
        ]:
            with self.subTest(name=name):
                original = self.folder / name
                original.write_text(content)
                observation = v62_outputs.ingest_measurement(self.db, self.run, source=name, scope="run", path=original,
                    media_type=media, metadata_path=self.meta, actor="operator")
                ref = observation["artifact_ref"]
                pin = assets.describe(ref)
                activity = v62_outputs.classify(self.db, self.run, ref)
                def resolve(*keys):
                    return v623_chronology.bound_external_readings(self.db, self.run, pin, keys,
                                                                   activity, v62_sources.head_seq(self.db))
                self.assertEqual(resolve(), [])
                rows = resolve("/count")
                self.assertEqual([r["value"] for r in rows], [] if value is None else [value])
                if value is not None:
                    self.assertEqual([r["value"] for r in resolve("/rows/1/0")], [value])
                self.assertEqual(assets.read_bytes(ref).decode(), content)


class CohortPopulation(unittest.TestCase):
    def project(self, cohorts):
        return enzymes._summarize_review_artifact("r", "sha", {
            "schema": "gx.glycosidase_activity_review/2", "cohorts": cohorts})

    def test_member_union_is_invariant_to_cohort_order(self):
        a = {"endpoint":"activity", "n_paired":2, "observed_log2_ratio_to_wt":{"A":None, "B":1}}
        b = {"endpoint":"activity", "n_paired":2, "observed_log2_ratio_to_wt":{"B":1, "C":1}}
        for ordered in [[a,b], [b,a]]:
            self.assertEqual(self.project(ordered)["per_endpoint_paired"], {"activity":3})

    def test_each_condition_tracks_its_own_absolute_pairs_and_finite_effects(self):
        cohorts = [
            {"endpoint":"activity", "conditions":{"ph":7}, "variants":{"A":3,"B":5}, "n_paired":2,
             "observed_log2_ratio_to_wt":{"A":None,"B":1}},
            {"endpoint":"activity", "conditions":{"ph":7}, "variants":{"B":5,"C":4}, "n_paired":2,
             "observed_log2_ratio_to_wt":{"B":1,"C":2}},
            {"endpoint":"activity", "conditions":{"ph":8}, "variants":{"A":3}, "n_paired":0,
             "observed_log2_ratio_to_wt":{}},
        ]
        for ordered in (cohorts, list(reversed(cohorts))):
            counts = {g["conditions"]["ph"]:g["counts"] for g in self.project(ordered)["condition_populations"]}
            self.assertEqual(counts, {7:{"absolute":3,"paired":3,"log2_effect":2},
                                      8:{"absolute":1,"paired":0,"log2_effect":0}})

    def test_shared_dimension_without_target_match_does_not_merge_assays(self):
        cohorts = [{"endpoint":name, "conditions":{"ph":7}, "n_paired":1,
                    "stage_classification":{"dimension":"rate","measurement_stage":"initial"},
                    "observed_log2_ratio_to_wt":{"A":1}} for name in ("isozyme_one","isozyme_two")]
        groups = self.project(cohorts)["condition_populations"]
        self.assertEqual([g["source_endpoints"] for g in groups], [["isozyme_one"],["isozyme_two"]])
        self.assertTrue(all("scope_basis" not in g for g in groups))

    def test_archived_counts_without_members_preserve_each_group(self):
        a, b = ({"endpoint":"activity", "n_paired":i} for i in (1,2))
        for ordered in [[a,b], [b,a]]:
            rev = self.project(ordered)
            self.assertEqual(rev["per_endpoint_paired"], {"activity":None})
            self.assertEqual(sorted(group["counts"]["paired"] for group in rev["endpoint_cohorts"]), [1,2])
