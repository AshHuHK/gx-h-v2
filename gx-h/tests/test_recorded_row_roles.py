"""Each row of a cohort is given the role function's answer once, when its job settles, and every table reads that.

A row that no record answers for is decided where it is read, by the same function. The roles declared for an
evaluation are applied to the answer when the table is built, as before.
"""
import contextlib
import hashlib
import json
import sys
import unittest
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.jobs.service import JobService
from gx_core.p0 import evaluation_roles, evidence_audit_closeout, manifest, upcasters, v62_outputs
from tests import test_track25_evaluation_roles as roles
from tests.test_phase1_commit1c import _run_real_job_settle
from tests.test_resolved_project_closure import pair_coordinates

CANDIDATE = {"origin_kind": "de_novo", "eval_role": "candidate_eval"}
UNPROVEN = {"origin_kind": "UNKNOWN", "eval_role": "UNKNOWN"}
MODEL = b"data_model\n#\n"
# What each job of the study seals: {job: {output name: {pointer: role}}}.
SEALED = {
    "job-parent": {"parent.json": {"/candidates/0": CANDIDATE}},
    # The row names the admitted coordinates as the match with its parent, and the admitted cohort as that parent.
    "job-proven": {"evaluation.json": {"/candidates/0": CANDIDATE}},
    # The row names coordinates that were not admitted.
    "job-unproven": {"evaluation.json": {"/candidates/0": UNPROVEN}},
    # The first row measured a structure its own job published, the second one that is nowhere among the job's
    # inputs and outputs.
    "job-built": {"evaluation.json": {"/candidates/0": CANDIDATE, "/candidates/1": UNPROVEN}},
    # The cohort states a role for its rows, its second row another for itself, and its third an origin.
    "job-stated": {"evaluation.json": {
        "/candidates/0": {"origin_kind": "de_novo", "eval_role": "positive_control"},
        "/candidates/1": {"origin_kind": "de_novo", "eval_role": "parent_baseline"},
        "/candidates/2": {"origin_kind": "literature_parent", "eval_role": "positive_control"}}},
    # The row is the skeleton of a parent, which the role function ranks above the control its lineage declares.
    "job-declared": {"evaluation.json": {
        "/candidates/0": {"origin_kind": "parent_skeleton", "eval_role": "parent_baseline"}}},
}
ROLES = {"Parent": CANDIDATE, "Proven": CANDIDATE, "Unproven": UNPROVEN, "Built": CANDIDATE, "Elsewhere": UNPROVEN,
         "Control": SEALED["job-stated"]["evaluation.json"]["/candidates/0"],
         "Baseline": SEALED["job-stated"]["evaluation.json"]["/candidates/1"],
         "Known": SEALED["job-stated"]["evaluation.json"]["/candidates/2"],
         # The table applies the one role declared for the evaluation; the origin stays.
         "Declared": {"origin_kind": "parent_skeleton", "eval_role": "positive_control"}}


def settled_comparisons():
    """One run whose jobs published the rows named above. Returns (fixture, db, run); the caller cleans up."""
    fixture = roles.RoleEvidenceExport()
    try:
        study, _ = fixture.study()
        db, run, assets = study.conn, study.run_id, ArtifactService(study.conn)

        def pin(role, ref):
            return {"role": role, "artifact_ref": ref, "sha256": assets.describe(ref)["sha256"]}

        def settle(job, inputs, rows, role=None, **files):
            result = _run_real_job_settle(
                db, assets, run_id=run, job_id=job, capability_id="independent-comparison-" + job,
                capability_version="1", admission_inputs=[*inputs, pin("evaluation_criteria", fixture.criteria)],
                outputs_contract=[{"kind": "gx_candidate_cohort", "name": "evaluation.json", "required": True},
                                  *({"kind": "predicted_structure", "name": name, "required": True} for name in files)],
                staged_files={"evaluation.json": json.dumps(fixture.cohort(rows, role)).encode(), **files})
            assert result["status"] == "SUCCEEDED", dict(result)

        def row(name, role=None, **lineage):
            made = fixture.row(name, "review-" + name, role)
            made["evaluation_lineage"].update(lineage)
            return made

        coordinates = assets.publish_bytes(
            namespace=f"{run}/inputs", rel_path="sample.cif", kind="mmcif_structure",
            data=pair_coordinates().encode(), media_type="chemical/x-cif", run_id=run)
        subject = pin("structure", coordinates.artifact_ref)
        parent = fixture.settle(study, "job-parent", "seed-design",
                                {"parent.json": fixture.cohort([fixture.row("Parent", "initial")])})["parent.json"]
        for name, matched in (("Proven", coordinates.sha256), ("Unproven", "0" * 64)):
            settle("job-" + name.lower(), [pin("parent_cohort", parent), subject],
                   [row(name, parent_cohort_sha256=assets.describe(parent)["sha256"],
                        parent_match_type="exact_structure_sha256", parent_match_evidence={"matched_sha256": matched})])
        settle("job-built", [subject],
               [row("Built", conformer_structure_sha256=hashlib.sha256(MODEL).hexdigest()),
                row("Elsewhere", conformer_structure_sha256="1" * 64)], **{"model.cif": MODEL})
        settle("job-stated", [], [row("Control"), row("Baseline", "parent_baseline"),
                                   dict(row("Known"), origin_kind="literature_parent")], "positive_control")
        settle("job-declared", [],
               [dict(row("Declared", control_role="positive_control"), origin_kind="parent_skeleton")])
    except BaseException:
        fixture.doCleanups()
        raise
    return fixture, db, run


