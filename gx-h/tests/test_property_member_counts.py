"""Member counts of a reviewed cohort set are unions of members: order and overlap of the cohorts do not change them."""
import json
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


@st.composite
def archived_and_member_sets(draw):
    """The same cohorts, where any of them may have kept only its count, as archived reviews did: no member lists."""
    cohorts = draw(cohort_sets())
    for cohort in cohorts:
        if draw(st.booleans()):
            del cohort["variants"], cohort["observed_log2_ratio_to_wt"]
    return cohorts


MEMBERS_OF = {
    "absolute": lambda c: {m for m, value in c["variants"].items() if value is not None},
    "paired": lambda c: set(c["observed_log2_ratio_to_wt"]),
    "log2_effect": lambda c: {m for m, value in c["observed_log2_ratio_to_wt"].items() if value is not None},
}


def unique_total(same, name):
    """Counted by hand: distinct members when every cohort's members are known, a lone cohort's own count, else None.

    A cohort without member lists recorded only `n_paired`, so only a paired count of zero tells its members.
    """
    if all("variants" in c or (name == "paired" and c["n_paired"] == 0) for c in same):
        return len(set().union(*(MEMBERS_OF[name](c) for c in same if "variants" in c)))
    if len(same) == 1:
        return same[0]["n_paired"] if name == "paired" else None
    return None


def own_numbers(cohort):
    """What one cohort recorded about itself: its paired count, and its members when it kept them."""
    members = {name: sorted(of(cohort)) for name, of in MEMBERS_OF.items()} if "variants" in cohort else {}
    return json.dumps([cohort["conditions"], {"paired": cohort["n_paired"]}, members], sort_keys=True)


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

    @settings(max_examples=200, deadline=None, derandomize=True, database=None)
    @given(archived_and_member_sets(), st.randoms(use_true_random=False))
    def test_groups_without_members_keep_their_counts_and_leave_the_unique_total_unknown(self, cohorts, random):
        shuffled = random.sample(cohorts, len(cohorts))
        for arrangement in (cohorts, shuffled, cohorts + shuffled):
            view = self.project(arrangement)
            by_condition = {}
            for cohort in arrangement:
                by_condition.setdefault(cohort["conditions"]["ph"], []).append(cohort)
            self.assertEqual({g["conditions"]["ph"]: g["counts"] for g in view["condition_populations"]},
                             {ph: {name: unique_total(same, name) for name in MEMBERS_OF}
                              for ph, same in by_condition.items()})
            self.assertEqual(view["per_endpoint_paired"], {"activity": unique_total(arrangement, "paired")})
            self.assertEqual(sorted(json.dumps([g["conditions"], g["counts"], g["members"]], sort_keys=True)
                                    for g in view["endpoint_cohorts"]),
                             sorted(own_numbers(cohort) for cohort in arrangement))


if __name__ == "__main__":
    unittest.main()
