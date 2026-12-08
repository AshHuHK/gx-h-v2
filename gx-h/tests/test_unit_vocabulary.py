"""The signed unit vocabulary against the installed method declarations, the scales recorded at publication,
the versioned default units, and the unit listing of `plugin verify`."""
import json
import unittest
from pathlib import Path
from types import SimpleNamespace

from gx_core.p0 import scientific_readings, scientific_units, unit_vocabulary, upcasters
from gx_core.p0.scientific_readings import Criterion, Reading, Scale, assess
from gx_core.plugins import cli

INSTALLED = Path(__file__).resolve().parents[1] / "plugins" / "installed"
HOLO = ("org.gx.eval-enzyme-holo", "1.0.1")
COFOLD = ("org.gx.model-af2-macrocycle", "1.0.3")


def installed_declarations():
    """(plugin, version, metric) -> every unit string that plugin version's methods declare for the metric."""
    found = {}
    for path in sorted(INSTALLED.glob("*/*/methods/*.json")):
        manifest = json.loads(path.read_bytes()).get("manifest") or {}
        for output in manifest.get("outputs") or ():
            for metric, spec in (output.get("metric_specs") or {}).items():
                found.setdefault((path.parts[-4], path.parts[-3], metric), set()).add(spec["unit"])
    return found


class SignedVocabulary(unittest.TestCase):
    def test_every_signed_reading_names_what_the_installed_plugin_version_declares(self):
        declared = installed_declarations()
        for key, (text, _, _) in unit_vocabulary.SIGNED_METRICS.items():
            self.assertEqual(declared.get(key), {text}, key)

    def test_every_reading_is_a_unit_the_comparison_computes_with(self):
        readings = [*unit_vocabulary.WORDS.values(), *(r[1:] for r in unit_vocabulary.SIGNED_METRICS.values())]
        for unit, kind in readings:
            self.assertIsNotNone(scientific_units.unit_spec(unit, kind), unit)
            self.assertTrue(kind)

    def test_signed_reading_holds_for_its_plugin_version_metric_and_declared_string_only(self):
        read = unit_vocabulary.declared_scale
        rmsd = "motif_heavy_atom_rmsd_angstrom"
        self.assertEqual(read("A", plugin=HOLO, metric=rmsd), ("angstrom", "length"))
        for other in (dict(plugin=("org.gx.eval-enzyme-holo", "9.9.9"), metric=rmsd), dict(plugin=COFOLD, metric=rmsd),
                      dict(plugin=HOLO, metric="another_metric"), dict(metric=rmsd), {}):
            self.assertEqual(read("A", **other), ("A", None), other)
        self.assertEqual(read("angstrom", plugin=HOLO, metric=rmsd), ("angstrom", "length"))
        self.assertEqual(read("1", plugin=COFOLD, metric="binder_mean_plddt"), ("1", "plddt_100"))
        self.assertEqual(read("1", plugin=COFOLD, metric="iptm"), ("1", "fraction"))
        self.assertEqual(read("1", plugin=COFOLD, metric="complex_plddt"), ("1", None))
        self.assertEqual(read("quads"), ("quads", None))
        self.assertEqual(read("quads", plugin=("org.gx.enzyme-panel", "1.0.0"), metric="n_epistasis_quads"), ("1", "count"))

    def test_other_declared_strings_are_taken_as_written(self):
        for text in ("1", "percent", "deg", "kcal/mol", "fraction", "widgets"):
            self.assertEqual(unit_vocabulary.declared_scale(text), (text, None))
        self.assertEqual(Scale.declared("angstrom", kind="clearance"), Scale("angstrom", "angstrom", "clearance"))
        self.assertEqual(Scale.declared("variants"), Scale("variants", "1", "count"))

    def test_reading_is_asked_for_by_version(self):
        self.assertEqual(unit_vocabulary.declared_scale("variants", version=1), ("1", "count"))
        self.assertEqual(unit_vocabulary.VERSIONS.keys(), {1})
        with self.assertRaises(KeyError):
            unit_vocabulary.declared_scale("variants", version=2)

    def test_counted_reading_answers_a_count_threshold(self):
        counted = Reading(12, Scale.declared("variants"))
        rule = dict(operator=">=", threshold=10, unit="1")
        self.assertEqual(assess(counted, Criterion.frozen(rule)), "MET")
        self.assertEqual(assess(counted, Criterion.frozen(dict(rule, quantity_kind="count"))), "MET")
        self.assertEqual(assess(counted, Criterion.frozen(dict(rule, quantity_kind="count:variants"))), "UNASSESSED")
        self.assertEqual(assess(Reading(12, Scale.stated("1")), Criterion.frozen(dict(rule, quantity_kind="count"))),
                         "UNASSESSED")
        self.assertEqual(assess(Reading(12, Scale.stated("variants")), Criterion.frozen(rule)), "UNASSESSED")


