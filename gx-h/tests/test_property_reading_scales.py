"""A reading keeps its verdict in every notation of the same quantity, and quantity kinds do not mix.

Each end-to-end case runs a registered CPU method, settles its output, closes the run and
compares the settlement delivered to the Lead with the exported evidence table.
"""
import math
import operator
import tempfile
import unittest
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

from hypothesis import assume, given, settings, strategies as st

from acceptance.v622 import test_close as closed
from gx_core.p0 import evidence_audit_closeout, scientific_units
from tests import test_confidence_gate_scales as scales
from tests import test_scientific_handoff_readers as handoff
from tests import test_scoped_reading_settlement as scoped

# notation -> (factor, offset): the quantity in the family's base unit is written * factor + offset.
NOTATIONS = {
    "fraction": {"1": (1, 0), "ratio": (1, 0), "fraction": (1, 0),
                 "%": (Fraction(1, 100), 0), "percent": (Fraction(1, 100), 0)},
    "length": {"angstrom": (1, 0), "Å": (1, 0), "nm": (10, 0), "pm": (Fraction(1, 100), 0)},
    "duration": {"s": (1, 0), "ms": (Fraction(1, 1000), 0), "min": (60, 0)},
    "concentration": {"M": (1, 0), "mM": (Fraction(1, 10**3), 0), "µM": (Fraction(1, 10**6), 0),
                      "nM": (Fraction(1, 10**9), 0)},
    "temperature": {"K": (1, 0), "degC": (1, Fraction("273.15")), "°C": (1, Fraction("273.15"))},
}
UNTYPED = ("concentration", "duration", "fraction", "length")
# angle unit -> (rational factor, power of π) of one such unit in radians
ANGLES = {"rad": (Fraction(1), 0), "radian": (Fraction(1), 0), "mrad": (Fraction(1, 1000), 0),
          "deg": (Fraction(1, 180), 1), "degree": (Fraction(1, 180), 1), "arcmin": (Fraction(1, 10800), 1)}
PLAIN = ("%", "1", "ratio")
KINDS = ("count", "coverage", "frequency", "length")
COMPARE = {"<=": operator.le, ">=": operator.ge, "<": operator.lt, ">": operator.gt,
           "==": operator.eq, "!=": operator.ne}
REGISTERED = {"registered": dict(op="decimal/1", pointer="/registered", reader="json/1", unit="1", places=0)}


def written(quantity, notation):
    """The JSON number for a quantity in one notation; None when it has no exact finite decimal."""
    factor, offset = notation
    value = (quantity - offset) / factor
    rest = value.denominator
    for prime in (2, 5):
        while rest % prime == 0:
            rest //= prime
    if rest != 1:
        return None
    number = Decimal(value.numerator) / Decimal(value.denominator)
    if number == number.to_integral_value():
        return int(number)
    return float(number) if Decimal(str(float(number))) == number else None


@st.composite
def comparisons(draw, families=tuple(sorted(NOTATIONS))):
    """One quantity in two notations, a threshold near it, and the verdict of exact arithmetic."""
    notations = NOTATIONS[draw(st.sampled_from(families))]
    first = draw(st.sampled_from(sorted(notations)))
    factor, offset = notations[first]
    quantity = Fraction(draw(st.integers(1, 99999))) * Fraction(10) ** draw(st.integers(-3, 2)) * factor + offset
    usable = sorted(name for name in notations if written(quantity, notations[name]) is not None)
    second, scale = draw(st.sampled_from(usable)), draw(st.sampled_from(usable))
    limit = quantity * draw(st.sampled_from((Fraction(1, 2), Fraction(1), Fraction(3, 2))))
    threshold = written(limit, notations[scale])
    assume(threshold is not None)
    relation = draw(st.sampled_from(sorted(COMPARE)))
    return dict(readings=[(written(quantity, notations[name]), name) for name in (first, second)],
                rule=dict(operator=relation, threshold=threshold, unit=scale),
                expected="MET" if COMPARE[relation](quantity, limit) else "UNMET")


@st.composite
def kinds(draw):
    """A comparison whose reading, threshold or both name a quantity kind."""
    case = draw(comparisons(UNTYPED))
    kind, other = draw(st.permutations(KINDS))[:2]
    arrangement = draw(st.sampled_from(("same", "different", "reading_untyped", "threshold_untyped")))
    value, unit = case["readings"][0]
    reading, rule = dict(value=value, unit=unit), dict(case["rule"])
    if arrangement != "reading_untyped":
        reading["quantity_kind"] = kind
    if arrangement != "threshold_untyped":
        rule["quantity_kind"] = other if arrangement == "different" else kind
    assessed = arrangement in ("same", "threshold_untyped")
    return dict(reading=reading, rule=rule, expected=case["expected"] if assessed else "UNASSESSED",
                reason=["QUANTITY_KIND_UNKNOWN"] if arrangement == "reading_untyped" else None)


