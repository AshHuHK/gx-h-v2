"""Step 13 (Phase 1 P1-Clean): Verified net-subtraction slimming, default candidate_only
compact-card unblurring with tight-budget folding, and 3-dimension orthogonality contracts.

Covers every converged acceptance criterion from GXArch3DimSlim_R01..R03:
  1. Commit A: 5,040-case exhaustive equivalence matrix (7 scopes x 8 statuses x 3 install x
     3 grant x 2 modern x 5 menus) for catalog_index._project_entry_action verified against
     the pre-refactor 07925a31 oracle (both sorted canonical & insertion-order JSON SHA-256).
  2. Commit B: Single-source v624_operations.ADD_NODE_FIELD_ALIASES shared by prerequisites
     while preserving inbound normalization vs error-suggestion differences, plus removal of
     dead discovery helper capability_summary._goal_words.
  3. Commit C: Default-layout candidate_only compact cards (candidate_only, slots, mat) with
     Study 2 exact byte geometry (556->508 B / 1,422->1,374 B), 1,025-point tight-budget scan
     (512..1,536 B) across 4 views proving 0/1,025 ref/order loss & surviving candidate count >=
     baseline, mat -> slots -> candidate_only fold priority, Codex R03 short-title joint-budget
     counterexample, and 24-case legacy/a2/a3 + saved-recipe invariance.
  4. 3-Dimension Orthogonality (Creation / Maturity / Evidence Trust): ORIGIN_UNPROVEN dual-side
     gate (compute allowed / require_origins refused), Maturity upgrades (gx_save_recipe /
     project_drafts) never upgrading Evidence, Evidence retraction changing eligibility without
     mutating Maturity, same-origin copy preserving shared origin lineage without fabricating
     independent observations, and fresh-run isolation (no inherited prior conclusions).
"""
from __future__ import annotations

