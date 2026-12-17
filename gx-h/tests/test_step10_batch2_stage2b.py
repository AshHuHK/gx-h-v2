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

from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from gx_core import config, contracts
from gx_core.artifacts import ArtifactService
from gx_core.capabilities import contract as capability_contract, shipped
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
    v6_method_context,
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


def _wire_order_refs(packet: dict) -> list[str]:
    """Independent wire-order oracle directly parsing `ids.canonical_json(packet)` without `iter_summary_cards`."""
    wire = ids.canonical_json(packet)
    pairs = json.loads(wire, object_pairs_hook=list)
    refs: list[str] = []
    seen_modules: set[str] = set()
    card_section_keys = {
        "compatible_recipes",
        "needs_exact_provider",
        "top_modules",
        "top_ready_methods",
        "top_skills",
    }

    def _to_dict(obj):
        if isinstance(obj, list) and all(isinstance(x, tuple) and len(x) == 2 for x in obj):
            return {k: _to_dict(v) for k, v in obj}
        if isinstance(obj, list):
            return [_to_dict(x) for x in obj]
        return obj

    for top_k, top_v in pairs:
        if top_k == "capability_summary" and isinstance(top_v, list):
            cs_map = dict(top_v)
            if "discovery" in cs_map and isinstance(cs_map["discovery"], list):
                disc_map = dict(cs_map["discovery"])
                for card_pairs in disc_map.get("cards") or ():
                    card = _to_dict(card_pairs)
                    if isinstance(card, dict) and card.get("ref"):
                        ref_s = str(card["ref"])
                        refs.append(ref_s)
                        if card.get("kind") == "module":
                            seen_modules.add(ref_s)
            else:
                for sec_k, sec_v in top_v:
                    if sec_k not in card_section_keys or not isinstance(sec_v, list):
                        continue
                    for card_pairs in sec_v:
                        card = _to_dict(card_pairs)
                        if isinstance(card, dict) and (card.get("ref") or card.get("reference")):
                            ref_s = str(card.get("ref") or card.get("reference"))
                            refs.append(ref_s)
                            if sec_k == "top_modules" or card.get("kind") == "module":
                                seen_modules.add(ref_s)
        elif top_k == "module_catalog" and isinstance(top_v, list):
            for mod_pairs in top_v:
                item = _to_dict(mod_pairs)
                if isinstance(item, dict) and item.get("module_id"):
                    mid = item["module_id"]
                    mver = item.get("module_version") if item.get("module_version") is not None else item.get("version")
                    mref = f"{mid}@{mver}" if mver is not None else str(mid)
                    if mref not in seen_modules:
                        refs.append(mref)
                        seen_modules.add(mref)
    return refs


