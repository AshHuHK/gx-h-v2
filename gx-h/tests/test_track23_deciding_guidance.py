import unittest

from .test_wave2_brain_autonomy import _open_wave25_study


class DecidingGuidanceTests(unittest.TestCase):
    def test_new_and_resumed_lead_and_eval_receive_discretionary_guidance(self):
        study = _open_wave25_study(self)
        receipt = study.call(study.lead, "gx_open_module", dict(question="Review the source.",
            expected_output="Cited evaluation", input_refs=study.materials[:1], deliverable_stage="evaluation"),
            "commission-evaluation")
        evaluator = study.bind(receipt["task_id"])
        for actor in (study.lead, evaluator):
            for new in (True, False):
                with self.subTest(seat=actor.scope, new=new):
                    settings = study.roots._settings(study.roots._binding(actor.thread), new=new)
                    self.assertIn("发现可能改变结论的证据时，当前负责人可直接复核、重算和修订，也可委派已有 Eval 子 Lead 或临时助手；"
                                  "将受影响的判断和来源送达最终决策人，由其自主决定改判、补测或带分歧结题。",
                                  settings["developerInstructions"])