@st.composite
def angles(draw):
    """An angle against a plain number is not comparable; an angle against an angle is, in any two angle units."""
    arrangement = draw(st.sampled_from(("angle_reading", "angle_threshold", "angle_kind", "same_unit", "other_unit")))
    angle, plain = draw(st.sampled_from(sorted(ANGLES))), draw(st.sampled_from(PLAIN))
    scale = draw(st.sampled_from(sorted(set(ANGLES) - {angle}))) if arrangement == "other_unit" else angle
    value, threshold = draw(st.integers(1, 720)), draw(st.integers(1, 720))
    relation = draw(st.sampled_from(sorted(COMPARE)))
    rule = dict(operator=relation, threshold=threshold, unit=plain if arrangement == "angle_reading" else scale)
    if arrangement == "angle_kind":
        rule["quantity_kind"] = "angle"
    reading = dict(value=value, unit=plain if arrangement == "angle_threshold" else angle)
    # Both sides in radians. Degrees against arc minutes compare exactly; across π no two integers are equal,
    # so that comparison is drawn away from the boundary.
    (factor, power), (other, exponent) = ANGLES[angle], ANGLES[scale]
    left, right = value * factor, threshold * other
    if power != exponent:
        left, right = float(left) * math.pi ** power, float(right) * math.pi ** exponent
        assume(abs(left - right) > 1e-9 * max(left, right))
    comparable = arrangement in ("angle_kind", "same_unit", "other_unit")
    return dict(reading=reading, rule=rule,
                expected=("MET" if COMPARE[relation](left, right) else "UNMET") if comparable else "UNASSESSED")


def settle(document, claims):
    """Run the registered reader on one output document; return the closed table's claim rows."""
    study = scoped.ScopedReadings()
    try:
        rows, _ = study.dispatch(dict(document, registered=1), claims, REGISTERED)
    finally:
        study.doCleanups()
    return rows


def endpoints(cases):
    document, claims = {}, {}
    for index, case in enumerate(cases):
        name = f"reading_{index}"
        document[name] = case["reading"]
        claims[name] = dict(case["rule"], output_name="mean.json", pointer="/" + name)
    return document, claims


class ReadingScales(unittest.TestCase):
    @settings(max_examples=400, deadline=None, derandomize=True, database=None)
    @given(case=comparisons())
    def test_comparison_gives_one_verdict_for_every_notation(self, case):
        for value, unit in case["readings"]:
            self.assertEqual(scientific_units.assess_reading(value, case["rule"], unit=unit), case["expected"],
                             (value, unit, case["rule"]))

    @settings(max_examples=6, deadline=None, derandomize=True, database=None)
    @given(batch=st.lists(comparisons(), min_size=4, max_size=8))
    def test_settled_and_closed_verdicts_agree_for_every_notation(self, batch):
        cases = [dict(reading=dict(value=value, unit=unit), rule=case["rule"], expected=case["expected"])
                 for case in batch for value, unit in case["readings"]]
        rows = settle(*endpoints(cases))
        self.assertEqual([rows[f"reading_{i}"]["status"] for i in range(len(cases))],
                         [case["expected"] for case in cases])

    @settings(max_examples=4, deadline=None, derandomize=True, database=None)
    @given(iptm=st.integers(5, 99), pae=st.integers(5, 95), rescaled=st.sampled_from(("AG", "AS")))
    def test_cohort_scores_keep_their_verdict_in_every_reader(self, iptm, pae, rescaled):
        plain = {"iptm": (float(Decimal(iptm) / 100), "1"), "pae": (float(Decimal(pae) / 10), "angstrom")}
        other = {"iptm": (iptm, "%"), "pae": (float(Decimal(pae) / 100), "nm")}
        study = scales.FrozenConfidenceScales()
        try:
            case = study.run_study([scales.gate("iptm", "ge", .80), scales.gate("pae", "le", 5)],
                                   {name: other if name == rescaled else plain for name in ("AG", "AS")})
        finally:
            study.doCleanups()
        verdict = {"iptm": "MET" if iptm >= 80 else "UNMET", "pae": "MET" if pae <= 50 else "UNMET"}
        expected = {(candidate, metric): status for candidate in ("AG", "AS") for metric, status in verdict.items()}
        for reader in ("lead", "pi", "formal"):
            self.assertEqual({(row["candidate"], row["metric_id"]): row["status"] for row in case[reader]},
                             expected, reader)
        for (candidate, metric), status in expected.items():
            self.assertTrue(any(candidate in line and metric in line and f"**{status}**" in line
                                for line in case["markdown"].splitlines()), (candidate, metric, status))


    # Open at e217d76 and after Stage 0: a unit declared for a score is looked up at the first candidate's pointer,
    # so the other candidates are read on the schema's default scale. M1 carries the unit with each reading.
    @unittest.expectedFailure
    def test_declared_scale_of_a_score_applies_to_every_candidate(self):
        study = scales.FrozenConfidenceScales()
        try:
            case = study.run_study([scales.gate("iptm", "ge", .80)], {"AG": {"iptm": (40, None)}, "AS": {"iptm": (70, None)}},
                                   declared={"iptm": "percent"}, version="2")
        finally:
            study.doCleanups()
        self.assertEqual({(row["candidate"], row["unit"], row["status"]) for row in case["formal"]},
                         {("AG", "percent", "UNMET"), ("AS", "percent", "UNMET")})


