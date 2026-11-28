"""Nonbiological CLI Goal amendments and native closes across cold restarts."""
from pathlib import Path
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from acceptance.harness_refactor.closing.test_closeout import Study, insufficient
from acceptance.v621 import test_goal_versions
from acceptance.v622.test_close import actual_packet, paired_close
from acceptance.v62a.interleavings_fixture import PRODUCT, draft
from gx_core.errors import SchemaInvalid


ORIGINAL = "Which neighborhood comparisons are supported?"
REVISED = "Present the neighborhood comparisons in a table with one row per site."
CLARIFIED = "Use the site's short name in each table row."


def amend(study, number, text, extra_edits=()):
    """Submit an operator edit and acknowledge the actual returned preview."""
    cli = test_goal_versions.GoalVersions().cli

    def send(stage, action):
        key = f"{stage}-v{number}"
        path = study.directory / (key + ".json")
        path.write_text(json.dumps(action))
        return cli(study, "message", "--message-id", key, "--action", str(path))["result"]

    edit = {"item_id": "objective", "item_type": "objective", "expected_version": number - 1,
            "value": text}
    preview = send("propose", {"kind": "change", "items": [edit, *extra_edits]})
    if preview["status"] == "committed":
        return
    confirmation = {"kind": "confirm", "change_id": preview["change_id"],
                    "preview_sha256": preview["preview_sha256"]}
    if needed := preview.get("required_confirmation"):
        confirmation["acknowledge_consequences"] = needed["acknowledge_consequences"]
    result = send("confirm", confirmation)
    if result["status"] != "committed":
        raise AssertionError(result)


