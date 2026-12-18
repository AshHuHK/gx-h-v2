"""Step 13 (Phase 1 P1-Clean): Verified net-subtraction slimming, default candidate_only
compact-card unblurring with tight-budget folding, and 3-dimension orthogonality contracts.

Covers every converged acceptance criterion from GXArch3DimSlim_R01..R03 & Final R01/R02:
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
     counterexample, and 24-case ((3 candidates + 3 derived saved) x 2 rankings x 2 layouts)
     full-dict invariance check.
  4. 3-Dimension Orthogonality (Creation / Maturity / Evidence Trust) on a SINGLE shared SQLite
     state DB with real independent verifier org.gx.meter_energy.conservation_verifier/1:
     - Non-empty 4-layer ReportView (Execution/Verification/Observation/Judgment) bound to real
       settled output & adopted claim: Maturity upgrades (gx_save_recipe + closed-run
       project_drafts.export_draft) NEVER upgrade any of the 4 Evidence layers.
     - Creation vs Evidence: ORIGIN_UNPROVEN dual-side gate (compute allowed / require_origins
       refused).
     - Same-origin vs independent source: formal job AND ad-hoc transform copy BOTH consume the
       same original raw_b (distinct root-origin count stays 1; independent raw_a raises 1 -> 2).
     - Fixed formal package + varying Evidence: VERIFIED (eligible) vs CONTRADICTED (blocked,
       execution-verification divergence) vs UNASSESSED (ineligible) vs SOURCE_RETRACTED, while
       catalog package Maturity stays unchanged.
     - Shared-DB Study 1 (CLOSED with identifiable claim) -> Study 2 (fresh material): Study 2
       sees reusable workflow (saved recipe + candidate_only subgraph) without inheriting Study 1's
       identifiable claim/conclusion.
  5. Commit D: OAuth + Kimi seated tool structure 100% invariant (description-only slimming,
     >=1 KB canonical savings), accurate budget_estimates pool/zero-cap wording on both unwrapped
     and seated menus, plus live-DB v6_native.tool_specs verification.
"""
from __future__ import annotations

