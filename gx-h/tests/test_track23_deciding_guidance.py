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
                    guide = settings["developerInstructions"]
                    for decision in ("亲自或委派助手", "可续用已有 Eval", "最终决策人", "补测或带分歧结题"):
                        self.assertIn(decision, guide)
