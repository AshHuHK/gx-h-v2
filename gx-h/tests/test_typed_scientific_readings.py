"""Scope, quantity kind, condition merging and comparisons through GX's existing readers."""
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from gx_core.p0 import design_charter, scientific_units
from tests import test_frozen_contract_adjudication as adjudication
from tests import test_v62_outputs as series


class TypedScientificReadings(unittest.TestCase):
    def assess(self, document, claims, specs=None):
        # Only the worker fixture's sealed input and declared output definition vary.
        case = adjudication.FrozenClaims()
        with tempfile.TemporaryDirectory() as tmp:
            pkg = shutil.copytree(series.FIXTURE, Path(tmp) / "reader")
            method = pkg / "series.json"
            descriptor = json.loads(method.read_bytes())
            if specs:
                descriptor["manifest"]["outputs"][0]["metric_specs"] = specs
                method.write_text(json.dumps(descriptor))
            original_start = series.start_series_goal

            def start(study, conn, work, **kwargs):
                return original_start(study, conn, work, **{**kwargs, "readings": document})

            with patch.object(series, "FIXTURE", pkg), patch.object(series, "start_series_goal", start):
                try:
                    result, md, brief = case.dispatch(claims)
                finally:
                    case.doCleanups()
        self.assertEqual(result["goal_status"], "CLOSED")
        formal = {r["dimension"]: r for r in result["evidence_table"]["rows"] if r.get("required_claim")}
        observed = {r["dimension"]: r for job in brief["scientific_settlements"]
                    for r in job["required_claim_assessments"]}
        for name in claims:
            with self.subTest(view=name):
                self.assertIn(name, md)
                self.assertEqual(formal[name]["status"], observed[name]["status"])
                self.assertEqual(formal[name]["claim_binding_id"], observed[name]["claim_binding_id"])
        return formal

    def test_ph_decimal_identity_and_distinct_boolean_scope(self):
        output = {"accepted": True, "scope": {"ph": 7.4, "sample": 1}}
        claim = {"output_name": "mean.json", "metric_id": "accepted", "expected": True}
        wanted = {"same_decimal": {"ph": 7.4}, "numeric_identity": {"sample": 1},
                  "different_decimal": {"ph": 7.5}, "boolean_identity": {"sample": True}}
        rows = self.assess(output, {name: dict(claim, scope=scope) for name, scope in wanted.items()})
        for name, state in (("same_decimal", "MET"), ("numeric_identity", "MET"),
                            ("different_decimal", "UNASSESSED"), ("boolean_identity", "UNASSESSED")):
            with self.subTest(row=name):
                self.assertEqual(rows[name]["status"], state)
        self.assertTrue(scientific_units.same_value([{"ph": Decimal("7.40")}], [{"ph": 7.4}]))
        self.assertFalse(scientific_units.same_value([{"sample": False}], [{"sample": 0}]))

    def test_reading_kind_is_independent_of_threshold(self):
        base = {"unit": "1/s", "value": 3}
        claim = {"threshold": 2, "unit": "1/s", "quantity_kind": "activity", "operator": ">=",
                 "output_name": "mean.json"}
        output = {"untyped": base, "rate": dict(base, quantity_kind="activity"),
                  "freq": dict(base, quantity_kind="frequency"), "magnitude": 3}
        states = {"untyped": "UNASSESSED", "rate": "MET", "freq": "UNASSESSED"}
        # Exercise the untyped path even on historical builds unable to register
        # an output definition with quantity_kind.
        rows = self.assess(output, {name: dict(claim, metric_id=name) for name in states})
        for name, expected in states.items():
            with self.subTest(endpoint=name):
                self.assertEqual((rows[name]["value"], rows[name]["status"]), (3, expected))
        self.assertEqual(rows["untyped"]["missing_reasons"], ["QUANTITY_KIND_UNKNOWN"])

    def test_bound_endpoint_supplies_kind_without_requiring_it_on_worker_values(self):
        spec = {"reader": "json/1", "op": "decimal/1", "pointer": "/magnitude", "places": 1,
                "unit": "1/s", "quantity_kind": "activity"}
        claim = {"metric_id": "specific_activity", "threshold": 2, "unit": "1/s",
                 "operator": ">=", "quantity_kind": "activity", "output_name": "mean.json"}
        states = []
        for value in (3, 1):
            output = {"magnitude": value, "other": {"value": value, "unit": "1/s"}}
            rules = {"activity": claim, "other_endpoint": dict(claim, pointer="/other")}
            rows = self.assess(output, rules, {"specific_activity": spec})
            other = rows["other_endpoint"]
            self.assertEqual((other["status"], other["missing_reasons"]), ("UNASSESSED", ["QUANTITY_KIND_UNKNOWN"]))
            row = rows["activity"]
            states.append(row["status"])
            self.assertEqual((row["quantity_kind"], row["value"]), ("activity", value))
        self.assertEqual(states, ["MET", "UNMET"])

    def test_condition_reconciles_canonical_measurements_before_merging(self):
        subscription = {"conditions": {"duration": {"required_value": 1, "unit": "min", "role": "factor"}}}
        cases = (
            (((1, "min"), (60, "s")), "MATCH"), (((60, "s"), (1, "min")), "MATCH"),
            (((1, "min"), (2, "min")), "UNASSESSED"), (((2, "min"), (1, "min"), (2, "min")), "UNASSESSED"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            for values, scope in cases:
                outputs = []
                for i, (value, unit) in enumerate(values):
                    path = Path(tmp) / f"observed-{i}.json"
                    body = json.dumps({"measured_conditions": {"duration": {"value": value, "unit": unit}}})
                    path.write_bytes(body.encode())
                    outputs.append(({"output_name": path.name, "sha256": hashlib.sha256(body.encode()).hexdigest(),
                                     "nature": "observed"}, SimpleNamespace(staged_path=path, media_type="application/json"), None))
                rows, evidence = design_charter.collect_condition_facts(subscription, outputs)
                with self.subTest(values=values):
                    row = rows["duration"]
                    self.assertEqual(row["observation_scope"], scope)
                    self.assertEqual(row.get("observation_reason"), "CONFLICTING_READINGS" if scope == "UNASSESSED" else None)
                    self.assertEqual([(e["values"]["duration"]["value"], e["values"]["duration"]["unit"]) for e in evidence],
                                     list(values))

    def test_complementary_bounds_use_one_order_at_inclusive_physical_edge(self):
        # The binary observation is 1 ULP above the frozen edge. The paired
        # operators must agree whether this is on that edge; a distinct exact
        # Decimal keeps its strict order.
        cases = ((1.0000000000000002, ["MET", "UNMET", "MET", "UNMET"]),
                 (Decimal("1.0000000000000002"), ["UNMET", "MET", "UNMET", "MET"]),
                 (0.999, ["MET", "UNMET", "UNMET", "MET"]))
        for value, expected in cases:
            with self.subTest(value=repr(value)):
                actual = [scientific_units.assess_reading(value, {"operator": op, "threshold": 1, "unit": "s"}, unit="s")
                          for op in ("<=", ">", "==", "!=")]
                self.assertEqual(actual, expected)