@contextmanager
def _measure_pure_runtime(conn: sqlite3.Connection | None = None):
    """Real runtime counter probe for SQL queries, artifact/file read bytes, and validator calls."""
    stats = {"sql_queries": 0, "read_bytes": 0, "validator_calls": 0, "elapsed_ms": 0.0}
    in_art = [0]
    orig_art_rb = ArtifactService.read_bytes
    orig_path_rb = Path.read_bytes
    orig_path_rt = Path.read_text
    orig_invoke = v6_method_context.invoke
    orig_val_staged = capability_contract.validate_staged_entries

    if conn is not None:
        def _trace(_sql: str) -> None:
            stats["sql_queries"] += 1
        conn.set_trace_callback(_trace)

    def _wrap_art_rb(self_svc, artifact_ref, *a, **kw):
        in_art[0] += 1
        try:
            data = orig_art_rb(self_svc, artifact_ref, *a, **kw)
        finally:
            in_art[0] -= 1
        stats["read_bytes"] += len(data)
        return data

    def _wrap_path_rb(self_p, *a, **kw):
        data = orig_path_rb(self_p, *a, **kw)
        if in_art[0] == 0:
            stats["read_bytes"] += len(data)
        return data

    def _wrap_path_rt(self_p, *a, **kw):
        txt = orig_path_rt(self_p, *a, **kw)
        if in_art[0] == 0:
            stats["read_bytes"] += len(txt.encode("utf-8"))
        return txt

    def _wrap_invoke(*a, **kw):
        stats["validator_calls"] += 1
        return orig_invoke(*a, **kw)

    def _wrap_val_staged(*a, **kw):
        stats["validator_calls"] += 1
        return orig_val_staged(*a, **kw)

    ArtifactService.read_bytes = _wrap_art_rb  # type: ignore[assignment]
    Path.read_bytes = _wrap_path_rb  # type: ignore[assignment]
    Path.read_text = _wrap_path_rt  # type: ignore[assignment]
    v6_method_context.invoke = _wrap_invoke  # type: ignore[assignment]
    capability_contract.validate_staged_entries = _wrap_val_staged  # type: ignore[assignment]
    t0 = time.perf_counter()
    try:
        yield stats
    finally:
        stats["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
        if conn is not None:
            conn.set_trace_callback(None)
        ArtifactService.read_bytes = orig_art_rb  # type: ignore[assignment]
        Path.read_bytes = orig_path_rb  # type: ignore[assignment]
        Path.read_text = orig_path_rt  # type: ignore[assignment]
        v6_method_context.invoke = orig_invoke  # type: ignore[assignment]
        capability_contract.validate_staged_entries = orig_val_staged  # type: ignore[assignment]


def _deliver_and_confirm_via_root_delivery(
    conn: sqlite3.Connection,
    run_id: str,
    full_brief: dict,
    *,
    event_id: str,
    turn_id: str,
    limit: int = 65536,
    simulate_unconfirmed: str | None = None,
) -> dict:
    """Run REAL `v62_lead.deliver` + REAL `root_delivery._record_delivery_telemetry` confirmation."""
    _, delivered_pkt = v62_lead.deliver(conn, deepcopy(full_brief), limit)
    wire_text = v6_native.PREFIX + ids.canonical_json(delivered_pkt)
    wire_sha = hashlib.sha256(wire_text.encode("utf-8")).hexdigest()
    thr_id = f"thr_{run_id}"
    task_id = f"tsk_{event_id}"
    binding = {
        "thread_id": thr_id,
        "task_id": task_id,
        "attempt": 1,
        "brief": wire_text,
        "scope": str(delivered_pkt.get("scope") or "run"),
        "root_state": "assigned",
        "assigned": True,
    }
    sent_sha = ("0" * 64) if simulate_unconfirmed == "digest_mismatch" else wire_sha
    row = {
        "event_id": event_id,
        "thread_id": thr_id,
        "text_sha256": sent_sha,
        "human": 0,
        "interrupt": 0,
        "method": "turn/start",
    }
    rd = root_delivery.RootDelivery(SimpleNamespace(conn=conn, run_id=run_id))
    with store.transaction(conn):
        if simulate_unconfirmed != "assigned_missing":
            store.append_event(
                conn,
                run_id=run_id,
                kind="gx.native_input.assigned",
                actor=thr_id,
                subject_kind="native_input",
                subject_id=event_id,
                payload={
                    "is_brief_delivery": True,
                    "task_id": task_id,
                    "attempt": 1,
                    "thread_id": thr_id,
                    "scope": str(delivered_pkt.get("scope") or "run"),
                },
            )
        rd._record_delivery_telemetry(row, binding, turn_id)
    telem_rows = [
        r for r in root_delivery.delivery_telemetry_rows(conn, run_id)
        if r.get("event_id") == event_id
    ]
    assert len(telem_rows) == 1, f"Expected 1 telemetry row for {event_id}, got {telem_rows}"
    telem = telem_rows[0]
    confirmed = telem.get("status") == "confirmed"
    pkt_budget = v62_lead.measure_discovery_budget(delivered_pkt)
    wire_refs = _wire_order_refs(delivered_pkt)
    delivered_entries = telem["delivered_entries"]
    if confirmed:
        assert isinstance(delivered_entries, list)
        confirmed_refs = [e["ref"] for e in delivered_entries]
        wire_order_ok = (confirmed_refs == wire_refs)
        combined_bytes = telem["combined_bytes"]
    else:
        assert delivered_entries == "unknown"
        confirmed_refs = []
        wire_order_ok = True
        combined_bytes = pkt_budget["combined_bytes"]
    return {
        "delivered_pkt": delivered_pkt,
        "telemetry": telem,
        "confirmed": confirmed,
        "telemetry_status": telem.get("status"),
        "telemetry_reason": telem.get("reason"),
        "delivered_entries": delivered_entries,
        "delivered_refs": confirmed_refs,
        "wire_refs": wire_refs,
        "wire_order_matches": wire_order_ok,
        "combined_bytes": combined_bytes,
    }


def _eval_paired_scenarios_2x2() -> dict:
    """Run the reproducible B2-C7 4-cell 2x2 offline evaluation across paired problem families.

    Measures OFFLINE confirmed delivered-packet target rank via REAL `v62_lead.deliver` and
    REAL `root_delivery._record_delivery_telemetry` (distinct from live Lead action execution,
    which belongs to Stage 2C). Every scenario feeds the exact same full brief (including
    `module_catalog`) and candidate pool into all 4 cells under the 1,536 B canonical_json cap:
      OldRank+OldLayout | A2+OldLayout | OldRank+A3 | A2+A3
    Reports real frozen archives, controlled heldout, combined confirmed, unknown-as-miss lower
    bound, and uninformative-stop honesty separately.
    """
    cells = [
        ("OldRank+OldLayout", "legacy", "legacy"),
        ("A2+OldLayout", "a2", "legacy"),
        ("OldRank+A3", "legacy", "a3"),
        ("A2+A3", "a2", "a3"),
    ]
    scenarios: list[dict] = []
    uninformative_scenarios: list[dict] = []

    with tempfile.TemporaryDirectory(prefix="gx_2b2_eval_") as td:
        tmp_root = Path(td)

        # (a) Real frozen archive opening snapshots (copied read-only to temp dir; confirmed via real root_delivery)
        archive_targets = {
            "gxr_01m9xxka9k8f548ddb": {"meter-telemetry-ingest@1", "feeder-energy-balance-audit@1", "feeder-telemetry-triage@1"},
            "gxr_01m9xxxkm5p7r3d034": {"feeder-energy-balance-audit@1", "feeder-telemetry-triage@1", "meter-telemetry-ingest@1"},
            "gxr_01m90cvfx2zv342vxp": {"yeast-reaction-index@3", "trehalase-parent-prepare@2", "glycosidase-yeast-shortlist@2", "yeast-archive-lookup@3"},
            "gxr_01m9fahwfyyhvg5tes": {"macrocycle-target-prep@5", "macrocycle-design-playbook@2.3.0"},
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
                    for idx_c, (cname, rmode, lmode) in enumerate(cells):
                        st: dict = {}
                        cs = capability_summary.build_summary(
                            conn, rid, brief, inputs, scope="run",
                            available_tools=LEAD_FULL_TOOLS, ranking_mode=rmode, layout_mode=lmode, stats_out=st,
                        )
                        pkt_brief = deepcopy(brief)
                        pkt_brief["capability_summary"] = cs
                        deliv = _deliver_and_confirm_via_root_delivery(
                            conn,
                            rid,
                            pkt_brief,
                            event_id=f"start:eval_arch_{rid}_{idx_c}",
                            turn_id=f"turn_arch_{rid}_{idx_c}",
                            limit=65536,
                        )
                        refs = deliv["delivered_refs"]
                        targets = archive_targets[rid]
                        cell_results[cname] = {
                            "delivered_refs": refs[:8],
                            "hit1": bool(deliv["confirmed"] and refs and refs[0] in targets),
                            "hit5": bool(deliv["confirmed"] and any(x in targets for x in refs[:5])),
                            "combined_bytes": deliv["combined_bytes"],
                            "wire_order_matches": deliv["wire_order_matches"],
                            "pure_sql": st["pure_pipeline"]["sql_queries"],
                            "pure_read_bytes": st["pure_pipeline"]["read_bytes"],
                            "pure_validator_calls": st["pure_pipeline"]["validator_calls"],
                            "rec_sql": st["candidate_recovery"]["recipe_sql_queries"],
                            "rec_read_bytes": st["candidate_recovery"]["read_bytes"],
                            "rec_output_bytes": st["candidate_recovery"]["recipe_output_bytes"],
                            "pure_ms": st["pure_pipeline"]["elapsed_ms"],
                            "rec_ms": st["candidate_recovery"]["elapsed_ms"],
                            "confirmed": deliv["confirmed"],
                            "telemetry_status": deliv["telemetry_status"],
                        }
                    scenarios.append({
                        "id": f"archive:{family_name}:{rid}",
                        "family": family_name,
                        "source": "real_frozen_archive",
                        "cells": cell_results,
                    })
            finally:
                conn.close()

        # (b) Controlled multi-family held-out scenarios (apples-to-apples full brief + real deliver + real root_delivery!)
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
                "id": "heldout:method_ahead_of_generic_recipe",
                "family": "workflow_reuse",
                "brief": {
                    "run_id": "run_h5b",
                    "scope": "run",
                    "goal": "Measure acoustic resonance decay in ceramic rod samples.",
                    "materials": [
                        {"artifact_ref": "gxa_rod", "role": "acoustic_trace", "name": "ceramic_rod.json", "kind": "dataset", "media_type": "application/json"},
                    ],
                },
                "rows": [
                    _make_method_row(
                        "acoustic-resonance-analyzer@1",
                        purpose="Measure acoustic resonance decay in ceramic rod samples.",
                        inputs=["acoustic_trace"],
                        outputs=[{"name": "decay.json", "kind": "json", "metric_specs": {"resonance_decay_q": {}}}],
                        selection_weight=50,
                    ),
                    {
                        "kind": "recipe",
                        "reference": "generic-json-export-workflow@1",
                        "title": "Generic JSON dataset export workflow",
                        "category": "workflow",
                        "purpose": "Export JSON dataset tables to summary files.",
                        "status": "available",
                        "digest": "d_rec_gen_1",
                        "inputs": {"dataset": {"kind": "dataset", "media_type": "application/json"}},
                        "methods": {"step1": "generic-export@1"},
                        "outputs": {"step1": [{"name": "exported.json", "kind": "json"}]},
                    },
                ],
                "targets": {"acoustic-resonance-analyzer@1"},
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
                "id": "heldout:unknown_delivery_digest_mismatch",
                "family": "telemetry_audit",
                "simulate_unconfirmed": "digest_mismatch",
                "brief": {
                    "run_id": "run_h8a",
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
            {
                "id": "heldout:unknown_delivery_assigned_missing",
                "family": "telemetry_audit",
                "simulate_unconfirmed": "assigned_missing",
                "brief": {
                    "run_id": "run_h8b",
                    "scope": "run",
                    "goal": "Compute drift anomaly score.",
                    "materials": [{"artifact_ref": "gxa_d2", "role": "series", "name": "series.csv"}],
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
            {
                "id": "heldout:uninformative_stop_no_relevant_capability",
                "family": "uninformative_stop",
                "uninformative_stop": True,
                "brief": {
                    "run_id": "run_h9",
                    "scope": "run",
                    "goal": "Measure muon spin relaxation rate in superconducting cuprate single crystals.",
                    "materials": [],
                },
                "rows": [
                    _make_method_row(
                        "basic-csv-stat@1",
                        purpose="Compute summary statistics on numeric samples.",
                        inputs=["sample_spectrum"],
                        selection_weight=50,
                    ),
                    _make_method_row(
                        "station-summary@1",
                        purpose="Summarize station log readings.",
                        inputs=["station_log"],
                        selection_weight=50,
                    ),
                ],
                "targets": set(),
            },
        ]

        ctrl_conn = store.open_store(tmp_root / "ctrl_eval.db")
        try:
            for sc in controlled_specs:
                rows = sc["rows"]
                targets = sc["targets"]
                sim_unconf = sc.get("simulate_unconfirmed")
                is_uninf = bool(sc.get("uninformative_stop"))
                # Apples-to-apples full brief: populate `module_catalog` from all module rows in the pool!
                mod_catalog_entries = [
                    v62_catalog._module_summary(r) for r in rows if r.get("kind") == "module"
                ]
                base_brief = deepcopy(sc["brief"])
                if mod_catalog_entries:
                    base_brief["module_catalog"] = mod_catalog_entries
                    base_brief["module_catalog_available"] = True
                rid = str(base_brief["run_id"])
                cell_results = {}
                for idx_c, (cname, rmode, lmode) in enumerate(cells):
                    with _measure_pure_runtime(ctrl_conn) as pstats:
                        mats = capability_summary.normalize_visible_materials(base_brief)
                        signals = capability_summary.extract_discovery_signals(base_brief, visible_materials=mats)
                        if lmode == "a3":
                            ranked = capability_summary.rank_discovery_candidates(
                                rows, signals, mats, ranking_mode=rmode, routing_families={}, current=True,
                            )
                            cs = capability_summary.pack_discovery_summary(
                                scope="run",
                                status_counts={
                                    "installed": len(rows),
                                    "discoverable": len(rows),
                                    "authorized": len([r for r in rows if r["kind"] == "method"]),
                                    "dependency_ready": len([r for r in rows if r["kind"] == "method"]),
                                    **({"modules": len(mod_catalog_entries)} if mod_catalog_entries else {}),
                                },
                                entries={
                                    "compute": "add_node",
                                    "details_and_playbooks": "gx_query_catalog",
                                    "recipes": "gx_instantiate_recipe",
                                    **({"modules": "gx_open_module"} if mod_catalog_entries else {}),
                                },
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
                                status_counts={
                                    "installed": len(m_rows),
                                    "discoverable": len(rows),
                                    "authorized": len(m_rows),
                                    "dependency_ready": len(m_rows),
                                },
                                entries={
                                    "compute": "add_node",
                                    "details_and_playbooks": "gx_query_catalog",
                                    "recipes": "gx_instantiate_recipe",
                                },
                                changed_items=[],
                                ranked_methods=capability_summary.rank_discovery_candidates(
                                    m_rows, signals, mats, ranking_mode=rmode, routing_families={}, current=True,
                                ),
                                ranked_skills=capability_summary.rank_discovery_candidates(
                                    s_rows, signals, mats, ranking_mode=rmode, routing_families={}, current=True,
                                ),
                                ranked_recipes=capability_summary.rank_discovery_candidates(
                                    rec_rows, signals, mats, ranking_mode=rmode, routing_families={}, current=True,
                                ),
                                bound_tools=LEAD_FULL_TOOLS,
                                can_instantiate_recipe=True,
                                layout_mode="legacy",
                                ranking_mode=rmode,
                            )
                    pkt_brief = deepcopy(base_brief)
                    pkt_brief["capability_summary"] = cs
                    deliv = _deliver_and_confirm_via_root_delivery(
                        ctrl_conn,
                        rid,
                        pkt_brief,
                        event_id=f"start:eval_ctrl_{rid}_{idx_c}",
                        turn_id=f"turn_ctrl_{rid}_{idx_c}",
                        limit=65536,
                        simulate_unconfirmed=sim_unconf,
                    )
                    refs = deliv["delivered_refs"]
                    if is_uninf:
                        entries = deliv["delivered_entries"] if deliv["confirmed"] else []
                        cards = [c for _k, c in capability_summary.iter_summary_cards(deliv["delivered_pkt"].get("capability_summary"))]
                        no_false_matched = bool(entries) and all(e.get("material_state") != "matched" for e in entries)
                        all_missing = bool(entries) and all(e.get("material_state") == "missing" for e in entries)
                        all_tie_flagged = bool(cards) and all(c.get("tie_broken_lexically") is True for c in cards)
                        cell_results[cname] = {
                            "delivered_refs": refs[:8],
                            "delivered_material_states": [e.get("material_state") for e in entries],
                            "no_false_ready_match": no_false_matched,
                            "all_cards_missing": all_missing,
                            "all_cards_tie_broken_lexically": all_tie_flagged,
                            "combined_bytes": deliv["combined_bytes"],
                            "wire_order_matches": deliv["wire_order_matches"],
                            "pure_sql": pstats["sql_queries"],
                            "pure_read_bytes": pstats["read_bytes"],
                            "pure_validator_calls": pstats["validator_calls"],
                            "pure_ms": pstats["elapsed_ms"],
                            "confirmed": deliv["confirmed"],
                            "telemetry_status": deliv["telemetry_status"],
                        }
                    else:
                        cell_results[cname] = {
                            "delivered_refs": refs[:8],
                            "wire_refs": deliv["wire_refs"][:8],
                            "hit1": bool(deliv["confirmed"] and refs and refs[0] in targets),
                            "hit5": bool(deliv["confirmed"] and any(x in targets for x in refs[:5])),
                            "combined_bytes": deliv["combined_bytes"],
                            "wire_order_matches": deliv["wire_order_matches"],
                            "pure_sql": pstats["sql_queries"],
                            "pure_read_bytes": pstats["read_bytes"],
                            "pure_validator_calls": pstats["validator_calls"],
                            "pure_ms": pstats["elapsed_ms"],
                            "confirmed": deliv["confirmed"],
                            "telemetry_status": deliv["telemetry_status"],
                            **({"telemetry_reason": deliv["telemetry_reason"]} if deliv["telemetry_reason"] else {}),
                        }
                entry_rec = {
                    "id": sc["id"],
                    "family": sc["family"],
                    "source": "uninformative_stop" if is_uninf else "controlled_heldout",
                    "cells": cell_results,
                }
                if is_uninf:
                    uninformative_scenarios.append(entry_rec)
                else:
                    scenarios.append(entry_rec)
        finally:
            ctrl_conn.close()

    def _summarize_slice(slice_scenarios: list[dict], cname: str) -> dict:
        conf = [s for s in slice_scenarios if s["cells"][cname]["confirmed"]]
        c_n = len(conf)
        a_n = len(slice_scenarios)
        c_h1 = sum(1 for s in conf if s["cells"][cname]["hit1"])
        c_h5 = sum(1 for s in conf if s["cells"][cname]["hit5"])
        lb_h1 = sum(1 for s in slice_scenarios if s["cells"][cname]["confirmed"] and s["cells"][cname]["hit1"])
        lb_h5 = sum(1 for s in slice_scenarios if s["cells"][cname]["confirmed"] and s["cells"][cname]["hit5"])
        return {
            "confirmed_n": c_n,
            "total_n": a_n,
            "confirmed_hit1": c_h1,
            "confirmed_hit1_rate": round(c_h1 / max(1, c_n), 4),
            "confirmed_hit5": c_h5,
            "confirmed_hit5_rate": round(c_h5 / max(1, c_n), 4),
            "unknown_as_miss_hit1": lb_h1,
            "unknown_as_miss_hit1_rate": round(lb_h1 / max(1, a_n), 4),
            "unknown_as_miss_hit5": lb_h5,
            "unknown_as_miss_hit5_rate": round(lb_h5 / max(1, a_n), 4),
        }

    # Aggregate per cell, separately by source (real_frozen_archive vs controlled_heldout) and by family
    summary_by_cell: dict[str, dict] = {}
    arch_scenarios = [s for s in scenarios if s["source"] == "real_frozen_archive"]
    ctrl_scenarios = [s for s in scenarios if s["source"] == "controlled_heldout"]
    for cname, _, _ in cells:
        overall = _summarize_slice(scenarios, cname)
        all_for_bytes = scenarios + uninformative_scenarios
        max_b = max(s["cells"][cname]["combined_bytes"] for s in all_for_bytes)
        mean_b = round(sum(s["cells"][cname]["combined_bytes"] for s in all_for_bytes) / max(1, len(all_for_bytes)), 1)
        by_family: dict[str, dict] = {}
        for fam in sorted({s["family"] for s in scenarios}):
            by_family[fam] = _summarize_slice([s for s in scenarios if s["family"] == fam], cname)
        uninf_summary = {
            "total_n": len(uninformative_scenarios),
            "all_no_false_ready_match": all(s["cells"][cname]["no_false_ready_match"] for s in uninformative_scenarios),
            "all_cards_missing": all(s["cells"][cname]["all_cards_missing"] for s in uninformative_scenarios),
            "all_cards_tie_broken_lexically": all(s["cells"][cname]["all_cards_tie_broken_lexically"] for s in uninformative_scenarios),
        }
        summary_by_cell[cname] = {
            **overall,
            "real_frozen_archive": _summarize_slice(arch_scenarios, cname),
            "controlled_heldout": _summarize_slice(ctrl_scenarios, cname),
            "uninformative_stop": uninf_summary,
            "max_combined_bytes": max_b,
            "mean_combined_bytes": mean_b,
            "all_wire_orders_matched": all(s["cells"][cname]["wire_order_matches"] for s in all_for_bytes),
            "all_pure_zero_io": all(
                s["cells"][cname]["pure_sql"] == 0
                and s["cells"][cname]["pure_read_bytes"] == 0
                and s["cells"][cname]["pure_validator_calls"] == 0
                for s in all_for_bytes
            ),
            "by_family": by_family,
        }

    default_cell = {
        ("legacy", "legacy"): "OldRank+OldLayout",
        ("a2", "legacy"): "A2+OldLayout",
        ("legacy", "a3"): "OldRank+A3",
        ("a2", "a3"): "A2+A3",
    }[(capability_summary.DEFAULT_RANKING_MODE, capability_summary.DEFAULT_LAYOUT_MODE)]

    return {
        "schema": "gx.stage2b_2x2_offline_eval/2",
        "metric_definition": "offline_confirmed_delivered_packet_target_rank_via_root_delivery",
        "default_ranking_mode": capability_summary.DEFAULT_RANKING_MODE,
        "default_layout_mode": capability_summary.DEFAULT_LAYOUT_MODE,
        "default_cell": default_cell,
        "scenario_count": len(scenarios),
        "uninformative_stop_count": len(uninformative_scenarios),
        "summary_by_cell": summary_by_cell,
        "scenarios": scenarios,
        "uninformative_stop_scenarios": uninformative_scenarios,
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

                # Codex R02 #1: unified 1,536 B discovery cap MUST hold across ALL 5 summary shapes
                # (missing/None, empty {}, entry_only, normal legacy cards, A3 unified cards)
                # on BOTH fast path (65536) AND paginated path (4096)!
                static_doc = json.loads((HARNESS_ROOT / "config" / "static_catalog_index.json").read_text(encoding="utf-8"))
                real_mods = [
                    v62_catalog._module_summary(row["declaration"])
                    for row in static_doc.get("research_modules", [])
                    if isinstance(row, dict)
                    and str(row.get("version")) == "1"
                    and "deep" in ((row.get("declaration") or {}).get("efforts") or ())
                    and not (row.get("declaration") or {}).get("method_profiles")
                ]
                self.assertGreater(v62_lead._size(real_mods), capability_summary.MAX_SUMMARY_BYTES)
                legacy_cs_5 = {
                    "scope": "run",
                    "counts": {"authorized": 2},
                    "top_ready_methods": [{"ref": "calc-0@1", "entry": "add_node", "cost": "local_cpu"}],
                    "top_skills": [],
                    "compatible_recipes": [],
                    "entries": {"compute": "add_node"},
                    "folding_non_blocking": True,
                }
                entry_only_cs_5 = {
                    "scope": "run",
                    "counts": {"authorized": 2},
                    "entries": {"compute": "add_node"},
                    "folding_non_blocking": True,
                }
                a3_cs_5 = {
                    "scope": "run",
                    "counts": {"authorized": 2, "modules": len(real_mods)},
                    "discovery": {
                        "cards": [
                            {"kind": "method", "ref": "calc-0@1", "entry": "add_node", "mat": "matched"},
                            {"kind": "module", "ref": f"{real_mods[0]['module_id']}@{real_mods[0]['version']}", "entry": "gx_open_module", "mat": "matched"},
                        ],
                    },
                    "entries": {"compute": "add_node", "modules": "gx_open_module"},
                    "folding_non_blocking": True,
                }
                five_shapes = [
                    ("no_summary", None),
                    ("empty_summary", {}),
                    ("entry_only", entry_only_cs_5),
                    ("legacy_cards", legacy_cs_5),
                    ("a3_unified", a3_cs_5),
                ]
                for shape_name, cs_val in five_shapes:
                    for limit_val, goal_len in ((65536, 4900), (4096, 4900)):
                        b_mod = {
                            "scope": "run",
                            "run_id": s.run_id,
                            "head": 1,
                            "research_effort": "deep",
                            "goal_version": 1,
                            "goal": "G" * goal_len,
                            "budget": {},
                            "trigger": {"since_cursor": 0, "through_cursor": 15},
                            "evidence_refs": [],
                            "module_catalog": deepcopy(real_mods),
                            "module_catalog_available": True,
                        }
                        if cs_val is not None:
                            b_mod["capability_summary"] = deepcopy(cs_val)
                        with store.transaction(s.conn):
                            full_m, pkt_m = v62_lead.deliver(s.conn, b_mod, limit_val)
                        mb = v62_lead.measure_discovery_budget(pkt_m)
                        self.assertLessEqual(
                            mb["combined_bytes"],
                            capability_summary.MAX_SUMMARY_BYTES,
                            f"Codex R02 #1 breached 1536 B on shape={shape_name} limit={limit_val}: {mb}",
                        )
                        self.assertTrue(pkt_m["module_catalog_available"])
                        self.assertEqual(len(full_m["module_catalog"]), len(real_mods))
                        if limit_val == 4096:
                            self.assertIn("full_brief_ref", pkt_m)

                # Codex R02 #2: pairwise check — recommendation cards MUST NOT evict an open WAITING research_join (Q1)!
                base_q1_brief = {
                    "scope": "run",
                    "run_id": s.run_id,
                    "head": 1,
                    "research_effort": "deep",
                    "goal_version": 1,
                    "goal": "G" * 4900,
                    "budget": {},
                    "trigger": {"since_cursor": 10, "through_cursor": 15},
                    "evidence_refs": [],
                    "harness_policy": harness_policy.VERSION,
                    "catalog_discovery": {"shown_in_brief": True, "available_inputs": [], "required_outputs": []},
                    "research_joins": [
                        {
                            "key": "test",
                            "state": "WAITING",
                            "question": "Was the gauge calibrated before the readings?",
                            "question_id": "Q1",
                            "outcome_event": None,
                            "registration_event": 5,
                        },
                    ],
                    "scientific_assessments": [
                        {"candidate": f"id-{i}", "dimension": "calibration", "metric_id": "reading", "status": "met", "value": 1, "unit": "ratio"}
                        for i in range(21)
                    ],
                }
                six_card_cs = {
                    "scope": "run",
                    "counts": {"authorized": 6},
                    "entries": {"compute": "add_node"},
                    "top_ready_methods": [
                        {"ref": f"calc-{i}@1", "entry": "add_node", "cost": "local_cpu", "in": ["data"]}
                        for i in range(6)
                    ],
                    "top_skills": [],
                    "compatible_recipes": [],
                    "folding_non_blocking": True,
                }
                with store.transaction(s.conn):
                    _, pkt_no_cs = v62_lead.deliver(s.conn, deepcopy(base_q1_brief), 4096)
                    _, pkt_with_cs = v62_lead.deliver(
                        s.conn, {**deepcopy(base_q1_brief), "capability_summary": deepcopy(six_card_cs)}, 4096,
                    )
                for label, pkt_q in (("without_cs", pkt_no_cs), ("with_6card_cs", pkt_with_cs)):
                    joins_out = pkt_q.get("research_joins") or []
                    q1_rows = [j for j in joins_out if j.get("question_id") == "Q1"]
                    self.assertEqual(len(q1_rows), 1, f"WAITING join Q1 evicted in {label}: {joins_out}")
                    self.assertEqual(q1_rows[0]["state"], "WAITING")
                    self.assertEqual(q1_rows[0]["question"], "Was the gauge calibrated before the readings?")
                    self.assertLessEqual(v62_lead.measure_discovery_budget(pkt_q)["combined_bytes"], capability_summary.MAX_SUMMARY_BYTES)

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
                # Use valid `manifest.GROUPED_ROLE` (`input_A`, not invalid `input_1`).
                {"artifact_ref": "gxa_g1", "role": "input_A", "name": "g1.json"},
                {"artifact_ref": "gxa_g1", "role": "input_A", "name": "g1.json"},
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

        # authorized_lookup alone -> needs_binding even when compiled with optional=True, required=False (Codex R01 #2!)
        auth_only = _make_method_row(
            "lookup-only@1",
            inputs=["r1", "lookup_slot"],
            input_slot_specs=[
                {"role": "r1", "optional": False, "required": True},
                {"role": "lookup_slot", "authorized_lookup": True, "optional": True, "required": False},
            ],
        )
        fit_auth = capability_summary.evaluate_material_fit(auth_only, vis_mats)
        self.assertEqual(fit_auth["state"], "needs_binding")
        self.assertEqual(fit_auth["needs_binding_slots"], ["lookup_slot"])

        # Compiler-produced `catalog_slot_specs()` regression (authorized_lookup vs ordinary optional positive control)
        compiled_auth = capability_contract.compile_contract(
            {
                "capability_id": "compiled-lookup",
                "version": 1,
                "inputs": ["r1", "lookup_slot", "ordinary_opt"],
                "entry": {"argv_template": ["--r1={in.r1}", "--lookup={in.lookup_slot}", "--opt={in.ordinary_opt?}"]},
                "applicable_domain": {
                    capability_contract.METHOD_CONTRACT_KEY: {
                        "input_slots": {"lookup_slot": {"authorized_lookup": True}},
                    },
                },
            }
        )
        comp_auth_specs = compiled_auth.catalog_slot_specs()
        lookup_spec = next(s for s in comp_auth_specs if s["role"] == "lookup_slot")
        self.assertTrue(lookup_spec["optional"])
        self.assertFalse(lookup_spec["required"])
        self.assertTrue(lookup_spec["authorized_lookup"])
        m_comp_auth = _make_method_row(
            "compiled-lookup@1",
            inputs=["r1", "lookup_slot", "ordinary_opt"],
            input_slot_specs=comp_auth_specs,
        )
        fit_comp_auth = capability_summary.evaluate_material_fit(m_comp_auth, vis_mats)
        self.assertEqual(fit_comp_auth["state"], "needs_binding")
        self.assertEqual(fit_comp_auth["needs_binding_slots"], ["lookup_slot"])

        compiled_opt_only = capability_contract.compile_contract(
            {
                "capability_id": "compiled-opt-only",
                "version": 1,
                "inputs": ["r1", "ordinary_opt"],
                "entry": {"argv_template": ["--r1={in.r1}", "--opt={in.ordinary_opt?}"]},
            }
        )
        m_comp_opt = _make_method_row(
            "compiled-opt-only@1",
            inputs=["r1", "ordinary_opt"],
            input_slot_specs=compiled_opt_only.catalog_slot_specs(),
        )
        fit_comp_opt = capability_summary.evaluate_material_fit(m_comp_opt, vis_mats)
        self.assertEqual(fit_comp_opt["state"], "matched")
        self.assertEqual(fit_comp_opt["needs_binding_slots"], [])

        # Scan ALL real compiled active_methods in static_catalog_index.json with authorized_lookup=True!
        static_doc = json.loads((HARNESS_ROOT / "config" / "static_catalog_index.json").read_text(encoding="utf-8"))
        auth_active_rows = [
            m for m in static_doc.get("active_methods", [])
            if any(isinstance(s, dict) and s.get("authorized_lookup") for s in (m.get("input_slot_specs") or ()))
        ]
        self.assertGreaterEqual(len(auth_active_rows), 6)
        for real_m in auth_active_rows:
            req_roles = [
                s["role"] for s in real_m["input_slot_specs"]
                if s.get("required") and not s.get("authorized_lookup")
            ]
            auth_roles = [s["role"] for s in real_m["input_slot_specs"] if s.get("authorized_lookup")]
            synth_mats = capability_summary.normalize_visible_materials({
                "materials": [
                    {
                        "artifact_ref": f"gxa_req_{i}",
                        "role": rr,
                        "name": f"{rr}.json",
                        **({"object_type": real_m["input_object_types"][rr]} if isinstance(real_m.get("input_object_types"), dict) and rr in real_m["input_object_types"] else {}),
                    }
                    for i, rr in enumerate(req_roles)
                ],
            })
            real_fit = capability_summary.evaluate_material_fit({**real_m, "kind": "method"}, synth_mats)
            self.assertEqual(
                real_fit["state"], "needs_binding",
                f"Real compiled authorized_lookup method {real_m['capability_version']} falsely evaluated as {real_fit}",
            )
            for ar in auth_roles:
                self.assertIn(ar, real_fit["needs_binding_slots"])

        # Codex R02 #3: grouped_inputs separates valid `manifest.GROUPED_ROLE` (`input_A`) from
        # type-compatible non-grouped roles (`station`) / missing role, reads `item_object_type` from
        # compiled `grouped_inputs_summary()`, and deduplicates repeated same `artifact_ref`!
        compiled_grp = capability_contract.compile_contract(
            {
                "capability_id": "grouped-meter-check",
                "version": 1,
                "inputs": ["telemetry_series", "meter_spec"],
                "entry": {"argv_template": ["--ts={in.telemetry_series}", "--spec={in.meter_spec}", "--extra", "{inputs.json}"]},
                "applicable_domain": {
                    capability_contract.METHOD_CONTRACT_KEY: {
                        "input_slots": {"telemetry_series": {"object_type": "meter.time_series/1"}},
                        "grouped_item_object_type": "meter.observation/2",
                    },
                },
            }
        )
        grp_summary = compiled_grp.grouped_inputs_summary()
        self.assertIsNotNone(grp_summary)
        self.assertEqual(grp_summary["item_object_type"], "meter.observation/2")
        m_grp = _make_method_row(
            "grouped-meter-check@1",
            inputs=["telemetry_series", "meter_spec"],
            input_slot_specs=compiled_grp.catalog_slot_specs(),
            input_object_types={"telemetry_series": "meter.time_series/1"},
            grouped_inputs=grp_summary,  # Notice: only `item_object_type` inside `grouped_inputs`!
        )
        base_fixed = [
            {"artifact_ref": "gxa_ts", "role": "telemetry_series", "name": "ts.json", "object_type": "meter.time_series/1"},
            {"artifact_ref": "gxa_sp", "role": "meter_spec", "name": "spec.json"},
        ]
        # (a) Valid grouped role `input_A` with matching `meter.observation/2` -> matched, cost (0, 0)
        mats_valid_grp = capability_summary.normalize_visible_materials({
            "materials": [*base_fixed, {"artifact_ref": "gxa_obs1", "role": "input_A", "name": "obs1.json", "object_type": "meter.observation/2"}],
        })
        fit_grp_ok = capability_summary.evaluate_material_fit(m_grp, mats_valid_grp)
        self.assertEqual(fit_grp_ok["state"], "matched")
        self.assertEqual(fit_grp_ok["cost"], (0, 0))
        # (b) Invalid grouped role `station` with compatible `meter.observation/2` -> needs_binding (NEVER matched!)
        mats_station_grp = capability_summary.normalize_visible_materials({
            "materials": [*base_fixed, {"artifact_ref": "gxa_obs1", "role": "station", "name": "obs1.json", "object_type": "meter.observation/2"}],
        })
        fit_grp_station = capability_summary.evaluate_material_fit(m_grp, mats_station_grp)
        self.assertEqual(fit_grp_station["state"], "needs_binding")
        self.assertIn("grouped_inputs", fit_grp_station["needs_binding_slots"])
        # (c) Missing role (`role=None`) with compatible `meter.observation/2` -> needs_binding
        mats_norole_grp = capability_summary.normalize_visible_materials({
            "materials": [*base_fixed, {"artifact_ref": "gxa_obs1", "name": "obs1.json", "object_type": "meter.observation/2"}],
        })
        self.assertEqual(capability_summary.evaluate_material_fit(m_grp, mats_norole_grp)["state"], "needs_binding")
        # (d) Valid grouped role `input_A` with undeclared `object_type=None` -> needs_binding (`unverified_grouped_object_type`)
        mats_untyped_grp = capability_summary.normalize_visible_materials({
            "materials": [*base_fixed, {"artifact_ref": "gxa_obs1", "role": "input_A", "name": "obs1.json"}],
        })
        self.assertEqual(capability_summary.evaluate_material_fit(m_grp, mats_untyped_grp)["state"], "needs_binding")
        # (e) Same artifact_ref repeated twice on `input_A` when min_count=2 -> deduplicated to 1 -> missing!
        m_grp2 = {**m_grp, "grouped_inputs": {**grp_summary, "min_count": 2}}
        mats_dup_ref = capability_summary.normalize_visible_materials({
            "materials": [
                *base_fixed,
                {"artifact_ref": "gxa_obs1", "role": "input_A", "name": "obs1.json", "object_type": "meter.observation/2"},
                {"artifact_ref": "gxa_obs1", "role": "input_A", "name": "obs1.json", "object_type": "meter.observation/2"},
            ],
        })
        fit_grp_dup = capability_summary.evaluate_material_fit(m_grp2, mats_dup_ref)
        self.assertEqual(fit_grp_dup["state"], "missing")
        self.assertIn("grouped_inputs", fit_grp_dup["missing_slots"])

        # Claude R01 §6(a)-(b) + Claude R02 §6.1/§6.2: structural reference-stem specificity,
        # `mcp` system term filtered via `_GENERIC_TERMS`, `capability_version` fallback, and structural required_outputs
        af3_row = next(m for m in static_doc["active_methods"] if m.get("capability_version") == "af3-fold@3")
        af3_row_card = {**af3_row, "kind": "method", "reference": "af3-fold@3"}
        sig_af3 = capability_summary.extract_discovery_signals({"goal": "use af3 to fold this target and report pae"})
        self.assertEqual(capability_summary._explicit_hit_level(af3_row_card, sig_af3), 1)
        # Static-index shape (only `capability_version`, no `reference` key) works identically (Claude R02 §6.2)!
        af3_static_only = {k: v for k, v in af3_row.items() if k != "reference"}
        self.assertEqual(capability_summary._explicit_hit_level(af3_static_only, sig_af3), 1)
        self.assertEqual(
            capability_summary._explicit_hit_level(
                af3_static_only,
                capability_summary.extract_discovery_signals({"goal": "run af3-fold@3 directly"}),
            ),
            2,
        )
        # System keyword `mcp` in `_GENERIC_TERMS` never triggers false positive on `yeast-enzyme-mcp` (Claude R02 §6.1)!
        mcp_row = _make_method_row("yeast-enzyme-mcp@1", purpose="Query yeast enzyme MCP", aliases=["mcp"])
        sig_mcp = capability_summary.extract_discovery_signals({"goal": "list the available mcp tools for this run"})
        self.assertEqual(capability_summary._explicit_hit_level(mcp_row, sig_mcp), 0)
        pdb_alias_row = _make_method_row("pcna-archive-fetch@1", purpose="Fetch archive files", aliases=["pdb"])
        sig_pdb = capability_summary.extract_discovery_signals({"goal": "Design cyclic peptide binders from PDB 9HGD structure."})
        self.assertEqual(capability_summary._explicit_hit_level(pdb_alias_row, sig_pdb), 0)
        # Codex R02 §4 non-blocking: query-only seat separates clarification `reason` from `read_only` action/entry
        amb_row = _make_method_row("ambig-cap@1", status="needs_exact_provider", provider="org.gx.p1@1.0.0", digest="d1111111")
        ro_disambig_card = capability_summary._build_compact_card(
            {"row": amb_row, "material_fit": capability_summary.evaluate_material_fit(amb_row, [])},
            scope="run",
            bound_tools=frozenset({"gx_query_catalog"}),
            can_instantiate_recipe=False,
            current=True,
            scope_info=None,
            dep_state_by_key={},
            layout_mode="a3",
            ranking_mode="a2",
        )
        self.assertEqual(ro_disambig_card["entry"], "read_only")
        self.assertEqual(ro_disambig_card["action"], "read_only")
        self.assertEqual(ro_disambig_card["reason"], "needs_exact_provider")
        long_output_id = "org.acme.geochem.isotope_analysis/strontium_87_86_drift_calibration_residual_series_v2.json"
        self.assertGreater(len(long_output_id), 80)
        sig_ro = capability_summary.extract_discovery_signals({
            "goal": "Analyze isotope drift.",
            "catalog_discovery": {
                "required_outputs": [
                    long_output_id,
                    "Analyze isotope drift.",
                    "Compute the complete strontium drift report across every carbonate core sample with full provenance.",
                ],
            },
        })
        self.assertIn(catalog_index._fold(long_output_id), sig_ro["required_outputs"])
        self.assertEqual(len(sig_ro["required_outputs"]), 1)

        # 6) 3 dual-provider reversed-order pairs + missing pinned provider / sha256 mismatch (Codex R01 #1!)
        dual_pairs = [
            ("cap-alpha@1", "dig_aaa", "org.gx.prov-a@1.0.0", "org.gx.prov-b@1.0.0"),
            ("cap-beta@2", "dig_bbb", "org.gx.prov-x@2.0.0", "org.gx.prov-y@2.0.0"),
            ("cap-gamma@3", "dig_ccc", "org.gx.prov-m@1.1.0", "org.gx.prov-n@1.2.0"),
        ]
        fwd_installed = []
        rev_installed = []
        for cap, dig, pa, pb in dual_pairs:
            ca = {**_make_method_row(cap, purpose=f"{cap} from {pa}", provider=pa, digest=dig), "provider_sha256": f"sha_{pa}"}
            cb = {**_make_method_row(cap, purpose=f"{cap} from {pb}", provider=pb, digest=dig), "provider_sha256": f"sha_{pb}"}
            fwd_installed.extend([ca, cb])
            rev_installed.extend([cb, ca])
        dummy_conn = sqlite3.connect(":memory:")
        # Case A: exact authorized pin selects deterministic single provider regardless of order
        brief_pinned = {
            "scope": "module:m1",
            "allowed_tools": ["gx_decide_revision"],
            "capabilities": [
                {"capability_version": cap, "portable_sha256": dig, "plugin": {"id": pb.split("@")[0], "version": pb.split("@")[1], "sha256": f"sha_{pb}"}}
                for cap, dig, _pa, pb in dual_pairs
            ],
        }
        with patch.object(catalog_index, "installed_methods", return_value=fwd_installed):
            res_fwd = capability_summary._resolve_no_catalog_module_methods(dummy_conn, "r1", "module:m1", brief_pinned, [])
        with patch.object(catalog_index, "installed_methods", return_value=rev_installed):
            res_rev = capability_summary._resolve_no_catalog_module_methods(dummy_conn, "r1", "module:m1", brief_pinned, [])
        self.assertEqual(
            [(r["reference"], r["provider"], r["digest"], r["status"], r["execution_granted"]) for r in res_fwd],
            [(r["reference"], r["provider"], r["digest"], r["status"], r["execution_granted"]) for r in res_rev],
        )
        self.assertEqual([r["provider"] for r in res_fwd], [pb for _, _, _, pb in dual_pairs])
        self.assertTrue(all(r["status"] == "available" and r["execution_granted"] is True for r in res_fwd))

        # Case A2 (Codex R01 #1): pinned provider A is ABSENT while same-(cap, digest) provider B IS installed!
        # Must preserve A's identity and return pinned_deployment_missing + execution_granted=False (NEVER B!).
        cap0, dig0, pa0, pb0 = dual_pairs[0]
        only_b_installed = [{**_make_method_row(cap0, purpose=f"{cap0} from {pb0}", provider=pb0, digest=dig0), "provider_sha256": f"sha_{pb0}"}]
        active_grant_a = [{
            "capability_version": cap0,
            "portable_sha256": dig0,
            "plugin": {"id": pa0.split("@")[0], "version": pa0.split("@")[1], "sha256": f"sha_{pa0}"},
        }]
        brief_pin_a_string = {"scope": "module:m1", "allowed_tools": ["gx_decide_revision"], "capabilities": [cap0]}
        with patch.object(catalog_index, "installed_methods", return_value=only_b_installed):
            miss_rows = capability_summary._resolve_no_catalog_module_methods(
                dummy_conn, "r1", "module:m1", brief_pin_a_string, active_grant_a,
            )
        self.assertEqual(len(miss_rows), 1)
        self.assertEqual(miss_rows[0]["provider"], pa0)
        self.assertEqual(miss_rows[0]["digest"], dig0)
        self.assertEqual(miss_rows[0]["status"], "pinned_deployment_missing")
        self.assertFalse(miss_rows[0]["execution_granted"])
        self.assertEqual(miss_rows[0]["installation_status"], "unavailable")

        # Case A3 (Codex R01 #1): pinned provider A IS installed, but its provider_sha256 CHANGED!
        mutated_a_installed = [{**_make_method_row(cap0, purpose=f"{cap0} from {pa0}", provider=pa0, digest=dig0), "provider_sha256": "sha_TAMPERED"}]
        with patch.object(catalog_index, "installed_methods", return_value=mutated_a_installed):
            sha_miss = capability_summary._resolve_no_catalog_module_methods(
                dummy_conn, "r1", "module:m1", brief_pin_a_string, active_grant_a,
            )
        self.assertEqual(len(sha_miss), 1)
        self.assertEqual(sha_miss[0]["provider"], pa0)
        self.assertEqual(sha_miss[0]["status"], "pinned_deployment_missing")
        self.assertFalse(sha_miss[0]["execution_granted"])

        # Case A4 (Codex R01 #1): harness_policy enabled -> missing on-disk deployment file also returns pinned_deployment_missing!
        good_sha_missing_file = [{
            **_make_method_row(cap0, purpose=f"{cap0} from {pa0}", provider=pa0, digest=dig0),
            "provider_sha256": f"sha_{pa0}",
            "_deployment_files": ["plugins/installed/does-not-exist/0.0.0/missing.py"],
        }]
        with patch.object(catalog_index, "installed_methods", return_value=good_sha_missing_file):
            file_miss = capability_summary._resolve_no_catalog_module_methods(
                dummy_conn, "r1", "module:m1", brief_pin_a_string, active_grant_a,
                inputs={"harness_policy": harness_policy.VERSION},
            )
        self.assertEqual(file_miss[0]["provider"], pa0)
        self.assertEqual(file_miss[0]["status"], "pinned_deployment_missing")
        self.assertFalse(file_miss[0]["execution_granted"])

        # Case A5: originally unpinned grant (prov is None) with unique installed provider B -> resolves B cleanly!
        brief_unpinned_one = {"scope": "module:m1", "allowed_tools": ["gx_decide_revision"], "capabilities": [{"capability_version": cap0, "portable_sha256": dig0}]}
        with patch.object(catalog_index, "installed_methods", return_value=only_b_installed):
            uniq_ok = capability_summary._resolve_no_catalog_module_methods(
                dummy_conn, "r1", "module:m1", brief_unpinned_one, [],
            )
        self.assertEqual(len(uniq_ok), 1)
        self.assertEqual(uniq_ok[0]["provider"], pb0)
        self.assertEqual(uniq_ok[0]["status"], "available")
        self.assertTrue(uniq_ok[0]["execution_granted"])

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

        # Ordered out-of-band delivered_entries telemetry (exact wire order verified against independent oracle!)
        pkt_a3 = {"capability_summary": unified_cs, "module_catalog": []}
        m_u = v62_lead.measure_discovery_budget(pkt_a3)
        self.assertEqual(m_u["fold_state"], "full_cards")
        self.assertEqual(
            [e["ref"] for e in m_u["delivered_entries"]],
            ["m-exec@1", "m-sel@1", "m-amb@1", "r-flow@1", "mod-a@1", "sk-guide@1"],
        )
        self.assertEqual([e["ref"] for e in m_u["delivered_entries"]], _wire_order_refs(pkt_a3))
        self.assertEqual(m_u["delivered_entries"][2]["provider"], "org.gx.p1@1.0.0")
        self.assertEqual(m_u["delivered_entries"][2]["digest"], "abc123")
        self.assertEqual(m_u["delivered_entries"][2]["action"], "select_exact_provider")
        self.assertEqual(m_u["delivered_entries"][1]["material_state"], "needs_binding")

        # Codex R01 #3: legacy layout wire order (`ids.canonical_json` sort_keys=True puts
        # `compatible_recipes` before `top_ready_methods`, and `capability_summary` before `module_catalog`).
        pkt_legacy_wire = {
            "capability_summary": {
                "scope": "run",
                "top_ready_methods": [{"ref": "M_method@1", "entry": "add_node"}],
                "compatible_recipes": [{"ref": "R_recipe@1", "entry": "gx_instantiate_recipe"}],
                "top_skills": [{"ref": "S_skill@1", "entry": "gx_query_catalog"}],
                "needs_exact_provider": [{"ref": "N_ambig@1", "action": "select_exact_provider"}],
            },
            "module_catalog": [{"module_id": "Z_mod", "version": "1", "purpose": "mod"}],
        }
        wire_str = ids.canonical_json(pkt_legacy_wire)
        self.assertLess(wire_str.index("R_recipe@1"), wire_str.index("N_ambig@1"))
        self.assertLess(wire_str.index("N_ambig@1"), wire_str.index("M_method@1"))
        self.assertLess(wire_str.index("M_method@1"), wire_str.index("S_skill@1"))
        self.assertLess(wire_str.index("S_skill@1"), wire_str.index("Z_mod"))
        m_leg = v62_lead.measure_discovery_budget(pkt_legacy_wire)
        leg_refs = [e["ref"] for e in m_leg["delivered_entries"]]
        self.assertEqual(leg_refs, ["R_recipe@1", "N_ambig@1", "M_method@1", "S_skill@1", "Z_mod@1"])
        self.assertEqual(leg_refs, _wire_order_refs(pkt_legacy_wire))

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
                self.assertGreater(st_a2["candidate_recovery"]["recipe_output_bytes"], 0)
                self.assertGreaterEqual(st_a2["candidate_recovery"]["read_bytes"], 0)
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
        # Conservative B2-C7 default-mode gate: defaults stay legacy until Stage 2C live Lead action validation!
        self.assertEqual(capability_summary.DEFAULT_RANKING_MODE, "legacy")
        self.assertEqual(capability_summary.DEFAULT_LAYOUT_MODE, "legacy")
        self.assertEqual(report["default_cell"], "OldRank+OldLayout")
        for cname, stats in by_cell.items():
            self.assertLessEqual(stats["max_combined_bytes"], capability_summary.MAX_SUMMARY_BYTES, f"{cname} exceeded 1536 B")
            self.assertTrue(stats["all_wire_orders_matched"], f"{cname} wire order mismatch")
            self.assertTrue(stats["all_pure_zero_io"], f"{cname} non-zero pure pipeline I/O")
        # Both A2+OldLayout and A2+A3 strictly improve confirmed packet Hit@1 over OldRank+OldLayout with 0 Hit@5 regression!
        for cand_cell in ("A2+OldLayout", "A2+A3"):
            self.assertGreater(
                by_cell[cand_cell]["confirmed_hit1"],
                by_cell["OldRank+OldLayout"]["confirmed_hit1"],
                f"Expected {cand_cell} confirmed Hit@1 improvement: {by_cell}",
            )
            self.assertGreaterEqual(
                by_cell[cand_cell]["confirmed_hit5"],
                by_cell["OldRank+OldLayout"]["confirmed_hit5"],
                f"Expected {cand_cell} confirmed Hit@5 >= baseline: {by_cell}",
            )
            self.assertGreaterEqual(
                by_cell[cand_cell]["real_frozen_archive"]["confirmed_hit1"],
                by_cell["OldRank+OldLayout"]["real_frozen_archive"]["confirmed_hit1"],
                f"Expected {cand_cell} zero regression on real frozen archives: {by_cell}",
            )
            # Uninformative-stop honesty: A2 must never report a false `matched` card on an unanswerable goal!
            self.assertTrue(by_cell[cand_cell]["uninformative_stop"]["all_no_false_ready_match"])
            self.assertTrue(by_cell[cand_cell]["uninformative_stop"]["all_cards_missing"])
            self.assertTrue(by_cell[cand_cell]["uninformative_stop"]["all_cards_tie_broken_lexically"])
        # Unknown-as-miss lower bound strictly < confirmed rate because real root_delivery unconfirmed probes are present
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
