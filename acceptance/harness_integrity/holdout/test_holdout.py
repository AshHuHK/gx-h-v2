"""Exercise held-out evidence at the research CLI, native callbacks and reopened store."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

from acceptance.harness_final.macro import test_portable_stages as stages
from acceptance.harness_refactor.macro import test_macro_recipe as macro
from acceptance.v62a.interleavings_fixture import Scenario, draft
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.p0 import v6_native, v6_recipes


def station_branch():
    return dict(op="open_branch", branch="local:station", hypothesis="The stations show different durations.",
                alternative="Both station durations agree.", method_family="archived rainfall series",
                discriminating_observation="Compare measured durations on both independent series.",
                budget_limits={"job_submissions": 4, "cpu_seconds": 240}, stop_condition="Stop after both records.")


class RainfallScenario(Scenario):
    def call(self, actor, tool, args, key):
        result = super().call(actor, tool, args, key)
        if tool in ("gx_decide_revision", "gx_submit_module_report"):
            self.roots._observe(SimpleNamespace(message={"method": "turn/completed", "params": {
                "threadId": actor.thread, "turn": {"id": actor.turn, "status": "completed"}}}))
        return result


class RainfallHoldout(unittest.TestCase):
    method = "discharge-marginal@1"

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.release = stages.hydro_release(self.folder)
        self.enterContext(stages.deployment(self.release))

    def start(self, name, *, repeat_source=False):
        files = []
        for role, minutes, volume in (("development", 60, 11), ("holdout", 62, 87)):
            path = self.folder / (name + "-" + role + ".json")
            stages.record(path, minutes, volume)
            if repeat_source and role == "holdout":
                path.write_bytes((self.folder / "source-holdout.json").read_bytes())
            files.append({"role": role, "path": str(path)})
        budget = {"job_submissions": 8, "cpu_seconds": 480, "api_calls": 20, "tokens": 40000,
                  "worker_tasks": 20, "wall_hours": 1}
        config = self.folder / (name + ".json")
        config.write_text(json.dumps({"project": "rainfall", "capabilities": [self.method],
            "plugins": ["org.gx.hydro-marginal@1.0.0"], "research_modules": ["ad_hoc@1"],
            "input_files": files, "turn_token_budget": 1000, "run_budget": budget,
            "workspace_budget": {k: v * 5 for k, v in budget.items()}}))
        result = subprocess.run([sys.executable, "-B", str(self.release/"bin/gx-p0"), "research",
            "--state", str(self.folder/"state"), "--goal", "Can the rainfall duration be independently evaluated?",
            "--run-key", name, "--goal-config", str(config), "--research-effort", "deep",
            "--timeout", "0.00001"], cwd=self.folder, text=True, capture_output=True,
            env={**os.environ, "GX_CODEX_OFFLINE": "1"})
        self.assertEqual(result.returncode, 75, result.stderr + result.stdout)
        return json.loads(result.stdout)["run_id"]

    @contextmanager
    def study(self, rid):
        with RainfallScenario(self.folder, reopen=True) as s:
            macro.NativeMacro._bind(self, s, rid)
            yield s

    def compute_source(self, s):
        dev, held = s.materials
        def op(slot, material, parents=()):
            return dict(op="add_node", node="local:"+slot, branch="local:station", capability=self.method,
                        question="What duration is recorded?", depends_on=list(parents), inputs=[material], parameters={})
        first = draft(station_branch(), op("screen", dev),
                      watches=[{"event": "job_settled", "subject_ref": "local:screen"}])
        receipt = s.call(s.lead, "gx_decide_revision", {"decision": first}, "open-development")
        screen = receipt["aliases"]["local:screen"]
        settled = s.settle(screen)
        check = op("evaluate", held, (screen,))
        check["branch"] = receipt["aliases"]["local:station"]
        second = draft(check, evidence=[settled["result_ref"]],
                       watches=[{"event": "job_settled", "subject_ref": "local:evaluate"}])
        receipt = s.call(s.next_actor("run"), "gx_decide_revision", {"decision": second}, "open-evaluation")
        nodes = {"screen": screen, "evaluate": receipt["aliases"]["local:evaluate"]}
        s.settle(nodes["evaluate"])
        s.next_actor("run")
        return nodes

    def open_reviewer(self, s, ref, slot, *, extra_tools=()):
        request = dict(module_id="ad_hoc", module_version="1", operation_key=slot, round=1,
                       focus="Inspect this station record.", expected_delivery="Describe the applicable observation.",
                       input_refs=[ref], capabilities=[], tools=["gx_read_artifact", "gx_submit_module_report", *extra_tools],
                       sub_budget={"api_calls": 2, "tokens": 2000, "worker_tasks": 2})
        opened = s.call(s.lead, "gx_open_module", request, "open-"+slot)
        selection = dict(slot=slot, module_instance_id=opened["module_instance_id"], question=request["focus"],
                         expected_delivery=request["expected_delivery"])
        return opened, selection

    def review(self, s, ref, slot):
        opened, selection = self.open_reviewer(s, ref, slot)
        mid = opened["module_instance_id"]
        watch = dict(key=slot, question="Does this review support the rainfall interpretation?", mode="all",
                     ports=[{"slot": "review", "alternatives": [{"module_instance_id": mid, "output_name": "report"}]}])
        s.call(s.lead, "gx_watch_join", watch, "watch-"+slot)
        s.call(s.lead, "gx_decide_revision", {"decision": draft()}, "wait-"+slot)
        worker = s.bind(opened["task_id"])
        s.call(worker, "gx_read_artifact", {"ref": ref}, "read-"+slot)
        report = s.report(worker, ref, text="The station record documents a sampling interval.")["report_ref"]
        s.next_actor("run")
        return selection, report

    def recipe(self, s, nodes, module, *, extra=()):
        return {"recipe_id": "rainfall-study", "version": "1", "title": "Assess independent rainfall records",
                "nodes": [{"slot": slot, "node_id": node} for slot, node in nodes.items()],
                "inputs": [{"name": "development", "artifact_ref": s.materials[0]},
                           {"name": "holdout", "artifact_ref": s.materials[1]}, *extra],
                "units": "minutes", "id_alignment": "station period", "missing_values": "unresolved",
                "decision_points": [{"step": "evaluate", "output": "marginal.json", "question": "Was the duration supported?"}],
                "evaluation": {"step": "evaluate", "holdout_input": "holdout"},
                "macro": {"modules": [module], "join_key": module["slot"]}}

    def assert_rejected_save(self, shape):
        with self.study(self.start("source")) as s:
            nodes = self.compute_source(s)
            material = s.materials[1]
            extra = []
            if shape == "evaluation-output":
                material = s.rows("SELECT result_ref FROM v6_nodes WHERE node_id=?", nodes["evaluate"])[0]["result_ref"]
            if shape == "cited-report":
                _, material = self.review(s, material, "first")
                extra.append({"name": "archived-review", "artifact_ref": material})
            participant, _ = self.review(s, material, "interpret")
            with self.assertRaisesRegex(SchemaInvalid, "(?i)holdout|held.out"):
                s.call(s.lead, "gx_save_recipe", self.recipe(s, nodes, participant, extra=extra), "save")
            self.assertEqual(s.rows("SELECT reference FROM v6_saved_recipes"), [])

    def test_save_rejects_module_with_held_input(self):
        self.assert_rejected_save("direct")

    def test_save_rejects_module_with_evaluation_output(self):
        self.assert_rejected_save("evaluation-output")

    def test_save_rejects_external_report_citing_held_material(self):
        self.assert_rejected_save("cited-report")

    def clean_recipe(self):
        with self.study(self.start("source")) as s:
            nodes = self.compute_source(s)
            participant, _ = self.review(s, s.materials[0], "interpret")
            return s.call(s.lead, "gx_save_recipe", self.recipe(s, nodes, participant), "save-clean")

    @staticmethod
    def request(s, saved):
        return dict(recipe=saved["reference"], digest=saved["digest"], prefix="fresh", branch="local:station",
                    inputs=dict(zip(("development", "holdout"), s.materials)))

    def test_legacy_macro_is_validated_again_when_bound(self):
        saved = self.clean_recipe()
        with self.study(self.start("new")) as s:
            # Represent an already-saved, pre-fix immutable definition, with its matching digest.
            row = s.conn.execute("SELECT * FROM v6_saved_recipes WHERE reference=?", (saved["reference"],)).fetchone()
            doc = json.loads(row["definition_json"])
            doc["reference"] = "legacy-rainfall@1"
            doc["macro"]["modules"][0]["inputs"] = [{"input": "holdout"}]
            imported = v6_recipes.publish(s.conn, row["source_run"], doc, json.loads(row["sources_json"]))
            with self.assertRaisesRegex(SchemaInvalid, "(?i)holdout|held.out"):
                s.call(s.lead, "gx_instantiate_recipe", dict(self.request(s, imported), adopt=True), "bind-legacy")
            self.assertEqual(s.rows("SELECT job_id FROM jobs WHERE run_id=?", s.run_id), [])
            self.assertEqual(s.rows("SELECT module_instance_id FROM v62_modules WHERE run_id=?", s.run_id), [])

    def test_cold_read_history_and_source_byte_reuse(self):
        saved = self.clean_recipe()
        for condition, expected in (("clean", "confirmatory"), ("read", "exploratory"),
                                    ("module", "exploratory"), ("repeat", "exploratory")):
            with self.subTest(condition=condition):
                rid = self.start(condition, repeat_source=condition == "repeat")
                with self.study(rid) as s:
                    args = self.request(s, saved)
                    if condition == "module":
                        self.review(s, args["inputs"]["holdout"], "earlier-review")
                    if condition == "read":
                        s.call(s.lead, "gx_read_artifact", {"ref": args["inputs"]["holdout"]}, "inspect-held")
                    first = s.call(s.lead, "gx_instantiate_recipe", args, "preview")
                    self.assertEqual(first["evaluation"].get("classification"), expected, first["evaluation"])
                    reasons = first["evaluation"]["reasons"]
                    if condition == "clean":
                        self.assertEqual(reasons, [])
                    else:
                        self.assertIn("same_as_source_evaluation" if condition == "repeat" else "prior_target_exposure", reasons)
                    actor = s.lead
                with RainfallScenario(self.folder, reopen=True) as s:
                    stages.attach(s, rid)
                    s.roots.active_turns[actor.thread] = actor.turn
                    second = s.call(actor, "gx_instantiate_recipe", args, "cold-preview")
                    self.assertEqual(second["evaluation"], first["evaluation"])
                    screen = next(op for op in second["ops"] if op["recipe_decision"]["step"] == "screen")
                    decision = draft(station_branch(), screen,
                                     watches=[{"event": "job_settled", "subject_ref": screen["node"]}])
                    accepted = s.call(actor, "gx_decide_revision", {"decision": decision}, "adopt-development")
                    seen = s.settle(accepted["aliases"][screen["node"]])["result_ref"]
                    lead = s.next_actor("run")
                    replay = s.call(lead, "gx_instantiate_recipe", args, "remaining")
                    evaluate, = replay["ops"]
                    decision = draft(evaluate, evidence=[seen], watches=[
                        {"event": "job_settled", "subject_ref": evaluate["node"]}])
                    accepted = s.call(lead, "gx_decide_revision", {"decision": decision}, "adopt-evaluation")
                    s.settle(accepted["aliases"][evaluate["node"]])
                with self.study(rid) as s:
                    point = next(p for p in s.brief(s.lead)["recipe_decisions"] if p["step"] == "evaluate")
                    self.assertEqual(point.get("evaluation_classification"), expected, point)
                    self.assertEqual(point["evidence"]["recipe_evaluation"]["classification"], expected)
                    s.call(s.lead, "gx_read_artifact", {"ref": point["evidence"]["artifact_ref"]}, "read-final-evaluation")
                    after_result = s.call(s.lead, "gx_instantiate_recipe", args, "post-result-preview")
                    self.assertEqual(after_result["evaluation"], first["evaluation"])

    def test_read_after_graph_commit_changes_actual_admitted_grade(self):
        saved = self.clean_recipe()
        rid = self.start("late")
        with self.study(rid) as s:
            args = self.request(s, saved)
            preview = s.call(s.lead, "gx_instantiate_recipe", args, "before-opening-graph")
            self.assertEqual(preview["evaluation"].get("classification"), "confirmatory")
            opened, _ = self.open_reviewer(s, s.materials[1], "waiting-reader")
            worker = s.bind(opened["task_id"])
            decision = draft(station_branch(), *preview["ops"],
                             watches=[{"event": "job_settled", "subject_ref": "local:fresh-evaluate"}])
            accepted = s.call(s.lead, "gx_decide_revision", {"decision": decision}, "open-graph")
            evaluation = accepted["aliases"]["local:fresh-evaluate"]
            self.assertIsNone(s.rows("SELECT job_id FROM v6_nodes WHERE node_id=?", evaluation)[0]["job_id"])
            s.call(worker, "gx_read_artifact", {"ref": s.materials[1]}, "read-after-commit")
            s.settle(accepted["aliases"]["local:fresh-screen"])
            s.settle(evaluation)
        with self.study(rid) as s:
            grade = s.call(s.lead, "gx_instantiate_recipe", args, "after-actual-evaluation")["evaluation"]
            self.assertEqual(grade["classification"], "exploratory", grade)
            self.assertIn("prior_target_exposure", grade["reasons"])

    def test_rebind_checks_actual_target_report_sources(self):
        with self.study(self.start("source")) as s:
            nodes = self.compute_source(s)
            _, first = self.review(s, s.materials[0], "summarize")
            reviewer, _ = self.review(s, first, "interpret")
            save = self.recipe(s, nodes, reviewer, extra=[{"name": "archive", "artifact_ref": first}])
            saved = s.call(s.lead, "gx_save_recipe", save, "save-clean-external-report")
        with self.study(self.start("rebind")) as s:
            _, good = self.review(s, s.materials[0], "independent")
            args = self.request(s, saved)
            args["inputs"]["archive"] = good
            offer = s.call(s.lead, "gx_instantiate_recipe", args, "fresh-report")
            self.assertEqual(offer["module_calls"][0]["arguments"]["input_refs"], [good])
            _, exposed = self.review(s, s.materials[1], "exposed")
            args["inputs"]["archive"] = exposed
            with self.assertRaisesRegex(SchemaInvalid, "(?i)holdout|held.out"):
                s.call(s.lead, "gx_instantiate_recipe", dict(args, adopt=True), "exposed-report")
            self.assertEqual(s.rows("SELECT job_id FROM jobs WHERE run_id=?", s.run_id), [])

    def test_adopted_pending_review_refuses_held_material_at_open(self):
        with self.study(self.start("source")) as s:
            nodes = self.compute_source(s)
            screen = s.rows("SELECT result_ref FROM v6_nodes WHERE node_id=?", nodes["screen"])[0]["result_ref"]
            reviewer, _ = self.review(s, screen, "interpret")
            saved = s.call(s.lead, "gx_save_recipe", self.recipe(s, nodes, reviewer), "save-gated-review")

        with self.study(self.start("pending-review")) as s:
            args = self.request(s, saved)
            preview = s.call(s.lead, "gx_instantiate_recipe", dict(args, adopt=True), "adopt-before-screen")
            self.assertEqual(preview["module_calls"], [])
            self.assertEqual(preview["pending_module_inputs"], [
                {"module": "interpret", "await": {"step": "screen", "output": "marginal.json"}}])
            key = preview["instance_key"] + "-interpret"
            with self.assertRaisesRegex(SchemaInvalid, "(?i)holdout|held.out"):
                self.open_reviewer(s, s.materials[1], key)
            self.assertEqual(s.rows("SELECT module_instance_id FROM v62_modules WHERE run_id=?", s.run_id), [])
            self.assertEqual(s.rows("SELECT job_id FROM jobs WHERE run_id=?", s.run_id), [])

    def check_held_topic(self, access):
        saved = self.clean_recipe()
        topic = "station-window"
        interpretation = "Gauge B records 88 litres during its 62-minute sampling interval."
        rid = self.start(access)
        with self.study(rid) as s:
            args = self.request(s, saved)
            dev, held = s.materials
            source_digest = s.rows("SELECT sha256 FROM artifacts WHERE artifact_ref=?", held)[0]["sha256"]

            def grade(key):
                return s.call(s.lead, "gx_instantiate_recipe", args, key)["evaluation"]

            def reader(ref, slot):
                opened, _ = self.open_reviewer(s, ref, slot, extra_tools=("gx_task_context",))
                return s.bind(opened["task_id"])

            def hint(actor, action, key, **fields):
                return s.call(actor, "gx_send_research_hint",
                              dict(action=action, topic=topic, operation_key=key, **fields), key)

            self.assertEqual(grade("baseline")["classification"], "confirmatory")
            author = reader(held, "archive-reader")
            ordinary = reader(dev, "prediction")
            allowed = reader(held, "independent-reader")
            self.assertEqual(hint(ordinary, "subscribe", "before-publication")["entries"], [])
            if access == "context":
                self.assertEqual(hint(allowed, "subscribe", "initial")["entries"], [])
            bare_ref = hint(author, "publish", "locator", source_refs=[held])
            locator, = hint(allowed, "history", "see-locator", parent_hint_ids=[bare_ref["hint_id"]])["entries"]
            self.assertEqual(locator["original_source_refs"], [held])
            self.assertIsNone(locator["interpretation"])
            self.assertIsNone(locator["question"])
            citation = {"parent_hint_ids": [bare_ref["hint_id"]]} if access == "history" else {"source_refs": [held]}
            published = hint(author, "publish", "post", interpretation=interpretation, **citation)
            hidden = s.call(ordinary, "gx_task_context", {}, "ordinary-context")
            self.assertEqual(hidden["research_topics"][0]["entries"], [])
            self.assertNotIn(topic, hidden["available_research_topics"])
            for secret in (interpretation, held, source_digest, published["hint_id"]):
                self.assertNotIn(secret, json.dumps(hidden))
            with self.assertRaises(ScopeDenied):
                hint(ordinary, "history", "inaccessible-history", parent_hint_ids=[published["hint_id"]])
            self.assertEqual(grade("before-delivery")["classification"], "confirmatory")
            if access == "lead-preview":
                entries = s.call(s.lead, "gx_task_context", {"research_topic": topic},
                                 "lead-topic-preview")["research_topic_findings"]
            elif access == "lead-brief":
                self.review(s, dev, "clock-review")
                root, = s.rows("SELECT * FROM p0_roots WHERE thread_id=?", s.lead.thread)
                delivered, _ = v6_native.acknowledged_brief(s.conn, root, s.lead.turn)
                entries = delivered["research_topic_findings"]
            elif access == "context":
                entries = s.call(allowed, "gx_task_context", {}, "read-page")["research_topics"][0]["entries"]
            elif access == "history":
                entries = hint(allowed, "history", "read-history", parent_hint_ids=[published["hint_id"]])["entries"]
            else:
                entries = hint(allowed, "subscribe", "read-subscription")["entries"]
            observed, = [entry for entry in entries if entry["hint_id"] == published["hint_id"]]
            self.assertEqual(observed["interpretation"], interpretation)
            self.assertEqual(observed["original_source_refs"], [held])
            self.assertEqual(observed["originals"][0]["sha256"], source_digest)
            after = grade("after-topic-delivery")
            self.assertEqual(after["classification"], "exploratory", after)
            self.assertIn("prior_target_exposure", after["reasons"])
            lead = s.lead
        with RainfallScenario(self.folder, reopen=True) as s:
            stages.attach(s, rid)
            s.roots.active_turns[lead.thread] = lead.turn
            cold = s.call(lead, "gx_instantiate_recipe", args, "cold-after-delivery")
            self.assertEqual(cold["evaluation"], after)
            accepted = s.call(lead, "gx_decide_revision", {"decision": draft(
                station_branch(), *cold["ops"], watches=[
                    {"event": "job_settled", "subject_ref": "local:fresh-evaluate"}])}, "adopt")
            s.settle(accepted["aliases"]["local:fresh-screen"])
            job = s.settle(accepted["aliases"]["local:fresh-evaluate"])["job_id"]
        with self.study(rid) as s:
            final = s.call(s.lead, "gx_instantiate_recipe", args, "after-evaluation")
            self.assertEqual(final["evaluation"], after)
            record, = s.rows("SELECT admission_json FROM p0_execution_manifests WHERE job_id=?", job)
            self.assertEqual(json.loads(record["admission_json"])["recipe_evaluation"], after)

    def test_held_topic_acknowledged_lead_brief(self):
        self.check_held_topic("lead-brief")

    def test_held_topic_lead_preview(self):
        self.check_held_topic("lead-preview")

    def test_held_topic_subscribe(self):
        self.check_held_topic("subscribe")

    def test_held_topic_context(self):
        self.check_held_topic("context")

    def test_held_topic_history(self):
        self.check_held_topic("history")