class ClosedSummary(unittest.TestCase):
    """The report's sentence about unmet rows states each side of a comparison in its own unit."""

    def unmet(self, markdown):
        return "\n".join(line for line in markdown.splitlines() if "UNMET" in line and " vs " in line)

    def test_rescaled_reading_and_its_threshold_keep_their_own_units(self):
        study = scales.FrozenConfidenceScales()
        try:
            case = study.run_study([scales.gate("iptm", "ge", .80), scales.gate("pae", "le", 5)],
                                   {"AG": {"iptm": (20, "%"), "pae": (4, "nm")}, "AS": {"iptm": (.9, "1"), "pae": (4, "angstrom")}})
        finally:
            study.doCleanups()
        summary = self.unmet(case["markdown"])
        for stated in ("iptm=20 % vs >= 0.8 1", "pae=4 nm vs <= 5 angstrom"):
            self.assertIn(stated, summary)

    def test_reading_without_a_unit_prints_no_unit(self):
        study = handoff.ScientificHandoffReaders()
        try:
            report = study.exercise()["report"]
        finally:
            study.doCleanups()
        summary = self.unmet(report)
        self.assertIn("=False vs == True", summary)
        self.assertNotIn("None", summary)


class CloseoutComparisons(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.study = cls.enterClassContext(closed.CloseStudy(Path(folder)))

    @settings(max_examples=60, deadline=None, derandomize=True, database=None)
    @given(batch=st.lists(comparisons(), min_size=1, max_size=6))
    def test_closeout_comparison_gives_one_verdict_for_every_notation(self, batch):
        observations, expected = [], {}
        for index, case in enumerate(batch):
            for which, (value, unit) in enumerate(case["readings"]):
                name = f"reading_{index}_{which}"
                observations.append(dict(candidate="S1", dimension=name, metric_id=name, value=value, unit=unit,
                                         operator=case["rule"]["operator"], threshold=case["rule"]["threshold"],
                                         threshold_unit=case["rule"]["unit"]))
                expected[name] = case["expected"]
        table = evidence_audit_closeout.build_evidence_table(self.study.conn, self.study.run_id,
                                                             explicit_observations=observations)
        self.assertEqual({row["metric_id"]: row["status"] for row in table["rows"]}, expected)

    @settings(max_examples=60, deadline=None, derandomize=True, database=None)
    @given(value=st.integers(1, 99999), threshold=st.integers(1, 99999), relation=st.sampled_from(sorted(COMPARE)),
           unit=st.sampled_from((None, "", "angstrom", "families", "1")))
    def test_threshold_stated_in_the_observation_scale_compares_magnitudes(self, value, threshold, relation, unit):
        row = dict(candidate="S1", dimension="measured", metric_id="reading", value=value, operator=relation,
                   threshold=threshold, **({} if unit is None else {"unit": unit}))
        table = evidence_audit_closeout.build_evidence_table(self.study.conn, self.study.run_id,
                                                             explicit_observations=[row])
        self.assertEqual([r["status"] for r in table["rows"]],
                         ["MET" if COMPARE[relation](value, threshold) else "UNMET"])


class QuantityKinds(unittest.TestCase):
    @settings(max_examples=300, deadline=None, derandomize=True, database=None)
    @given(case=kinds())
    def test_threshold_kind_is_answered_only_by_the_same_kind(self, case):
        reading, rule = case["reading"], case["rule"]
        self.assertEqual(scientific_units.assess_reading(reading["value"], rule, unit=reading["unit"],
                                                         quantity_kind=reading.get("quantity_kind")),
                         case["expected"], case)

    @settings(max_examples=6, deadline=None, derandomize=True, database=None)
    @given(batch=st.lists(kinds(), min_size=4, max_size=8))
    def test_settled_and_closed_rows_leave_only_the_mismatched_kind_unassessed(self, batch):
        rows = settle(*endpoints(batch))
        for index, case in enumerate(batch):
            row = rows[f"reading_{index}"]
            self.assertEqual((row["status"], row.get("missing_reasons")), (case["expected"], case["reason"]), case)

    @settings(max_examples=300, deadline=None, derandomize=True, database=None)
    @given(case=angles())
    def test_angle_is_not_a_plain_number(self, case):
        reading, rule = case["reading"], case["rule"]
        self.assertEqual(scientific_units.assess_reading(reading["value"], rule, unit=reading["unit"]),
                         case["expected"], case)

    @settings(max_examples=4, deadline=None, derandomize=True, database=None)
    @given(batch=st.lists(angles(), min_size=4, max_size=8))
    def test_settled_and_closed_rows_keep_angles_apart_from_plain_numbers(self, batch):
        rows = settle(*endpoints(batch))
        self.assertEqual([rows[f"reading_{i}"]["status"] for i in range(len(batch))],
                         [case["expected"] for case in batch])


if __name__ == "__main__":
    unittest.main()
