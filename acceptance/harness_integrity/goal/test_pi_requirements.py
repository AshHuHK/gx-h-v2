"""Public PI edits, immutable source wording and quantitative requirements."""
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

from acceptance.harness_integrity.goal.test_goal_carry import amend, REVISED, CLARIFIED
from acceptance.harness_refactor.closing.test_closeout import Study, insufficient
from acceptance.v622.test_close import actual_packet


def edit(key, kind, value, version=0):
    return {"item_id": key, "item_type": kind, "expected_version": version, "value": value}


class PIRequirements(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_pi_can_withdraw_one_designation_and_a_named_quantitative_request(self):
        files = []
        for name in ("north", "south"):
            file = self.work / (name + ".csv")
            file.write_text(f"site,reading\n{name},5.7\n")
            files.append({"path": str(file), "role": name})
        text = "For each site report the 95% interval in dB."
        cfg = {"input_files": files, "closing_terms": {"core_materials": [{"role": f["role"]} for f in files]},
               "intent_items": [edit("site_interval", "quantitative_commitment", text)]}
        with Study(self.work, spec_updates=cfg) as s:
            v1 = s.brief(s.lead)
            north, south = v1["core_materials"]
            amend(s, 2, REVISED)
            actor = s.next_actor("run")
            packet = actual_packet(s, actor)["packet"]
            self.assertEqual(packet["quantitative_commitments"], [{"item_id": "site_interval", "version": 1, "text": text}])
            amend(s, 3, CLARIFIED, [edit("withdraw_north", "goal_withdrawal", {"material_id": north["material_id"]}),
                                     edit("site_interval", "quantitative_commitment", None, version=1)])
        with Study(self.work, reopen=True) as s:
            actor = s.next_actor("run")
            current = actual_packet(s, actor)["packet"]
            self.assertFalse(current.get("quantitative_commitments"))
            self.assertEqual([m["ref"] for m in current["core_materials"]], [south["ref"]])
            reply = s.call(actor, "gx_decide_revision", insufficient(), "after-withdrawal")
            self.assertEqual([m["ref"] for m in reply["materials"]], [south["ref"]])
            self.assertFalse(reply.get("quantitative_commitments"))
            self.assertEqual(len(v1["core_materials"]), 2)

    def test_requirements_alone_receive_one_native_callback_then_close(self):
        text = "Give counts for all 8 rainfall gauges."
        with Study(self.work, spec_updates={"intent_items": [edit("gauge_count", "quantitative_commitment", text)]}) as s:
            amend(s, 2, REVISED)
            actor = s.next_actor("run")
            def callback():
                return s.roots._callback(SimpleNamespace(message={"method":"item/tool/call","params":{
                    "threadId":actor.thread,"turnId":actor.turn,"callId":"quantity-only","tool":"gx_decide_revision",
                    "arguments":insufficient(),"namespace":"gx"}}))
            wire = callback()
            self.assertTrue(wire["success"])
            result = json.loads(wire["contentItems"][0]["text"])
            self.assertEqual(result["outcome"], "pi_commitments_available")
            self.assertEqual(result["material_count"], 0)
            self.assertEqual(result["quantitative_commitments"][0]["text"], text)
            self.assertEqual(callback(), wire)
            self.assertIn("decision_ref", s.call(actor, "gx_decide_revision", insufficient(), "accept-limit"))
            self.assertEqual(len(s.rows("SELECT 1 FROM events WHERE kind='research.close.material_prompt'")), 1)

    def test_compact_packet_exposes_the_complete_prior_instruction(self):
        wording = ("Report the distribution at each named station. " * 66) + "Include exactly 17 hourly bins."
        with Study(self.work, spec_updates={"module_policy": {"brief_bytes": 4096}}) as s:
            amend(s, 2, wording)
            s.next_actor("run")
            amend(s, 3, CLARIFIED)
            actor = s.next_actor("run")
            packet = actual_packet(s, actor)["packet"]
            self.assertEqual(packet["prior_pi_objectives_count"], 2)
            self.assertFalse(any(prior["goal_version"] == 2 for prior in packet["prior_pi_objectives"]))
            full = s.call(actor, "gx_read_artifact", {"ref": packet["full_brief_ref"]}, "read-previous-instructions")
            self.assertEqual(full["prior_pi_objectives"][-1], {"goal_version": 2, "text": wording})

    def test_exact_pi_wording_survives_two_clarifications_and_selective_withdrawal(self):
        retained = "Report all 9 paired measurements in dB."
        removed = "Include a 90% interval."
        with Study(self.work) as s:
            amend(s, 2, retained + " " + removed)
            s.next_actor("run")
            amend(s, 3, REVISED)
            actor = s.next_actor("run")
            packet = actual_packet(s, actor)["packet"]
            self.assertEqual(packet["prior_pi_objectives"][-1], {"goal_version": 2, "text": retained + " " + removed})
            # The exact named clause may be withdrawn with any subsequent PI amendment.
            amend(s, 4, CLARIFIED, [edit("remove_interval", "goal_withdrawal", {"goal_version": 2, "quote": removed})])
        with Study(self.work, reopen=True) as s:
            actor = s.next_actor("run")
            prior = actual_packet(s, actor)["packet"]["prior_pi_objectives"]
            source = next(h["text"] for h in prior if h["goal_version"] == 2)
            self.assertIn(retained, source)
            self.assertNotIn(removed, source)
            self.assertEqual(json.loads(s.rows("SELECT value_json FROM p0_intent_versions WHERE item_id='objective' "
                                               "AND version=2")[0]["value_json"]), retained + " " + removed)


if __name__ == "__main__":
    unittest.main()
