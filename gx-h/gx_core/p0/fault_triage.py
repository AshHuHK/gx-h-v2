"""Three-way input slot reconciliation, incident coalescing, blast-radius isolation, and minimal read-only diagnostic sub-seat.

Zero overhead on normal runs (0 extra turns, 0 extra brief keys when no admitted node fails):
- Records structured three-way slot ledgers ``(requested_named_inputs, resolved_slot_bindings,
  branch_governed_versions)`` and fails fast with ``platform_slot_binding_mismatch`` before
  job submission if any requested role ``R`` does not land in slot ``R``.
- Coalesces repeated failures sharing ``(capability_id, failure_code, diagnostic_fingerprint)``
  into one incident while preserving every raw failed node ID and receipt for audit.
- Deterministic blast-radius isolation pauses ONLY pending descendants that depend on the
  failed node or consume a damaged shared input; unaffected sibling branches continue running.
- Routine deterministic failures and scientific zero-pass results wake 0 diagnostic sub-seats.
  ONLY when an unexplained contradiction between original artifacts persists after built-in
  checks, OR the same cause recurs after a substantive fix with unknown root cause (and with
  new evidence — never re-waking on unchanged evidence), GX opens ONE strictly read-only
  diagnostic sub-seat (``capabilities=[]``, zero job-dispatch tools, default max 3 turns
  auto-reserved from available root budget, explicit 0 GPU/Job quotas) whose minimal diagnosis
  (``root_cause``/``unknown``, ``failing_handoff``, optional ``recovery_artifact``) is
  auto-assembled into a sourced outer report from authentic read receipts.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from typing import Any, Mapping

from ..artifacts.tabular import parsed_content_type
from .. import budgets
from ..artifacts import ArtifactService
from ..capabilities import manifest as cap_manifest, registry
from ..domain import clock, ids
from ..errors import BudgetExceeded, GxError, SchemaInvalid
from ..persistence import store

EVENT_INCIDENT_RECORDED = "v625.fault_incident.recorded"
EVENT_TRIAGE_OPENED = "v625.fault_triage.opened"
EVENT_TRIAGE_RECOVERED = "v625.fault_triage.recovered"
EVENT_BLAST_RADIUS_ISOLATED = "v625.blast_radius.isolated"

DEFAULT_DIAGNOSTIC_MAX_TURNS = 3
DIAGNOSTIC_ELIGIBLE_CLASSIFICATIONS = frozenset({
    "unexplained_original_contradiction",
    "post_fix_recurrence_unknown",
})
_CONTRADICTION_CODES = frozenset({
    "unexplained_original_contradiction",
    "original_contradiction",
    "artifact_contradiction",
    "CHEMICAL_IDENTITY_CONTRADICTION",
    "PROVENANCE_CONTRADICTION",
})

_ID_PATTERNS = (
    (re.compile(r"\bgxa_[0-9a-zA-Z]+\b"), "<artifact>"),
    (re.compile(r"\bnode_[0-9a-fA-F]+\b"), "<node>"),
    (re.compile(r"\bbranch_[0-9a-fA-F]+\b"), "<branch>"),
    (re.compile(r"\bgxj_[0-9a-zA-Z]+\b"), "<job>"),
    (re.compile(r"\bgxr_[0-9a-zA-Z]+\b"), "<run>"),
    (re.compile(r"\bmodule_[0-9a-fA-F]+\b"), "<module>"),
    (re.compile(r"\b[0-9a-f]{32,64}\b"), "<sha>"),
)

_KIND_TO_ROLE = {
    "mmcif_structure": "structure",
    "pdb_structure": "structure",
    "structure": "structure",
    "gx_target_spec": "target_spec",
    "target_spec": "target_spec",
    "gx_evaluation_criteria": "evaluation_criteria",
    "evaluation_criteria": "evaluation_criteria",
    "gx_candidate_cohort": "parent_cohort",
    "candidate_cohort": "parent_cohort",
    "parent_cohort": "parent_cohort",
}


def ensure_tables(conn: sqlite3.Connection) -> None:
    """Idempotently ensure slot-ledger and fault-incident tables exist (safe on resumed DBs)."""
    conn.execute(
        """CREATE TABLE IF NOT EXISTS p0_node_slot_ledgers (
            node_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            capability TEXT NOT NULL,
            requested_named_json TEXT,
            resolved_slots_json TEXT,
            governed_versions_json TEXT,
            reconciliation_status TEXT NOT NULL DEFAULT 'REQUESTED',
            mismatch_json TEXT,
            recorded_at TEXT NOT NULL
        )"""
    )
    conn.execute(
        """CREATE INDEX IF NOT EXISTS idx_p0_node_slot_ledgers_run
        ON p0_node_slot_ledgers(run_id, capability)"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS p0_fault_incidents (
            incident_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            capability_id TEXT NOT NULL,
            failure_code TEXT NOT NULL,
            diagnostic_fingerprint TEXT NOT NULL,
            classification TEXT NOT NULL,
            status TEXT NOT NULL,
            diagnosis TEXT NOT NULL,
            recommended_action TEXT NOT NULL,
            occurrence_count INTEGER NOT NULL DEFAULT 1,
            affected_node_ids_json TEXT NOT NULL,
            first_node_id TEXT NOT NULL,
            latest_node_id TEXT NOT NULL,
            first_event_id INTEGER,
            latest_event_id INTEGER,
            slot_ledger_json TEXT,
            latest_receipt_json TEXT,
            triage_module_id TEXT,
            recovered_node_id TEXT,
            recovered_job_id TEXT,
            recovered_status TEXT,
            fix_attempts INTEGER NOT NULL DEFAULT 0,
            latest_input_signature TEXT,
            latest_evidence_digest TEXT,
            last_diagnosed_evidence_digest TEXT,
            diagnostic_wake_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(run_id, capability_id, failure_code, diagnostic_fingerprint)
        )"""
    )
    existing_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(p0_fault_incidents)").fetchall()
    }
    for col_name, col_ddl in (
        ("fix_attempts", "INTEGER NOT NULL DEFAULT 0"),
        ("latest_input_signature", "TEXT"),
        ("latest_evidence_digest", "TEXT"),
        ("last_diagnosed_evidence_digest", "TEXT"),
        ("diagnostic_wake_count", "INTEGER NOT NULL DEFAULT 0"),
        ("goal_version", "INTEGER"),
    ):
        if col_name not in existing_cols:
            conn.execute(f"ALTER TABLE p0_fault_incidents ADD COLUMN {col_name} {col_ddl}")
    conn.execute(
        """CREATE INDEX IF NOT EXISTS idx_p0_fault_incidents_run
        ON p0_fault_incidents(run_id, status)"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS p0_decision_fault_tracker (
            tracker_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            goal_version INTEGER NOT NULL DEFAULT 1,
            scope TEXT NOT NULL,
            action_key TEXT NOT NULL,
            cause_key TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'ACTIVE',
            occurrence_count INTEGER NOT NULL DEFAULT 1,
            post_fix_recurrences INTEGER NOT NULL DEFAULT 0,
            last_attempt_sha TEXT,
            last_call_id TEXT,
            last_turn_id TEXT,
            last_task_id TEXT,
            latest_message TEXT,
            first_event_id INTEGER,
            latest_event_id INTEGER,
            diagnostic_module_id TEXT,
            diagnostic_wake_count INTEGER NOT NULL DEFAULT 0,
            resolved_event_id INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(run_id, goal_version, scope, action_key, cause_key)
        )"""
    )
    conn.execute(
        """CREATE INDEX IF NOT EXISTS idx_p0_decision_fault_tracker_run
        ON p0_decision_fault_tracker(run_id, status)"""
    )


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


_GENERIC_ARTIFACT_KINDS = frozenset({
    "", "material", "input", "run_input", "file", "artifact", "job_output", "derived_transform", "observation",
})


def _artifact_kind(conn: sqlite3.Connection, run_id: str, ref: str | None) -> str | None:
    if not isinstance(ref, str) or not ref:
        return None
    row = conn.execute(
        "SELECT kind, schema_ref, media_type, rel_path FROM artifacts WHERE artifact_ref=? AND (run_id=? OR run_id IS NULL)",
        (ref, run_id),
    ).fetchone()
    if row is None:
        return None
    kind = (row["kind"] or "").strip().lower()
    if kind and kind not in _GENERIC_ARTIFACT_KINDS:
        return kind
    schema_ref = (row["schema_ref"] or "").strip().lower()
    if schema_ref:
        return schema_ref
    media = parsed_content_type(row["media_type"]).get_content_type()
    rel = (row["rel_path"] or "").lower()
    if rel.endswith((".cif", ".mmcif")) or media in ("chemical/x-mmcif", "chemical/x-cif"):
        return "mmcif_structure"
    if rel.endswith(".pdb") or media == "chemical/x-pdb":
        return "pdb_structure"
    # Fall back to PI-declared role on runs.inputs_json files when artifact kind is generic
    run_row = conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if run_row and run_row["inputs_json"]:
        try:
            doc = json.loads(run_row["inputs_json"])
            for f in doc.get("files") or ():
                if isinstance(f, dict) and f.get("artifact_ref") == ref:
                    frole = str(f.get("role") or "").strip().lower()
                    if frole:
                        return frole
                    fname = str(f.get("name") or f.get("path") or "").lower()
                    if fname.endswith((".cif", ".mmcif")):
                        return "mmcif_structure"
                    if fname.endswith(".pdb"):
                        return "pdb_structure"
        except ValueError:
            pass
    return kind or None


def infer_role_from_artifact(conn: sqlite3.Connection, run_id: str, ref: str | None) -> str | None:
    """Strictly deterministic artifact-kind -> canonical role classification (returns None if uncertain)."""
    kind = _artifact_kind(conn, run_id, ref)
    if not kind:
        return None
    norm = kind.replace("-", "_")
    if norm in _KIND_TO_ROLE:
        return _KIND_TO_ROLE[norm]
    if "target_spec" in norm:
        return "target_spec"
    if "evaluation_criteria" in norm:
        return "evaluation_criteria"
    if "candidate_cohort" in norm:
        return "parent_cohort"
    if norm in ("mmcif", "pdb") or norm.endswith("_structure"):
        return "structure"
    return None


# ---------------------------------------------------------------------------
# Three-way slot reconciliation ledger
# ---------------------------------------------------------------------------

def record_requested_slots(
    tx: sqlite3.Connection,
    run_id: str,
    node_id: str,
    capability: str,
    requested_named: Mapping[str, str],
) -> None:
    """Persist the caller's requested {role: ref} bindings when a node is committed."""
    if not requested_named:
        return
    ensure_tables(tx)
    tx.execute(
        """INSERT INTO p0_node_slot_ledgers(
            node_id, run_id, capability, requested_named_json, reconciliation_status, recorded_at
        ) VALUES(?,?,?,?,?,?)
        ON CONFLICT(node_id) DO UPDATE SET
            requested_named_json=excluded.requested_named_json,
            recorded_at=excluded.recorded_at""",
        (node_id, run_id, capability, ids.canonical_json(dict(requested_named)), "REQUESTED", clock.now_iso()),
    )


def requested_slots_for_node(conn: sqlite3.Connection, node_id: str) -> dict[str, str] | None:
    if not _has_table(conn, "p0_node_slot_ledgers"):
        return None
    row = conn.execute(
        "SELECT requested_named_json FROM p0_node_slot_ledgers WHERE node_id=?", (node_id,)
    ).fetchone()
    if row is None or not row["requested_named_json"]:
        return None
    try:
        parsed = json.loads(row["requested_named_json"])
        return dict(parsed) if isinstance(parsed, dict) else None
    except ValueError:
        return None


def _compact_governed(adopted: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        role: {
            "artifact_ref": info.get("artifact_ref"),
            "artifact_sha256": info.get("artifact_sha256"),
            "branch_id": info.get("branch_id"),
            "decision_ref": info.get("decision_ref"),
        }
        for role, info in sorted((adopted or {}).items())
        if isinstance(info, Mapping)
    }


def analyze_slot_misbinding(
    conn: sqlite3.Connection,
    run_id: str,
    capability: str,
    bound_slots: Mapping[str, str],
    *,
    requested_named: Mapping[str, str] | None = None,
    branch_governed: Mapping[str, Mapping[str, Any]] | None = None,
    edge_origins: Mapping[str, str | None] | None = None,
) -> list[dict[str, Any]]:
    """Detect both explicit requested-vs-bound slot mismatches and kind-vs-slot misbindings."""
    mismatches: list[dict[str, Any]] = []
    bound = dict(bound_slots or {})
    origins = dict(edge_origins or {})

    # 1. Exact requested_named[R] vs resolved bound_slots[R] check (hard invariant!)
    if requested_named:
        for role, expected_ref in requested_named.items():
            actual_ref = bound.get(role)
            if actual_ref != expected_ref:
                actual_slots = [k for k, v in bound.items() if v == expected_ref]
                mismatches.append({
                    "kind": "requested_role_slot_mismatch",
                    "role": role,
                    "requested_artifact_ref": expected_ref,
                    "requested_artifact_kind": _artifact_kind(conn, run_id, expected_ref),
                    "bound_artifact_ref": actual_ref,
                    "bound_artifact_kind": _artifact_kind(conn, run_id, actual_ref),
                    "requested_landed_in_slots": actual_slots,
                })

    # 2. Kind-vs-slot misbinding diagnostic (catches legacy positional slot swaps without guessing
    #    on contract-defaulted / authorized-lookup slots).
    if not mismatches and len(bound) >= 2:
        inferred_by_slot = {
            slot: infer_role_from_artifact(conn, run_id, ref)
            for slot, ref in bound.items()
        }
        for slot, ref in bound.items():
            if origins.get(slot) not in (None, "explicit"):
                continue
            if requested_named and slot not in requested_named:
                continue
            inferred = inferred_by_slot.get(slot)
            if not inferred or inferred == slot:
                continue
            if inferred in bound and inferred_by_slot.get(inferred) != inferred:
                mismatches.append({
                    "kind": "artifact_kind_slot_swap",
                    "role": slot,
                    "bound_artifact_ref": ref,
                    "bound_artifact_kind": _artifact_kind(conn, run_id, ref),
                    "expected_role_for_bound_artifact": inferred,
                    "actual_slot_holding_role_artifact": next(
                        (s for s, inf in inferred_by_slot.items() if inf == slot),
                        None,
                    ),
                })

    return mismatches


