"""Resume the same clock study through native calls and a fresh SQLite connection."""
from contextlib import contextmanager
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from acceptance.harness_refactor.macro import test_macro_recipe
from acceptance.v62a.interleavings_fixture import Scenario, draft
from gx_core.errors import ScopeDenied
from gx_core.p0 import recipe_instances, v6_macro_recipes, v62_rounds


class RecipeResume(unittest.TestCase):
    def deliver(self, s, opened, name, source=None):
        source = source or s.materials[0]
        worker = s.bind(opened["task_id"])
        s.call(worker, "gx_read_artifact", {"ref": source}, "read-" + name)
        receipt = s.report(worker, source, "report-" + name, text="Insufficient clock metadata for " + name)
        s.roots._observe(SimpleNamespace(message={"method": "turn/completed", "params": {
            "threadId": worker.thread, "turn": {"id": worker.turn, "status": "completed"}}}))
        return receipt["report_ref"]

    @contextmanager
    def session(self):
        with Scenario(self.work, reopen=True) as s:
            self.fixture._bind(s, self.run_id)
            yield s
            self.assertFalse(s.rows("SELECT 1 FROM jobs"))

    def prepare(self, *, parallel=False, module_policy=None):
        """East and West are independent. Audit normally needs the East report."""
        self.fixture = test_macro_recipe.NativeMacro()
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.run_id = self.fixture._start(self.work, "original", "Two clock readings lack time zones.")
        with self.session() as s:
            opened = {}

            def start(slot, ref, number):
                args = dict(module_id="ad_hoc", module_version="1", focus="Check " + slot,
                            expected_delivery="State the time zone.", operation_key=slot, round=number,
                            input_refs=[ref], capabilities=["artifact-analysis@1"], method_choices=[],
                            tools=["gx_decide_revision", "gx_read_artifact", "gx_submit_module_report"],
                            sub_budget=dict(api_calls=2, worker_tasks=2, tokens=2000))
                opened[slot] = s.call(s.lead, "gx_open_module", args, "open-" + slot)

            start("east", s.materials[0], 1)
            start("west", s.materials[0], 1)
            s.call(s.lead, "gx_decide_revision", {"decision": draft()}, "handover")
            east = self.deliver(s, opened["east"], "east")
            self.deliver(s, opened["west"], "west")
            s.next_actor("run")
            audit_input = s.materials[0] if parallel else east
            start("audit", audit_input, 2)
            modules = [dict(slot=k, module_instance_id=v["module_instance_id"], question="Time zone for " + k + "?",
                            expected_delivery="Report the time zone.") for k, v in opened.items()]
            ports = [dict(slot=m["slot"], alternatives=[dict(module_instance_id=m["module_instance_id"],
                          output_name="report")]) for m in modules]
            gate = dict(key="read", question="Do the records agree?", mode="all", ports=ports)
            s.call(s.lead, "gx_watch_join", gate, "watch")
            s.call(s.lead, "gx_decide_revision", {"decision": draft()}, "audit-watch")
            self.deliver(s, opened["audit"], "audit", audit_input)
            s.next_actor("run")
            body = dict(recipe_id="clock-audit", version="1", title="Clock chronology", nodes=[],
                        inputs=[dict(name="log", artifact_ref=s.materials[0])], id_alignment="clock", units="s",
                        missing_values="unresolved", macro=dict(join_key="read", modules=modules))
            saved = s.call(s.lead, "gx_save_recipe", body, "save")
        self.replay = dict(recipe=saved["reference"], digest=saved["digest"], prefix="timing", branch="local:clocks")
        self.run_id = self.fixture._start(self.work, "next", "Two clocks. West has an offset.",
                                          module_policy=module_policy)

    def preview(self, s, tag, **options):
        args = {**self.replay, "inputs": {"log": s.materials[0]}, **options}
        result = s.call(s.lead, "gx_instantiate_recipe", args, tag)
        return {m["slot"]: m["arguments"] for m in result["module_calls"] if not m["opened"]}

    def test_parallel_resume_seals_once(self):
        self.prepare()
        with self.session() as s:
            first = self.preview(s, "first")
            east = s.call(s.lead, "gx_open_module", first["east"], "east")
            remaining = self.preview(s, "half")
            self.assertEqual(remaining, {"west": first["west"]})
            west = s.call(s.lead, "gx_open_module", remaining["west"], "west")
            s.call(s.lead, "gx_decide_revision", {"decision": draft()}, "handover")
            self.deliver(s, east, "east")
            self.deliver(s, west, "west")
            lead = s.next_actor("run")
            single, = v62_rounds._history(s.conn, self.run_id)
            self.assertEqual((single["round"], len(single["outcomes"]), single["consecutive_no_progress"]), (1, 2, 1))
            self.assertEqual(s.brief(lead)["research_progress"]["phase"], "exploring")

    def test_cold_resume_separates_newly_available_work(self):
        for sealed in (False, True):
            with self.subTest(sealed=sealed):
                self.prepare()
                with self.session() as s:
                    first = self.preview(s, "initial")
                    self.assertNotIn("audit", first)
                    if not sealed:
                        block = dict(first["east"], operation_key="other", focus="Check calibration.")
                        s.call(s.lead, "gx_open_module", block, "block")
                    args = first["east"]
                    east = s.call(s.lead, "gx_open_module", dict(args, sub_budget=dict(args["sub_budget"], tokens=1800)), "east")
                    s.call(s.lead, "gx_decide_revision", {"decision": draft()}, "handover")
                    self.deliver(s, east, "east")
                with self.session() as s:
                    self.assertEqual(bool(v62_rounds._history(s.conn, self.run_id)), sealed)
                    resumed = self.preview(s, "resume")
                    west = 2 if sealed else 1
                    self.assertEqual({k: a["round"] for k, a in resumed.items()}, {"audit": 2, "west": west})
                    s.call(s.lead, "gx_open_module", resumed["audit"], "audit")
                    self.assertEqual(self.preview(s, "again")["west"]["round"], west)

    def test_choose_older_proposal_and_isolate_branches(self):
        self.prepare()
        with self.session() as s:
            first = self.preview(s, "first", adopt=True)
            other = dict(first["east"], operation_key="other", focus="Check calibration.")
            s.call(s.lead, "gx_open_module", other, "independent")
            self.assertEqual(self.preview(s, "newer")["west"]["round"], 2)
            s.call(s.lead, "gx_open_module", first["east"], "earlier")
            branch = "local:other"
            separate = self.preview(s, "separate", branch=branch)
            self.assertEqual(separate["west"]["round"], 2)
            s.call(s.lead, "gx_open_module", separate["west"], "reverse")
            self.assertEqual(self.preview(s, "second", branch=branch)["east"]["round"], 2)
            self.assertEqual(self.preview(s, "original")["west"]["round"], 1)

    def test_seal_between_preview_and_admission_under_two_round_limit(self):
        for order in ("audit-first", "carry", "refresh"):
            with self.subTest(order=order):
                self.prepare(module_policy={"max_rounds": 2})
                with self.session() as s:
                    first = self.preview(s, "first")
                    args = dict(first["east"], operation_key="other", focus="Check calibration.")
                    other = s.call(s.lead, "gx_open_module", args, "other")
                    east = s.call(s.lead, "gx_open_module", first["east"], "east")
                    s.call(s.lead, "gx_decide_revision", {"decision": draft()}, "wait-east")
                    report = self.deliver(s, east, "east")
                with self.session() as s:
                    mixed = self.preview(s, "mixed")
                    self.assertEqual({k: v["round"] for k, v in mixed.items()}, {"west": 1, "audit": 2})
                    if order == "audit-first":
                        audit = s.call(s.lead, "gx_open_module", mixed["audit"], "audit")
                    s.call(s.lead, "gx_decide_revision", {"decision": draft()}, "wait-other")
                    self.deliver(s, other, "other")
                with self.session() as s:
                    sealed = [r["round"] for r in v62_rounds._history(s.conn, self.run_id)]
                    if order == "audit-first":
                        self.assertEqual(sealed, [])
                        self.assertEqual(self.preview(s, "active")["west"]["round"], 1)
                        s.call(s.lead, "gx_decide_revision", {"decision": draft()}, "wait-audit")
                        self.deliver(s, audit, "audit", report)
                        s.next_actor("run")
                        self.assertEqual([r["round"] for r in v62_rounds._history(s.conn, self.run_id)], [1, 2])
                        late = self.preview(s, "both-sealed")["west"]
                        self.assertEqual(late["round"], 3)
                        with self.assertRaises(ScopeDenied):
                            s.call(s.lead, "gx_open_module", late, "over-limit")
                        continue
                    self.assertEqual(sealed, [1])
                    proposal = self.preview(s, "refreshed") if order == "refresh" else mixed
                    self.assertEqual(proposal["audit"], mixed["audit"])
                    self.assertEqual(proposal["west"]["round"], 2 if order == "refresh" else 1)
                    s.call(s.lead, "gx_open_module", proposal["audit"], "audit")
                    west = self.preview(s, "after-audit")["west"]
                    self.assertEqual(west, dict(mixed["west"], round=2))
                    self.assertEqual(s.call(s.lead, "gx_open_module", west, "west")["round"], 2)

    def test_only_one_proven_successor_can_replace_a_sealed_round(self):
        choose = recipe_instances._resumed_round
        pairs = {(1, 1), (1, 2)}
        self.assertEqual(choose(pairs, {1, 2}), 1)
        self.assertEqual(choose(pairs, {2}), 2)
        self.assertIsNone(choose(pairs | {(1, 3)}, {2, 3}))
        self.assertIsNone(choose(pairs | {(2, 3)}, {3}))
        self.assertIsNone(choose({(1, 2)}, {2}))
        self.assertIsNone(choose({(2, 2), (2, 1)}, {1}))

    def test_conflicting_evidence_for_third_slot_keeps_fresh_round(self):
        self.prepare(parallel=True)
        with self.session() as s:
            first = self.preview(s, "first")
            other = dict(first["east"], operation_key="other", focus="Check calibration.")
            s.call(s.lead, "gx_open_module", other, "independent")
            second = self.preview(s, "second")
            for slot in ("east", "west", "audit"):
                self.assertEqual((first[slot]["round"], second[slot]["round"]), (1, 2))
            s.call(s.lead, "gx_open_module", first["east"], "east")
            s.call(s.lead, "gx_open_module", second["west"], "west")
            self.assertEqual(self.preview(s, "conflict")["audit"]["round"], 3)

    def test_manual_round_and_later_submission_of_original_commission(self):
        self.prepare(parallel=True)
        with self.session() as s:
            first = self.preview(s, "first")
            reports = []
            for slot, number in (("east", 2), ("west", 1)):
                opened = s.call(s.lead, "gx_open_module", dict(first[slot], round=number), slot)
                self.assertEqual(self.preview(s, "after-" + slot)["audit"]["round"], 3 if slot == "east" else 1)
                s.call(s.lead, "gx_decide_revision", {"decision": draft()}, "handover-" + slot)
                reports.append(self.deliver(s, opened, slot))
                lead = s.next_actor("run")
                self.assertIn(reports[-1], json.dumps(s.brief(lead)))
            history = v62_rounds._history(s.conn, self.run_id)
            self.assertEqual([r["round"] for r in history], [2, 1])
            self.assertEqual([r["outcomes"][0]["report_ref"] for r in history], reports)
            self.assertEqual([r["consecutive_no_progress"] for r in history], [1, 2])

    def test_late_proposal_cannot_validate_an_earlier_open_or_its_replay(self):
        self.prepare()
        with self.session() as s:
            expand = v6_macro_recipes.expand

            def delay_response(*a, **kw):
                result = expand(*a, **kw)
                east = next(m for m in result["module_calls"] if m["slot"] == "east")
                s.call(s.lead, "gx_open_module", east["arguments"], "early")
                return result

            with patch.object(v6_macro_recipes, "expand", delay_response):
                first = self.preview(s, "delayed", adopt=True)
            replay = s.call(s.lead, "gx_open_module", first["east"], "replay")
            self.assertEqual(replay["call_id"], "early")
            self.assertEqual(self.preview(s, "after-replay")["west"]["round"], 2)
