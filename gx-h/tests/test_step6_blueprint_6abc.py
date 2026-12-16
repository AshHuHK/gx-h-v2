"""Step 6 (6A + 6B + 6C) Blueprint-Aligned Verification Suite.

Covers:
  - 6A: Unified 5-class catalog action projection (list == detail, bound tools, pinned_deployment_missing,
        selectable, knowledge_guide, recipe preview-only, module open/finalized continuation),
        gx_open_module shorthand resolution + legacy retry idempotency, and gx.evidence/6.2.4 @2 defaults.
  - 6B: Progressive continuity_context brief trimming (never blind-popping pending IDs/counterevidence,
        untouched oversized_corrections), non-op auto-filled open_branch provenance (zero string matching),
        safe ops[i] error pinpointing (implicit branch shift, duplicate-method ambiguity, unknown slot),
        response_attribution public field/reason allowlist, and Phase 5D archived read-only replay.
  - 6C: Lead thread handoff when gx_save_recipe / gx_instantiate_recipe become eligible (and reuse after),
        macro recipe_instances.prepare with authorized_lookup (no KeyError: 'output'), and recipe_decision
        admission with selectable-only methods via atomic_select pending_bindings (plus mismatch refusal).
"""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from acceptance.harness_refactor.macro import test_macro_recipe
from acceptance.harness_refactor.modules.research_study import ResearchStudy
from acceptance.v62a.interleavings_fixture import Scenario, draft
from gx_core import budgets
from gx_core.artifacts import ArtifactService
from gx_core.domain import ids
from gx_core.errors import IdempotencyConflict, SchemaInvalid, ScopeDenied
from gx_core.native_release import native_state
from gx_core.p0 import (
    atomic_select,
    capability_views,
    harness_policy,
    object_envelope,
    prerequisites,
    recipe_instances,
    response_attribution,
    roots as p0_roots,
    v6_decisions,
    v6_goal,
    v6_native,
    v6_recipes,
    v62_catalog,
    v62_lead,
    v62_modules,
    v62_native,
    v62_reports,
    v621_policy,
)
from gx_core.persistence import store
from tests import test_v62_outputs as series
from tests.test_v6_decisions import bind_native_fixture, branch


PHASE5D_DB = Path(
    "/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx-phase1/"
    "runs/phase5d-mdm2-1ycr-macrocycle-medium-oauth/state/gx.db"
)


