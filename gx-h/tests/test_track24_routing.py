import unittest
from gx_core.p0 import pools


class CommissionRouting(unittest.TestCase):
    def test_neutral_method_names_classify_identically_without_substring_guessing(self):
        """Method-name substrings like 'refold' MUST NOT alter seat classification."""
        plain = pools.classify_seat_category(
            scope="module:test", module_id="ad_hoc", capabilities=["table-index@1"],
            capability_cards=[{"capability_version": "table-index@1", "resources": {"cpu": 1}}],
        )
        with_refold = pools.classify_seat_category(
            scope="module:test", module_id="ad_hoc", capabilities=["table-refold-index@1"],
            capability_cards=[{"capability_version": "table-refold-index@1", "resources": {"cpu": 1}}],
        )
        self.assertEqual(plain, "science_analysis")
        self.assertEqual(with_refold, plain)
        # Explicit GPU resource declaration routes cleanly to compute_design regardless of method name.
        with_gpu = pools.classify_seat_category(
            scope="module:test", module_id="ad_hoc", capabilities=["table-index@1"],
            capability_cards=[{"capability_version": "table-index@1", "resources": {"gpu": 1}}],
        )
        self.assertEqual(with_gpu, "compute_design")

    def test_explicit_seat_and_stage_override_the_allowed_methods(self):
        kw = dict(scope="module:test", module_id="ad_hoc", capabilities=["mpnn-sequence-design@1"],
                  capability_cards=[{"capability_version": "mpnn-sequence-design@1", "resources": {"gpu": 1}}])
        self.assertEqual(pools.classify_seat_category(**kw, requested_seat_category="science_analysis"), "science_analysis")
        self.assertEqual(pools.classify_seat_category(**kw, deliverable_stage="review"), "science_analysis")
        self.assertEqual(
            pools.classify_seat_category(
                scope="module:test", module_id="ad_hoc", capabilities_inherited=True,
                capabilities=["mpnn-sequence-design@1"], focus="综述 mpnn-sequence-design@1 论文里的热力学计算",
            ),
            "science_analysis",
        )
