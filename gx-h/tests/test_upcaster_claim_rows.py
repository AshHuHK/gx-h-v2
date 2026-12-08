"""Claim rows of settlements, and claim bindings of admissions, recorded before they held what is read today.

Whether a record is that old is decided once, in upcasters. The live evaluator and the live binder are handed in and
asked only for an old record; their answers stay in memory.
"""
import unittest

from gx_core.p0 import upcasters

BOUND = [{"dimension": "value", "status": "MET", "claim_binding_id": "value"}]
UNBOUND = [{"dimension": "value", "status": "MET"}]
REPLAYED = [{"dimension": "value", "status": "UNMET", "claim_binding_id": "value"}]
RULE = {"metric_id": "value", "output_name": "mean.json", "operator": ">=", "threshold": 3}


class Asked:
    """A live function that answers one thing and counts how often it is asked."""

    def __init__(self, answer):
        self.answer, self.asked = answer, []

    def __call__(self, *args):
        self.asked.append(args)
        return self.answer


class ClaimRows(unittest.TestCase):
    def read(self, recorded, readable):
        replay, outputs_readable = Asked(REPLAYED), Asked(readable)
        rows = upcasters.unrecorded_claim_assessments(recorded, replay, outputs_readable)
        return rows, len(replay.asked), len(outputs_readable.asked)

    def test_rows_recorded_with_their_binding_stand_and_are_not_replayed(self):
        for recorded in (BOUND, []):
            with self.subTest(recorded=recorded):
                rows, replays, checks = self.read(recorded, True)
                self.assertIs(rows, recorded)
                # As before the move, the outputs are checked first, then the rows: one check, no replay.
                self.assertEqual((replays, checks), (0, 1))

    def test_settlement_without_rows_is_replayed_without_checking_its_outputs(self):
        self.assertEqual(self.read(None, False), (REPLAYED, 1, 0))
        self.assertEqual(self.read(None, True), (REPLAYED, 1, 0))

    def test_rows_without_their_binding_are_replayed_when_the_outputs_can_be_read(self):
        self.assertEqual(self.read(UNBOUND, True), (REPLAYED, 1, 1))
        self.assertEqual(self.read([*BOUND, *UNBOUND], True), (REPLAYED, 1, 1))

    def test_rows_without_their_binding_stand_when_the_outputs_cannot_be_read(self):
        rows, replays, checks = self.read(UNBOUND, False)
        self.assertIs(rows, UNBOUND)
        self.assertEqual((replays, checks), (0, 1))


class ClaimBindings(unittest.TestCase):
    def test_admission_that_recorded_its_bindings_or_holds_no_claims_is_read_as_it_is(self):
        for contract in ({"required_claims": {"value": RULE}, "claim_bindings": {}},
                         {"required_claims": {"value": RULE}, "claim_bindings": {"value": {"binding_id": "value"}}},
                         {"required_claims": {}}, {"version": "fixture/1"}, None):
            admission = {"job_id": "job", "inputs": [], **({"science_contract": contract} if contract is not None else {})}
            with self.subTest(contract=contract):
                bind = Asked({"bound": True})
                self.assertIs(upcasters.unrecorded_claim_bindings(admission, bind), admission)
                self.assertEqual(bind.asked, [])

    def test_admission_with_claims_and_no_bindings_is_bound_by_the_binder_handed_in(self):
        admission = {"job_id": "job", "inputs": [], "science_contract": {"required_claims": {"value": RULE}}}
        bound = dict(admission, science_contract=dict(admission["science_contract"], claim_bindings={}))
        bind = Asked(bound)
        self.assertIs(upcasters.unrecorded_claim_bindings(admission, bind), bound)
        self.assertEqual(bind.asked, [(admission,)])


if __name__ == "__main__":
    unittest.main()