def requested_deliveries(spec, requested, refs, ports, graph_inputs, edges):
    """Follow each requested occurrence through the graph and trusted forward transformations.

    A pre-position ledger can still name a unique source. Ambiguity is not evidence
    for a particular output, even when a binder happens to return the same bytes.
    """
    inputs = spec["inputs"]
    roles = spec.get("input_role_order") or ()
    graph = {entry["input_index"]: entry for entry in graph_inputs or ()}
    resolved, conflicts = {}, []
    for role, original in requested.items():
        positions = [i for i, source in enumerate(inputs) if source == original
                     and (role not in roles or roles[i:i+1] == [role])]
        index = positions[0] if len(positions) == 1 else None
        edge = edges.get(role)
        location = graph.get(index, {})
        source = refs[index] if index is not None and index < len(refs) else None
        upstream = location.get("upstream_node_id")
        expected = source
        problem = None
        if index is None or source is None:
            problem = "unknown_occurrence"
        elif ((upstream or source) != original or location.get("source_artifact_ref") != source
              or location.get("upstream_output_name") != ports.get(index)):
            problem = "graph_source"
        elif (not edge or edge.role != role or edge.input_index != index or edge.source_artifact_ref != source
              or edge.upstream_node_id != upstream or edge.upstream_output_name != ports.get(index)):
            problem = "bound_occurrence"
        else:
            for step in edge.projections or ():
                if (step.get("source_ref") != expected or not step.get("artifact_ref")
                        or step.get("purpose", edge.port_purpose) != edge.port_purpose):
                    problem = "projection_discontinuity"
                    break
                expected = step["artifact_ref"]
        resolved[role] = expected or original
        if problem:
            conflicts.append({"role": role, "input_index": index, "stage": problem, "source_ref": source,
                              "requested_output": ports.get(index), "actual_edge": edge.record() if edge else None})
    return resolved, conflicts


