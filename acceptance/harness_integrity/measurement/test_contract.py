"""Input attribution and count boundary checks for a registered model comparison."""
from copy import deepcopy
import unittest

from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.p0 import measurement_inputs as inputs


class ComparisonContract(unittest.TestCase):
    def setUp(self):
        self.roles = ("estimate", "control", "alignment")
        self.bindings = [
            {"role": role, "kind": kind, "artifact_ref": f"asset-{i}"}
            for i, (role, kind) in enumerate(zip(self.roles, ("model", "observed", "auxiliary"), strict=True))
        ]
        self.versions = [{**b, "sha256": str(i) * 64} for i, b in enumerate(self.bindings)]
        self.rule = {"count_metric_id": "used", "denominator": 10, "scope": "all calibrated positions", "minimum": 0.9}
        self.method = {"input_bindings": deepcopy(self.bindings), "coverage": self.rule}
        self.pred = {"method": self.method, "target": "analysis", "data_refs": ["asset-1"]}
        self.endpoint = {"source_roles": sorted(self.roles), "input_role": "control", "metric_definition": {"unit": "mm"},
                         "missing_parameters": [], "applicability": "registered comparator"}
        self.output = {"nature": "analysis", "metric_specs": {"used": {"op": "integer/1", "unit": "1"}}}

    def freeze(self, visible=None):
        refs = {b["artifact_ref"] for b in self.bindings} if visible is None else visible
        inputs.freeze(None, "run", self.pred, self.output, self.endpoint, visible=refs, scope="run", through=1)

    def test_role_and_content_identity(self):
        for i, role in enumerate(self.roles):
            with self.subTest(role=role):
                alternate = deepcopy(self.versions)
                alternate[i]["sha256"] = "f" * 64
                for chronology in (True, False):
                    self.assertFalse(inputs.same_versions(self.versions, alternate, chronology=chronology))
                alias = deepcopy(self.versions)
                alias[i]["artifact_ref"] = "copied-bytes"
                self.assertTrue(inputs.same_versions(self.versions, alias, chronology=True))
                self.assertFalse(inputs.same_versions(self.versions, alias, chronology=False))
        swapped = deepcopy(self.versions)
        swapped[0]["role"], swapped[1]["role"] = swapped[1]["role"], swapped[0]["role"]
        self.assertFalse(inputs.same_versions(self.versions, swapped, chronology=True))
        self.assertFalse(inputs.same_versions(self.versions, self.versions + self.versions[:1], chronology=True))

    def test_scope_and_role_completeness(self):
        with self.assertRaises(ScopeDenied):
            self.freeze(visible={"asset-1"})
        self.method["input_bindings"].pop()
        with self.assertRaises(SchemaInvalid):
            self.freeze()
        self.method["input_bindings"] = self.bindings
        self.bindings[1]["kind"] = "auxiliary"
        with self.assertRaises(SchemaInvalid):
            self.freeze()

    def test_coverage_preregistration_required(self):
        del self.method["coverage"]
        with self.assertRaises(SchemaInvalid):
            self.freeze()
        for change in ({"denominator": True}, {"denominator": 0}, {"denominator": -1},
                       {"minimum": float("nan")}, {"minimum": 1.01}, {"minimum": 0},
                       {"count_metric_id": "other"}, {"scope": " "}):
            with self.subTest(change=change):
                self.method["coverage"] = {**self.rule, **change}
                with self.assertRaises(SchemaInvalid):
                    self.freeze()

    def test_denominator_and_exact_threshold_are_frozen(self):
        for value, eligible in [(9, True), (8, False), (10, True), (11, False), (-1, False), (None, False)]:
            metrics = [{"schema": "metric", "metric_id": "used", "metric_ref": "published-count", "value": value}]
            receipt = inputs.coverage_reading(self.rule, metrics if value is not None else [], "metric")
            self.assertEqual(receipt["eligible"], eligible)
            self.assertEqual(receipt["denominator"], 10)
            self.assertEqual(receipt["numerator"], value)
