"""What a consumer is told about a cohort's members changes only with the records of those same members.

A second design on the same backbone names its members alike and is recorded under the same structure key, the
backbone's. Settling it, with or without a refuted member, leaves the first cohort as it was. Within a cohort, refuting
one member changes that member only. A cohort copied by a later job, without a member's refutation, does not clear
that member. Every cohort is settled through the job service, so the structure verifier writes its rows.
"""
import json
import tempfile
import unittest
from pathlib import Path

from gx_core.p0 import consumption_gate as gate, sci_verification
from tests.test_phase1_commit1c import PORTABLE, _open_temp_db, _publish_file, _run_real_job_settle, _seed_run

BACKBONE = PORTABLE / "1qys/1qys.cif"
MEMBERS = ("cand-000", "cand-001")
CRITERIA = "c" * 64
REFUTED = {"REJECTED": "INELIGIBLE_REJECTED", "CONTRADICTED": "INELIGIBLE_CONTRADICTED"}


def cohort(number, backbone, verdicts):
    """The cohort a sequence designer writes for one backbone; `verdicts` maps members to their overall verdict."""
    candidates = []
    for member, sequence in zip(MEMBERS, ("ACDEFGHIKL", "MNPQRSTVWY")):
        sequence, evaluation = sequence + "G" * number, f"eval-{number}-{member}"
        candidates.append({
            "candidate_id": member, "member_id": member, "evaluation_id": evaluation, "sequence": sequence,
            "chemistry": "linear", "canonical_entity_key": "linear:" + sequence, "eval_role": "sequence_design",
            "evaluation_lineage": {"evaluation_id": evaluation, "stage": "sequence_design",
                                   "parent_match_type": "backbone_input", "input_structure_sha256": backbone,
                                   "evaluation_criteria_sha256": CRITERIA},
            **({"verdicts": {"overall_verdict": verdicts[member]}} if member in verdicts else {})})
    return {"schema": "gx.candidate_cohort/4", "cohort_id": f"design-{number}", "target_id": "1QYS",
            "candidates": candidates}


def scan(backbone, verdicts, stated=False):
    """A cohort whose members declare the structure they were taken from; with `stated`, what they are too."""
    candidates = []
    for member, sequence in zip(MEMBERS, ("ACDEFGHIKL", "MNPQRSTVWY")):
        candidates.append(dict(
            candidate_id=member, member_id=member, chemistry="linear", structure={"sha256": backbone},
            **({"sequence": sequence, "canonical_entity_key": "linear:" + sequence} if stated else {}),
            **({"verdicts": {"overall_verdict": verdicts[member]}} if member in verdicts else {})))
    return {"schema": "gx.candidate_cohort/4", "target_id": "1QYS", "cohort_id": "scan", "candidates": candidates}


