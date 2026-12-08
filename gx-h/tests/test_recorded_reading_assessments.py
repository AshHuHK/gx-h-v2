"""A cohort reading that a frozen rule names is assessed once, when its job settles, and every table reads that."""
import json
import unittest
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.p0 import evidence_audit_closeout, manifest, scientific_units, v62_outputs
from gx_core.p0.scientific_readings import Reading, Scale, frozen_criteria
from tests import test_confidence_gate_scales as scales

POSE = v62_outputs.POSE_METRIC
GATES = [scales.gate("iptm", "ge", .80), scales.gate("pae", "le", 5)]
SCORES = {"AG": {"iptm": (20, "%"), "pae": (4, "nm")}, "AS": {"iptm": (90, "%"), "pae": (.4, "nm")}}
VERDICTS = {("AG", "iptm"): "UNMET", ("AG", "pae"): "UNMET", ("AS", "iptm"): "MET", ("AS", "pae"): "MET",
            ("AG", POSE): "MET", ("AS", POSE): "MET"}


def settled_study(**options):
    """Run the CPU study to its close. Returns (study, case, db, run, closing cursor); the caller cleans up."""
    close = scales.cpu.HandoffAndInflightClaims._close_and_export
    seen = {}

    def closing(engine, tmp, db, run, src):
        result = close(engine, tmp, db, run, src)
        seen.update(db=db, run=run, cursor=result["report_view"]["as_of_seq"])
        return result

    study = scales.FrozenConfidenceScales()
    try:
        with patch.object(scales.cpu.HandoffAndInflightClaims, "_close_and_export", closing):
            case = study.run_study(GATES, SCORES, **options)
    except BaseException:
        study.doCleanups()
        raise
    return study, case, seen["db"], seen["run"], seen["cursor"]


def verdicts(table):
    """The status of each gate and pose row of a table."""
    return {(row["candidate"], row["metric_id"]): row["status"]
            for row in table["rows"] if row.get("dimension") in ("confidence_gate", "cross_model_pose_rmsd")}


def at(document, pointer):
    """The value a JSON Pointer addresses."""
    for part in pointer.split("/")[1:]:
        document = document[int(part)] if isinstance(document, list) else document[part]
    return document