class TestStep6ABlueprintEntryAndShorthand(unittest.TestCase):
    def test_01_shorthand_unique_ambiguous_unauthorized_version_only_and_defaults(self):
        # 1) Default gx.evidence/6.2.4 research module versions pin @2 without @1/@2 duplicates.
        deep_cat = v62_catalog.for_start(
            {
                "mode": "goal",
                "research_effort": "deep",
                "evidence_policy": v621_policy.VERSION,
                "harness_policy": harness_policy.VERSION,
                "discovery_policy": capability_views.DISCOVERY_POLICY,
                "capabilities": [],
                "plugins": [],
            }
        )
        by_id = {}
        for mod in deep_cat["modules"]:
            by_id.setdefault(mod["module_id"], []).append(mod["version"])
        self.assertEqual(by_id.get("data_inventory"), ["3"])
        self.assertEqual(by_id.get("method_workflow_survey"), ["2"])
        self.assertEqual(by_id.get("scholarly_page_investigation"), ["2"])
        self.assertEqual(by_id.get("publication_discovery"), ["2"])

        # Explicit @1 request remains authorized for backwards compatibility.
        explicit_v1 = v62_catalog.for_start(
            {
                "mode": "goal",
                "research_effort": "medium",
                "evidence_policy": v621_policy.VERSION,
                "harness_policy": harness_policy.VERSION,
                "research_modules": ["method_workflow_survey@1"],
                "capabilities": [],
                "plugins": [],
            }
        )
        self.assertEqual(
            [(m["module_id"], m["version"]) for m in explicit_v1["modules"]],
            [("method_workflow_survey", "1")],
        )

        # 2) Unique authorized module_id with ad_hoc_delegation=True resolves to its real granted version (@3),
        #    NEVER silently forcing module_version="1"!
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "shorthand_unique"
            note = Path(tmp) / "note.md"
            note.write_text("# Note\nObservation A = 4.2.\n", encoding="utf-8")
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "research_modules": ["data_inventory@3", "method_workflow_survey@1", "method_workflow_survey@2", "ad_hoc@1"],
                    "input_files": [{"path": str(note), "role": "material"}],
                },
            ) as s:
                opened = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "module_id": "data_inventory",
                        "question": "Inventory attached note fields.",
                        "expected_output": "Structured data inventory summary.",
                        "input_refs": [s.materials[0]],
                    },
                    "open-di-shorthand",
                )
                self.assertEqual(opened["module_id"], "data_inventory")
                self.assertEqual(opened["module_version"], "3")

                # Ambiguous multi-version shorthand rejects with exact options.
                with self.assertRaises(SchemaInvalid) as amb_err:
                    s.call(
                        s.lead,
                        "gx_open_module",
                        {
                            "module_id": "method_workflow_survey",
                            "question": "Survey available workflows.",
                            "expected_output": "Ranked workflow list.",
                            "input_refs": [s.materials[0]],
                        },
                        "open-ambiguous",
                    )
                self.assertEqual(amb_err.exception.details.get("field"), "module_version")
                self.assertEqual(amb_err.exception.details.get("reason"), "ambiguous_module_version")
                self.assertEqual(
                    amb_err.exception.details.get("options"),
                    ["method_workflow_survey@1", "method_workflow_survey@2"],
                )

                # Unauthorized module_id rejects cleanly with ScopeDenied + machine-readable details.
                with self.assertRaises(ScopeDenied) as unauth_err:
                    s.call(
                        s.lead,
                        "gx_open_module",
                        {
                            "module_id": "nonexistent_module",
                            "question": "Run missing module.",
                            "expected_output": "Summary.",
                            "input_refs": [s.materials[0]],
                        },
                        "open-unauth",
                    )
                self.assertEqual(unauth_err.exception.details.get("field"), "module_id")
                self.assertEqual(unauth_err.exception.details.get("reason"), "module_not_granted")

                # Version-only without module_id rejects with SchemaInvalid.
                with self.assertRaises(SchemaInvalid) as ver_only_err:
                    s.call(
                        s.lead,
                        "gx_open_module",
                        {
                            "module_version": "3",
                            "question": "Missing module id.",
                            "expected_output": "Summary.",
                            "input_refs": [s.materials[0]],
                        },
                        "open-ver-only",
                    )
                self.assertEqual(ver_only_err.exception.details.get("field"), "module_id")
                self.assertEqual(ver_only_err.exception.details.get("reason"), "module_id_required_with_version")

                # 2b) Omitting both module_id and module_version when ad_hoc@1 is granted (Phase 5D / Track 1 / Track 2
                #     minimalist 3-field custom seat contract) intentionally opens ad_hoc@1 (unified single granted_modules set).
                opened_adhoc = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "question": "Own a custom design route for the attached target.",
                        "expected_output": "Ranked design candidates.",
                        "input_refs": [s.materials[0]],
                        "seat_category": "compute_design",
                    },
                    "open-minimal-adhoc-phase5d-shape",
                )
                self.assertEqual(opened_adhoc["module_id"], "ad_hoc")
                self.assertEqual(opened_adhoc["module_version"], "1")

        # 3) ad_hoc_delegation=False with multiple granted modules refuses blind catalog['modules'][0] pick.
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "no_adhoc_multi"
            note = Path(tmp) / "note.md"
            note.write_text("# Note\nObservation B = 7.1.\n", encoding="utf-8")
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "research_modules": ["data_inventory@3", "method_workflow_survey@2"],
                    "input_files": [{"path": str(note), "role": "material"}],
                },
            ) as s:
                with self.assertRaises(SchemaInvalid) as multi_err:
                    s.call(
                        s.lead,
                        "gx_open_module",
                        {
                            "question": "Pick a module without saying which.",
                            "expected_output": "Summary.",
                            "input_refs": [s.materials[0]],
                        },
                        "open-blind-multi",
                    )
                self.assertEqual(multi_err.exception.details.get("field"), "module_id")
                self.assertEqual(multi_err.exception.details.get("reason"), "ambiguous_research_module")

    def test_02_legacy_shorthand_retry_idempotency_and_cross_seat_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "legacy_retry"
            note = Path(tmp) / "note.md"
            note.write_text("# Note\nLegacy shorthand retry fixture.\n", encoding="utf-8")
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "research_modules": ["method_workflow_survey@1", "method_workflow_survey@2", "ad_hoc@1"],
                    "input_files": [{"path": str(note), "role": "material"}],
                },
            ) as s:
                # Seed an explicit historical open of method_workflow_survey@1 with explicit operation_key
                # AND another with an auto-generated key matching the old shorthand default ("1").
                first_explicit = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "module_id": "method_workflow_survey",
                        "module_version": "1",
                        "question": "Historical explicit-key survey.",
                        "expected_output": "Survey report.",
                        "input_refs": [],
                        "operation_key": "legacy-explicit-key-1",
                    },
                    "seed-explicit-v1",
                )
                # Retry WITHOUT module_version (same shorthand that previously defaulted to "1"):
                # must replay original receipt idempotently!
                replayed_explicit = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "module_id": "method_workflow_survey",
                        "question": "Historical explicit-key survey.",
                        "expected_output": "Survey report.",
                        "input_refs": [],
                        "operation_key": "legacy-explicit-key-1",
                    },
                    "retry-explicit-shorthand",
                )
                self.assertEqual(replayed_explicit["module_instance_id"], first_explicit["module_instance_id"])
                self.assertEqual(replayed_explicit["module_version"], "1")

                # Same for auto-generated operation_key (omitted operation_key):
                first_auto = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "module_id": "method_workflow_survey",
                        "module_version": "1",
                        "question": "Historical auto-key survey.",
                        "expected_output": "Survey report.",
                        "input_refs": [],
                    },
                    "seed-auto-v1",
                )
                replayed_auto = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "module_id": "method_workflow_survey",
                        "question": "Historical auto-key survey.",
                        "expected_output": "Survey report.",
                        "input_refs": [],
                    },
                    "retry-auto-shorthand",
                )
                self.assertEqual(replayed_auto["module_instance_id"], first_auto["module_instance_id"])

                # A brand-new shorthand call with different question MUST NOT fall back to legacy @1!
                with self.assertRaises(SchemaInvalid) as new_err:
                    s.call(
                        s.lead,
                        "gx_open_module",
                        {
                            "module_id": "method_workflow_survey",
                            "question": "Brand-new survey question.",
                            "expected_output": "Survey report.",
                            "input_refs": [],
                        },
                        "new-brand-shorthand",
                    )
                self.assertEqual(new_err.exception.details.get("reason"), "ambiguous_module_version")

                # Cross-seat spoofing of the explicit operation_key from a child module raises IdempotencyConflict!
                child = s.bind(first_explicit["task_id"])
                with self.assertRaises(IdempotencyConflict):
                    s.call(
                        child,
                        "gx_open_module",
                        {
                            "module_id": "method_workflow_survey",
                            "question": "Historical explicit-key survey.",
                            "expected_output": "Survey report.",
                            "input_refs": [],
                            "operation_key": "legacy-explicit-key-1",
                        },
                        "spoof-from-child",
                    )

    def test_03_unified_5_class_action_projection_list_and_detail_consistency(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "unified_5class"
            note = Path(tmp) / "note.md"
            note.write_text("# Note\nAction projection test.\n", encoding="utf-8")
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "research_modules": ["data_inventory@3", "ad_hoc@1"],
                    "capabilities": ["fixture-grid@1"],
                    "input_files": [{"path": str(note), "role": "material"}],
                },
            ) as s:
                # Check all items in kind="all" have entry_action and list == detail!
                all_page = s.call(s.lead, v62_native.QUERY, {"kind": "all", "limit": 40}, "q-all")
                self.assertGreater(all_page["total"], 0)
                for item in all_page["items"]:
                    self.assertIn("entry_action", item)
                    self.assertIn("plugin_category", item["entry_action"])
                    self.assertIn("callable", item["entry_action"])

                # 1) Large module: exact_target + open/finalized continuation transition
                mod_list = s.call(s.lead, v62_native.QUERY, {"kind": "module", "limit": 20}, "q-mod-list")
                di_item = next(i for i in mod_list["items"] if i["reference"] == "data_inventory@3")
                di_detail = s.call(s.lead, v62_native.QUERY, {"kind": "module", "reference": "data_inventory@3"}, "q-mod-detail")
                self.assertEqual(di_item["entry_action"], di_detail["entry_action"])
                self.assertTrue(di_detail["entry_action"]["callable"])
                self.assertEqual(di_detail["entry_action"]["entry_tool"], "gx_open_module")
                self.assertEqual(
                    di_detail["entry_action"]["exact_target"],
                    {"module_id": "data_inventory", "module_version": "3"},
                )

                opened = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "module_id": "data_inventory",
                        "question": "Check inventory.",
                        "expected_output": "Inventory.",
                        "input_refs": [s.materials[0]],
                    },
                    "open-di-for-cont",
                )
                di_open = s.call(s.lead, v62_native.QUERY, {"kind": "module", "reference": "data_inventory@3"}, "q-mod-open")
                self.assertEqual(di_open["entry_action"]["continuation"], "open_instance_exists")
                self.assertIn(opened["module_instance_id"], di_open["entry_action"]["open_instance_ids"])

                worker = s.bind(opened["task_id"])
                s.call(worker, "gx_read_source", {"source_ref": s.materials[0], "segment_id": "p1"}, "read-di")
                s.call(s.lead, v6_native.DECIDE, {"decision": draft()}, "lead-wait-di")
                s.report(worker, s.materials[0], key="rep-di")
                lead2 = s.next_actor("run")
                di_done = s.call(lead2, v62_native.QUERY, {"kind": "module", "reference": "data_inventory@3"}, "q-mod-done")
                self.assertEqual(di_done["entry_action"]["continuation"], "open_successor_with_predecessor")
                self.assertIn(opened["module_instance_id"], di_done["entry_action"]["predecessor_instance_ids"])

                # 2) Granted method vs read-only skill vs native read-only child seat
                m_detail = s.call(lead2, v62_native.QUERY, {"kind": "method", "reference": "fixture-grid@1"}, "q-m-detail")
                self.assertTrue(m_detail["entry_action"]["callable"])
                self.assertEqual(m_detail["entry_action"]["action"], "execute")
                self.assertEqual(m_detail["entry_action"]["entry_tool"], "gx_decide_revision")

                sk_list = s.call(lead2, v62_native.QUERY, {"kind": "skill", "limit": 20}, "q-sk-list")
                sk_item = sk_list["items"][0]
                sk_detail = s.call(lead2, v62_native.QUERY, {"kind": "skill", "reference": sk_item["reference"]}, "q-sk-detail")
                self.assertEqual(sk_item["entry_action"], sk_detail["entry_action"])
                self.assertFalse(sk_detail["entry_action"]["callable"])
                self.assertEqual(sk_detail["entry_action"]["action"], "read_only")

                # Native child seat (read-only) must NOT see compute methods or modules as callable,
                # and must NOT leak module open/predecessor instance IDs!
                parent = s.roots._binding(lead2.thread)
                with store.transaction(s.conn):
                    s.conn.execute(
                        "INSERT INTO p0_native_child_meters(child_id,run_id,root_id,parent_id,owner_turn,"
                        "metadata_verified) VALUES(?,?,?,?,?,1)",
                        ("child-ro", s.run_id, lead2.thread, lead2.thread, lead2.turn),
                    )
                s.roots._child_turns["child-ro"] = "child-turn"
                child_m = s.roots._call(
                    {
                        "threadId": "child-ro",
                        "turnId": "child-turn",
                        "callId": "child-q-m",
                        "tool": "gx_query_catalog",
                        "arguments": {"kind": "method", "reference": "fixture-grid@1"},
                    },
                    pool_id=s.roots._pool_for_row(parent),
                )
                self.assertFalse(child_m["entry_action"]["callable"])
                self.assertEqual(child_m["entry_action"]["reason"], "tool_not_bound")
                child_mod = s.roots._call(
                    {
                        "threadId": "child-ro",
                        "turnId": "child-turn",
                        "callId": "child-q-mod",
                        "tool": "gx_query_catalog",
                        "arguments": {"kind": "module", "reference": "data_inventory@3"},
                    },
                    pool_id=s.roots._pool_for_row(parent),
                )
                self.assertFalse(child_mod["entry_action"]["callable"])
                self.assertNotIn("open_instance_ids", child_mod["entry_action"])
                self.assertNotIn("predecessor_instance_ids", child_mod["entry_action"])

                # Direct unit check of pinned_deployment_missing, selectable, knowledge_guide, recipe preview-only
                from gx_core.p0 import catalog_index
                pm = catalog_index._project_entry_action(
                    {"kind": "method", "reference": "foo@1", "status": "pinned_deployment_missing",
                     "execution_granted": True, "installation_status": "unavailable", "plugin_category": "method_model"},
                    "run",
                    available_tools={"gx_decide_revision"},
                    modern=True,
                )
                self.assertFalse(pm["callable"])
                self.assertEqual(pm["reason"], "pinned_deployment_missing")

                sel = catalog_index._project_entry_action(
                    {"kind": "method", "reference": "bar@1", "status": "selectable",
                     "execution_granted": False, "installation_status": "installed", "plugin_category": "method_model"},
                    "run",
                    available_tools={"gx_decide_revision", "gx_select_capability"},
                    modern=True,
                )
                self.assertTrue(sel["requires_selection"])
                self.assertEqual(sel["action"], "select_then_execute")

                rec_ok = catalog_index._project_entry_action(
                    {"kind": "recipe", "reference": "wf@1", "status": "available", "plugin_category": "workflow"},
                    "run",
                    can_instantiate_recipe=True,
                    available_tools={v6_recipes.INSTANTIATE},
                    modern=True,
                )
                self.assertTrue(rec_ok["callable"])
                self.assertTrue(rec_ok["preview_only"])
                self.assertEqual(rec_ok["action"], "preview_then_adopt")

                rec_unbound = catalog_index._project_entry_action(
                    {"kind": "recipe", "reference": "wf@1", "status": "available", "plugin_category": "workflow"},
                    "run",
                    can_instantiate_recipe=True,
                    available_tools={"gx_query_catalog"},
                    modern=True,
                )
                self.assertFalse(rec_unbound["callable"])
                self.assertEqual(rec_unbound["reason"], "tool_not_bound")

    def test_04_response_attribution_allows_bare_ops_and_module_fields(self):
        for field, reason, extra in (
            ("ops[3]", "input_contract_mismatch", {}),
            ("module_id", "module_not_granted", {}),
            ("module_version", "ambiguous_module_version", {}),
            ("ops[2].parameters.seed", "invalid_parameter", {"allowed_parameters": ["seed"]}),
        ):
            diag = json.loads(
                response_attribution._diagnostic(
                    {"path": "v6_native", "code": "SCHEMA_INVALID", "details": {"field": field, "reason": reason, **extra}},
                    "ERROR",
                    {"a": 1},
                )
            )
            self.assertEqual(diag["field"], field)
            self.assertEqual(diag["reason"], reason)
        # Unknown dynamic parameter sub-keys fold to declared parent path without leaking caller text
        folded = json.loads(
            response_attribution._diagnostic(
                {"path": "v6_native", "code": "SCHEMA_INVALID", "details": {"field": "ops[2].parameters.unknown_key", "reason": "invalid_parameter"}},
                "ERROR",
                {"a": 1},
            )
        )
        self.assertEqual(folded["field"], "ops[2].parameters")
        self.assertEqual(folded["reason"], "invalid_parameter")
        # Private/unlisted text still rejected
        bad = json.loads(
            response_attribution._diagnostic(
                {"path": "v6_native", "code": "SCHEMA_INVALID", "details": {"field": "secret_path/foo", "reason": "raw_exception_msg"}},
                "ERROR",
                {},
            )
        )
        self.assertIsNone(bad["field"])
        self.assertIsNone(bad["reason"])


