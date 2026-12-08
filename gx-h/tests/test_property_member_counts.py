"""Member counts of a reviewed cohort set are unions of members: order and overlap of the cohorts do not change them."""
import unittest

from hypothesis import given, settings, strategies as st

from tests import test_handoff_sources as populations

MEMBERS = "ABCDE"


@st.composite
def cohort_sets(draw):
    """Cohorts of one endpoint under two conditions; members recur across cohorts, some without a paired effect."""
    cohorts = []
    for _ in range(draw(st.integers(1, 4))):
        variants = draw(st.dictionaries(st.sampled_from(MEMBERS), st.none() | st.integers(1, 9), min_size=1))
        measured = sorted(member for member, value in variants.items() if value is not None)
        paired = draw(st.lists(st.sampled_from(measured), unique=True)) if measured else []
        ratios = {member: draw(st.none() | st.integers(-3, 3)) for member in paired}
        cohorts.append({"endpoint": "activity", "conditions": {"ph": draw(st.sampled_from((7, 8)))}, "variants": variants,
                        "n_paired": len(ratios), "observed_log2_ratio_to_wt": ratios})
    return cohorts


def unions(cohorts):
    """The counts of each condition, counted by hand: every member once."""
    counts = {}
    for ph in sorted({c["conditions"]["ph"] for c in cohorts}):
        same = [c for c in cohorts if c["conditions"]["ph"] == ph]
        counts[ph] = {
            "absolute": len({m for c in same for m, value in c["variants"].items() if value is not None}),
            "paired": len({m for c in same for m in c["observed_log2_ratio_to_wt"]}),
            "log2_effect": len({m for c in same for m, value in c["observed_log2_ratio_to_wt"].items() if value is not None})}
    return counts


class MemberCounts(unittest.TestCase):
    project = populations.CohortPopulation.project

    @settings(max_examples=200, deadline=None, derandomize=True, database=None)
    @given(cohort_sets(), st.randoms(use_true_random=False))
    def test_counts_are_unions_of_members_in_any_order_and_with_any_overlap(self, cohorts, random):
        expected = unions(cohorts)
        everyone = len({m for c in cohorts for m in c["observed_log2_ratio_to_wt"]})
        shuffled = random.sample(cohorts, len(cohorts))
        for arrangement in (cohorts, shuffled, cohorts + shuffled):
            view = self.project(arrangement)
            self.assertEqual({g["conditions"]["ph"]: g["counts"] for g in view["condition_populations"]}, expected)
            self.assertEqual(view["per_endpoint_paired"], {"activity": everyone})


if __name__ == "__main__":
    unittest.main()