class SettledCohort(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.study, cls.case, cls.db, cls.rid, cls.cursor = settled_study()
        cls.addClassCleanup(cls.study.doCleanups)

    def table(self):
        return evidence_audit_closeout.build_evidence_table(self.db, self.rid, through_event=self.cursor)

    def test_admission_records_the_rules_its_criteria_compile_to(self):
        rules = self.case["bound"]["criteria_rules"]
        self.assertEqual({name: (rule["metrics"], rule["operator"], rule["threshold"], rule["unit"])
                          for name, rule in rules["readings"].items() if name != "site_contact"},
                         {"confidence_gates/0": (["iptm"], ">=", .8, "1"),
                          "confidence_gates/1": (["pae"], "<=", 5, "angstrom"),
                          "pose_preservation": ([POSE], "<=", 2, "angstrom")})
        self.assertLessEqual({"confidence_gates/0", "confidence_gates/1", "pose_preservation"}, rules["required"].keys())

    def test_sealed_cohort_keeps_both_sides_of_each_comparison_and_the_assessor(self):
        sealed = manifest.read_manifest(self.db, self.case["job_id"])
        cohort = next(o for o in sealed["completion"]["outputs"] if o["kind"] in v62_outputs.COHORT_KINDS)
        recorded = cohort["reading_assessments"]
        self.assertEqual((recorded["assessor"], recorded["criteria_sha256"]),
                         (v62_outputs.ASSESSOR, sealed["admission"]["science_contract"]["criteria_sha256"]))
        fields = ("frozen_clause", "metric_id", "value", "unit", "comparison_unit", "operator", "threshold",
                  "threshold_unit", "status")
        rows = [row for pointer in sorted(recorded["readings"]) for row in recorded["readings"][pointer]]
        self.assertEqual({tuple(row[field] for field in fields) for row in rows}, {
            ("confidence_gates/0", "iptm", 20, "%", "%", ">=", .8, "1", "UNMET"),
            ("confidence_gates/0", "iptm", 90, "%", "%", ">=", .8, "1", "MET"),
            ("confidence_gates/1", "pae", 4, "nm", "nm", "<=", 5, "angstrom", "UNMET"),
            ("confidence_gates/1", "pae", .4, "nm", "nm", "<=", 5, "angstrom", "MET"),
            ("pose_preservation", POSE, 1, "angstrom", "angstrom", "<=", 2, "angstrom", "MET")})
        self.assertEqual(len(rows), 6)
        for row in rows:
            self.assertEqual(row.keys() - set(fields), {"quantity_kind", "threshold_quantity_kind"})
            self.assertEqual(row["quantity_kind"], "length" if row["metric_id"] == POSE else None)
        # Each row is filed under the place in the published document where its value stands.
        document = json.loads(ArtifactService(self.db).read_bytes(cohort["artifact_ref"]))
        for pointer, recorded_rows in recorded["readings"].items():
            self.assertEqual([row["value"] for row in recorded_rows], [at(document, pointer)])

    def test_table_reads_the_recorded_status_and_assesses_no_such_reading_again(self):
        plain = self.table()
        self.assertEqual(verdicts(plain), VERDICTS)
        with patch.object(v62_outputs, "_assess", side_effect=AssertionError("assessed again when read")):
            self.assertEqual(self.table()["rows"], plain["rows"])

    def test_recorded_status_stands_when_the_comparison_would_now_answer_otherwise(self):
        with patch.object(scientific_units, "assess_reading", return_value="UNASSESSED"):
            self.assertEqual(verdicts(self.table()), VERDICTS)


class UnverifiableRecord(unittest.TestCase):
    def test_changed_completion_is_not_believed_and_its_readings_are_assessed_when_read(self):
        study, case, db, run, cursor = settled_study(claims=False)
        self.addCleanup(study.doCleanups)

        def read():
            return verdicts(evidence_audit_closeout.build_evidence_table(db, run, through_event=cursor))

        self.assertEqual(read(), VERDICTS)
        completion = json.loads(db.execute("SELECT completion_json FROM p0_execution_manifests WHERE job_id=?",
                                           (case["job_id"],)).fetchone()[0])
        cohort = next(o for o in completion["outputs"] if "reading_assessments" in o)
        for rows in cohort["reading_assessments"]["readings"].values():
            for row in rows:
                row["status"] = "UNMET" if row["status"] == "MET" else "MET"
        db.execute("UPDATE p0_execution_manifests SET completion_json=? WHERE job_id=?",
                   (json.dumps(completion), case["job_id"]))
        with patch.object(v62_outputs, "_assess", side_effect=AssertionError("the changed record was not consulted")):
            self.assertRaises(AssertionError, read)
        self.assertEqual(read(), VERDICTS)


class RecordedOrAssessed(unittest.TestCase):
    """The record answers for the reading and the rule it names. Any other question is assessed when it is asked."""

    RULE = dict(metrics=("iptm",), operator=">=", threshold=.8, unit="1")
    POINTER = "/candidates/0/scores/0/value"

    def recorded(self, status):
        document = {"schema": "gx.candidate_cohort/4",
                    "candidates": [{"scores": [{"metric": "iptm", "value": .9, "unit": "1"}]}]}
        rows = v62_outputs._cohort_rows(document, {"confidence_gates/0": self.RULE}, lambda metric, pointer: None, {})
        self.assertEqual([row["status"] for row in rows[self.POINTER]], ["MET"])
        rows[self.POINTER][0]["status"] = status
        return rows

    def status(self, recorded, *, pointer=POINTER, clause="confidence_gates/0", reading=Reading(.9, Scale.stated("1")),
               **rule):
        return v62_outputs.reading_assessment(recorded, pointer, clause, "iptm", reading, {**self.RULE, **rule})["status"]

    def test_same_reading_and_rule_take_the_recorded_status(self):
        # The status is one the comparison would not give, so it can only have come from the record.
        self.assertEqual(self.status(self.recorded("UNMET")), "UNMET")

    def test_any_other_reading_rule_or_place_is_assessed(self):
        recorded = self.recorded("UNMET")
        for change in (dict(reading=Reading(.91, Scale.stated("1"))), dict(reading=Reading(90, Scale.stated("%"))),
                       dict(reading=Reading(.9, Scale.stated("1", "fraction"))),
                       dict(reading=Reading(.9, Scale("1", "ratio"))), dict(threshold=.85), dict(operator=">"),
                       dict(unit="ratio"), dict(clause="confidence_gates/1"),
                       dict(pointer="/candidates/1/scores/0/value")):
            with self.subTest(**{name: str(value) for name, value in change.items()}):
                self.assertEqual(self.status(recorded, **change), "MET")
        self.assertEqual(self.status(recorded, reading=Reading(None, Scale.stated("1"))), "UNASSESSED")
        self.assertEqual(self.status({}), "MET")

    def test_pose_is_read_from_the_raw_field_and_otherwise_from_its_first_score(self):
        declared = Scale.declared("nm", metric=POSE)
        nowhere, method = (lambda metric, pointer: None), (lambda metric, pointer: declared)
        raw, score = "/candidates/3/raw_measurements/" + POSE, "/candidates/3/scores/1/value"
        length = Scale.stated("angstrom", "length")
        stated = {"scores": [{"metric": "iptm", "value": .9}, {"metric": POSE, "value": .15, "unit": "nm"},
                             {"metric": POSE, "value": 9}]}
        bare = {"scores": [{"metric": "iptm", "value": .9}, {"metric": POSE, "value": .15}]}
        for candidate, scales_of, expected in (
            ({**stated, "raw_measurements": {POSE: 1.5}}, method, (raw, Reading(1.5, length))),
            (stated, nowhere, (score, Reading(.15, Scale.stated("nm")))),
            (bare, method, (score, Reading(.15, declared))),
            (bare, nowhere, (score, Reading(.15, length))),
            ({"raw_measurements": {POSE: "1.5"}}, nowhere, (raw, Reading(None, length))),
            ({}, nowhere, (raw, Reading(None, length))),
        ):
            with self.subTest(candidate=candidate, declared=scales_of is method):
                self.assertEqual(v62_outputs.pose_reading(candidate, 3, scales_of, "gx.candidate_cohort/4"), expected)

    def test_pose_of_a_row_that_no_cutoff_applies_to_is_observed_whatever_was_recorded(self):
        rule = dict(metrics=(POSE,), operator="<=", threshold=2.0, unit="angstrom")
        document = {"schema": "gx.candidate_cohort/4", "candidates": [{"raw_measurements": {POSE: 3.5}}]}
        rows = v62_outputs._cohort_rows(document, {"pose_preservation": rule}, lambda metric, pointer: None, {})
        pointer, reading = v62_outputs.pose_reading(document["candidates"][0], 0, lambda metric, pointer: None, None)
        self.assertEqual([row["status"] for row in rows[pointer]], ["UNMET"])

        def read(rule):
            return v62_outputs.reading_assessment(rows, pointer, "pose_preservation", POSE, reading, rule)

        self.assertEqual(read(rule)["status"], "UNMET")
        observed = read(dict(threshold=None, unit="angstrom", operator=None))
        self.assertEqual((observed["status"], observed["threshold"], observed["threshold_unit"], observed["value"]),
                         ("OBSERVED_NO_THRESHOLD", None, "angstrom", 3.5))

    def test_record_of_other_criteria_does_not_answer(self):
        output = {"reading_assessments": {"assessor": v62_outputs.ASSESSOR, "criteria_sha256": "a" * 64,
                                          "readings": self.recorded("UNMET")}}
        self.assertEqual(v62_outputs.recorded_readings(output, "a" * 64), output["reading_assessments"]["readings"])
        for other in (output, {}, None):
            self.assertEqual(v62_outputs.recorded_readings(other, "b" * 64), {})

    def test_reading_the_verification_receipt_declares_unassessed_is_not_recorded(self):
        document = {"schema": "gx.candidate_cohort/4", "candidates": [
            {"scores": [{"metric": "iptm", "value": .9, "unit": "1"}]},
            {"scores": [{"metric": "iptm", "value": .7, "unit": "1"}], "raw_measurements": {"iptm": .7, "other": 1}}]}
        admission = {"science_contract": {"criteria_sha256": "a" * 64, "criteria_rules": {
            "required": {}, "readings": {"confidence_gates/0": self.RULE}}}}

        def settle(receipt=None):
            output = {"kind": "gx_candidate_cohort", "sha256": "c" * 64, "output_name": "cohort.json"}
            v62_outputs.assess_cohort_readings(
                admission, [(output, "application/json", lambda: json.dumps(document).encode())],
                scientific_receipt=receipt)
            return {pointer: [row["status"] for row in rows]
                    for pointer, rows in output.get("reading_assessments", {}).get("readings", {}).items()}

        everything = {self.POINTER: ["MET"], "/candidates/1/scores/0/value": ["UNMET"],
                      "/candidates/1/raw_measurements/iptm": ["UNMET"]}
        self.assertEqual(settle(), everything)
        gap = {"unassessed_measurements": {"c" * 64: {self.POINTER: "the closing bond could not be measured"}}}
        self.assertEqual(settle(gap), {pointer: rows for pointer, rows in everything.items() if pointer != self.POINTER})
        self.assertEqual(settle({"unassessed_measurements": {"d" * 64: {self.POINTER: "another output"}}}), everything)


class FrozenRules(unittest.TestCase):
    CRITERIA = {"schema": "gx.evaluation_criteria/2", "applicable_scope": "complex_binder",
                "confidence_gates": [scales.gate("iptm", "ge", .8), scales.gate("binder_mean_plddt", "ge", 80)],
                "dimensions": {"site_contact": {"required": True, "min_hotspot_hits": 3, "min_hotspot_coverage": .5}}}

    def test_admission_records_what_the_criteria_compile_to_and_readers_take_that(self):
        contract = {"criteria_sha256": "a" * 64}
        v62_outputs.freeze_claim_bindings(None, contract, {}, [], chemistry=None, criteria=self.CRITERIA)
        rules = contract["criteria_rules"]
        self.assertEqual({name: (rule["threshold"], rule["unit"]) for name, rule in rules["required"].items()},
                         {"site_contact": (3, "1"), "site_coverage": (.5, "1"), "confidence_gates/0": (.8, "1"),
                          "confidence_gates/1": (80, "1")})
        self.assertEqual(list(rules["readings"]), ["site_coverage", "confidence_gates/0", "confidence_gates/1",
                                                   "site_contact"])
        parsed = frozen_criteria(self.CRITERIA)
        # What the admission recorded is returned as recorded, whatever the criteria would compile to now.
        contract["criteria_rules"] = {"required": {}, "readings": {}}
        read = v62_outputs.frozen_rules(parsed, contract=contract, criteria_sha="a" * 64, reading=1)
        self.assertIs(read, contract["criteria_rules"])

    def test_criteria_no_admission_compiled_are_compiled_where_they_are_read(self):
        parsed = frozen_criteria(self.CRITERIA)
        recorded = {"criteria_sha256": "a" * 64, "confidence_gate_reading": 2,
                    "confidence_gates": v62_outputs.frozen_confidence_gates(self.CRITERIA, 2)}

        def units(**where):
            rules = v62_outputs.frozen_rules(parsed, **where)["required"]
            return {name: rules[name]["unit"] for name in ("confidence_gates/0", "confidence_gates/1")}

        second = {"confidence_gates/0": "1", "confidence_gates/1": "1"}
        first = {"confidence_gates/0": "1", "confidence_gates/1": None}
        # An admission that recorded gates and no rules: its own criteria are read with those gates.
        self.assertEqual(units(contract=recorded, criteria_sha="a" * 64), second)
        self.assertEqual(units(contract=recorded, criteria_sha="a" * 64, reading=1), second)
        # Other criteria are read under the version that admission recorded, unless the caller names one.
        self.assertEqual(units(contract=recorded, criteria_sha="b" * 64), second)
        self.assertEqual(units(contract=recorded, criteria_sha="b" * 64, reading=1), first)
        # Criteria that no admission froze keep the reading they have always had.
        self.assertEqual(units(), first)
        self.assertEqual(units(contract={}, criteria_sha="b" * 64), first)
        self.assertEqual(units(reading=2), second)

    def test_criteria_that_do_not_compile_are_still_admitted(self):
        for threshold in (float("inf"), float("nan")):
            contract = {"criteria_sha256": "a" * 64}
            criteria = {"dimensions": {"site_contact": {"min_hotspot_hits": threshold}}}
            v62_outputs.freeze_claim_bindings(None, contract, {}, [], chemistry=None, criteria=criteria)
            self.assertEqual(contract, {"criteria_sha256": "a" * 64})


if __name__ == "__main__":
    unittest.main()
