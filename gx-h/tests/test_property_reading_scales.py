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
from unittest.mock import patch

from hypothesis import assume, given, settings, strategies as st

from acceptance.v622 import test_close as closed
from gx_core.p0 import evidence_audit_closeout, scientific_units, unit_vocabulary, v62_outputs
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
NOUNS = sorted(word for word, (_, kind) in unit_vocabulary.WORDS.items() if kind == "count")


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

    def test_declared_scale_of_a_score_applies_to_every_candidate(self):
        study = scales.FrozenConfidenceScales()
        try:
            case = study.run_study([scales.gate("iptm", "ge", .80)], {"AG": {"iptm": (40, None)}, "AS": {"iptm": (70, None)}},
                                   declared={"iptm": "percent"}, version="2")
        finally:
            study.doCleanups()
        self.assertEqual({(row["candidate"], row["unit"], row["status"]) for row in case["formal"]},
                         {("AG", "percent", "UNMET"), ("AS", "percent", "UNMET")})

    def test_score_that_states_the_string_its_method_declared_is_read_as_declared(self):
        publish = v62_outputs.bind_published

        def unrecorded(admission, outputs):
            publish(admission, outputs)
            for output in outputs:
                output.pop("metric_scales", None)

        def area_rows(publication):
            study = scales.FrozenConfidenceScales()
            try:
                with patch.object(v62_outputs, "bind_published", publication):
                    case = study.run_study([dict(scales.gate("buried_area", "ge", 4), unit="nm**2")],
                                           {"AG": {"buried_area": (350, "angstrom2")}, "AS": {"buried_area": (450, "angstrom2")}},
                                           declared={"buried_area": "angstrom2"}, version="2",
                                           schema="gx.evaluation_criteria/3")
            finally:
                study.doCleanups()
            self.assertEqual(case["lead"], case["formal"])
            self.assertEqual(case["pi"], case["formal"])
            return {(row["candidate"], row["unit"], row["threshold_unit"], row["status"]) for row in case["formal"]}

        self.assertEqual(area_rows(publish), {("AG", "angstrom2", "nm**2", "UNMET"), ("AS", "angstrom2", "nm**2", "MET")})
        # An output published before it recorded its scales keeps the string as written, which no unit answers.
        self.assertEqual(area_rows(unrecorded),
                         {("AG", "angstrom2", "nm**2", "UNASSESSED"), ("AS", "angstrom2", "nm**2", "UNASSESSED")})

    def test_output_published_before_it_recorded_its_scales_keeps_its_reading(self):
        publish = v62_outputs.bind_published

        def unrecorded(admission, outputs):
            publish(admission, outputs)
            for output in outputs:
                output.pop("metric_scales", None)

        study = scales.FrozenConfidenceScales()
        try:
            with patch.object(v62_outputs, "bind_published", unrecorded):
                case = study.run_study([scales.gate("iptm", "ge", .80)],
                                       {"AG": {"iptm": (40, None)}, "AS": {"iptm": (70, None)}},
                                       declared={"iptm": "percent"}, version="2")
        finally:
            study.doCleanups()
        self.assertEqual({(row["candidate"], row["unit"], row["status"]) for row in case["formal"]},
                         {("AG", "percent", "UNMET"), ("AS", "1", "MET")})
        self.assertEqual(case["lead"], case["formal"])

    def test_score_whose_declared_scale_cannot_be_read_is_not_assessed(self):
        pose, coverage, hits = "complex_binder_pose_rmsd_angstrom", "hotspot_coverage", "hotspot_hits"
        declared = {"iptm": "percent", coverage: "percent", pose: "nm"}
        undeclared = {"ptm": (.9, None), hits: (2, "1")}
        seen = {}
        close = scales.cpu.HandoffAndInflightClaims._close_and_export

        def keep(engine, tmp, db, rid, src):
            seen.update(db=db, rid=rid)
            return close(engine, tmp, db, rid, src)

        def rows():
            table = evidence_audit_closeout.build_evidence_table(seen["db"], seen["rid"])
            return {(row["candidate"], row["metric_id"], row["unit"], row["status"]) for row in table["rows"]
                    if row.get("metric_id") in (*declared, *undeclared) and row.get("threshold") is not None}

        study = scales.FrozenConfidenceScales()
        try:
            with patch.object(scales.cpu.HandoffAndInflightClaims, "_close_and_export", keep):
                case = study.run_study(
                    [scales.gate("iptm", "ge", .80), scales.gate("ptm", "ge", .50)],
                    {"AG": {"iptm": (40, None), coverage: (60, None), pose: (.5, None), **undeclared},
                     "AS": {"iptm": (90, None), coverage: (80, None), pose: (.1, None), **undeclared}},
                    declared=declared, version="2", claims=False,
                    dimensions={"site_contact": {"required": True, "min_hotspot_hits": 2, "min_hotspot_coverage": .75}})
            stated = {(name, metric, "1", "MET") for name in ("AG", "AS") for metric in undeclared}
            self.assertEqual(rows(), stated | {
                ("AG", "iptm", "percent", "UNMET"), ("AG", coverage, "percent", "UNMET"), ("AG", pose, "nm", "UNMET"),
                ("AS", "iptm", "percent", "MET"), ("AS", coverage, "percent", "MET"), ("AS", pose, "nm", "MET")})
            # The record of what the job published can no longer be read. The scale its method declared for a
            # metric is then unknown, and the cohort schema's own scale answers only for the metrics it never declared.
            seen["db"].execute("UPDATE p0_execution_manifests SET completion_sha256='0' WHERE job_id=?", (case["job_id"],))
            self.assertEqual(rows(), stated | {(name, metric, "", "UNASSESSED")
                                               for name in ("AG", "AS") for metric in declared})
        finally:
            study.doCleanups()


