"""The statuses a reading, a claim or a hotspot count is given, named once as one vocabulary.

The vocabulary names the strings; the functions that decide a status return plain strings. Every status those
functions return is one of the names, and the closeout counts by exactly these names, in this order.
"""
import unittest
from itertools import product

from gx_core.p0 import evidence_audit_closeout, scientific_units, v62_outputs
from gx_core.p0.scientific_readings import MetricState, Reading, Scale
from tests.test_scientific_contact_states import audit, interface_text

from gx_struct_math import parse_mmcif_text

STATES = ("MET", "UNMET", "CONTRADICTED", "UNASSESSED", "OBSERVED_NO_THRESHOLD")
VALUES = (None, 0, 1, 2.5, -1.0, "a", True)
OPERATORS = (">=", "<=", ">", "<", "==", "!=", "in", None, "~")
THRESHOLDS = (None, 1, 2.5, [0, 3], [3, 0], "a")
SCALES = ((None, None), ("angstrom", "angstrom"), ("nm", "angstrom"), ("1", None), ("angstrom", "1"))
# Membership by value: a plain string is compared with each name.
VOCABULARY = tuple(MetricState)


class MetricStateVocabulary(unittest.TestCase):
    def test_vocabulary_is_the_five_statuses_in_the_order_the_closeout_counts_them(self):
        self.assertEqual(tuple(MetricState), STATES)
        self.assertEqual([state.value for state in MetricState], list(STATES))
        self.assertEqual(evidence_audit_closeout.METRIC_STATES, tuple(MetricState))
        for state in MetricState:
            self.assertEqual((str(state), hash(state)), (state.value, hash(state.value)))

    def test_every_status_the_comparison_returns_is_in_the_vocabulary(self):
        seen = set()
        for value, operator, threshold, (unit, rule_unit) in product(VALUES, OPERATORS, THRESHOLDS, SCALES):
            rule = {"operator": operator, "threshold": threshold, "unit": rule_unit}
            statuses = (scientific_units.assess_reading(value, rule, unit=unit),
                        v62_outputs._assess(Reading(value, Scale.stated(unit)), rule),
                        v62_outputs.stated_assessment({"value": value, "operator": operator, "threshold": threshold,
                                                       "unit": unit, "threshold_unit": rule_unit})
                        if (value is None or type(value) in (int, float)) and not isinstance(threshold, (list, str))
                        else None)
            for status in statuses:
                if status is not None:
                    self.assertIn(status, VOCABULARY, (value, rule, unit))
                    seen.add(status)
        self.assertEqual(seen, {"MET", "UNMET", "UNASSESSED", "OBSERVED_NO_THRESHOLD"})

    def test_every_hotspot_verdict_of_the_structure_library_is_in_the_vocabulary(self):
        unresolved = [dict(chain="Z", scheme="author", number=99)]
        seen = set()
        for xs, threshold, sites in product(([0.5], [3.5], [6], [3.5, 6]), (None, 0, 1, 2), (None, unresolved)):
            verdict = audit(parse_mmcif_text(interface_text(xs)), threshold, sites)["hotspot_verdict"]
            self.assertIn(verdict, VOCABULARY, (xs, threshold, sites))
            seen.add(verdict)
        self.assertEqual(seen, {"MET", "UNMET", "UNASSESSED", "OBSERVED_NO_THRESHOLD"})


if __name__ == "__main__":
    unittest.main()
