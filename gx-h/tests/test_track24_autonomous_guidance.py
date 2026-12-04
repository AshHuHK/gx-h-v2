import unittest

from gx_core.p0 import v62_native
from .test_wave2_brain_autonomy import _open_wave25_study


class AutonomousGuidance(unittest.TestCase):
    def test_fresh_and_resumed_deciding_seats_can_verify_a_green_summary(self):
        study = _open_wave25_study(self)
        stage = study.call(study.lead, "gx_open_module", {
            "question": "Review the source.", "expected_output": "A sourced evaluation",
            "input_refs": study.materials[:1], "deliverable_stage": "evaluation",
        }, "evaluation")
        for actor in (study.lead, study.bind(stage["task_id"])):
            for new in (True, False):
                guide = study.roots._settings(study.roots._binding(actor.thread), new=new)["developerInstructions"]
                self.assertEqual(guide.count("若判断依赖尚未核过的汇总"), 1)
                self.assertIn("复用已有的同版本核查", guide)

    def test_isolated_stage_receives_no_short_consultation_instruction(self):
        brief = {"module": {"communication": "isolated", "depth": 1}, "allowed_tools": [v62_native.OPEN]}
        text = v62_native.module_instructions(brief, native_v2_available=False, pool_id="kimi")
        self.assertNotIn("consultation_kind='consultation'", text)