class DeclaredScales(unittest.TestCase):
    """A registered endpoint is read on the scale its method declared, through the signed unit vocabulary."""

    def settle(self, document, claims, specs):
        study = scoped.ScopedReadings()
        try:
            rows, _ = study.dispatch(document, claims, specs)
        finally:
            study.doCleanups()
        return rows

    @settings(max_examples=6, deadline=None, derandomize=True, database=None)
    @given(noun=st.sampled_from(NOUNS), count=st.integers(0, 999), limit=st.integers(0, 999),
           relation=st.sampled_from(sorted(COMPARE)))
    def test_counted_noun_settles_as_a_count_and_keeps_its_noun(self, noun, count, limit, relation):
        rule = dict(output_name="mean.json", metric_id="counted", operator=relation, threshold=limit, unit="1")
        rows = self.settle({"counted": count},
                           {"plain": rule, "count": dict(rule, quantity_kind="count"),
                            "length": dict(rule, quantity_kind="length"), "noun": dict(rule, unit=noun)},
                           {"counted": dict(op="integer/1", pointer="/counted", reader="json/1", unit=noun, places=0)})
        verdict = "MET" if COMPARE[relation](count, limit) else "UNMET"
        # The vocabulary reads what a method declared. A threshold is compared in the unit it states.
        self.assertEqual({name: row["status"] for name, row in rows.items()},
                         {"plain": verdict, "count": verdict, "length": "UNASSESSED", "noun": "UNASSESSED"})
        for row in rows.values():
            self.assertEqual((row["value"], row["unit"], row["comparison_unit"], row["quantity_kind"]),
                             (count, noun, "1", "count"))
            self.assertEqual(row["raw_display"], f"{count} {noun}")

    @settings(max_examples=4, deadline=None, derandomize=True, database=None)
    @given(case=comparisons(("length",)), spelling=st.sampled_from(("angstrom", "Å")))
    def test_declared_length_answers_a_length_threshold_in_any_length_unit(self, case, spelling):
        value = written(Fraction(str(case["readings"][0][0])) * NOTATIONS["length"][case["readings"][0][1]][0], (1, 0))
        assume(value is not None)
        rule = dict(case["rule"], output_name="mean.json", metric_id="gap")
        rows = self.settle({"gap": value},
                           {"untyped": rule, "length": dict(rule, quantity_kind="length"),
                            "area": dict(rule, quantity_kind="area")},
                           {"gap": dict(op="decimal/1", pointer="/gap", reader="json/1", unit=spelling, places=6)})
        self.assertEqual({name: row["status"] for name, row in rows.items()},
                         {"untyped": case["expected"], "length": case["expected"], "area": "UNASSESSED"})
        for row in rows.values():
            self.assertEqual((row["unit"], row["comparison_unit"], row["quantity_kind"]), (spelling, "angstrom", "length"))

    def test_explicit_kind_of_a_declaration_is_kept(self):
        rule = dict(output_name="mean.json", metric_id="gap", operator="<=", threshold=5, unit="angstrom",
                    quantity_kind="clearance")
        rows = self.settle({"gap": 4}, {"stated": rule, "length": dict(rule, quantity_kind="length")},
                           {"gap": dict(op="decimal/1", pointer="/gap", reader="json/1", unit="angstrom",
                                        quantity_kind="clearance", places=1)})
        self.assertEqual({name: (row["status"], row["quantity_kind"]) for name, row in rows.items()},
                         {"stated": ("MET", "clearance"), "length": ("UNASSESSED", "clearance")})