class PublishedScales(unittest.TestCase):
    PORT = {"name": "scores", "metric_specs": {
        "iptm": dict(op="decimal/1", pointer="/candidates/0/scores/0/value", reader="json/1", unit="1", places=3),
        "n_scored": dict(op="integer/1", pointer="/n", reader="json/1", unit="variants", places=0),
        "coverage": dict(op="decimal/1", pointer="/fraction", reader="json/1", unit="percent", scale=100,
                         source_unit="fraction", quantity_kind="coverage", places=0)}}

    def admission(self, **grant):
        return {"output_declarations": [self.PORT], **grant}

    def test_output_records_the_scale_of_every_declared_metric(self):
        self.assertEqual(scientific_readings.published_scales(self.PORT, COFOLD), {"vocabulary": 1, "metrics": {
            "iptm": {"unit": "1", "comparison_unit": "1", "quantity_kind": "fraction"},
            "n_scored": {"unit": "variants", "comparison_unit": "1", "quantity_kind": "count"},
            "coverage": {"unit": "percent", "comparison_unit": "percent", "quantity_kind": "coverage",
                         "source": {"unit": "fraction", "comparison_unit": "fraction", "quantity_kind": "coverage"}}}})
        unsigned = scientific_readings.published_scales(self.PORT, None)["metrics"]
        self.assertEqual(unsigned["iptm"], {"unit": "1", "comparison_unit": "1"})
        self.assertEqual(unsigned["n_scored"]["quantity_kind"], "count")

    def test_provider_is_the_plugin_of_the_recorded_grant(self):
        plugin = {"id": COFOLD[0], "version": COFOLD[1], "sha256": "0" * 64}
        self.assertEqual(scientific_readings.provider({"module_capability": {"scope": "run", "plugin": plugin}}), COFOLD)
        self.assertEqual(scientific_readings.provider({"goal_capability": {"revision": 3, "plugin": plugin}}), COFOLD)
        for unrecorded in ({}, {"module_capability": {"scope": "run"}}, {"goal_capability": {"revision": 3}}):
            self.assertIsNone(scientific_readings.provider(unrecorded))

    def test_recorded_scale_of_a_metric_holds_at_every_pointer(self):
        output = {"declaration_name": "scores",
                  "metric_scales": scientific_readings.published_scales(self.PORT, COFOLD)}
        scale = scientific_readings.document_scales(self.admission(), output)
        for pointer in ("/candidates/0/scores/0/value", "/candidates/7/scores/0/value"):
            self.assertEqual(scale("iptm", pointer), Scale("1", "1", "fraction"))
        # A value read from the document is on the scale the method reads it in, before any declared rescaling.
        self.assertEqual(scale("coverage", "/fraction"), Scale("fraction", "fraction", "coverage"))
        self.assertIsNone(scale("undeclared", "/n"))

    def test_output_without_a_record_is_read_at_the_declared_pointer_unless_a_vocabulary_is_named(self):
        output = {"declaration_name": "scores"}
        plugin = {"module_capability": {"plugin": {"id": COFOLD[0], "version": COFOLD[1]}}}
        exact = scientific_readings.document_scales(self.admission(**plugin), output)
        self.assertEqual(exact("iptm", "/candidates/0/scores/0/value"), Scale.stated("1"))
        self.assertIsNone(exact("iptm", "/candidates/1/scores/0/value"))
        self.assertEqual(exact("n_scored", "/n"), Scale.stated("variants"))
        self.assertEqual(exact("coverage", "/fraction"), Scale.stated("fraction"))
        named = scientific_readings.document_scales(self.admission(**plugin), output, 1)
        self.assertEqual(named("iptm", "/candidates/1/scores/0/value"), Scale("1", "1", "fraction"))
        self.assertEqual(named("n_scored", "/n"), Scale("variants", "1", "count"))
        for absent in (scientific_readings.document_scales({}, {}), scientific_readings.document_scales({}, {}, 1)):
            self.assertIsNone(absent("iptm", "/candidates/0/scores/0/value"))

    def test_document_without_a_publication_record_has_an_unknown_scale_for_each_declared_metric(self):
        read, pointer = scientific_readings.cohort_score_scale, "/candidates/0/scores/0/value"
        for vocabulary in (None, 1):
            scale = scientific_readings.document_scales(self.admission(), {}, vocabulary)
            for metric in self.PORT["metric_specs"]:
                self.assertEqual(scale(metric, pointer), Scale())
            self.assertIsNone(scale("ptm", pointer))
        unknown = scientific_readings.document_scales(self.admission(), {})("iptm", pointer)
        # The cohort schema's own scale does not answer for it. What the score states for itself still does.
        self.assertEqual(read({}, "iptm", unknown, "gx.candidate_cohort/4"), Scale())
        self.assertEqual(read({"unit": "percent"}, "iptm", unknown, "gx.candidate_cohort/4"), Scale.stated("percent"))
        self.assertEqual(assess(Reading(.9, read({}, "iptm", unknown, "gx.candidate_cohort/4")),
                                Criterion(">=", .8, Scale.stated("1"))), "UNASSESSED")

    def test_cohort_score_states_its_unit_else_takes_the_declared_else_the_schema_default(self):
        declared = Scale("1", "1", "fraction")
        read = scientific_readings.cohort_score_scale
        self.assertEqual(read({"unit": "percent"}, "iptm", declared, "gx.candidate_cohort/4"), Scale.stated("percent"))
        self.assertEqual(read({}, "iptm", declared, "gx.candidate_cohort/4"), declared)
        self.assertEqual(read({"quantity_kind": "tm_score"}, "iptm", declared, "gx.candidate_cohort/4"),
                         Scale("1", "1", "tm_score"))
        # A score that states the very string its method declared is that declared reading; another string is not.
        area = Scale("angstrom2", "angstrom**2", "area")
        self.assertEqual(read({"unit": "1"}, "iptm", declared, "gx.candidate_cohort/4"), declared)
        self.assertEqual(read({"unit": "1", "quantity_kind": "tm_score"}, "iptm", declared, "gx.candidate_cohort/4"),
                         Scale("1", "1", "tm_score"))
        self.assertEqual(read({"unit": "angstrom2"}, "delta_sasa_angstrom2", area, "gx.candidate_cohort/4"), area)
        self.assertEqual(read({"unit": "Å²"}, "delta_sasa_angstrom2", area, "gx.candidate_cohort/4"), Scale.stated("Å²"))
        self.assertEqual(read({"unit": "angstrom2"}, "delta_sasa_angstrom2", None, "gx.candidate_cohort/4"),
                         Scale.stated("angstrom2"))
        self.assertEqual(read({}, "iPTM", None, "gx.candidate_cohort/4"), Scale.stated("1"))
        self.assertEqual(read({}, "binder_mean_plddt", None, "gx.candidate_cohort/4"), Scale())
        self.assertEqual(read({}, "iptm", None, "another.schema/1"), Scale())