def reconcile_and_record(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    node_id: str,
    branch_id: str,
    capability: str,
    bound_slots: Mapping[str, str],
    resolved_requested: Mapping[str, str] | None = None,
    edge_conflicts=(),
    edge_origins: Mapping[str, str | None] | None = None,
    persist: bool = True,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Build and persist the three-way slot reconciliation ledger before Job submission."""
    from . import seat_routing

    original = requested_slots_for_node(conn, node_id)
    req_map = dict(resolved_requested) if resolved_requested is not None else original
    adopted = seat_routing.adopted_branch_versions(conn, run_id, branch_id)
    gov_summary = _compact_governed(adopted)

    resolved_detailed = {
        slot: {
            "artifact_ref": ref,
            "artifact_kind": _artifact_kind(conn, run_id, ref),
            "inferred_role": infer_role_from_artifact(conn, run_id, ref),
        }
        for slot, ref in dict(bound_slots or {}).items()
    }
    mismatches = analyze_slot_misbinding(
        conn,
        run_id,
        capability,
        bound_slots,
        requested_named=req_map,
        branch_governed=gov_summary,
        edge_origins=edge_origins,
    )
    for conflict in edge_conflicts:
        role = conflict["role"]
        mismatches.insert(0, dict(conflict, kind="requested_role_slot_mismatch",
            requested_artifact_ref=req_map[role], bound_artifact_ref=bound_slots.get(role),
            requested_landed_in_slots=[k for k, ref in bound_slots.items() if ref == req_map[role]]))
    status = "MISMATCH" if mismatches else "MATCHED"
    ledger = {
        "node_id": node_id,
        "capability": capability,
        "branch_id": seat_routing.normalize_branch_id(branch_id),
        "requested_named_inputs": original if original is not None else req_map,
        "expected_deliveries": req_map,
        "resolved_slot_bindings": dict(bound_slots or {}),
        "resolved_slot_details": resolved_detailed,
        "branch_governed_versions": gov_summary,
        "reconciliation_status": status,
        "mismatches": mismatches,
    }
    if persist:
        def _write(tx: sqlite3.Connection) -> None:
            ensure_tables(tx)
            tx.execute(
                """INSERT INTO p0_node_slot_ledgers(
                    node_id, run_id, capability, requested_named_json, resolved_slots_json,
                    governed_versions_json, reconciliation_status, mismatch_json, recorded_at
                ) VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(node_id) DO UPDATE SET
                    requested_named_json=COALESCE(p0_node_slot_ledgers.requested_named_json, excluded.requested_named_json),
                    resolved_slots_json=excluded.resolved_slots_json,
                    governed_versions_json=excluded.governed_versions_json,
                    reconciliation_status=excluded.reconciliation_status,
                    mismatch_json=excluded.mismatch_json,
                    recorded_at=excluded.recorded_at""",
                (
                    node_id,
                    run_id,
                    capability,
                    ids.canonical_json(req_map) if req_map is not None else None,
                    ids.canonical_json(dict(bound_slots or {})),
                    ids.canonical_json(gov_summary),
                    status,
                    ids.canonical_json(mismatches) if mismatches else None,
                    clock.now_iso(),
                ),
            )
        if conn.in_transaction:
            _write(conn)
        else:
            with store.transaction(conn, transaction_owner="FaultTriage", operation="record_slot_ledger", run_id=run_id) as tx:
                _write(tx)
    return ledger, mismatches


def ledger_for_node(conn: sqlite3.Connection, node_id: str) -> dict[str, Any] | None:
    if not _has_table(conn, "p0_node_slot_ledgers"):
        return None
    row = conn.execute("SELECT * FROM p0_node_slot_ledgers WHERE node_id=?", (node_id,)).fetchone()
    if row is None:
        return None
    return {
        "node_id": row["node_id"],
        "capability": row["capability"],
        "requested_named_inputs": json.loads(row["requested_named_json"]) if row["requested_named_json"] else None,
        "resolved_slot_bindings": json.loads(row["resolved_slots_json"]) if row["resolved_slots_json"] else None,
        "branch_governed_versions": json.loads(row["governed_versions_json"]) if row["governed_versions_json"] else None,
        "reconciliation_status": row["reconciliation_status"],
        "mismatches": json.loads(row["mismatch_json"]) if row["mismatch_json"] else [],
    }


# ---------------------------------------------------------------------------
# Incident coalescing & deterministic root-cause classification
# ---------------------------------------------------------------------------

def diagnostic_fingerprint(capability_id: str, failure_code: str, reason: str | None) -> str:
    """Normalize per-node / per-artifact IDs so identical failures coalesce to 1 fingerprint."""
    text = str(reason or "").strip()
    for pat, token in _ID_PATTERNS:
        text = pat.sub(token, text)
    text = " ".join(text.split())[:240]
    return ids.sha256_of_obj([capability_id, failure_code, text])[:24]


def _extract_failure_code(reason: str | None, failure_detail: Mapping[str, Any] | None) -> str:
    if isinstance(failure_detail, Mapping):
        for key in ("reason", "code", "error_code"):
            val = failure_detail.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    text = str(reason or "")
    if "platform_slot_binding_mismatch" in text or "Platform slot binding mismatch" in text:
        return "platform_slot_binding_mismatch"
    if "does not match branch" in text and "governing adopted version" in text:
        return "branch_adopted_version_mismatch"
    if "requires formally adopted governing version" in text:
        return "missing_required_governing_adoption"
    if "missing required governed input" in text:
        return "missing_required_governing_input"
    m = re.match(r"^([A-Z][A-Z0-9_]{2,40}):", text.strip())
    if m:
        return m.group(1)
    return "EXECUTION_FAILED"


def classify_incident(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    capability_id: str,
    failure_code: str,
    reason: str | None,
    slot_ledger: Mapping[str, Any] | None = None,
    failure_detail: Mapping[str, Any] | None = None,
) -> tuple[str, str, str, str]:
    """Classify a failed node incident into (classification, status, diagnosis, recommended_action).

    Strictly separates platform/slot/env bugs (single-shot stop-loss, never mislead Lead
    to change scientific plan) from multi-spec scientific choices and recoverable downstream faults.
    """
    mismatches = list((slot_ledger or {}).get("mismatches") or ())
    bound_slots = (slot_ledger or {}).get("resolved_slot_bindings") or {}

    # Also detect pre-fix kind-vs-slot misbinding directly from bound_slots if not already computed
    if not mismatches and bound_slots:
        mismatches = analyze_slot_misbinding(
            conn,
            run_id,
            capability_id,
            bound_slots,
            requested_named=(slot_ledger or {}).get("requested_named_inputs"),
            branch_governed=(slot_ledger or {}).get("branch_governed_versions"),
        )

    if failure_code == "platform_slot_binding_mismatch" or mismatches:
        ordered_mm = sorted(
            mismatches,
            key=lambda m: (0 if m.get("role") in ("target_spec", "evaluation_criteria") else 1, str(m.get("role") or "")),
        )
        parts = []
        for mm in ordered_mm[:4]:
            dst_role = mm.get("role") or "unknown"
            bound_ref = mm.get("bound_artifact_ref")
            src_role = (
                mm.get("expected_role_for_bound_artifact")
                or infer_role_from_artifact(conn, run_id, bound_ref)
                or mm.get("bound_artifact_kind")
                or "non-matching artifact"
            )
            parts.append(f"{src_role} ({bound_ref or mm.get('requested_artifact_ref')}) -> '{dst_role}' slot")
        summary_slots = "; ".join(parts) if parts else "slot mismatch"
        diagnosis = (
            f"Platform slot binding mismatch on {capability_id}: {summary_slots}. "
            "Lead's scientific plan and inputs are NOT at fault."
        )
        action = (
            "Stop-loss: do NOT alter the scientific plan or re-run upstream generation jobs; "
            "report platform slot misbinding and proceed with unaffected routes or submit named {role: ref} bindings after fix."
        )
        return "platform_binding_mismatch", "BLOCKED_PLATFORM", diagnosis, action

    text_low = str(reason or "").lower()
    if failure_code in ("ENV_NOT_READY", "ENVIRONMENT_BROKEN") or "environment" in text_low and "not ready" in text_low:
        diagnosis = f"Execution environment for {capability_id} is unavailable or broken on this host."
        action = "Stop-loss for this engine; continue unaffected ready branches or repair environment via science-env register."
        return "environment_fault", "BLOCKED_PLATFORM", diagnosis, action

    if failure_code in ("missing_required_governing_adoption", "missing_required_governing_input"):
        # Check if the demanded governed role doesn't even exist on this capability's input slots!
        try:
            m_doc = registry.candidate(conn, capability_id)["manifest"]
            cap_roles = set(cap_manifest.input_roles(m_doc))
        except Exception:
            cap_roles = set()
        demanded_role = None
        for rname in ("evaluation_criteria", "target_spec", "candidate_cohort"):
            if f"role {rname}" in text_low:
                demanded_role = rname
                break
        if demanded_role and cap_roles and demanded_role not in cap_roles:
            diagnosis = (
                f"Platform package-label bleed on {capability_id}: role '{demanded_role}' was demanded "
                f"even though {capability_id} only declares input roles {sorted(cap_roles)}."
            )
            action = "Stop-loss: platform governed-role leak, not a scientific error; do not retry blindly."
            return "platform_binding_mismatch", "BLOCKED_PLATFORM", diagnosis, action

    if failure_code == "branch_adopted_version_mismatch":
        # Check if the supplied artifact in the mismatched slot actually IS a valid TargetSpec/EvaluationCriteria
        supplied_ref = None
        m_ref = re.search(r"Job input (gxa_[0-9a-zA-Z]+) for role ([a-z_]+)", str(reason or ""))
        if m_ref:
            supplied_ref, role_name = m_ref.group(1), m_ref.group(2)
            inferred = infer_role_from_artifact(conn, run_id, supplied_ref)
            if inferred and inferred != role_name:
                diagnosis = (
                    f"Slot misbinding on {capability_id}: artifact {supplied_ref} (inferred role '{inferred}', "
                    f"kind '{_artifact_kind(conn, run_id, supplied_ref)}') landed in the '{role_name}' slot "
                    "instead of its own slot. Lead's scientific plan does NOT need to change."
                )
                action = (
                    "Stop-loss / slot repair: bind inputs by explicit role name in argv_template order "
                    "without changing the scientific plan or re-running upstream generation jobs."
                )
                return "platform_binding_mismatch", "BLOCKED_PLATFORM", diagnosis, action
            if inferred == role_name:
                diagnosis = (
                    f"Multi-spec conflict on {capability_id}: two distinct valid '{role_name}' artifacts "
                    "were referenced on the same branch."
                )
                action = (
                    "Escalate via gx_request_guidance so Lead decides scientifically whether to keep the "
                    "frozen branch version or open a new branch adopting the alternate spec."
                )
                return "multi_spec_ambiguity", "NEEDS_LEAD_DECISION", diagnosis, action

    # Unexplained contradiction between original artifacts that built-in deterministic checks could not resolve
    detail_map = dict(failure_detail) if isinstance(failure_detail, Mapping) else {}
    if (
        failure_code in _CONTRADICTION_CODES
        or bool(detail_map.get("unexplained_contradiction"))
        or "unexplained contradiction" in text_low
        or "contradiction between original" in text_low
    ):
        diagnosis = (
            f"Unexplained original-artifact contradiction on {capability_id} ({failure_code}): "
            f"{str(reason or 'contradiction unresolved by built-in checks')[:220]}"
        )
        action = (
            "Eligible for ONE read-only diagnostic sub-seat (zero job-dispatch authority) to inspect "
            "the conflicting originals and report root_cause (or 'unknown'), failing_handoff, and optional recovery_artifact."
        )
        return "unexplained_original_contradiction", "NEEDS_DIAGNOSIS", diagnosis, action

    # Routine deterministic downstream failure: coalesce once for Lead; 0 diagnostic wakes on first occurrence!
    diagnosis = (
        f"Downstream execution fault on {capability_id} ({failure_code}): "
        f"{str(reason or 'job execution failed')[:220]}"
    )
    action = (
        "Coalesced deterministic fault (0 diagnostic sub-seat wakes on first occurrence). "
        "Lead may repair affected inputs/parameters and re-dispatch via normal entry reusing upstream SUCCEEDED artifacts; "
        "a read-only diagnostic sub-seat wakes only if the same cause recurs after a substantive fix with unknown root cause."
    )
    return "recoverable_downstream_fault", "OPEN", diagnosis, action


def _node_input_signature(
    capability: str,
    node_dict: Mapping[str, Any],
    slot_ledger: Mapping[str, Any] | None,
) -> str:
    raw_spec = node_dict.get("spec_json")
    spec: dict[str, Any] = {}
    if isinstance(raw_spec, str) and raw_spec:
        try:
            parsed = json.loads(raw_spec)
            if isinstance(parsed, dict):
                spec = parsed
        except ValueError:
            spec = {}
    elif isinstance(raw_spec, Mapping):
        spec = dict(raw_spec)
    return ids.sha256_of_obj({
        "capability": capability,
        "inputs": spec.get("inputs"),
        "parameters": spec.get("parameters"),
        "slot_bindings": (slot_ledger or {}).get("resolved_slot_bindings"),
    })[:24]


def _incident_evidence_digest(
    capability: str,
    failure_code: str,
    fp: str,
    input_signature: str,
    slot_ledger: Mapping[str, Any] | None,
    failure_detail: Mapping[str, Any] | None,
) -> str:
    detail = dict(failure_detail) if isinstance(failure_detail, Mapping) else {}
    # Keep deterministic evidence fields; ignore volatile node/event IDs so unchanged retries hash identically
    evidence_payload = {
        "capability_id": capability,
        "failure_code": failure_code,
        "diagnostic_fingerprint": fp,
        "input_signature": input_signature,
        "reconciliation_status": (slot_ledger or {}).get("reconciliation_status"),
        "contradiction_refs": sorted(str(r) for r in (detail.get("contradiction_refs") or ())),
        "evidence_token": detail.get("evidence_token"),
    }
    return ids.sha256_of_obj(evidence_payload)[:24]


def detect_damaged_shared_inputs(failure_detail: Mapping[str, Any] | None) -> list[str]:
    """Extract explicitly identified damaged shared input artifact refs from structured failure details."""
    if not isinstance(failure_detail, Mapping):
        return []
    refs: list[str] = []
    for key in ("damaged_artifact_ref", "corrupted_artifact_ref", "damaged_shared_input"):
        val = failure_detail.get(key)
        if isinstance(val, str) and val.strip() and val.strip() not in refs:
            refs.append(val.strip())
    for key in ("damaged_artifact_refs", "corrupted_artifact_refs", "damaged_shared_inputs"):
        vals = failure_detail.get(key)
        if isinstance(vals, (list, tuple, set)):
            for val in vals:
                if isinstance(val, str) and val.strip() and val.strip() not in refs:
                    refs.append(val.strip())
    return refs


def isolate_blast_radius(
    tx: sqlite3.Connection,
    run_id: str,
    *,
    failed_node_id: str | None = None,
    damaged_artifact_refs: list[str] | tuple[str, ...] = (),
    reason: str | None = None,
) -> dict[str, Any]:
    """Deterministically pause ONLY pending descendants impacted by a failed node or damaged shared input.

    Unaffected sibling branches and unrelated pending/running nodes continue undisturbed.
    """
    damaged_set = {str(r).strip() for r in damaged_artifact_refs if isinstance(r, str) and str(r).strip()}
    if not failed_node_id and not damaged_set:
        return {"isolated_node_ids": [], "unaffected_active_node_ids": [], "damaged_artifact_refs": []}

    rows = tx.execute(
        "SELECT node_id, branch_id, status, decision_ref, operation_key, exec_key, spec_json "
        "FROM v6_nodes WHERE run_id=? ORDER BY rowid ASC",
        (run_id,),
    ).fetchall()
    by_id: dict[str, sqlite3.Row] = {r["node_id"]: r for r in rows}
    deps_by_node: dict[str, set[str]] = {}
    inputs_by_node: dict[str, set[str]] = {}
    for r in rows:
        nid = r["node_id"]
        try:
            spec = json.loads(r["spec_json"] or "{}")
        except ValueError:
            spec = {}
        raw_inputs = spec.get("inputs") or ()
        raw_deps = spec.get("depends_on") or ()
        if isinstance(raw_inputs, Mapping):
            input_vals = [str(v) for v in raw_inputs.values() if isinstance(v, str)]
        elif isinstance(raw_inputs, (list, tuple)):
            input_vals = [str(v) for v in raw_inputs if isinstance(v, str)]
        else:
            input_vals = []
        dep_vals = [str(v) for v in raw_deps if isinstance(v, str)] if isinstance(raw_deps, (list, tuple)) else []
        inputs_by_node[nid] = set(input_vals)
        deps_by_node[nid] = {v for v in (*dep_vals, *input_vals) if v in by_id}

    impacted: set[str] = set()
    if failed_node_id and failed_node_id in by_id:
        impacted.add(failed_node_id)
    if damaged_set:
        for nid, r in by_id.items():
            if r["status"] == "PENDING" and (inputs_by_node[nid] & damaged_set):
                impacted.add(nid)

    # Transitive closure over PENDING descendants only
    changed = True
    while changed:
        changed = False
        for nid, r in by_id.items():
            if nid in impacted or r["status"] != "PENDING":
                continue
            if deps_by_node[nid] & impacted:
                impacted.add(nid)
                changed = True

    to_block = [
        nid for nid in (r["node_id"] for r in rows)
        if nid in impacted and nid != failed_node_id and by_id[nid]["status"] == "PENDING"
    ]
    isolation_reason = reason or (
        "damaged_shared_input_isolated" if damaged_set else "upstream_blast_radius_isolated"
    )
    for nid in to_block:
        cur = by_id[nid]
        tx.execute("UPDATE v6_nodes SET status='BLOCKED' WHERE node_id=? AND status='PENDING'", (nid,))
        store.append_event(
            tx,
            kind="v6.node.settled",
            actor="gx:fault_isolation",
            run_id=run_id,
            subject_kind="node",
            subject_id=nid,
            prev_state="PENDING",
            new_state="BLOCKED",
            reason=isolation_reason,
            payload={
                "node_id": nid,
                "branch_id": cur["branch_id"],
                "status": "BLOCKED",
                "decision_ref": cur["decision_ref"],
                "operation_key": cur["operation_key"],
                "exec_key": cur["exec_key"],
                "isolation": {
                    "scope": "dependent_descendants_only",
                    "failed_node_id": failed_node_id,
                    "damaged_artifact_refs": sorted(damaged_set),
                    "reason": isolation_reason,
                },
            },
        )
    if to_block:
        store.append_event(
            tx,
            kind=EVENT_BLAST_RADIUS_ISOLATED,
            actor="gx:fault_isolation",
            run_id=run_id,
            subject_kind="run",
            subject_id=run_id,
            payload={
                "failed_node_id": failed_node_id,
                "damaged_artifact_refs": sorted(damaged_set),
                "isolated_node_ids": to_block,
                "reason": isolation_reason,
            },
        )
    unaffected_active = [
        r["node_id"] for r in rows
        if r["node_id"] not in impacted and r["status"] in ("PENDING", "RUNNING")
    ]
    return {
        "isolated_node_ids": to_block,
        "unaffected_active_node_ids": unaffected_active,
        "damaged_artifact_refs": sorted(damaged_set),
    }


def _node_causal_origin(tx: sqlite3.Connection, run_id: str, node_dict: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve a node's goal_version and commissioning decision metadata for causal recurrence checks."""
    dec_ref = node_dict.get("decision_ref")
    info: dict[str, Any] = {
        "decision_ref": dec_ref,
        "decision_event_id": None,
        "task_id": None,
        "thread_id": None,
        "turn_id": None,
        "event_cursor": None,
        "goal_version": None,
    }
    if dec_ref and _has_table(tx, "v6_decisions"):
        row = tx.execute(
            """SELECT d.decision_ref, d.task_id, d.thread_id, d.turn_id,
                      json_extract(d.receipt_json, '$.event_id') AS decision_event_id,
                      t.goal_version, c.event_cursor
               FROM v6_decisions d
               LEFT JOIN v6_decision_tasks t ON t.run_id=d.run_id AND t.task_id=d.task_id
               LEFT JOIN research_contexts c ON c.context_ref=t.context_ref
               WHERE d.run_id=? AND d.decision_ref=? LIMIT 1""",
            (run_id, dec_ref),
        ).fetchone()
        if row is not None:
            info.update({
                "decision_ref": row["decision_ref"],
                "decision_event_id": int(row["decision_event_id"]) if row["decision_event_id"] is not None else None,
                "task_id": row["task_id"],
                "thread_id": row["thread_id"],
                "turn_id": row["turn_id"],
                "event_cursor": int(row["event_cursor"]) if row["event_cursor"] is not None else None,
                "goal_version": int(row["goal_version"]) if row["goal_version"] is not None else None,
            })
    if info["goal_version"] is None and _has_table(tx, "v6_goals"):
        g = tx.execute("SELECT goal_version FROM v6_goals WHERE run_id=?", (run_id,)).fetchone()
        if g is not None and g[0] is not None:
            info["goal_version"] = int(g[0])
    return info


def _is_causal_post_fix_recurrence(
    tx: sqlite3.Connection,
    run_id: str,
    existing: sqlite3.Row,
    cur_origin: Mapping[str, Any],
    *,
    prev_sig: str | None,
    input_sig: str,
    detail_map: Mapping[str, Any],
) -> bool:
    """Count 'post_fix_recurrence' ONLY when the actor received failure feedback, took a corrective
    action, and a job issued FROM that correction failed again for the same cause.
    A concurrently pre-queued sibling seed failing later NEVER counts as recurrence.
    """
    if detail_map.get("substantive_fix_attempted") is True:
        return True
    if detail_map.get("pre_queued_sibling") is True:
        return False
    if not prev_sig or prev_sig == input_sig:
        return False

    prior_fail_ev = int(existing["first_event_id"] or 0)
    prior_node_id = existing["latest_node_id"] or existing["first_node_id"]
    prior_dec_ref = None
    if prior_node_id and _has_table(tx, "v6_nodes"):
        prow = tx.execute(
            "SELECT decision_ref FROM v6_nodes WHERE run_id=? AND node_id=?",
            (run_id, prior_node_id),
        ).fetchone()
        if prow is not None:
            prior_dec_ref = prow["decision_ref"]

    cur_dec_ref = cur_origin.get("decision_ref")
    cur_dec_ev = cur_origin.get("decision_event_id")
    cur_cursor = cur_origin.get("event_cursor")

    # If real decision lineage is present, strictly require the 3-step causal chain:
    # (1) different later decision committed AFTER the prior failure event,
    # (2) deciding actor received feedback (brief cursor >= prior_fail_ev or acknowledged delivery after it),
    # (3) corrective change (prev_sig != input_sig, already verified above).
    if cur_dec_ref is not None or prior_dec_ref is not None:
        if cur_dec_ref is None or cur_dec_ref == prior_dec_ref:
            return False
        if prior_fail_ev > 0:
            if cur_dec_ev is None or cur_dec_ev <= prior_fail_ev:
                return False
            feedback_seen = (cur_cursor is not None and cur_cursor >= prior_fail_ev)
            if not feedback_seen and cur_origin.get("thread_id") and _has_table(tx, "p0_root_deliveries"):
                ack = tx.execute(
                    """SELECT 1 FROM p0_root_deliveries
                       WHERE run_id=? AND thread_id=? AND method='turn/start' AND state='acknowledged'
                         AND event_id>? AND event_id<? LIMIT 1""",
                    (run_id, cur_origin["thread_id"], prior_fail_ev, cur_dec_ev),
                ).fetchone()
                feedback_seen = ack is not None
            if not feedback_seen:
                return False
        return True

    # Pure synthetic direct-call fallback (no v6_decisions rows exist in test DB)
    return True


def data_handoff(conn, run_id, spec, *, node_id=None):
    """Return a unique producing method and input origin, never a scheduling dependency.

    Admission sees the resolved graph. Settlement can narrow that graph to the inputs
    actually selected by the binder. A projected input still belongs to its source.
    """
    refs = spec.get("inputs") or ()
    if isinstance(refs, Mapping):
        refs = list(refs.values())
    if node_id and _has_table(conn, "v6_job_attempts"):
        row = conn.execute(
            "SELECT json_extract(request_json,'$.binding.input_edges') FROM v6_job_attempts "
            "WHERE run_id=? AND node_id=?", (run_id, node_id)
        ).fetchone()
        if row and row[0] is not None:
            edges = json.loads(row[0])
            if any(e.get("consumption_path") == "unknown" or e.get("candidate_input_edges") for e in edges):
                return None, f"unattributed:{node_id}"
            refs = [e.get("upstream_node_id") or e.get("source_artifact_ref") for e in edges]
    if not refs:
        return None, "no_input"
    if not all(isinstance(r, str) and r for r in refs) or len(set(refs)) != 1:
        return None, "unattributed:" + ids.sha256_of_obj(refs)[:24]

    ref = refs[0]
    if ref.startswith("node_"):
        up = conn.execute(
            "SELECT json_extract(spec_json,'$.capability'), branch_id FROM v6_nodes WHERE run_id=? AND node_id=?",
            (run_id, ref),
        ).fetchone()
        if up and up[0]:
            return up[0], f"origin:{up[0]}:{up[1]}"
    elif ref.startswith("gxa_"):
        up = conn.execute(
            "SELECT j.capability_id || '@' || j.capability_version FROM artifacts a "
            "LEFT JOIN jobs j ON j.job_id=a.job_id AND j.run_id=a.run_id WHERE a.run_id=? AND a.artifact_ref=?",
            (run_id, ref),
        ).fetchone()
        if up:
            return up[0], f"artifact:{ref}"
    return None, f"unattributed:{ref}"


def record_node_failure(
    tx: sqlite3.Connection,
    run_id: str,
    node: Mapping[str, Any],
    *,
    capability: str,
    reason: str | None,
    event_id: int | None = None,
    slot_ledger: Mapping[str, Any] | None = None,
    failure_detail: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Coalesce a settled FAILED node into p0_fault_incidents inside the settlement transaction."""
    ensure_tables(tx)
    node_dict = dict(node)
    node_id = str(node_dict["node_id"])
    cur_origin = _node_causal_origin(tx, run_id, node_dict)
    cur_gv = cur_origin.get("goal_version")
    fcode = _extract_failure_code(reason, failure_detail)
    detail_map = dict(failure_detail) if isinstance(failure_detail, Mapping) else {}
    coalescing_5tuple = None
    from . import upgrade_flags
    if upgrade_flags.cross_run_rsi(tx, run_id):
        from . import cross_run_rsi
        err_sig = cross_run_rsi.extract_error_signature(
            reason,
            detail_map.get("stderr") or detail_map.get("stderr_excerpt"),
            detail_map,
        )
        handoff_edge = detail_map.get("handoff_edge")
        input_origin = detail_map.get("input_origin")
        if not handoff_edge or not input_origin:
            spec = node_dict.get("spec_json") or {}
            producer, origin = data_handoff(tx, run_id, json.loads(spec) if isinstance(spec, str) else spec,
                                            node_id=node_id)
            input_origin = input_origin or origin
            if not handoff_edge:
                handoff_edge = f"{producer}->{capability}" if producer else "unattributed"
        coalescing_5tuple = cross_run_rsi.compute_5tuple_coalescing_key(
            run_id=run_id,
            handoff_edge=str(handoff_edge),
            input_origin=str(input_origin),
            method_version=capability,
            error_signature=err_sig,
        )
        fp = coalescing_5tuple["fingerprint"]
    else:
        fp = diagnostic_fingerprint(capability, fcode, reason)
    ledger = dict(slot_ledger) if slot_ledger is not None else ledger_for_node(tx, node_id)
    input_sig = _node_input_signature(capability, node_dict, ledger)
    ev_digest = _incident_evidence_digest(capability, fcode, fp, input_sig, ledger, failure_detail)
    classification, status, diagnosis, action = classify_incident(
        tx,
        run_id,
        capability_id=capability,
        failure_code=fcode,
        reason=reason,
        slot_ledger=ledger,
        failure_detail=failure_detail,
    )
    now = clock.now_iso()
    receipt_obj = {
        "node_id": node_id,
        "branch_id": node_dict.get("branch_id"),
        "node_branches": ({node_id: str(node_dict["branch_id"])} if node_dict.get("branch_id") else {}),
        "job_id": node_dict.get("job_id"),
        "decision_ref": cur_origin.get("decision_ref"),
        "goal_version": cur_gv,
        "capability": capability,
        "failure_code": fcode,
        "reason": str(reason or "")[:600],
        "event_id": event_id,
        "input_signature": input_sig,
        "evidence_digest": ev_digest,
        **({"coalescing_key_5tuple": coalescing_5tuple} if coalescing_5tuple is not None else {}),
    }
    existing = tx.execute(
        "SELECT * FROM p0_fault_incidents WHERE run_id=? AND capability_id=? AND failure_code=? AND diagnostic_fingerprint=?",
        (run_id, capability, fcode, fp),
    ).fetchone()
    if existing is not None:
        existing_gv = existing["goal_version"] if "goal_version" in existing.keys() else None
        same_goal_version = (existing_gv is None or cur_gv is None or int(existing_gv) == int(cur_gv))
        previously_resolved = existing["status"] in ("RESOLVED", "RECOVERED")
        if not same_goal_version or previously_resolved:
            # New goal_version or fresh episode after resolution starts clean (0 fix_attempts).
            affected = [node_id]
            tx.execute(
                """UPDATE p0_fault_incidents
                   SET occurrence_count=1, affected_node_ids_json=?, first_node_id=?, latest_node_id=?,
                       first_event_id=?, latest_event_id=?,
                       slot_ledger_json=COALESCE(?, slot_ledger_json),
                       latest_receipt_json=?, classification=?, status=?,
                       diagnosis=?, recommended_action=?,
                       fix_attempts=0, latest_input_signature=?, latest_evidence_digest=?,
                       goal_version=?, updated_at=?
                   WHERE incident_id=?""",
                (
                    ids.canonical_json(affected), node_id, node_id, event_id, event_id,
                    ids.canonical_json(ledger) if ledger else None,
                    ids.canonical_json(receipt_obj), classification, status, diagnosis, action,
                    input_sig, ev_digest, cur_gv, now, existing["incident_id"],
                ),
            )
            return {
                "incident_id": existing["incident_id"],
                "coalesced": False,
                "occurrence_count": 1,
                "affected_node_ids": affected,
                "capability_id": capability,
                "failure_code": fcode,
                "diagnostic_fingerprint": fp,
                "classification": classification,
                "status": status,
                "diagnosis": diagnosis,
                "recommended_action": action,
                "triage_module_id": existing["triage_module_id"],
                "fix_attempts": 0,
                "evidence_digest": ev_digest,
                "diagnostic_wake_count": int(existing["diagnostic_wake_count"] or 0),
                "diagnostic_eligible": classification in DIAGNOSTIC_ELIGIBLE_CLASSIFICATIONS,
                **({"coalescing_key_5tuple": coalescing_5tuple} if coalescing_5tuple is not None else {}),
            }

        affected = json.loads(existing["affected_node_ids_json"] or "[]")
        if node_id not in affected:
            affected.append(node_id)
        try:
            prev_receipt = json.loads(existing["latest_receipt_json"] or "{}")
        except ValueError:
            prev_receipt = {}
        merged_nb = dict(prev_receipt.get("node_branches") or {}) if isinstance(prev_receipt, dict) else {}
        if isinstance(prev_receipt, dict) and prev_receipt.get("node_id") and prev_receipt.get("branch_id"):
            merged_nb.setdefault(str(prev_receipt["node_id"]), str(prev_receipt["branch_id"]))
        if node_dict.get("branch_id"):
            merged_nb[node_id] = str(node_dict["branch_id"])
        receipt_obj["node_branches"] = merged_nb
        new_count = len(affected)
        prev_sig = existing["latest_input_signature"]
        substantive_fix = _is_causal_post_fix_recurrence(
            tx, run_id, existing, cur_origin,
            prev_sig=prev_sig, input_sig=input_sig, detail_map=detail_map,
        )
        new_fix_attempts = int(existing["fix_attempts"] or 0) + (1 if substantive_fix else 0)
        eff_classification = existing["classification"]
        eff_status = existing["status"]
        eff_diagnosis = existing["diagnosis"]
        eff_action = existing["recommended_action"]
        if (
            eff_classification == "recoverable_downstream_fault"
            and classification == "recoverable_downstream_fault"
            and new_fix_attempts >= 1
        ):
            eff_classification = "post_fix_recurrence_unknown"
            eff_status = "NEEDS_DIAGNOSIS"
            eff_diagnosis = (
                f"Same-cause failure recurred on {capability} ({fcode}) after {new_fix_attempts} substantive "
                f"fix attempt(s) with root cause still unknown: {str(reason or 'job execution failed')[:180]}"
            )
            eff_action = (
                "Eligible for ONE read-only diagnostic sub-seat (zero job-dispatch authority) to inspect "
                "originals and receipts; will not re-wake if evidence remains unchanged."
            )
        elif classification == "unexplained_original_contradiction":
            eff_classification = "unexplained_original_contradiction"
            if eff_status not in ("DIAGNOSING", "DIAGNOSED"):
                eff_status = "NEEDS_DIAGNOSIS"
            eff_diagnosis = diagnosis
            eff_action = action

        tx.execute(
            """UPDATE p0_fault_incidents
               SET occurrence_count=?, affected_node_ids_json=?, latest_node_id=?,
                   latest_event_id=COALESCE(?, latest_event_id),
                   slot_ledger_json=COALESCE(?, slot_ledger_json),
                   latest_receipt_json=?, classification=?, status=?,
                   diagnosis=?, recommended_action=?,
                   fix_attempts=?, latest_input_signature=?, latest_evidence_digest=?,
                   goal_version=COALESCE(?, goal_version),
                   updated_at=?
               WHERE incident_id=?""",
            (
                new_count,
                ids.canonical_json(affected),
                node_id,
                event_id,
                ids.canonical_json(ledger) if ledger else None,
                ids.canonical_json(receipt_obj),
                eff_classification,
                eff_status,
                eff_diagnosis,
                eff_action,
                new_fix_attempts,
                input_sig,
                ev_digest,
                cur_gv,
                now,
                existing["incident_id"],
            ),
        )
        last_diag_digest = existing["last_diagnosed_evidence_digest"]
        in_flight_diag = eff_status == "DIAGNOSING"
        diag_eligible = (
            not in_flight_diag
            and eff_classification in DIAGNOSTIC_ELIGIBLE_CLASSIFICATIONS
            and last_diag_digest != ev_digest
        )
        return {
            "incident_id": existing["incident_id"],
            "coalesced": True,
            "occurrence_count": new_count,
            "affected_node_ids": affected,
            "capability_id": capability,
            "failure_code": fcode,
            "diagnostic_fingerprint": fp,
            "classification": eff_classification,
            "status": eff_status,
            "diagnosis": eff_diagnosis,
            "recommended_action": eff_action,
            "triage_module_id": existing["triage_module_id"],
            "fix_attempts": new_fix_attempts,
            "evidence_digest": ev_digest,
            "diagnostic_wake_count": int(existing["diagnostic_wake_count"] or 0),
            "diagnostic_eligible": diag_eligible,
            **({"coalescing_key_5tuple": coalescing_5tuple} if coalescing_5tuple is not None else {}),
        }

    inc_id = "inc_" + ids.sha256_of_obj([run_id, capability, fcode, fp])[:24]
    affected = [node_id]
    tx.execute(
        """INSERT INTO p0_fault_incidents(
            incident_id, run_id, capability_id, failure_code, diagnostic_fingerprint,
            classification, status, diagnosis, recommended_action, occurrence_count,
            affected_node_ids_json, first_node_id, latest_node_id, first_event_id,
            latest_event_id, slot_ledger_json, latest_receipt_json,
            fix_attempts, latest_input_signature, latest_evidence_digest,
            last_diagnosed_evidence_digest, diagnostic_wake_count, goal_version,
            created_at, updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            inc_id,
            run_id,
            capability,
            fcode,
            fp,
            classification,
            status,
            diagnosis,
            action,
            1,
            ids.canonical_json(affected),
            node_id,
            node_id,
            event_id,
            event_id,
            ids.canonical_json(ledger) if ledger else None,
            ids.canonical_json(receipt_obj),
            0,
            input_sig,
            ev_digest,
            None,
            0,
            cur_gv,
            now,
            now,
        ),
    )
    store.append_event(
        tx,
        kind=EVENT_INCIDENT_RECORDED,
        actor="gx:fault_triage",
        run_id=run_id,
        subject_kind="incident",
        subject_id=inc_id,
        payload={
            "incident_id": inc_id,
            "capability_id": capability,
            "failure_code": fcode,
            "diagnostic_fingerprint": fp,
            "classification": classification,
            "status": status,
            "first_node_id": node_id,
            "diagnosis": diagnosis,
            "slot_reconciliation": ledger,
            "evidence_digest": ev_digest,
        },
    )
    return {
        "incident_id": inc_id,
        "coalesced": False,
        "occurrence_count": 1,
        "affected_node_ids": affected,
        "capability_id": capability,
        "failure_code": fcode,
        "diagnostic_fingerprint": fp,
        "classification": classification,
        "status": status,
        "diagnosis": diagnosis,
        "recommended_action": action,
        "triage_module_id": None,
        "fix_attempts": 0,
        "evidence_digest": ev_digest,
        "diagnostic_wake_count": 0,
        "diagnostic_eligible": classification in DIAGNOSTIC_ELIGIBLE_CLASSIFICATIONS,
        **({"coalescing_key_5tuple": coalescing_5tuple} if coalescing_5tuple is not None else {}),
    }


def is_triage_branch(conn: sqlite3.Connection, run_id: str, branch_id: str | None) -> bool:
    if not branch_id or not _has_table(conn, "v62_modules"):
        return False
    row = conn.execute(
        "SELECT grant_json FROM v62_modules WHERE run_id=? AND branch_id=? LIMIT 1",
        (run_id, branch_id),
    ).fetchone()
    if row is None:
        return False
    try:
        grant = json.loads(row["grant_json"] or "{}")
    except ValueError:
        return False
    return bool(grant.get("fault_triage_incident_id"))


# ---------------------------------------------------------------------------
# Minimal read-only on-demand diagnostic sub-seat (zero job-dispatch authority)
# ---------------------------------------------------------------------------

def auto_spawn_enabled(conn: sqlite3.Connection, run_id: str) -> bool:
    """Automatic spawning of read-only fault-triage sub-modules is OFF by default (Phase 16).

    Explicit Lead help requests (request_diagnostic_help / gx_request_fault_help) and
    independent closeout audits remain enabled; opt in to automatic background spawning only
    via GX_AUTO_FAULT_TRIAGE=1 or inputs.auto_fault_triage=true.
    """
    env_flag = os.environ.get("GX_AUTO_FAULT_TRIAGE", "").strip().lower()
    if env_flag in ("1", "true", "yes"):
        return True
    if env_flag in ("0", "false", "no"):
        return False
    row = conn.execute(
        "SELECT json_extract(inputs_json, '$.inputs.auto_fault_triage') FROM runs WHERE run_id=?",
        (run_id,),
    ).fetchone()
    return bool(row and row[0])


def maybe_open_triage_module(
    conn: sqlite3.Connection,
    run_id: str,
    incident_id: str,
    *,
    max_turns: int = DEFAULT_DIAGNOSTIC_MAX_TURNS,
    explicit_request: bool = False,
) -> dict[str, Any] | None:
    """Open ONE strictly read-only diagnostic sub-seat on demand ONLY when strictly warranted.

    Trigger conditions (Section 5 — zero overhead on normal runs & routine deterministic errors):
    1) ``classification == 'unexplained_original_contradiction'`` (contradiction between original
       artifacts unresolved by built-in deterministic verification), OR
    2) ``classification == 'post_fix_recurrence_unknown'`` (same cause recurred after at least
       one substantive fix attempt and root cause remains unknown).
    Never wakes on normal runs, scientific 0-pass results, first-occurrence deterministic errors,
    platform/env hard stops, or unchanged evidence (``latest_evidence_digest == last_diagnosed_evidence_digest``).

    Read-only authority invariants:
    - ``capabilities = []`` (ZERO compute/plugin capability grants)
    - Read-only inspection tools ONLY (NO ``gx_decide_revision``, NO ``gx_python_transform``,
      NO ``gx_select_capability``, NO ``gx_open_module``)
    - Auto-reserved from available root budget: default max 3 turns, explicit ``0`` for
      ``job_submissions`` / ``gpu_jobs`` / ``gpu_minutes`` / ``cpu_seconds`` lines present in root.
    """
    if conn.in_transaction:
        raise RuntimeError("Open on-demand diagnostic sub-seat outside an active transaction")
    if not explicit_request and not auto_spawn_enabled(conn, run_id):
        return None
    if not _has_table(conn, "p0_fault_incidents"):
        return None
    from . import harness_policy, pi_method_scope, seat_routing, v62_budget, v62_catalog, v62_modules, v6_decisions

    if not harness_policy.active(conn, run_id) or not pi_method_scope.is_working_plan_policy(conn, run_id):
        return None
    run = conn.execute("SELECT status, budget_ref, inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
    goal = conn.execute("SELECT * FROM v6_goals WHERE run_id=?", (run_id,)).fetchone()
    if run is None or goal is None or run["status"] != "ACTIVE" or goal["status"] != "OPEN":
        return None

    ensure_tables(conn)
    inc = conn.execute(
        "SELECT * FROM p0_fault_incidents WHERE run_id=? AND incident_id=?", (run_id, incident_id)
    ).fetchone()
    if inc is None or inc["classification"] not in DIAGNOSTIC_ELIGIBLE_CLASSIFICATIONS:
        return None
    cur_ev_digest = inc["latest_evidence_digest"] or ids.sha256_of_obj([
        inc["capability_id"], inc["failure_code"], inc["diagnostic_fingerprint"], inc["latest_input_signature"]
    ])[:24]
    # Hard invariant: never re-wake on unchanged evidence for the same incident!
    if inc["last_diagnosed_evidence_digest"] and inc["last_diagnosed_evidence_digest"] == cur_ev_digest:
        return None
    # Per-incident dedup: never auto-spawn a second diagnostic module for the same incident_id
    # (even after an earlier triage module closed). Explicit Lead help still blocks concurrent OPEN.
    if inc["triage_module_id"]:
        if not explicit_request:
            return None
        prior_mod = conn.execute(
            "SELECT status FROM v62_modules WHERE run_id=? AND module_instance_id=?",
            (run_id, inc["triage_module_id"]),
        ).fetchone()
        if prior_mod and prior_mod["status"] == "OPEN":
            return None

    node_ids_to_inspect = list(dict.fromkeys(
        nid for nid in (inc["latest_node_id"], inc["first_node_id"]) if isinstance(nid, str) and nid
    ))
    failed_nodes = [
        row for nid in node_ids_to_inspect
        if (row := conn.execute("SELECT * FROM v6_nodes WHERE run_id=? AND node_id=?", (run_id, nid)).fetchone())
        is not None
    ]
    if not failed_nodes:
        return None
    primary_node = failed_nodes[0]
    if is_triage_branch(conn, run_id, primary_node["branch_id"]):
        return None

    cap = inc["capability_id"]

    # Gather upstream SUCCEEDED input artifacts & branch frozen governing versions read-only
    input_refs: list[str] = []
    for fnode in failed_nodes:
        spec = json.loads(fnode["spec_json"] or "{}")
        raw_inputs = spec.get("inputs") or ()
        iter_refs = raw_inputs.values() if isinstance(raw_inputs, Mapping) else raw_inputs
        for ref in iter_refs:
            if isinstance(ref, str) and ref.startswith("gxa_") and ref not in input_refs:
                input_refs.append(ref)
            elif isinstance(ref, str) and ref.startswith("node_"):
                up = conn.execute(
                    "SELECT result_ref FROM v6_nodes WHERE run_id=? AND node_id=? AND status IN ('SUCCEEDED','REUSED')",
                    (run_id, ref),
                ).fetchone()
                if up and up["result_ref"] and up["result_ref"] not in input_refs:
                    input_refs.append(up["result_ref"])
    adopted = seat_routing.adopted_branch_versions(conn, run_id, primary_node["branch_id"])
    for info in adopted.values():
        aref = info.get("artifact_ref")
        if isinstance(aref, str) and aref and aref not in input_refs:
            input_refs.append(aref)

    # Auto-reserve bounded read-only budget from available root budget:
    # default max 3 turns, explicit 0 on job/GPU/CPU compute lines (never pulls from root pool!)
    root_state = budgets.state(conn, run["budget_ref"])
    root_limits = root_state.get("limits") or {}
    promises = v62_budget._branch_promises(conn, run_id)
    room, _earmarked = v62_budget._unallocated(conn, run_id, run["budget_ref"], {"api_calls": 1, "worker_tasks": 1})
    free_api = int(room.get("api_calls", 0) - promises.get("api_calls", 0))
    free_wt = int(room.get("worker_tasks", 0) - promises.get("worker_tasks", 0))
    if free_api < 1 or free_wt < 1:
        return None
    turn_cap = max(1, min(int(max_turns or DEFAULT_DIAGNOSTIC_MAX_TURNS), free_api))
    wt_cap = max(1, min(turn_cap, free_wt))
    sub_budget: dict[str, int] = {
        "api_calls": turn_cap,
        "worker_tasks": wt_cap,
    }
    for zero_line in ("job_submissions", "gpu_jobs", "gpu_minutes", "cpu_seconds"):
        if zero_line in root_limits:
            sub_budget[zero_line] = 0

    # Build authentic materials metadata with verifiable v62b_handoff provenance pins
    live_originals = set(json.loads(goal["materials_json"] or "[]"))
    materials = []
    for ref in input_refs:
        arow = conn.execute(
            "SELECT artifact_ref, kind, media_type, rel_path, sha256, bytes FROM artifacts WHERE artifact_ref=? AND (run_id=? OR run_id IS NULL)",
            (ref, run_id),
        ).fetchone()
        if not arow:
            continue
        item: dict[str, Any] = {
            "artifact_ref": arow["artifact_ref"],
            "kind": arow["kind"],
            "role": arow["kind"] or "artifact",
            "name": arow["rel_path"] or arow["artifact_ref"],
            "media_type": arow["media_type"],
            "sha256": arow["sha256"],
            "bytes": arow["bytes"],
        }
        if ref not in live_originals:
            pub_node = conn.execute(
                """SELECT n.node_id, n.job_id, m.completion_sha256
                   FROM v6_nodes n JOIN p0_execution_manifests m USING(job_id)
                   WHERE n.run_id=? AND n.status IN ('SUCCEEDED','REUSED')
                     AND (n.result_ref=? OR EXISTS (
                         SELECT 1 FROM json_each(m.completion_json, '$.outputs') o
                         WHERE json_extract(o.value, '$.artifact_ref')=?
                     ))
                   ORDER BY n.rowid DESC LIMIT 1""",
                (run_id, ref, ref),
            ).fetchone()
            if pub_node and pub_node["completion_sha256"]:
                item["publication"] = {
                    "node_id": pub_node["node_id"],
                    "job_id": pub_node["job_id"],
                    "completion_sha256": pub_node["completion_sha256"],
                }
            else:
                pub_obs = conn.execute(
                    """SELECT event_id FROM events
                       WHERE run_id=? AND kind='v6.observation.added'
                         AND json_extract(payload_json,'$.artifact_ref')=?
                       ORDER BY event_id DESC LIMIT 1""",
                    (run_id, ref),
                ).fetchone()
                if pub_obs:
                    item["publication"] = {"observation_event": pub_obs["event_id"]}
                else:
                    pub_rep = conn.execute(
                        "SELECT report_ref FROM v62_module_reports WHERE run_id=? AND (report_ref=? OR receipt_json LIKE ?) ORDER BY rowid DESC LIMIT 1",
                        (run_id, ref, f"%{ref}%"),
                    ).fetchone()
                    if pub_rep:
                        item["publication"] = {"report_ref": pub_rep["report_ref"]}
                    else:
                        pub_src = conn.execute(
                            """SELECT event_id FROM events
                               WHERE run_id=? AND subject_id=?
                                 AND kind IN ('v62.source.extracted','v62.source.reviewed')
                                 AND json_extract(payload_json,'$.scope')='run'
                               ORDER BY event_id DESC LIMIT 1""",
                            (run_id, ref),
                        ).fetchone()
                        if pub_src:
                            item["publication"] = {"source_event": pub_src["event_id"]}
                        else:
                            continue
        materials.append(item)

    parent_task = conn.execute(
        "SELECT task_id, context_ref, goal_version FROM v6_decision_tasks WHERE run_id=? AND scope='run' ORDER BY rowid DESC LIMIT 1",
        (run_id,),
    ).fetchone()
    if parent_task is None:
        return None
    try:
        decl = v62_catalog.resolve(conn, run_id, "ad_hoc", "1")
    except Exception:
        return None

    # STRICTLY READ-ONLY TOOL GRANT: ZERO gx_decide_revision, ZERO gx_python_transform, ZERO gx_select_capability!
    allowed_decl_tools = set(decl["tools"]) | {"gx_read_source", "gx_request_guidance"}
    diagnostic_tools = [
        t for t in (
            "gx_task_context",
            "gx_read_artifact",
            "gx_query_catalog",
            "gx_read_source",
            "gx_request_guidance",
            "gx_submit_module_report",
        )
        if t in allowed_decl_tools
    ]
    wake_num = int(inc["diagnostic_wake_count"] or 0) + 1
    open_key = f"fault-diagnostic-{incident_id}-w{wake_num}"
    instance = "module_" + ids.sha256_of_obj([run_id, open_key])[:32]
    scope = "module:" + instance
    branch = "branch_" + ids.sha256_of_obj([run_id, instance])[:32]
    focus = (
        f"Read-only fault diagnosis for incident {incident_id} ({cap}, {inc['failure_code']}, "
        f"classification={inc['classification']}, {inc['occurrence_count']} affected node(s)). "
        "Inspect originals and receipts read-only (no job dispatch) and return root_cause (or 'unknown'), "
        "failing_handoff, and optional recovery_artifact."
    )
    expected_delivery = (
        "Submit a minimal diagnostic report ({operation_key, root_cause, failing_handoff, recovery_artifact?}) "
        "via gx_submit_module_report within at most 3 turns; GX auto-assembles the outer sourced report "
        "from your verified read receipts."
    )
    diagnostic_instructions = (
        "You are a minimal READ-ONLY GX diagnostic sub-seat (max "
        f"{turn_cap} turns, ZERO job-dispatch or GPU authority). "
        "1) Inspect fault_triage_context and read only the relevant original artifacts/receipts using "
        "gx_read_artifact, gx_read_source, or gx_query_catalog. "
        "2) You cannot and must not dispatch Jobs or alter Run state — recovery dispatch stays with Run Lead. "
        "3) As soon as you locate the cause (or confirm it cannot be determined from current originals), call "
        "gx_submit_module_report with ONLY: operation_key, root_cause (concise cause or 'unknown'), "
        "failing_handoff (the exact boundary/slot/stage that failed), and optional recovery_artifact "
        "(existing artifact ref Lead should reuse/inspect). GX automatically assembles the outer report "
        "and authentic source receipts from your real tool reads."
    )
    grant = {
        "input_refs": [m["artifact_ref"] for m in materials],
        "capabilities": [],
        "tools": diagnostic_tools,
        "plugin": decl["plugin"],
        "declaration_sha256": decl["declaration_sha256"],
        "researcher": "fault_diagnostic",
        "communication": "shared",
        "diagnostic_readonly": True,
        "fault_triage_incident_id": incident_id,
        "fault_triage_source_branch_id": primary_node["branch_id"],
        "diagnostic_evidence_digest": cur_ev_digest,
        "diagnostic_max_turns": turn_cap,
    }
    snapshot = {
        "module_id": "ad_hoc",
        "module_version": "1",
        "materials": materials,
        "capabilities": [],
        "method_pins": {},
        "asset_pins": {},
        "goal": goal["goal"],
        "intent": {"objective": {"value": goal["goal"], "version": goal["goal_version"]}},
        "instructions": diagnostic_instructions,
        "opened_base": v6_decisions.head(conn, run_id),
    }
    req_sha = ids.sha256_of_obj({
        "incident_id": incident_id,
        "evidence_digest": cur_ev_digest,
        "inputs": grant["input_refs"],
        "readonly": True,
    })

    try:
        with store.transaction(conn, transaction_owner="FaultTriage", operation="open_diagnostic_subseat", run_id=run_id) as tx:
            cur_inc = tx.execute(
                "SELECT classification, status, triage_module_id, last_diagnosed_evidence_digest, diagnostic_wake_count "
                "FROM p0_fault_incidents WHERE incident_id=?",
                (incident_id,),
            ).fetchone()
            if cur_inc is None or cur_inc["classification"] not in DIAGNOSTIC_ELIGIBLE_CLASSIFICATIONS:
                return None
            if cur_inc["last_diagnosed_evidence_digest"] and cur_inc["last_diagnosed_evidence_digest"] == cur_ev_digest:
                return None
            if cur_inc["triage_module_id"]:
                still_open = tx.execute(
                    "SELECT 1 FROM v62_modules WHERE run_id=? AND module_instance_id=? AND status='OPEN'",
                    (run_id, cur_inc["triage_module_id"]),
                ).fetchone()
                if still_open:
                    return None
            policy = v62_catalog.policy(tx, run_id)
            open_mods = tx.execute(
                "SELECT count(*) FROM v62_modules WHERE run_id=? AND status='OPEN'", (run_id,)
            ).fetchone()[0]
            if open_mods >= max(1, int(policy.get("max_parallel") or 1)):
                return None
            account = v62_budget.open_child(tx, run_id, instance, sub_budget, "gx:fault_diagnostic")
            tx.execute(
                """INSERT INTO v62_modules(module_instance_id,run_id,scope,branch_id,module_id,module_version,
                goal_version,round,focus,expected_delivery,status,parent_task_id,parent_context_ref,open_key,
                request_sha256,receipt_json,grant_json,budget_ref,budget_json,snapshot_json,wake_json)
                VALUES(?,?,?,?,?,?,?,?,?,?,'OPEN',?,?,?,?,?,?,?,?,?,?)""",
                (
                    instance,
                    run_id,
                    scope,
                    branch,
                    "ad_hoc",
                    "1",
                    parent_task["goal_version"],
                    1,
                    focus,
                    expected_delivery,
                    parent_task["task_id"],
                    parent_task["context_ref"],
                    open_key,
                    req_sha,
                    "{}",
                    store._j(grant),
                    account,
                    store._j(sub_budget),
                    store._j(snapshot),
                    "[]",
                ),
            )
            if adopted:
                adoptions = [
                    {
                        "branch_id": branch,
                        "artifact_role": role,
                        "artifact_ref": info["artifact_ref"],
                        "artifact_sha256": info["artifact_sha256"],
                        "adoption_mode": "inherited_for_readonly_diagnosis",
                    }
                    for role, info in adopted.items()
                    if info.get("artifact_ref") and info.get("artifact_sha256")
                ]
                if adoptions:
                    seat_routing.record_explicit_governing_adoptions(
                        tx,
                        run_id,
                        decision_ref=primary_node["decision_ref"],
                        event_id=int(inc["first_event_id"] or 0),
                        actor="gx:fault_diagnostic",
                        adoptions=adoptions,
                    )
            seat_routing.resolve_and_persist_scope_seat(
                tx,
                run_id,
                scope,
                module_id="ad_hoc",
                capabilities=[],
                capability_cards=[],
                tools=diagnostic_tools,
                requested_seat_category="science_analysis",
            )
            mod_row = tx.execute("SELECT * FROM v62_modules WHERE module_instance_id=?", (instance,)).fetchone()
            task = v62_modules._new_task(tx, mod_row)
            receipt = {
                "module_instance_id": instance,
                "scope": scope,
                "branch_id": branch,
                "incident_id": incident_id,
                "capability": cap,
                "classification": cur_inc["classification"],
                "readonly_diagnostic": True,
                "capabilities": [],
                "tools": diagnostic_tools,
                "sub_budget": sub_budget,
                "evidence_digest": cur_ev_digest,
                "wake_count": int(cur_inc["diagnostic_wake_count"] or 0) + 1,
                "task_id": task["task_id"],
                "budget_ref": account,
                "reused_upstream_refs": grant["input_refs"],
            }
            tx.execute(
                "UPDATE v62_modules SET receipt_json=? WHERE module_instance_id=?",
                (store._j(receipt), instance),
            )
            tx.execute(
                """UPDATE p0_fault_incidents
                   SET status='DIAGNOSING', triage_module_id=?,
                       last_diagnosed_evidence_digest=?,
                       diagnostic_wake_count=?, updated_at=?
                   WHERE incident_id=?""",
                (
                    instance,
                    cur_ev_digest,
                    int(cur_inc["diagnostic_wake_count"] or 0) + 1,
                    clock.now_iso(),
                    incident_id,
                ),
            )
            store.append_event(
                tx,
                kind=EVENT_TRIAGE_OPENED,
                actor="gx:fault_diagnostic",
                run_id=run_id,
                subject_kind="incident",
                subject_id=incident_id,
                payload=receipt,
            )
            from .. import metrics as _metrics
            _metrics.record(
                "fault_diagnostic_subseat_opened",
                run_id=run_id,
                telemetry_purpose="background_diagnosis",
                incident_id=incident_id,
                module_instance_id=instance,
            )
            return receipt
    except (BudgetExceeded, GxError, sqlite3.Error):
        return None


maybe_open_diagnostic_subseat = maybe_open_triage_module


def is_minimal_diagnostic_payload(payload: Any) -> bool:
    """Return True when a read-only diagnostic sub-seat submits the minimal 3-field diagnostic form."""
    return (
        isinstance(payload, Mapping)
        and "root_cause" in payload
        and "findings" not in payload
    )


def assemble_diagnostic_report(
    module: Mapping[str, Any],
    payload: Mapping[str, Any],
    evidence: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Auto-assemble a valid sourced outer module report from a minimal diagnostic payload + real tool receipts.

    Minimal caller fields:
      - ``operation_key`` (required nonempty str)
      - ``root_cause`` (required nonempty str; ``"unknown"`` is explicitly valid)
      - ``failing_handoff`` (required nonempty str)
      - ``recovery_artifact`` (optional str)
      - ``notes`` (optional str)
    Never fabricates unread source citations: only artifacts backed by authentic read receipts in ``evidence``
    are cited in ``source_refs`` and ``artifact_refs``.
    """
    allowed_keys = {"operation_key", "root_cause", "failing_handoff", "recovery_artifact", "notes", "status"}
    if not isinstance(payload, Mapping) or set(payload) - allowed_keys:
        raise SchemaInvalid(
            "Minimal diagnostic report accepts only operation_key, root_cause, failing_handoff, "
            "and optional recovery_artifact / notes / status"
        )
    op_key = payload.get("operation_key")
    root_cause = payload.get("root_cause")
    failing_handoff = payload.get("failing_handoff")
    recovery_artifact = payload.get("recovery_artifact")
    notes = payload.get("notes")
    if not isinstance(op_key, str) or not op_key.strip():
        raise SchemaInvalid("Diagnostic report requires a nonempty operation_key")
    if not isinstance(root_cause, str) or not root_cause.strip():
        raise SchemaInvalid("Diagnostic report requires a nonempty root_cause (or 'unknown')")
    if not isinstance(failing_handoff, str) or not failing_handoff.strip():
        raise SchemaInvalid("Diagnostic report requires a nonempty failing_handoff")
    if recovery_artifact is not None and (not isinstance(recovery_artifact, str) or not recovery_artifact.strip()):
        raise SchemaInvalid("Diagnostic report recovery_artifact must be a nonempty string when supplied")
    if notes is not None and not isinstance(notes, str):
        raise SchemaInvalid("Diagnostic report notes must be a string when supplied")

    root_cause_clean = root_cause.strip()
    handoff_clean = failing_handoff.strip()
    rec_clean = recovery_artifact.strip() if isinstance(recovery_artifact, str) and recovery_artifact.strip() else None
    is_unknown = root_cause_clean.lower() in {"unknown", "undetermined", "未知"}

    read_refs = sorted(evidence.keys())
    cited_refs = list(read_refs)
    if rec_clean and rec_clean in evidence and rec_clean not in cited_refs:
        cited_refs.append(rec_clean)

    finding_text = (
        f"Read-only diagnosis at handoff '{handoff_clean}': root_cause={root_cause_clean}."
    )
    if rec_clean:
        finding_text += f" Suggested recovery_artifact={rec_clean}."
    if notes and notes.strip():
        finding_text += f" Notes: {notes.strip()[:300]}"

    findings: list[dict[str, Any]] = []
    gaps: list[str] = []
    if cited_refs:
        findings.append({
            "text": finding_text,
            "source_refs": cited_refs,
            "kind": "observation",
        })
        if is_unknown:
            gaps.append(
                f"Root cause at handoff '{handoff_clean}' remains unknown after inspecting the cited original artifacts."
            )
    else:
        gaps.append(
            f"Diagnostic sub-seat reported root_cause={root_cause_clean!r} at '{handoff_clean}' without reading any original artifact."
        )

    next_steps = [
        (
            f"Run Lead: inspect failing handoff '{handoff_clean}' and reuse recovery_artifact {rec_clean} via normal Lead dispatch."
            if rec_clean
            else f"Run Lead: address failing handoff '{handoff_clean}' via normal Lead dispatch (diagnostic sub-seat is read-only)."
        )
    ]
    explicit_status = payload.get("status")
    if explicit_status in ("COMPLETE", "PARTIAL"):
        out_status = explicit_status
        if out_status == "PARTIAL" and not gaps:
            gaps.append(f"Follow-up Lead action required at handoff '{handoff_clean}'.")
    else:
        out_status = "COMPLETE" if (findings or gaps) else "PARTIAL"

    outer_payload = {
        "operation_key": op_key.strip(),
        "status": out_status,
        "findings": findings,
        "artifact_refs": cited_refs,
        "gaps": gaps,
        "next_steps": next_steps,
    }
    diagnostic_summary = {
        "readonly_diagnostic": True,
        "root_cause": root_cause_clean,
        "root_cause_unknown": is_unknown,
        "failing_handoff": handoff_clean,
        "recovery_artifact": rec_clean,
        "verified_read_refs": read_refs,
        "auto_assembled_from_receipts": True,
    }
    return outer_payload, diagnostic_summary


def mark_diagnostic_reported(
    tx: sqlite3.Connection,
    run_id: str,
    module: Mapping[str, Any],
    report_ref: str,
) -> None:
    """Update incident status to DIAGNOSED once a read-only diagnostic sub-seat submits its report."""
    if not _has_table(tx, "p0_fault_incidents"):
        return
    try:
        grant = json.loads(module["grant_json"] or "{}")
    except ValueError:
        return
    inc_id = grant.get("fault_triage_incident_id")
    tracker_id = grant.get("fault_triage_tracker_id")
    if not grant.get("diagnostic_readonly"):
        return
    if inc_id and _has_table(tx, "p0_fault_incidents"):
        tx.execute(
            "UPDATE p0_fault_incidents SET status='DIAGNOSED', updated_at=? WHERE run_id=? AND incident_id=? AND status='DIAGNOSING'",
            (clock.now_iso(), run_id, inc_id),
        )
    if tracker_id and _has_table(tx, "p0_decision_fault_tracker"):
        tx.execute(
            "UPDATE p0_decision_fault_tracker SET status='DIAGNOSED', updated_at=? WHERE run_id=? AND tracker_id=? AND status='DIAGNOSING'",
            (clock.now_iso(), run_id, tracker_id),
        )


def notify_triage_downstream_progress(
    conn: sqlite3.Connection,
    run_id: str,
    node: Mapping[str, Any],
    *,
    job_id: str | None,
    observed_status: str,
) -> dict[str, Any] | None:
    """When a legacy triage re-dispatched downstream node hits physical RUNNING or SUCCEEDED,
    mark the incident RECOVERED (no-op for read-only diagnostic sub-seats which dispatch 0 jobs)."""
    if observed_status not in ("RUNNING", "SUCCEEDED", "REUSED"):
        return None
    if not _has_table(conn, "p0_fault_incidents") or not _has_table(conn, "v62_modules"):
        return None
    node_dict = dict(node)
    mod = conn.execute(
        "SELECT module_instance_id, grant_json FROM v62_modules WHERE run_id=? AND branch_id=? LIMIT 1",
        (run_id, node_dict["branch_id"]),
    ).fetchone()
    if mod is None:
        return None
    try:
        grant = json.loads(mod["grant_json"] or "{}")
    except ValueError:
        return None
    inc_id = grant.get("fault_triage_incident_id")
    if not inc_id or grant.get("diagnostic_readonly"):
        return None

    def _mark(tx: sqlite3.Connection) -> dict[str, Any] | None:
        row = tx.execute(
            "SELECT * FROM p0_fault_incidents WHERE incident_id=? AND run_id=?", (inc_id, run_id)
        ).fetchone()
        if row is None:
            return None
        if row["status"] == "RECOVERED" and row["recovered_status"] == "SUCCEEDED":
            return None
        now = clock.now_iso()
        tx.execute(
            """UPDATE p0_fault_incidents
               SET status='RECOVERED', recovered_node_id=?, recovered_job_id=COALESCE(?, recovered_job_id),
                   recovered_status=?, updated_at=?
               WHERE incident_id=?""",
            (node["node_id"], job_id, observed_status, now, inc_id),
        )
        payload = {
            "incident_id": inc_id,
            "triage_module_id": mod["module_instance_id"],
            "recovered_node_id": node["node_id"],
            "recovered_job_id": job_id,
            "recovered_status": observed_status,
            "ready_to_submit_report": True,
        }
        store.append_event(
            tx,
            kind=EVENT_TRIAGE_RECOVERED,
            actor="gx:fault_triage",
            run_id=run_id,
            subject_kind="incident",
            subject_id=inc_id,
            payload=payload,
        )
        return payload

    if conn.in_transaction:
        return _mark(conn)
    with store.transaction(conn, transaction_owner="FaultTriage", operation="mark_recovered", run_id=run_id) as tx:
        return _mark(tx)


# ---------------------------------------------------------------------------
# Brief projections (zero extra keys when no incidents exist)
# ---------------------------------------------------------------------------

def brief_incidents(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    include_resolved: bool = False,
    node_ids: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Active coalesced technical incident & refusal summaries for Run Lead (or a node-scoped module).

    When `node_ids` is supplied, strictly returns ONLY incidents whose `affected_node_ids`
    intersect that caller's own nodes, with `affected_node_ids` filtered to that intersection
    (never leaking cross-seat nodes or global decision-block trackers).
    """
    scoped_nodes: set[str] | None = (
        {str(nid) for nid in node_ids if nid}
        if node_ids is not None
        else None
    )
    if scoped_nodes is not None and not scoped_nodes:
        return []
    out: list[dict[str, Any]] = []
    if _has_table(conn, "p0_fault_incidents"):
        if scoped_nodes is None:
            query = (
                "SELECT * FROM p0_fault_incidents WHERE run_id=? ORDER BY rowid DESC LIMIT 12"
                if include_resolved
                else "SELECT * FROM p0_fault_incidents WHERE run_id=? AND status NOT IN ('RESOLVED', 'RECOVERED') ORDER BY rowid DESC LIMIT 12"
            )
        else:
            query = (
                "SELECT * FROM p0_fault_incidents WHERE run_id=? ORDER BY rowid DESC"
                if include_resolved
                else "SELECT * FROM p0_fault_incidents WHERE run_id=? AND status NOT IN ('RESOLVED', 'RECOVERED') ORDER BY rowid DESC"
            )
        rows = conn.execute(query, (run_id,)).fetchall()
        for r in rows:
            r_dict = dict(r)
            affected = json.loads(r_dict["affected_node_ids_json"] or "[]")
            if scoped_nodes is not None:
                affected = [nid for nid in affected if nid in scoped_nodes]
                if not affected:
                    continue
            ledger = json.loads(r_dict["slot_ledger_json"]) if r_dict["slot_ledger_json"] else None
            entry: dict[str, Any] = {
                "incident_id": r_dict["incident_id"],
                "capability_id": r_dict["capability_id"],
                "failure_code": r_dict["failure_code"],
                "classification": r_dict["classification"],
                "status": r_dict["status"],
                "occurrence_count": len(affected) if scoped_nodes is not None else r_dict["occurrence_count"],
                "affected_node_ids": affected[:8],
            }
            if scoped_nodes is None:
                entry["diagnosis"] = r_dict["diagnosis"]
                entry["recommended_action"] = r_dict["recommended_action"]
                entry["fix_attempts"] = int(r_dict.get("fix_attempts") or 0)
                entry["diagnostic_wake_count"] = int(r_dict.get("diagnostic_wake_count") or 0)
                if ledger:
                    entry["slot_reconciliation"] = ledger
                if r_dict["triage_module_id"]:
                    entry["triage_module_id"] = r_dict["triage_module_id"]
                if r_dict["recovered_node_id"]:
                    entry["recovered_node_id"] = r_dict["recovered_node_id"]
                    entry["recovered_job_id"] = r_dict["recovered_job_id"]
                    entry["recovered_status"] = r_dict["recovered_status"]
            out.append(entry)
            if scoped_nodes is not None and len(out) >= 12:
                break
    if scoped_nodes is None and _has_table(conn, "p0_decision_fault_tracker"):
        q2 = (
            "SELECT * FROM p0_decision_fault_tracker WHERE run_id=? ORDER BY rowid DESC LIMIT 8"
            if include_resolved
            else "SELECT * FROM p0_decision_fault_tracker WHERE run_id=? AND status != 'RESOLVED' ORDER BY rowid DESC LIMIT 8"
        )
        for tr in conn.execute(q2, (run_id,)).fetchall():
            d = dict(tr)
            out.append({
                "tracker_id": d["tracker_id"],
                "kind": "coalesced_decision_block",
                "goal_version": d["goal_version"],
                "scope": d["scope"],
                "action_key": d["action_key"],
                "cause_key": d["cause_key"],
                "status": d["status"],
                "occurrence_count": d["occurrence_count"],
                "post_fix_recurrences": d["post_fix_recurrences"],
                "latest_message": d["latest_message"],
                **({"diagnostic_module_id": d["diagnostic_module_id"]} if d["diagnostic_module_id"] else {}),
            })
    return out


def brief_incident_history(conn: sqlite3.Connection, run_id: str) -> list[dict[str, Any]]:
    """Return archived/resolved ordinary technical alerts moved into history after success."""
    hist: list[dict[str, Any]] = []
    if _has_table(conn, "p0_fault_incidents"):
        for r in conn.execute(
            "SELECT * FROM p0_fault_incidents WHERE run_id=? AND status IN ('RESOLVED', 'RECOVERED') ORDER BY rowid DESC LIMIT 20",
            (run_id,),
        ).fetchall():
            d = dict(r)
            hist.append({
                "incident_id": d["incident_id"],
                "capability_id": d["capability_id"],
                "failure_code": d["failure_code"],
                "status": d["status"],
                "occurrence_count": d["occurrence_count"],
                "recovered_node_id": d["recovered_node_id"],
            })
    if _has_table(conn, "p0_decision_fault_tracker"):
        for r in conn.execute(
            "SELECT * FROM p0_decision_fault_tracker WHERE run_id=? AND status='RESOLVED' ORDER BY rowid DESC LIMIT 20",
            (run_id,),
        ).fetchall():
            d = dict(r)
            hist.append({
                "tracker_id": d["tracker_id"],
                "action_key": d["action_key"],
                "cause_key": d["cause_key"],
                "status": d["status"],
                "occurrence_count": d["occurrence_count"],
                "resolved_event_id": d["resolved_event_id"],
            })
    return hist


def record_decision_refusal(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    goal_version: int,
    scope: str,
    action_key: str,
    cause_key: str,
    attempt_sha: str,
    call_id: str,
    turn_id: str | None = None,
    task_id: str | None = None,
    message: str = "",
    event_id: int | None = None,
    auto_wake_before_exhaustion: bool = False,
    max_attempts: int = 2,
    input_refs: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Coalesce repeated decision/prerequisite refusals across turns per (goal_version, action, cause).

    Counts post_fix_recurrences ONLY when the actor received prior failure feedback and submitted
    a modified retry (different call_id and attempt_sha) that still failed for the same cause.
    When warranted before attempts exhaust, wakes ONE existing read-only diagnostic sub-seat.
    """
    now = clock.now_iso()
    def _upsert(tx: sqlite3.Connection) -> dict[str, Any]:
        ensure_tables(tx)
        existing = tx.execute(
            "SELECT * FROM p0_decision_fault_tracker WHERE run_id=? AND goal_version=? AND scope=? AND action_key=? AND cause_key=?",
            (run_id, int(goal_version), scope, action_key, cause_key),
        ).fetchone()
        if existing is not None and existing["status"] != "RESOLVED":
            same_call = (existing["last_call_id"] == call_id)
            if same_call:
                return dict(existing)
            is_post_fix = bool(existing["last_attempt_sha"] and existing["last_attempt_sha"] != attempt_sha)
            new_occ = int(existing["occurrence_count"] or 0) + 1
            new_rec = int(existing["post_fix_recurrences"] or 0) + (1 if is_post_fix else 0)
            tx.execute(
                """UPDATE p0_decision_fault_tracker
                   SET occurrence_count=?, post_fix_recurrences=?, last_attempt_sha=?,
                       last_call_id=?, last_turn_id=?, last_task_id=?, latest_message=?,
                       latest_event_id=COALESCE(?, latest_event_id), updated_at=?
                   WHERE tracker_id=?""",
                (new_occ, new_rec, attempt_sha, call_id, turn_id, task_id,
                 str(message or "")[:400], event_id, now, existing["tracker_id"]),
            )
            return {
                **dict(existing),
                "occurrence_count": new_occ,
                "post_fix_recurrences": new_rec,
                "last_attempt_sha": attempt_sha,
                "last_call_id": call_id,
            }
        tid = "dft_" + ids.sha256_of_obj([run_id, int(goal_version), scope, action_key, cause_key])[:24]
        if existing is not None:
            tx.execute(
                """UPDATE p0_decision_fault_tracker
                   SET status='ACTIVE', occurrence_count=1, post_fix_recurrences=0,
                       last_attempt_sha=?, last_call_id=?, last_turn_id=?, last_task_id=?,
                       latest_message=?, first_event_id=?, latest_event_id=?,
                       diagnostic_module_id=NULL, resolved_event_id=NULL, updated_at=?
                   WHERE tracker_id=?""",
                (attempt_sha, call_id, turn_id, task_id, str(message or "")[:400],
                 event_id, event_id, now, existing["tracker_id"]),
            )
            tid = existing["tracker_id"]
        else:
            tx.execute(
                """INSERT INTO p0_decision_fault_tracker(
                    tracker_id, run_id, goal_version, scope, action_key, cause_key, status,
                    occurrence_count, post_fix_recurrences, last_attempt_sha, last_call_id,
                    last_turn_id, last_task_id, latest_message, first_event_id, latest_event_id,
                    diagnostic_module_id, diagnostic_wake_count, resolved_event_id, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,'ACTIVE',1,0,?,?,?,?,?,?,?,NULL,0,NULL,?,?)""",
                (tid, run_id, int(goal_version), scope, action_key, cause_key,
                 attempt_sha, call_id, turn_id, task_id, str(message or "")[:400],
                 event_id, event_id, now, now),
            )
        return {
            "tracker_id": tid, "run_id": run_id, "goal_version": int(goal_version),
            "scope": scope, "action_key": action_key, "cause_key": cause_key,
            "status": "ACTIVE", "occurrence_count": 1, "post_fix_recurrences": 0,
            "diagnostic_wake_count": 0, "diagnostic_module_id": None,
        }

    if conn.in_transaction:
        rec = _upsert(conn)
    else:
        with store.transaction(conn, transaction_owner="FaultTriage", operation="record_decision_refusal", run_id=run_id) as tx:
            rec = _upsert(tx)

    # Auto-wake existing read-only diagnostic sub-seat ONCE right before attempts exhaust!
    if (
        auto_wake_before_exhaustion
        and auto_spawn_enabled(conn, run_id)
        and not conn.in_transaction
        and int(rec.get("post_fix_recurrences") or 0) >= max(1, max_attempts - 1)
        and int(rec.get("diagnostic_wake_count") or 0) == 0
        and not rec.get("diagnostic_module_id")
    ):
        opened = open_diagnostic_for_help_request(
            conn,
            run_id,
            reason=f"Repeated same-cause block on {action_key} ({cause_key}): {message[:200]}",
            help_key=f"decision-block-{rec['tracker_id']}",
            tracker_id=rec["tracker_id"],
            input_refs=input_refs,
            actor="gx:fault_diagnostic",
        )
        if opened:
            rec["diagnostic_module_id"] = opened["module_instance_id"]
            rec["diagnostic_wake_count"] = 1
    return rec


def open_diagnostic_for_help_request(conn, run_id, **request):
    return open_readonly_worker(conn, run_id, **request)


def open_readonly_worker(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    reason: str,
    incident_id: str | None = None,
    node_id: str | None = None,
    capability: str | None = None,
    input_refs: tuple[str, ...] | list[str] = (),
    help_key: str | None = None,
    tracker_id: str | None = None,
    actor: str = "lead",
    max_turns: int = DEFAULT_DIAGNOSTIC_MAX_TURNS,
    audit_ticket: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """Admit an existing diagnostic request or draft-audit ticket through the read-only module executor."""
    if conn.in_transaction:
        raise RuntimeError("Open read-only diagnostic seat outside an active transaction")
    from . import harness_policy, seat_routing, v62_budget, v62_catalog, v62_modules, v6_decisions

    if not harness_policy.active(conn, run_id):
        return None
    run = conn.execute("SELECT status, budget_ref, inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
    goal = conn.execute("SELECT * FROM v6_goals WHERE run_id=?", (run_id,)).fetchone()
    if run is None or goal is None or run["status"] != "ACTIVE" or goal["status"] != "OPEN":
        return None

    # If tied to an existing eligible incident, prefer delegating to maybe_open_triage_module
    if not audit_ticket:
        ensure_tables(conn)
    if incident_id:
        inc = conn.execute("SELECT * FROM p0_fault_incidents WHERE run_id=? AND incident_id=?", (run_id, incident_id)).fetchone()
        if inc is not None:
            if inc["classification"] in DIAGNOSTIC_ELIGIBLE_CLASSIFICATIONS:
                res = maybe_open_triage_module(conn, run_id, incident_id, max_turns=max_turns, explicit_request=True)
                if res is not None:
                    return res
            if inc["triage_module_id"]:
                still_open = conn.execute(
                    "SELECT module_instance_id, scope, branch_id, receipt_json FROM v62_modules WHERE run_id=? AND module_instance_id=? AND status='OPEN'",
                    (run_id, inc["triage_module_id"]),
                ).fetchone()
                if still_open:
                    return json.loads(still_open["receipt_json"] or "{}") or {"module_instance_id": still_open["module_instance_id"], "scope": still_open["scope"]}

    parent_task = conn.execute(
        "SELECT task_id, context_ref, goal_version FROM v6_decision_tasks WHERE run_id=? AND scope='run' ORDER BY rowid DESC LIMIT 1",
        (run_id,),
    ).fetchone()
    if parent_task is None:
        return None
    try:
        decl = v62_catalog.resolve(conn, run_id, "ad_hoc", "1")
    except Exception:
        return None

    # Idempotency check on help_key
    eff_key = help_key or f"lead-help-{ids.sha256_of_obj([run_id, goal['goal_version'], incident_id, node_id, capability, reason.strip()])[:16]}"
    open_key = audit_ticket["audit_id"] if audit_ticket else f"fault-diagnostic-{eff_key}"
    existing_mod = conn.execute(
        "SELECT module_instance_id, scope, status, receipt_json FROM v62_modules WHERE run_id=? AND open_key=?",
        (run_id, open_key),
    ).fetchone()
    if existing_mod is not None:
        if existing_mod["receipt_json"] and existing_mod["receipt_json"] != "{}":
            return json.loads(existing_mod["receipt_json"])
        return {"module_instance_id": existing_mod["module_instance_id"], "scope": existing_mod["scope"], "status": existing_mod["status"]}

    # Collect valid readable artifact refs
    refs: list[str] = [r for r in (input_refs or ()) if isinstance(r, str) and r]
    if node_id:
        nrow = conn.execute("SELECT spec_json, result_ref FROM v6_nodes WHERE run_id=? AND node_id=?", (run_id, node_id)).fetchone()
        if nrow:
            spec = json.loads(nrow["spec_json"] or "{}")
            raw_in = spec.get("inputs") or ()
            for r in (raw_in.values() if isinstance(raw_in, Mapping) else raw_in):
                if isinstance(r, str) and r.startswith("gxa_") and r not in refs:
                    refs.append(r)
    live_originals = set(json.loads(goal["materials_json"] or "[]"))
    if not refs:
        refs = sorted(live_originals)[:6]
    materials = []
    for ref in refs:
        arow = conn.execute(
            "SELECT artifact_ref, kind, media_type, rel_path, sha256, bytes FROM artifacts WHERE artifact_ref=? AND (run_id=? OR run_id IS NULL)",
            (ref, run_id),
        ).fetchone()
        if not arow:
            continue
        item: dict[str, Any] = {
            "artifact_ref": arow["artifact_ref"],
            "kind": arow["kind"],
            "role": arow["kind"] or "artifact",
            "name": arow["rel_path"] or arow["artifact_ref"],
            "media_type": arow["media_type"],
            "sha256": arow["sha256"],
            "bytes": arow["bytes"],
        }
        if ref not in live_originals:
            pub_obs = conn.execute(
                "SELECT event_id FROM events WHERE run_id=? AND kind='v6.observation.added' AND json_extract(payload_json,'$.artifact_ref')=? ORDER BY event_id DESC LIMIT 1",
                (run_id, ref),
            ).fetchone()
            if pub_obs:
                item["publication"] = {"observation_event": pub_obs["event_id"]}
            else:
                pub_node = conn.execute(
                    "SELECT n.node_id, n.job_id, m.completion_sha256 FROM v6_nodes n JOIN p0_execution_manifests m USING(job_id) WHERE n.run_id=? AND n.result_ref=? AND n.status IN ('SUCCEEDED','REUSED') ORDER BY n.rowid DESC LIMIT 1",
                    (run_id, ref),
                ).fetchone()
                if pub_node and pub_node["completion_sha256"]:
                    item["publication"] = {"node_id": pub_node["node_id"], "job_id": pub_node["job_id"], "completion_sha256": pub_node["completion_sha256"]}
                else:
                    continue
        materials.append(item)

    root_state = budgets.state(conn, run["budget_ref"])
    root_limits = root_state.get("limits") or {}
    promises = v62_budget._branch_promises(conn, run_id)
    room, _ = v62_budget._unallocated(conn, run_id, run["budget_ref"], {"api_calls": 1, "worker_tasks": 1})
    free_api = int(room.get("api_calls", 0) - promises.get("api_calls", 0))
    free_wt = int(room.get("worker_tasks", 0) - promises.get("worker_tasks", 0))
    if free_api < 1 or free_wt < 1:
        return None
    turn_cap = max(1, min(int(max_turns or DEFAULT_DIAGNOSTIC_MAX_TURNS), free_api))
    wt_cap = max(1, min(turn_cap, free_wt))
    sub_budget: dict[str, int] = {"api_calls": turn_cap, "worker_tasks": wt_cap}
    for zero_line in ("job_submissions", "gpu_jobs", "gpu_minutes", "cpu_seconds"):
        if zero_line in root_limits:
            sub_budget[zero_line] = 0

    allowed_decl_tools = set(decl["tools"]) | {"gx_read_source", "gx_request_guidance"}
    diagnostic_tools = [
        t for t in ("gx_task_context", "gx_read_artifact", "gx_query_catalog", "gx_read_source", "gx_request_guidance", "gx_submit_module_report")
        if t in allowed_decl_tools
    ]
    instance = "module_" + ids.sha256_of_obj([run_id, open_key])[:32]
    scope = "module:" + instance
    branch = "branch_" + ids.sha256_of_obj([run_id, instance])[:32]
    focus = f"Read-only diagnostic help requested ({capability or node_id or incident_id or 'run'}): {str(reason)[:280]}"
    expected_delivery = "Return a minimal read-only diagnostic report ({operation_key, root_cause, failing_handoff, recovery_artifact?}) via gx_submit_module_report."
    instructions = "Read-only diagnostic seat (zero job-dispatch authority). Inspect originals/receipts and submit minimal diagnostic report."
    seat_category = "science_analysis"
    assignment = {
        "researcher": "fault_diagnostic", "diagnostic_readonly": True,
        **({"fault_triage_incident_id": incident_id} if incident_id else {}),
        **({"fault_triage_tracker_id": tracker_id} if tracker_id else {}),
        "diagnostic_help_key": eff_key, "diagnostic_max_turns": turn_cap,
    }
    if audit_ticket:
        focus = "Review the recommendation against its cited evidence."
        expected_delivery = "Return the evidence-supported finding to the Lead using gx_submit_module_report."
        instructions = f"Read-only draft review. Check the proposed conclusion against the originals.\n\nDraft under review:\n{reason}"
        seat_category = "evidence_audit"
        assignment = {"researcher": "Verifier", "closeout_audit": dict(audit_ticket)}
    grant = {
        **assignment,
        "input_refs": [m["artifact_ref"] for m in materials],
        "capabilities": [], "tools": diagnostic_tools,
        "plugin": decl["plugin"], "declaration_sha256": decl["declaration_sha256"],
        "communication": "shared",
    }
    snapshot = {
        "module_id": "ad_hoc",
        "module_version": "1",
        "materials": materials,
        "capabilities": [],
        "method_pins": {},
        "asset_pins": {},
        "goal": goal["goal"],
        "intent": {"objective": {"value": goal["goal"], "version": goal["goal_version"]}},
        "instructions": instructions,
        "opened_base": v6_decisions.head(conn, run_id),
    }
    req_sha = ids.sha256_of_obj({"help_key": eff_key, "reason": reason, "inputs": grant["input_refs"], "readonly": True})
    try:
        with store.transaction(conn, transaction_owner="ResearchModule", operation="open_readonly_worker", run_id=run_id) as tx:
            policy = v62_catalog.policy(tx, run_id)
            open_mods = tx.execute("SELECT count(*) FROM v62_modules WHERE run_id=? AND status='OPEN'", (run_id,)).fetchone()[0]
            if open_mods >= max(1, int(policy.get("max_parallel") or 1)):
                return None
            account = v62_budget.open_child(tx, run_id, instance, sub_budget, actor)
            tx.execute(
                """INSERT INTO v62_modules(module_instance_id,run_id,scope,branch_id,module_id,module_version,
                goal_version,round,focus,expected_delivery,status,parent_task_id,parent_context_ref,open_key,
                request_sha256,receipt_json,grant_json,budget_ref,budget_json,snapshot_json,wake_json)
                VALUES(?,?,?,?,?,?,?,?,?,?,'OPEN',?,?,?,?,?,?,?,?,?,?)""",
                (
                    instance, run_id, scope, branch, "ad_hoc", "1", parent_task["goal_version"], 1,
                    focus, expected_delivery, parent_task["task_id"], parent_task["context_ref"],
                    open_key, req_sha, "{}", store._j(grant), account, store._j(sub_budget),
                    store._j(snapshot), "[]",
                ),
            )
            seat_routing.resolve_and_persist_scope_seat(
                tx, run_id, scope, module_id="ad_hoc", capabilities=[], capability_cards=[],
                tools=diagnostic_tools, requested_seat_category=seat_category,
            )
            mod_row = tx.execute("SELECT * FROM v62_modules WHERE module_instance_id=?", (instance,)).fetchone()
            task = v62_modules._new_task(tx, mod_row)
            receipt = {
                "module_instance_id": instance,
                "scope": scope,
                "branch_id": branch,
                **({"audit_id": open_key} if audit_ticket else {
                    "help_key": eff_key, "incident_id": incident_id, "tracker_id": tracker_id,
                    "readonly_diagnostic": True,
                }),
                "capabilities": [],
                "tools": diagnostic_tools,
                "sub_budget": sub_budget,
                "task_id": task["task_id"],
                "budget_ref": account,
            }
            tx.execute("UPDATE v62_modules SET receipt_json=? WHERE module_instance_id=?", (store._j(receipt), instance))
            if tracker_id:
                tx.execute(
                    "UPDATE p0_decision_fault_tracker SET status='DIAGNOSING', diagnostic_module_id=?, "
                    "diagnostic_wake_count=diagnostic_wake_count+1, updated_at=? WHERE tracker_id=?",
                    (instance, clock.now_iso(), tracker_id),
                )
            if incident_id:
                tx.execute(
                    "UPDATE p0_fault_incidents SET status='DIAGNOSING', triage_module_id=?, "
                    "diagnostic_wake_count=diagnostic_wake_count+1, updated_at=? WHERE incident_id=?",
                    (instance, clock.now_iso(), incident_id),
                )
            if audit_ticket:
                tx.execute("UPDATE p0_async_closeout_audits SET audit_module_id=? WHERE run_id=? AND audit_id=?",
                           (instance, run_id, open_key))
            store.append_event(
                tx, kind="v62.module.opened" if audit_ticket else EVENT_TRIAGE_OPENED, actor=actor, run_id=run_id,
                subject_kind="module" if audit_ticket else "diagnostic_help", subject_id=instance if audit_ticket else eff_key, payload=receipt,
            )
            return receipt
    except (BudgetExceeded, GxError, sqlite3.Error):
        return None


def _incident_node_branches(conn: sqlite3.Connection, run_id: str, inc_row: Mapping[str, Any]) -> dict[str, str]:
    """Map each affected node_id of an incident to its branch_id."""
    node_ids: list[str] = []
    raw_affected = inc_row["affected_node_ids_json"] if "affected_node_ids_json" in inc_row.keys() else None
    if raw_affected:
        try:
            for nid in json.loads(raw_affected) or ():
                if isinstance(nid, str) and nid and nid not in node_ids:
                    node_ids.append(nid)
        except ValueError:
            pass
    for field in ("first_node_id", "latest_node_id"):
        nid = inc_row[field] if field in inc_row.keys() else None
        if isinstance(nid, str) and nid and nid not in node_ids:
            node_ids.append(nid)
    mapping: dict[str, str] = {}
    if node_ids and _has_table(conn, "v6_nodes"):
        rows = conn.execute(
            "SELECT node_id, branch_id FROM v6_nodes WHERE run_id=? AND node_id IN (SELECT value FROM json_each(?))",
            (run_id, ids.canonical_json(node_ids)),
        ).fetchall()
        for r in rows:
            if r["branch_id"]:
                mapping[str(r["node_id"])] = str(r["branch_id"])
    raw_receipt = inc_row["latest_receipt_json"] if "latest_receipt_json" in inc_row.keys() else None
    if raw_receipt:
        try:
            rec = json.loads(raw_receipt)
            if isinstance(rec, dict):
                nb_map = rec.get("node_branches")
                if isinstance(nb_map, dict):
                    for k, v in nb_map.items():
                        if isinstance(k, str) and isinstance(v, str) and k in node_ids and v:
                            mapping.setdefault(k, v)
                if isinstance(rec.get("branch_id"), str) and rec["branch_id"]:
                    rnid = str(rec.get("node_id") or (node_ids[-1] if node_ids else "__receipt__"))
                    if not node_ids or rnid in node_ids:
                        mapping.setdefault(rnid, rec["branch_id"])
        except ValueError:
            pass
    return mapping


def _retry_lineage_targets(conn: sqlite3.Connection, run_id: str, node_id: str | None) -> set[str]:
    """Return node_ids explicitly linked as retry targets of `node_id` via p0_node_retry_links."""
    if not node_id or not _has_table(conn, "p0_node_retry_links"):
        return set()
    targets: set[str] = set()
    frontier = {node_id}
    while frontier:
        rows = conn.execute(
            "SELECT retry_of_node_id FROM p0_node_retry_links WHERE run_id=? AND node_id IN (SELECT value FROM json_each(?))",
            (run_id, ids.canonical_json(sorted(frontier))),
        ).fetchall()
        nxt = {
            str(r["retry_of_node_id"])
            for r in rows
            if r["retry_of_node_id"] and str(r["retry_of_node_id"]) not in targets
        }
        targets.update(nxt)
        frontier = nxt
    return targets


def resolve_incidents_on_success(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    capability: str | None = None,
    action_keys: tuple[str, ...] | list[str] = (),
    node_id: str | None = None,
    job_id: str | None = None,
    event_id: int | None = None,
    branch_id: str | None = None,
    scope: str | None = None,
    incident_id: str | None = None,
) -> dict[str, Any]:
    """When the original operation succeeds on the SAME causal branch/retry chain, auto-close its
    orphaned diagnostic seat and archive its technical alert into history.

    Strictly forbids cross-branch dismissal: an unrelated branch C succeeding with the same
    capability NEVER clears pending faults belonging to branch A or branch B.
    """
    from . import v62_modules
    now = clock.now_iso()
    closed_modules: list[str] = []
    resolved_incidents: list[str] = []
    resolved_trackers: list[str] = []

    def _run(tx: sqlite3.Connection) -> None:
        eff_branch = branch_id
        if eff_branch is None and node_id and _has_table(tx, "v6_nodes"):
            nrow = tx.execute(
                "SELECT branch_id FROM v6_nodes WHERE run_id=? AND node_id=?",
                (run_id, node_id),
            ).fetchone()
            if nrow is not None and nrow["branch_id"]:
                eff_branch = str(nrow["branch_id"])
        eff_scope = scope
        if eff_scope is None and eff_branch and _has_table(tx, "v62_modules"):
            mrow = tx.execute(
                "SELECT scope FROM v62_modules WHERE run_id=? AND branch_id=? LIMIT 1",
                (run_id, eff_branch),
            ).fetchone()
            eff_scope = str(mrow["scope"]) if mrow is not None else f"branch:{eff_branch}"
        retry_targets = _retry_lineage_targets(tx, run_id, node_id)

        if (capability or incident_id) and _has_table(tx, "p0_fault_incidents"):
            if incident_id:
                rows = tx.execute(
                    "SELECT incident_id, triage_module_id, first_node_id, latest_node_id, affected_node_ids_json, latest_receipt_json "
                    "FROM p0_fault_incidents WHERE run_id=? AND incident_id=? AND status NOT IN ('RESOLVED', 'RECOVERED')",
                    (run_id, incident_id),
                ).fetchall()
            else:
                rows = tx.execute(
                    "SELECT incident_id, triage_module_id, first_node_id, latest_node_id, affected_node_ids_json, latest_receipt_json "
                    "FROM p0_fault_incidents WHERE run_id=? AND capability_id=? AND status NOT IN ('RESOLVED', 'RECOVERED')",
                    (run_id, capability),
                ).fetchall()
            for r in rows:
                if incident_id is None and (eff_branch is not None or retry_targets):
                    node_branches = _incident_node_branches(tx, run_id, r)
                    inc_branches = set(node_branches.values())
                    matched_by_branch = eff_branch is not None and eff_branch in inc_branches
                    matched_by_retry = bool(retry_targets and (retry_targets & set(node_branches.keys())))
                    if node_branches and not (matched_by_branch or matched_by_retry):
                        # Strictly block cross-branch fault dismissal!
                        continue
                    # If this incident coalesced failures from multiple distinct branches, only clear
                    # the nodes belonging to the recovering branch/retry chain; keep other branches active!
                    if len(inc_branches) > 1:
                        remaining_nodes = [
                            nid for nid, bid in node_branches.items()
                            if bid != eff_branch and nid not in retry_targets
                        ]
                        if remaining_nodes:
                            tx.execute(
                                "UPDATE p0_fault_incidents SET affected_node_ids_json=?, "
                                "first_node_id=?, latest_node_id=?, updated_at=? WHERE incident_id=?",
                                (
                                    ids.canonical_json(remaining_nodes),
                                    remaining_nodes[0],
                                    remaining_nodes[-1],
                                    now,
                                    r["incident_id"],
                                ),
                            )
                            continue
                resolved_incidents.append(r["incident_id"])
                tx.execute(
                    "UPDATE p0_fault_incidents SET status='RESOLVED', "
                    "recovered_node_id=COALESCE(?, recovered_node_id), "
                    "recovered_job_id=COALESCE(?, recovered_job_id), "
                    "recovered_status='SUCCEEDED', updated_at=? WHERE incident_id=?",
                    (node_id, job_id, now, r["incident_id"]),
                )
                tmod = r["triage_module_id"]
                if tmod and _has_table(tx, "v62_modules"):
                    mrow = tx.execute(
                        "SELECT * FROM v62_modules WHERE run_id=? AND module_instance_id=? AND status='OPEN'",
                        (run_id, tmod),
                    ).fetchone()
                    if mrow is not None:
                        try:
                            g = json.loads(mrow["grant_json"] or "{}")
                        except ValueError:
                            g = {}
                        if g.get("diagnostic_readonly"):
                            if v62_modules._end(tx, mrow, "CANCELLED", "Original operation succeeded; diagnostic sub-seat auto-closed"):
                                closed_modules.append(tmod)
        keys = list(dict.fromkeys([*(action_keys or ()), *([capability] if capability else [])]))
        if keys and _has_table(tx, "p0_decision_fault_tracker"):
            if eff_scope is not None:
                rows = tx.execute(
                    "SELECT tracker_id, scope, diagnostic_module_id FROM p0_decision_fault_tracker "
                    "WHERE run_id=? AND status != 'RESOLVED' AND scope=? "
                    "AND action_key IN (SELECT value FROM json_each(?))",
                    (run_id, eff_scope, ids.canonical_json(keys)),
                ).fetchall()
            else:
                rows = tx.execute(
                    "SELECT tracker_id, scope, diagnostic_module_id FROM p0_decision_fault_tracker "
                    "WHERE run_id=? AND status != 'RESOLVED' AND action_key IN (SELECT value FROM json_each(?))",
                    (run_id, ids.canonical_json(keys)),
                ).fetchall()
            for r in rows:
                resolved_trackers.append(r["tracker_id"])
                tx.execute(
                    "UPDATE p0_decision_fault_tracker SET status='RESOLVED', resolved_event_id=?, updated_at=? WHERE tracker_id=?",
                    (event_id, now, r["tracker_id"]),
                )
                tmod = r["diagnostic_module_id"]
                if tmod and tmod not in closed_modules and _has_table(tx, "v62_modules"):
                    mrow = tx.execute(
                        "SELECT * FROM v62_modules WHERE run_id=? AND module_instance_id=? AND status='OPEN'",
                        (run_id, tmod),
                    ).fetchone()
                    if mrow is not None:
                        try:
                            g = json.loads(mrow["grant_json"] or "{}")
                        except ValueError:
                            g = {}
                        if g.get("diagnostic_readonly"):
                            if v62_modules._end(tx, mrow, "CANCELLED", "Original operation succeeded; diagnostic sub-seat auto-closed"):
                                closed_modules.append(tmod)

    if conn.in_transaction:
        _run(conn)
    else:
        with store.transaction(conn, transaction_owner="FaultTriage", operation="resolve_on_success", run_id=run_id) as tx:
            _run(tx)
    return {
        "resolved_incidents": resolved_incidents,
        "resolved_trackers": resolved_trackers,
        "auto_closed_diagnostic_modules": closed_modules,
    }


def triage_context_for_module(conn: sqlite3.Connection, run_id: str, grant: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return structured diagnostic brief context ONLY for on-demand diagnostic sub-seat modules."""
    inc_id = grant.get("fault_triage_incident_id")
    readonly = bool(grant.get("diagnostic_readonly"))
    if not inc_id and not readonly:
        return None
    if not inc_id and readonly:
        return {
            "incident_id": None,
            "tracker_id": grant.get("fault_triage_tracker_id"),
            "help_key": grant.get("diagnostic_help_key"),
            "readonly_diagnostic": True,
            "do_not_rerun_upstream_generation": True,
            "max_turns": int(grant.get("diagnostic_max_turns") or DEFAULT_DIAGNOSTIC_MAX_TURNS),
            "minimal_report_fields": {
                "required": ["operation_key", "root_cause", "failing_handoff"],
                "optional": ["recovery_artifact", "notes"],
                "note": "Outer report fields and authentic source receipts are auto-assembled by GX from your read receipts.",
            },
            "exit_condition": (
                "Read-only diagnosis only (zero job-dispatch authority). Submit minimal report with "
                "root_cause (or 'unknown'), failing_handoff, and optional recovery_artifact."
            ),
        }
    if not _has_table(conn, "p0_fault_incidents"):
        return None
    row = conn.execute(
        "SELECT * FROM p0_fault_incidents WHERE run_id=? AND incident_id=?", (run_id, inc_id)
    ).fetchone()
    if row is None:
        return None
    r_dict = dict(row)
    failed_node = conn.execute(
        "SELECT node_id, branch_id, spec_json FROM v6_nodes WHERE run_id=? AND node_id=?",
        (run_id, r_dict["latest_node_id"] or r_dict["first_node_id"]),
    ).fetchone()
    orig_spec = json.loads(failed_node["spec_json"]) if failed_node else {}
    readonly = bool(grant.get("diagnostic_readonly"))
    ctx: dict[str, Any] = {
        "incident_id": r_dict["incident_id"],
        "capability_id": r_dict["capability_id"],
        "failure_code": r_dict["failure_code"],
        "classification": r_dict["classification"],
        "status": r_dict["status"],
        "occurrence_count": r_dict["occurrence_count"],
        "fix_attempts": int(r_dict.get("fix_attempts") or 0),
        "diagnostic_wake_count": int(r_dict.get("diagnostic_wake_count") or 0),
        "affected_node_ids": json.loads(r_dict["affected_node_ids_json"] or "[]"),
        "diagnosis": r_dict["diagnosis"],
        "original_failed_spec": {
            k: orig_spec[k] for k in ("capability", "inputs", "parameters", "question") if k in orig_spec
        },
        "slot_reconciliation": json.loads(r_dict["slot_ledger_json"]) if r_dict["slot_ledger_json"] else None,
        "latest_receipt": json.loads(r_dict["latest_receipt_json"]) if r_dict["latest_receipt_json"] else None,
        "readonly_diagnostic": readonly,
        "do_not_rerun_upstream_generation": True,
    }
    if readonly:
        ctx["max_turns"] = int(grant.get("diagnostic_max_turns") or DEFAULT_DIAGNOSTIC_MAX_TURNS)
        ctx["minimal_report_fields"] = {
            "required": ["operation_key", "root_cause", "failing_handoff"],
            "optional": ["recovery_artifact", "notes"],
            "note": "Outer report fields and authentic source receipts are auto-assembled by GX from your read receipts.",
        }
        ctx["exit_condition"] = (
            "Read-only diagnosis only (zero job-dispatch authority). Submit minimal report with "
            "root_cause (or 'unknown'), failing_handoff, and optional recovery_artifact."
        )
    else:
        ctx["exit_condition"] = "Submit COMPLETE report once the first recovered downstream node reaches physical RUNNING or SUCCEEDED."
        if r_dict["recovered_node_id"]:
            ctx["triage_recovery_verified"] = {
                "recovered_node_id": r_dict["recovered_node_id"],
                "recovered_job_id": r_dict["recovered_job_id"],
                "recovered_status": r_dict["recovered_status"],
                "ready_to_submit_report": True,
            }
    return ctx
