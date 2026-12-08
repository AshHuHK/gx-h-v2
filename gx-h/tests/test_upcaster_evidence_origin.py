"""The evidence origin of publications recorded before publications recorded one, and of consumption-gate slices
recorded before slices recorded the members they selected.

Whether a publication is that old is decided once, in upcasters. The lookups of the run's records are handed in and
asked one by one, in the order the host has always asked them, each only when the ones before it did not answer.
"""
import unittest

from gx_core.p0 import upcasters

REF, JOB, PARENT = "gxa_slice", "job_1", "gxa_parent"
GATE = "gx_consumption_gate"


class Lookups:
    """Stand-ins for the lookups of one publication. Each records that it was asked, in one shared order."""

    def __init__(self, transfer=None, sliced=False, admitted=False):
        self.answers, self.asked = {"transfer": transfer, "sliced": sliced, "admitted": admitted}, []

    def __getattr__(self, name):
        def ask(*args):
            self.asked.append((name, *args))
            return self.answers[name]
        return ask

    def origin(self, provenance=None, *, job=None, origin="BACKEND", history_complete=True):
        return upcasters.unrecorded_evidence_origin(
            REF, job, origin, provenance or {}, transferred_from=self.transfer, gate_parent_published=self.sliced,
            admitted=self.admitted, history_complete=history_complete)


class UnrecordedEvidenceOrigin(unittest.TestCase):
    def test_recorded_transfer_answers_first_and_nothing_else_is_asked(self):
        lookups = Lookups(transfer=["gxa_before"], sliced=True, admitted=True)
        provenance = {"parent_cohort_artifact_ref": PARENT, "transform_id": "t", "parent_artifact_refs": ["gxa_t"]}
        self.assertEqual(lookups.origin(provenance, job=JOB, origin="JOB_OUTPUT"),
                         {"kind": "DERIVED_SAME_SOURCE", "parents": ["gxa_before"], "activity_id": REF})
        self.assertEqual(lookups.asked, [("transfer",)])

    def test_parent_cohort_the_gate_sliced_answers_next(self):
        lookups = Lookups(sliced=True, admitted=True)
        provenance = {"parent_cohort_artifact_ref": PARENT, "transform_id": "t", "parent_artifact_refs": ["gxa_t"]}
        self.assertEqual(lookups.origin(provenance, job=JOB, origin="JOB_OUTPUT"),
                         {"kind": "DERIVED_SAME_SOURCE", "parents": [PARENT], "activity_id": REF})
        self.assertEqual(lookups.asked, [("transfer",), ("sliced", PARENT)])

    def test_transform_parents_answer_when_no_gate_slice_does(self):
        transform = {"transform_id": "t", "parent_artifact_refs": ["gxa_a", "gxa_b"]}
        expected = {"kind": "DERIVED_SAME_SOURCE", "parents": ["gxa_a", "gxa_b"], "activity_id": "t"}
        lookups = Lookups(admitted=True)
        self.assertEqual(lookups.origin({"parent_cohort_artifact_ref": PARENT, **transform}), expected)
        self.assertEqual(lookups.asked, [("transfer",), ("sliced", PARENT)])
        # Without a parent cohort the gate is not asked.
        lookups = Lookups(sliced=True, admitted=True)
        self.assertEqual(lookups.origin(transform, job=JOB, origin="JOB_OUTPUT"), expected)
        self.assertEqual(lookups.asked, [("transfer",)])
        # A transform without parents does not answer.
        lookups = Lookups()
        self.assertEqual(lookups.origin({"transform_id": "t", "parent_artifact_refs": []}), {})
        self.assertEqual(lookups.asked, [("transfer",), ("admitted",)])

    def test_job_output_answers_before_admission_is_asked(self):
        lookups = Lookups(admitted=True)
        self.assertEqual(lookups.origin(job=JOB, origin="JOB_OUTPUT", history_complete=False),
                         {"kind": "DERIVED_NEW_EVALUATION", "activity_id": JOB, "history_complete": True})
        self.assertEqual(lookups.asked, [("transfer",)])

    def test_admission_among_the_run_inputs_answers_last_with_the_history_it_is_given(self):
        for job, origin in ((None, "JOB_OUTPUT"), (JOB, "BACKEND"), (None, "INGEST")):
            for complete in (True, False):
                with self.subTest(job=job, origin=origin, history_complete=complete):
                    lookups = Lookups(admitted=True)
                    self.assertEqual(lookups.origin(job=job, origin=origin, history_complete=complete),
                                     {"kind": "PRIMARY_ACQUIRED", "activity_id": REF, "history_complete": complete})
                    self.assertEqual(lookups.asked, [("transfer",), ("admitted",)])

    def test_no_answer_leaves_the_origin_unrecorded_after_every_lookup_was_asked_once(self):
        lookups = Lookups()
        self.assertEqual(lookups.origin({"parent_cohort_artifact_ref": PARENT}), {})
        self.assertEqual(lookups.asked, [("transfer",), ("sliced", PARENT), ("admitted",)])


class UnrecordedSliceMembers(unittest.TestCase):
    REBUILT = {"member_artifact_refs": ["gxa_receipt"], "member_source_groups": []}
    PROVENANCE = {"parent_cohort_artifact_ref": PARENT, "parent_cohort_sha256": "0" * 64}

    def read(self, fact, publisher=GATE, provenance=None):
        asked = []

        def details():
            asked.append(("provenance",))
            return provenance or self.PROVENANCE

        def rebuild(read):
            asked.append(("rebuild", read))
            return self.REBUILT
        return upcasters.unrecorded_slice_members(fact, publisher, details, rebuild), asked

    def test_origin_that_recorded_its_members_or_was_not_published_by_the_gate_is_read_as_it_is(self):
        derived = {"kind": "DERIVED_SAME_SOURCE", "parents": [PARENT], "activity_id": REF}
        for fact, publisher in ((derived, "gx_job"), ({**derived, "selected_members": []}, GATE),
                                ({**derived, "selected_members": [{"index": 0}], "member_source_groups": [[]]}, GATE),
                                ({**derived, "member_source_groups": [["gxa_a", "gxa_b"]]}, GATE),
                                ({**derived, "member_source_groups": []}, GATE)):
            with self.subTest(fact=fact, publisher=publisher):
                read, asked = self.read(fact, publisher)
                self.assertIs(read, fact)
                self.assertEqual(asked, [])

    def test_gate_slice_without_members_is_rebuilt_from_its_parent_cohort(self):
        derived = {"kind": "DERIVED_SAME_SOURCE", "parents": [PARENT], "activity_id": REF}
        for fact in (derived, {**derived, "member_source_groups": [["gxa_a", "gxa_b"], []]}):
            with self.subTest(fact=fact):
                read, asked = self.read(fact)
                self.assertEqual(read, {**fact, **self.REBUILT})
                self.assertEqual(asked, [("provenance",), ("rebuild", self.PROVENANCE)])

    def test_gate_slice_whose_parent_cohort_is_not_among_its_parents_is_read_as_it_is(self):
        for fact in ({"kind": "DERIVED_SAME_SOURCE", "parents": ["gxa_other"], "activity_id": REF}, {}):
            with self.subTest(fact=fact):
                read, asked = self.read(fact)
                self.assertIs(read, fact)
                self.assertEqual(asked, [("provenance",)])


if __name__ == "__main__":
    unittest.main()
