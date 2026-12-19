"""Regression tests for family-representative catalog/brief discovery, query contract filters, and compact lists."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.p0 import (
    capability_summary,
    capability_views,
    catalog_facts,
    catalog_index,
    research,
    v62_catalog,
    v62_native,
    version_routing,
)
from gx_core.persistence import store
from tests.frozen_method_fixture import frozen_options
from tests.test_wave2_brain_autonomy import _open_wave25_study


class DiscoveryFamilyRoutingTests(unittest.TestCase):
    def _open_gabarap_run(self, *, past=()):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        goal_text = (
            "请为 GABARAP 受体用 PDB 9HGD 的 A 链，位点选 K46 K48 Y49 L50 F60 L63 所在的 LIR 结合槽，"
            "设计一小批全新首尾酰胺大环肽，给出预测结合位点与界面指标。"
        )
        grant = None
        if past:
            grant = state / "saved-grant.json"
            grant.write_text(json.dumps({
                "capability_options": frozen_options(*past),
                "capability_collections": ["macrocycle_design", "fold_orthogonal"],
            }))
        args = SimpleNamespace(
            command="research",
            state=state,
            run_key="discovery-gabarap-ut",
            run_id=None,
            goal=goal_text,
            goal_file=None,
            goal_config=grant,
            research_effort="medium",
            capability=None,
            input=None,
            timeout=0,
        )
        with patch.dict(os.environ, {"GX_CODEX_OFFLINE": "1"}):
            started = research.execute(args, state)
        run_id = started["run_id"]
        conn = self.enterContext(closing(store.open_store(state / "gx.db")))
        inputs = v62_catalog._inputs(conn, run_id)
        brief = {
            "run_id": run_id,
            "scope": "run",
            "goal": goal_text,
            "question": goal_text,
            "catalog_discovery": {"question": goal_text},
        }
        return conn, run_id, brief, inputs

    def test_01_opening_brief_deduplicates_families_and_picks_playbook_2_2_0(self):
        conn, run_id, brief, inputs = self._open_gabarap_run()
        summary = capability_summary.build_summary(conn, run_id, brief, inputs, scope="run")

        skill_refs = [item["ref"] for item in summary["top_skills"]]
        pb_refs = [ref for ref in skill_refs if ref.startswith("macrocycle-design-playbook@")]
        self.assertEqual(pb_refs, ["macrocycle-design-playbook@2.3.0"], f"Unexpected top_skills={skill_refs}")
        self.assertEqual(skill_refs[0], "macrocycle-design-playbook@2.3.0")

        method_refs = [item["ref"] for item in summary["top_ready_methods"]]
        method_families = [ref.rpartition("@")[0] if "@" in ref else ref for ref in method_refs]
        self.assertEqual(len(method_families), len(set(method_families)), f"Duplicate families in {method_refs}")
        self.assertNotIn("macrocycle-stage1-filter@5", method_refs)
        self.assertNotIn("protenix-macrocycle-cofold-eval@1", method_refs)
        # Total authorized count stays computed from the full authorized set, not collapsed families.
        self.assertGreater(summary["counts"]["authorized"], len(method_refs))

    def test_02_v62_catalog_accepts_all_declared_taxonomy_filters_and_rejects_unknown_keys(self):
        conn, run_id, brief, _ = self._open_gabarap_run()

        for args in (
            {"kind": "all", "object_tag": "cyclic_peptide", "limit": 40},
            {"kind": "all", "view": "evaluation", "limit": 20},
            {"kind": "all", "taxonomy_domain": "protein_engineering", "limit": 20},
            {
                "kind": "all",
                "taxonomy_domain": "protein_engineering",
                "taxonomy_activity": "structure_evaluation",
                "taxonomy_task": "macrocycle_cofold_validation",
                "limit": 20,
            },
        ):
            res = v62_catalog.query(conn, run_id, brief, args)
            self.assertGreater(res["total"], 0, f"Expected matches for {args}")
            self.assertTrue(res["items"], f"Expected items for {args}")

        with self.assertRaises(SchemaInvalid):
            v62_catalog.query(conn, run_id, brief, {"kind": "all", "object_tag": 123})
        with self.assertRaises(SchemaInvalid) as cm_extra:
            v62_catalog.query(conn, run_id, brief, {"kind": "all", "undeclared_extra": "x"})
        self.assertEqual(cm_extra.exception.details.get("field"), "undeclared_extra")
        allowed = cm_extra.exception.details.get("allowed_keys")
        self.assertIsInstance(allowed, list)
        self.assertTrue(allowed)
        self.assertIn("kind", allowed)
        self.assertIn("query", allowed)
        self.assertNotIn("undeclared_extra", allowed)

    def test_03_broad_queries_return_compact_family_representatives_and_complete_pagination(self):
        conn, run_id, brief, _ = self._open_gabarap_run()
        expected_four = {
            "macrocycle-boltz2-cofold-eval@9",
            version_routing.family_declaration("macrocycle-stage1-filter")["verified_default"],
            "macrocycle-target-prep@7",
            "macrocycle-design-playbook@2.3.0",
        }

        q_obj = v62_catalog.query(
            conn,
            run_id,
            brief,
            {
                "query": "GABARAP LIR pocket head-to-tail cyclic peptide macrocycle design target specification complex prediction interface evaluation",
                "kind": "all",
                "limit": 40,
                "object_tag": "cyclic_peptide",
            },
        )
        obj_refs = [it["reference"] for it in q_obj["items"]]
        self.assertTrue(expected_four.issubset(set(obj_refs)), f"Missing from object_tag query: {expected_four - set(obj_refs)}")
        self.assertEqual(len(obj_refs), q_obj["total"])
        self.assertIsNone(q_obj["next_offset"])

        q_broad = v62_catalog.query(conn, run_id, brief, {"query": "macrocycle design", "limit": 30})
        broad_refs = [it["reference"] for it in q_broad["items"]]
        self.assertTrue(expected_four.issubset(set(broad_refs)), f"Missing from broad query: {expected_four - set(broad_refs)}")
        # No duplicate (kind, family) in page and pagination covers exact total with zero duplicates.
        seen_fams = set()
        offset = 0
        all_paged_refs = []
        while offset is not None:
            page = v62_catalog.query(conn, run_id, brief, {"query": "macrocycle design", "offset": offset, "limit": 20})
            for it in page["items"]:
                fkey = (it["kind"], it["reference"].rpartition("@")[0] if "@" in it["reference"] else it["reference"])
                self.assertNotIn(fkey, seen_fams, f"Duplicate family {fkey} across pages")
                seen_fams.add(fkey)
                all_paged_refs.append(it["reference"])
                # Compact list retains reader-required match_reason & per-page capability_facts
                # while omitting heavy single-card spec/prose fields.
                self.assertIn("match_reason", it)
                self.assertTrue(it["match_reason"])
                if it["kind"] == "method" or it.get("status") == "reference_only":
                    self.assertIn("capability_facts", it)
                    self.assertIn("installed", it["capability_facts"])
                self.assertNotIn("taxonomy_paths", it)
                self.assertNotIn("input_slot_specs", it)
                self.assertNotIn("input_coverage", it)
            offset = page["next_offset"]
        self.assertEqual(len(all_paged_refs), q_broad["total"])

        # Exact single-card lookup retains full detail fields (with bound Run Lead tools).
        detail = v62_catalog.query(
            conn, run_id, brief, {"reference": "macrocycle-boltz2-cofold-eval@9"},
            available_tools={"gx_query_catalog", "gx_decide_revision", "gx_select_capability"},
        )
        self.assertEqual(detail["reference"], "macrocycle-boltz2-cofold-eval@9")
        self.assertEqual(detail["version_status"], "verified_default")
        self.assertIn("input_coverage", detail)
        self.assertIn("input_slot_specs", detail)
        self.assertIn("taxonomy_paths", detail)
        self.assertIn("capability_facts", detail)
        self.assertIn("dispatch_example", detail)

    def test_new_run_can_read_a_retired_card_and_select_its_registered_successor(self):
        conn, run_id, brief, inputs = self._open_gabarap_run()
        retired = "macrocycle-boltz2-cofold-eval@4"
        current = "macrocycle-boltz2-cofold-eval@9"
        grants = capability_views.goal_options(inputs)
        self.assertNotIn(retired, grants)
        self.assertIn(current, grants)
        card = v62_catalog.query(conn, run_id, brief, {"reference": retired})
        self.assertEqual((card["status"], card["verified_default_version"], card["verified_default_status"]),
                         ("catalog_only", current, "selectable"))
        self.assertFalse(card["execution_granted"])

    def test_statistics_replacement_is_available_in_both_original_collections(self):
        for name in ("macrocycle_design", "protein_design"):
            with self.subTest(collection=name):
                options = capability_views.freeze_scope({"capability_collections": [name]})["capability_options"]
                refs = {row["method"] for row in options}
                self.assertIn("eval-protein-binder-standard@5", refs)
                self.assertNotIn("eval-protein-binder-standard@4", refs)
                self.assertNotIn("eval-protein-binder-standard@3", refs)

    def test_retired_fallback_displays_according_to_the_current_grant(self):
        ref = "macrocycle-boltz2-cofold-eval@5"
        for saved, scope_status, version_status in (
            ((), "catalog_only", "superseded"),
            ((ref,), "selectable", "verified_fallback"),
        ):
            with self.subTest(saved=saved):
                conn, run_id, brief, _ = self._open_gabarap_run(past=saved)
                card = v62_catalog.query(conn, run_id, brief, {"reference": ref})
                self.assertEqual((card["status"], card["version_status"]), (scope_status, version_status))
                self.assertEqual(card["verified_default_version"], "macrocycle-boltz2-cofold-eval@9")

    def test_missing_default_does_not_reintroduce_retired_fallbacks(self):
        cases = {
            "macrocycle-stage1-filter": (6,),
            "glycosidase-activity-review": (3, 4, 5, 6),
            "enzyme-epistasis-review": (1, 2, 3),
            "eval-enzyme-holo": (1,),
            "eval-macrocycle-orthogonal-consensus": (2,),
            "eval-macrocycle-interface-developability": (1, 2, 4, 5),
        }
        scope = capability_views.freeze_scope({
            "capability_collections": ["macrocycle_design", "enzyme_activity", "enzyme_stability", "protein_design"],
        })
        fresh = {row["method"] for row in scope["capability_options"]}
        old_refs = [f"{family}@{version}" for family, versions in cases.items() for version in versions]
        saved_scope = capability_views.freeze_scope({
            "capability_collections": [], "capability_options": frozen_options(*old_refs),
        })
        saved = dict(enabled=set(), disabled=set(), is_banned=lambda _: False,
                     selectable={row["method"] for row in saved_scope["capability_options"]})
        for family, versions in cases.items():
            current = version_routing.family_declaration(family)["verified_default"]
            retired = {f"{family}@{version}" for version in versions}
            with self.subTest(family=family):
                self.assertIn(current, fresh)
                self.assertFalse(fresh & retired)
                available = dict(enabled=set(), selectable=fresh - {current}, disabled={current}, is_banned=lambda _: False)
                for formal in (True, False):
                    resolved, choices, _, _ = version_routing.resolve_with_receipt(
                        family, available, flag_overrides={"enable_formal_version_routing": formal})
                    self.assertNotIn(resolved, retired)
                    self.assertFalse(set(choices) & retired)
                resolved, _, _, _ = version_routing.resolve_with_receipt(
                    family, saved, flag_overrides={"enable_formal_version_routing": True})
                self.assertEqual(resolved, f"{family}@{versions[-1]}")

    def test_registered_cofold_cards_show_the_input_forms_their_workers_accept(self):
        from gx_core.capabilities import shipped
        from gx_core.plugins import goal
        for ref in ("macrocycle-boltz2-cofold-eval@8", "af2-macrocycle-cofold-eval@5"):
            with self.subTest(ref=ref):
                card = next(row for row in catalog_index.installed_methods(registered_only=True)
                            if row["capability_version"] == ref)
                slots = card["input_slot_specs"]
                self.assertEqual([s["role"] for s in slots if s["required"]], ["structure", "target_spec"])
                roles = [s["role"] for s in slots]
                self.assertEqual(roles[2:], ["evaluation_criteria", "parent_cohort"])
                package, declaration = goal._discover([ref], [card["provider"]])[ref]
                defaults = shipped._package_bundle(package, declaration)["manifest"]["parameter_defaults"]
                method = package.contributions.goal_methods[ref]
                for count in (2, 3, 4):
                    values = roles[:count]
                    method.validate(None, ref, values, defaults, producers=[])
                    bound, _ = method.bind(None, ref, values, defaults)
                    self.assertEqual([bound[name] for name in values], values)
                    self.assertEqual(set(bound), set(values))

    def test_04_exact_legacy_lookup_reports_verified_default_and_preserves_explicit_pin(self):
        conn, run_id, brief, _ = self._open_gabarap_run(
            past=("macrocycle-boltz2-cofold-eval@4", "macrocycle-stage1-filter@5"))

        detail_v4 = v62_catalog.query(conn, run_id, brief, {"reference": "macrocycle-boltz2-cofold-eval@4"})
        self.assertEqual(detail_v4["reference"], "macrocycle-boltz2-cofold-eval@4")
        self.assertEqual(detail_v4["provider"], "org.gx.macrocycle-cofold-eval@1.2.1")
        self.assertEqual(detail_v4["status"], "selectable")
        self.assertEqual(detail_v4["version_status"], "superseded")
        self.assertEqual(detail_v4["verified_default_version"], "macrocycle-boltz2-cofold-eval@9")
        self.assertEqual(detail_v4["verified_default_status"], "selectable")

        # Exact version string passed via `query=` is preserved verbatim, not collapsed away.
        exact_q = v62_catalog.query(conn, run_id, brief, {"query": "macrocycle-boltz2-cofold-eval@4", "limit": 5})
        self.assertEqual(exact_q["items"][0]["reference"], "macrocycle-boltz2-cofold-eval@4")
        self.assertEqual(exact_q["items"][0]["verified_default_version"], "macrocycle-boltz2-cofold-eval@9")

        # Quarantined version lookup exposes quarantined status + verified default.
        detail_s1_v5 = v62_catalog.query(conn, run_id, brief, {"reference": "macrocycle-stage1-filter@5"})
        self.assertEqual(detail_s1_v5["version_status"], "quarantined")
        self.assertEqual(detail_s1_v5["verified_default_version"],
                         version_routing.family_declaration("macrocycle-stage1-filter")["verified_default"])
        self.assertEqual(detail_s1_v5["verified_default_status"], "selectable")

        # Explicit @4 pin stays executable via version_routing (no added runtime restrictions).
        scope_info = {
            "enabled": set(),
            "selectable": {"macrocycle-boltz2-cofold-eval@4", "macrocycle-boltz2-cofold-eval@7"},
            "disabled": set(),
            "is_banned": lambda _c: False,
        }
        resolved, _, refusal, rec = version_routing.resolve_with_receipt(
            "macrocycle-boltz2-cofold-eval@4", scope_info, conn=conn, run_id=run_id
        )
        self.assertEqual(resolved, "macrocycle-boltz2-cofold-eval@4")
        self.assertIsNone(refusal)
        self.assertEqual(rec["resolution_source"], "explicit_pin")

        # Paired undeclared multi-version family (af3-fold): broad search shows highest applicable @3
        # as the single family representative, while single-card lookup of @1 MUST NOT fabricate a
        # default or superseded claim when authoritative version_routing returns selection_required.
        af3_list = v62_catalog.query(conn, run_id, brief, {"kind": "method", "query": "af3-fold", "limit": 10})
        af3_refs = [it["reference"] for it in af3_list["items"] if it["reference"].startswith("af3-fold@")]
        self.assertEqual(af3_refs, ["af3-fold@3"])
        af3_v1 = v62_catalog.query(conn, run_id, brief, {"kind": "method", "reference": "af3-fold@1"})
        self.assertNotIn("version_status", af3_v1)
        self.assertNotIn("family_default_version", af3_v1)
        self.assertNotIn("verified_default_version", af3_v1)
        af3_scope = {
            "enabled": set(),
            "selectable": {"af3-fold@1", "af3-fold@3"},
            "disabled": set(),
            "is_banned": lambda _c: False,
        }
        af3_resolved, _, af3_refusal, _ = version_routing.resolve_with_receipt(
            "af3-fold", af3_scope, conn=conn, run_id=run_id
        )
        self.assertIsNone(af3_resolved)
        self.assertEqual(af3_refusal, "selection_required")

    def test_05_module_scope_with_only_v4_selectable_keeps_v4_usable_and_marks_v7_catalog_only(self):
        study = _open_wave25_study(self, extra_spec={
            "capability_collections": ["macrocycle_design", "fold_orthogonal"],
            "capability_options": frozen_options("macrocycle-boltz2-cofold-eval@4"),
        })
        # Open an ad-hoc module whose method_choices authorize ONLY boltz2@4 (reproducing R1 scope).
        mats = study.brief(study.lead).get("materials") or []
        in_refs = [m["artifact_ref"] for m in mats[:1] if isinstance(m, dict) and m.get("artifact_ref")]
        opened = study.call(
            study.lead,
            "gx_open_module",
            {
                "module_id": "ad_hoc",
                "module_version": "1",
                "researcher": "macrocycle_stage_lead",
                "input_refs": in_refs,
                "question": "Check R1-scoped catalog behavior when only @4 is authorized.",
                "expected_output": "Report",
                "method_choices": ["macrocycle-boltz2-cofold-eval@4"],
                "operation_key": "ut-r1-v4-only",
            },
            "open-r1-v4",
        )
        sub_actor = study.next_actor(opened["scope"])
        # Broad search in R1 scope picks usable @4 (selectable) while pointing to @7 as catalog_only!
        broad = study.call(
            sub_actor,
            v62_native.QUERY,
            {"kind": "method", "query": "boltz2 macrocycle cofold", "limit": 10},
            "r1-broad",
        )
        b2 = next(it for it in broad["items"] if it["reference"].startswith("macrocycle-boltz2-cofold-eval@"))
        self.assertEqual(b2["reference"], "macrocycle-boltz2-cofold-eval@4")
        self.assertEqual(b2["status"], "selectable")
        self.assertEqual(b2["version_status"], "superseded")
        self.assertEqual(b2["verified_default_version"], "macrocycle-boltz2-cofold-eval@9")
        self.assertEqual(b2["verified_default_status"], "catalog_only")

        # Exact lookup of @9 in R1 scope still shows status=catalog_only.
        exact_v9 = study.call(
            sub_actor,
            v62_native.QUERY,
            {"kind": "method", "reference": "macrocycle-boltz2-cofold-eval@9"},
            "r1-v9-detail",
        )
        self.assertEqual(exact_v9["status"], "catalog_only")
        self.assertEqual(exact_v9["version_status"], "verified_default")

        # Formal gx_query_catalog tool call with object_tag works end-to-end through native dispatch!
        native_tag = study.call(
            study.lead,
            v62_native.QUERY,
            {"kind": "all", "object_tag": "cyclic_peptide", "limit": 40},
            "lead-native-objtag",
        )
        refs = {it["reference"] for it in native_tag["items"]}
        self.assertIn("macrocycle-boltz2-cofold-eval@9", refs)
        self.assertIn("macrocycle-design-playbook@2.3.0", refs)

    def test_06_fallback_selected_when_verified_default_unavailable_in_scope(self):
        conn, run_id, brief, inputs = self._open_gabarap_run(past=("macrocycle-boltz2-cofold-eval@7",))
        # Simulate @9 missing from installed snapshot: @8 fallback wins,
        # and verified_default_status truthfully reports "unavailable".
        orig_methods = catalog_index.installed_methods(registered_only=False)
        without_v9 = tuple(m for m in orig_methods if m.get("capability_version") != "macrocycle-boltz2-cofold-eval@9")
        with patch.object(catalog_index, "installed_methods", return_value=without_v9):
            res = v62_catalog.query(conn, run_id, brief, {"kind": "method", "query": "boltz2 macrocycle cofold", "limit": 10})
        b2 = next(it for it in res["items"] if it["reference"].startswith("macrocycle-boltz2-cofold-eval@"))
        self.assertEqual(b2["reference"], "macrocycle-boltz2-cofold-eval@8")
        self.assertEqual(b2["version_status"], "verified_fallback")
        self.assertEqual(b2["verified_default_version"], "macrocycle-boltz2-cofold-eval@9")
        self.assertEqual(b2["verified_default_status"], "unavailable")

    def _open_enzyme_run(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        goal_text = (
            "从“海藻糖水解生成葡萄糖”这个反应出发，自主寻找一种能催化它的面包酵母酶，"
            "设计并比较几个单点变体，推荐一个最值得实验验证、可能在高温下持续催化的候选。"
        )
        cfg_path = state / "goal_config.json"
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(
            json.dumps({"feature_flags": {"enable_formal_version_routing": True}}),
            encoding="utf-8",
        )
        args = SimpleNamespace(
            command="research",
            state=state,
            run_key="discovery-enzyme-ut",
            run_id=None,
            goal=goal_text,
            goal_file=None,
            goal_config=cfg_path,
            research_effort="medium",
            capability=None,
            input=None,
            timeout=0,
        )
        with patch.dict(os.environ, {"GX_CODEX_OFFLINE": "1"}):
            started = research.execute(args, state)
        run_id = started["run_id"]
        conn = self.enterContext(closing(store.open_store(state / "gx.db")))
        inputs = v62_catalog._inputs(conn, run_id)
        brief = {
            "run_id": run_id,
            "scope": "run",
            "goal": goal_text,
            "question": goal_text,
            "materials": [],
            "catalog_discovery": {"question": goal_text},
        }
        return conn, run_id, brief, inputs, goal_text

    def test_07_enzyme_chinese_goal_brief_and_query_preserve_domain_aliases(self):
        conn, run_id, brief, inputs, goal_text = self._open_enzyme_run()

        # Opening Brief must match raw Chinese clauses before family representative selection
        # and score with _match_score so domain methods appear without being crowded out by macrocycle cards.
        summary = capability_summary.build_summary(conn, run_id, brief, inputs, scope="run")
        self.assertLessEqual(capability_summary._byte_size(summary), capability_summary.MAX_SUMMARY_BYTES)
        method_refs = [item["ref"] for item in summary["top_ready_methods"]]
        self.assertIn("yeast-reaction-index@3", method_refs, f"Unexpected top_ready_methods={method_refs}")
        self.assertIn("trehalase-assay-materials@1", method_refs, f"Unexpected top_ready_methods={method_refs}")
        if "rfd4-macrocycle-design@1" in method_refs:
            self.assertLess(method_refs.index("yeast-reaction-index@3"), method_refs.index("rfd4-macrocycle-design@1"))
            self.assertLess(method_refs.index("trehalase-assay-materials@1"), method_refs.index("rfd4-macrocycle-design@1"))

        skill_refs = [item["ref"] for item in summary["top_skills"]]
        self.assertIn("enzyme-discovery-design-playbook@1.0.0", skill_refs, f"Unexpected top_skills={skill_refs}")
        pb_refs = [ref for ref in skill_refs if ref.startswith("macrocycle-design-playbook@")]
        self.assertLessEqual(len(pb_refs), 1)

        # Formal catalog query with the full Chinese enzyme goal hits yeast-reaction-index@3 (1 slot)
        # and trehalase methods (superseded @2 is retired in archived_methods under single-source gx.site_access/2).
        res = v62_catalog.query(conn, run_id, brief, {"kind": "method", "query": goal_text, "limit": 15})
        refs = [item["reference"] for item in res["items"]]
        self.assertEqual([r for r in refs if r.startswith("yeast-reaction-index@")], ["yeast-reaction-index@3"])
        self.assertIn("trehalase-assay-materials@1", refs)
        self.assertIn("trehalase-parent-prepare@2", refs)

        # Bilingual exact-alias consistency on undeclared family: both EN "lactose" and ZH "乳糖"
        # resolve to yeast-archive-lookup@2 with capability_facts and match_reason intact.
        for term in ("lactose", "乳糖"):
            with self.subTest(bilingual_alias=term):
                b_res = v62_catalog.query(conn, run_id, brief, {"kind": "all", "query": term, "limit": 5})
                hit = next((it for it in b_res["items"] if it["reference"] == "yeast-archive-lookup@2"), None)
                self.assertIsNotNone(hit, f"Expected yeast-archive-lookup@2 for {term!r}, got {[i['reference'] for i in b_res['items']]}")
                self.assertTrue(hit["capability_facts"]["installed"])
                self.assertTrue(hit["match_reason"])

        # Formal object_tag=enzyme query succeeds and returns deduplicated families.
        tag_res = v62_catalog.query(conn, run_id, brief, {"kind": "method", "object_tag": "enzyme", "limit": 40})
        self.assertGreater(tag_res["total"], 10)
        tag_fams = [it["reference"].split("@")[0] for it in tag_res["items"] if "@" in it["reference"]]
        self.assertEqual(len(tag_fams), len(set(tag_fams)))

        # Required outputs evidence contract stays intact on enzyme kinetic proxy queries.
        req_res = v62_catalog.query(
            conn,
            run_id,
            brief,
            {
                "kind": "method",
                "query": "catapro-activity@1",
                "required_outputs": ["n_scored", "paired_postheat_activity"],
                "limit": 5,
            },
        )
        catapro = next(it for it in req_res["items"] if it["reference"] == "catapro-activity@1")
        self.assertEqual(catapro["output_fit"], "partial_or_missing")
        self.assertEqual(catapro["required_outputs_missing"], ["paired_postheat_activity"])
        self.assertEqual(
            catapro["matching_output_evidence"]["n_scored"],
            [{"output": "report.json", "nature": "model_prediction", "source_roles": ["panel", "assay"]}],
        )

    def test_08_enzyme_three_family_matrix_historical_and_fresh_authorization(self):
        conn, run_id, brief, inputs, goal_text = self._open_enzyme_run()
        fresh_opts = capability_views.active_options(conn, run_id, inputs)
        fresh_scope = {
            "enabled": set(),
            "selectable": set(fresh_opts),
            "disabled": set(),
            "is_banned": lambda _c: False,
        }

        # Fresh authorization follows the same published default as dispatch.
        current = version_routing.family_declaration("glycosidase-activity-review")["verified_default"]
        h_fresh = v62_catalog.query(conn, run_id, brief, {"kind": "method", "query": "horizyn1-author-search", "limit": 10})
        self.assertEqual(
            [it["reference"] for it in h_fresh["items"] if it["reference"].startswith("horizyn1-author-search@")],
            ["horizyn1-author-search@3"],
        )

        g_fresh = v62_catalog.query(
            conn, run_id, brief, {"kind": "method", "query": "glycosidase-activity-review", "limit": 10}
        )
        self.assertEqual(
            [it["reference"] for it in g_fresh["items"] if it["reference"].startswith("glycosidase-activity-review@")],
            [current],
        )
        g4_detail = v62_catalog.query(conn, run_id, brief, {"kind": "method", "reference": "glycosidase-activity-review@4"})
        self.assertEqual((g4_detail["status"], g4_detail["version_status"]), ("catalog_only", "superseded"))
        self.assertEqual(g4_detail["verified_default_version"], current)

        # The current site grant can use the reaction index and inspect the retired activity review.
        r_yri, _, ref_yri, rec_yri = version_routing.resolve_with_receipt(
            "yeast-reaction-index", fresh_scope, conn=conn, run_id=run_id
        )
        self.assertEqual(r_yri, "yeast-reaction-index@3")
        self.assertIsNone(ref_yri)
        self.assertEqual(rec_yri["resolution_source"], "single_authorized_version")

        r_g4, _, ref_g4, _ = version_routing.resolve_with_receipt(
            "glycosidase-activity-review@4", fresh_scope, conn=conn, run_id=run_id
        )
        self.assertIsNone(r_g4)
        self.assertEqual(ref_g4, "outside_scope")

        # --- Historical (4ad2bfb-like) authorization: glycosidase only @1..@4, yeast-reaction-index @2/@3 ---
        hist_opts = {ref: option for ref, option in fresh_opts.items()
                     if ref != "yeast-reaction-index@1" and not ref.startswith("glycosidase-activity-review@")}
        historical_activities = frozen_options(*(f"glycosidase-activity-review@{v}" for v in (1, 2, 3, 4)), "yeast-reaction-index@2")
        hist_opts.update({pin["method"]: pin for pin in historical_activities})
        hist_scope = {
            "enabled": set(),
            "selectable": set(hist_opts),
            "disabled": set(),
            "is_banned": lambda _c: False,
        }
        r_g4, _, ref_g4, rec_g4 = version_routing.resolve_with_receipt(
            "glycosidase-activity-review@4", hist_scope, conn=conn, run_id=run_id
        )
        self.assertEqual(r_g4, "glycosidase-activity-review@4")
        self.assertIsNone(ref_g4)
        self.assertEqual(rec_g4["resolution_source"], "explicit_pin")
        with patch.object(capability_views, "active_options", return_value=hist_opts):
            h_hist = v62_catalog.query(conn, run_id, brief, {"kind": "method", "query": "horizyn1-author-search", "limit": 10})
            h_item = next(it for it in h_hist["items"] if it["reference"].startswith("horizyn1-author-search@"))
            self.assertEqual(h_item["reference"], "horizyn1-author-search@3")
            self.assertEqual(h_item["status"], "selectable")

            y_hist = v62_catalog.query(conn, run_id, brief, {"kind": "method", "query": goal_text, "limit": 15})
            y_items = [it for it in y_hist["items"] if it["reference"].startswith("yeast-reaction-index@")]
            self.assertEqual([(it["reference"], it["status"]) for it in y_items], [("yeast-reaction-index@3", "selectable")])
            y2_hist_detail = v62_catalog.query(conn, run_id, brief, {"kind": "method", "reference": "yeast-reaction-index@2"})
            self.assertEqual(y2_hist_detail["status"], "selectable")

            g_hist = v62_catalog.query(
                conn, run_id, brief, {"kind": "method", "query": "glycosidase-activity-review", "limit": 10}
            )
            g_item = next(it for it in g_hist["items"] if it["reference"].startswith("glycosidase-activity-review@"))
            self.assertEqual(g_item["reference"], "glycosidase-activity-review@4")
            self.assertEqual(g_item["status"], "selectable")

            current_hist = v62_catalog.query(conn, run_id, brief, {"kind": "method", "reference": current})
            self.assertEqual(current_hist["status"], "catalog_only")
            self.assertFalse(current_hist["execution_granted"])
            self.assertEqual(current_hist["version_status"], "verified_default")

        # Explicit @7 dispatch on historical scope fails outside_scope; bare family resolves in-scope @4.
        r_g7_h, _, ref_g7_h, _ = version_routing.resolve_with_receipt(
            "glycosidase-activity-review@7", hist_scope, conn=conn, run_id=run_id
        )
        self.assertIsNone(r_g7_h)
        self.assertEqual(ref_g7_h, "outside_scope")

        r_gbare_h, _, ref_gbare_h, _ = version_routing.resolve_with_receipt(
            "glycosidase-activity-review", hist_scope, conn=conn, run_id=run_id
        )
        self.assertEqual(r_gbare_h, "glycosidase-activity-review@4")
        self.assertIsNone(ref_gbare_h)

    def test_09_empty_overview_deduplicates_families_retains_readonly_statuses_and_paginates(self):
        conn, run_id, brief, inputs = self._open_gabarap_run()
        walked = []
        offset = 0
        first15 = []
        total = None
        while True:
            page = v62_catalog.query(conn, run_id, brief, {"kind": "all", "limit": 15, "offset": offset})
            if total is None:
                total = page["total"]
                first15 = [it["reference"] for it in page["items"]]
            walked.extend(page["items"])
            if page["next_offset"] is None:
                break
            offset = page["next_offset"]

        self.assertEqual(len(walked), total)
        # AF2 takes at most 1 slot in the opening page instead of 4 duplicate versions.
        af2_first15 = [ref for ref in first15 if ref.startswith("af2-macrocycle-cofold-eval@")]
        self.assertEqual(af2_first15, ["af2-macrocycle-cofold-eval@6"])

        # No versioned (kind, family, proposal_ref) appears with >1 distinct version across all pages.
        versions_by_family: dict[tuple[str, str, str], set[str]] = {}
        statuses: set[str] = set()
        for item in walked:
            statuses.add(str(item.get("status")))
            ref = item["reference"]
            if "@" in ref:
                key = (str(item.get("kind") or ""), ref.split("@", 1)[0], str(item.get("proposal_ref") or ""))
                versions_by_family.setdefault(key, set()).add(ref)
        duplicates = {k: v for k, v in versions_by_family.items() if len(v) > 1}
        self.assertEqual(duplicates, {}, f"Found duplicate versioned families in empty overview: {duplicates}")

        # Browse-only items keep their original catalog_only / reference_only statuses.
        self.assertIn("reference_only", statuses)
        self.assertIn("catalog_only", statuses)

        # Formal entry checks for CJK compound phrase and cross-lingual full-text recall.
        tp_res = v62_catalog.query(conn, run_id, brief, {"kind": "all", "query": "環肽靶點的設計", "limit": 15})
        tp_refs = [it["reference"] for it in tp_res["items"] if it["reference"].startswith("macrocycle-target-prep@")]
        self.assertEqual(tp_refs, ["macrocycle-target-prep@7"])

        ft_res = v62_catalog.query(conn, run_id, brief, {"kind": "all", "query": "全文", "limit": 15})
        self.assertGreaterEqual(ft_res["total"], 7)
        self.assertTrue(any("fetch" in it["reference"] or "fulltext" in it["reference"] for it in ft_res["items"]))

    def test_10_brief_and_catalog_align_on_exact_author_alias_queries(self):
        conn, run_id, base_brief, inputs, _ = self._open_enzyme_run()
        cases = (
            ("S288C", "yeast-reaction-index", "yeast-reaction-index@3"),
            ("prediction calibration", "archived-fold-calibration", "archived-fold-calibration@1"),
            ("food protein structure prediction", "natural-food-fold", "natural-food-fold@1"),
        )
        # First verify S288C unmocked (control-plane-python ready out of the box), then verify all
        # three exact author-alias queries when candidate method environments are ready.
        s288c_brief = {
            **base_brief,
            "goal": "S288C",
            "question": "S288C",
            "catalog_discovery": {"question": "S288C"},
        }
        s288c_summary = capability_summary.build_summary(conn, run_id, s288c_brief, inputs, scope="run")
        self.assertEqual(
            [it["ref"] for it in s288c_summary["top_ready_methods"] if it["ref"].startswith("yeast-reaction-index@")],
            ["yeast-reaction-index@3"],
        )
        with patch.object(catalog_facts, "_ready", return_value=True):
            for query_text, family, expected_ref in cases:
                with self.subTest(query=query_text):
                    brief = {
                        **base_brief,
                        "goal": query_text,
                        "question": query_text,
                        "catalog_discovery": {"question": query_text},
                    }
                    summary = capability_summary.build_summary(conn, run_id, brief, inputs, scope="run")
                    brief_family_refs = [
                        it["ref"] for it in summary["top_ready_methods"] if it["ref"].startswith(family + "@")
                    ]
                    cat = v62_catalog.query(conn, run_id, brief, {"kind": "method", "query": query_text, "limit": 10})
                    cat_family_refs = [
                        it["reference"] for it in cat["items"] if it["reference"].startswith(family + "@")
                    ]
                    self.assertEqual(cat_family_refs, [expected_ref])
                    self.assertEqual(brief_family_refs, [expected_ref])


if __name__ == "__main__":
    unittest.main()