def roles_in(table):
    return {record["candidate"]: {"origin_kind": record["origin_kind"], "eval_role": record["eval_role"]}
            for record in table["evaluation_records"]}


class SettledComparisons(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture, cls.db, cls.rid = settled_comparisons()
        cls.addClassCleanup(fixture.doCleanups)

    def table(self):
        return evidence_audit_closeout.build_evidence_table(self.db, self.rid)

    def test_sealed_completion_keeps_the_role_of_each_row_and_the_status_of_its_job_states_none(self):
        for job, expected in SEALED.items():
            with self.subTest(job):
                sealed = manifest.read_manifest(self.db, job)
                recorded = sealed["completion"]["reading_assessments"]
                self.assertEqual(recorded["roles"], expected)
                # No rule was frozen for these jobs, so the record holds no assessed reading beside the roles.
                self.assertEqual({key: value for key, value in recorded.items() if key != "roles"},
                                 {"assessor": v62_outputs.ASSESSOR, "criteria_sha256": None, "outputs": {}})
                status = json.dumps(JobService(self.db).view(
                    self.db.execute("SELECT * FROM jobs WHERE job_id=?", (job,)).fetchone()))
                self.assertIn(next(iter(expected)), status)
                for word in ("reading_assessments", "eval_role", "origin_kind"):
                    self.assertNotIn(word, json.dumps(sealed["completion"]["outputs"]))
                    self.assertNotIn(word, status)

    def test_table_reads_the_recorded_role_and_decides_no_such_row_again(self):
        plain = self.table()
        self.assertEqual(roles_in(plain), ROLES)
        with patch.object(evaluation_roles, "origin_and_role", side_effect=AssertionError("decided again when read")):
            again = self.table()
        self.assertEqual((again["rows"], again["evaluation_records"]), (plain["rows"], plain["evaluation_records"]))

    def test_recorded_role_stands_where_the_decision_would_now_be_another(self):
        with patch.object(evaluation_roles, "origin_and_role", return_value=("carrier_sequence", "reference_creation")):
            self.assertEqual(roles_in(self.table()), ROLES)

    def test_role_the_row_declares_replaces_the_recorded_answer_where_the_table_is_built_as_before(self):
        # The roles declared for one evaluation can come from any publication of the run, so the table applies them
        # to the recorded answer when it is built. Here the lineage of the row declares the only one.
        recorded = manifest.read_manifest(self.db, "job-declared")["completion"]["reading_assessments"]["roles"]
        self.assertEqual(recorded["evaluation.json"]["/candidates/0"]["eval_role"], "parent_baseline")
        self.assertEqual(roles_in(self.table())["Declared"],
                         {"origin_kind": "parent_skeleton", "eval_role": "positive_control"})

    def test_table_built_without_the_records_decides_each_row_and_is_the_same_table(self):
        plain = self.table()
        with patch.object(evidence_audit_closeout, "recorded_roles", return_value={}):
            decided = self.table()
            with patch.object(evaluation_roles, "origin_and_role", side_effect=AssertionError("asked")):
                self.assertRaises(AssertionError, self.table)
        self.assertEqual((decided["rows"], decided["evaluation_records"]), (plain["rows"], plain["evaluation_records"]))

    def test_observation_handed_in_keeps_the_role_it_states_and_is_read_once_where_it_enters(self):
        reading = dict(capability="by-hand", dimension="confidence_gate", metric_id="iptm", value=1, operator="<=",
                       threshold=2)
        handed = [dict(reading, candidate="S1"), dict(reading, candidate="S2", eval_role="parent_baseline"),
                  dict(reading, candidate="S3", eval_role="positive_control", origin_kind="external_control")]
        before, asked, read = json.dumps(handed), [], upcasters.handed_in_role
        with patch.object(upcasters, "handed_in_role", lambda obs: asked.append(obs["candidate"]) or read(obs)):
            table = evidence_audit_closeout.build_evidence_table(self.db, self.rid, explicit_observations=handed)
        self.assertEqual(asked, ["S1", "S2", "S3"])
        # One that states no role is the evaluation of a de novo candidate, as it always was.
        expected = {"S1": ("candidate_eval", "de_novo"), "S2": ("parent_baseline", "de_novo"),
                    "S3": ("positive_control", "external_control")}
        # The table adds rows of its own for what the frozen criteria of the run require and nobody measured.
        for place in ("rows", "evaluation_records"):
            self.assertEqual({item["candidate"]: (item["eval_role"], item["origin_kind"])
                              for item in table[place] if item["capability"] == "by-hand"}, expected)
        self.assertEqual(json.dumps(handed), before)


class UnverifiableRecord(unittest.TestCase):
    def test_changed_completion_is_not_believed_and_its_rows_are_decided_when_read(self):
        fixture, db, run = settled_comparisons()
        self.addCleanup(fixture.doCleanups)

        def read():
            return roles_in(evidence_audit_closeout.build_evidence_table(db, run))

        self.assertEqual(read(), ROLES)
        completion = json.loads(db.execute("SELECT completion_json FROM p0_execution_manifests WHERE job_id=?",
                                           ("job-unproven",)).fetchone()[0])
        completion["reading_assessments"]["roles"]["evaluation.json"]["/candidates/0"] = CANDIDATE
        db.execute("UPDATE p0_execution_manifests SET completion_json=? WHERE job_id=?",
                   (json.dumps(completion), "job-unproven"))
        with patch.object(evaluation_roles, "origin_and_role",
                          side_effect=AssertionError("the changed record was not consulted")):
            self.assertRaises(AssertionError, read)
        self.assertEqual(read(), ROLES)


class RecordedOrDecided(unittest.TestCase):
    """The record answers for the row it names. Any other row is decided when it is asked for."""

    COHORT = {"schema": "gx.candidate_cohort/4", "candidates": [{"candidate_id": "A"}, {"candidate_id": "B"}]}
    # A pair the decision would not give for these rows, so it can only have come from the record.
    RECORDED = {"/candidates/0": {"origin_kind": "carrier_sequence", "eval_role": "reference_creation"}}

    def read(self, recorded, index):
        return evaluation_roles.row_role(recorded, index, self.COHORT["candidates"][index], self.COHORT, {}, {})

    def test_recorded_pair_answers_for_its_row_and_any_other_row_is_decided(self):
        self.assertEqual(self.read(self.RECORDED, 0), ("carrier_sequence", "reference_creation"))
        self.assertEqual(self.read(self.RECORDED, 1), ("de_novo", "candidate_eval"))
        self.assertEqual(self.read({}, 0), ("de_novo", "candidate_eval"))

    def test_record_of_another_output_does_not_answer(self):
        completion = {"reading_assessments": {"assessor": v62_outputs.ASSESSOR, "criteria_sha256": None, "outputs": {},
                                              "roles": {"cohort.json": self.RECORDED}}}
        self.assertEqual(v62_outputs.recorded_roles(completion, "cohort.json"), self.RECORDED)
        self.assertEqual(v62_outputs.recorded_roles(completion, "another.json"), {})
        # A completion that recorded readings and no role, one that recorded nothing, and no completion at all.
        for other in ({"reading_assessments": {"assessor": v62_outputs.ASSESSOR, "outputs": {}}}, {}, None):
            self.assertEqual(v62_outputs.recorded_roles(other, "cohort.json"), {})

    def test_settlement_decides_the_rows_of_cohorts_only_and_leaves_out_what_it_cannot_read(self):
        read = []

        def output(name, kind, content):
            return ({"kind": kind, "sha256": "c" * 64, "output_name": name}, "application/json",
                    lambda: read.append(name) or content)

        cohort = json.dumps(self.COHORT).encode()
        outputs = [output("cohort.json", "gx_candidate_cohort", cohort), output("report.json", "json_report", cohort),
                   output("torn.json", "gx_candidate_cohort", cohort[:20]),
                   output("list.json", "candidate_cohort", b'[{"candidate_id": "A"}]'),
                   output("rows.json", "candidate_cohort", b'{"candidates": ["A", {"candidate_id": "B"}]}'),
                   output("none.json", "candidate_cohort", b'{"candidates": []}')]
        decided = {"origin_kind": "de_novo", "eval_role": "candidate_eval"}
        self.assertEqual(evaluation_roles.published_roles(None, {"inputs": []}, outputs),
                         {"cohort.json": {"/candidates/0": decided, "/candidates/1": decided},
                          "rows.json": {"/candidates/1": decided}})
        self.assertEqual(read, ["cohort.json", "torn.json", "list.json", "rows.json", "none.json"])
        # A job with no admission record has nothing to decide a role from, and seals no completion.
        del read[:]
        self.assertEqual((evaluation_roles.published_roles(None, None, outputs), read), ({}, []))

    def test_roles_are_sealed_whether_or_not_a_rule_is_frozen_and_nothing_is_sealed_where_there_is_neither(self):
        roles_of_job = {"cohort.json": self.RECORDED}
        self.assertEqual(v62_outputs.assess_output_readings({}, [], roles=roles_of_job),
                         {"assessor": v62_outputs.ASSESSOR, "criteria_sha256": None, "outputs": {},
                          "roles": roles_of_job})
        for nothing in ({}, None):
            self.assertIsNone(v62_outputs.assess_output_readings({}, [], roles=nothing))


class UnrecordedAtSettlement(unittest.TestCase):
    """What a job's outputs read as is recorded where it can be. A job never fails because it cannot be."""

    def test_job_whose_outputs_cannot_be_decided_or_assessed_settles_and_seals_no_record(self):
        fixture = roles.RoleEvidenceExport()
        self.addCleanup(fixture.doCleanups)
        study, _ = fixture.study()
        db, run, assets = study.conn, study.run_id, ArtifactService(study.conn)
        criteria = {"role": "evaluation_criteria", "artifact_ref": fixture.criteria,
                    "sha256": assets.describe(fixture.criteria)["sha256"]}

        def cohort(name):
            return json.dumps(fixture.cohort([fixture.row(name, "review-" + name)]))

        # One field of the row nests deeper than the interpreter reads, so its role cannot be decided.
        depth = sys.getrecursionlimit() + 100
        deep = cohort("Deep").replace('"chemistry": "linear"', '"chemistry": ' + "[" * depth + "]" * depth)
        self.assertRaises(RecursionError, json.loads, deep)
        cases = {"job-deep": (deep, contextlib.nullcontext()),
                 # The readings of a job whose rules are frozen are read by the step beside it.
                 "job-unassessed": (cohort("Plain"), patch.object(
                     v62_outputs, "assess_output_readings", side_effect=RuntimeError("cannot be assessed")))}
        for job, (document, failure) in cases.items():
            with self.subTest(job), failure:
                result = _run_real_job_settle(
                    db, assets, run_id=run, job_id=job, capability_id="unrecorded-" + job, capability_version="1",
                    admission_inputs=[criteria],
                    outputs_contract=[{"kind": "gx_candidate_cohort", "name": "evaluation.json", "required": True}],
                    staged_files={"evaluation.json": document.encode()})
                self.assertEqual(result["status"], "SUCCEEDED", dict(result))
                completion = manifest.read_manifest(db, job)["completion"]
                self.assertEqual([output["output_name"] for output in completion["outputs"]], ["evaluation.json"])
                # Nothing is sealed for its rows: they are decided where they are read.
                self.assertNotIn("reading_assessments", completion)


if __name__ == "__main__":
    unittest.main()
