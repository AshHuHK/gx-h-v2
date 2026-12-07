"""Freeze real CPU readings, settle, close and inspect the exported scope decisions."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import test_frozen_contract_adjudication as fixture
from tests import test_track25_evaluation_roles as roles
from tests import test_v62_outputs as series
from tests.test_track25_consensus_families import criteria


class ScopedReadings(unittest.TestCase):
    def dispatch(self, document, claims, specs):
        host = fixture.FrozenClaims()
        package = shutil.copytree(
            series.FIXTURE, Path(self.enterContext(tempfile.TemporaryDirectory())) / "reader"
        )
        file = package / "series.json"
        manifest = json.loads(file.read_bytes())
        manifest["manifest"]["outputs"][0]["metric_specs"] = specs
        file.write_text(json.dumps(manifest))
        original = series.start_series_goal

        def start(*args, **kwargs):
            return original(*args, **{**kwargs, "readings": document})

        with patch.object(series, "FIXTURE", package), patch.object(series, "start_series_goal", start):
            try:
                result, md, brief = host.dispatch(claims)
            finally:
                host.doCleanups()
        self.assertEqual(result["goal_status"], "CLOSED")
        formal = {r["dimension"]: r for r in result["evidence_table"]["rows"] if r.get("required_claim")}
        settled = {
            r["dimension"]: r for job in brief["scientific_settlements"] for r in job["required_claim_assessments"]
        }
        for name, row in formal.items():
            self.assertEqual(
                (row["claim_binding_id"], row["status"]),
                (settled[name]["claim_binding_id"], settled[name]["status"]),
            )
            self.assertIn(name, md)
        return formal, result["evidence_table"]["claim_scope_adjudications"]

    def test_explicit_pointer_uses_bound_scale_and_worker_comment_does_not_replace_value(self):
        spec = dict(
            op="decimal/1",
            pointer="/fraction",
            reader="json/1",
            unit="percent",
            quantity_kind="coverage",
            scale=100,
            source_unit="fraction",
            places=0,
        )
        rule = dict(output_name="mean.json", operator=">=", threshold=75, unit="percent", metric_id="coverage")
        doc = {"fraction": 0.8, "reported": {"value": 10, "raw_value": "99.9", "unit": "percent"}}
        rows, _ = self.dispatch(
            doc,
            {
                "implicit": rule,
                "explicit": dict(rule, pointer="/fraction"),
                "same_endpoint_other_claim": dict(
                    rule, metric_id="coverage_alias", pointer="/fraction", quantity_kind="coverage"
                ),
                "reported": dict(rule, pointer="/reported"),
            },
            {"coverage": spec},
        )
        for name in ("implicit", "explicit", "same_endpoint_other_claim"):
            with self.subTest(claim=name):
                self.assertEqual(
                    (rows[name]["value"], rows[name]["unit"], rows[name]["status"]), (80, "percent", "MET")
                )
        self.assertEqual((rows["reported"]["value"], rows["reported"]["status"]), (10, "UNMET"))
        self.assertEqual(rows["reported"]["reported_raw_value"], "99.9")
        self.assertEqual(rows["reported"]["source_pointer"], "/reported")

    def test_presentation_is_rounded_only_after_comparison(self):
        spec = dict(
            op="decimal/1",
            pointer="/fraction",
            reader="json/1",
            unit="percent",
            scale=100,
            source_unit="fraction",
            places=0,
        )
        rule = dict(output_name="mean.json", operator=">=", threshold=10, unit="percent", metric_id="coverage")
        rows, _ = self.dispatch({"fraction": 0.09996}, {"rounded": rule}, {"coverage": spec})
        r = rows["rounded"]
        self.assertEqual((r["value"], r["raw_display"], r["status"]), (9.996, "10 percent", "UNMET"))
        self.assertEqual(float(r["comparison_value"]), 9.996)
        self.assertEqual(r["comparison_unit"], "percent")

    def test_equivalent_typed_scopes_have_one_decision(self):
        spec = dict(
            op="integer/1", pointer="/score", reader="json/1", unit="1", places=0, scope={"sample": "/sample"}
        )
        rule = dict(output_name="mean.json", operator=">=", threshold=1, unit="1", metric_id="score")
        rows, scopes = self.dispatch(
            {"score": 3, "sample": 2},
            {
                "passed": dict(rule, scope={"sample": 2}),
                "failed": dict(rule, scope={"sample": 2.0}, threshold=4),
                "text": dict(rule, scope={"sample": "2"}),
                "boolean": dict(rule, scope={"sample": True}),
            },
            {"score": spec},
        )
        self.assertEqual(
            {k: r["status"] for k, r in rows.items()},
            {"passed": "MET", "failed": "UNMET", "text": "UNASSESSED", "boolean": "UNASSESSED"},
        )
        self.assertCountEqual(
            [(s["status"], set(s["claims"])) for s in scopes],
            [("UNMET", {"passed", "failed"}), ("UNASSESSED", {"text"}), ("UNASSESSED", {"boolean"})],
        )

    def test_percentage_and_measurement_scope_at_export(self):
        host = roles.RoleEvidenceExport()
        self.addCleanup(host.doCleanups)
        s, work = host.study()
        rule = criteria(1, False, direct=False)
        rule["dimensions"]["site_contact"].update(required=True, min_hotspot_coverage=0.75, min_hotspot_hits=1)
        rule["confidence_gates"] = [
            dict(
                metric="iptm", operator="ge", threshold=0.75, scope="complex", required=True, origin="pi_specified"
            )
        ]
        host.criteria = host.publish(s, "frozen.json", host.validate(rule), "gx_evaluation_criteria")
        inputs = [
            ("PERCENT", 25, "percent", 0.9, 0.2),
            ("FRACTION", 0.25, "1", 0.9, 0.2),
            ("COMPLEX", 90, "%", 0.9, 0.2),
            ("MONOMER", 90, "%", 0.2, 0.9),
        ]
        publications = []
        for candidate, value, unit, monomer, complex_ in inputs:
            row = host.row(candidate, candidate, "candidate_eval")
            row["scores"] = [
                dict(metric="hotspot_hits", value=2),
                dict(metric="hotspot_coverage", value=value, unit=unit),
                dict(metric="iptm", value=monomer, scope={"applicable_scope": "monomer_geometry"}),
                dict(metric="iptm", value=complex_, scope={"applicable_scope": "complex_site_and_pose"}),
            ]
            for sc in row["scores"]:
                sc["capability"] = "instrument@25"
            publications.append(row)
        host.settle(s, "job", "instrument", {"readings.json": host.cohort(publications)})
        result, _ = host.export(s, work)
        rows = result["evidence_table"]["rows"]
        verdicts = {r["candidate"]: r["molecule_verdict"] for r in result["molecule_adjudications"]}
        for candidate, value, unit, monomer, complex_ in inputs:
            with self.subTest(candidate=candidate):
                data = [r for r in rows if r.get("candidate") == candidate]
                (coverage,) = [r for r in data if r["metric_id"] == "hotspot_coverage"]
                self.assertEqual(
                    (coverage["value"], coverage["unit"], coverage["status"]),
                    (value, unit, "UNMET" if candidate in ("PERCENT", "FRACTION") else "MET"),
                )
                self.assertCountEqual(
                    [(r["value"], r["status"]) for r in data if r["metric_id"] == "iptm"],
                    [(monomer, "OBSERVED_NO_THRESHOLD"), (complex_, "MET" if complex_ >= 0.75 else "UNMET")],
                )
                self.assertEqual(verdicts[candidate], "PROMOTABLE" if candidate == "MONOMER" else "UNMET")

    def test_ratio_units_and_intrinsic_acidity_on_a_bound_cpu_endpoint(self):
        count = dict(op="ratio/1", numerator="/n", denominator="/d", reader="json/1", places=1)
        specs = {
            "by_percent": dict(count, unit="percent"),
            "by_ratio": dict(count, unit="1"),
            "acidity": dict(op="decimal/1", pointer="/ph", reader="json/1", unit="pH", places=1),
        }
        lower = dict(output_name="mean.json", operator=">=", threshold=75, unit="percent")
        rules = {name: dict(lower, metric_id=name) for name in ("by_percent", "by_ratio")}
        rules["acidity"] = dict(
            output_name="mean.json", operator="==", threshold=7.4, unit="pH", quantity_kind="acidity"
        )
        rows, _ = self.dispatch({"n": 1, "d": 4, "ph": 7.4}, rules, specs)
        for name, value in (("by_percent", 25), ("by_ratio", 0.25)):
            with self.subTest(name=name):
                self.assertEqual((rows[name]["value"], rows[name]["status"]), (value, "UNMET"))
        self.assertEqual((rows["acidity"]["status"], rows["acidity"]["quantity_kind"]), ("MET", "acidity"))

    def test_generator_alias_and_raw_complex_score_through_cpu_worker(self):
        from tests import test_handoff_and_inflight_claims as pipeline

        host = pipeline.HandoffAndInflightClaims()
        self.addCleanup(host.doCleanups)
        base_criteria, base_cohort = pipeline.criteria, pipeline.cohort

        def frozen(*args, **kw):
            doc = base_criteria(*args, **kw)
            doc["dimensions"]["inter_model_consensus"] = {"required": True, "min_independent_families": 1}
            doc["confidence_gates"] = [
                dict(
                    metric="ptm",
                    operator="ge",
                    threshold=0.8,
                    scope="complex",
                    origin="pi_specified",
                    required=True,
                )
            ]
            return doc

        def cohort(*args, **kw):
            doc = base_cohort(*args, **kw)
            (row,) = doc["candidates"]
            name = row["candidate_id"]
            doc["produced_by"] = {
                "capability": pipeline.GENERATOR,
                "env_id": "control-plane-python",
                "model_identity": {"architecture_family": "alphafold2", "stage_role": "stage2", "mode": "complex"},
            }
            row["lineage_chain"][0]["architecture_family"] = "colabdesign_af2_cyclic" if name == "AG" else "rfd4"
            row["raw_measurements"]["ptm"] = 0.2 if name == "AG" else 0.95
            row["scores"] = [
                dict(
                    metric="ptm",
                    value=0.95 if name == "AG" else 0.2,
                    unit="1",
                    capability="monomer-scoring",
                    scope={"mode": "monomer"},
                )
            ]
            return doc

        with patch.object(pipeline, "criteria", frozen), patch.object(pipeline, "cohort", cohort):
            work, db, rid, src, refs, _ = host._setup_workspace()
        job, _ = host._dispatch(work, db, rid, pipeline.GENERATOR, refs, local_name="measure")
        self.assertEqual(job["status"], "SUCCEEDED")
        result = host._close_and_export(work, db, rid, src)
        table = result["evidence_table"]
        self.assertEqual(result["goal_status"], "CLOSED")
        self.assertEqual(result["promotable_candidates"], ["AS"])
        for name, families, confidence, state in (("AG", [], 0.2, "UNMET"), ("AS", ["alphafold2"], 0.95, "MET")):
            with self.subTest(candidate=name):
                (verdict,) = [r for r in result["molecule_adjudications"] if r["candidate"] == name]
                self.assertEqual(verdict["orthogonality"]["qualified_families"], families)
                observations = [r for r in table["rows"] if r.get("candidate") == name and r["metric_id"] == "ptm"]
                self.assertCountEqual(
                    [(r.get("score_scope"), r["value"], r["status"]) for r in observations],
                    [
                        ("complex", confidence, state),
                        ("monomer", 0.95 if name == "AG" else 0.2, "OBSERVED_NO_THRESHOLD"),
                    ],
                )