class Designs(unittest.TestCase):
    """One run with a published backbone; its cohorts are settled through the job service."""

    def setUp(self):
        self.conn, self.assets = _open_temp_db(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.addCleanup(self.conn.close)
        self.run_id = "gxr_shared_backbone"
        _seed_run(self.conn, self.run_id)
        self.backbone = _publish_file(self.conn, self.assets, run_id=self.run_id, namespace=f"{self.run_id}/in",
                                      rel_path="backbone.cif", src=BACKBONE, kind="mmcif_structure", origin="INGEST")

    def design(self, number, verdicts, doc=None):
        """Settle a sequence design on the backbone; return its cohort artifact."""
        doc = cohort(number, self.backbone["sha256"], verdicts) if doc is None else doc
        self.assertTrue(sci_verification.validate_science_io_document(doc)["valid"], doc)
        job = f"gxj_design_{number}"
        settled = _run_real_job_settle(
            self.conn, self.assets, run_id=self.run_id, job_id=job, capability_id="sequence-design",
            capability_version="1", outputs_contract=[
                {"name": "candidate-cohort.json", "kind": "gx_candidate_cohort", "required": True}],
            admission_inputs=[{"role": "structure", "artifact_ref": self.backbone["artifact_ref"],
                               "sha256": self.backbone["sha256"]}],
            staged_files={"candidate-cohort.json": json.dumps(doc).encode()})
        self.assertEqual(settled["status"], "SUCCEEDED")
        # The verifier keys each member by the backbone it was designed on.
        keys = self.conn.execute("SELECT DISTINCT member_id, structure_sha256, criteria_sha256 "
                                 "FROM p0_consumption_eligibility_log WHERE job_id=?", (job,)).fetchall()
        self.assertEqual(sorted(map(tuple, keys)), [(member, self.backbone["sha256"], CRITERIA) for member in MEMBERS])
        ref, = self.conn.execute("SELECT artifact_ref FROM artifacts WHERE job_id=? "
                                 "AND rel_path='files/candidate-cohort.json'", (job,)).fetchone()
        return ref

    def told(self, ref):
        """What a backbone consumer is told about the cohort and each of its members, with and without criteria."""
        def answer(scope):
            try:
                got = gate.check_artifact_consumable(self.conn, self.run_id, ref, consumer_capability="collector@1",
                                                     consumption_path="direct_artifact_ref",
                                                     explicit_purpose=gate.PURPOSE_BACKBONE, **scope)
            except gate.ConsumptionEligibilityBlocked as blocked:
                return blocked.details["eligibility_status"], blocked.details.get("reason")
            return ("ELIGIBLE" if got["eligible"] and got["checked"] else "NOT_CHECKED",
                    got.get("eligible_members"), [(b.get("member_id"), b.get("eligibility_status"))
                                                  for b in got.get("blocked_members") or ()])
        scopes = {"cohort": {}, **{member: {"member_id": member} for member in MEMBERS}}
        return {(name, criteria): answer(dict(scope, **({"criteria_sha256": CRITERIA} if criteria else {})))
                for name, scope in scopes.items() for criteria in (False, True)}

    def copy(self, ref, doc):
        """Settle a later job that takes the cohort `ref` and re-emits `doc`; return the copy."""
        settled = _run_real_job_settle(
            self.conn, self.assets, run_id=self.run_id, job_id="gxj_copy", capability_id="cohort-copy",
            capability_version="1", outputs_contract=[
                {"name": "candidate-cohort.json", "kind": "gx_candidate_cohort", "required": True}],
            admission_inputs=[{"role": "readings", "artifact_ref": ref,
                               "sha256": self.assets.describe(ref)["sha256"]}],
            staged_files={"candidate-cohort.json": json.dumps(doc).encode()})
        self.assertEqual(settled["status"], "SUCCEEDED")
        copied, = self.conn.execute("SELECT artifact_ref FROM artifacts WHERE job_id='gxj_copy' "
                                    "AND rel_path='files/candidate-cohort.json'").fetchone()
        return copied


class SharedBackbone(Designs):
    def test_a_second_design_on_the_same_backbone_leaves_the_first_as_it_was(self):
        first = self.design(1, {})
        alone = self.told(first)
        for criteria in (False, True):
            self.assertEqual(alone["cohort", criteria], ("ELIGIBLE", list(MEMBERS), []))
            for member in MEMBERS:
                self.assertEqual(alone[member, criteria], ("ELIGIBLE", None, []))
        for number, verdicts in enumerate(({}, {"cand-000": "REJECTED"}, {"cand-001": "CONTRADICTED"}), start=2):
            with self.subTest(verdicts=verdicts):
                second = self.design(number, verdicts)
                self.assertEqual(self.told(first), alone)
                told = self.told(second)
                for criteria in (False, True):
                    if not verdicts:
                        self.assertEqual(told["cohort", criteria], alone["cohort", criteria])
                    for member in MEMBERS:
                        self.assertEqual(told[member, criteria][0], REFUTED.get(verdicts.get(member), "ELIGIBLE"))


class CohortCopies(Designs):
    """A later job re-emits a settled cohort without one member's refutation."""

    def test_a_copy_of_a_design_without_its_refutation_does_not_clear_the_member(self):
        first = self.design(1, {"cand-000": "REJECTED"})
        told = self.told(self.copy(first, cohort(1, self.backbone["sha256"], {})))
        for criteria in (False, True):
            self.assertEqual([told[member, criteria][0] for member in MEMBERS], ["INELIGIBLE_REJECTED", "ELIGIBLE"])

    def scanned(self, verdicts):
        """Settle a cohort of members that declare their structure; return its cohort artifact."""
        settled = _run_real_job_settle(
            self.conn, self.assets, run_id=self.run_id, job_id="gxj_scan", capability_id="cohort-scan",
            capability_version="1", outputs_contract=[
                {"name": "candidate-cohort.json", "kind": "gx_candidate_cohort", "required": True}],
            admission_inputs=[], staged_files={
                "candidate-cohort.json": json.dumps(scan(self.backbone["sha256"], verdicts)).encode()})
        self.assertEqual(settled["status"], "SUCCEEDED")
        ref, = self.conn.execute("SELECT artifact_ref FROM artifacts WHERE job_id='gxj_scan' "
                                 "AND rel_path='files/candidate-cohort.json'").fetchone()
        return ref

    def test_a_copy_of_members_with_a_declared_structure_without_its_refutation_does_not_clear_the_member(self):
        told = self.told(self.copy(self.scanned({"cand-001": "REJECTED"}), scan(self.backbone["sha256"], {})))
        # These members name no criteria, so their rows carry none.
        self.assertEqual([told[member, False][0] for member in MEMBERS], ["ELIGIBLE", "INELIGIBLE_REJECTED"])

    def entities(self, member):
        return {row[0] for row in self.conn.execute(
            "SELECT DISTINCT member_entity_sha256 FROM p0_consumption_eligibility_log WHERE member_id=?", (member,))}

    def test_a_copy_that_states_no_sequence_or_entity_key_does_not_clear_the_member(self):
        """A row that says nothing about its member is read with every record of its key, so dropping what
        the member is cannot shed a refutation."""
        first = self.design(1, {"cand-000": "REJECTED"})
        blank = cohort(1, self.backbone["sha256"], {})
        for candidate in blank["candidates"]:
            del candidate["sequence"], candidate["canonical_entity_key"]
        told = self.told(self.copy(first, blank))
        self.assertEqual(sorted(entity is None for entity in self.entities("cand-000")), [False, True])
        for criteria in (False, True):
            self.assertEqual([told[member, criteria][0] for member in MEMBERS], ["INELIGIBLE_REJECTED", "ELIGIBLE"])

    def test_a_copy_that_states_an_entity_does_not_clear_a_member_recorded_without_one(self):
        """A row recorded before this column, like a member that says nothing about itself, states no entity.
        A later copy that states one is read with those rows all the same, so the refutation survives."""
        told = self.told(self.copy(self.scanned({"cand-001": "REJECTED"}),
                                   scan(self.backbone["sha256"], {}, stated=True)))
        self.assertEqual(sorted(entity is None for entity in self.entities("cand-001")), [False, True])
        self.assertEqual([told[member, False][0] for member in MEMBERS], ["ELIGIBLE", "INELIGIBLE_REJECTED"])

    def test_a_copy_that_rotates_a_head_to_tail_ring_does_not_clear_the_member(self):
        """A ring keeps its entity under rotation, so a rewritten copy is read with the original's records."""
        def ring(sequences, verdicts):
            return {"schema": "gx.candidate_cohort/4", "cohort_id": "rings", "target_id": "1QYS", "candidates": [
                {"candidate_id": member, "member_id": member, "evaluation_id": f"eval-ring-{member}",
                 "sequence": sequence, "chemistry": "head_to_tail_amide", "eval_role": "sequence_design",
                 "evaluation_lineage": {"evaluation_id": f"eval-ring-{member}", "stage": "sequence_design",
                                        "parent_match_type": "backbone_input",
                                        "input_structure_sha256": self.backbone["sha256"],
                                        "evaluation_criteria_sha256": CRITERIA},
                 **({"verdicts": {"overall_verdict": verdicts[member]}} if member in verdicts else {})}
                for member, sequence in zip(MEMBERS, sequences)]}
        refuted = {"cand-000": "REJECTED"}
        first = self.design(7, refuted, doc=ring(("ACDEFGHIKL", "MNPQRSTVWY"), refuted))
        told = self.told(self.copy(first, ring(("CDEFGHIKLA", "NPQRSTVWYM"), {})))
        # The rotation is a rewrite of the same ring, so both jobs recorded one entity for the member.
        self.assertEqual(len(self.entities("cand-000")), 1)
        self.assertNotIn(None, self.entities("cand-000"))
        for criteria in (False, True):
            self.assertEqual([told[member, criteria][0] for member in MEMBERS], ["INELIGIBLE_REJECTED", "ELIGIBLE"])


if __name__ == "__main__":
    unittest.main()