class TestStep6BHonestyAndDiagnostics(unittest.TestCase):
    def test_05_brief_trim_preserves_continuity_pending_ids_counterevidence_and_full_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "brief_trim"
            with ResearchStudy(work) as s:
                brief = dict(s.brief(s.lead))
                brief["continuity_context"] = {
                    "scope": "run",
                    "prior_decisions": [
                        {"decision_ref": "gxa_dec1", "mode": "amend", "outcome": "adopted", "rationale": "R" * 1800},
                        {"decision_ref": "gxa_dec2", "mode": "amend", "outcome": "adopted", "rationale": "S" * 1800},
                    ],
                    "decision_rationale_and_evidence": {"rationale": "V" * 2400, "evidence_refs": [s.materials[0]]},
                    "open_questions_to_verify": [
                        {"kind": "open_module", "module_instance_id": "mod_keep_1", "question": "Check open question Q1"},
                        {"kind": "open_gap", "gap_ref": "gap_keep_2", "description": "Check gap G2"},
                    ],
                    "newly_arrived_answers": [
                        {
                            "kind": "substantive_counterevidence",
                            "summary": "Counterevidence: chain B ligand conflict detected.",
                            "flag_ref": "gxa_flag_99",
                            "source_refs": [s.materials[0]],
                        },
                        {
                            "kind": "settled_job",
                            "node_id": "node_keep_1",
                            "job_id": "gxj_keep_1",
                            "status": "SUCCEEDED",
                            "result_ref": s.materials[0],
                        },
                    ],
                }
                # Choose a limit tight enough to force trimming of verbose rationale, while keeping room for compact continuity.
                full, packet = v62_lead.deliver(s.conn, brief, limit=4096)
                self.assertLessEqual(v62_lead._size(packet) + len(v6_native.PREFIX.encode("utf-8")), 4096)
                self.assertIn("full_brief_ref", packet)
                self.assertIn("continuity_context", packet)
                cc = packet["continuity_context"]
                self.assertTrue(cc.get("truncated"))
                self.assertTrue(cc.get("full_brief_available"))
                self.assertNotIn("decision_rationale_and_evidence", cc)
                # Pending IDs and counterevidence survived trimming!
                open_ids = {
                    item.get("module_instance_id") or item.get("gap_ref")
                    for item in cc.get("open_questions_to_verify", [])
                }
                self.assertIn("mod_keep_1", open_ids)
                self.assertIn("gap_keep_2", open_ids)
                ce_flags = [
                    item.get("flag_ref")
                    for item in cc.get("newly_arrived_answers", [])
                    if item.get("kind") == "substantive_counterevidence"
                ]
                self.assertEqual(ce_flags, ["gxa_flag_99"])
                # Never misuses oversized_corrections for continuity trimming!
                self.assertNotIn("oversized_corrections", full)

                # Also verify staged deliver + install_refresh never hits unbound placeholder errors!
                staged = []
                s_full, s_packet = v62_lead.deliver(s.conn, brief, limit=4096, staged=staged)
                self.assertEqual(len(staged), 1)
                with store.transaction(s.conn):
                    v62_lead.install_refresh(s.conn, staged[0], s_full, s_packet, 4096)
                self.assertEqual(s_full["full_brief_ref"], s_packet["full_brief_ref"])

                # Codex R01 §2: direct _trim_continuity_context under tight room (700 bytes) with:
                #   - two RUNNING in_flight_job entries sharing identical 2000-char question text
                #   - one PENDING in_flight_job without job_id
                # All three must remain distinguishable via node_id and (for RUNNING) job_id!
                same_q = "Compare candidate conformations under identical scoring rubric. " * 35
                tight_packet = {
                    "run_id": s.run_id,
                    "full_brief_ref": s_packet["full_brief_ref"],
                    "continuity_context": {
                        "scope": "run",
                        "decision_rationale_and_evidence": {"rationale": "Z" * 1500},
                        "open_questions_to_verify": [
                            {"kind": "in_flight_job", "node_id": "node_run_1", "job_id": "gxj_run_1", "status": "RUNNING", "question": same_q},
                            {"kind": "in_flight_job", "node_id": "node_run_2", "job_id": "gxj_run_2", "status": "RUNNING", "question": same_q},
                            {"kind": "in_flight_job", "node_id": "node_pend_3", "job_id": None, "status": "PENDING", "question": same_q},
                        ],
                    },
                }
                v62_lead._trim_continuity_context(tight_packet, 700)
                self.assertLessEqual(v62_lead._size(tight_packet), 700)
                kept_open = tight_packet["continuity_context"]["open_questions_to_verify"]
                self.assertEqual(len(kept_open), 3)
                self.assertEqual([item.get("node_id") for item in kept_open], ["node_run_1", "node_run_2", "node_pend_3"])
                self.assertEqual(kept_open[0].get("job_id"), "gxj_run_1")
                self.assertEqual(kept_open[1].get("job_id"), "gxj_run_2")
                self.assertNotIn("job_id", kept_open[2])
                self.assertEqual(kept_open[2].get("status"), "PENDING")

                # Claude R01 M1 + R02 nit #1: when counterevidence items cannot all fit (including fingerprint-only entries),
                # dropped items leave bounded dropped_counterevidence_refs fingerprints in both step-4 and step-5 fallback!
                ce_items = [
                    {
                        "kind": "substantive_counterevidence",
                        "summary": f"Counterevidence finding #{idx} contradicting prior claim. " * 10,
                        "flag_ref": f"gxa_flag_drop_{idx}",
                        "report_ref": s.materials[0],
                        "source_refs": [s.materials[0]],
                    }
                    for idx in range(1, 5)
                ] + [
                    {
                        "kind": "substantive_counterevidence",
                        "summary": "Fingerprint-only counterevidence finding contradicting prior claim. " * 10,
                        "fingerprint": "fp_only_drop_5",
                        "source_refs": [s.materials[0]],
                    }
                ]
                expected_ce_refs = [f"gxa_flag_drop_{i}" for i in range(1, 5)] + ["fp_only_drop_5"]
                partial_ce_packet = {
                    "run_id": s.run_id,
                    "full_brief_ref": s_packet["full_brief_ref"],
                    "continuity_context": {
                        "scope": "run",
                        "decision_rationale_and_evidence": {"rationale": "R" * 1200},
                        "newly_arrived_answers": ce_items,
                    },
                }
                v62_lead._trim_continuity_context(partial_ce_packet, 540)
                self.assertLessEqual(v62_lead._size(partial_ce_packet), 540)
                pcc = partial_ce_packet["continuity_context"]
                kept_refs = [
                    item.get("flag_ref") or item.get("report_ref") or item.get("fingerprint")
                    for item in pcc.get("newly_arrived_answers", [])
                ]
                dropped_refs = pcc.get("dropped_counterevidence_refs") or []
                self.assertTrue(kept_refs, f"expected at least one kept counterevidence item: {pcc}")
                self.assertIn("fp_only_drop_5", dropped_refs, f"fingerprint-only CE must be traced when popped: {pcc}")
                self.assertEqual(kept_refs + dropped_refs, expected_ce_refs)

                stub_ce_packet = {
                    "run_id": s.run_id,
                    "full_brief_ref": s_packet["full_brief_ref"],
                    "continuity_context": {
                        "scope": "run",
                        "newly_arrived_answers": ce_items,
                        "open_questions_to_verify": [
                            {"kind": "open_module", "module_instance_id": f"mod_fill_{i}", "question": "Q" * 120}
                            for i in range(1, 6)
                        ],
                    },
                }
                v62_lead._trim_continuity_context(stub_ce_packet, 290)
                self.assertLessEqual(v62_lead._size(stub_ce_packet), 290)
                scc = stub_ce_packet["continuity_context"]
                self.assertTrue(scc.get("truncated"))
                self.assertTrue(scc.get("full_brief_available"))
                self.assertTrue(scc.get("dropped_counterevidence_refs"), scc)
                self.assertTrue(set(scc["dropped_counterevidence_refs"]).issubset(set(expected_ce_refs)))

    def test_06_non_op_auto_filled_open_branch_provenance_no_string_matching(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "autofill_prov"
            with ResearchStudy(work) as s:
                # 1) New runs: open_branch prose fields are optional with ZERO write-side placeholder autofill.
                #  - local:b_auto omits hypothesis -> spec stays clean, no placeholder, no auto_filled receipt.
                #  - local:b_real explicitly authors hypothesis -> auto-registers branch hypothesis.
                rec = s.call(
                    s.lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Explore selected scientific route.",
                            "ops": [
                                {
                                    "op": "open_branch",
                                    "branch": "local:b_auto",
                                    "budget_limits": {"job_submissions": 1, "cpu_seconds": 60},
                                },
                                {
                                    "op": "open_branch",
                                    "branch": "local:b_real",
                                    "hypothesis": "Explore selected scientific route.",
                                    "budget_limits": {"job_submissions": 1, "cpu_seconds": 60},
                                },
                            ],
                        }
                    },
                    "open-auto-vs-real",
                )
                b_auto = rec["aliases"]["local:b_auto"]
                b_real = rec["aliases"]["local:b_real"]

                self.assertNotIn("auto_filled_branch_fields", rec)
                spec_auto = json.loads(
                    s.conn.execute("SELECT spec_json FROM v6_branches WHERE branch_id=?", (b_auto,)).fetchone()[0]
                )
                for prose_key in ("hypothesis", "method_family", "alternative", "discriminating_observation", "stop_condition"):
                    self.assertNotIn(prose_key, spec_auto)
                self.assertNotIn("auto_filled_fields", spec_auto)
                self.assertNotIn("hypothesis_origin", spec_auto)

                # Only caller-authored b_real auto-registered a gx.v6.branch_hypothesis/1 record.
                hyps = s.conn.execute("SELECT hypothesis_id FROM hypotheses WHERE run_id=?", (s.run_id,)).fetchall()
                self.assertEqual(len(hyps), 1)

                proj_new = object_envelope.project_hypotheses(s.conn, s.run_id)
                sec_new = object_envelope.project_hypothesis_brief_section(
                    s.conn, s.run_id, brief={"branches": proj_new["branches"]}
                )
                active_new = {h.get("branch_id") or h.get("id") for h in sec_new["active_hypotheses"]}
                self.assertNotIn(b_auto, active_new)
                self.assertIn(b_real, active_new)

                # 2) Legacy read-side parity: archived DBs that recorded `auto_filled_branch_fields` in receipt_json
                #    still decode `hypothesis_origin == "system_default"` without string matching!
                import sqlite3 as _sqlite3
                mem = _sqlite3.connect(":memory:")
                mem.row_factory = _sqlite3.Row
                mem.execute("CREATE TABLE v6_decisions (run_id TEXT, decision_ref TEXT, receipt_json TEXT)")
                mem.execute("CREATE TABLE events (event_id INTEGER, run_id TEXT, kind TEXT, subject_id TEXT, payload_json TEXT)")
                mem.execute(
                    "CREATE TABLE v6_branches (run_id TEXT, branch_id TEXT, decision_ref TEXT, spec_json TEXT, status TEXT, stop_decision_ref TEXT)"
                )
                mem.execute(
                    "INSERT INTO v6_decisions VALUES (?, ?, ?)",
                    (
                        "legacy_run",
                        "gxa_dec_legacy",
                        json.dumps({"auto_filled_branch_fields": {"branch_auto": {"source_index": 0, "fields": ["hypothesis"]}}}),
                    ),
                )
                mem.execute(
                    "INSERT INTO v6_branches VALUES (?, ?, ?, ?, ?, ?)",
                    ("legacy_run", "branch_auto", "gxa_dec_legacy", json.dumps({"hypothesis": "Explore selected scientific route."}), "OPEN", None),
                )
                mem.execute(
                    "INSERT INTO v6_branches VALUES (?, ?, ?, ?, ?, ?)",
                    ("legacy_run", "branch_real", "gxa_dec_legacy", json.dumps({"hypothesis": "Explore selected scientific route."}), "OPEN", None),
                )

                proj = object_envelope.project_hypotheses(mem, "legacy_run")
                by_bid = {b["branch_id"]: b for b in proj["branches"]}
                self.assertEqual(by_bid["branch_auto"].get("hypothesis_origin"), "system_default")
                self.assertIsNone(by_bid["branch_real"].get("hypothesis_origin"))

                sec = object_envelope.project_hypothesis_brief_section(
                    mem, "legacy_run", brief={"branches": proj["branches"]}
                )
                active_bids = {h.get("branch_id") or h.get("id") for h in sec["active_hypotheses"]}
                self.assertNotIn("branch_auto", active_bids)
                self.assertIn("branch_real", active_bids)

                # Fallback path without conn also respects hypothesis_origin flag
                sec_offline = object_envelope.project_hypothesis_brief_section(
                    None, None, brief={"branches": proj["branches"]}
                )
                self.assertEqual([h["id"] for h in sec_offline["active_hypotheses"]], ["branch_real"])
                mem.close()

    def test_07_safe_ops_index_pinpoint_shift_duplicate_and_unknown_slot(self):
        # 1) Implicit open_branch inserted at index 0: ops[2] maps back to caller's ops[1]!
        shifted_decision = {
            "ops": [
                {"op": "open_branch", "branch": "local:measurement-branch"},
                {"op": "add_node", "node": "local:n0", "capability": "cap-a@1"},
                {"op": "add_node", "node": "local:n1", "capability": "cap-b@1"},
            ]
        }
        src_indices = {"local:n0": 0, "local:n1": 1}

        err_unknown_slot = SchemaInvalid("Some node error", details={"node": "local:n1", "capability": "cap-b@1"})
        out1 = prerequisites.pinpoint_op_field(shifted_decision, err_unknown_slot, source_indices=src_indices)
        # Bare ops[1] without fabricating .inputs or .parameters!
        self.assertEqual(out1.details["field"], "ops[1]")

        err_shifted = SchemaInvalid("Bad param", details={"field": "ops[2].parameters.x", "node": "local:n1"})
        out2 = prerequisites.pinpoint_op_field(shifted_decision, err_shifted, source_indices=src_indices)
        self.assertEqual(out2.details["field"], "ops[1].parameters.x")

        err_rel = SchemaInvalid("Bad param", details={"field": "parameters.alpha", "node": "local:n1"})
        out3 = prerequisites.pinpoint_op_field(shifted_decision, err_rel, source_indices=src_indices)
        self.assertEqual(out3.details["field"], "ops[1].parameters.alpha")

        # 2) Duplicate-method ops with ONLY capability in details must NOT blindly blame ops[0]!
        dup_decision = {
            "ops": [
                {"op": "add_node", "node": "local:dup0", "capability": "cap-same@1"},
                {"op": "add_node", "node": "local:dup1", "capability": "cap-same@1"},
            ]
        }
        err_dup = SchemaInvalid("Ambiguous error", details={"capability": "cap-same@1"})
        self.assertIsNone(prerequisites._extract_failing_add_node(dup_decision, err_dup, {"enabled": {"cap-same@1"}, "selectable": {}}))
        out4 = prerequisites.pinpoint_op_field(dup_decision, err_dup)
        self.assertNotIn("field", out4.details)

    def test_08_phase5d_archived_readonly_replay(self):
        if not PHASE5D_DB.is_file():
            self.skipTest("Phase 5D archived DB not present on this host")
        src = sqlite3.connect(f"file:{PHASE5D_DB}?mode=ro&immutable=1", uri=True)
        mem = sqlite3.connect(":memory:")
        src.backup(mem)
        src.close()
        mem.row_factory = sqlite3.Row
        try:
            rid = mem.execute("SELECT run_id FROM runs LIMIT 1").fetchone()["run_id"]
            layers = object_envelope.project_evidence_layers(mem, rid, as_of_seq=8619)
            tri = [v.schema_valid for v in layers.verification.receipts]
            self.assertEqual(tri.count(True), 74)
            self.assertEqual(tri.count(False), 3)
            self.assertEqual(tri.count(None), 51)

            # Verify counterevidence retrieval & duplicate-delivery no-op on in-memory copy
            ce = v62_reports.substantive_counterevidence(mem, rid, scope="run", goal_version=1)
            self.assertIsInstance(ce, list)
            if ce:
                sample_root = mem.execute(
                    "SELECT * FROM p0_roots WHERE run_id=? AND task_id IS NOT NULL ORDER BY rowid DESC LIMIT 1",
                    (rid,),
                ).fetchone()
                if sample_root is not None:
                    before_cnt = mem.execute("SELECT COUNT(*) FROM p0_counterevidence_deliveries").fetchone()[0]
                    pkt = {"scope": "run", "goal_version": 1, "substantive_counterevidence": ce[:1]}
                    v62_reports.record_brief_corrections(mem, sample_root, "turn_replay_1", 999999, pkt, stage="TURN_ACKNOWLEDGED")
                    mid_cnt = mem.execute("SELECT COUNT(*) FROM p0_counterevidence_deliveries").fetchone()[0]
                    v62_reports.record_brief_corrections(mem, sample_root, "turn_replay_1", 999999, pkt, stage="TURN_ACKNOWLEDGED")
                    after_cnt = mem.execute("SELECT COUNT(*) FROM p0_counterevidence_deliveries").fetchone()[0]
                    self.assertEqual(mid_cnt, after_cnt)
                    self.assertGreaterEqual(mid_cnt, before_cnt)
            # Re-check project_hypotheses executes cleanly on historical DB without auto_filled_branch_fields
            proj = object_envelope.project_hypotheses(mem, rid, as_of_seq=8619)
            self.assertIn("branches", proj)
        finally:
            mem.close()


