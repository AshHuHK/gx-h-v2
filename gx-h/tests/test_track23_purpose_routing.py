import unittest
from pathlib import Path

from gx_core.p0 import pools, v62_native
from .test_track22_batch2 import _set_run_mode_a
from .test_wave2_brain_autonomy import _open_wave25_study


class PurposeRoutingTests(unittest.TestCase):
    def test_mode_a_routes_the_commission_and_honors_seat_correction(self):
        study = _open_wave25_study(self)
        _set_run_mode_a(study.conn, study.run_id, Path(study.roots.cwd))
        cases = [
            ("综述结构预测论文", "综述报告", {}, pools.OAUTH_POOL),
            ("对矩阵做自举计算", "区间估计", {"deliverable_stage": "compute"}, pools.KIMI_POOL),
            ("综述结构预测论文", "综述报告", {"seat_category": "compute_design"}, pools.KIMI_POOL),
            ("对矩阵做自举计算", "区间估计", {"deliverable_stage": "review"}, pools.OAUTH_POOL),
        ]
        for i, (question, output, routing, expected) in enumerate(cases):
            with self.subTest(question=question, routing=routing):
                receipt = study.call(study.lead, v62_native.OPEN, {
                    "question": question, "expected_output": output, "input_refs": [study.materials[0]],
                    **routing,
                }, f"commission-{i}")
                self.assertEqual(receipt["seat_spec"]["pool_id"], expected)
