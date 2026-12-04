import unittest
from gx_core.p0 import pools


class CommissionRouting(unittest.TestCase):
    def test_requested_action_in_its_own_domain(self):
        for question, expected in (
                ("综述论文里的热力学计算", "science_analysis"),
                ("请概述报道中的结构预测方法", "science_analysis"),
                ("对矩阵做自举并输出 CSV", "compute_design"),
                ("请用自助法重采样矩阵并导出区间", "compute_design"),
                ("对 10 个变体进行结构预测", "compute_design"),
                ("为这组样品预测结构", "compute_design"),
                ("Summarize a structure prediction paper", "science_analysis"),
                ("Bootstrap the matrix and export intervals", "compute_design")):
            with self.subTest(question=question):
                self.assertEqual(pools.classify_seat_category(
                    scope="module:test", module_id="ad_hoc", capabilities_inherited=True,
                    capabilities=["fixture-grid@1"], focus=question), expected)

    def test_explicit_seat_and_stage_override_the_allowed_methods(self):
        kw = dict(scope="module:test", module_id="ad_hoc", capabilities=["mpnn-sequence-design@1"],
                  focus="对 10 个变体进行结构预测")
        self.assertEqual(pools.classify_seat_category(**kw, requested_seat_category="science_analysis"), "science_analysis")
        self.assertEqual(pools.classify_seat_category(**kw, deliverable_stage="review"), "science_analysis")
        kw["focus"] = "综述 mpnn-sequence-design@1 论文里的热力学计算"
        self.assertEqual(pools.classify_seat_category(**kw), "science_analysis")