class DefaultUnits(unittest.TestCase):
    FIRST = {"iptm": "1", "ptm": "1", "pae": "angstrom", "ipae": "angstrom", "mean_ipae_angstrom": "angstrom"}
    SCHEMAS = ("gx.evaluation_criteria/1", "gx.evaluation_criteria/2", "gx.evaluation_criteria/3",
               "gx.candidate_cohort/1", "gx.candidate_cohort/2", "gx.candidate_cohort/3", "gx.candidate_cohort/4")

    def test_first_reading_is_the_table_as_it_stood(self):
        self.assertEqual(upcasters.DEFAULT_UNITS[1], dict.fromkeys(self.SCHEMAS, self.FIRST))
        self.assertEqual(upcasters.UNRECORDED_GATE_READING, 1)

    def test_second_reading_adds_two_gate_names_to_criteria_one_and_two_only(self):
        added = {"binder_mean_plddt": "1", "binder_backbone_rmsd_angstrom": "angstrom"}
        self.assertEqual(upcasters.DEFAULT_UNITS[2], {
            **dict.fromkeys(self.SCHEMAS, self.FIRST),
            "gx.evaluation_criteria/1": {**self.FIRST, **added}, "gx.evaluation_criteria/2": {**self.FIRST, **added}})
        self.assertEqual(upcasters.DEFAULT_UNITS.keys(), {1, 2})
        self.assertEqual(upcasters.GATE_READING, 2)
        self.assertNotIn("plddt", upcasters.DEFAULT_UNITS[2]["gx.evaluation_criteria/2"])

    def test_cohort_score_default_does_not_follow_the_gate_reading(self):
        for schema in self.SCHEMAS:
            self.assertEqual(upcasters.cohort_score_unit(schema, "Mean_iPAE_Angstrom"), "angstrom")
            self.assertIsNone(upcasters.cohort_score_unit(schema, "binder_mean_plddt"))
        self.assertIsNone(upcasters.cohort_score_unit("another.schema/1", "iptm"))

    def test_gate_that_is_not_a_named_metric_is_kept_as_written(self):
        criteria = {"schema": "gx.evaluation_criteria/2", "confidence_gates": ["text", {"metric": 3}, {"metric": "IPTM"}]}
        for reading in (1, 2):
            self.assertEqual(upcasters.confidence_gates(criteria, reading),
                             ["text", {"metric": 3}, {"metric": "IPTM", "unit": "1"}])
        self.assertEqual(upcasters.confidence_gates({"schema": "another.schema/1", "confidence_gates": [{"metric": "iptm"}]}, 2),
                         [{"metric": "iptm", "unit": None}])
        self.assertEqual(upcasters.confidence_gates({}, 2), [])


