"""Sealed numeric readings, including a synthetic conflict the current writer cannot emit."""
import json
import unittest
from unittest.mock import patch

from gx_core.p0 import v62_outputs as outputs
from gx_core.p0.scientific_readings import Reading, Scale


class RecordedReadingIdentity(unittest.TestCase):
    pointer = "/candidates/0/scores/0/value"
    metric = "instrument_precision"
    criterion = dict(metrics=[metric], operator=">=", threshold=.8, unit="1")
    reading = Reading(.9, Scale.stated("1"))

    def setUp(self):
        rules = {"scores": {"precision": self.criterion, "strict": dict(self.criterion, threshold=.99)}}
        admission = {"science_contract": {"criteria_rules": rules, "criteria_sha256": "rules-v1"}}
        sample = {"metric": self.metric, "value": self.reading.value, "unit": "1"}
        data = json.dumps({"candidates": [{"scores": [sample]}]}).encode()
        port = {"kind": "candidate_cohort", "output_name": "meter.json", "sha256": "sample"}
        sealed = outputs.assess_output_readings(admission, [(port, "application/json", lambda: data)])
        self.completion = json.loads(json.dumps({"reading_assessments": sealed}))
        self.recorded = outputs.recorded_readings(self.completion, "meter.json", "rules-v1")
        self.original, self.strict = self.recorded[self.pointer]

    def assess(self):
        return outputs.reading_assessment(self.recorded, self.pointer, "precision", self.metric,
                                          self.reading, self.criterion)

    def test_writer_emits_one_row_per_clause_and_reader_keeps_their_scopes_separate(self):
        self.assertEqual([(r["frozen_clause"], r["status"]) for r in self.recorded[self.pointer]],
                         [("precision", "MET"), ("strict", "UNMET")])
        self.assertEqual(self.assess()["status"], "MET")
        self.assertEqual(outputs.recorded_readings(self.completion, "other.json", "rules-v1"), {})
        self.assertEqual(outputs.recorded_readings(self.completion, "meter.json", "rules-v2"), {})

    def test_conflicting_exact_rows_are_unassessed_in_either_order_without_rewriting(self):
        opposite = dict(self.original, status="UNMET")
        for rows in ([self.original, opposite], [opposite, self.original]):
            with self.subTest(first=rows[0]["status"]), patch.object(outputs, "_assess") as recalculate:
                self.recorded[self.pointer] = [*rows, self.strict]
                before = json.dumps(self.completion)
                answer = self.assess()
                self.assertEqual(answer["status"], "UNASSESSED")
                self.assertEqual(answer["reason_code"], "recorded_status_conflict")
                self.assertEqual(json.dumps(self.completion), before)
                recalculate.assert_not_called()

    def test_agreeing_history_is_authoritative_and_an_independent_reading_is_not_a_vote(self):
        old = dict(self.original, status="UNMET")
        for change in (dict(value=.91), dict(unit="%"), dict(quantity_kind="fraction"),
                       dict(metric_id="another_metric"), dict(frozen_clause="strict"), dict(operator=">"),
                       dict(threshold=.7), dict(comparison_unit="%"), dict(threshold_unit="ratio"),
                       dict(threshold_quantity_kind="fraction")):
            with self.subTest(change=change):
                self.recorded[self.pointer] = [dict(self.original, **change), old, dict(old)]
                self.assertEqual(self.assess()["status"], "UNMET")
        self.recorded[self.pointer] = []
        self.assertEqual(self.assess()["status"], "MET")
