"""A reading that a frozen rule names is assessed once, when its job settles, and every table reads that.

The table compares nothing itself. An observation handed to it beside its own cutoff is assessed where it enters.
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.domain import ids
from gx_core.jobs.service import JobService
from gx_core.p0 import evidence_audit_closeout, manifest, scientific_units, upgrade_flags, v62_outputs
from gx_core.p0.scientific_readings import Reading, Scale, frozen_criteria
from tests import test_confidence_gate_scales as scales
from tests import test_track25_consensus_families as consensus
from tests.test_phase1_commit1c import _run_real_job_settle
from tests.test_wave3_integrated_upgrade import _attach_run_flags, _insert_published_json_artifact, _open_fresh_study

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
                          for name, rule in rules["scores"].items() if name != "site_contact"},
                         {"confidence_gates/0": (["iptm"], ">=", .8, "1"),
                          "confidence_gates/1": (["pae"], "<=", 5, "angstrom")})
        self.assertEqual(rules["pose"], dict(metrics=[POSE], operator="<=", threshold=2, unit="angstrom"))
        self.assertLessEqual({"confidence_gates/0", "confidence_gates/1", "pose_preservation"},
                             rules["required"].keys())

    def test_sealed_completion_keeps_both_sides_of_each_comparison_and_the_assessor(self):
        sealed = manifest.read_manifest(self.db, self.case["job_id"])
        cohort = next(o for o in sealed["completion"]["outputs"] if o["kind"] in v62_outputs.COHORT_KINDS)
        recorded = sealed["completion"]["reading_assessments"]
        self.assertEqual((recorded["assessor"], recorded["criteria_sha256"]),
                         (v62_outputs.ASSESSOR, sealed["admission"]["science_contract"]["criteria_sha256"]))
        # The rows are filed under the output they were read from. The structures the job published have none.
        self.assertEqual(list(recorded["outputs"]), [cohort["output_name"]])
        readings = recorded["outputs"][cohort["output_name"]]
        fields = ("frozen_clause", "metric_id", "value", "unit", "comparison_unit", "operator", "threshold",
                  "threshold_unit", "status")
        rows = [row for pointer in sorted(readings) for row in readings[pointer]]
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
        for pointer, recorded_rows in readings.items():
            self.assertEqual([row["value"] for row in recorded_rows], [at(document, pointer)])

    def test_sealed_completion_keeps_the_role_of_each_row_beside_its_assessed_readings(self):
        sealed = manifest.read_manifest(self.db, self.case["job_id"])
        cohort = next(o for o in sealed["completion"]["outputs"] if o["kind"] in v62_outputs.COHORT_KINDS)
        recorded = sealed["completion"]["reading_assessments"]
        document = json.loads(ArtifactService(self.db).read_bytes(cohort["artifact_ref"]))
        self.assertEqual([row["sequence"] for row in document["candidates"]], ["AG", "AS"])
        self.assertEqual(recorded["roles"], {cohort["output_name"]: {
            pointer: {"origin_kind": "de_novo", "eval_role": "candidate_eval"}
            for pointer in ("/candidates/0", "/candidates/1")}})
        self.assertEqual(recorded.keys(), {"assessor", "criteria_sha256", "outputs", "roles"})

    def test_status_of_the_job_describes_its_outputs_and_states_no_assessment_of_them(self):
        job = self.db.execute("SELECT * FROM jobs WHERE job_id=?", (self.case["job_id"],)).fetchone()
        status = json.dumps(JobService(self.db).view(job))
        self.assertIn("cohort.json", status)
        # A row names its frozen clause, wherever it is kept.
        for word in ("reading_assessments", "frozen_clause"):
            self.assertNotIn(word, status)

    def test_table_reads_the_recorded_status_and_assesses_no_such_reading_again(self):
        plain = self.table()
        self.assertEqual(verdicts(plain), VERDICTS)
        with patch.object(v62_outputs, "_assess", side_effect=AssertionError("assessed again when read")):
            self.assertEqual(self.table()["rows"], plain["rows"])

    def test_recorded_status_stands_when_the_comparison_would_now_answer_otherwise(self):
        with patch.object(scientific_units, "assess_reading", return_value="UNASSESSED"):
            self.assertEqual(verdicts(self.table()), VERDICTS)

    def test_table_of_a_settled_study_is_built_without_one_comparison(self):
        plain = self.table()
        self.assertTrue(plain["rows"])
        with patch.object(scientific_units, "assess_reading", side_effect=AssertionError("compared for the table")):
            again = self.table()
        self.assertEqual((again["rows"], again["evaluation_records"]), (plain["rows"], plain["evaluation_records"]))


class HandedInObservation(unittest.TestCase):
    """An observation handed to the table beside its own cutoff is assessed once, where it enters."""

    def test_status_is_the_comparison_of_the_two_sides_it_states(self):
        for name, observation, status in (
            ("no value", dict(value=None, operator="<=", threshold=2), "UNASSESSED"),
            ("no cutoff", dict(value=1, unit="angstrom"), "OBSERVED_NO_THRESHOLD"),
            ("no operator", dict(value=1, threshold=2), "OBSERVED_NO_THRESHOLD"),
            ("cutoff on the observation's own scale", dict(value=40, unit="%", operator=">=", threshold=30), "MET"),
            ("each side on its stated scale",
             dict(value=40, unit="%", operator=">=", threshold=.5, threshold_unit="1"), "UNMET"),
            ("scales that do not convert",
             dict(value=1, unit="angstrom", operator="<=", threshold=2, threshold_unit="1"), "UNASSESSED"),
            ("operator by name", dict(value=3, operator="le", threshold=2), "UNMET"),
        ):
            with self.subTest(name):
                self.assertEqual(v62_outputs.stated_assessment(observation), status)

    def test_table_assesses_it_once_and_both_of_its_places_read_that_status(self):
        study, _, db, run, _ = settled_study(claims=False)
        self.addCleanup(study.doCleanups)
        handed = [dict(candidate="S1", dimension=name, metric_id=name, **fields) for name, fields in (
            ("compared", dict(value=1, operator="<=", threshold=2)),
            ("given", dict(value=1, operator="<=", threshold=2, status_override="CONTRADICTED")),
            ("unvalued", dict(value=None, operator="<=", threshold=2)))]
        before = json.dumps(handed)
        asked = []

        def assessed(observation):
            asked.append(observation["metric_id"])
            # For the compared observation, a status the comparison would not give.
            return "UNMET" if observation["metric_id"] == "compared" else v62_outputs.stated_assessment(observation)

        with patch.object(evidence_audit_closeout, "stated_assessment", assessed), \
                patch.object(scientific_units, "assess_reading", side_effect=AssertionError("compared again")):
            table = evidence_audit_closeout.build_evidence_table(db, run, explicit_observations=handed)
        self.assertEqual(asked, ["compared", "unvalued"])
        expected = {"compared": "UNMET", "given": "CONTRADICTED", "unvalued": "UNASSESSED"}
        self.assertEqual({row["metric_id"]: row["status"] for row in table["rows"]}, expected)
        self.assertEqual({record["metrics"][0]["metric_id"]: record["metrics"][0]["status"]
                          for record in table["evaluation_records"]}, expected)
        self.assertEqual(json.dumps(handed), before)


class UnverifiableRecord(unittest.TestCase):
    def test_changed_completion_is_not_believed_and_its_readings_are_assessed_when_read(self):
        study, case, db, run, cursor = settled_study(claims=False)
        self.addCleanup(study.doCleanups)

        def read():
            return verdicts(evidence_audit_closeout.build_evidence_table(db, run, through_event=cursor))

        self.assertEqual(read(), VERDICTS)
        completion = json.loads(db.execute("SELECT completion_json FROM p0_execution_manifests WHERE job_id=?",
                                           (case["job_id"],)).fetchone()[0])
        for readings in completion["reading_assessments"]["outputs"].values():
            for rows in readings.values():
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
        rows = v62_outputs._cohort_rows(document, {"scores": {"confidence_gates/0": self.RULE}},
                                        lambda metric, pointer: None, {})
        self.assertEqual([row["status"] for row in rows[self.POINTER]], ["MET"])
        rows[self.POINTER][0]["status"] = status
        return rows

    def status(self, recorded, *, pointer=POINTER, clause="confidence_gates/0", reading=Reading(.9, Scale.stated("1")),
               **rule):
        return v62_outputs.reading_assessment(recorded, pointer, clause, "iptm", reading,
                                              {**self.RULE, **rule})["status"]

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
        rows = v62_outputs._cohort_rows(document, {"scores": {}, "pose": rule}, lambda metric, pointer: None, {})
        pointer, reading = v62_outputs.pose_reading(document["candidates"][0], 0, lambda metric, pointer: None, None)
        self.assertEqual([row["status"] for row in rows[pointer]], ["UNMET"])

        def read(rule):
            return v62_outputs.reading_assessment(rows, pointer, "pose_preservation", POSE, reading, rule)

        self.assertEqual(read(rule)["status"], "UNMET")
        observed = read(dict(threshold=None, unit="angstrom", operator=None))
        self.assertEqual((observed["status"], observed["threshold"], observed["threshold_unit"], observed["value"]),
                         ("OBSERVED_NO_THRESHOLD", None, "angstrom", 3.5))

    def test_record_of_other_criteria_or_of_another_output_does_not_answer(self):
        completion = {"reading_assessments": {"assessor": v62_outputs.ASSESSOR, "criteria_sha256": "a" * 64,
                                              "outputs": {"cohort.json": self.recorded("UNMET")}}}
        self.assertEqual(v62_outputs.recorded_readings(completion, "cohort.json", "a" * 64),
                         completion["reading_assessments"]["outputs"]["cohort.json"])
        self.assertEqual(v62_outputs.recorded_readings(completion, "another.json", "a" * 64), {})
        for other in (completion, {}, None):
            self.assertEqual(v62_outputs.recorded_readings(other, "cohort.json", "b" * 64), {})
        # A completion that recorded nothing answers nothing, also where no criteria could be resolved.
        self.assertEqual(v62_outputs.recorded_readings({}, "cohort.json", None), {})

    def test_reading_the_verification_receipt_declares_unassessed_is_not_recorded(self):
        document = {"schema": "gx.candidate_cohort/4", "candidates": [
            {"scores": [{"metric": "iptm", "value": .9, "unit": "1"}]},
            {"scores": [{"metric": "iptm", "value": .7, "unit": "1"}], "raw_measurements": {"iptm": .7, "other": 1}}]}
        admission = {"science_contract": {"criteria_sha256": "a" * 64, "criteria_rules": {
            "required": {}, "scores": {"confidence_gates/0": self.RULE}}}}

        def settle(receipt=None):
            output = {"kind": "gx_candidate_cohort", "sha256": "c" * 64, "output_name": "cohort.json"}
            entry = dict(output)
            recorded = v62_outputs.assess_output_readings(
                admission, [(entry, "application/json", lambda: json.dumps(document).encode())],
                scientific_receipt=receipt)
            self.assertEqual(entry, output)     # The entry that describes the output is left as it was published.
            return {pointer: [row["status"] for row in rows]
                    for pointer, rows in recorded["outputs"]["cohort.json"].items()}

        everything = {self.POINTER: ["MET"], "/candidates/1/scores/0/value": ["UNMET"],
                      "/candidates/1/raw_measurements/iptm": ["UNMET"]}
        self.assertEqual(settle(), everything)
        gap = {"unassessed_measurements": {"c" * 64: {self.POINTER: "the closing bond could not be measured"}}}
        self.assertEqual(settle(gap),
                         {pointer: rows for pointer, rows in everything.items() if pointer != self.POINTER})
        self.assertEqual(settle({"unassessed_measurements": {"d" * 64: {self.POINTER: "another output"}}}), everything)


class ConsensusReport(unittest.TestCase):
    """The direct inter-model RMSD of a consensus report is assessed against the frozen cutoff when its job settles."""

    METRIC = v62_outputs.CONSENSUS_METRIC

    def report(self, pin, *values):
        document = consensus.ec3_report("S", pin, "MET")
        document["molecules"] = [dict(document["molecules"][0], canonical_entity_key=f"S{i}", candidate=f"S{i}",
                                      target_spec_sha256="1" * 64, **({} if value is None else {self.METRIC: value}))
                                 for i, value in enumerate(values)]
        return document

    def test_settled_report_keeps_each_comparison_and_the_table_reads_it(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        note = tmp / "inventory.txt"
        note.write_text("Controlled measurement records for a closeout audit.")
        s, _ = _open_fresh_study(self, run_key="recorded-consensus", goal="Audit recorded direct comparisons.",
                                 input_files=[{"path": str(note), "role": "inventory"}])
        _attach_run_flags(s.conn, s.run_id, {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True})
        assets = ArtifactService(s.conn)
        rule = consensus.criteria(3, True)
        ref = _insert_published_json_artifact(s.conn, s.run_id, filename="criteria.json",
                                              kind="gx_evaluation_criteria", payload=rule)
        pin = assets.describe(ref)["sha256"]
        contract = {"criteria_sha256": pin, "criteria_rules": v62_outputs.criteria_rules(frozen_criteria(rule), ())}
        settle = JobService._settle

        def admitted_with_rules(service, row, outcome):
            """The helper seeds a bare admission. Give it the contract an admission of these criteria records."""
            admission = json.loads(s.conn.execute("SELECT admission_json FROM p0_execution_manifests WHERE job_id=?",
                                                  (row["job_id"],)).fetchone()[0])
            admission["science_contract"] = contract
            s.conn.execute("UPDATE p0_execution_manifests SET admission_json=?, admission_sha256=? WHERE job_id=?",
                           (json.dumps(admission), ids.sha256_of_obj(admission), row["job_id"]))
            return settle(service, row, outcome)

        documents = {"report.json": self.report(pin, 1.3, 3.2, None, True), "note.json": {"schema": "gx.note/1"}}
        with patch.object(JobService, "_settle", admitted_with_rules):
            job = _run_real_job_settle(
                s.conn, assets, run_id=s.run_id, job_id="compare", capability_id="fixture-consensus-reader",
                capability_version="1",
                admission_inputs=[{"role": "evaluation_criteria", "artifact_ref": ref, "sha256": pin}],
                outputs_contract=[{"name": name, "kind": "json_report", "required": True} for name in documents],
                staged_files={name: json.dumps(document).encode() for name, document in documents.items()})
        self.assertEqual(job["status"], "SUCCEEDED")
        completion = manifest.read_manifest(s.conn, "compare")["completion"]
        self.assertEqual({o["output_name"] for o in completion["outputs"]}, set(documents))
        recorded = completion["reading_assessments"]
        self.assertEqual((recorded["assessor"], recorded["criteria_sha256"]), (v62_outputs.ASSESSOR, pin))
        self.assertEqual(list(recorded["outputs"]), ["report.json"])    # The note is no consensus report.
        self.assertEqual({pointer: [(row["frozen_clause"], row["value"], row["unit"], row["quantity_kind"],
                                     row["operator"], row["threshold"], row["threshold_unit"], row["status"])
                                    for row in rows] for pointer, rows in recorded["outputs"]["report.json"].items()},
                         {f"/molecules/0/{self.METRIC}": [("inter_model_consensus", 1.3, "angstrom", "length", "<=", 2,
                                                          "angstrom", "MET")],
                          f"/molecules/1/{self.METRIC}": [("inter_model_consensus", 3.2, "angstrom", "length", "<=", 2,
                                                          "angstrom", "UNMET")]})

        def statuses():
            table = evidence_audit_closeout.build_evidence_table(s.conn, s.run_id)
            return {record["candidate"]: record["metrics"][0]["status"] for record in table["evaluation_records"]
                    if record.get("architecture_family") == "gx_consensus"}

        expected = {"S0": "MET", "S1": "UNMET", "S2": "UNASSESSED", "S3": "UNASSESSED"}
        self.assertEqual(statuses(), expected)
        # The two recorded comparisons are read. The others have no valid reading under a required direct comparison.
        with patch.object(scientific_units, "assess_reading", side_effect=AssertionError("compared for the table")):
            self.assertEqual(statuses(), expected)

    def test_record_answers_for_the_frozen_cutoff_and_any_other_cutoff_is_assessed(self):
        rows = v62_outputs._consensus_rows(self.report("a" * 64, 1.3, None, "1.3", True, float("nan"), 2),
                                           dict(threshold=2.0))
        self.assertEqual({pointer: [row["status"] for row in recorded] for pointer, recorded in rows.items()},
                         {f"/molecules/0/{self.METRIC}": ["MET"], f"/molecules/5/{self.METRIC}": ["MET"]})
        rows[f"/molecules/0/{self.METRIC}"][0]["status"] = "UNMET"   # a status the comparison would not give
        read = v62_outputs.consensus_assessment
        self.assertEqual(read(rows, 0, 1.3, 2)["status"], "UNMET")
        self.assertEqual(read(rows, 0, 1.3, 9)["status"], "MET")
        self.assertEqual(read(rows, 0, 1.31, 2)["status"], "MET")
        self.assertEqual(read(rows, 1, 1.3, 2)["status"], "MET")
        self.assertEqual(read({}, 0, 3.2, 2)["status"], "UNMET")

    def test_output_that_is_no_consensus_report_or_has_no_frozen_cutoff_keeps_no_rows(self):
        report = self.report("a" * 64, 1.3)
        rules = v62_outputs.criteria_rules(frozen_criteria(consensus.criteria(3, True)), ())

        def settle(rules, document, name="report.json", media="application/json"):
            output = {"kind": "json_report", "sha256": "c" * 64, "output_name": name}
            read = []
            recorded = v62_outputs.assess_output_readings(
                {"science_contract": {"criteria_sha256": "a" * 64, "criteria_rules": rules}},
                [(output, media, lambda: read.append(name) or json.dumps(document).encode())])
            return bool(recorded), bool(read)

        self.assertEqual(settle(rules, report), (True, True))
        self.assertEqual(settle(rules, {"schema": "gx.note/1", "molecules": report["molecules"]}), (False, True))
        self.assertEqual(settle(rules, report, "report.bin", "application/octet-stream"), (False, False))
        self.assertEqual(settle({k: v for k, v in rules.items() if k != "consensus"}, report), (False, False))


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
        self.assertEqual(list(rules["scores"]), ["site_coverage", "confidence_gates/0", "confidence_gates/1",
                                                 "site_contact"])
        self.assertEqual(rules.keys(), {"required", "scores"})
        cutoffs = v62_outputs.criteria_rules(frozen_criteria(consensus.criteria(3, True)), ())
        self.assertEqual((cutoffs["pose"], cutoffs["consensus"]),
                         (dict(metrics=(POSE,), operator="<=", threshold=2, unit="angstrom"),
                          dict(metrics=(v62_outputs.CONSENSUS_METRIC,), operator="<=", threshold=2, unit="angstrom")))
        parsed = frozen_criteria(self.CRITERIA)
        # What the admission recorded is returned as recorded, whatever the criteria would compile to now.
        contract["criteria_rules"] = {"required": {}, "scores": {}}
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
