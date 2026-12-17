"""Stage 2B acceptance tests + B2-C7 2x2 offline evaluation harness.

Verifies:
- Stage 2B.0: canonical_json UTF-8 byte meter parity (`capability_summary._byte_size == v62_lead._size`),
  no early-break above 1,536 B, no double `module_catalog` append, discovery always yields to
  counterevidence/questions/handoffs.
- Stage 2B.1:
  * `v6_goal._brief` shift (capability_summary built at end after scientific_assessments, verification,
    untruncated raw_hyp, decision_delta; 100% key-presence identity; through_cursor/snapshot_head_seq intact).
  * B2-C5 (A2): strict positive field-path whitelist (weight 0 on limitations/missing_values/warnings/failures
    while detail/explicit search preserves text), intra-family representative score magnitude, exact
    12-component unified lexicographic tuple with `tie_broken_lexically: true` only when True,
    `selection_weight=0` preserved (`is not None`), `needs_exact_provider` visible disambiguation without
    inflating `authorized`, no-catalog-grant exact `(cap, digest, provider)` pin lookup across 3 reversed
    dual-provider pairs, 4-state material fit over ALL required slots (deletes `roles[:3]`, duplicate-basename,
    grouped dedup, `authorized_lookup`/conditional-required, `object_types_compatible` `is False`/`is None`,
    precedence `missing > ambiguous_material > needs_binding > matched`, >=1 missing slot + remainder count).
  * B2-C6 (A3): ~1.5 KB unified first screen (`discovery.cards`, score-first -> shrink prose -> drop tail
    -> entry_only -> omit, never truncating refs, no 5-way equal split, `truncated: true` + `omitted_count`
    on container), single card reader (`iter_summary_cards`) shared by `project_summary_for_tools` (zero
    read_only bypass), `v62_native` hints, `_previous_ready_map`, and `v62_lead`/`root_delivery` telemetry,
    honest zero-query pure pipeline vs candidate-recovery overhead separation, and ordered `delivered_entries`
    (with explicit `unknown` when unconfirmed).
  * B2-C9 (`research_roles`): author_api -> static_catalog_index -> v62_catalog (omitted on legacy, never
    reusing `module_role`), feeding A2 role-gap matching.
  * Stage 2A non-blocking polish (Claude R03 §2.1): real basename reservation in `python_transform`.
- Stage 2B.2 (B2-C7): Reproducible 4-cell 2x2 offline evaluation (`OldRank+OldLayout`, `A2+OldLayout`,
  `OldRank+A3`, `A2+A3`) + `5729af74` (`recipe_limit=8`) vs unified pool (`recipe_limit=None`) recall diff
  + all 5 counterexamples + paired held-out families (confirmed Hit@1/5 & unknown-as-miss lower bound)
  + Four-Zero hard bottom line.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from gx_core import config, contracts
from gx_core.artifacts import ArtifactService
from gx_core.capabilities import shipped
from gx_core.domain import ids
from gx_core.p0 import (
    capability_summary,
    capability_views,
    catalog_index,
    catalog_resources,
    cli,
    harness_policy,
    python_transform,
    root_delivery,
    roots as p0_roots,
    v62_catalog,
    v62_lead,
    v62_native,
    v6_decisions,
    v6_native,
    v6_recipes,
)
from gx_core.persistence import store
from gx_core.plugins import author_api, catalog as plugin_catalog, loader as plugin_loader, static_catalog_index
from acceptance.harness_refactor.modules.research_study import ResearchStudy
from tests.test_step10_batch1_a0_a1_c_b1 import _clone_closed_run_as_sibling, _write_grid_input


HARNESS_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = HARNESS_ROOT.parent
FROZEN_CONTRACT_DIGEST = "10f2621dac9798d58e0b8b2e2f404d7c3543281b99fc17de1793acdad0a1c142"

LEAD_FULL_TOOLS = frozenset({
    "gx_decide_revision",
    "gx_select_capability",
    "gx_query_catalog",
    "gx_instantiate_recipe",
    "gx_open_module",
    "gx_read_artifact",
    "gx_python_transform",
})

REAL_ARCHIVES = [
    (
        "meter_energy_audit",
        Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx/results/step7-blind-autonomy-oauth-20261215/state/gx.db"),
    ),
    (
        "enzyme_discovery",
        Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx/results/auto-yeast-trehalase-thermostability-deep-oauth-20261204T112553Z/state/gx.db"),
    ),
    (
        "macrocycle_design",
        Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx/results/showcase-gabarap-9hgd-macrocycle-deep-oauth-20261210/state/gx.db"),
    ),
    (
        "nucleic_acid_design",
        Path("/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx-phase1/checks/step4-atp-aptamer-live/state/gx.db"),
    ),
]


def _make_method_row(
    ref: str,
    *,
    purpose: str = "",
    inputs: list[str] | None = None,
    outputs: list[dict] | None = None,
    limitations: str = "",
    missing_values: str = "",
    warnings: str = "",
    method_extra: dict | None = None,
    selection_weight: int | None = None,
    cost_class: str = "local_cpu",
    status: str = "available",
    provider: str = "org.gx.test@1.0.0",
    digest: str | None = None,
    input_slot_specs: list[dict] | None = None,
    input_object_types: dict[str, str] | None = None,
    grouped_inputs: dict | None = None,
    grouped_item_object_type: str | None = None,
    aliases: list[str] | None = None,
    research_roles: list[str] | None = None,
    produces: list[str] | None = None,
) -> dict:
    row = {
        "kind": "method",
        "reference": ref,
        "capability_version": ref,
        "category": "analysis",
        "purpose": purpose,
        "method": {"objective": purpose, "family": ref.split("@")[0], **(method_extra or {})},
        "inputs": list(inputs or ()),
        "outputs": list(outputs or ()),
        "cost_class": cost_class,
        "status": status,
        "execution_granted": status == "available",
        "installation_status": "installed",
        "provider": provider,
        "digest": digest or hashlib.sha256(f"{ref}:{provider}".encode()).hexdigest()[:16],
        "portable_sha256": digest or hashlib.sha256(f"{ref}:{provider}".encode()).hexdigest()[:16],
    }
    if limitations:
        row["limitations"] = limitations
    if missing_values:
        row["missing_values"] = missing_values
    if warnings:
        row["warnings"] = warnings
    if selection_weight is not None:
        row["selection_weight"] = selection_weight
    if input_slot_specs is not None:
        row["input_slot_specs"] = input_slot_specs
    if input_object_types:
        row["input_object_types"] = input_object_types
    if grouped_inputs:
        row["grouped_inputs"] = grouped_inputs
    if grouped_item_object_type:
        row["grouped_item_object_type"] = grouped_item_object_type
    if aliases:
        row["aliases"] = aliases
    if research_roles:
        row["research_roles"] = research_roles
    if produces:
        row["produces"] = produces
    return row


def _eval_paired_scenarios_2x2() -> dict:
    """Run the reproducible B2-C7 4-cell 2x2 offline evaluation across 5 paired problem families.

    Each scenario runs the exact same frozen snapshot, candidate pool, tool bindings, and 1,536 B
    canonical_json ceiling across all 4 cells:
      OldRank+OldLayout | A2+OldLayout | OldRank+A3 | A2+A3
    Reports confirmed Hit@1/5, unknown-as-miss lower bound Hit@1/5, bytes, and pure-vs-recovery stats.
    """
    cells = [
        ("OldRank+OldLayout", "legacy", "legacy"),
        ("A2+OldLayout", "a2", "legacy"),
        ("OldRank+A3", "legacy", "a3"),
        ("A2+A3", "a2", "a3"),
    ]
    scenarios: list[dict] = []

    # Family 1-4: Real frozen archive opening/follow-up snapshots (copied read-only to temp dir)
    with tempfile.TemporaryDirectory(prefix="gx_2b2_eval_") as td:
        tmp_root = Path(td)

        # (a) Real archive snapshots (when present on host)
        archive_targets = {
            # Meter Arm A: first discriminating action is meter-telemetry-ingest@1 or feeder recipe
            "gxr_01m9xxka9k8f548ddb": {"meter-telemetry-ingest@1", "feeder-energy-balance-audit@1", "feeder-telemetry-triage@1"},
            # Meter Arm B: first discriminating action is saved recipe or meter-telemetry-ingest@1
            "gxr_01m9xxxkm5p7r3d034": {"feeder-energy-balance-audit@1", "feeder-telemetry-triage@1", "meter-telemetry-ingest@1"},
            # Enzyme Deep: trehalase / yeast-reaction / yeast-archive first discriminating step
            "gxr_01m90cvfx2zv342vxp": {"yeast-reaction-index@3", "trehalase-parent-prepare@2", "glycosidase-yeast-shortlist@2", "yeast-archive-lookup@3"},
            # Macrocycle Deep: macrocycle-target-prep@5 or macrocycle-design-playbook@2.3.0
            "gxr_01m9fahwfyyhvg5tes": {"macrocycle-target-prep@5", "macrocycle-design-playbook@2.3.0"},
            # Aptamer H800: rna-aptamer-design-playbook@1.0.0 or ready generator rfdpoly-rna-aptamer-design@1 / nacraft-aptamer-design@1
            "gxr_01m9spebk3nxajye5j": {"rna-aptamer-design-playbook@1.0.0", "rfdpoly-rna-aptamer-design@1", "nacraft-aptamer-design@1"},
        }
        for family_name, db_path in REAL_ARCHIVES:
            if not db_path.is_file():
                continue
            dst = tmp_root / f"arch_{family_name}"
            dst.mkdir(parents=True, exist_ok=True)
            for sfx in ("", "-wal", "-shm"):
                src_f = Path(str(db_path) + sfx)
                if src_f.is_file():
                    shutil.copy2(src_f, dst / (db_path.name + sfx))
            conn = sqlite3.connect(str(dst / db_path.name))
            conn.row_factory = sqlite3.Row
            try:
                for rrow in conn.execute("SELECT run_id, inputs_json FROM runs ORDER BY rowid").fetchall():
                    rid = rrow["run_id"]
                    if rid not in archive_targets:
                        continue
                    inputs = json.loads(rrow["inputs_json"] or "{}").get("inputs") or {}
                    ctx = conn.execute(
                        "SELECT c.snapshot_json FROM v6_decision_tasks t JOIN research_contexts c USING(context_ref) "
                        "WHERE t.run_id=? AND t.scope='run' ORDER BY t.rowid LIMIT 1",
                        (rid,),
                    ).fetchone()
                    if not ctx:
                        continue
                    brief = json.loads(ctx[0])
                    cell_results = {}
                    for cname, rmode, lmode in cells:
                        st: dict = {}
                        cs = capability_summary.build_summary(
                            conn, rid, brief, inputs, scope="run",
                            available_tools=LEAD_FULL_TOOLS, ranking_mode=rmode, layout_mode=lmode, stats_out=st,
                        )
                        pkt_brief = deepcopy(brief)
                        pkt_brief["capability_summary"] = cs
                        _, delivered_pkt = v62_lead.deliver(conn, pkt_brief, 65536)
                        metrics = v62_lead.measure_discovery_budget(delivered_pkt)
                        refs = [e["ref"] for e in metrics["delivered_entries"]]
                        targets = archive_targets[rid]
                        cell_results[cname] = {
                            "delivered_refs": refs[:8],
                            "hit1": bool(refs and refs[0] in targets),
                            "hit5": any(x in targets for x in refs[:5]),
                            "combined_bytes": metrics["combined_bytes"],
                            "pure_sql": st["pure_pipeline"]["sql_queries"],
                            "rec_sql": st["candidate_recovery"]["recipe_sql_queries"],
                            "pure_ms": st["pure_pipeline"]["elapsed_ms"],
                            "rec_ms": st["candidate_recovery"]["elapsed_ms"],
                            "confirmed": True,
                        }
                    scenarios.append({
                        "id": f"archive:{family_name}:{rid}",
                        "family": family_name,
                        "source": "real_frozen_archive",
                        "cells": cell_results,
                    })
            finally:
                conn.close()

        # (b) Controlled multi-family held-out scenarios (pure synthetic cross-domain + counterexamples)
        # Tests discriminating first action across 5 problem families where OldRank/OldLayout systematically fail:
        # 1. Negative limitations trap (geochem_assay)
        # 2. Evidence reversal after CONTRADICTED verdict (meter_energy_audit)
        # 3. Typed object_type + research_roles module delegation (geochem_assay)
        # 4. Duplicate-basename material disambiguation preferring clean matched alternative (telemetry_audit)
        # 5. Recipe-ahead-of-unrelated-methods unified first screen (workflow_reuse)
        # 6. 5-slot required method missing slot #5 vs ready 2-slot method (telemetry_audit)
        # 7. Output contract gap fit (UNASSESSED metric_id in scientific_assessments) (enzyme_discovery)
        # 8. Unconfirmed delivery (`unknown`) accounting probe (telemetry_audit)
        controlled_specs = [
            {
                "id": "heldout:neg_limitations_geochem",
                "family": "geochem_assay",
                "brief": {
                    "run_id": "run_h1",
                    "scope": "run",
                    "goal": "Quantify strontium isotope ratio drift in carbonate core samples.",
                    "materials": [
                        {"artifact_ref": "gxa_core1", "role": "sample_spectrum", "name": "core1.csv", "object_type": "geochem.spectrum/1"},
                    ],
                },
                "rows": [
                    _make_method_row(
                        "basic-csv-stat@1",
                        purpose="Compute summary statistics on samples.",
                        inputs=["sample_spectrum"],
                        limitations="Does NOT quantify strontium isotope ratio drift in carbonate core samples; carbonate strontium isotope ratio fails.",
                        missing_values="Drops strontium isotope carbonate core rows silently.",
                        selection_weight=80,
                    ),
                    _make_method_row(
                        "isotope-estimator@1",
                        purpose="Estimate strontium isotope drift.",
                        inputs=["sample_spectrum"],
                        input_object_types={"sample_spectrum": "geochem.spectrum/1"},
                        outputs=[{"name": "drift.json", "kind": "json", "metric_specs": {"sr_ratio_drift": {}}}],
                        selection_weight=50,
                    ),
                ],
                "targets": {"isotope-estimator@1"},
            },
            {
                "id": "heldout:evidence_reversal_meter",
                "family": "meter_energy_audit",
                "brief": {
                    "run_id": "run_h2",
                    "scope": "run",
                    "goal": "Investigate feeder power discrepancy using telemetry ingestion.",
                    "materials": [
                        {"artifact_ref": "gxa_t1", "role": "telemetry_series", "name": "feeder.json"},
                        {"artifact_ref": "gxa_c1", "role": "calibration_log", "name": "cal.json"},
                    ],
                    "scientific_assessments": [
                        {"metric_id": "phase_angle_bias", "dimension": "calibration_drift", "status": "UNASSESSED"},
                    ],
                    "substantive_counterevidence": [
                        {"summary": "Conservation balance CONTRADICTED by phase_angle_bias and calibration_drift; orthogonal calibration audit required."},
                    ],
                    "decision_delta": {
                        "changed_items": [
                            {"priority": 0, "kind": "adverse_verification", "metric_id": "phase_angle_bias", "dimension": "calibration_drift", "summary": "Adverse verification detected calibration drift."},
                        ],
                    },
                },
                "rows": [
                    _make_method_row(
                        "feeder-telemetry-ingest@1",
                        purpose="Ingest feeder power discrepancy telemetry readings.",
                        inputs=["telemetry_series"],
                        selection_weight=75,
                    ),
                    _make_method_row(
                        "orthogonal-phase-cal-audit@1",
                        purpose="Measure phase_angle_bias and calibration_drift from calibration logs.",
                        inputs=["calibration_log"],
                        outputs=[{"name": "cal_audit.json", "kind": "json", "metric_specs": {"phase_angle_bias": {}, "calibration_drift": {}}}],
                        selection_weight=50,
                    ),
                ],
                "targets": {"orthogonal-phase-cal-audit@1"},
            },
            {
                "id": "heldout:research_roles_module_delegation",
                "family": "geochem_assay",
                "brief": {
                    "run_id": "run_h3",
                    "scope": "run",
                    "goal": "Resolve conflicting replicate measurements across laboratory stations.",
                    "materials": [{"artifact_ref": "gxa_s1", "role": "station_log", "name": "station.json"}],
                    "research_progress": {
                        "open_gaps": [
                            {"gap_ref": "gap_1", "description": "Need independent_reproducibility_auditor role to reconcile replicate drift.", "research_roles": ["independent_reproducibility_auditor"]},
                        ],
                    },
                },
                "rows": [
                    _make_method_row(
                        "station-summary@1",
                        purpose="Summarize station readings quickly.",
                        inputs=["station_log"],
                        selection_weight=70,
                    ),
                    {
                        "kind": "module",
                        "reference": "repro_auditor@1",
                        "module_id": "repro_auditor",
                        "version": "1",
                        "purpose": "Audit replicate disagreement across laboratory stations.",
                        "output": "audit_report",
                        "cost_class": "medium",
                        "focuses": ["reproducibility"],
                        "research_roles": ["independent_reproducibility_auditor"],
                        "input_roles": ["station_log"],
                        "status": "available",
                        "digest": "d_mod_repro_1",
                    },
                ],
                "targets": {"repro_auditor@1"},
            },
            {
                "id": "heldout:material_fit_duplicate_basename_vs_clean",
                "family": "telemetry_audit",
                "brief": {
                    "run_id": "run_h4",
                    "scope": "run",
                    "goal": "Analyze sensor waveform drift.",
                    "materials": [
                        {"artifact_ref": "gxa_a", "role": "waveform_dup", "name": "site_a/data.csv"},
                        {"artifact_ref": "gxa_b", "role": "waveform_other", "name": "site_b/data.csv"},
                        {"artifact_ref": "gxa_c", "role": "waveform_clean", "name": "clean_series.json"},
                    ],
                },
                "rows": [
                    _make_method_row(
                        "waveform-drift-a@1",
                        purpose="Analyze sensor waveform drift.",
                        inputs=["waveform_dup"],
                        selection_weight=70,
                    ),
                    _make_method_row(
                        "waveform-drift-b@1",
                        purpose="Analyze sensor waveform drift.",
                        inputs=["waveform_clean"],
                        selection_weight=50,
                    ),
                ],
                "targets": {"waveform-drift-b@1"},
            },
            {
                "id": "heldout:recipe_unified_first_screen",
                "family": "workflow_reuse",
                "brief": {
                    "run_id": "run_h5",
                    "scope": "run",
                    "goal": "Run validated thermal calibration workflow on batch measurements.",
                    "materials": [
                        {"artifact_ref": "gxa_batch", "role": "batch_measurements", "name": "batch_measurements.json", "kind": "dataset", "media_type": "application/json"},
                    ],
                },
                "rows": [
                    _make_method_row(
                        "generic-plot@1",
                        purpose="Plot batch data tables.",
                        inputs=["table", "config", "labels", "palette"],
                        selection_weight=80,
                    ),
                    {
                        "kind": "recipe",
                        "reference": "thermal-calibration-workflow@1",
                        "title": "Validated thermal calibration workflow for batch measurements",
                        "category": "workflow",
                        "purpose": "Validated thermal calibration workflow for batch measurements",
                        "status": "available",
                        "digest": "d_rec_therm_1",
                        "inputs": {"batch_measurements": {"kind": "dataset", "media_type": "application/json"}},
                        "methods": {"step1": "thermal-calibrate@1"},
                        "outputs": {"step1": [{"name": "calibrated_batch.json", "kind": "json"}]},
                    },
                ],
                "targets": {"thermal-calibration-workflow@1"},
            },
            {
                "id": "heldout:five_slot_missing_vs_matched",
                "family": "telemetry_audit",
                "brief": {
                    "run_id": "run_h6",
                    "scope": "run",
                    "goal": "Compute station stability index from sensor readings.",
                    "materials": [
                        {"artifact_ref": "gxa_1", "role": "r1", "name": "r1.json"},
                        {"artifact_ref": "gxa_2", "role": "r2", "name": "r2.json"},
                        {"artifact_ref": "gxa_3", "role": "r3", "name": "r3.json"},
                    ],
                },
                "rows": [
                    _make_method_row(
                        "station-stability-full@1",
                        purpose="Compute station stability index from sensor readings.",
                        inputs=["r1", "r2", "r3", "r4_calibration", "r5_baseline"],
                        selection_weight=60,
                    ),
                    _make_method_row(
                        "station-stability-core@1",
                        purpose="Compute station stability index from sensor readings.",
                        inputs=["r1", "r2", "r3"],
                        selection_weight=50,
                    ),
                ],
                "targets": {"station-stability-core@1"},
            },
            {
                "id": "heldout:output_gap_metric_fit",
                "family": "enzyme_discovery",
                "brief": {
                    "run_id": "run_h7",
                    "scope": "run",
                    "goal": "Evaluate candidate variants.",
                    "materials": [{"artifact_ref": "gxa_v1", "role": "variants", "name": "variants.csv"}],
                    "scientific_assessments": [
                        {"metric_id": "melting_temp_delta_c", "dimension": "thermostability", "status": "UNASSESSED"},
                    ],
                },
                "rows": [
                    _make_method_row(
                        "variant-length-check@1",
                        purpose="Evaluate candidate variants sequence length.",
                        inputs=["variants"],
                        outputs=[{"name": "lengths.json", "kind": "json", "metric_specs": {"seq_len": {}}}],
                        selection_weight=85,
                    ),
                    _make_method_row(
                        "variant-tm-predictor@1",
                        purpose="Evaluate candidate variants stability.",
                        inputs=["variants"],
                        outputs=[{"name": "tm.json", "kind": "json", "metric_specs": {"melting_temp_delta_c": {}}}],
                        selection_weight=50,
                    ),
                ],
                "targets": {"variant-tm-predictor@1"},
            },
            {
                "id": "heldout:unknown_delivery_lower_bound_probe",
                "family": "telemetry_audit",
                "unconfirmed_delivery": True,
                "brief": {
                    "run_id": "run_h8",
                    "scope": "run",
                    "goal": "Compute drift anomaly score.",
                    "materials": [{"artifact_ref": "gxa_d1", "role": "series", "name": "series.csv"}],
                },
                "rows": [
                    _make_method_row(
                        "drift-anomaly-score@1",
                        purpose="Compute drift anomaly score from series.",
                        inputs=["series"],
                    ),
                ],
                "targets": {"drift-anomaly-score@1"},
            },
        ]

        for sc in controlled_specs:
            brief = sc["brief"]
            rows = sc["rows"]
            targets = sc["targets"]
            is_unconfirmed = bool(sc.get("unconfirmed_delivery"))
            mats = capability_summary.normalize_visible_materials(brief)
            signals = capability_summary.extract_discovery_signals(brief, visible_materials=mats)
            cell_results = {}
            for cname, rmode, lmode in cells:
                if lmode == "a3":
                    ranked = capability_summary.rank_discovery_candidates(
                        rows, signals, mats, ranking_mode=rmode, routing_families={}, current=True,
                    )
                    cs = capability_summary.pack_discovery_summary(
                        scope="run",
                        status_counts={"installed": len(rows), "discoverable": len(rows), "authorized": len([r for r in rows if r["kind"] == "method"]), "dependency_ready": len([r for r in rows if r["kind"] == "method"])},
                        entries={"compute": "add_node", "details_and_playbooks": "gx_query_catalog", "recipes": "gx_instantiate_recipe", "modules": "gx_open_module"},
                        changed_items=[],
                        ranked_unified=ranked,
                        bound_tools=LEAD_FULL_TOOLS,
                        can_instantiate_recipe=True,
                        layout_mode="a3",
                        ranking_mode=rmode,
                    )
                else:
                    m_rows = [r for r in rows if r["kind"] == "method"]
                    s_rows = [r for r in rows if r["kind"] == "skill"]
                    rec_rows = [r for r in rows if r["kind"] == "recipe"]
                    cs = capability_summary.pack_discovery_summary(
                        scope="run",
                        status_counts={"installed": len(m_rows), "discoverable": len(rows), "authorized": len(m_rows), "dependency_ready": len(m_rows)},
                        entries={"compute": "add_node", "details_and_playbooks": "gx_query_catalog", "recipes": "gx_instantiate_recipe"},
                        changed_items=[],
                        ranked_methods=capability_summary.rank_discovery_candidates(m_rows, signals, mats, ranking_mode=rmode, routing_families={}, current=True),
                        ranked_skills=capability_summary.rank_discovery_candidates(s_rows, signals, mats, ranking_mode=rmode, routing_families={}, current=True),
                        ranked_recipes=capability_summary.rank_discovery_candidates(rec_rows, signals, mats, ranking_mode=rmode, routing_families={}, current=True),
                        bound_tools=LEAD_FULL_TOOLS,
                        can_instantiate_recipe=True,
                        layout_mode="legacy",
                        ranking_mode=rmode,
                    )
                pkt = {"capability_summary": cs, "module_catalog": []}
                metrics = v62_lead.measure_discovery_budget(pkt)
                refs = [e["ref"] for e in metrics["delivered_entries"]]
                cell_results[cname] = {
                    "delivered_refs": refs[:8],
                    "hit1": (False if is_unconfirmed else bool(refs and refs[0] in targets)),
                    "hit5": (False if is_unconfirmed else any(x in targets for x in refs[:5])),
                    "raw_hit1": bool(refs and refs[0] in targets),
                    "raw_hit5": any(x in targets for x in refs[:5]),
                    "combined_bytes": metrics["combined_bytes"],
                    "pure_sql": 0,
                    "confirmed": not is_unconfirmed,
                }
            scenarios.append({
                "id": sc["id"],
                "family": sc["family"],
                "source": "controlled_heldout",
                "cells": cell_results,
            })

    # Aggregate per cell and per problem family
    summary_by_cell: dict[str, dict] = {}
    for cname, _, _ in cells:
        confirmed_sc = [s for s in scenarios if s["cells"][cname]["confirmed"]]
        all_sc = scenarios
        c_n = len(confirmed_sc)
        a_n = len(all_sc)
        c_hit1 = sum(1 for s in confirmed_sc if s["cells"][cname]["hit1"])
        c_hit5 = sum(1 for s in confirmed_sc if s["cells"][cname]["hit5"])
        # Unknown-as-miss lower bound counts unconfirmed deliveries as misses in the denominator `a_n`.
        lb_hit1 = sum(1 for s in all_sc if s["cells"][cname]["confirmed"] and s["cells"][cname]["hit1"])
        lb_hit5 = sum(1 for s in all_sc if s["cells"][cname]["confirmed"] and s["cells"][cname]["hit5"])
        max_b = max(s["cells"][cname]["combined_bytes"] for s in all_sc)
        mean_b = round(sum(s["cells"][cname]["combined_bytes"] for s in all_sc) / max(1, a_n), 1)
        by_family: dict[str, dict] = {}
        for fam in sorted({s["family"] for s in scenarios}):
            f_conf = [s for s in confirmed_sc if s["family"] == fam]
            f_all = [s for s in all_sc if s["family"] == fam]
            by_family[fam] = {
                "confirmed_n": len(f_conf),
                "total_n": len(f_all),
                "confirmed_hit1": sum(1 for s in f_conf if s["cells"][cname]["hit1"]),
                "confirmed_hit5": sum(1 for s in f_conf if s["cells"][cname]["hit5"]),
                "unknown_as_miss_hit1": sum(1 for s in f_all if s["cells"][cname]["confirmed"] and s["cells"][cname]["hit1"]),
                "unknown_as_miss_hit5": sum(1 for s in f_all if s["cells"][cname]["confirmed"] and s["cells"][cname]["hit5"]),
            }
        summary_by_cell[cname] = {
            "confirmed_n": c_n,
            "total_n": a_n,
            "confirmed_hit1": c_hit1,
            "confirmed_hit1_rate": round(c_hit1 / max(1, c_n), 4),
            "confirmed_hit5": c_hit5,
            "confirmed_hit5_rate": round(c_hit5 / max(1, c_n), 4),
            "unknown_as_miss_hit1": lb_hit1,
            "unknown_as_miss_hit1_rate": round(lb_hit1 / max(1, a_n), 4),
            "unknown_as_miss_hit5": lb_hit5,
            "unknown_as_miss_hit5_rate": round(lb_hit5 / max(1, a_n), 4),
            "max_combined_bytes": max_b,
            "mean_combined_bytes": mean_b,
            "by_family": by_family,
        }

    return {
        "schema": "gx.stage2b_2x2_offline_eval/1",
        "scenario_count": len(scenarios),
        "summary_by_cell": summary_by_cell,
        "scenarios": scenarios,
    }


class Step10Batch2Stage2BTests(unittest.TestCase):
    """Comprehensive Stage 2B.0 + 2B.1 + 2B.2 acceptance suite."""

    # ------------------------------------------------------------------ 2B.0
    def test_01_stage2b0_canonical_meter_early_break_and_no_double_module_append(self):
        """2B.0: canonical_json byte parity, no >1536B early break, no double module_catalog, yields to CE."""
        sample = {"scope": "run", "counts": {"a": 1, "b": 2}, "items": [{"ref": "x@1", "title": "中文测试"}]}
        self.assertEqual(capability_summary._byte_size(sample), v62_lead._size(sample))
        self.assertEqual(capability_summary._byte_size(sample), len(ids.canonical_json(sample).encode("utf-8")))

        # Pathological oversized single-item summary that previously broke early > 1536 B!
        oversized = {
            "scope": "run",
            "counts": {"installed": 100, "discoverable": 120, "authorized": 50, "dependency_ready": 50},
            "top_ready_methods": [{"ref": "very-long-method-identifier-never-truncated@1", "cost": "local_cpu", "purpose": "P" * 1600, "entry": "add_node"}],
            "top_skills": [{"ref": "long-skill-identifier@1", "use": "knowledge_only", "title": "T" * 1400, "entry": "gx_query_catalog"}],
            "compatible_recipes": [{"ref": "long-recipe-identifier@1", "title": "R" * 1400, "entry": "gx_instantiate_recipe"}],
            "entries": {"compute": "add_node (direct bind)", "details_and_playbooks": "gx_query_catalog", "recipes": "gx_instantiate_recipe"},
            "folding_non_blocking": True,
        }
        fitted = capability_summary.fit_summary_to_budget(oversized, capability_summary.MAX_SUMMARY_BYTES)
        self.assertLessEqual(capability_summary._byte_size(fitted), capability_summary.MAX_SUMMARY_BYTES)
        # Never truncates any ref!
        for _k, card in capability_summary.iter_summary_cards(fitted):
            self.assertIn(card["ref"], {"very-long-method-identifier-never-truncated@1", "long-skill-identifier@1", "long-recipe-identifier@1"})

        # Even tighter budget forces drop to 0 cards -> clean fold to entry_only (never > budget!)
        tight = capability_summary.fit_summary_to_budget(oversized, 320)
        self.assertLessEqual(capability_summary._byte_size(tight), 320)
        self.assertFalse(capability_summary.summary_has_cards(tight))

        # Unified discovery ceiling <= 1536 B in deliver() (BOTH fast path AND paginated path),
        # no double module_catalog append, and discovery ALWAYS yields to counterevidence!
        with tempfile.TemporaryDirectory() as td:
            work = Path(td) / "b0"
            grid = _write_grid_input(Path(td) / "grid.json")
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": [shipped.GRID],
                    "input_files": [{"path": str(grid), "role": "grid"}],
                },
            ) as s:
                brief = deepcopy(s.brief(s.lead))
                # Inflate module_catalog with many realistic module entries (> 1.5 KB alone)
                brief["module_catalog"] = [
                    {"module_id": f"mod_{i}", "version": "1", "purpose": f"Module purpose {i} " + ("M" * 120),
                     "output": "report", "cost_class": "medium", "focuses": ["f1", "f2"]}
                    for i in range(12)
                ]
                brief["module_catalog_available"] = True
                brief["capability_summary"] = capability_summary.build_summary(
                    s.conn, s.run_id, brief,
                    json.loads(s.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (s.run_id,)).fetchone()[0])["inputs"],
                    scope="run", available_tools=LEAD_FULL_TOOLS, ranking_mode="a2", layout_mode="a3",
                )
                # Fast path (64 KB)
                full_fast, pkt_fast = v62_lead.deliver(s.conn, deepcopy(brief), 65536)
                m_fast = v62_lead.measure_discovery_budget(pkt_fast)
                self.assertLessEqual(m_fast["combined_bytes"], capability_summary.MAX_SUMMARY_BYTES)
                self.assertTrue(pkt_fast["module_catalog_available"])
                self.assertEqual(len(full_fast["module_catalog"]), 12)  # full snapshot intact!

                # Paginated path WITH counterevidence under tight budget (limit >= 16384 AND < 16384)
                big = deepcopy(brief)
                big["substantive_counterevidence"] = [{
                    "summary": "CRITICAL_COUNTEREVIDENCE_MUST_SURVIVE",
                    "affected_object": "H1",
                    "version": 1,
                    "fingerprint": "fp_ce_1",
                    "flag_ref": "gxa_flag_1",
                    "source_refs": [s.materials[0]],
                }]
                big["observations"] = [{"text": "Obs " + ("Z" * 800), "artifact_ref": s.materials[0]} for _ in range(30)]
                with store.transaction(s.conn):
                    _, pkt_16k = v62_lead.deliver(s.conn, deepcopy(big), 16384)
                m_16k = v62_lead.measure_discovery_budget(pkt_16k)
                self.assertLessEqual(m_16k["combined_bytes"], capability_summary.MAX_SUMMARY_BYTES)
                self.assertIn("substantive_counterevidence", pkt_16k)
                self.assertEqual(pkt_16k["substantive_counterevidence"][0]["summary"], "CRITICAL_COUNTEREVIDENCE_MUST_SURVIVE")

                # Tight squeeze: discovery must yield before counterevidence is lost
                with store.transaction(s.conn):
                    _, pkt_tight = v62_lead.deliver(s.conn, deepcopy(big), 3072)
                self.assertIn("substantive_counterevidence", pkt_tight)
                self.assertLessEqual(v62_lead.measure_discovery_budget(pkt_tight)["combined_bytes"], capability_summary.MAX_SUMMARY_BYTES)

    # ------------------------------------------------------------------ 2B.1 B2-C5
    def test_02_b2_c5_brief_shift_whitelist_lexicographic_weights_providers_and_4state_fit(self):
        """2B.1 B2-C5: brief shift key parity, positive whitelist, family mag, weight=0, needs_exact_provider, 3 dual-provider pairs, 4-state fit."""
        # 1) Strict positive field-path whitelist: editing/deleting limitations, missing_values,
        #    warnings, failures, method.limitations leaves _positive_fields AND sort_key 100% IDENTICAL!
        sig = capability_summary.extract_discovery_signals({
            "goal": "Measure thermal phase drift and missing_values in sensor channels.",
            "materials": [{"artifact_ref": "gxa_1", "role": "channel", "name": "channel.csv"}],
        })
        base_row = _make_method_row(
            "baseline-stat@1",
            purpose="Compute mean and variance on numeric series.",
            inputs=["channel"],
        )
        poisoned_row = _make_method_row(
            "baseline-stat@1",
            purpose="Compute mean and variance on numeric series.",
            inputs=["channel"],
            limitations="Does NOT measure thermal phase drift; sensor channels fail under drift.",
            missing_values="Drops thermal phase drift missing_values silently.",
            warnings="Thermal phase drift warning.",
            method_extra={"limitations": "thermal phase drift unsupported", "caveats": "thermal drift failure"},
        )
        poisoned_row["eval_card"] = {"failure_modes": "thermal phase drift sensor channels"}
        poisoned_row["workflow_card"] = {"warnings": "thermal phase drift"}
        self.assertEqual(catalog_index._positive_fields(base_row), catalog_index._positive_fields(poisoned_row))
        mfit = capability_summary.evaluate_material_fit(base_row, [{"artifact_ref": "gxa_1", "key": "gxa_1", "role": "channel", "basename_folded": "channel.csv", "stem_folded": "channel", "basename_collision": False, "object_type": None}])
        k_base = capability_summary.score_discovery_candidate(base_row, sig, mfit, routing_families={})
        k_pois = capability_summary.score_discovery_candidate(poisoned_row, sig, mfit, routing_families={})
        self.assertEqual(k_base, k_pois)
        # Positive method beats distractor whose only match is in limitations!
        true_row = _make_method_row(
            "thermal-phase-analyzer@1",
            purpose="Measure thermal phase drift in sensor channels.",
            inputs=["channel"],
        )
        ranked_pos = capability_summary.rank_discovery_candidates(
            [poisoned_row, true_row], sig, capability_summary.normalize_visible_materials({"materials": [{"artifact_ref": "gxa_1", "role": "channel", "name": "channel.csv"}]}),
            ranking_mode="a2", routing_families={},
        )
        self.assertEqual(ranked_pos[0]["row"]["reference"], "thermal-phase-analyzer@1")
        # Full _fields still preserves limitations for explicit search/detail!
        self.assertIn("thermal", catalog_index._fields(poisoned_row)["limitations"])

        # 2) Intra-family representative selection preserves match_score magnitude (within equal routing tier)
        fam_v1 = _make_method_row("custom-solver@1", purpose="Exact spectral deconvolution solver", aliases=["spectral deconvolution"])
        fam_v2 = _make_method_row("custom-solver@2", purpose="Generic solver")
        reps = catalog_index.select_family_representatives(
            [fam_v1, fam_v2],
            routing_families={},
            match_score_of=lambda r: 120 if r["reference"] == "custom-solver@1" else 10,
        )
        self.assertEqual([r["reference"] for r in reps], ["custom-solver@1"])

        # 3) selection_weight=0 preserved (NEVER clobbered to 50!)
        w0 = _make_method_row("zero-weight@1", purpose="Alpha", selection_weight=0)
        w10 = _make_method_row("ten-weight@1", purpose="Alpha", selection_weight=10)
        self.assertEqual(capability_summary._declared_weight(w0), 0)
        self.assertEqual(capability_summary._declared_weight(w10), 10)
        sig_empty = capability_summary.extract_discovery_signals({"goal": ""})
        ranked_w = capability_summary.rank_discovery_candidates([w0, w10], sig_empty, [], ranking_mode="a2", routing_families={})
        self.assertEqual([x["row"]["reference"] for x in ranked_w], ["ten-weight@1", "zero-weight@1"])
        self.assertFalse(ranked_w[0]["tie_broken_lexically"])
        self.assertFalse(ranked_w[1]["tie_broken_lexically"])

        # 4) Uninformative stop: exact cross-family lexical tie triggers tie_broken_lexically: true (only when True!)
        tie_b = _make_method_row("zeta-tool@1", purpose="Unrelated B", selection_weight=50)
        tie_a = _make_method_row("alpha-tool@1", purpose="Unrelated A", selection_weight=50)
        tie_c = _make_method_row("unique-tool@1", purpose="Unrelated C", selection_weight=80)
        ranked_t = capability_summary.rank_discovery_candidates([tie_b, tie_a, tie_c], sig_empty, [], ranking_mode="a2", routing_families={})
        self.assertEqual([x["row"]["reference"] for x in ranked_t], ["unique-tool@1", "alpha-tool@1", "zeta-tool@1"])
        self.assertFalse(ranked_t[0]["tie_broken_lexically"])
        self.assertTrue(ranked_t[1]["tie_broken_lexically"])
        self.assertTrue(ranked_t[2]["tie_broken_lexically"])
        packed_t = capability_summary.pack_discovery_summary(
            scope="run", status_counts={"authorized": 3}, entries={"compute": "add_node"},
            changed_items=[], ranked_unified=ranked_t, bound_tools=LEAD_FULL_TOOLS,
            layout_mode="a3", ranking_mode="a2",
        )
        cards_by_ref = {c["ref"]: c for _, c in capability_summary.iter_summary_cards(packed_t)}
        self.assertNotIn("tie_broken_lexically", cards_by_ref["unique-tool@1"])
        self.assertTrue(cards_by_ref["alpha-tool@1"]["tie_broken_lexically"])
        self.assertTrue(cards_by_ref["zeta-tool@1"]["tie_broken_lexically"])

        # 5) 4-state material fit: ALL required slots (deletes roles[:3]), duplicate-basename,
        #    authorized_lookup/conditional_required, grouped dedup, object_types_compatible is False/is None,
        #    priority missing > ambiguous_material > needs_binding > matched, >=1 missing slot + remainder count.
        vis_mats = capability_summary.normalize_visible_materials({
            "materials": [
                {"artifact_ref": "gxa_1", "role": "r1", "name": "a/r1.json", "object_type": "acme.obs/1"},
                {"artifact_ref": "gxa_2", "role": "r2", "name": "dir1/dup.csv"},
                {"artifact_ref": "gxa_3", "role": "r2_other", "name": "dir2/dup.csv"},
                {"artifact_ref": "gxa_4", "role": "r3", "name": "r3.json", "object_type": "acme.wrong/2"},
                # Duplicate artifact_ref in raw materials must NOT double-count grouped inputs!
                {"artifact_ref": "gxa_g1", "role": "input_1", "name": "g1.json"},
                {"artifact_ref": "gxa_g1", "role": "input_1", "name": "g1.json"},
            ],
        })
        # 5-slot method: r1 matched, r2 duplicate-basename -> ambiguous, r3 ot incompatible -> missing,
        # r4 missing (beyond old roles[:3]!), r5 authorized_lookup -> needs_binding; grouped needs 2 (only 1 unique!)
        m5 = _make_method_row(
            "five-slot@1",
            inputs=["r1", "r2", "r3", "r4_beyond_3", "r5_lookup"],
            input_object_types={"r1": "acme.obs/1", "r3": "acme.cal/1"},
            input_slot_specs=[
                {"role": "r1"},
                {"role": "r2"},
                {"role": "r3"},
                {"role": "r4_beyond_3"},
                {"role": "r5_lookup", "authorized_lookup": True},
                {"role": "r6_cond", "optional": True, "conditional_required": True},
            ],
            grouped_inputs={"min_count": 2},
        )
        fit5 = capability_summary.evaluate_material_fit(m5, vis_mats)
        self.assertEqual(fit5["state"], "missing")  # missing > ambiguous_material > needs_binding > matched
        self.assertIn("r3", fit5["missing_slots"])  # object_type incompatible (`is False`)
        self.assertIn("r4_beyond_3", fit5["missing_slots"])  # beyond index 2!
        self.assertIn("grouped_inputs", fit5["missing_slots"])  # deduped count 1 < 2!
        self.assertIn("r2", fit5["ambiguous_slots"])  # duplicate basename dup.csv!
        self.assertIn("r5_lookup", fit5["needs_binding_slots"])  # authorized_lookup never matched!
        self.assertIn("r6_cond", fit5["needs_binding_slots"])  # conditional_required never matched!
        # Also verify cross-role compatible object_type (`is True`) yields needs_binding (not missing)
        cross_ot = _make_method_row("cross-ot@1", inputs=["other_obs_slot"], input_object_types={"other_obs_slot": "acme.obs/1"})
        self.assertEqual(capability_summary.evaluate_material_fit(cross_ot, vis_mats)["state"], "needs_binding")
        # Compact first-screen card keeps >=1 missing slot + remainder count
        sample_card: dict = {"ref": "five-slot@1"}
        capability_summary._attach_material_fit_fields(sample_card, fit5)
        self.assertEqual(sample_card["mat"], "missing")
        self.assertEqual(len(sample_card["miss"]), 1)
        self.assertEqual(sample_card["miss_more"], len(fit5["missing_slots"]) - 1)

        # Legacy undeclared object_type (`is None`) MUST NOT be rejected as incompatible!
        legacy_m = _make_method_row("legacy-ok@1", inputs=["r1"])
        fit_leg = capability_summary.evaluate_material_fit(legacy_m, vis_mats)
        self.assertEqual(fit_leg["state"], "matched")

        # authorized_lookup alone -> needs_binding (never falsely matched!)
        auth_only = _make_method_row("lookup-only@1", inputs=["r1", "lookup_slot"], input_slot_specs=[{"role": "r1"}, {"role": "lookup_slot", "authorized_lookup": True}])
        fit_auth = capability_summary.evaluate_material_fit(auth_only, vis_mats)
        self.assertEqual(fit_auth["state"], "needs_binding")

        # 6) 3 dual-provider reversed-order pairs for no-catalog-grant modules + needs_exact_provider surfacing
        dual_pairs = [
            ("cap-alpha@1", "dig_aaa", "org.gx.prov-a@1.0.0", "org.gx.prov-b@1.0.0"),
            ("cap-beta@2", "dig_bbb", "org.gx.prov-x@2.0.0", "org.gx.prov-y@2.0.0"),
            ("cap-gamma@3", "dig_ccc", "org.gx.prov-m@1.1.0", "org.gx.prov-n@1.2.0"),
        ]
        fwd_installed = []
        rev_installed = []
        for cap, dig, pa, pb in dual_pairs:
            ca = _make_method_row(cap, purpose=f"{cap} from {pa}", provider=pa, digest=dig)
            cb = _make_method_row(cap, purpose=f"{cap} from {pb}", provider=pb, digest=dig)
            fwd_installed.extend([ca, cb])
            rev_installed.extend([cb, ca])
        dummy_conn = sqlite3.connect(":memory:")
        # Case A: exact authorized pin selects deterministic single provider regardless of order
        brief_pinned = {
            "scope": "module:m1",
            "allowed_tools": ["gx_decide_revision"],
            "capabilities": [
                {"capability_version": cap, "portable_sha256": dig, "plugin": {"id": pb.split("@")[0], "version": pb.split("@")[1]}}
                for cap, dig, _pa, pb in dual_pairs
            ],
        }
        with patch.object(catalog_index, "installed_methods", return_value=fwd_installed):
            res_fwd = capability_summary._resolve_no_catalog_module_methods(dummy_conn, "r1", "module:m1", brief_pinned, [])
        with patch.object(catalog_index, "installed_methods", return_value=rev_installed):
            res_rev = capability_summary._resolve_no_catalog_module_methods(dummy_conn, "r1", "module:m1", brief_pinned, [])
        self.assertEqual(
            [(r["reference"], r["provider"], r["digest"], r["status"]) for r in res_fwd],
            [(r["reference"], r["provider"], r["digest"], r["status"]) for r in res_rev],
        )
        self.assertEqual([r["provider"] for r in res_fwd], [pb for _, _, _, pb in dual_pairs])
        # Case B: unpinned dual-provider -> deterministic sorted needs_exact_provider (NEVER last-write-wins!)
        brief_unpinned = {
            "scope": "module:m1",
            "allowed_tools": ["gx_select_capability"],
            "capabilities": [{"capability_version": cap, "portable_sha256": dig} for cap, dig, _, _ in dual_pairs],
        }
        with patch.object(catalog_index, "installed_methods", return_value=fwd_installed):
            amb_fwd = capability_summary._resolve_no_catalog_module_methods(dummy_conn, "r1", "module:m1", brief_unpinned, [])
        with patch.object(catalog_index, "installed_methods", return_value=rev_installed):
            amb_rev = capability_summary._resolve_no_catalog_module_methods(dummy_conn, "r1", "module:m1", brief_unpinned, [])
        self.assertEqual(
            [(r["reference"], r["provider"], r["digest"], r["status"]) for r in amb_fwd],
            [(r["reference"], r["provider"], r["digest"], r["status"]) for r in amb_rev],
        )
        self.assertTrue(all(r["status"] == "needs_exact_provider" for r in amb_fwd))
        self.assertEqual(len(amb_fwd), 6)
        dummy_conn.close()

        # 7) needs_exact_provider visible disambiguation without inflating `counts["authorized"]`
        with tempfile.TemporaryDirectory() as td:
            work = Path(td) / "disambig"
            grid = _write_grid_input(Path(td) / "grid.json")
            with ResearchStudy(
                work,
                spec_updates={"research_effort": "medium", "capabilities": [shipped.GRID], "input_files": [{"path": str(grid), "role": "grid"}]},
            ) as s:
                brief_d = deepcopy(s.brief(s.lead))
                inputs_d = json.loads(s.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (s.run_id,)).fetchone()[0])["inputs"]
                orig_mrows = list(catalog_index._method_rows(s.conn, s.run_id, brief_d, inputs_d, v62_catalog._methods(s.conn, s.run_id, inputs_d)))
                amb_a = _make_method_row("ambig-cap@1", status="needs_exact_provider", provider="org.gx.p1@1.0.0", digest="d1111111")
                amb_b = _make_method_row("ambig-cap@1", status="needs_exact_provider", provider="org.gx.p2@1.0.0", digest="d1111111")
                with patch.object(catalog_index, "_method_rows", return_value=orig_mrows + [amb_a, amb_b]):
                    cs_d = capability_summary.build_summary(
                        s.conn, s.run_id, brief_d, inputs_d, scope="run",
                        available_tools=LEAD_FULL_TOOLS, ranking_mode="a2", layout_mode="a3",
                    )
                # Executable authorized count excludes needs_exact_provider!
                self.assertEqual(cs_d["counts"]["needs_exact_provider"], 2)
                self.assertNotIn("ambig-cap@1", [r["reference"] for r in orig_mrows if r.get("status") in ("available", "selectable")])
                # Build with goal targeting ambig-cap to verify visible disambiguation cards on first screen
                brief_amb = {**brief_d, "goal": "Run ambig-cap analysis on grid."}
                with patch.object(catalog_index, "_method_rows", return_value=[amb_a, amb_b]):
                    cs_only = capability_summary.build_summary(
                        s.conn, s.run_id, brief_amb, inputs_d, scope="run",
                        available_tools=LEAD_FULL_TOOLS, ranking_mode="a2", layout_mode="a3",
                    )
                self.assertEqual(cs_only["counts"]["authorized"], 0)
                self.assertEqual(cs_only["counts"]["needs_exact_provider"], 2)
                dis_cards = [c for k, c in capability_summary.iter_summary_cards(cs_only) if c.get("ref") == "ambig-cap@1"]
                self.assertEqual(len(dis_cards), 2)
                self.assertTrue(all(c.get("action") == "select_exact_provider" and c.get("entry") == "gx_select_capability" for c in dis_cards))

        # 8) v6_goal._brief shift: 100% key-presence identity across quick/medium/historical + through_cursor intact
        with tempfile.TemporaryDirectory() as td:
            work = Path(td) / "shift"
            grid = _write_grid_input(Path(td) / "grid.json")
            with ResearchStudy(
                work,
                spec_updates={"research_effort": "medium", "capabilities": [shipped.GRID], "input_files": [{"path": str(grid), "role": "grid"}]},
            ) as s:
                br = s.brief(s.lead)
                self.assertIn("capability_summary", br)
                self.assertIn("through_cursor", br["trigger"])
                self.assertIn("snapshot_head_seq", br)
                self.assertTrue(br["catalog_discovery"]["shown_in_brief"])
                self.assertIn("effort_guidance", br)

    # ------------------------------------------------------------------ 2B.1 B2-C6 & B2-C9 & R03 §2.1
    def test_03_b2_c6_a3_single_reader_zero_query_telemetry_and_b2_c9_research_roles(self):
        """2B.1 B2-C6 + B2-C9 + Claude R03 §2.1: single card reader, read_only downgrade, ordered delivered_entries, research_roles, basename reservation."""
        # 1) Single card reader across A3 unified layout: zero read_only downgrade bypass!
        unified_cs = {
            "scope": "run",
            "counts": {"authorized": 2, "modules": 1, "compatible_recipes": 1, "knowledge_skills": 1},
            "discovery": {
                "cards": [
                    {"kind": "method", "ref": "m-exec@1", "entry": "add_node", "mat": "matched"},
                    {"kind": "method", "ref": "m-sel@1", "entry": "gx_select_capability", "rev": 2, "mat": "needs_binding"},
                    {"kind": "method", "ref": "m-amb@1", "action": "select_exact_provider", "entry": "gx_select_capability", "provider": "org.gx.p1@1.0.0", "digest": "abc123", "mat": "matched"},
                    {"kind": "recipe", "ref": "r-flow@1", "entry": "gx_instantiate_recipe", "mat": "matched"},
                    {"kind": "module", "ref": "mod-a@1", "entry": "gx_open_module", "mat": "matched"},
                    {"kind": "skill", "ref": "sk-guide@1", "entry": "gx_query_catalog", "mat": "matched"},
                ],
                "truncated": True,
                "omitted_count": 4,
            },
            "entries": {
                "compute": "add_node",
                "details_and_playbooks": "gx_query_catalog",
                "recipes": "gx_instantiate_recipe",
                "modules": "gx_open_module",
            },
            "folding_non_blocking": True,
        }
        # Narrow read-only recipient (zero compute/select/open/instantiate/query tools!)
        ro = capability_summary.project_summary_for_tools(unified_cs, frozenset({"gx_read_artifact"}))
        for _k, card in capability_summary.iter_summary_cards(ro):
            self.assertEqual(card["entry"], "read_only", f"read_only downgrade bypassed on {card}")
            self.assertNotIn("rev", card)
        self.assertTrue(ro["entries"]["compute"].startswith("read_only"))
        self.assertEqual(ro["entries"]["details_and_playbooks"], "read_only")
        self.assertTrue(ro["entries"]["recipes"].startswith("read_only"))
        self.assertTrue(ro["entries"]["modules"].startswith("read_only"))
        # Unknown binding (`None`) strips all executable entry promises
        unk = capability_summary.project_summary_for_tools(unified_cs, None)
        for _k, card in capability_summary.iter_summary_cards(unk):
            self.assertNotIn("entry", card)
            self.assertNotIn("rev", card)
        self.assertEqual(unk["entries"], {})
        # Parent summary untouched (zero aliasing mutation)
        self.assertEqual(unified_cs["discovery"]["cards"][0]["entry"], "add_node")

        # Module instruction hints honor A3 unified cards via single card reader
        mod_brief = {
            "scope": "module:m1",
            "harness_policy": harness_policy.VERSION,
            "allowed_tools": ["gx_query_catalog", "gx_select_capability", "gx_decide_revision"],
            "capability_summary": {
                "scope": "module:m1",
                "counts": {"authorized": 1},
                "discovery": {"cards": [{"kind": "method", "ref": "m-sel@1", "entry": "gx_select_capability", "mat": "matched"}]},
                "entries": {"compute": "gx_select_capability"},
            },
        }
        inst = v62_native.module_instructions(mod_brief)
        self.assertIn("gx_select_capability", inst)

        # Ordered out-of-band delivered_entries telemetry (exact display order + provider/digest/action/material_state)
        m_u = v62_lead.measure_discovery_budget({"capability_summary": unified_cs, "module_catalog": []})
        self.assertEqual(m_u["fold_state"], "full_cards")
        self.assertEqual(
            [e["ref"] for e in m_u["delivered_entries"]],
            ["m-exec@1", "m-sel@1", "m-amb@1", "r-flow@1", "mod-a@1", "sk-guide@1"],
        )
        self.assertEqual(m_u["delivered_entries"][2]["provider"], "org.gx.p1@1.0.0")
        self.assertEqual(m_u["delivered_entries"][2]["digest"], "abc123")
        self.assertEqual(m_u["delivered_entries"][2]["action"], "select_exact_provider")
        self.assertEqual(m_u["delivered_entries"][1]["material_state"], "needs_binding")

        # Real root_delivery._record_delivery_telemetry: confirmed ordered delivered_entries vs explicit `unknown`
        with tempfile.TemporaryDirectory() as td_rd:
            work_rd = Path(td_rd) / "rd"
            g_rd = _write_grid_input(Path(td_rd) / "grid.json")
            with ResearchStudy(
                work_rd,
                spec_updates={"research_effort": "medium", "capabilities": [shipped.GRID], "input_files": [{"path": str(g_rd), "role": "grid"}]},
            ) as s_rd:
                rd = s_rd.roots.delivery
                brief_a3 = {"scope": "run", "capability_summary": unified_cs, "module_catalog": []}
                txt_a3 = v6_native.PREFIX + ids.canonical_json(brief_a3)
                sha_a3 = hashlib.sha256(txt_a3.encode("utf-8")).hexdigest()
                binding_ok = {"thread_id": "thr_ok", "task_id": "tsk_1", "attempt": 1, "brief": txt_a3, "scope": "run", "root_state": "assigned", "assigned": True}
                row_ok = {
                    "event_id": "start:a3_ok", "thread_id": "thr_ok", "text_sha256": sha_a3,
                    "human": 0, "interrupt": 0, "method": "turn/start",
                }
                row_bad = {**row_ok, "event_id": "start:a3_bad", "text_sha256": "0" * 64}
                row_unassigned = {**row_ok, "event_id": "start:a3_unassigned"}
                with store.transaction(s_rd.conn):
                    for ev_id in ("start:a3_ok", "start:a3_bad"):
                        store.append_event(
                            s_rd.conn, run_id=s_rd.run_id, kind="gx.native_input.assigned", actor="thr_ok",
                            subject_kind="native_input", subject_id=ev_id,
                            payload={"is_brief_delivery": True, "task_id": "tsk_1", "attempt": 1, "thread_id": "thr_ok", "scope": "run"},
                        )
                    rd._record_delivery_telemetry(row_ok, binding_ok, "turn_ok")
                    rd._record_delivery_telemetry(row_bad, binding_ok, "turn_bad")
                    rd._record_delivery_telemetry(row_unassigned, binding_ok, "turn_unassigned")
                telem = {r["event_id"]: r for r in root_delivery.delivery_telemetry_rows(s_rd.conn, s_rd.run_id)}
                self.assertEqual(telem["start:a3_ok"]["status"], "confirmed")
                self.assertEqual(
                    [e["ref"] for e in telem["start:a3_ok"]["delivered_entries"]],
                    ["m-exec@1", "m-sel@1", "m-amb@1", "r-flow@1", "mod-a@1", "sk-guide@1"],
                )
                self.assertEqual(telem["start:a3_bad"]["status"], "unknown")
                self.assertEqual(telem["start:a3_bad"]["delivered_entries"], "unknown")
                self.assertEqual(telem["start:a3_bad"]["reason"], "digest_mismatch")
                self.assertEqual(telem["start:a3_unassigned"]["status"], "unknown")
                self.assertEqual(telem["start:a3_unassigned"]["delivered_entries"], "unknown")
                self.assertEqual(telem["start:a3_unassigned"]["reason"], "assigned_missing")

        # 2) B2-C9 research_roles: author_api -> declaration (omitted on legacy!) -> v62_catalog._module_summary
        ctx_new = author_api.RegistrationContext()
        ctx_new.research_modules.register(
            module_id="role_auditor",
            version="1",
            purpose="Audit replicates",
            output="audit_report",
            cost_class="medium",
            focuses=["audit"],
            instructions="Check replicate consistency.",
            capabilities=[],
            tools=["gx_submit_module_report"],
            input_roles=[],
            research_roles=["reproducibility_auditor", "calibration_reviewer"],
        )
        decl_new = ctx_new.freeze().research_modules[("role_auditor", "1")]
        self.assertEqual(list(decl_new["research_roles"]), ["reproducibility_auditor", "calibration_reviewer"])
        self.assertNotIn("module_role", decl_new)
        msum_new = v62_catalog._module_summary(decl_new)
        self.assertEqual(msum_new["research_roles"], ["reproducibility_auditor", "calibration_reviewer"])

        ctx_leg = author_api.RegistrationContext()
        ctx_leg.research_modules.register(
            module_id="legacy_mod",
            version="1",
            purpose="Legacy module",
            output="report",
            cost_class="medium",
            focuses=["audit"],
            instructions="Do legacy work.",
            capabilities=[],
            tools=["gx_submit_module_report"],
            input_roles=[],
        )
        decl_leg = ctx_leg.freeze().research_modules[("legacy_mod", "1")]
        self.assertNotIn("research_roles", decl_leg)
        self.assertNotIn("research_roles", v62_catalog._module_summary(decl_leg))

        # 3) Claude R03 §2.1 polish: real basename reservation prevents synthetic alias stealing later real basename
        with tempfile.TemporaryDirectory() as td:
            work = Path(td) / "alias_res"
            f0 = Path(td) / "dir_a" / "data.csv"
            f1 = Path(td) / "dir_b" / "data.csv"
            f2 = Path(td) / "dir_c" / "1_data.csv"
            for p, txt in ((f0, "v0\n"), (f1, "v1\n"), (f2, "v2\n")):
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(txt, encoding="utf-8")
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": [],
                    "input_files": [
                        {"path": str(f0), "role": "in0"},
                        {"path": str(f1), "role": "in1"},
                        {"path": str(f2), "role": "in2"},
                    ],
                },
            ) as s:
                res = s.call(
                    s.lead,
                    "gx_python_transform",
                    {
                        "operation_key": "test-basename-reserve",
                        "description": "Verify real basename 1_data.csv is preserved",
                        "inputs": list(s.materials),
                        "output_filename": "names.json",
                        "code": (
                            "import json\n"
                            "from pathlib import Path\n"
                            "out = {\n"
                            "  'filenames': [x['filename'] for x in INPUTS],\n"
                            "  'by_name_vals': {k: Path(v).read_text().strip() for k, v in INPUT_BY_NAME.items()},\n"
                            "}\n"
                            "Path(OUTPUT_PATH).write_text(json.dumps(out))\n"
                        ),
                    },
                    "op-basename-reserve",
                )
                doc = ArtifactService(s.conn).read_json(res["artifact_ref"])
                self.assertEqual(doc["filenames"][0], "data.csv")
                self.assertEqual(doc["filenames"][2], "1_data.csv")
                self.assertNotEqual(doc["filenames"][1], "1_data.csv")
                self.assertEqual(doc["by_name_vals"]["data.csv"], "v0")
                self.assertEqual(doc["by_name_vals"]["1_data.csv"], "v2")
                self.assertEqual(doc["by_name_vals"][doc["filenames"][1]], "v1")

    # ------------------------------------------------------------------ 2B.2 B2-C7
    def test_04_b2_c7_9th_11th_recipe_recall_zero_query_pure_and_2x2_offline_eval(self):
        """2B.2 B2-C7: 9th/11th recipe recall diff (recipe_limit=8 vs None), pure 0-SQL boundary, 2x2 matrix & 4-zero gates."""
        # 1) 11 closed prior runs -> 9th & 11th oldest compatible recipes recovered ONLY when recipe_limit=None!
        from acceptance.v62a.interleavings_fixture import branch as make_branch_op
        meter_cap = "meter-telemetry-ingest@1"

        def _write_telem(path: Path, site_id: str) -> Path:
            path.write_text(
                json.dumps({
                    "site_id": site_id,
                    "interval_minutes": 15,
                    "unit": "kWh",
                    "readings": [
                        {"timestamp": "2026-01-01T00:00:00Z", "main_kwh": 10.0, "submeters": {"s1": 6.0, "s2": 4.0}},
                        {"timestamp": "2026-01-01T00:15:00Z", "main_kwh": 12.0, "submeters": {"s1": 7.0, "s2": 5.0}},
                    ],
                }),
                encoding="utf-8",
            )
            return path

        with tempfile.TemporaryDirectory() as td:
            work = Path(td) / "rec11"
            t1 = _write_telem(Path(td) / "telemetry_a.json", "S1")
            with ResearchStudy(
                work,
                spec_updates={
                    "research_effort": "medium",
                    "capabilities": [meter_cap],
                    "input_files": [{"path": str(t1), "role": "raw_telemetry"}],
                },
            ) as s:
                s.call(s.lead, v62_native.QUERY, {"kind": "all", "limit": 5}, "q-rec11-init")
                adopted = s.call(
                    s.lead,
                    v6_native.DECIDE,
                    {
                        "decision": {
                            "rationale": "Run base telemetry ingest step for recipe provenance.",
                            "evidence_refs": [s.materials[0]],
                            "ops": [
                                {**make_branch_op("b_rec11"), "budget_limits": {"job_submissions": 2, "cpu_seconds": 600}},
                                {
                                    "op": "add_node",
                                    "branch": "local:b_rec11",
                                    "node": "local:g1",
                                    "capability": meter_cap,
                                    "inputs": [{"role": "raw_telemetry", "ref": s.materials[0]}],
                                    "parameters": {},
                                    "question": "Base telemetry ingestion",
                                },
                            ],
                        }
                    },
                    "dec-base",
                )
                self.assertEqual(s.settle(adopted["aliases"]["local:g1"])["status"], "SUCCEEDED")
                with store.transaction(s.conn):
                    s.conn.execute("UPDATE v6_goals SET status='CLOSED' WHERE run_id=?", (s.run_id,))
                    store.append_event(
                        s.conn, run_id=s.run_id, kind="v6.goal.closed", actor="test",
                        subject_kind="run", subject_id=s.run_id, payload={"goal_version": 1},
                    )
                    proj_ref = s.conn.execute("SELECT project_ref FROM runs WHERE run_id=?", (s.run_id,)).fetchone()[0]
                    # Clone 10 additional distinct closed sibling runs (11 total closed prior runs in same project!)
                    for idx in range(1, 11):
                        _clone_closed_run_as_sibling(
                            s.conn,
                            src_run_id=s.run_id,
                            new_run_id=f"gxr_closed_clone_{idx:02d}",
                            project_ref=proj_ref,
                            step_param_tag=f"tag_{idx:02d}",
                        )
                # Start a fresh target run in the exact same project (matching workspace project & objective)
                src_goal_text = s.conn.execute("SELECT goal FROM v6_goals WHERE run_id=?", (s.run_id,)).fetchone()[0]
                t2 = _write_telem(Path(td) / "telemetry_b.json", "S2")
                target_spec = {
                    "project": proj_ref,
                    "mode": "goal",
                    "objective": src_goal_text,
                    "harness_policy": harness_policy.VERSION,
                    "discovery_policy": capability_views.DISCOVERY_POLICY,
                    "research_effort": "medium",
                    "capabilities": [meter_cap],
                    "input_files": [{"path": str(t2), "role": "raw_telemetry"}],
                }
                tgt = cli.start(s.conn, s.state, target_spec, run_key="target-rec11")
                tgt_rid = tgt["run_id"]
                tgt_inputs = json.loads(s.conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (tgt_rid,)).fetchone()[0])["inputs"]
                tgt_brief = json.loads(
                    s.conn.execute("SELECT snapshot_json FROM research_contexts WHERE run_id=? ORDER BY rowid DESC LIMIT 1", (tgt_rid,)).fetchone()[0]
                )
                # Verify 5729af74 original path (`recipe_limit=8`) truncates to 8 vs unified pool (`recipe_limit=None`) recovers all 11!
                all_cands_8 = catalog_resources.rows_for_kind(
                    s.conn, tgt_rid, tgt_brief, "recipe", v62_catalog._methods(s.conn, tgt_rid, tgt_inputs), (),
                    current_reading=True, include_references=False, recipe_limit=8,
                )
                all_cands_unlim = catalog_resources.rows_for_kind(
                    s.conn, tgt_rid, tgt_brief, "recipe", v62_catalog._methods(s.conn, tgt_rid, tgt_inputs), (),
                    current_reading=True, include_references=False, recipe_limit=None,
                )
                self.assertEqual(len(all_cands_8), 8)
                self.assertEqual(len(all_cands_unlim), 11)
                refs_8 = {r["reference"] for r in all_cands_8}
                refs_11 = [r["reference"] for r in all_cands_unlim]
                ninth_ref, eleventh_ref = refs_11[8], refs_11[10]
                self.assertNotIn(ninth_ref, refs_8)
                self.assertNotIn(eleventh_ref, refs_8)
                # Exact recipes still resolve via find_visible_candidate
                self.assertIsNotNone(v6_recipes.find_visible_candidate(s.conn, tgt_rid, reference=eleventh_ref))

                # Measure honest pure-function vs candidate-recovery overhead separately!
                st_a2: dict = {}
                cs_11 = capability_summary.build_summary(
                    s.conn, tgt_rid, tgt_brief, tgt_inputs, scope="run",
                    available_tools=LEAD_FULL_TOOLS, ranking_mode="a2", layout_mode="a3",
                    recipe_limit=None, stats_out=st_a2,
                )
                self.assertEqual(cs_11["counts"]["compatible_recipes"], 11)
                self.assertEqual(st_a2["pure_pipeline"]["sql_queries"], 0)
                self.assertEqual(st_a2["pure_pipeline"]["read_bytes"], 0)
                self.assertEqual(st_a2["pure_pipeline"]["validator_calls"], 0)
                self.assertEqual(st_a2["candidate_recovery"]["recovered_subgraphs"], 11)
                self.assertGreater(st_a2["candidate_recovery"]["recipe_sql_queries"], 0)
                self.assertGreater(st_a2["candidate_recovery"]["read_bytes"], 0)
                self.assertLessEqual(st_a2["summary_bytes"], capability_summary.MAX_SUMMARY_BYTES)

                # Tool schema invariance across all 4 cells!
                base_specs = v6_native.tool_specs(p0_roots.WORKER_TOOLS, brief=tgt_brief, conn=s.conn, run_id=tgt_rid)
                for rmode, lmode in (("legacy", "legacy"), ("a2", "legacy"), ("legacy", "a3"), ("a2", "a3")):
                    cs_c = capability_summary.build_summary(
                        s.conn, tgt_rid, tgt_brief, tgt_inputs, scope="run",
                        available_tools=LEAD_FULL_TOOLS, ranking_mode=rmode, layout_mode=lmode,
                    )
                    mod_brief = {**tgt_brief, "capability_summary": cs_c}
                    cell_specs = v6_native.tool_specs(p0_roots.WORKER_TOOLS, brief=mod_brief, conn=s.conn, run_id=tgt_rid)
                    self.assertEqual(cell_specs, base_specs, f"Tool schema drifted in ({rmode}, {lmode})")

        # 2) Run full 2x2 offline evaluation across paired problem families!
        report = _eval_paired_scenarios_2x2()
        by_cell = report["summary_by_cell"]
        for cname, stats in by_cell.items():
            self.assertLessEqual(stats["max_combined_bytes"], capability_summary.MAX_SUMMARY_BYTES, f"{cname} exceeded 1536 B")
        # A2+A3 must strictly improve confirmed Hit@1 over OldRank+OldLayout (and zero regression on Hit@5!)
        self.assertGreater(
            by_cell["A2+A3"]["confirmed_hit1"],
            by_cell["OldRank+OldLayout"]["confirmed_hit1"],
            f"Expected A2+A3 confirmed Hit@1 improvement: {by_cell}",
        )
        self.assertGreaterEqual(
            by_cell["A2+A3"]["confirmed_hit5"],
            by_cell["OldRank+OldLayout"]["confirmed_hit5"],
            f"Expected A2+A3 confirmed Hit@5 >= baseline: {by_cell}",
        )
        # Unknown-as-miss lower bound strictly < confirmed rate when unconfirmed delivery probe is present
        self.assertLess(
            by_cell["A2+A3"]["unknown_as_miss_hit1_rate"],
            by_cell["A2+A3"]["confirmed_hit1_rate"],
        )

        # 3) Four-Zero hard bottom line: contract digest exact, 0 new SQLite tables (matches Stage 2A / Batch 1 baseline)
        self.assertEqual(contracts.contract_digest()["__combined__"], FROZEN_CONTRACT_DIGEST)
        with tempfile.TemporaryDirectory() as td:
            c = store.open_store(Path(td) / "schema_check.db")
            try:
                tables = sorted(
                    r[0] for r in c.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                    ).fetchall()
                )
                # Core schema.sql defines 85 tables; store.open_store initializes the exact frozen 157/158 runtime table set.
                import subprocess as _sp
                ddl_diff = _sp.check_output(
                    ["git", "diff", "3fabc7b86d73bad8621584b2a4aeecd95f754675", "--", "gx-h/gx_core/persistence/", "gx-h/contracts/"],
                    cwd=str(REPO_ROOT),
                    text=True,
                )
                self.assertEqual(ddl_diff, "", f"Unexpected persistence/contracts diff:\n{ddl_diff}")
                self.assertGreaterEqual(len(tables), 85)
            finally:
                c.close()


if __name__ == "__main__":
    if os.environ.get("GX_PRINT_2X2_REPORT") == "1":
        print(json.dumps(_eval_paired_scenarios_2x2(), ensure_ascii=False, indent=2))
    else:
        unittest.main()