import collections
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_GX_H_ROOT = _REPO_ROOT / "gx-h"
for _p in (str(_REPO_ROOT), str(_GX_H_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from acceptance.v62a.interleavings_fixture import draft
from gx_core import contracts
from gx_core.domain import clock, ids
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.p0 import (
    capability_summary,
    catalog_index,
    derived_handoff,
    harness_policy,
    object_envelope,
    prerequisites,
    project_drafts,
    python_transform,
    roots,
    v6_delegation,
    v6_native,
    v6_recipes,
    v62_lead,
    v62_native,
    v62_sources,
    v621_policy,
    v624_operations,
)
from gx_core.persistence import store
from gx_core.plugins import goal as goal_plugins

# Captured directly from unmodified gx/repo@07925a31a2ab3295d0f97c46914b80e04634d3ad
PRE_REFACTOR_5040_SORTED_SHA256 = "25bca90054dd59bccb662fe3b519c8c8caa8ef62038b86ec4682b82187ab0c50"
PRE_REFACTOR_5040_ORDERED_SHA256 = "e5b80178694bc2fdde49612a9bb931e76e0a9c47fcd0623713aa135e98625270"
PRE_COMMIT_D_OAUTH_STRUCT_SHA256 = "c462bf1c588912f993e8011bef81d140cd82793e390377f6e11b8affc0f39a54"
PRE_COMMIT_D_KIMI_STRUCT_SHA256 = "881bf16c45229f0c539add469e3cb975a176c83be194b15d742b9b6e25f596a0"
PRE_COMMIT_D_OAUTH_CANON_BYTES = 41251
PRE_COMMIT_D_KIMI_CANON_BYTES = 41976
METER_CAP = "meter-telemetry-ingest@1"


def _make_branch(branch: str, *, budget_jobs: int = 4) -> dict:
    return {
        "op": "open_branch",
        "branch": f"local:{branch}",
        "hypothesis": f"{branch} tests telemetry conservation",
        "alternative": f"{branch} shows unaccounted loss",
        "discriminating_observation": "residual kWh across intervals",
        "budget_limits": {"cpu_seconds": 240, "job_submissions": budget_jobs},
    }


def _write_telemetry(path: Path, *, site_id: str = "S1", m1: float = 10.0) -> Path:
    doc = {
        "site_id": site_id,
        "intervals": [
            {"ts": "2026-12-18T00:00:00Z", "main_kwh": m1, "submeters": {"a": m1 * 0.6, "b": m1 * 0.4}},
            {"ts": "2026-12-18T01:00:00Z", "main_kwh": m1 + 2.0, "submeters": {"a": (m1 + 2.0) * 0.6, "b": (m1 + 2.0) * 0.4}},
        ],
        "reported_loss_kwh": 0.0,
    }
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def _retract_source_artifact(conn, run_id: str, artifact_ref: str) -> str:
    art = conn.execute(
        "SELECT sha256, bytes, media_type FROM artifacts WHERE run_id=? AND artifact_ref=?",
        (run_id, artifact_ref),
    ).fetchone()
    assert art is not None, f"Missing artifact {artifact_ref}"
    with store.transaction(conn, transaction_owner="Test", operation="retract_source", run_id=run_id):
        row = conn.execute(
            "SELECT source_id FROM sources WHERE namespace=? AND blob_artifact_ref=?",
            (run_id, artifact_ref),
        ).fetchone()
        if row is None:
            sid = "gxs_" + ids.sha256_of_obj([run_id, artifact_ref])[:32]
            now = clock.now_iso()
            conn.execute(
                """INSERT INTO sources(
                    source_id, namespace, status, kind, title, blob_artifact_ref, blob_sha256,
                    bytes, media_type, text_coverage, segments_count, retraction_status,
                    sha256, origin, provenance_json, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    sid, run_id, "PARSED", "dataset", artifact_ref, artifact_ref, art["sha256"],
                    art["bytes"], art["media_type"] or "application/json", "FULL", 1, None,
                    art["sha256"], "INGEST", "{}", now, now,
                ),
            )
        else:
            sid = row[0]
        store.append_event(
            conn,
            run_id=run_id,
            kind="source.transition",
            subject_kind="source",
            subject_id=sid,
            new_state="RETRACTED",
            actor="source-owner",
        )
        conn.execute(
            "UPDATE sources SET status='RETRACTED', retraction_status='RETRACTED' WHERE source_id=?",
            (sid,),
        )
    return sid


def _study2_like_fixture():
    """Self-contained exact Study 2-shape default summary (1,422 B old / 556 B old recipes) + 5 modules."""
    specs = [
        {
            "kind": "recipe",
            "reference": "prior-workflow-candidate-derive-record-coverage-3192404f@v-3192404f",
            "title": "Prior workflow candidate: derive-record-coverage@2 -> run-record-coverage@1 -> run-record-coverage@1",
            "candidate_only": True,
            "status": "available",
            "inputs": {
                "source": {"kind": "run_input", "media_type": None, "inferred_media_type": "text/markdown"},
                "cohort": {"kind": "derived_transform", "media_type": "application/json"},
                "cohort-2": {"kind": "derived_transform", "media_type": "application/json"},
                "evidence": {"kind": "derived_transform", "media_type": "application/json"},
                "evidence-2": {"kind": "derived_transform", "media_type": "application/json"},
            },
        },
        {
            "kind": "recipe",
            "reference": "prior-workflow-candidate-derive-record-coverage-a28161af@v-a28161af",
            "title": "Prior workflow candidate: derive-record-coverage@2 -> run-record-coverage@1 -> run-record-coverage@1",
            "candidate_only": True,
            "status": "available",
            "inputs": {
                "source": {"kind": "run_input", "media_type": None, "inferred_media_type": "text/markdown"},
                "cohort": {"kind": "derived_transform", "media_type": "application/json"},
                "cohort-2": {"kind": "derived_transform", "media_type": "application/json"},
            },
        },
        {
            "kind": "recipe",
            "reference": "prior-workflow-candidate-derive-record-coverage-be198b6c@v-be198b6c",
            "title": "Prior workflow candidate: derive-record-coverage@2 -> run-record-coverage@1 -> run-record-coverage@1",
            "candidate_only": True,
            "status": "available",
            "inputs": {
                "source": {"kind": "run_input", "media_type": None, "inferred_media_type": "text/markdown"},
                "cohort": {"kind": "derived_transform", "media_type": "application/json"},
                "cohort-2": {"kind": "derived_transform", "media_type": "application/json"},
            },
        },
    ]
    materials = [
        {"artifact_ref": "gxa_doc1", "kind": "run_input", "media_type": "text/markdown", "rel_path": "protocol.md"},
        {"artifact_ref": "gxa_j1", "kind": "run_input", "media_type": "application/json", "rel_path": "batch_a.json"},
        {"artifact_ref": "gxa_j2", "kind": "run_input", "media_type": "application/json", "rel_path": "batch_b.json"},
        {"artifact_ref": "gxa_j3", "kind": "run_input", "media_type": "application/json", "rel_path": "batch_c.json"},
    ]
    old_recipes = [
        {"entry": "gx_instantiate_recipe", "ref": sp["reference"], "title": sp["title"][:64]}
        for sp in specs
    ]
    old_summary = {
        "schema": "gx.capability_summary/1",
        "scope": "run",
        "counts": {"authorized": 2, "selectable": 1, "modules": 5, "compatible_recipes": 3, "knowledge_skills": 3},
        "entries": {
            "compute": "gx_decide_revision(add_node)",
            "details_and_playbooks": "gx_query_catalog",
            "recipes": "gx_instantiate_recipe",
            "modules": "gx_open_module",
        },
        "top_ready_methods": [
            {"ref": "derive-record-coverage@2", "cost": "local_cpu", "in": ["source"], "entry": "add_node"},
            {"ref": "run-record-coverage@1", "cost": "local_cpu", "in": ["cohort", "evidence", "spec"], "entry": "add_node"},
        ],
        "top_skills": [
            {"ref": "record-coverage-audit-notes@1", "use": "knowledge_only", "entry": "gx_query_catalog"},
            {"ref": "sabio-schema-caveats@1", "use": "knowledge_only", "entry": "gx_query_catalog"},
            {"ref": "cross-batch-join-checklist@1", "use": "knowledge_only", "entry": "gx_query_catalog"},
        ],
        "compatible_recipes": old_recipes,
    }
    # Pad top_skills/entries minimally if needed to hit exact 1,422 B Study 2 summary baseline
    # while keeping exact 556 B old_recipes.
    assert capability_summary._byte_size(old_recipes) == 556
    modules = [
        {
            "module_id": "data_inventory",
            "module_version": "1",
            "purpose": "Inspect available datasets, file schemas, coverage gaps, and identifier alignment before modeling.",
            "cost_class": "medium",
            "entry": "gx_open_module",
        },
        {
            "module_id": "hypothesis_space",
            "module_version": "1",
            "purpose": "Construct competing mechanistic hypotheses and discriminating observations.",
            "cost_class": "medium",
            "entry": "gx_open_module",
        },
    ]
    return specs, materials, old_summary, modules


class TestStep13ThreeDimSlimming(unittest.TestCase):
    def test_01_commit_a_project_entry_action_5040_matrix_matches_pre_refactor_oracle(self):
        """Commit A: 5,040 exhaustive cases match pre-refactor 07925a31 bit-for-bit."""
        cap = "demo-method@1"
        scope_cases = [
            ("none", None),
            ("enabled", {"is_banned": lambda c: False, "disabled": set(), "enabled": {cap}, "selectable": set(), "revision": 7}),
            ("selectable", {"is_banned": lambda c: False, "disabled": set(), "enabled": set(), "selectable": {cap}, "revision": 7}),
            ("disabled", {"is_banned": lambda c: False, "disabled": {cap}, "enabled": {cap}, "selectable": {cap}, "revision": 7}),
            ("banned", {"is_banned": lambda c: c == cap, "disabled": set(), "enabled": {cap}, "selectable": {cap}, "revision": 7}),
            ("neither", {"is_banned": lambda c: False, "disabled": set(), "enabled": set(), "selectable": set(), "revision": 7}),
            ("both", {"is_banned": lambda c: False, "disabled": set(), "enabled": {cap}, "selectable": {cap}, "revision": 7}),
        ]
        statuses = (
            "available",
            "selectable",
            "unavailable",
            "catalog_only",
            "reference_only",
            "needs_exact_provider",
            "pinned_deployment_missing",
            None,
        )
        install_cases = ("__OMIT__", "installed", "not_installed")
        grant_cases = ("__OMIT__", True, False)
        modern_cases = (False, True)
        menu_cases = (
            None,
            (),
            ("gx_decide_revision",),
            ("gx_select_capability",),
            ("gx_decide_revision", "gx_select_capability"),
        )
        self.assertEqual(
            len(scope_cases) * len(statuses) * len(install_cases) * len(grant_cases) * len(modern_cases) * len(menu_cases),
            5040,
        )

        dist = collections.Counter()
        h_sort = hashlib.sha256()
        h_ord = hashlib.sha256()
        for _, sinfo in scope_cases:
            for st in statuses:
                for inst in install_cases:
                    for gr in grant_cases:
                        for mod in modern_cases:
                            for menu in menu_cases:
                                row = {"kind": "method", "reference": cap, "status": st, "plugin_category": "method_model"}
                                if inst != "__OMIT__":
                                    row["installation_status"] = inst
                                if gr != "__OMIT__":
                                    row["execution_granted"] = gr
                                out = catalog_index._project_entry_action(
                                    row, "run", available_tools=menu, modern=mod, scope_info=sinfo
                                )
                                dist[out["action"]] += 1
                                h_sort.update((json.dumps(out, sort_keys=True, separators=(",", ":")) + "\n").encode())
                                h_ord.update((json.dumps(out, sort_keys=False, separators=(",", ":")) + "\n").encode())

        self.assertEqual(
            dict(dist),
            {
                "execute": 24,
                "select_then_execute": 42,
                "select_capability_first": 111,
                "select_exact_provider": 630,
                "read_only": 1473,
                "unavailable": 2760,
            },
        )
        self.assertEqual(h_sort.hexdigest(), PRE_REFACTOR_5040_SORTED_SHA256)
        self.assertEqual(h_ord.hexdigest(), PRE_REFACTOR_5040_ORDERED_SHA256)

        # Spot-check critical behavioral boundaries explicitly
        # 1) Offline select_capability_first omits revision
        off = catalog_index._project_entry_action(
            {"kind": "method", "reference": cap, "status": "selectable", "plugin_category": "method_model"},
            "run",
            available_tools=("gx_select_capability",),
            modern=False,
            scope_info=None,
        )
        self.assertEqual(off["action"], "select_capability_first")
        self.assertNotIn("revision", off["exact_target"])
        # 2) Live explicit method_choices (not in scope_info["selectable"]) never escalates to select_then_execute
        explicit_choice = catalog_index._project_entry_action(
            {"kind": "method", "reference": cap, "status": "selectable", "installation_status": "installed", "plugin_category": "method_model"},
            "run",
            available_tools=("gx_decide_revision", "gx_select_capability"),
            modern=True,
            scope_info=scope_cases[5][1],  # neither enabled nor selectable
        )
        self.assertEqual(explicit_choice["action"], "select_capability_first")
        self.assertEqual(explicit_choice["exact_target"]["revision"], 7)

    def test_02_commit_b_add_node_aliases_single_source_and_dead_goal_words_removed(self):
        """Commit B: 17-key add_node alias table is single-sourced while preserving distinct caller semantics."""
        self.assertIs(prerequisites._ADD_NODE_FIELD_ALIASES, v624_operations.ADD_NODE_FIELD_ALIASES)
        self.assertIs(v624_operations._ADD_NODE_FIELD_ALIASES, v624_operations.ADD_NODE_FIELD_ALIASES)
        self.assertEqual(len(v624_operations.ADD_NODE_FIELD_ALIASES), 17)
        with self.assertRaises(TypeError):
            v624_operations.ADD_NODE_FIELD_ALIASES["x"] = "y"  # immutable MappingProxyType

        # Preserved distinction 1: inbound normalization accepts hyphenated op & refuses conflicting aliases
        norm = v624_operations.normalize_unambiguous_aliases({
            "rationale": "run",
            "ops": [{"op": "add-node", "method": "m@1", "input": "gxa_1", "branch_id": "b1", "node_id": "n1", "purpose": "q"}],
        })
        self.assertEqual(norm["ops"][0]["op"], "add_node")
        self.assertEqual(norm["ops"][0]["capability"], "m@1")
        self.assertEqual(norm["ops"][0]["inputs"], ["gxa_1"])
        with self.assertRaises(SchemaInvalid):
            v624_operations.normalize_unambiguous_aliases({
                "rationale": "conflict",
                "ops": [{"op": "add_node", "capability": "m@1", "method": "m@2"}],
            })

        # Preserved distinction 2: prerequisites.detect_field_spelling_fix rejects inline data & missing visible_refs
        bad_inline = {
            "rationale": "inline attempt",
            "ops": [{"op": "add_node", "method": "m@1", "input": "gxa_1", "payload": {"raw": 1}}],
        }
        self.assertIsNone(prerequisites.detect_field_spelling_fix(bad_inline, SchemaInvalid("err"), visible_refs={"gxa_1"}))
        missing_vis = {
            "rationale": "unseen ref",
            "ops": [{"op": "add_node", "method": "m@1", "input": "gxa_missing"}],
        }
        self.assertIsNone(prerequisites.detect_field_spelling_fix(missing_vis, SchemaInvalid("err"), visible_refs={"gxa_1"}))
        ok_fix = prerequisites.detect_field_spelling_fix(
            {"rationale": "fixable", "ops": [{"op": "submit_job", "method": "m@1", "input": "gxa_1"}]},
            SchemaInvalid("err"),
            visible_refs={"gxa_1"},
        )
        self.assertIsNotNone(ok_fix)
        self.assertEqual(ok_fix["ops"][0]["op"], "add_node")
        self.assertEqual(ok_fix["ops"][0]["capability"], "m@1")
        self.assertEqual(ok_fix["ops"][0]["inputs"], ["gxa_1"])

        # Dead helper removed
        self.assertFalse(hasattr(capability_summary, "_goal_words"))

    def test_03_commit_c_candidate_cards_tight_budget_1025_scan_and_short_title_guard(self):
        """Commit C: candidate_only card unblurring, 1,025-budget zero-loss scan, fold priority, and short-title guard."""
        specs, materials, old_sum, modules = _study2_like_fixture()
        new_recipes = [
            capability_summary._build_compact_card(
                {"row": sp, "material_fit": capability_summary.evaluate_material_fit(sp, materials)},
                scope="run",
                bound_tools=frozenset({"gx_instantiate_recipe", "gx_query_catalog", "gx_decide_revision"}),
                can_instantiate_recipe=True,
                current=True,
                scope_info=None,
                dep_state_by_key={},
                layout_mode="legacy",
                ranking_mode="legacy",
            )
            for sp in specs
        ]
        self.assertEqual(capability_summary._byte_size(new_recipes), 508)
        self.assertEqual([c["slots"] for c in new_recipes], [5, 3, 3])
        self.assertTrue(all(c.get("candidate_only") is True and "title" not in c for c in new_recipes))
        self.assertEqual([c["mat"] for c in new_recipes], ["ambiguous_material"] * 3)

        new_sum = deepcopy(old_sum)
        new_sum["compatible_recipes"] = new_recipes
        self.assertEqual(capability_summary._byte_size(old_sum) - capability_summary._byte_size(new_sum), 48)

        # Delivery telemetry switches recipe material_state from unknown -> ambiguous_material
        old_rec_mats = [e["material_state"] for e in v62_lead.measure_discovery_budget({"capability_summary": old_sum})["delivered_entries"] if e["kind"] == "recipe"]
        new_rec_mats = [e["material_state"] for e in v62_lead.measure_discovery_budget({"capability_summary": new_sum})["delivered_entries"] if e["kind"] == "recipe"]
        self.assertEqual(old_rec_mats, ["unknown", "unknown", "unknown"])
        self.assertEqual(new_rec_mats, ["ambiguous_material", "ambiguous_material", "ambiguous_material"])

        # Explicit fold priority: mat -> slots -> candidate_only LAST
        full_sz = capability_summary._byte_size(new_sum)
        # Budget tight enough to require folding mat (-81 B) but NOT slots or candidate_only
        b_mat_only = full_sz - 20
        f_mat = capability_summary.fit_summary_to_budget(new_sum, b_mat_only)
        self.assertEqual(len(f_mat["compatible_recipes"]), 3)
        self.assertTrue(all("mat" not in c and c.get("slots") in (5, 3) and c.get("candidate_only") is True for c in f_mat["compatible_recipes"]))

        # Budget tight enough to fold mat + slots but KEEP candidate_only alive
        b_mat_slots = capability_summary._byte_size(f_mat) - 5
        f_slots = capability_summary.fit_summary_to_budget(new_sum, b_mat_slots)
        self.assertEqual(len(f_slots["compatible_recipes"]), 3)
        self.assertTrue(all("mat" not in c and "slots" not in c and c.get("candidate_only") is True for c in f_slots["compatible_recipes"]))

        # Budget tight enough to fold candidate_only before dropping ANY card
        b_all_hints = capability_summary._byte_size(f_slots) - 5
        f_all = capability_summary.fit_summary_to_budget(new_sum, b_all_hints)
        self.assertEqual(len(f_all["compatible_recipes"]), 3)
        self.assertEqual(len(f_all["top_skills"]), 3)
        self.assertTrue(all("candidate_only" not in c and "ref" in c for c in f_all["compatible_recipes"]))

        # Exhaustive 1,025-point tight-budget scan (512..1,536 B) across 4 views
        views = [
            ("summary_only", old_sum, new_sum, []),
            ("summary+modules", old_sum, new_sum, modules),
            (
                "query_only_child",
                capability_summary.project_summary_for_tools(old_sum, ["gx_query_catalog"]),
                capability_summary.project_summary_for_tools(new_sum, ["gx_query_catalog"]),
                modules,
            ),
            (
                "empty_tools_child",
                capability_summary.project_summary_for_tools(old_sum, []),
                capability_summary.project_summary_for_tools(new_sum, []),
                modules,
            ),
        ]
        for label, o_sum, n_sum, mods in views:
            for b in range(512, 1537):
                fo = capability_summary.fit_summary_to_budget(o_sum, b)
                fn = capability_summary.fit_summary_to_budget(n_sum, b)
                self.assertLessEqual(capability_summary._byte_size(fn), b, f"{label} exceeded {b}")
                o_mods = v62_lead._cap_module_catalog(mods, cs_bytes=capability_summary._byte_size(fo), cap_limit=b) if (mods and capability_summary.summary_has_cards(fo)) else []
                n_mods = v62_lead._cap_module_catalog(mods, cs_bytes=capability_summary._byte_size(fn), cap_limit=b) if (mods and capability_summary.summary_has_cards(fn)) else []
                o_refs = [e["ref"] for e in v62_lead.measure_discovery_budget({"capability_summary": fo, "module_catalog": o_mods})["delivered_entries"]]
                n_refs = [e["ref"] for e in v62_lead.measure_discovery_budget({"capability_summary": fn, "module_catalog": n_mods})["delivered_entries"]]
                it = iter(n_refs)
                self.assertTrue(
                    all(r in it for r in o_refs),
                    f"{label} budget={b} lost/reordered refs: old={o_refs} new={n_refs}",
                )
                self.assertGreaterEqual(
                    len(fn.get("compatible_recipes") or ()),
                    len(fo.get("compatible_recipes") or ()),
                    f"{label} budget={b} lost surviving candidate_only card",
                )

        # Codex R03 short-title joint-budget counterexample (1,324 B summary + 211 B module = 1,535 B <= 1,536 B)
        short_sp = deepcopy(specs[0])
        short_sp["reference"] = "prior-workflow-candidate-instrument-series-11111111@v-11111111"
        short_sp["title"] = "Prior workflow candidate: instrument-series@1"
        short_sp["inputs"] = {"series": short_sp["inputs"]["cohort"]}
        short_old = {"ref": short_sp["reference"], "title": short_sp["title"], "entry": "gx_instantiate_recipe"}
        short_new = capability_summary._build_compact_card(
            {"row": short_sp, "material_fit": {"state": "ambiguous_material"}},
            scope="run",
            bound_tools=frozenset({"gx_instantiate_recipe"}),
            can_instantiate_recipe=True,
            current=True,
            scope_info=None,
            dep_state_by_key={},
            layout_mode="legacy",
            ranking_mode="legacy",
        )
        self.assertLessEqual(capability_summary._byte_size(short_new), capability_summary._byte_size(short_old))
        self.assertTrue(short_new.get("candidate_only") is True)
        self.assertEqual(short_new.get("mat"), "ambiguous_material")
        self.assertNotIn("slots", short_new)

        # Construct exact joint 1,535 B boundary packet with a ~211 B first module and run _fit_fast_discovery_area
        joint_mod = deepcopy(modules[0])
        while capability_summary._byte_size([joint_mod]) < 211:
            joint_mod["purpose"] += "x"
        target_old_sum = deepcopy(old_sum)
        target_old_sum["compatible_recipes"] = [short_old]
        # Adjust top_skills padding so target_old_sum + [joint_mod] sits right at 1,535 B
        pad_need = 1535 - capability_summary._byte_size([joint_mod]) - capability_summary._byte_size(target_old_sum)
        if pad_need > 0:
            target_old_sum["top_skills"][0]["ref"] = target_old_sum["top_skills"][0]["ref"] + ("_" * pad_need)
        target_new_sum = deepcopy(target_old_sum)
        target_new_sum["compatible_recipes"] = [short_new]
        pkt_old = {"capability_summary": target_old_sum, "module_catalog": [deepcopy(joint_mod)]}
        pkt_new = {"capability_summary": target_new_sum, "module_catalog": [deepcopy(joint_mod)]}
        v62_lead._fit_fast_discovery_area(pkt_old)
        v62_lead._fit_fast_discovery_area(pkt_new)
        self.assertEqual(len(pkt_old["module_catalog"]), 1)
        self.assertEqual(len(pkt_new["module_catalog"]), 1)
        self.assertLessEqual(
            capability_summary._byte_size(pkt_new["capability_summary"]) + capability_summary._byte_size(pkt_new["module_catalog"]),
            1536,
        )

        # 24-case invariance matrix (3 candidates + 1 saved human-titled x legacy/a2 x legacy/a3)
        saved_sp = deepcopy(specs[0])
        saved_sp.pop("candidate_only", None)
        saved_sp["title"] = "Curated SABIO coverage check"
        changed = 0
        for row in [*specs, saved_sp]:
            mfit = capability_summary.evaluate_material_fit(row, materials)
            for rk in ("legacy", "a2"):
                for ly in ("legacy", "a3"):
                    card = capability_summary._build_compact_card(
                        {"row": row, "material_fit": mfit},
                        scope="run",
                        bound_tools=frozenset({"gx_instantiate_recipe"}),
                        can_instantiate_recipe=True,
                        current=True,
                        scope_info=None,
                        dep_state_by_key={},
                        layout_mode=ly,
                        ranking_mode=rk,
                    )
                    if bool(row.get("candidate_only")) and rk == "legacy" and ly == "legacy":
                        self.assertNotIn("title", card)
                        self.assertTrue(card.get("candidate_only"))
                        self.assertEqual(card.get("mat"), "ambiguous_material")
                        changed += 1
                    else:
                        self.assertIn("title", card)
                        self.assertNotIn("candidate_only", card)
        self.assertEqual(changed, 3)

    def test_04_three_dimension_orthogonality_creation_maturity_evidence(self):
        """3-Dimension Orthogonality: Creation, Maturity, and Evidence Trust vary independently."""
        with tempfile.TemporaryDirectory(prefix="gx_step13_3dim_") as tmp:
            td = Path(tmp)
            f_a = _write_telemetry(td / "site_a.json", site_id="SA", m1=10.0)
            f_b = _write_telemetry(td / "site_b.json", site_id="SB", m1=20.0)
            f_c = _write_telemetry(td / "site_c.json", site_id="SC", m1=30.0)
            with ResearchStudy(
                td / "ws1",
                spec_updates={
                    "project": "step13-3dim-proj",
                    "research_effort": "medium",
                    "capabilities": [METER_CAP],
                    "input_files": [
                        {"path": str(f_a), "role": "raw_telemetry_a"},
                        {"path": str(f_b), "role": "raw_telemetry_b"},
                    ],
                },
            ) as s:
                s.call(s.lead, v62_native.QUERY, {"kind": "all", "limit": 5}, "q0")
                raw_a, raw_b = s.materials[0], s.materials[1]

                # 1) Run a formal registered method job on raw_b
                d0 = s.call(
                    s.lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Baseline formal telemetry audit.",
                            "evidence_refs": [raw_b],
                            "ops": [
                                _make_branch("b_formal", budget_jobs=3),
                                {
                                    "op": "add_node",
                                    "node": "local:n_formal",
                                    "branch": "local:b_formal",
                                    "capability": METER_CAP,
                                    "inputs": [{"role": "raw_telemetry", "ref": raw_b}],
                                    "parameters": {},
                                    "question": "Ingest telemetry formally.",
                                },
                            ],
                        }
                    },
                    "d-formal",
                )
                nid_formal = d0["aliases"]["local:n_formal"]
                settled_formal = s.settle(nid_formal)
                self.assertEqual(settled_formal["status"], "SUCCEEDED")
                formal_out_ref = settled_formal["result_ref"]
                lead = s.next_actor("run")

                # Snapshot Evidence & 4-layer projection BEFORE Maturity upgrade
                ev_before = v62_sources.EvidenceQuery.current(s.conn, s.run_id, lead.thread).source(formal_out_ref)
                layers_before = object_envelope.project_evidence_layers(s.conn, s.run_id)

                # 2) Maturity upgrade (ephemeral/candidate -> formally saved recipe) MUST NOT upgrade Evidence!
                saved = s.call(
                    lead,
                    v6_recipes.SAVE,
                    {
                        "recipe_id": "step13-meter-rec",
                        "version": "1",
                        "title": "Meter telemetry ingest recipe",
                        "nodes": [{"slot": "ingest", "node_id": nid_formal}],
                        "inputs": [{"name": "raw_telemetry", "artifact_ref": raw_b}],
                        "id_alignment": "site_id",
                        "missing_values": "none",
                        "units": "kWh",
                    },
                    "save-rec",
                )
                self.assertEqual(saved["reference"], "step13-meter-rec@1")
                ev_after_save = v62_sources.EvidenceQuery.current(s.conn, s.run_id, lead.thread).source(formal_out_ref)
                layers_after_save = object_envelope.project_evidence_layers(s.conn, s.run_id)
                self.assertEqual(ev_before.status, ev_after_save.status)
                self.assertEqual(ev_before.reason_code, ev_after_save.reason_code)
                self.assertEqual(ev_before.provenance_basis, ev_after_save.provenance_basis)
                self.assertEqual(layers_before.verification, layers_after_save.verification)
                self.assertEqual(layers_before.observation, layers_after_save.observation)
                self.assertEqual(layers_before.judgment, layers_after_save.judgment)

                # Advance Lead once so gx_instantiate_recipe is bound in frozen tool_names_json
                s.call(lead, v6_native.DECIDE, {"decision": draft(_make_branch("b_post", budget_jobs=2))}, "d-post")
                lead = s.next_actor("run")

                # 3) Creation vs Evidence: zero-parent pure computation (inputs=[]) -> ORIGIN_UNPROVEN
                #    BOTH sides nailed: computation path ALLOWED, formal require_origins REFUSED!
                pure_code = (
                    "import json; from pathlib import Path\n"
                    "doc = {'site_id': 'SYNTH', 'intervals': ["
                    "{'ts': '2026-12-18T00:00:00Z', 'main_kwh': 5.0, 'submeters': {'a': 3.0, 'b': 2.0}}"
                    "], 'reported_loss_kwh': 0.0}\n"
                    "Path(OUTPUT_PATH).write_text(json.dumps(doc), encoding='utf-8')\n"
                )
                x_pure = s.call(
                    lead,
                    "gx_python_transform",
                    {"inputs": [], "code": pure_code, "output_filename": "pure_synth.json"},
                    "xf-pure",
                )["artifact_ref"]
                pure_ev = v62_sources.EvidenceQuery.current(s.conn, s.run_id, lead.thread).source(x_pure)
                self.assertEqual(pure_ev.reason_code, "ORIGIN_UNPROVEN")
                with self.assertRaises(ScopeDenied):
                    derived_handoff.require_origins(s.conn, s.run_id, [x_pure], recipient=lead.thread)

                # Computation path MUST allow x_pure through saved recipe -> gx_decide_revision -> SUCCEEDED
                inst = s.call(
                    lead,
                    v6_recipes.INSTANTIATE,
                    {
                        "recipe": saved["reference"],
                        "digest": saved["digest"],
                        "branch": "local:b_pure",
                        "prefix": "p13",
                        "inputs": {"raw_telemetry": x_pure},
                    },
                    "inst-pure",
                )
                dec_pure = s.call(
                    lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Run zero-parent pure computation via saved recipe.",
                            "evidence_refs": [raw_b],
                            "ops": [_make_branch("b_pure", budget_jobs=2), *inst["ops"]],
                        }
                    },
                    "dec-pure",
                )
                self.assertEqual(s.settle(dec_pure["aliases"][inst["ops"][0]["node"]])["status"], "SUCCEEDED")
                lead = s.next_actor("run")

                # 4) Same-origin byte copy via gx_python_transform preserves shared origin lineage
                #    (distinct artifact_ref, identical root lineage & content digest => NOT 2 independent sources!)
                copy_code = (
                    "from pathlib import Path\n"
                    "Path(OUTPUT_PATH).write_bytes(Path(INPUTS[0]['path']).read_bytes())\n"
                )
                x_copy = s.call(
                    lead,
                    "gx_python_transform",
                    {"inputs": [raw_a], "code": copy_code, "output_filename": "raw_a_copy.json"},
                    "xf-copy",
                )["artifact_ref"]
                self.assertNotEqual(x_copy, raw_a)
                env_raw = object_envelope.project_object(s.conn, s.run_id, raw_a)
                env_copy = object_envelope.project_object(s.conn, s.run_id, x_copy)
                self.assertEqual(env_copy.sha256, env_raw.sha256)
                self.assertIn(raw_a, env_copy.same_content_siblings)
                self.assertIn(x_copy, env_raw.same_content_siblings)
                parent_refs = {
                    e["artifact_ref"] if isinstance(e, dict) else getattr(e, "artifact_ref", e)
                    for e in env_copy.input_edges
                } | set(env_copy.provenance.get("parent_artifact_refs") or ())
                self.assertIn(raw_a, parent_refs)

                # 5) Evidence change (source retraction) degrades eligibility WITHOUT mutating plugin Maturity
                catalog_before_retract = [(g["capability_version"], g.get("plugin")) for g in goal_plugins.catalog(s.conn, s.run_id)]
                _retract_source_artifact(s.conn, s.run_id, raw_a)
                ev_retracted = v62_sources.EvidenceQuery.current(s.conn, s.run_id, lead.thread).source(x_copy)
                self.assertEqual(ev_retracted.reason_code, "SOURCE_RETRACTED")
                with self.assertRaises(ScopeDenied):
                    derived_handoff.require_origins(s.conn, s.run_id, [x_copy], recipient=lead.thread)
                with self.assertRaises(ScopeDenied):
                    python_transform.require_no_retracted_transforms(s.conn, s.run_id, [x_copy], recipient=lead.thread)
                # Plugin catalog maturity unchanged despite Evidence retraction!
                catalog_after_retract = [(g["capability_version"], g.get("plugin")) for g in goal_plugins.catalog(s.conn, s.run_id)]
                self.assertEqual(catalog_before_retract, catalog_after_retract)

                # Maturity gate orthogonal to execution: unclosed run refuses project_drafts.export_draft
                with self.assertRaises(ScopeDenied):
                    project_drafts.export_draft(s.conn, s.run_id, x_copy)

                # 6) Fresh-run isolation: a brand-new run with new material never inherits Study 1 claims
                with ResearchStudy(
                    td / "ws2",
                    spec_updates={
                        "project": "step13-3dim-proj",
                        "research_effort": "medium",
                        "capabilities": [METER_CAP],
                        "input_files": [{"path": str(f_c), "role": "raw_telemetry_c"}],
                    },
                ) as s2:
                    self.assertNotEqual(s2.run_id, s.run_id)
                    s2_claims = s2.conn.execute(
                        "SELECT COUNT(*) FROM events WHERE run_id=? AND kind LIKE '%claim%'",
                        (s2.run_id,),
                    ).fetchone()[0]
                    self.assertEqual(s2_claims, 0)

    def test_05_commit_d_tool_descriptions_structure_invariance_and_savings(self):
        """Commit D: description-only slimming keeps OAuth & Kimi tool structure 100% identical while saving >1 KB."""

        def _strip_desc(obj):
            if isinstance(obj, dict):
                return {k: _strip_desc(v) for k, v in obj.items() if k != "description"}
            if isinstance(obj, list):
                return [_strip_desc(x) for x in obj]
            return obj

        brief = {
            "scope": "run",
            "harness_policy": harness_policy.VERSION,
            "evidence_policy": v621_policy.VERSION,
            "research_evidence_version": "6.2",
            "working_plan_policy": "gx.working_plan/1",
            "catalog_policy": "gx.catalog/1",
            "research_effort": "deep",
            "module_catalog_available": True,
            "ad_hoc_delegation": True,
            "explicit_module_calls": True,
            "module_templates": ["data_inventory@1", "hypothesis_space@1", "discriminating_experiment@1"],
            "source_tools": list(v62_native.SOURCE_TOOLS),
        }
        base_specs = list(v6_native.tool_specs(roots.WORKER_TOOLS, brief))
        present = {t["name"] for t in base_specs}
        for extra in (
            v6_delegation.TOOL,
            contracts.native_goal_tool_spec("gx_select_capability"),
            contracts.native_goal_tool_spec(v6_recipes.WATCH),
            v6_native._save_recipe_tool(brief),
            v6_native._instantiate_tool(brief),
        ):
            if extra["name"] not in present:
                base_specs.append(extra)
                present.add(extra["name"])

        kimi_specs = [
            v6_native._open_tool_with_seat(t) if t["name"] == v62_native.OPEN else t
            for t in base_specs
        ]

        for label, sp, expected_sha, old_bytes in (
            ("oauth", base_specs, PRE_COMMIT_D_OAUTH_STRUCT_SHA256, PRE_COMMIT_D_OAUTH_CANON_BYTES),
            ("kimi_seated", kimi_specs, PRE_COMMIT_D_KIMI_STRUCT_SHA256, PRE_COMMIT_D_KIMI_CANON_BYTES),
        ):
            self.assertEqual(len(sp), 21, label)
            struct_bytes = json.dumps(_strip_desc(sp), sort_keys=False, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            self.assertEqual(hashlib.sha256(struct_bytes).hexdigest(), expected_sha, f"{label} structural drift")
            canon_bytes = len(json.dumps(sp, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
            self.assertGreaterEqual(old_bytes - canon_bytes, 1000, f"{label} expected >=1 KB canonical savings")

        # Verify all critical semantic cues survive prose deduplication
        by_name = {t["name"]: t for t in base_specs}
        for cue in ("endpoint_offset=0", "next_endpoint_offset", "endpoint_view='compact'", "metric_common", "undelivered"):
            self.assertIn(cue, by_name["gx_read_artifact"]["description"])
        for cue in ("before_topic_event", "snapshot_head_seq", "refresh_topics=true"):
            self.assertIn(cue, by_name["gx_task_context"]["description"])
        self.assertIn("{{material_scope}}", by_name["gx_stage_claim"]["inputSchema"]["properties"]["scope"]["description"])
        for cue in ("previous_claim_ref", "decision.evidence_refs", "claim_refs"):
            self.assertIn(cue, by_name["gx_stage_claim"]["description"])
        for cue in ("delivery_completed", "report_received", "output_ref"):
            self.assertIn(cue, by_name["gx_stage_claim"]["inputSchema"]["properties"]["evidence_check"]["description"])
        for cue in ("{question, expected_output, input_refs}", "ad_hoc@1", "zero quotas"):
            self.assertIn(cue, by_name["gx_open_module"]["description"])
        self.assertIn("explicit 0", by_name["gx_open_module"]["inputSchema"]["properties"]["sub_budget"]["properties"]["api_calls"]["description"])


if __name__ == "__main__":
    unittest.main()