class VerifyListing(unittest.TestCase):
    def test_declared_units_are_listed_with_how_they_are_read(self):
        specs = {"n_scored": dict(unit="variants"), "n_kept": dict(unit="variants"), "tilt": dict(unit="deg"),
                 "odd": dict(unit="widgets"), "coverage": dict(unit="percent", source_unit="fraction"),
                 "gap": dict(unit="angstrom", quantity_kind="clearance"), "motif_heavy_atom_rmsd_angstrom": dict(unit="A"),
                 "buried": dict(unit="Å²"), "rate": dict(unit="s^-1")}
        method = json.dumps({"manifest": {"outputs": [{"name": "report", "metric_specs": specs}, {"name": "log"}]}}).encode()
        loaded = SimpleNamespace(pin=SimpleNamespace(id=HOLO[0], version=HOLO[1]), read_file={"methods/m.json": method}.get,
                                 contributions=SimpleNamespace(capabilities=("methods/m.json", "another-method@1.0")))
        listed = {row["declared"]: row for row in cli._declared_units(loaded)}
        self.assertEqual(listed, {
            "variants": {"declared": "variants", "read_as": "1", "category": {}, "quantity_kind": "count",
                         "metrics": ["n_kept", "n_scored"]},
            "deg": {"declared": "deg", "read_as": "deg", "category": "angle", "quantity_kind": "angle", "metrics": ["tilt"]},
            "widgets": {"declared": "widgets", "read_as": None, "metrics": ["odd"]},
            "percent": {"declared": "percent", "read_as": "percent", "category": {}, "metrics": ["coverage"]},
            "fraction": {"declared": "fraction", "read_as": "fraction", "category": {}, "metrics": ["coverage"]},
            "angstrom": {"declared": "angstrom", "read_as": "angstrom", "category": {"[length]": "1"},
                         "quantity_kind": "clearance", "metrics": ["gap"]},
            "A": {"declared": "A", "read_as": "angstrom", "category": {"[length]": "1"}, "quantity_kind": "length",
                  "metrics": ["motif_heavy_atom_rmsd_angstrom"]},
            # A unit with an exponent is listed like any other.
            "Å²": {"declared": "Å²", "read_as": "angstrom**2", "category": {"[length]": "2"}, "quantity_kind": "area",
                   "metrics": ["buried"]},
            "s^-1": {"declared": "s^-1", "read_as": "s^-1", "category": {"[time]": "-1"}, "metrics": ["rate"]}})
        unsigned = SimpleNamespace(pin=SimpleNamespace(id="org.example.new", version="1.0.0"), read_file=loaded.read_file,
                                   contributions=loaded.contributions)
        # A plugin version without a signed reading shows what the declared string is computed as: here, a current.
        self.assertEqual(next(row for row in cli._declared_units(unsigned) if row["declared"] == "A"),
                         {"declared": "A", "read_as": "A", "category": {"[current]": "1"},
                          "metrics": ["motif_heavy_atom_rmsd_angstrom"]})


if __name__ == "__main__":
    unittest.main()