class GoalCarry(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_v3_cold_amendment_replays_one_reminder_with_concurrent_closes(self):
        with Study(self.work, spec_updates={
                "closing_terms": {"core_materials": [{"role": "local_pair"}]}}) as s:
            ref, = s.materials
            original_question = s.brief(s.lead)["core_materials"][0]["question_id"]
            amend(s, 2, REVISED)
            s.next_actor("run")
            amend(s, 3, CLARIFIED)
        with Study(self.work, reopen=True) as s:
            lead = s.next_actor("run")
            packet = actual_packet(s, lead)["packet"]
            reply, retry = paired_close(s, lead, insufficient()["decision"])
            self.assertEqual(reply, retry)
            self.assertEqual(reply.get("outcome"), "core_evidence_available", {
                "run_id": s.run_id, "goal_version": packet["goal_version"], "close_reply": reply,
                "current_materials": packet.get("core_materials", []),
                "reminder_events": s.rows("SELECT event_id FROM events WHERE kind='research.close.material_prompt'")})
            self.assertEqual(reply["goal_version"], 3)
            self.assertNotEqual(reply["question_id"], original_question)
            self.assertEqual([(m["ref"], m["state"]) for m in reply["materials"]], [(ref, "acquired_unread")])
            core, = [m for m in packet["core_materials"] if m["ref"] == ref]
            self.assertEqual(core["question_id"], reply["question_id"])
            self.assertEqual(s.rows("SELECT status FROM v6_goals"), [{"status": "OPEN"}])
            amend(s, 4, "Include a table caption.")
        with Study(self.work, reopen=True) as s:
            lead = s.next_actor("run")
            accepted = s.call(lead, "gx_decide_revision", insufficient(), "close-v4")
            self.assertIn("decision_ref", accepted)
            s.advance()
            self.assertEqual(s.rows("SELECT status FROM v6_goals"), [{"status": "CLOSED"}])
            self.assertEqual(len(s.rows("SELECT event_id FROM events WHERE kind='research.close.material_prompt'")), 1)
            self.assertEqual(s.rows("SELECT job_id FROM jobs"), [])

    def test_original_pi_question_text_cannot_be_claimed_by_new_route(self):
        with Study(self.work, spec_updates={"closing_terms": {
                "core_materials": [{"role": "local_pair", "question": ORIGINAL}]}}) as s:
            amend(s, 2, REVISED)
            lead = s.next_actor("run")
            routes = s.call(lead, "gx_decide_revision", {"decision": draft(
                {"op": "open_intent", "intent": "local:other", "question": ORIGINAL})}, "route")
            other = routes["aliases"]["local:other"]
            lead = s.next_actor("run")
            reply = s.call(lead, "gx_decide_revision", insufficient(), "root-close")
            self.assertEqual(reply.get("outcome"), "core_evidence_available", reply)
            self.assertNotEqual(other, reply["question_id"])
            self.assertEqual([item["ref"] for item in reply["materials"]], s.materials)

    def test_existing_pi_subquestion_keeps_identity_when_a_route_reuses_its_name(self):
        label = "Which instrument drifted?"
        with Study(self.work, spec_updates={"closing_terms": {"core_materials": [
                {"role": "local_pair", "question": label}]}}) as s:
            declared = s.brief(s.lead)["core_materials"][0]["question_id"]
            routes = s.call(s.lead, "gx_decide_revision", {"decision": draft(
                {"op": "open_intent", "intent": "local:later", "question": label})}, "new-route")
            later = routes["aliases"]["local:later"]
            self.assertNotEqual(later, declared)
            lead = s.next_actor("run")
            self.assertEqual(s.brief(lead)["core_materials"][0]["question_id"], declared)
            amend(s, 2, REVISED)
            lead = s.next_actor("run")
            reply = s.call(lead, "gx_decide_revision", insufficient(declared), "inherited")
            self.assertEqual(reply["question_id"], declared)
            self.assertEqual([record["ref"] for record in reply["materials"]], s.materials)

    def test_competing_route_names_preserve_each_nominations_question(self):
        label = "Which calibration covered this instrument?"
        inputs = []
        for name in ("north", "south"):
            path = self.work / (name + ".csv")
            path.write_text("instrument,reference\n" + name + ",standard\n")
            inputs.append({"path": str(path), "role": name})
        with Study(self.work, spec_updates={"input_files": inputs}) as s:
            def open_routes(lead, *names):
                reply = s.call(lead, "gx_decide_revision", {"decision": draft(*[
                    {"op": "open_intent", "intent": "local:" + name, "question": label}
                    for name in names])}, "open-" + "-".join(names))
                return [reply["aliases"]["local:" + name] for name in names]

            north, south = open_routes(s.lead, "north", "south")
            actor = s.next_actor("run")
            for qid, ref in zip((north, south), s.materials):
                s.call(actor, "gx_link_core_material", {
                    "question": qid, "ref": ref, "reason": "Calibration of this instrument."}, "link-" + qid)
            amend(s, 2, REVISED)
            actor = s.next_actor("run")
            newest, = open_routes(actor, "new")
            actor = s.next_actor("run")
            with self.assertRaises(SchemaInvalid) as caught:
                s.call(actor, "gx_decide_revision", insufficient(label), "ambiguous-close")
            self.assertEqual({o["question_id"] for o in caught.exception.details["options"]}, {north, south, newest})
            reply = s.call(actor, "gx_decide_revision", insufficient(north), "north-only")
            self.assertEqual(reply["question_id"], north)
            self.assertEqual([record["ref"] for record in reply["materials"]], [s.materials[0]])

    @unittest.skipUnless(os.getenv("GX_PREVIOUS_HARNESS_PRODUCT"), "supply a gx.harness/2 release")
    def test_closed_v2_policy_history_is_identical_after_current_status(self):
        self.check_closed_history(Path(os.environ["GX_PREVIOUS_HARNESS_PRODUCT"]).resolve(), "gx.harness/2")

    @unittest.skipUnless(os.getenv("GX_PREVIOUS_HARNESS_V3_PRODUCT"), "supply the original gx.harness/3 release")
    def test_closed_v3_policy_history_is_identical_after_current_status(self):
        self.check_closed_history(Path(os.environ["GX_PREVIOUS_HARNESS_V3_PRODUCT"]).resolve(), "gx.harness/3")

    def check_closed_history(self, previous, policy):
        install = self.work / "installation"
        run = self.work / "study"
        fixture_files = ("acceptance/harness_refactor/closing/test_closeout.py", "acceptance/v622/test_close.py",
                         "acceptance/v62a/interleavings_fixture.py", "acceptance/v621/test_evidence_gate.py",
                         "acceptance/v621/test_goal_versions.py")

        def install_release(source):
            # The public continuation boundary requires a stable installation path.
            for dirname in ("bin", "gx-h"):
                target = install / dirname
                if target.exists():
                    shutil.rmtree(target)
                shutil.copytree(source / dirname, target, ignore=shutil.ignore_patterns("var", "__pycache__"))
        install_release(previous)
        for name in fixture_files:
            target = install/name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(previous/name, target)
        env = {**os.environ, "GX_CODEX_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1",
               "PYTHONPATH": os.pathsep.join(map(str, (install, install/"gx-h", install/"gx-h/tests",
                                                        install/"acceptance/v62a")))}
        # Let the prior release itself admit, amend and close this synthetic Run.
        code = """
from pathlib import Path
import sys
from acceptance.harness_refactor.closing.test_closeout import Study, insufficient
from acceptance.v621.test_goal_versions import GoalVersions
with Study(Path(sys.argv[1]), spec_updates={
        "closing_terms":{"core_materials":[{"role":"local_pair"}]}}) as study:
    assert study.brief(study.lead)["harness_policy"] == sys.argv[2]
    assert "pi_quantity_scope" not in study.brief(study.lead)
    GoalVersions().change_goal(study)
    actor = study.next_actor("run")
    assert "decision_ref" in study.call(actor, "gx_decide_revision", insufficient(), "legacy-close")
    study.advance()
    assert study.rows("SELECT status FROM v6_goals") == [{"status":"CLOSED"}]
"""
        previous_run = subprocess.run([sys.executable, "-B", "-c", code, str(run), policy],
                                      cwd=install, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(previous_run.returncode, 0, previous_run.stderr)

        def snapshot():
            db = sqlite3.connect(f"file:{run / 'state/gx.db'}?mode=ro", uri=True)
            try:
                return {table: db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                        for table in ("v6_goals", "v6_decisions", "research_contexts", "events")}
            finally:
                db.close()

        history = snapshot()
        install_release(PRODUCT)
        rid = history["v6_goals"][0][0]
        current = subprocess.run([sys.executable, "-B", str(install / "bin/gx-p0"), "status",
                                  "--state", str(run / "state"), "--run-id", rid],
                                 cwd=install, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(current.returncode, 0, current.stderr)
        self.assertEqual(json.loads(current.stdout)["goal_version"], 2)
        self.assertEqual(snapshot(), history)

    def test_read_prior_to_edit_does_not_trigger_reminder(self):
        with Study(self.work, spec_updates={"closing_terms": {
                "core_materials": [{"role": "local_pair"}]}}) as s:
            s.call(s.lead, "gx_read_artifact", {"ref": s.materials[0]}, "inspect-original")
            amend(s, 2, REVISED)
            lead = s.next_actor("run")
            response = s.call(lead, "gx_decide_revision", insufficient(), "close")
            self.assertIn("decision_ref", response)
            self.assertFalse(s.rows("SELECT event_id FROM events WHERE kind='research.close.material_prompt'"))


if __name__ == "__main__":
    unittest.main()