class TestStep6CRecipeSaveAndAdoption(unittest.TestCase):
    def test_09_lead_handoff_gains_recipe_tools_and_subsequent_turns_reuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "lead_recipe_handoff"
            with ResearchStudy(work, spec_updates={"capabilities": ["fixture-grid@1"]}) as s:
                roots = s.roots
                lead_row = roots._binding(s.lead.thread)
                t1_tools = json.loads(lead_row["tool_names_json"])
                self.assertNotIn(v6_recipes.SAVE, t1_tools)
                self.assertNotIn(v6_recipes.INSTANTIATE, t1_tools)

                # Settle Turn 1 cleanly via gx_decide_revision so predecessor thread is genuinely idle/resumable
                s.call(s.lead, v6_native.DECIDE, {"decision": draft()}, "turn1-wait")
                roots.active_turns.pop(s.lead.thread, None)
                with store.transaction(s.conn):
                    s.conn.execute(
                        "INSERT OR REPLACE INTO p0_root_turn_usage(thread_id,turn_id,terminal_status,measured_tokens,children_known,total_tokens) "
                        "VALUES(?,?,'completed',1,1,100)",
                        (s.lead.thread, s.lead.turn),
                    )
                    s.conn.execute(
                        "UPDATE p0_root_terminals SET interrupt_ack_at='2026-12-15T00:00:00Z' WHERE thread_id=?",
                        (s.lead.thread,),
                    )
                    s.conn.execute(
                        "UPDATE budget_reservations SET status='COMMITTED' "
                        "WHERE reservation_ref IN (SELECT reservation_ref FROM p0_root_deliveries WHERE thread_id=?)",
                        (s.lead.thread,),
                    )
                if roots.terminal_products is not None:
                    roots.terminal_products.due.clear()
                    roots.terminal_products.fresh.clear()

                def _make_task(tid_suffix, brief_override):
                    task_id = f"gxt_step6_{tid_suffix}"
                    t_input = {"brief": brief_override}
                    with store.transaction(s.conn):
                        s.conn.execute(
                            "INSERT INTO tasks(task_id,run_id,kind,role,status,attempt,input_json,created_at,updated_at) "
                            "VALUES(?,?,'decide_revision','planner','PENDING',1,?,'2026-12-15T00:00:00Z','2026-12-15T00:00:00Z')",
                            (task_id, s.run_id, json.dumps(t_input)),
                        )
                    return dict(s.conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone())

                base_brief = s.brief(s.lead)
                lc = {
                    "scope": "run",
                    "resume_thread_id": s.lead.thread,
                    "resume_pool_id": roots._pool_for_row(lead_row),
                }

                # Turn 2: first result settles -> gx_save_recipe appears -> MUST hand off (return None)!
                b_with_result = {**base_brief, "nodes": [{"node_id": "node_1", "result_ref": s.materials[0]}]}
                t2 = _make_task("t2", b_with_result)
                with store.transaction(s.conn):
                    lease_t2 = store.issue_lease(s.conn, task_id=t2["task_id"], owner="gx:p0-dispatch", worker_role="planner", seconds=300, attempt=1)["lease_id"]
                self.assertIsNone(roots._rebind_for_lead(t2, lease_t2, 1, lc))

                # Once a thread HAS gx_save_recipe bound, Turn 3 with another result reuses that SAME thread!
                enriched_tools = sorted(set(t1_tools) | {v6_recipes.SAVE})
                with store.transaction(s.conn):
                    s.conn.execute(
                        "UPDATE p0_roots SET tool_names_json=? WHERE thread_id=?",
                        (json.dumps(enriched_tools), s.lead.thread),
                    )
                t3 = _make_task("t3", b_with_result)
                with store.transaction(s.conn):
                    lease_t3 = store.issue_lease(s.conn, task_id=t3["task_id"], owner="gx:p0-dispatch", worker_role="planner", seconds=300, attempt=1)["lease_id"]
                    rebound = roots._rebind_for_lead(t3, lease_t3, 1, lc)
                self.assertIsNotNone(rebound)
                self.assertEqual(rebound["thread_id"], s.lead.thread)
                self.assertIn(v6_recipes.SAVE, json.loads(rebound["tool_names_json"]))

                # Turn 4: a recipe is saved in workspace -> gx_instantiate_recipe appears -> MUST hand off!
                with store.transaction(s.conn):
                    s.conn.execute(
                        "INSERT INTO v6_saved_recipes VALUES(?,?,?,?,?)",
                        ("demo@1", "a" * 64, json.dumps({"schema": "gx.research-recipe/2", "reference": "demo@1", "inputs": {}, "steps": []}), s.run_id, "{}"),
                    )
                    s.conn.execute(
                        "UPDATE leases SET released_at='2026-12-15T00:00:01Z' WHERE task_id=?",
                        (t3["task_id"],),
                    )
                t4 = _make_task("t4", b_with_result)
                with store.transaction(s.conn):
                    lease_t4 = store.issue_lease(s.conn, task_id=t4["task_id"], owner="gx:p0-dispatch", worker_role="planner", seconds=300, attempt=1)["lease_id"]
                self.assertIsNone(roots._rebind_for_lead(t4, lease_t4, 1, lc))

        # Codex R02 P1 real ResearchStudy lifecycle: OPEN -> OPEN reuses enriched thread,
        # OPEN -> STOPPED (last open branch stopped, gx_delegate_branch leaves tool menu) hands off cleanly
        # so gx_task_context & gx_save_recipe succeed and settled work is not re-run, and STOPPED -> STOPPED reuses!
        with tempfile.TemporaryDirectory() as tmp2:
            work2 = Path(tmp2) / "lead_menu_shrink"
            grid_path = Path(tmp2) / "grid.json"
            grid_path.write_text(
                json.dumps({
                    "fixture_version": "1",
                    "synthetic": True,
                    "method_id": "fixture-grid",
                    "method_version": "1",
                    "candidates": [{"candidate_id": "c1", "x": 1}],
                }),
                encoding="utf-8",
            )
            with ResearchStudy(
                work2,
                spec_updates={
                    "capabilities": ["fixture-grid@1"],
                    "input_files": [{"path": str(grid_path), "role": "material"}],
                },
            ) as s2:
                def _settle_turn(actor):
                    s2.roots.delivery.observe(
                        "thread/tokenUsage/updated",
                        {"threadId": actor.thread, "turnId": actor.turn, "tokenUsage": {"total": {"totalTokens": 80}}},
                    )
                    with store.transaction(s2.conn, transaction_owner="Step6Test", operation="settle_turn", run_id=s2.run_id):
                        s2.roots.delivery._terminal(actor.thread, {"id": actor.turn, "status": "completed"}, measured=80, children_known=1)
                        s2.conn.execute(
                            "UPDATE p0_root_terminals SET interrupt_ack_at='2026-12-15T00:00:00Z' WHERE thread_id=?",
                            (actor.thread,),
                        )
                        s2.conn.execute(
                            "UPDATE budget_reservations SET status='COMMITTED' "
                            "WHERE reservation_ref IN (SELECT reservation_ref FROM p0_root_deliveries WHERE thread_id=?)",
                            (actor.thread,),
                        )
                    s2.roots.active_turns.pop(actor.thread, None)
                    if s2.roots.terminal_products is not None:
                        s2.roots.terminal_products.due.clear()
                        s2.roots.terminal_products.fresh.clear()

                tid1 = s2.lead.thread
                d1 = s2.call(
                    s2.lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Open sole branch and submit fixture-grid baseline.",
                            "evidence_refs": [s2.materials[0]],
                            "ops": [
                                {
                                    "op": "open_branch",
                                    "branch": "local:main",
                                    "hypothesis": "Baseline grid evaluation.",
                                    "alternative": "Stop if complete.",
                                    "method_family": "fixture-grid",
                                    "discriminating_observation": "Grid score.",
                                    "stop_condition": "Baseline settles.",
                                    "budget_limits": {"job_submissions": 2, "cpu_seconds": 120},
                                },
                                {
                                    "op": "add_node",
                                    "node": "local:grid1",
                                    "branch": "local:main",
                                    "capability": "fixture-grid@1",
                                    "inputs": [s2.materials[0]],
                                    "parameters": {"operation": "baseline"},
                                    "question": "Compute grid baseline.",
                                },
                            ],
                        }
                    },
                    "r02-t1",
                )
                main_branch = d1["aliases"]["local:main"]
                grid_node = d1["aliases"]["local:grid1"]
                _settle_turn(s2.lead)
                settled = s2.settle(grid_node)
                self.assertEqual(settled["status"], "SUCCEEDED")
                jobs_after_t1 = s2.conn.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (s2.run_id,)).fetchone()[0]

                # T2: first settled result + OPEN branch -> handoff to thread with gx_save_recipe + gx_delegate_branch
                lead2 = s2.next_actor("run")
                tid2 = lead2.thread
                self.assertNotEqual(tid2, tid1)
                t2_tools = json.loads(s2.roots._binding(tid2)["tool_names_json"])
                self.assertIn(v6_recipes.SAVE, t2_tools)
                self.assertIn("gx_delegate_branch", t2_tools)
                s2.call(
                    lead2,
                    v6_native.DECIDE,
                    {"decision": {"rationale": "Keep branch open for one more reading.", "evidence_refs": [s2.materials[0]], "ops": []}},
                    "r02-t2-keep-open",
                )
                _settle_turn(lead2)
                obs_open = ArtifactService(s2.conn).put(
                    run_id=s2.run_id, content='{"reading":1}', kind="observation",
                    media_type="application/json", put_by="test", origin="INGEST",
                ).artifact_ref
                v6_goal.record_observation(s2.conn, s2.run_id, obs_open, source="new-reading-open")
                s2.advance()

                # T2b (OPEN -> OPEN): reuses tid2 cleanly!
                lead2b = s2.next_actor("run")
                self.assertEqual(lead2b.thread, tid2)
                ctx2b = s2.call(lead2b, "gx_task_context", {}, "r02-t2b-ctx")
                self.assertEqual(ctx2b["run_id"], s2.run_id)
                # Now stop the sole open branch!
                s2.call(
                    lead2b,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Stop sole branch after completing baseline.",
                            "evidence_refs": [obs_open],
                            "ops": [{"op": "stop_branch", "branch": main_branch, "reason": "Baseline complete."}],
                        }
                    },
                    "r02-t2b-stop",
                )
                _settle_turn(lead2b)
                obs_stopped = ArtifactService(s2.conn).put(
                    run_id=s2.run_id, content='{"reading":2}', kind="observation",
                    media_type="application/json", put_by="test", origin="INGEST",
                ).artifact_ref
                v6_goal.record_observation(s2.conn, s2.run_id, obs_stopped, source="new-reading-stopped")
                s2.advance()

                # T3 (OPEN -> STOPPED): gx_delegate_branch left menu -> MUST hand off cleanly;
                # gx_task_context and gx_save_recipe both work, gx_delegate_branch is gone, no job re-run!
                lead3 = s2.next_actor("run")
                tid3 = lead3.thread
                self.assertNotEqual(tid3, tid2)
                t3_tools = json.loads(s2.roots._binding(tid3)["tool_names_json"])
                self.assertNotIn("gx_delegate_branch", t3_tools)
                self.assertIn(v6_recipes.SAVE, t3_tools)
                ctx3 = s2.call(lead3, "gx_task_context", {}, "r02-t3-ctx")
                self.assertEqual(ctx3["run_id"], s2.run_id)
                # Invoke real gx_save_recipe on the post-handoff thread: reaches v6_recipes.prepare()
                # cleanly (zero stale-tool ValueError / ScopeDenied; fixture-grid@1 is synthetic so
                # prepare() returns its domain SchemaInvalid).
                with self.assertRaises(SchemaInvalid) as save_err:
                    s2.call(
                        lead3,
                        v6_recipes.SAVE,
                        {
                            "recipe_id": "grid-baseline-after-stop",
                            "version": "1",
                            "title": "Grid baseline saved after branch stop",
                            "nodes": [{"slot": "baseline", "node_id": grid_node}],
                            "inputs": [{"name": "grid", "artifact_ref": s2.materials[0]}],
                            "units": "score",
                            "id_alignment": "candidate_id",
                            "missing_values": "none",
                        },
                        "r02-t3-save",
                    )
                self.assertIn("analysis, observed or model_prediction", str(save_err.exception))
                self.assertEqual(
                    s2.conn.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (s2.run_id,)).fetchone()[0],
                    jobs_after_t1,
                )
                s2.call(
                    lead3,
                    v6_native.DECIDE,
                    {"decision": {"rationale": "Wait while branch stays stopped.", "evidence_refs": [obs_stopped], "ops": []}},
                    "r02-t3-noop",
                )
                _settle_turn(lead3)
                obs_s2 = ArtifactService(s2.conn).put(
                    run_id=s2.run_id, content='{"reading":3}', kind="observation",
                    media_type="application/json", put_by="test", origin="INGEST",
                ).artifact_ref
                v6_goal.record_observation(s2.conn, s2.run_id, obs_s2, source="new-reading-stopped-2")
                s2.advance()

                # T4 (STOPPED -> STOPPED): stable post-stop menu reuses tid3 cleanly!
                lead4 = s2.next_actor("run")
                self.assertEqual(lead4.thread, tid3)
                t4_tools = json.loads(s2.roots._binding(lead4.thread)["tool_names_json"])
                self.assertNotIn("gx_delegate_branch", t4_tools)
                self.assertIn(v6_recipes.SAVE, t4_tools)
                self.assertEqual(s2.call(lead4, "gx_task_context", {}, "r02-t4-ctx")["run_id"], s2.run_id)
                self.assertEqual(
                    s2.conn.execute("SELECT COUNT(*) FROM jobs WHERE run_id=?", (s2.run_id,)).fetchone()[0],
                    jobs_after_t1,
                )

    def test_10_macro_recipe_with_authorized_lookup_prepares_without_keyerror(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "macro_auth_lookup"
            with ResearchStudy(work) as s:
                definition = {
                    "schema": "gx.research-recipe/3",
                    "reference": "lookup-macro@1",
                    "title": "Macro with authorized_lookup slot",
                    "units": "score",
                    "id_alignment": "candidate_id",
                    "missing_values": "none",
                    "inputs": {"raw": {"kind": "text", "media_type": "text/plain"}},
                    "steps": [
                        {
                            "slot": "prep",
                            "capability": "fixture-grid@1",
                            "method_digest": "d" * 64,
                            "inputs": [{"input": "raw"}],
                            "outputs": [{"name": "table", "kind": "json"}],
                            "depends_on": [],
                            "parameters": {},
                            "question": "Prepare table.",
                        },
                        {
                            "slot": "score",
                            "capability": "fixture-grid@1",
                            "method_digest": "d" * 64,
                            "inputs": [
                                {"authorized_lookup": "template"},
                                {"step": "prep", "output": "table"},
                            ],
                            "outputs": [{"name": "scores", "kind": "json"}],
                            "depends_on": ["prep"],
                            "parameters": {},
                            "question": "Score candidates.",
                        },
                    ],
                    "macro": {
                        "modules": [],
                        "join": {
                            "mode": "all",
                            "ports": [{"slot": "final", "required": True, "alternatives": [{"step": "score", "output_name": "scores"}]}],
                        },
                        "decision_point": {"event": "join_outcome", "role": "run_lead", "question": "Evaluate scores.", "inspect": ["final"]},
                    },
                }
                digest = ids.sha256_of_obj(definition)
                with store.transaction(s.conn):
                    s.conn.execute(
                        "INSERT INTO v6_saved_recipes VALUES(?,?,?,?,?)",
                        ("lookup-macro@1", digest, ids.canonical_json(definition), s.run_id, "{}"),
                    )
                plan = recipe_instances.prepare(
                    s.conn,
                    s.run_id,
                    1,
                    {
                        "recipe": "lookup-macro@1",
                        "digest": digest,
                        "prefix": "run2",
                        "branch": "local:b1",
                        "inputs": {"raw": s.materials[0]},
                    },
                )
                deps = plan["instance"]["dependencies"]
                self.assertEqual(deps["prep"], [])
                # Preserves explicit step port without crashing on authorized_lookup!
                self.assertEqual(deps["score"], [{"slot": "prep", "output_name": "table"}])

    def test_11_recipe_decision_with_selectable_only_method_and_mismatch_refusal(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = work / "state"
        state.mkdir()
        with native_state(state), closing(store.open_store(state / "gx.db")) as db:
            source, raw = series.start_series_goal(self, db, work)
            native = bind_native_fixture(db, source, work)
            node = dict(
                op="add_node",
                branch="local:sample",
                node="local:count",
                capability=series.METHOD,
                inputs=[raw],
                parameters={},
                depends_on=[],
                question="Mean and next reading?",
            )
            adopted = v6_decisions.adopt(
                db,
                **native,
                decision=draft({**branch(), "budget_limits": {"job_submissions": 1, "cpu_seconds": 60}}, node),
            )
            nid = adopted["aliases"]["local:count"]

        with Scenario(work, reopen=True) as s:
            s.settle(nid)
            card = v6_recipes.save(
                s.conn,
                source,
                dict(
                    recipe_id="gauge-dp",
                    version="1",
                    title="Gauge summary with decision point",
                    units="counts",
                    nodes=[dict(slot="count", node_id=nid)],
                    inputs=[dict(name="log", artifact_ref=raw)],
                    decision_point=dict(
                        step="count",
                        output="mean.json",
                        question="Is the new series within bounds?",
                        actions=["keep", "stop"],
                        stop_condition="Stop when settled.",
                    ),
                    id_alignment="station",
                    missing_values="skip",
                ),
            )

            # Target Run has series.METHOD ONLY as a selectable option (NOT in initial capabilities)!
            new_file = work / "target_series.json"
            new_file.write_text('{"schema":"instrument/1","readings":[11,13,15]}')
            spec = dict(
                mode="goal",
                project="output-types",
                research_effort="quick",
                objective="Summarize the observed series and estimate the next reading",
                capabilities=[],
                capability_options=[
                    {
                        "method": series.METHOD,
                        "digest": card["method_pins"][series.METHOD],
                        "provider": "org.example.instrument-series@1.0.0",
                    }
                ],
                plugins=[],
                input_files=[dict(role="readings", path=str(new_file))],
                discovery_policy=capability_views.DISCOVERY_POLICY,
                harness_policy=harness_policy.VERSION,
            )
            rid2 = v6_goal.start(s.conn, spec, run_key="target-selectable", current=None)["run_id"]
            test_macro_recipe.NativeMacro()._bind(s, rid2)

            # Verify method is NOT in committed capabilities yet, only selectable!
            self.assertEqual(json.loads(s.conn.execute("SELECT capabilities_json FROM v6_goals WHERE run_id=?", (rid2,)).fetchone()[0]), {})

            # Negative control: mismatched pending_bindings digest is STILL rejected!
            bad_spec = {
                "op": "add_node",
                "capability": series.METHOD,
                "parameters": {},
                "recipe_decision": {"recipe": card["reference"], "digest": card["digest"], "step": "count"},
            }
            with self.assertRaises(ScopeDenied):
                v6_recipes.decision_for(
                    s.conn,
                    bad_spec,
                    run_id=rid2,
                    pending_bindings={series.METHOD: {"descriptor": {"capability_version": series.METHOD, "portable_sha256": "0" * 64}}},
                )

            # Positive path: gx_instantiate_recipe -> gx_decide_revision (atomic select + recipe_decision) -> settle!
            preview = s.call(
                s.lead,
                v6_recipes.INSTANTIATE,
                dict(
                    recipe=card["reference"],
                    digest=card["digest"],
                    branch="local:check",
                    prefix="read",
                    inputs={"log": s.materials[0]},
                ),
                "preview-sel",
            )
            self.assertEqual(len(preview["ops"]), 1)
            self.assertIn("recipe_decision", preview["ops"][0])

            adopted2 = s.call(
                s.lead,
                v6_native.DECIDE,
                {
                    "decision": {
                        "rationale": "Adopt saved gauge recipe via atomic selection.",
                        "evidence_refs": [s.materials[0]],
                        "ops": [
                            {
                                **branch(),
                                "branch": "local:check",
                                "budget_limits": {"job_submissions": 1, "cpu_seconds": 60},
                            },
                            *preview["ops"],
                        ],
                    }
                },
                "adopt-sel",
            )
            self.assertEqual(adopted2["task_status"], "ACCEPTED")
            self.assertIn(series.METHOD, adopted2.get("atomic_selections", []))
            nid2 = adopted2["aliases"][preview["ops"][0]["node"]]
            settled2 = s.settle(nid2)
            self.assertEqual(settled2["status"], "SUCCEEDED")

    def test_12_codex_r01_four_state_entry_action_execution_parity(self):
        """Codex R01 P1 acceptance: auto-select, explicit-select, Run-disabled, and read-only subagent parity."""
        from gx_core.capabilities import registry as cap_registry, shipped

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "four_state"
            grid = Path(tmp) / "grid.json"
            grid.write_text(
                json.dumps(
                    {
                        "fixture_version": "1",
                        "synthetic": True,
                        "method_id": "fixture-grid",
                        "method_version": "1",
                        "candidates": [{"candidate_id": "c1", "x": 1}],
                    }
                ),
                encoding="utf-8",
            )
            # Obtain exact portable digest of fixture-grid@1 via a bootstrap query or shipped pin
            pin_digest = shipped.pin("fixture-grid@1")
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": [],
                    "capability_options": [{"method": "fixture-grid@1", "digest": pin_digest}],
                    "input_files": [{"path": str(grid), "role": "grid"}],
                },
            ) as s:
                # ---- State 1: Module with explicit method_choices=["fixture-grid@1"] (MUST explicit-select!) ----
                opened = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "module_id": "ad_hoc",
                        "module_version": "1",
                        "round": 1,
                        "focus": "Evaluate fixture-grid under explicit selection.",
                        "expected_delivery": "Report.",
                        "input_refs": [s.materials[0]],
                        "capabilities": [],
                        "method_choices": ["fixture-grid@1"],
                        "tools": [
                            "gx_task_context",
                            "gx_query_catalog",
                            "gx_read_artifact",
                            "gx_decide_revision",
                            "gx_select_capability",
                            "gx_submit_module_report",
                        ],
                        "sub_budget": {"api_calls": 4, "worker_tasks": 4, "job_submissions": 2, "cpu_seconds": 120},
                        "operation_key": "mod-explicit-choice",
                    },
                    "open-mod-explicit",
                )
                mod = s.bind(opened["task_id"])
                mlist = s.call(mod, v62_native.QUERY, {"kind": "method", "query": "fixture-grid", "limit": 20}, "mod-q-list")
                mitem = next(r for r in mlist["items"] if r["reference"] == "fixture-grid@1")
                mdetail = s.call(mod, v62_native.QUERY, {"kind": "method", "reference": "fixture-grid@1"}, "mod-q-detail")
                self.assertEqual(mitem["entry_action"], mdetail["entry_action"])
                ea = mdetail["entry_action"]
                self.assertTrue(ea["callable"])
                self.assertEqual(ea["action"], "select_capability_first")
                self.assertEqual(ea["entry_tool"], "gx_select_capability")
                self.assertNotIn("atomic_select_via", ea)
                self.assertEqual(mdetail["dispatch_preview"]["explicit_refusal_reason"], "outside_scope")

                # Execute the card's recommended first step (gx_select_capability), then re-query & submit add_node!
                sel_res = s.call(mod, ea["entry_tool"], ea["exact_target"], "mod-sel-enable")
                self.assertIn("fixture-grid@1", sel_res["active"])

                mdetail2 = s.call(mod, v62_native.QUERY, {"kind": "method", "reference": "fixture-grid@1"}, "mod-q-detail-after")
                ea2 = mdetail2["entry_action"]
                self.assertTrue(ea2["callable"])
                self.assertEqual(ea2["action"], "execute")
                self.assertEqual(ea2["entry_tool"], "gx_decide_revision")
                mod_dec = s.call(
                    mod,
                    ea2["entry_tool"],
                    {
                        "decision": {
                            "rationale": "Run fixture-grid after explicit selection.",
                            "evidence_refs": [s.materials[0]],
                            "ops": [
                                {
                                    **ea2["exact_target"],
                                    "inputs": [{"role": "grid", "ref": s.materials[0]}],
                                    "parameters": {"operation": "direct"},
                                    "question": "Evaluate grid c1.",
                                }
                            ],
                        }
                    },
                    "mod-add-node",
                )
                self.assertEqual(mod_dec["task_status"], "ACCEPTED")

                # ---- State 2: Read-only native subagent on Run Lead (cannot select or decide!) ----
                parent = s.roots._binding(s.lead.thread)
                with store.transaction(s.conn):
                    s.conn.execute(
                        "INSERT INTO p0_native_child_meters(child_id,run_id,root_id,parent_id,owner_turn,"
                        "metadata_verified) VALUES(?,?,?,?,?,1)",
                        ("child-4st", s.run_id, s.lead.thread, s.lead.thread, s.lead.turn),
                    )
                s.roots._child_turns["child-4st"] = "child-turn"
                ro_detail = s.roots._call(
                    {
                        "threadId": "child-4st",
                        "turnId": "child-turn",
                        "callId": "ro-q-grid",
                        "tool": "gx_query_catalog",
                        "arguments": {"kind": "method", "reference": "fixture-grid@1"},
                    },
                    pool_id=s.roots._pool_for_row(parent),
                )
                self.assertFalse(ro_detail["entry_action"]["callable"])
                self.assertEqual(ro_detail["entry_action"]["action"], "read_only")
                self.assertEqual(ro_detail["entry_action"]["reason"], "tool_not_bound")

                # ---- State 3: Run Lead with auto-selectable fixture-grid@1 -> direct single-step add_node! ----
                l_list = s.call(s.lead, v62_native.QUERY, {"kind": "method", "query": "fixture-grid", "limit": 20}, "lead-q-list")
                l_item = next(r for r in l_list["items"] if r["reference"] == "fixture-grid@1")
                l_detail = s.call(s.lead, v62_native.QUERY, {"kind": "method", "reference": "fixture-grid@1"}, "lead-q-detail")
                self.assertEqual(l_item["entry_action"], l_detail["entry_action"])
                l_ea = l_detail["entry_action"]
                self.assertTrue(l_ea["callable"])
                self.assertEqual(l_ea["action"], "select_then_execute")
                self.assertEqual(l_ea["entry_tool"], "gx_decide_revision")
                self.assertEqual(l_ea["atomic_select_via"], "gx_decide_revision")

                # ---- State 4: Run Lead explicitly disables fixture-grid@1 -> unavailable/explicitly_disabled! ----
                # First enable then disable so capability_views records explicit disable event.
                rev0 = l_detail["capability_revision"]
                s.call(s.lead, "gx_select_capability", {"method": "fixture-grid@1", "action": "enable", "revision": rev0}, "lead-en")
                s.call(s.lead, "gx_select_capability", {"method": "fixture-grid@1", "action": "disable", "revision": rev0 + 1}, "lead-dis")
                dis_list = s.call(s.lead, v62_native.QUERY, {"kind": "method", "query": "fixture-grid", "limit": 20}, "lead-q-dis-list")
                dis_item = next(r for r in dis_list["items"] if r["reference"] == "fixture-grid@1")
                dis_detail = s.call(s.lead, v62_native.QUERY, {"kind": "method", "reference": "fixture-grid@1"}, "lead-q-dis-detail")
                self.assertEqual(dis_item["entry_action"], dis_detail["entry_action"])
                self.assertFalse(dis_detail["entry_action"]["callable"])
                self.assertEqual(dis_detail["entry_action"]["action"], "unavailable")
                self.assertEqual(dis_detail["entry_action"]["reason"], "explicitly_disabled")
                self.assertEqual(dis_detail["dispatch_preview"]["explicit_refusal_reason"], "explicitly_disabled")

                rev_before = capability_views.current(s.conn, s.run_id)["revision"]
                with self.assertRaises(ScopeDenied):
                    s.call(
                        s.lead,
                        "gx_decide_revision",
                        {
                            "decision": {
                                "rationale": "Try disabled method.",
                                "evidence_refs": [s.materials[0]],
                                "ops": [
                                    {
                                        "op": "add_node",
                                        "capability": "fixture-grid@1",
                                        "inputs": [{"role": "grid", "ref": s.materials[0]}],
                                        "parameters": {"operation": "direct"},
                                        "question": "Should be rejected.",
                                    }
                                ],
                            }
                        },
                        "lead-try-disabled",
                    )
                self.assertEqual(capability_views.current(s.conn, s.run_id)["revision"], rev_before)

                # Confirm a fresh Run Lead with selectable fixture-grid@1 can still execute directly in 1 step!
            work2 = Path(tmp) / "four_state_direct"
            with ResearchStudy(
                work2,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": [],
                    "capability_options": [{"method": "fixture-grid@1", "digest": pin_digest}],
                    "input_files": [{"path": str(grid), "role": "grid"}],
                },
            ) as s2:
                d2 = s2.call(s2.lead, v62_native.QUERY, {"kind": "method", "reference": "fixture-grid@1"}, "s2-q")
                ea = d2["entry_action"]
                self.assertEqual(ea["action"], "select_then_execute")
                accepted = s2.call(
                    s2.lead,
                    ea["entry_tool"],
                    {
                        "decision": {
                            "rationale": "Single-step atomic selection from entry_action.",
                            "evidence_refs": [s2.materials[0]],
                            "ops": [
                                {
                                    **ea["exact_target"],
                                    "inputs": [{"role": "grid", "ref": s2.materials[0]}],
                                    "parameters": {"operation": "direct"},
                                    "question": "Run c1.",
                                }
                            ],
                        }
                    },
                    "s2-direct-add",
                )
                self.assertEqual(accepted["task_status"], "ACCEPTED")
                self.assertIn("fixture-grid@1", accepted.get("atomic_selections", []))

    def test_13_codex_r01_module_continuation_hierarchy_and_release_isolation(self):
        """Codex R01 §2: Unreleased L2 ordinary consultation never leaks into Run Lead's predecessor_instance_ids."""
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "mod_cont_iso"
            note = Path(tmp) / "note.md"
            note.write_text("# Note\nHierarchy isolation control.\n", encoding="utf-8")
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "input_files": [{"path": str(note), "role": "material"}],
                },
            ) as s:
                # 1) Run Lead opens L1 Stage Lead (ad_hoc@1)
                l1_open = s.call(
                    s.lead,
                    "gx_open_module",
                    {
                        "question": "Lead stage 1 investigation.",
                        "expected_output": "Stage 1 report.",
                        "input_refs": [s.materials[0]],
                        "sub_budget": {"api_calls": 6, "worker_tasks": 4, "tokens": 20000},
                        "operation_key": "l1-stage",
                    },
                    "open-l1",
                )
                l1_mid = l1_open["module_instance_id"]
                l1 = s.bind(l1_open["task_id"])

                # 2) L1 opens L2 ordinary consultation child (ad_hoc@1) and L2 completes its report
                l2_open = s.call(
                    l1,
                    "gx_open_module",
                    {
                        "question": "Check detail in note.",
                        "expected_output": "Short consultation answer.",
                        "input_refs": [s.materials[0]],
                        "consultation_kind": "consultation",
                        "operation_key": "l2-consult",
                    },
                    "open-l2",
                )
                l2_mid = l2_open["module_instance_id"]
                l2 = s.bind(l2_open["task_id"])
                s.call(l2, "gx_read_source", {"source_ref": s.materials[0], "segment_id": "p1"}, "l2-read")
                s.report(l2, s.materials[0], key="l2-rep")

                # Confirm v62_reports.released_rows() is still empty for Run Lead!
                self.assertEqual(v62_reports.released_rows(s.conn, s.run_id, None), [])

                # Run Lead's catalog MUST see L1 as open, and MUST NOT leak L2 in open or predecessor IDs!
                lead_mod = s.call(s.lead, v62_native.QUERY, {"kind": "module", "reference": "ad_hoc@1"}, "lead-q-adhoc")
                self.assertEqual(lead_mod["entry_action"].get("open_instance_ids"), [l1_mid])
                self.assertNotIn("predecessor_instance_ids", lead_mod["entry_action"])
                self.assertNotIn(l2_mid, json.dumps(lead_mod["entry_action"]))

                # Direct L1 parent sees its own finalized L2 consultation child as prior_completed_instances
                # (NOT open_successor_with_predecessor, since L1->L2 skips automated predecessor_handoff)!
                l1_mod = s.call(l1, v62_native.QUERY, {"kind": "module", "reference": "ad_hoc@1"}, "l1-q-adhoc")
                self.assertEqual(l1_mod["entry_action"].get("continuation"), "prior_completed_instances")
                self.assertEqual(l1_mod["entry_action"].get("completed_instance_ids"), [l2_mid])
                self.assertNotIn("predecessor_instance_ids", l1_mod["entry_action"])
                self.assertNotIn(l1_mid, l1_mod["entry_action"].get("open_instance_ids", []))

                # Positive control: complete L1, advance Run Lead to Turn 2 (report released to Run Lead) ->
                # L1 NOW appears in Run Lead's predecessor_instance_ids, while L2 STILL stays excluded!
                s.call(l1, "gx_read_source", {"source_ref": s.materials[0], "segment_id": "p1"}, "l1-read")
                s.call(s.lead, v6_native.DECIDE, {"decision": draft()}, "lead-wait-l1")
                s.report(l1, s.materials[0], key="l1-rep")
                lead2 = s.next_actor("run")
                lead2_mod = s.call(lead2, v62_native.QUERY, {"kind": "module", "reference": "ad_hoc@1"}, "lead2-q-adhoc")
                self.assertEqual(lead2_mod["entry_action"].get("continuation"), "open_successor_with_predecessor")
                self.assertEqual(lead2_mod["entry_action"].get("predecessor_instance_ids"), [l1_mid])
                self.assertNotIn(l2_mid, lead2_mod["entry_action"].get("predecessor_instance_ids", []))


if __name__ == "__main__":
    unittest.main()
