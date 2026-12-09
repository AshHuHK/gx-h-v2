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
    catalog_index,
    research,
    v62_catalog,
    v62_native,
    version_routing,
)
from gx_core.persistence import store
from tests.test_wave2_brain_autonomy import _open_wave25_study


class DiscoveryFamilyRoutingTests(unittest.TestCase):
    def _open_gabarap_run(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        goal_text = (
            "请为 GABARAP 受体用 PDB 9HGD 的 A 链，位点选 K46 K48 Y49 L50 F60 L63 所在的 LIR 结合槽，"
            "设计一小批全新首尾酰胺大环肽，给出预测结合位点与界面指标。"
        )
        args = SimpleNamespace(
            command="research",
            state=state,
            run_key="discovery-gabarap-ut",
            run_id=None,
            goal=goal_text,
            goal_file=None,
            goal_config=None,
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
        self.assertEqual(pb_refs, ["macrocycle-design-playbook@2.2.0"], f"Unexpected top_skills={skill_refs}")
        self.assertEqual(skill_refs[0], "macrocycle-design-playbook@2.2.0")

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
        with self.assertRaises(ScopeDenied):
            v62_catalog.query(conn, run_id, brief, {"kind": "all", "undeclared_extra": "x"})

    def test_03_broad_queries_return_compact_family_representatives_and_complete_pagination(self):
        conn, run_id, brief, _ = self._open_gabarap_run()
        expected_four = {
            "macrocycle-boltz2-cofold-eval@7",
            "macrocycle-stage1-filter@7",
            "macrocycle-target-prep@5",
            "macrocycle-design-playbook@2.2.0",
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
        obj_bytes = len(json.dumps(q_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        obj_refs = [it["reference"] for it in q_obj["items"]]
        self.assertTrue(expected_four.issubset(set(obj_refs)), f"Missing from object_tag query: {expected_four - set(obj_refs)}")
        self.assertEqual(len(obj_refs), q_obj["total"])
        self.assertIsNone(q_obj["next_offset"])
        self.assertLess(obj_bytes, 20000, f"Compact object_tag page too large: {obj_bytes} B")

        q_broad = v62_catalog.query(conn, run_id, brief, {"query": "macrocycle design", "limit": 30})
        broad_bytes = len(json.dumps(q_broad, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        broad_refs = [it["reference"] for it in q_broad["items"]]
        self.assertTrue(expected_four.issubset(set(broad_refs)), f"Missing from broad query: {expected_four - set(broad_refs)}")
        self.assertLess(broad_bytes, 24000, f"Compact broad page too large: {broad_bytes} B")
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
                # Bulky single-card fields omitted from list summary.
                self.assertNotIn("taxonomy_paths", it)
                self.assertNotIn("input_slot_specs", it)
                self.assertNotIn("input_coverage", it)
                self.assertNotIn("capability_facts", it)
            offset = page["next_offset"]
        self.assertEqual(len(all_paged_refs), q_broad["total"])

        # Exact single-card lookup retains full detail fields.
        detail = v62_catalog.query(conn, run_id, brief, {"reference": "macrocycle-boltz2-cofold-eval@7"})
        self.assertEqual(detail["reference"], "macrocycle-boltz2-cofold-eval@7")
        self.assertEqual(detail["version_status"], "verified_default")
        self.assertIn("input_coverage", detail)
        self.assertIn("input_slot_specs", detail)
        self.assertIn("taxonomy_paths", detail)
        self.assertIn("capability_facts", detail)
        self.assertIn("dispatch_example", detail)

    def test_04_exact_legacy_lookup_reports_verified_default_and_preserves_explicit_pin(self):
        conn, run_id, brief, _ = self._open_gabarap_run()

        detail_v4 = v62_catalog.query(conn, run_id, brief, {"reference": "macrocycle-boltz2-cofold-eval@4"})
        self.assertEqual(detail_v4["reference"], "macrocycle-boltz2-cofold-eval@4")
        self.assertEqual(detail_v4["provider"], "org.gx.macrocycle-cofold-eval@1.2.1")
        self.assertEqual(detail_v4["status"], "selectable")
        self.assertEqual(detail_v4["version_status"], "superseded")
        self.assertEqual(detail_v4["verified_default_version"], "macrocycle-boltz2-cofold-eval@7")
        self.assertEqual(detail_v4["verified_default_status"], "selectable")

        # Exact version string passed via `query=` is preserved verbatim, not collapsed away.
        exact_q = v62_catalog.query(conn, run_id, brief, {"query": "macrocycle-boltz2-cofold-eval@4", "limit": 5})
        self.assertEqual(exact_q["items"][0]["reference"], "macrocycle-boltz2-cofold-eval@4")
        self.assertEqual(exact_q["items"][0]["verified_default_version"], "macrocycle-boltz2-cofold-eval@7")

        # Quarantined version lookup exposes quarantined status + verified default.
        detail_s1_v5 = v62_catalog.query(conn, run_id, brief, {"reference": "macrocycle-stage1-filter@5"})
        self.assertEqual(detail_s1_v5["version_status"], "quarantined")
        self.assertEqual(detail_s1_v5["verified_default_version"], "macrocycle-stage1-filter@7")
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

    def test_05_module_scope_with_only_v4_selectable_keeps_v4_usable_and_marks_v7_catalog_only(self):
        study = _open_wave25_study(self)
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
        self.assertEqual(b2["verified_default_version"], "macrocycle-boltz2-cofold-eval@7")
        self.assertEqual(b2["verified_default_status"], "catalog_only")

        # Exact lookup of @7 in R1 scope still shows status=catalog_only.
        exact_v7 = study.call(
            sub_actor,
            v62_native.QUERY,
            {"kind": "method", "reference": "macrocycle-boltz2-cofold-eval@7"},
            "r1-v7-detail",
        )
        self.assertEqual(exact_v7["status"], "catalog_only")
        self.assertEqual(exact_v7["version_status"], "verified_default")

        # Formal gx_query_catalog tool call with object_tag works end-to-end through native dispatch!
        native_tag = study.call(
            study.lead,
            v62_native.QUERY,
            {"kind": "all", "object_tag": "cyclic_peptide", "limit": 40},
            "lead-native-objtag",
        )
        refs = {it["reference"] for it in native_tag["items"]}
        self.assertIn("macrocycle-boltz2-cofold-eval@7", refs)
        self.assertIn("macrocycle-design-playbook@2.2.0", refs)

    def test_06_fallback_selected_when_verified_default_unavailable_in_scope(self):
        conn, run_id, brief, inputs = self._open_gabarap_run()
        # Simulate @7 missing from installed snapshot (e.g. unavailable/uninstalled): @6 fallback wins,
        # and verified_default_status truthfully reports "unavailable".
        orig_methods = catalog_index._snapshot().methods
        without_v7 = tuple(m for m in orig_methods if m.get("capability_version") != "macrocycle-boltz2-cofold-eval@7")
        with patch.object(catalog_index, "installed_methods", return_value=without_v7):
            res = v62_catalog.query(conn, run_id, brief, {"kind": "method", "query": "boltz2 macrocycle cofold", "limit": 10})
        b2 = next(it for it in res["items"] if it["reference"].startswith("macrocycle-boltz2-cofold-eval@"))
        self.assertEqual(b2["reference"], "macrocycle-boltz2-cofold-eval@6")
        self.assertEqual(b2["version_status"], "verified_fallback")
        self.assertEqual(b2["verified_default_version"], "macrocycle-boltz2-cofold-eval@7")
        self.assertEqual(b2["verified_default_status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