class GateReadings(unittest.TestCase):
    """Criteria /1 and /2 state no unit on a gate. Its unit is read under a version that the admission records."""

    GATES = [scales.gate("binder_mean_plddt", "ge", 80), scales.gate("binder_backbone_rmsd_angstrom", "le", 1.5),
             scales.gate("plddt", "ge", 80)]
    SCORES = {"AG": {"binder_mean_plddt": (55, "1"), "binder_backbone_rmsd_angstrom": (2.3, "angstrom"), "plddt": (55, "1")},
              "AS": {"binder_mean_plddt": (90, "1"), "binder_backbone_rmsd_angstrom": (.1, "nm"), "plddt": (90, "1")}}
    SECOND = {("AG", "binder_mean_plddt"): ("UNMET", "1"), ("AS", "binder_mean_plddt"): ("MET", "1"),
              ("AG", "binder_backbone_rmsd_angstrom"): ("UNMET", "angstrom"),
              ("AS", "binder_backbone_rmsd_angstrom"): ("MET", "angstrom"),
              ("AG", "plddt"): ("UNASSESSED", None), ("AS", "plddt"): ("UNASSESSED", None)}

    @staticmethod
    def verdicts(rows):
        return {(row["candidate"], row["metric_id"]): (row["status"], row.get("threshold_unit"))
                for row in rows if row.get("dimension", "confidence_gate") == "confidence_gate"}

    def test_admission_records_the_gate_units_and_the_reading_that_gave_them(self):
        study = scales.FrozenConfidenceScales()
        try:
            case = study.run_study(self.GATES, self.SCORES)
        finally:
            study.doCleanups()
        self.assertEqual(case["bound"]["confidence_gate_reading"], 2)
        self.assertEqual({gate["metric"]: gate["unit"] for gate in case["bound"]["confidence_gates"]},
                         {"binder_mean_plddt": "1", "binder_backbone_rmsd_angstrom": "angstrom", "plddt": None})
        self.assertEqual(self.verdicts(case["formal"]), self.SECOND)
        self.assertEqual(case["lead"], case["formal"])
        self.assertEqual(case["pi"], case["formal"])

    def test_gates_no_admission_recorded_keep_their_reading_and_the_next_one_is_shown_beside_it(self):
        freeze = v62_outputs.freeze_claim_bindings
        close = scales.cpu.HandoffAndInflightClaims._close_and_export
        seen = {}

        def unrecorded(conn, contract, bound, declarations, *, chemistry, criteria=None):
            return freeze(conn, contract, bound, declarations, chemistry=chemistry)

        def closing(engine, tmp, conn, run, src):
            result = close(engine, tmp, conn, run, src)
            seen.update(conn=conn, run=run, cursor=result["report_view"]["as_of_seq"])
            return result

        study = scales.FrozenConfidenceScales()
        try:
            with patch.object(v62_outputs, "freeze_claim_bindings", unrecorded), \
                 patch.object(scales.cpu.HandoffAndInflightClaims, "_close_and_export", closing):
                case = study.run_study(self.GATES, self.SCORES)
            self.assertNotIn("confidence_gates", case["bound"])
            self.assertEqual(set(self.verdicts(case["formal"]).values()), {("UNASSESSED", None)})
            build = evidence_audit_closeout.build_evidence_table
            plain = build(seen["conn"], seen["run"], through_event=seen["cursor"])
            first = build(seen["conn"], seen["run"], through_event=seen["cursor"], gate_reading=1)
            second = build(seen["conn"], seen["run"], through_event=seen["cursor"], gate_reading=2)
        finally:
            study.doCleanups()
        self.assertNotIn("confidence_gate_reading", plain)
        self.assertEqual((first["confidence_gate_reading"], second["confidence_gate_reading"]), (1, 2))
        self.assertEqual(first["rows"], plain["rows"])
        self.assertEqual(first["molecule_adjudications"], plain["molecule_adjudications"])
        self.assertEqual(self.verdicts(second["rows"]), self.SECOND)
        self.assertNotEqual(second["evidence_table_digest"], plain["evidence_table_digest"])

    def test_first_reading_is_fixed_and_the_second_adds_two_names_without_a_kind(self):
        gates = [dict(metric=name) for name in ("iptm", "ptm", "pae", "ipae", "mean_ipae_angstrom", "binder_mean_plddt",
                                               "binder_backbone_rmsd_angstrom", "plddt", "complex_plddt")]
        first = {"iptm": "1", "ptm": "1", "pae": "angstrom", "ipae": "angstrom", "mean_ipae_angstrom": "angstrom",
                 "binder_mean_plddt": None, "binder_backbone_rmsd_angstrom": None, "plddt": None, "complex_plddt": None}
        second = dict(first, binder_mean_plddt="1", binder_backbone_rmsd_angstrom="angstrom")
        for schema in ("gx.evaluation_criteria/1", "gx.evaluation_criteria/2"):
            criteria = dict(schema=schema, confidence_gates=gates)
            for reading, units in ((1, first), (2, second)):
                frozen = v62_outputs.frozen_confidence_gates(criteria, reading)
                self.assertEqual({gate["metric"]: gate["unit"] for gate in frozen}, units, (schema, reading))
                self.assertTrue(all(gate.keys() == {"metric", "unit"} for gate in frozen))
        stated = dict(schema="gx.evaluation_criteria/3", confidence_gates=[
            dict(metric="binder_mean_plddt"), dict(metric="binder_mean_plddt", unit="%"), dict(metric="iptm")])
        for reading in (1, 2):
            self.assertEqual([gate["unit"] for gate in v62_outputs.frozen_confidence_gates(stated, reading)], [None, "%", "1"])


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