import collections
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_GX_H_ROOT = _REPO_ROOT / "gx-h"
for _p in (str(_REPO_ROOT), str(_GX_H_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from acceptance.harness_refactor.modules.research_study import ResearchStudy
from acceptance.v62a.interleavings_fixture import PRODUCT, draft
from gx_core import contracts
from gx_core.artifacts import ArtifactService
from gx_core.domain import clock, ids
from gx_core.errors import SchemaInvalid, ScopeDenied
from gx_core.p0 import (
    capability_summary,
    catalog_index,
    consumption_gate,
    derived_handoff,
    harness_policy,
    object_envelope,
    prerequisites,
    project_drafts,
    python_transform,
    roots,
    v6_claims,
    v6_delegation,
    v6_native,
    v6_recipes,
    v62_catalog,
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
METER_INGEST_CAP = "meter-telemetry-ingest@1"
METER_BALANCE_CAP = "meter-energy-balance@1"


def _make_branch(branch: str, *, budget_jobs: int = 8) -> dict:
    return {
        "op": "open_branch",
        "branch": f"local:{branch}",
        "hypothesis": f"{branch} tests telemetry conservation",
        "alternative": f"{branch} shows unaccounted loss",
        "discriminating_observation": "residual kWh across intervals",
        "budget_limits": {"cpu_seconds": 120, "job_submissions": budget_jobs},
    }


def _write_telemetry(
    path: Path,
    *,
    site_id: str = "S1",
    m1: float = 10.0,
    sub_scale: float = 1.0,
    reported_loss: float | None = 0.0,
    dropout_sub_b: bool = False,
) -> Path:
    sub_b_1 = None if dropout_sub_b else round(m1 * 0.4 * sub_scale, 6)
    sub_b_2 = None if dropout_sub_b else round((m1 + 2.0) * 0.4 * sub_scale, 6)
    doc = {
        "site_id": site_id,
        "intervals": [
            {"ts": "2026-12-18T00:00:00Z", "main_kwh": m1, "submeters": {"a": round(m1 * 0.6 * sub_scale, 6), "b": sub_b_1}},
            {"ts": "2026-12-18T01:00:00Z", "main_kwh": m1 + 2.0, "submeters": {"a": round((m1 + 2.0) * 0.6 * sub_scale, 6), "b": sub_b_2}},
        ],
    }
    if reported_loss is not None:
        doc["reported_loss_kwh"] = reported_loss
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def _write_meter_spec(path: Path, *, site_id: str = "SB", tolerance_kwh: float = 0.05) -> Path:
    path.write_text(json.dumps({"site_id": site_id, "tolerance_kwh": tolerance_kwh}), encoding="utf-8")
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


def _root_origins(conn, run_id: str, artifact_refs: list[str]) -> set[str]:
    """Trace artifact_refs back through ObjectEnvelope parent edges to distinct root originals."""
    roots_found: set[str] = set()
    visited: set[str] = set()
    stack = list(artifact_refs)
    while stack:
        ref = stack.pop()
        if ref in visited:
            continue
        visited.add(ref)
        env = object_envelope.project_object(conn, run_id, ref)
        parents = {
            (e.get("ref") or e.get("artifact_ref")) if isinstance(e, dict) else getattr(e, "ref", e)
            for e in env.input_edges
        } | set(env.provenance.get("parent_artifact_refs") or ())
        parents.discard(None)
        parents.discard(ref)
        if not parents:
            roots_found.add(ref)
        else:
            stack.extend(parents)
    return roots_found


def _read_real_evidence_snapshot(conn, run_id: str, *, as_of_seq: int, output_ref: str, claim_ref: str) -> dict:
    """Read real persisted Execution, Verification, Observation (balance.json), and Judgment (v6_claims) from DB/CAS."""
    layers = object_envelope.project_evidence_layers(conn, run_id, as_of_seq=as_of_seq)
    obs_doc = ArtifactService(conn).read_json(output_ref)
    claim_rev = v6_claims.read_revision(conn, run_id, claim_ref)
    current_claims = v6_claims.current(conn, run_id)
    return {
        "execution": layers.execution,
        "verification": layers.verification,
        "observation_doc": obs_doc,
        "claim_rev": claim_rev,
        "current_claims": current_claims,
    }


def _study2_like_fixture():
    """Self-contained exact Study 2-shape default summary (556 B old recipes) + modules."""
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


def _legacy_recipe_card(row: dict, mfit: dict, *, layout_mode: str, ranking_mode: str) -> dict:
    """Exact pre-Step-13 compact recipe card shape for strict unchanged-case parity assertions."""
    unified = layout_mode == "a3"
    show_mat = unified or (ranking_mode == "a2")
    card = {
        **({"kind": "recipe"} if unified else {}),
        "ref": str(row["reference"]),
        "title": str(row.get("title") or row["reference"])[:64],
        "entry": v6_recipes.INSTANTIATE,
    }
    if show_mat:
        capability_summary._attach_material_fit_fields(card, mfit, include_state=True)
    return card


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

        off = catalog_index._project_entry_action(
            {"kind": "method", "reference": cap, "status": "selectable", "plugin_category": "method_model"},
            "run",
            available_tools=("gx_select_capability",),
            modern=False,
            scope_info=None,
        )
        self.assertEqual(off["action"], "select_capability_first")
        self.assertNotIn("revision", off["exact_target"])
        explicit_choice = catalog_index._project_entry_action(
            {"kind": "method", "reference": cap, "status": "selectable", "installation_status": "installed", "plugin_category": "method_model"},
            "run",
            available_tools=("gx_decide_revision", "gx_select_capability"),
            modern=True,
            scope_info=scope_cases[5][1],
        )
        self.assertEqual(explicit_choice["action"], "select_capability_first")
        self.assertEqual(explicit_choice["exact_target"]["revision"], 7)

    def test_02_commit_b_add_node_aliases_single_source_and_dead_goal_words_removed(self):
        """Commit B: 17-key add_node alias table is single-sourced while preserving distinct caller semantics."""
        self.assertIs(prerequisites._ADD_NODE_FIELD_ALIASES, v624_operations.ADD_NODE_FIELD_ALIASES)
        self.assertIs(v624_operations._ADD_NODE_FIELD_ALIASES, v624_operations.ADD_NODE_FIELD_ALIASES)
        self.assertEqual(len(v624_operations.ADD_NODE_FIELD_ALIASES), 17)
        with self.assertRaises(TypeError):
            v624_operations.ADD_NODE_FIELD_ALIASES["x"] = "y"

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
        self.assertFalse(hasattr(capability_summary, "_goal_words"))

    def test_03_commit_c_candidate_cards_tight_budget_1025_scan_and_short_title_guard(self):
        """Commit C: post-fit candidate_only unblurring, 1,025-budget scan, fold priority, 24-case & R02/R03 delivery parity."""
        specs, materials, old_sum, modules = _study2_like_fixture()
        bound_lead = frozenset({"gx_instantiate_recipe", "gx_query_catalog", "gx_decide_revision"})

        def _make_recipe_items(rows):
            return [
                {"row": sp, "material_fit": capability_summary.evaluate_material_fit(sp, materials)}
                for sp in rows
            ]

        def _pack_legacy_fixture(base_s, rows, max_bytes=1536):
            items = _make_recipe_items(rows)
            raw = deepcopy(base_s)
            raw["compatible_recipes"] = [
                capability_summary._build_compact_card(
                    it,
                    scope="run",
                    bound_tools=bound_lead,
                    can_instantiate_recipe=True,
                    current=True,
                    scope_info=None,
                    dep_state_by_key={},
                    layout_mode="legacy",
                    ranking_mode="legacy",
                )
                for it in items
            ]
            fitted = capability_summary.fit_summary_to_budget(raw, max_bytes)
            if isinstance(fitted.get("compatible_recipes"), list):
                fitted["compatible_recipes"] = capability_summary._compact_candidate_recipes_in_budget(
                    fitted["compatible_recipes"], items,
                )
            return fitted

        # 1. Production pack_discovery_summary path + exact Study 2 card savings (556 -> 508 B, 48 B saved)
        rec_items = _make_recipe_items(specs)
        packed_prod = capability_summary.pack_discovery_summary(
            scope="run",
            status_counts=old_sum["counts"],
            entries=old_sum["entries"],
            changed_items=[],
            ranked_methods=[
                {
                    "row": {"kind": "method", "reference": "derive-record-coverage@2", "cost_class": "local_cpu", "inputs": {"source": {}}, "status": "available"},
                    "material_fit": {"state": "matched"},
                },
                {
                    "row": {"kind": "method", "reference": "run-record-coverage@1", "cost_class": "local_cpu", "inputs": {"cohort": {}, "evidence": {}, "spec": {}}, "status": "available"},
                    "material_fit": {"state": "matched"},
                },
            ],
            ranked_skills=[
                {"row": {"kind": "skill", "reference": s["ref"], "use": "knowledge_only"}, "material_fit": {"state": "matched"}}
                for s in old_sum["top_skills"]
            ],
            ranked_recipes=rec_items,
            bound_tools=bound_lead,
            can_instantiate_recipe=True,
            current=True,
            layout_mode="legacy",
            ranking_mode="legacy",
            max_bytes=1536,
        )
        new_recipes = packed_prod["compatible_recipes"]
        self.assertEqual(capability_summary._byte_size(new_recipes), 508)
        self.assertEqual([c["slots"] for c in new_recipes], [5, 3, 3])
        self.assertTrue(all(c.get("candidate_only") is True and "title" not in c for c in new_recipes))
        self.assertEqual([c["mat"] for c in new_recipes], ["ambiguous_material"] * 3)

        new_sum = _pack_legacy_fixture(old_sum, specs, 1536)
        self.assertEqual(capability_summary._byte_size(old_sum) - capability_summary._byte_size(new_sum), 48)

        old_rec_mats = [e["material_state"] for e in v62_lead.measure_discovery_budget({"capability_summary": old_sum})["delivered_entries"] if e["kind"] == "recipe"]
        new_rec_mats = [e["material_state"] for e in v62_lead.measure_discovery_budget({"capability_summary": new_sum})["delivered_entries"] if e["kind"] == "recipe"]
        self.assertEqual(old_rec_mats, ["unknown", "unknown", "unknown"])
        self.assertEqual(new_rec_mats, ["ambiguous_material", "ambiguous_material", "ambiguous_material"])

        # 2. Explicit Stage 1 fold priority on tight re-fitting (e.g. pagination): mat -> slots -> candidate_only LAST
        full_sz = capability_summary._byte_size(new_sum)
        f_mat = capability_summary.fit_summary_to_budget(new_sum, full_sz - 20)
        self.assertEqual(len(f_mat["compatible_recipes"]), 3)
        self.assertTrue(all("mat" not in c and c.get("slots") in (5, 3) and c.get("candidate_only") is True for c in f_mat["compatible_recipes"]))

        f_slots = capability_summary.fit_summary_to_budget(new_sum, capability_summary._byte_size(f_mat) - 5)
        self.assertEqual(len(f_slots["compatible_recipes"]), 3)
        self.assertTrue(all("mat" not in c and "slots" not in c and c.get("candidate_only") is True for c in f_slots["compatible_recipes"]))

        f_all = capability_summary.fit_summary_to_budget(new_sum, capability_summary._byte_size(f_slots) - 5)
        self.assertEqual(len(f_all["compatible_recipes"]), 3)
        self.assertEqual(len(f_all["top_skills"]), 3)
        self.assertTrue(all("candidate_only" not in c and "ref" in c for c in f_all["compatible_recipes"]))

        # 3. Exhaustive 1,025-point tight-budget scan (512..1,536 B) across 4 views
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
                o_refs = [(e["kind"], e["ref"], e.get("action")) for e in v62_lead.measure_discovery_budget({"capability_summary": fo, "module_catalog": o_mods})["delivered_entries"]]
                n_refs = [(e["kind"], e["ref"], e.get("action")) for e in v62_lead.measure_discovery_budget({"capability_summary": fn, "module_catalog": n_mods})["delivered_entries"]]
                it = iter(n_refs)
                self.assertTrue(all(r in it for r in o_refs), f"{label} budget={b} lost/reordered refs/actions")
                self.assertGreaterEqual(
                    len(fn.get("compatible_recipes") or ()),
                    len(fo.get("compatible_recipes") or ()),
                    f"{label} budget={b} lost surviving candidate_only card",
                )

        # 4. Short-title guard (mid-length keeps candidate_only+mat, drops slots; tiny 2-char title keeps original card)
        short_sp = deepcopy(specs[0])
        short_sp["reference"] = "prior-workflow-candidate-instrument-series-11111111@v-11111111"
        short_sp["title"] = "Prior workflow candidate: instrument-series@1"
        short_sp["inputs"] = {"series": short_sp["inputs"]["cohort"]}
        short_old = {"ref": short_sp["reference"], "title": short_sp["title"], "entry": "gx_instantiate_recipe"}
        short_new = capability_summary._compact_candidate_recipes_in_budget(
            [deepcopy(short_old)],
            [{"row": short_sp, "material_fit": {"state": "ambiguous_material"}}],
        )[0]
        self.assertLessEqual(capability_summary._byte_size(short_new), capability_summary._byte_size(short_old))
        self.assertTrue(short_new.get("candidate_only") is True)
        self.assertEqual(short_new.get("mat"), "ambiguous_material")
        self.assertNotIn("slots", short_new)

        tiny_sp = deepcopy(short_sp)
        tiny_sp["reference"] = "r1@1"
        tiny_sp["title"] = "r1"
        tiny_old = {"ref": "r1@1", "title": "r1", "entry": "gx_instantiate_recipe"}
        tiny_new = capability_summary._compact_candidate_recipes_in_budget(
            [deepcopy(tiny_old)],
            [{"row": tiny_sp, "material_fit": {"state": "matched"}}],
        )[0]
        self.assertEqual(tiny_new, tiny_old)

        joint_mod = deepcopy(modules[0])
        while capability_summary._byte_size([joint_mod]) < 211:
            joint_mod["purpose"] += "x"
        target_old_sum = deepcopy(old_sum)
        target_old_sum["compatible_recipes"] = [short_old]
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

        # 5. Full 24-case cross-product through pack_discovery_summary: (3 candidates + 3 saved) x 2 rankings x 2 layouts = 24
        saved_rows = []
        for idx, sp in enumerate(specs, 1):
            srow = deepcopy(sp)
            srow.pop("candidate_only", None)
            srow["reference"] = f"curated-sabio-coverage-{idx}@1"
            srow["title"] = f"Curated SABIO coverage check #{idx}"
            saved_rows.append(srow)
        total_cases = 0
        changed = 0
        unchanged = 0
        for row in [*specs, *saved_rows]:
            mfit = capability_summary.evaluate_material_fit(row, materials)
            item = {"row": row, "material_fit": mfit}
            for rk in ("legacy", "a2"):
                for ly in ("legacy", "a3"):
                    total_cases += 1
                    packed = capability_summary.pack_discovery_summary(
                        scope="run",
                        status_counts={"compatible_recipes": 1},
                        entries={"recipes": "gx_instantiate_recipe"},
                        changed_items=[],
                        ranked_unified=[item] if ly == "a3" else None,
                        ranked_recipes=[item] if ly == "legacy" else None,
                        bound_tools=frozenset({"gx_instantiate_recipe"}),
                        can_instantiate_recipe=True,
                        current=True,
                        layout_mode=ly,
                        ranking_mode=rk,
                        max_bytes=1536,
                    )
                    card = packed["discovery"]["cards"][0] if ly == "a3" else packed["compatible_recipes"][0]
                    if bool(row.get("candidate_only")) and rk == "legacy" and ly == "legacy":
                        self.assertNotIn("title", card)
                        self.assertTrue(card.get("candidate_only") is True)
                        self.assertEqual(card.get("slots"), len(row["inputs"]))
                        self.assertEqual(card.get("mat"), "ambiguous_material")
                        changed += 1
                    else:
                        expected_old = _legacy_recipe_card(row, mfit, layout_mode=ly, ranking_mode=rk)
                        self.assertEqual(card, expected_old)
                        unchanged += 1
        self.assertEqual(total_cases, 24)
        self.assertEqual(changed, 3)
        self.assertEqual(unchanged, 21)

        # 6. Codex R02 §1 mixed-recipe regression A: 1 auto candidate + 2 long UTF-8 saved recipes at 1,536 B
        sp_utf8 = deepcopy(specs)
        for idx, (rref, ch, ltr) in enumerate([("aaa@1", "甲", "A"), ("bbb@1", "乙", "B")], 1):
            sp_utf8[idx].pop("candidate_only", None)
            sp_utf8[idx]["reference"] = rref
            sp_utf8[idx]["title"] = ch * 35 + ltr * 4 + "🔬" * 25
        old_utf8_sum = deepcopy(old_sum)
        old_utf8_sum["compatible_recipes"] = [
            _legacy_recipe_card(sp, capability_summary.evaluate_material_fit(sp, materials), layout_mode="legacy", ranking_mode="legacy")
            for sp in sp_utf8
        ]
        old_utf8_fitted = capability_summary.fit_summary_to_budget(old_utf8_sum, 1536)
        _, pkt_old_utf8 = v62_lead.deliver(None, {"capability_summary": old_utf8_fitted, "module_catalog": deepcopy(modules)}, 100000)
        mb_old_utf8 = v62_lead.measure_discovery_budget(pkt_old_utf8)
        self.assertEqual(mb_old_utf8["delivered_module_refs"], ["data_inventory@1"])

        new_utf8_fitted = _pack_legacy_fixture(old_sum, sp_utf8, 1536)
        _, pkt_new_utf8 = v62_lead.deliver(None, {"capability_summary": new_utf8_fitted, "module_catalog": deepcopy(modules)}, 100000)
        mb_new_utf8 = v62_lead.measure_discovery_budget(pkt_new_utf8)
        self.assertEqual(mb_new_utf8["delivered_module_refs"], ["data_inventory@1"])
        self.assertEqual(
            [(e["kind"], e["ref"], e.get("action")) for e in mb_new_utf8["delivered_entries"]],
            [(e["kind"], e["ref"], e.get("action")) for e in mb_old_utf8["delivered_entries"]],
        )
        self.assertLessEqual(mb_new_utf8["combined_bytes"], mb_old_utf8["combined_bytes"])
        self.assertLessEqual(mb_new_utf8["combined_bytes"], 1536)
        utf8_cand0 = pkt_new_utf8["capability_summary"]["compatible_recipes"][0]
        self.assertTrue(utf8_cand0.get("candidate_only") is True and utf8_cand0.get("mat") == "ambiguous_material")

        # 7. Codex R02 §1 mixed-recipe regression B: 2 auto candidates + 1 short-titled saved recipe at 1,200 B
        sp_mixed_short = deepcopy(specs)
        sp_mixed_short[2].pop("candidate_only", None)
        sp_mixed_short[2]["reference"] = "benchmark@1"
        sp_mixed_short[2]["title"] = "Curated coverage"
        fitted_mixed_short = _pack_legacy_fixture(old_sum, sp_mixed_short, 1200)
        self.assertLessEqual(capability_summary._byte_size(fitted_mixed_short), 1200)
        bench_card = next(c for c in fitted_mixed_short["compatible_recipes"] if c["ref"] == "benchmark@1")
        self.assertEqual(bench_card.get("title"), "Curated coverage")
        cand_cards = [c for c in fitted_mixed_short["compatible_recipes"] if c["ref"] != "benchmark@1"]
        self.assertEqual(len(cand_cards), 2)
        self.assertTrue(all(c.get("candidate_only") is True and "slots" in c for c in cand_cards))

        # 8. Codex R03 §1: Human-only recipes must NEVER sacrifice human titles to squeeze in a previously-unshown module
        static_idx = json.loads((_GX_H_ROOT / "config" / "static_catalog_index.json").read_text(encoding="utf-8"))
        rm_by_ref = {
            f"{(m.get('declaration') or m).get('module_id')}@{(m.get('declaration') or m).get('version')}": (m.get("declaration") or m)
            for m in static_idx["research_modules"]
        }
        disc_mod = v62_catalog._module_summary(rm_by_ref["discriminating_experiment@1"])
        human_only_rows = [
            {
                "kind": "recipe",
                "reference": f"curated-sabio-coverage-validation-run-final-{i}@1",
                "title": f"Curated SABIO coverage check #{i}",
                "status": "available",
                "inputs": {"source": {}},
            }
            for i in (1, 2, 3)
        ]
        human_old_cs = deepcopy(old_sum)
        human_old_cs["compatible_recipes"] = [
            {"ref": r["reference"], "title": r["title"], "entry": "gx_instantiate_recipe"}
            for r in human_only_rows
        ]
        human_new_cs = _pack_legacy_fixture(old_sum, human_only_rows, 1536)
        _, pkt_h_old = v62_lead.deliver(None, {"capability_summary": human_old_cs, "module_catalog": [deepcopy(disc_mod)]}, 100000)
        _, pkt_h_new = v62_lead.deliver(None, {"capability_summary": human_new_cs, "module_catalog": [deepcopy(disc_mod)]}, 100000)
        self.assertEqual(pkt_h_new, pkt_h_old)
        self.assertEqual(v62_lead.measure_discovery_budget(pkt_h_new)["delivered_module_refs"], [])
        self.assertEqual(
            [c.get("title") for c in pkt_h_new["capability_summary"]["compatible_recipes"]],
            [f"Curated SABIO coverage check #{i}" for i in (1, 2, 3)],
        )

        # 9. Codex R03 §2: Study 2 three auto-candidates + 211 B module keep mat="ambiguous_material" on BOTH direct & paginated deliver
        s2_brief_old = {
            "run_id": "gxr_step13_s2_check",
            "scope": "run",
            "goal_version": 1,
            "goal": "Study 2 coverage analysis on fresh site dataset.",
            "head": "gxcx_step13_s2",
            "research_effort": "standard",
            "budget": {"tokens": 100000, "job_submissions": 20},
            "trigger": {"since_cursor": 0, "through_cursor": 571},
            "evidence_refs": [],
            "materials": [],
            "capabilities": [],
            "branches": [],
            "nodes": [],
            "claims": [],
            "capability_summary": deepcopy(old_sum),
            "module_catalog": [deepcopy(joint_mod)],
            "observations": [{"artifact_ref": f"gxa_obs_{i}", "summary": "x" * 160} for i in range(40)],
        }
        s2_brief_new = deepcopy(s2_brief_old)
        s2_brief_new["capability_summary"] = deepcopy(new_sum)

        class _MemArtSvc:
            def __init__(self, _conn):
                pass
            def stage_bytes(self, **kw):
                return {"staged": kw["expected_sha256"]}

        orig_art_svc = v62_lead.ArtifactService
        v62_lead.ArtifactService = _MemArtSvc
        try:
            for pkt_limit, expect_paged in ((65536, False), (6144, True)):
                _, po = v62_lead.deliver(None, deepcopy(s2_brief_old), pkt_limit, staged=[])
                _, pn = v62_lead.deliver(None, deepcopy(s2_brief_new), pkt_limit, staged=[])
                self.assertEqual("full_brief_ref" in pn, expect_paged)
                mo = v62_lead.measure_discovery_budget(po)
                mn = v62_lead.measure_discovery_budget(pn)
                self.assertEqual(
                    [(e["kind"], e["ref"], e.get("action")) for e in mn["delivered_entries"]],
                    [(e["kind"], e["ref"], e.get("action")) for e in mo["delivered_entries"]],
                )
                self.assertEqual(mn["delivered_module_refs"], [])
                self.assertLessEqual(mn["combined_bytes"], mo["combined_bytes"])
                self.assertEqual(
                    [e["material_state"] for e in mn["delivered_entries"] if e["kind"] == "recipe"],
                    ["ambiguous_material"] * 3,
                )
        finally:
            v62_lead.ArtifactService = orig_art_svc

        # 10. Codex R03 §3: Empty `{}` capability_summary counts its 2 serialized bytes (5 modules, 1,291 B <= 1,536 B)
        mod_order = [
            "arxiv_investigation@1",
            "data_inventory@1",
            "discriminating_experiment@1",
            "publication_discovery@1",
            "hypothesis_space@1",
            "scholarly_investigation@1",
        ]
        mods6 = [v62_catalog._module_summary(rm_by_ref[k]) for k in mod_order]
        self.assertEqual(capability_summary._byte_size(mods6), 1536)
        _, pkt_empty_cs = v62_lead.deliver(None, {"capability_summary": {}, "module_catalog": deepcopy(mods6)}, 65536)
        mb_empty_cs = v62_lead.measure_discovery_budget(pkt_empty_cs)
        self.assertEqual(len(pkt_empty_cs["module_catalog"]), 5)
        self.assertEqual(mb_empty_cs["combined_bytes"], 1291)
        self.assertLessEqual(mb_empty_cs["combined_bytes"], 1536)
        _, pkt_no_cs = v62_lead.deliver(None, {"module_catalog": deepcopy(mods6)}, 65536)
        self.assertEqual(len(pkt_no_cs["module_catalog"]), 6)
        self.assertEqual(v62_lead.measure_discovery_budget(pkt_no_cs)["combined_bytes"], 1536)

    def test_04_three_dimension_orthogonality_creation_maturity_evidence(self):
        """3-Dimension Orthogonality on a SINGLE shared DB with real independent verifier & non-empty ReportView."""
        with tempfile.TemporaryDirectory(prefix="gx_step13_3dim_") as tmp:
            td = Path(tmp)
            ws = td / "shared_ws"
            f_a = _write_telemetry(td / "site_a.json", site_id="SA", m1=10.0)
            f_b = _write_telemetry(td / "site_b.json", site_id="SB", m1=20.0)
            f_bad = _write_telemetry(td / "site_bad.json", site_id="SBAD", m1=20.0, sub_scale=1.5)
            f_drop = _write_telemetry(td / "site_drop.json", site_id="SDROP", m1=20.0, dropout_sub_b=True)
            f_spec = _write_meter_spec(td / "meter_spec.json", site_id="SB", tolerance_kwh=0.05)
            f_c = _write_telemetry(td / "site_c.json", site_id="SC", m1=30.0)

            claim_text = "Site SB balance holds for single window; multi-site generalization remains insufficient without replication."
            ws_budget = {
                "job_submissions": 50, "worker_tasks": 100, "cpu_seconds": 3600,
                "api_calls": 120, "tokens": 300000, "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 4,
            }
            with ResearchStudy(
                ws,
                spec_updates={
                    "project": "step13-3dim-proj",
                    "research_effort": "medium",
                    "workspace_budget": ws_budget,
                    "capabilities": [METER_INGEST_CAP, METER_BALANCE_CAP],
                    "input_files": [
                        {"path": str(f_a), "role": "raw_telemetry_a"},
                        {"path": str(f_b), "role": "raw_telemetry_b"},
                        {"path": str(f_bad), "role": "raw_telemetry_bad"},
                        {"path": str(f_drop), "role": "raw_telemetry_drop"},
                        {"path": str(f_spec), "role": "meter_spec"},
                    ],
                },
            ) as s:
                s.call(s.lead, v62_native.QUERY, {"kind": "all", "limit": 5}, "q0")
                raw_a, raw_b, raw_bad, raw_drop, spec_ref = s.materials[:5]

                # 1) Execute conserved formal pipeline on raw_b + spec_ref (invokes REAL independent verifier!)
                d0 = s.call(
                    s.lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Run formal telemetry ingest and conservation balance on Site SB.",
                            "evidence_refs": [raw_b, spec_ref],
                            "ops": [
                                _make_branch("b_formal", budget_jobs=3),
                                {
                                    "op": "add_node",
                                    "node": "local:n_ingest_ok",
                                    "branch": "local:b_formal",
                                    "capability": METER_INGEST_CAP,
                                    "inputs": [{"role": "raw_telemetry", "ref": raw_b}],
                                    "parameters": {},
                                    "question": "Ingest conserved Site SB telemetry.",
                                },
                                {
                                    "op": "add_node",
                                    "node": "local:n_bal_ok",
                                    "branch": "local:b_formal",
                                    "capability": METER_BALANCE_CAP,
                                    "inputs": [
                                        {"role": "telemetry_series", "ref": "local:n_ingest_ok"},
                                        {"role": "meter_spec", "ref": spec_ref},
                                    ],
                                    "parameters": {},
                                    "question": "Verify Site SB energy conservation.",
                                },
                            ],
                        }
                    },
                    "d-formal",
                )
                nid_ingest_ok = d0["aliases"]["local:n_ingest_ok"]
                nid_bal_ok = d0["aliases"]["local:n_bal_ok"]
                st_ing = s.settle(nid_ingest_ok)
                self.assertEqual(st_ing["status"], "SUCCEEDED")
                ingest_ok_ref = st_ing["result_ref"]
                st_bal_ok = s.settle(nid_bal_ok)
                self.assertEqual(st_bal_ok["status"], "SUCCEEDED")
                bal_ok_ref = st_bal_ok["result_ref"]
                lead = s.next_actor("run")

                # Verify REAL independent verifier emitted VERIFIED + consumption_gate ELIGIBLE
                ok_consume = consumption_gate.check_artifact_consumable(
                    s.conn,
                    s.run_id,
                    bal_ok_ref,
                    consumer_capability="downstream-check@1",
                    consumption_path="named_port",
                    output_name="balance.json",
                )
                self.assertTrue(ok_consume["eligible"], ok_consume)

                # Read bal_ok_ref first, then stage & adopt a REAL identifiable claim bound to bal_ok_ref!
                s.call(lead, "gx_read_artifact", {"ref": bal_ok_ref}, "read-bal-ok")
                staged_claim = s.call(
                    lead,
                    v6_native.STAGE,
                    {
                        "statement": claim_text,
                        "level": "insufficient",
                        "scope": "Site SB telemetry",
                        "criteria": "Conservation residual stays within meter specification tolerance.",
                        "limitations": "Single site SB window",
                        "rationale": "Independent conservation verifier confirmed balanced energy conservation on Site SB.",
                        "evidence_refs": [raw_b, bal_ok_ref],
                    },
                    "stage-sb-claim",
                )
                claim_ref = staged_claim["claim_ref"]
                dec_adopt = s.call(
                    lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Adopt verified Site SB conservation claim.",
                            "evidence_refs": [raw_b, bal_ok_ref, claim_ref],
                            "ops": [_make_branch("b_claim_wake", budget_jobs=1)],
                        }
                    },
                    "adopt-sb-claim",
                )
                lead = s.next_actor("run")

                # Snapshot REAL persisted 4-layer Evidence (Execution/Verification from DB, Observation from balance.json,
                # Judgment from v6_claims.read_revision & v6_claims.current) BEFORE Maturity upgrade!
                seq_before_save = int(s.conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (s.run_id,)).fetchone()[0])
                snap_before_save = _read_real_evidence_snapshot(
                    s.conn, s.run_id, as_of_seq=seq_before_save, output_ref=bal_ok_ref, claim_ref=claim_ref,
                )
                self.assertGreaterEqual(snap_before_save["execution"].succeeded_count, 2)
                self.assertEqual(snap_before_save["verification"].verified_count, 1)
                self.assertEqual(snap_before_save["verification"].contradicted_count, 0)
                self.assertFalse(snap_before_save["verification"].has_execution_verification_divergence)
                self.assertEqual(snap_before_save["observation_doc"]["site_id"], "SB")
                self.assertEqual(snap_before_save["observation_doc"]["status"], "conserved")
                self.assertEqual(snap_before_save["observation_doc"]["conservation_residual_kwh"], 0.0)
                self.assertIsNotNone(snap_before_save["claim_rev"])
                self.assertEqual(snap_before_save["claim_rev"]["statement"], claim_text)
                self.assertIn(bal_ok_ref, snap_before_save["claim_rev"]["evidence_refs"])
                self.assertIn(raw_b, snap_before_save["claim_rev"]["evidence_refs"])
                self.assertEqual(len(snap_before_save["current_claims"]), 1)
                self.assertEqual(snap_before_save["current_claims"][0]["statement"], claim_text)

                # 2) Maturity upgrade #1 (gx_save_recipe) MUST NOT alter ANY real persisted Evidence layer!
                saved = s.call(
                    lead,
                    v6_recipes.SAVE,
                    {
                        "recipe_id": "step13-meter-rec",
                        "version": "1",
                        "title": "Meter telemetry ingest recipe",
                        "nodes": [{"slot": "ingest", "node_id": nid_ingest_ok}],
                        "inputs": [{"name": "raw_telemetry", "artifact_ref": raw_b}],
                        "id_alignment": "site_id",
                        "missing_values": "none",
                        "units": "kWh",
                    },
                    "save-rec",
                )
                self.assertEqual(saved["reference"], "step13-meter-rec@1")
                seq_after_save = int(s.conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (s.run_id,)).fetchone()[0])
                snap_after_save = _read_real_evidence_snapshot(
                    s.conn, s.run_id, as_of_seq=seq_after_save, output_ref=bal_ok_ref, claim_ref=claim_ref,
                )
                self.assertEqual(snap_before_save, snap_after_save)

                # Advance Lead once so gx_instantiate_recipe is bound in frozen tool_names_json
                s.call(lead, v6_native.DECIDE, {"decision": draft(_make_branch("b_post", budget_jobs=1))}, "d-post")
                lead = s.next_actor("run")

                # 3) Creation vs Evidence: zero-parent pure computation (inputs=[]) -> ORIGIN_UNPROVEN
                #    BOTH sides nailed: compute path ALLOWED, formal require_origins REFUSED!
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
                self.assertEqual(
                    v62_sources.EvidenceQuery.current(s.conn, s.run_id, lead.thread).source(x_pure).reason_code,
                    "ORIGIN_UNPROVEN",
                )
                with self.assertRaises(ScopeDenied):
                    derived_handoff.require_origins(s.conn, s.run_id, [x_pure], recipient=lead.thread)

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

                # 4) Same-origin vs independent source: BOTH formal job (ingest_ok_ref) AND ad-hoc copy (x_copy_b)
                #    consume the EXACT SAME original raw_b!
                copy_code = (
                    "from pathlib import Path\n"
                    "Path(OUTPUT_PATH).write_bytes(Path(INPUTS[0]['path']).read_bytes())\n"
                )
                x_copy_b = s.call(
                    lead,
                    "gx_python_transform",
                    {"inputs": [raw_b], "code": copy_code, "output_filename": "raw_b_copy.json"},
                    "xf-copy-b",
                )["artifact_ref"]
                # Also create an ad-hoc transform from non-retracted raw_a for closed-run draft export check
                x_copy_a = s.call(
                    lead,
                    "gx_python_transform",
                    {"inputs": [raw_a], "code": copy_code, "output_filename": "raw_a_copy.json"},
                    "xf-copy-a",
                )["artifact_ref"]
                self.assertNotEqual(x_copy_b, raw_b)
                env_raw_b = object_envelope.project_object(s.conn, s.run_id, raw_b)
                env_copy_b = object_envelope.project_object(s.conn, s.run_id, x_copy_b)
                self.assertEqual(env_copy_b.sha256, env_raw_b.sha256)
                self.assertIn(raw_b, env_copy_b.same_content_siblings)
                self.assertIn(x_copy_b, env_raw_b.same_content_siblings)
                # Formal ingest output + ad-hoc copy share the SINGLE root origin raw_b (count stays 1!)
                self.assertEqual(_root_origins(s.conn, s.run_id, [raw_b, ingest_ok_ref]), {raw_b})
                self.assertEqual(_root_origins(s.conn, s.run_id, [raw_b, ingest_ok_ref, x_copy_b]), {raw_b})
                # Adding genuinely independent original raw_a increases distinct root origin count 1 -> 2!
                self.assertEqual(_root_origins(s.conn, s.run_id, [raw_b, ingest_ok_ref, x_copy_b, raw_a]), {raw_b, raw_a})

                # 5) Fixed formal package (org.gx.meter-energy-audit@1.0.0) + varying Evidence (CONTRADICTED &
                #    UNASSESSED & SOURCE_RETRACTED): downstream eligibility changes, package Maturity NEVER changes!
                catalog_before_ev = [(g["capability_version"], g.get("plugin")) for g in goal_plugins.catalog(s.conn, s.run_id)]

                d_ev = s.call(
                    lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Run same formal package on anomaly & dropout telemetry to vary Evidence only.",
                            "evidence_refs": [raw_bad, raw_drop, spec_ref],
                            "ops": [
                                _make_branch("b_ev_vary", budget_jobs=5),
                                {
                                    "op": "add_node",
                                    "node": "local:n_ing_bad",
                                    "branch": "local:b_ev_vary",
                                    "capability": METER_INGEST_CAP,
                                    "inputs": [{"role": "raw_telemetry", "ref": raw_bad}],
                                    "parameters": {},
                                    "question": "Ingest anomaly telemetry.",
                                },
                                {
                                    "op": "add_node",
                                    "node": "local:n_bal_bad",
                                    "branch": "local:b_ev_vary",
                                    "capability": METER_BALANCE_CAP,
                                    "inputs": [
                                        {"role": "telemetry_series", "ref": "local:n_ing_bad"},
                                        {"role": "meter_spec", "ref": spec_ref},
                                    ],
                                    "parameters": {},
                                    "question": "Evaluate anomaly conservation.",
                                },
                                {
                                    "op": "add_node",
                                    "node": "local:n_ing_drop",
                                    "branch": "local:b_ev_vary",
                                    "capability": METER_INGEST_CAP,
                                    "inputs": [{"role": "raw_telemetry", "ref": raw_drop}],
                                    "parameters": {},
                                    "question": "Ingest dropout telemetry.",
                                },
                                {
                                    "op": "add_node",
                                    "node": "local:n_bal_drop",
                                    "branch": "local:b_ev_vary",
                                    "capability": METER_BALANCE_CAP,
                                    "inputs": [
                                        {"role": "telemetry_series", "ref": "local:n_ing_drop"},
                                        {"role": "meter_spec", "ref": spec_ref},
                                    ],
                                    "parameters": {},
                                    "question": "Evaluate dropout conservation.",
                                },
                            ],
                        }
                    },
                    "d-ev-vary",
                )
                self.assertEqual(s.settle(d_ev["aliases"]["local:n_ing_bad"])["status"], "SUCCEEDED")
                bal_bad_ref = s.settle(d_ev["aliases"]["local:n_bal_bad"])["result_ref"]
                self.assertEqual(s.settle(d_ev["aliases"]["local:n_ing_drop"])["status"], "SUCCEEDED")
                bal_drop_ref = s.settle(d_ev["aliases"]["local:n_bal_drop"])["result_ref"]
                lead = s.next_actor("run")

                # Same formal package now shows VERIFIED=1, CONTRADICTED=1, UNASSESSED=1 & divergence=True!
                layers_ev = object_envelope.project_evidence_layers(s.conn, s.run_id)
                self.assertEqual(layers_ev.verification.verified_count, 1)
                self.assertEqual(layers_ev.verification.contradicted_count, 1)
                self.assertEqual(layers_ev.verification.unassessed_count, 1)
                self.assertTrue(layers_ev.verification.has_execution_verification_divergence)

                # Consumption eligibility flips from eligible=True (VERIFIED) -> blocked (CONTRADICTED / UNASSESSED)
                for bad_ref in (bal_bad_ref, bal_drop_ref):
                    with self.assertRaises(consumption_gate.ConsumptionEligibilityBlocked):
                        consumption_gate.check_artifact_consumable(
                            s.conn,
                            s.run_id,
                            bad_ref,
                            consumer_capability="downstream-check@1",
                            consumption_path="named_port",
                            output_name="balance.json",
                        )

                # Snapshot historical pre-retraction cursor BEFORE retracting raw_b (separates history vs current!)
                seq_pre_retract = int(s.conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (s.run_id,)).fetchone()[0])
                hist_before_retract = object_envelope.project_evidence_layers(s.conn, s.run_id, as_of_seq=seq_pre_retract)

                # Retract raw_b -> x_copy_b becomes SOURCE_RETRACTED and formal/transform gates refuse it;
                # historical cursor snapshot stays immutable while live EvidenceQuery flips to SOURCE_RETRACTED!
                _retract_source_artifact(s.conn, s.run_id, raw_b)
                self.assertEqual(
                    object_envelope.project_evidence_layers(s.conn, s.run_id, as_of_seq=seq_pre_retract),
                    hist_before_retract,
                )
                self.assertEqual(
                    v62_sources.EvidenceQuery.current(s.conn, s.run_id, lead.thread).source(x_copy_b).reason_code,
                    "SOURCE_RETRACTED",
                )
                with self.assertRaises(ScopeDenied):
                    derived_handoff.require_origins(s.conn, s.run_id, [x_copy_b], recipient=lead.thread)
                with self.assertRaises(ScopeDenied):
                    python_transform.require_no_retracted_transforms(s.conn, s.run_id, [x_copy_b], recipient=lead.thread)

                # Package Maturity unchanged across VERIFIED / CONTRADICTED / UNASSESSED / SOURCE_RETRACTED!
                catalog_after_ev = [(g["capability_version"], g.get("plugin")) for g in goal_plugins.catalog(s.conn, s.run_id)]
                self.assertEqual(catalog_before_ev, catalog_after_ev)

                # Unclosed run refuses project_drafts.export_draft
                with self.assertRaises(ScopeDenied):
                    project_drafts.export_draft(s.conn, s.run_id, x_copy_a)

                # 6) Close Study 1 cleanly -> export closed-run project_draft on non-retracted x_copy_a (Maturity upgrade #2)
                #    -> independently re-read real DB/CAS Evidence snapshot & x_copy_a provenance BEFORE vs AFTER export!
                s.call(
                    lead,
                    v6_native.CLOSE,
                    {
                        "conclusion": claim_text,
                        "evidence_refs": [raw_a, bal_ok_ref],
                        "claim_refs": [claim_ref],
                        "stop_reason": "SCIENTIFIC_COMPLETION",
                    },
                    "close-s1",
                )
                s.advance()
                self.assertEqual(
                    s.conn.execute("SELECT status FROM v6_goals WHERE run_id=?", (s.run_id,)).fetchone()[0],
                    "CLOSED",
                )
                seq_closed = int(s.conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (s.run_id,)).fetchone()[0])
                snap_before_draft = _read_real_evidence_snapshot(
                    s.conn, s.run_id, as_of_seq=seq_closed, output_ref=bal_ok_ref, claim_ref=claim_ref,
                )
                ev_copy_a_before = v62_sources.EvidenceQuery.current(s.conn, s.run_id, lead.thread).source(x_copy_a)
                draft_doc = project_drafts.export_draft(s.conn, s.run_id, x_copy_a, draft_id="step13_copy_a")
                self.assertEqual(draft_doc["draft_id"], "step13_copy_a")
                seq_after_draft = int(s.conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (s.run_id,)).fetchone()[0])
                snap_after_draft = _read_real_evidence_snapshot(
                    s.conn, s.run_id, as_of_seq=seq_after_draft, output_ref=bal_ok_ref, claim_ref=claim_ref,
                )
                ev_copy_a_after = v62_sources.EvidenceQuery.current(s.conn, s.run_id, lead.thread).source(x_copy_a)
                self.assertEqual(snap_before_draft, snap_after_draft)
                self.assertEqual(ev_copy_a_before, ev_copy_a_after)
                run1_id = s.run_id

            # 7) Launch Study 2 in the EXACT SAME shared state DB (ws/state/gx.db) with fresh material f_c!
            cfg2 = ws / "goal_study2.json"
            budget = {
                "job_submissions": 20, "worker_tasks": 48, "cpu_seconds": 1200,
                "api_calls": 48, "tokens": 120000, "gpu_jobs": 0, "gpu_minutes": 0, "wall_hours": 2,
            }
            cfg2.write_text(json.dumps({
                "project": "step13-3dim-proj",
                "workspace": {"objective_scope": "run"},
                "research_effort": "medium",
                "capabilities": [METER_INGEST_CAP, METER_BALANCE_CAP],
                "input_files": [{"role": "raw_telemetry_c", "path": str(f_c)}],
                "run_budget": budget,
                "workspace_budget": ws_budget,
                "turn_token_budget": 1000,
            }), encoding="utf-8")
            cmd2 = [
                sys.executable, "-B", str(PRODUCT / "bin/gx-p0"), "research",
                "--state", str(ws / "state"),
                "--goal", "Audit energy conservation on fresh Site SC telemetry.",
                "--goal-config", str(cfg2),
                "--run-key", "step13-study2-shared-db",
                "--timeout", "0.001",
            ]
            res2 = subprocess.run(cmd2, env={**os.environ, "GX_CODEX_OFFLINE": "1"}, text=True, capture_output=True, timeout=30)
            self.assertIn(res2.returncode, {0, 75}, f"Study 2 launch failed: {res2.stderr}\n{res2.stdout}")
            run2_id = json.loads(res2.stdout)["run_id"]
            self.assertNotEqual(run2_id, run1_id)

            # Inspect the SINGLE shared state/gx.db directly
            conn_shared = store.open_store(ws / "state" / "gx.db")
            try:
                proj_rows = conn_shared.execute(
                    "SELECT run_id, project_ref FROM runs WHERE run_id IN (?, ?) ORDER BY rowid",
                    (run1_id, run2_id),
                ).fetchall()
                self.assertEqual({r["run_id"] for r in proj_rows}, {run1_id, run2_id})
                self.assertEqual({r["project_ref"] for r in proj_rows}, {"step13-3dim-proj"})

                # Study 1 has its real adopted claim & evidence bindings persisted in the shared DB (via v6_claims API!)
                s1_claims = v6_claims.current(conn_shared, run1_id)
                self.assertEqual(len(s1_claims), 1)
                self.assertEqual(s1_claims[0]["statement"], claim_text)
                self.assertIn(bal_ok_ref, s1_claims[0]["evidence_refs"])
                self.assertIsNotNone(v6_claims.read_revision(conn_shared, run1_id, claim_ref))

                # Study 2 CAN discover Study 1's reusable workflow (saved recipe + candidate_only subgraphs)
                saved_refs = {c["reference"] for c in v6_recipes.cards(conn_shared)}
                self.assertIn("step13-meter-rec@1", saved_refs)
                cands_for_s2 = v6_recipes.visible_candidates(conn_shared, run2_id)
                self.assertTrue(cands_for_s2, "Study 2 should see prior closed Study 1 workflow candidates in shared DB")
                self.assertTrue(all(c["card"].get("candidate_only") is True for c in cands_for_s2))
                self.assertTrue(all(c["source_run"] == run1_id for c in cands_for_s2))

                # Study 2 NEVER inherits Study 1's claim via v6_claims.current/read_revision, events, or candidate cards!
                self.assertEqual(v6_claims.current(conn_shared, run2_id), [])
                self.assertIsNone(v6_claims.read_revision(conn_shared, run2_id, claim_ref))
                s2_leak = conn_shared.execute(
                    "SELECT COUNT(*) FROM events WHERE run_id=? AND payload_json LIKE ?",
                    (run2_id, f"%{claim_text}%"),
                ).fetchone()[0]
                self.assertEqual(s2_leak, 0)
                s2_layers = object_envelope.project_evidence_layers(conn_shared, run2_id)
                self.assertEqual(s2_layers.execution.succeeded_count, 0)
                self.assertNotIn(claim_text, json.dumps([c["card"] for c in cands_for_s2]))
            finally:
                conn_shared.close()

    def test_05_commit_d_tool_descriptions_structure_invariance_and_savings(self):
        """Commit D: description-only slimming keeps OAuth & Kimi structure identical, fixes budget_estimates, & saves >1 KB."""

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

            # Codex Final R01 §2: verify accurate pool & explicit-zero-cap wording on BOTH unwrapped & seated menus!
            open_spec = next(t for t in sp if t["name"] == v62_native.OPEN)
            be_desc = open_spec["inputSchema"]["properties"]["budget_estimates"]["description"]
            self.assertIn("Omit eligible sub_budget compute keys to pool", be_desc, label)
            self.assertIn("Explicit 0 caps usage at zero", be_desc, label)

        # Verify all other critical semantic cues survive prose deduplication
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

        # Also verify live-DB v6_native.tool_specs(conn=..., run_id=...) assembly matches accurate wording
        with tempfile.TemporaryDirectory(prefix="gx_step13_live_tools_") as td_live:
            with ResearchStudy(Path(td_live) / "ws", spec_updates={"research_effort": "deep"}) as s_live:
                live_brief = s_live.brief(s_live.lead)
                live_specs = v6_native.tool_specs(roots.WORKER_TOOLS, live_brief, conn=s_live.conn, run_id=s_live.run_id)
                live_open = next((t for t in live_specs if t["name"] == v62_native.OPEN), None)
                self.assertIsNotNone(live_open)
                live_be_desc = live_open["inputSchema"]["properties"]["budget_estimates"]["description"]
                self.assertIn("Omit eligible sub_budget compute keys to pool", live_be_desc)
                self.assertIn("Explicit 0 caps usage at zero", live_be_desc)


if __name__ == "__main__":
    unittest.main()
