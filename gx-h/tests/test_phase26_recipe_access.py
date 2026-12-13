"""Exercise the catalogue against scripted native callbacks and immutable gauge recipes."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest

from acceptance.harness_refactor.macro import test_macro_recipe
from acceptance.v62a.interleavings_fixture import Scenario, draft
from gx_core.errors import SchemaInvalid, ScopeDenied, VersionImmutable
from gx_core.native_release import native_state
from gx_core.p0 import capability_views, harness_policy, v6_decisions, v6_goal, v6_recipes, v62_catalog
from gx_core.persistence import store
from tests import test_v62_outputs as series
from tests.test_v6_decisions import bind_native_fixture, branch


class RecipeAccess(unittest.TestCase):
    def check_views(self, query, ref, status, granted):
        page = query({"kind": "recipe", "limit": 40}, "list")
        item, = [r for r in page["items"] if r["reference"] == ref]
        detail = query({"kind": "recipe", "reference": ref}, "detail")
        for view in (item, detail, detail["spec"]):
            self.assertEqual(view["status"], status)
            self.assertIs(view["execution_granted"], granted)
            self.assertIs(view["executable_workflow"], granted)
            if granted:
                self.assertEqual(view["runnable_entry"], v6_recipes.INSTANTIATE)
            else:
                self.assertNotIn("runnable_entry", view)
            if status == "shareable_suggest_lead":
                self.assertEqual(view["entry"], "suggest_to_lead_for_gx_instantiate_recipe")
            else:
                self.assertNotIn("entry", view)

    def test_fresh_lead_rebinds_pinned_series_recipe(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = work / "state"
        state.mkdir()
        with native_state(state), closing(store.open_store(state / "gx.db")) as db:
            source, raw = series.start_series_goal(self, db, work)
            native = bind_native_fixture(db, source, work)
            node = dict(op="add_node", branch="local:sample", node="local:count", capability=series.METHOD,
                        inputs=[raw], parameters={}, depends_on=[], question="Mean and next reading?")
            adopted = v6_decisions.adopt(db, **native, decision=draft(
                {**branch(), "budget_limits": {"job_submissions": 1, "cpu_seconds": 60}}, node))
            nid = adopted["aliases"]["local:count"]
        with Scenario(work, reopen=True) as s:
            s.settle(nid)
            card = v6_recipes.save(s.conn, source, dict(
                recipe_id="gauge", version="1", title="Gauge summary", units="counts",
                nodes=[dict(slot="count", node_id=nid)], inputs=[dict(name="log", artifact_ref=raw)],
                id_alignment="station", missing_values="skip"))
            new = work / "second.json"
            new.write_text('{"schema":"instrument/1","readings":[9,5,7]}')
            spec = dict(mode="goal", project="output-types", research_effort="quick",
                        objective="Summarize the observed series and estimate the next reading",
                        capabilities=[series.METHOD], plugins=["org.example.instrument-series@1.0.0"],
                        input_files=[dict(role="readings", path=str(new))],
                        discovery_policy=capability_views.DISCOVERY_POLICY, harness_policy=harness_policy.VERSION)
            rid = v6_goal.start(s.conn, spec, run_key="second", current=None)["run_id"]
            test_macro_recipe.NativeMacro()._bind(s, rid)
            self.check_views(lambda args, key: s.call(s.lead, "gx_query_catalog", args, key),
                             card["reference"], "available", True)
            args = dict(recipe=card["reference"], digest=card["digest"], branch="local:check",
                        prefix="read", inputs={"log": s.materials[0]})
            preview = s.call(s.lead, v6_recipes.INSTANTIATE, args, "preview")
            self.assertEqual(preview["ops"][0]["inputs"], [s.materials[0]])
            self.assertNotEqual(raw, s.materials[0])

    def save_macro(self, s):
        ref = s.materials[0]
        opened = s.call(s.lead, "gx_open_module", dict(
            module_id="ad_hoc", module_version="1", round=1, focus="Inspect the clock.",
            expected_delivery="Identify timing issues.", input_refs=[ref], operation_key="source",
            capabilities=["artifact-analysis@1"], method_choices=[],
            tools=["gx_decide_revision", "gx_read_artifact", "gx_submit_module_report"],
            sub_budget=dict(api_calls=2, tokens=2000, worker_tasks=2)), "open")
        mid = opened["module_instance_id"]
        s.call(s.lead, "gx_watch_join", dict(
            key="read", question="Is the clock reliable?", mode="all",
            ports=[dict(slot="clock", alternatives=[dict(module_instance_id=mid, output_name="report")])]), "join")
        s.call(s.lead, "gx_decide_revision", {"decision": draft()}, "wait")
        reader = s.bind(opened["task_id"])
        s.call(reader, "gx_read_artifact", {"ref": ref}, "read")
        s.report(reader, ref, text="The log records a clock offset.")
        lead = s.next_actor("run")
        card = s.call(lead, v6_recipes.SAVE, dict(
            recipe_id="station", version="1", title="Read a gauge log", nodes=[],
            inputs=[dict(name="log", artifact_ref=ref)], id_alignment="station and date",
            units="minutes", missing_values="unresolved",
            macro=dict(join_key="read", modules=[dict(slot="reading", module_instance_id=mid,
                       question="Check the timestamp.", expected_delivery="List timing issues.")])), "save")
        return lead, card

    def test_real_archive_and_frozen_tool_sets(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        fixture = test_macro_recipe.NativeMacro()
        tool = v6_recipes.INSTANTIATE

        def catalog(actor, tag):
            return lambda args, key: s.call(actor, "gx_query_catalog", args, tag + "-" + key)

        rid = fixture._start(work, "source", "Clock offset 42 minutes.")
        with Scenario(work, reopen=True) as s:
            fixture._bind(s, rid)
            lead, card = self.save_macro(s)
            ref = card["reference"]
            self.assertNotIn(tool, json.loads(s.roots._binding(lead.thread)["tool_names_json"]))
            self.check_views(catalog(lead, "frozen"), ref, "available", False)
            with self.assertRaises(SchemaInvalid):
                catalog(lead, "inject")({"kind": "recipe", "can_instantiate_recipe": True}, "forged")
            args = dict(recipe=ref, digest=card["digest"], branch="local:check", prefix="gauge",
                        inputs={"log": s.materials[0]})
            with self.assertRaises(ScopeDenied):
                s.call(lead, tool, args, "denied")

        for target, compatible in (("target", True), ("restricted", False)):
            rid = fixture._start(work, target, "Clock now synchronized.", allow_analysis=compatible)
            with self.subTest(target=target), Scenario(work, reopen=True) as s:
                fixture._bind(s, rid)
                lead = s.lead
                self.assertIn(tool, json.loads(s.roots._binding(lead.thread)["tool_names_json"]))
                query = catalog(lead, "target")
                self.check_views(query, ref, "available" if compatible else "requires_method", compatible)
                fresh = dict(args, inputs={"log": s.materials[0]})
                if not compatible:
                    with self.assertRaises((ScopeDenied, VersionImmutable)):
                        s.call(lead, tool, fresh, "incompatible")
                    continue
                preview = s.call(lead, tool, fresh, "preview")
                self.assertEqual(preview["module_calls"][0]["arguments"]["input_refs"], [s.materials[0]])
                self.assertNotEqual(fresh["inputs"], args["inputs"])
                references = query({"kind": "recipe", "limit": 40}, "references")["items"]
                readonly = next(r for r in references if r["status"] == "reference_only")
                self.check_views(catalog(lead, "readonly"), readonly["reference"], "reference_only", False)
                brief = dict(s.brief(lead), allowed_tools=[tool], can_instantiate_recipe=True)
                self.check_views(lambda args, _: v62_catalog.query(s.conn, rid, brief, args),
                                 ref, "available", False)
                self.check_native_child(s, ref)
                delegated = s.call(lead, "gx_open_module", dict(
                    question="Find a procedure.", expected_output="Suggest a recipe.",
                    input_refs=[s.materials[0]], capabilities=[], method_choices=[], operation_key="discover",
                    sub_budget=dict(api_calls=3, tokens=3000, worker_tasks=3)), "discover")
                module = s.bind(delegated["task_id"])
                self.check_views(catalog(module, "module"), ref, "shareable_suggest_lead", False)
                with self.assertRaises(ScopeDenied):
                    s.call(module, tool, fresh, "module-denied")

    def check_native_child(self, s, ref):
        parent = s.roots._binding(s.lead.thread)
        with store.transaction(s.conn):
            s.conn.execute("INSERT INTO p0_native_child_meters(child_id,run_id,root_id,parent_id,owner_turn,"
                           "metadata_verified) VALUES(?,?,?,?,?,1)",
                           ("child", s.run_id, s.lead.thread, s.lead.thread, s.lead.turn))
        s.roots._child_turns["child"] = "child-turn"

        def query(args, key):
            return s.roots._call(dict(threadId="child", turnId="child-turn", callId=key,
                                      tool="gx_query_catalog", arguments=args),
                                 pool_id=s.roots._pool_for_row(parent))

        self.check_views(query, ref, "available", False)
