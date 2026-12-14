"""Downstream full-path consumption eligibility enforcement & upstream-empty auto-skip.

Key invariants:
- Original plugin outputs are archived normally (preserving file existence contracts such as
  `Stage-1@5`'s `passing-candidate.cif`).
- Eligibility is keyed strictly by `(run_id, member_id, structure_sha256, downstream_purpose)`.
- All 4 downstream consumption paths are gated uniformly:
    1. `named_port` (`input_ports`)
    2. `default_result_ref` (upstream node default output)
    3. `direct_artifact_ref` (explicit `gxa_...` supplied to `inputs`)
    4. `job_cache_reuse` (`exec_key` reuse / subscription in `_run_node`)
- Healthy sibling members in the same batch/cohort continue normally.
- Read-only audit/diagnostic tools never invoke `require_*` and can always read sealed originals.
- Guardrail #3: When an upstream node produces 0 eligible passing candidates (empty passing set),
  dependent pending nodes raise `UpstreamEmptySkip` so `v6_jobs.advance` settles them immediately
  as `SKIPPED_UPSTREAM_EMPTY` (0 GPU budget charged, never blocks `close_run`), avoiding `PENDING`
  deadlock and returning control to Lead to `Recycle` or close as a valid negative result.
"""
from __future__ import annotations

import copy
import errno
import hashlib
import json
import os
import shutil
import sqlite3
from collections import ChainMap
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from adapters.scientific.legacy_handoff import (
    NON_STRUCTURAL_PRODUCERS, SEQUENCE_ONLY_PRODUCERS, VERSIONED_PORT_METADATA,
)

from ..capabilities import manifest as capability_manifest, registry
from ..capabilities.input_domain import (
    HANDOFF_PURPOSES, PURPOSE_AUDIT_READONLY, PURPOSE_BACKBONE, PURPOSE_DIAGNOSTIC, PURPOSE_GENERAL,
    PURPOSE_RAW_COVALENT,
)
from ..domain import clock, ids
from ..errors import DependencyUnmet, SchemaInvalid
from ..jobs.verification import (BLOCKED_STATUSES, NATIVE_EMPTY_STATUS, REFUTATION_STATUSES,
                                 evaluation_failed, measured_count, resolve_member_source, schema_coverage)

ELIGIBLE_STATUSES = frozenset({"ELIGIBLE", "BACKBONE_ONLY_ELIGIBLE"})

_UNVERIFIED_ATTACHMENT_KINDS = frozenset({
    "literature_attachment", "paper_attachment", "article_attachment",
    "literature_record", "text_archive", "document_archive", "attachment",
})

_READONLY_BY_DEFAULT = frozenset({
    "target_spec", "evaluation_criteria", "criteria", "controls", "msa_features",
    "literature_attachment", "diagnostic_input", "audit_input",
})


class ConsumptionEligibilityBlocked(DependencyUnmet):
    """Raised when a downstream scientific consumer attempts to bind a rejected or CONTRADICTED candidate."""


class UpstreamEmptySkip(DependencyUnmet):
    """Raised when a pending downstream node depends on an upstream node whose eligible passing set is empty."""


# What a verification receipt records for its job. `p0_sci_verification_receipts` holds each job's latest receipt
# and `p0_sci_verification_receipts_superseded` every receipt that a later one replaced.
_RECEIPT_COLUMNS = {
    "job_id": "TEXT", "run_id": "TEXT NOT NULL", "capability": "TEXT NOT NULL",
    "receipt_artifact_ref": "TEXT", "receipt_sha256": "TEXT NOT NULL", "overall_scientific_verdict": "TEXT NOT NULL",
    "schema_valid": "INTEGER NOT NULL DEFAULT 1", "chiral_inversion_count": "INTEGER NOT NULL DEFAULT 0",
    "receptor_mutation_count": "INTEGER NOT NULL DEFAULT 0", "operator_version": "TEXT NOT NULL",
    "summary_json": "TEXT NOT NULL", "recorded_at": "TEXT NOT NULL",
}


_RECEIPT_EVENT = "COALESCE(json_extract(summary_json, '$.settlement_event_id'), 0)"  # The event it was recorded at.


def receipts_at(conn, cursor):
    """(relation, parameters): each job's verification receipt as it stood at an event cursor.

    The table holds the latest receipt of each job. Where that one was recorded after the cursor, the reader is
    given the last one recorded at or before it, from the receipts that were kept when a later one replaced them.
    """
    if cursor is None:
        return "p0_sci_verification_receipts", ()
    columns = ", ".join(_RECEIPT_COLUMNS)
    latest = f"SELECT {columns} FROM p0_sci_verification_receipts WHERE {_RECEIPT_EVENT}<=?"
    if not _has_table(conn, "p0_sci_verification_receipts_superseded"):
        return f"({latest})", (cursor,)
    return f"""({latest} UNION ALL SELECT {columns} FROM p0_sci_verification_receipts_superseded kept
        WHERE superseded_id=(SELECT superseded_id FROM p0_sci_verification_receipts_superseded
                             WHERE job_id=kept.job_id AND {_RECEIPT_EVENT}<=?
                             ORDER BY {_RECEIPT_EVENT} DESC, superseded_id DESC LIMIT 1)
          AND NOT EXISTS (SELECT 1 FROM p0_sci_verification_receipts
                          WHERE job_id=kept.job_id AND {_RECEIPT_EVENT}<=?))""", (cursor, cursor, cursor)


def ensure_tables(conn: sqlite3.Connection) -> None:
    """Idempotently ensure Phase 1 eligibility & scientific receipt tables exist."""
    receipt = ", ".join(f"{column} {kind}" for column, kind in _RECEIPT_COLUMNS.items())
    conn.execute(f"CREATE TABLE IF NOT EXISTS p0_sci_verification_receipts ({receipt}, PRIMARY KEY (job_id))")
    conn.execute(f"CREATE TABLE IF NOT EXISTS p0_sci_verification_receipts_superseded "
                 f"(superseded_id INTEGER PRIMARY KEY AUTOINCREMENT, {receipt})")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_p0_sci_receipts_superseded_job "
                 "ON p0_sci_verification_receipts_superseded(job_id)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS p0_consumption_eligibility (
            run_id TEXT NOT NULL,
            member_id TEXT NOT NULL,
            structure_sha256 TEXT NOT NULL,
            downstream_purpose TEXT NOT NULL,
            job_id TEXT NOT NULL,
            artifact_ref TEXT,
            output_name TEXT,
            cohort_artifact_ref TEXT,
            eligibility_status TEXT NOT NULL,
            reason TEXT NOT NULL,
            receipt_artifact_ref TEXT,
            receipt_sha256 TEXT,
            recorded_at TEXT NOT NULL,
            PRIMARY KEY (run_id, member_id, structure_sha256, downstream_purpose)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS p0_consumption_eligibility_log (
            log_id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            member_id TEXT NOT NULL,
            structure_sha256 TEXT NOT NULL,
            criteria_sha256 TEXT NOT NULL DEFAULT '',
            downstream_purpose TEXT NOT NULL,
            job_id TEXT NOT NULL,
            artifact_ref TEXT,
            output_name TEXT,
            cohort_artifact_ref TEXT,
            eligibility_status TEXT NOT NULL,
            reason TEXT NOT NULL,
            missing_dimensions_json TEXT NOT NULL DEFAULT '[]',
            verified_dimensions_json TEXT NOT NULL DEFAULT '[]',
            receipt_artifact_ref TEXT,
            receipt_sha256 TEXT,
            settlement_event_id INTEGER NOT NULL DEFAULT 0,
            recorded_at TEXT NOT NULL
        )
        """
    )
    present = {r[1] for r in conn.execute("PRAGMA table_info(p0_consumption_eligibility_log)")}
    for column in ("scope_correction_json", "conformer_digest", "member_entity_sha256"):
        if column not in present:
            conn.execute(f"ALTER TABLE p0_consumption_eligibility_log ADD COLUMN {column} TEXT")
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_p0_elig_log_lookup
        ON p0_consumption_eligibility_log(run_id, downstream_purpose, structure_sha256, settlement_event_id)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_p0_elig_log_art
        ON p0_consumption_eligibility_log(run_id, downstream_purpose, artifact_ref, cohort_artifact_ref)
        """
    )


def _has_table(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def registered_manifest(conn, capability):
    name, _, version = (capability or "").partition("@")
    if not version or not _has_table(conn, "capabilities"):
        return None
    row = conn.execute("SELECT manifest_sha256 FROM capabilities WHERE capability_id=? AND version=?",
                       (name, version)).fetchone()
    if row:
        return registry.load_bundle(conn, name, version, expected_sha256=row[0])["manifest"]
    return None


def governed_structural_method(conn, capability, document=None):
    document = registered_manifest(conn, capability) if document is None else document
    ports = capability_manifest.handoff_port_purposes(document)
    if ports:
        return any(resolve_port_purpose(capability, port_role=role, manifest_doc=document)[1] for role in ports)
    return VERSIONED_PORT_METADATA.get(capability, {}).get("governed_structural")


def resolve_port_purpose(
    capability: str | None,
    *,
    port_role: str | None = None,
    manifest_doc: Mapping[str, Any] | None = None,
    explicit_purpose: str | None = None,
) -> tuple[str, bool]:
    """Resolve `(downstream_purpose, is_governed_structural_port)` strictly from contract metadata.

    Resolution priority (zero capability-name substring guessing):
    1. Explicit caller/port purpose (e.g. `diagnostic_readonly`, `audit_readonly`, `backbone_downstream`).
    2. Consumer method manifest declarations (`port_purposes[port_role]`, `inputs[].purpose`, `method_card`).
    3. Exact versioned binding metadata table (`VERSIONED_PORT_METADATA`) for legacy immutable plugins.
    4. Conservative default (`PURPOSE_GENERAL`, governed only if port_role is a structural/cohort role).
    """
    if explicit_purpose in HANDOFF_PURPOSES:
        is_gov = explicit_purpose in (PURPOSE_GENERAL, PURPOSE_BACKBONE, PURPOSE_RAW_COVALENT)
        return explicit_purpose, is_gov

    role = str(port_role or "")
    role_low = role.strip().lower()
    declarations = capability_manifest.handoff_port_purposes(manifest_doc) if isinstance(manifest_doc, Mapping) else {}
    # Exact signed names override legacy reserved names; a declaration's default
    # is a fallback for the remaining ports. Historical undeclared names fold case.
    reserved = dict.fromkeys(_READONLY_BY_DEFAULT, PURPOSE_AUDIT_READONLY)
    ports = ChainMap(declarations, reserved)
    default = declarations.get("default")
    purpose = ports.get(role if declarations else role_low, default)
    if purpose in HANDOFF_PURPOSES:
        return purpose, purpose in (PURPOSE_GENERAL, PURPOSE_BACKBONE, PURPOSE_RAW_COVALENT)

    if isinstance(manifest_doc, Mapping):
        pp = manifest_doc.get("port_purposes")
        if isinstance(pp, Mapping):
            if role_low and role_low in pp:
                val = str(pp[role_low])
                return val, val in (PURPOSE_GENERAL, PURPOSE_BACKBONE, PURPOSE_RAW_COVALENT)
            if "default" in pp:
                val = str(pp["default"])
                return val, val in (PURPOSE_GENERAL, PURPOSE_BACKBONE, PURPOSE_RAW_COVALENT)
        for inp in manifest_doc.get("inputs") or ():
            if isinstance(inp, Mapping) and str(inp.get("role") or "").lower() == role_low:
                if inp.get("downstream_purpose"):
                    val = str(inp["downstream_purpose"])
                    return val, val in (PURPOSE_GENERAL, PURPOSE_BACKBONE, PURPOSE_RAW_COVALENT)
        mc = manifest_doc.get("method_card") if isinstance(manifest_doc.get("method_card"), Mapping) else {}
        if mc.get("diagnostic_only") is True or mc.get("audit_readonly") is True:
            return PURPOSE_AUDIT_READONLY, False
        if mc.get("accepts_backbone_only") is True:
            return PURPOSE_BACKBONE, True

    cap_exact = str(capability or "").strip()
    meta = VERSIONED_PORT_METADATA.get(cap_exact)
    if meta is not None:
        return str(meta["default_purpose"]), bool(meta["governed_structural"])

    return PURPOSE_GENERAL, (role_low in ("structure", "candidate_cohort", "primary_structure", "secondary_structure", "primary_cohort", "secondary_cohort", "parent_cohort"))


def downstream_purpose_for_capability(
    capability: str | None,
    *,
    port_role: str | None = None,
    manifest_doc: Mapping[str, Any] | None = None,
    explicit_purpose: str | None = None,
) -> str:
    """Resolve required eligibility purpose strictly from port/manifest/versioned metadata."""
    purpose, _ = resolve_port_purpose(
        capability,
        port_role=port_role,
        manifest_doc=manifest_doc,
        explicit_purpose=explicit_purpose,
    )
    return purpose


def _status_allows_purpose(status: str, purpose: str) -> bool:
    if purpose in (PURPOSE_AUDIT_READONLY, PURPOSE_DIAGNOSTIC):
        return True
    if status == "ELIGIBLE":
        return True
    if status == "BACKBONE_ONLY_ELIGIBLE":
        return purpose == PURPOSE_BACKBONE
    return False


def _belongs_to(row, artifact_ref, job_id):
    if artifact_ref:
        return artifact_ref in (row["artifact_ref"], row["cohort_artifact_ref"])
    return not job_id or row["job_id"] == job_id


def _merge_eligibility_group(rows: Sequence[Mapping[str, Any]], *, artifact_ref=None, job_id=None,
                             requested_purpose: str | None = None) -> dict[str, Any] | None:
    """Monotonically merge append-only eligibility log rows for the same
    `(run_id, member_id, structure_sha256, criteria_sha256, downstream_purpose)`.

    Rules:
    - Measured refutations are monotonic: `INELIGIBLE_CONTRADICTED > INELIGIBLE_REJECTED`.
      They preserve the earliest refutation's `reason`, `receipt_artifact_ref`, and `receipt_sha256`.
      No subsequent `ELIGIBLE` rerun, artifact alias, or cache hit can erase them.
    - If ZERO refutations exist and an earlier record was `INELIGIBLE_UNASSESSED` solely due to
      missing evidence/dimensions, a later verified record for the EXACT same tuple with a distinct
      verified `receipt_sha256` and empty `missing_dimensions` grants `ELIGIBLE` / `BACKBONE_ONLY_ELIGIBLE`
      starting from that later record's `settlement_event_id`.
    """
    ordered = sorted(
        (dict(r) for r in rows),
        key=lambda r: (int(r.get("settlement_event_id") or 0), int(r.get("log_id") or 0), str(r.get("recorded_at") or "")),
    )
    assert ordered

    contradicted = [r for r in ordered if r.get("eligibility_status") == "INELIGIBLE_CONTRADICTED"]
    if contradicted:
        first = dict(contradicted[0])
        first["monotonic_preserved"] = True
        first["history_count"] = len(ordered)
        return first

    corrected = set()
    for r in ordered:
        if r.get("scope_correction_json"):
            prior = json.loads(r["scope_correction_json"])
            corrected.add((r["job_id"], prior["prior_receipt_sha256"], prior["prior_receipt_ref"], prior["prior_reason"]))
    rejected = [
        r for r in ordered if r.get("eligibility_status") == "INELIGIBLE_REJECTED"
        and (r.get("job_id"), r.get("receipt_sha256"), r.get("receipt_artifact_ref"), r.get("reason")) not in corrected
    ]
    if rejected:
        first = dict(rejected[0])
        first["monotonic_preserved"] = True
        first["history_count"] = len(ordered)
        return first

    # A correction cancels its original rejection even on another publication.
    # Neither a grant nor the measurements filling a gap travel with that correction.
    ordered = [r for r in ordered if _belongs_to(r, artifact_ref, job_id)]
    if not ordered:
        return None

    native_empty = [r for r in ordered if r.get("eligibility_status") == NATIVE_EMPTY_STATUS]
    if native_empty and len(native_empty) == len(ordered):
        return dict(native_empty[-1])

    unassessed_rows = [r for r in ordered if r.get("eligibility_status") == "INELIGIBLE_UNASSESSED"]
    had_unassessed = bool(unassessed_rows)
    unassessed_receipt_shas = {
        str(r.get("receipt_sha256") or "")
        for r in unassessed_rows
        if r.get("receipt_sha256")
    }
    had_unassessed_receipt_ref = any(bool(r.get("receipt_artifact_ref")) for r in unassessed_rows)

    def _parse_dim_list(raw: Any) -> list[str]:
        try:
            vals = json.loads(raw) if isinstance(raw, str) else list(raw or ())
            return [str(v) for v in vals if v]
        except Exception:
            return []

    required_missing_dims: set[str] = set()
    for u in unassessed_rows:
        required_missing_dims.update(_parse_dim_list(u.get("missing_dimensions_json")))

    backbone_use = (requested_purpose or ordered[0].get("downstream_purpose")) == PURPOSE_BACKBONE
    if backbone_use:
        required_missing_dims.discard("all_atom_sidechains")

    new_verified_dims: set[str] = set()
    latest_grant: dict[str, Any] | None = None
    for r in ordered:
        r_sha = str(r.get("receipt_sha256") or "")
        r_miss = _parse_dim_list(r.get("missing_dimensions_json"))
        r_ver = _parse_dim_list(r.get("verified_dimensions_json"))
        if r_sha and r_sha not in unassessed_receipt_shas:
            if not had_unassessed_receipt_ref or bool(r.get("receipt_artifact_ref")):
                new_verified_dims.update(r_ver)
        st = r.get("eligibility_status")
        if st not in ELIGIBLE_STATUSES:
            continue
        if st == "BACKBONE_ONLY_ELIGIBLE" and backbone_use:
            r_miss = [dim for dim in r_miss if dim != "all_atom_sidechains"]
        if r_miss:
            continue
        if had_unassessed:
            if not r_sha or r_sha in unassessed_receipt_shas:
                continue
            if had_unassessed_receipt_ref and not r.get("receipt_artifact_ref"):
                continue
            if required_missing_dims and not required_missing_dims.issubset(new_verified_dims):
                continue
        latest_grant = dict(r)
        latest_grant["history_count"] = len(ordered)
        if had_unassessed:
            latest_grant["supplemented_from_unassessed"] = True

    if latest_grant is not None:
        return latest_grant

    last = dict(ordered[-1])
    last["eligibility_status"] = "INELIGIBLE_UNASSESSED"
    last["history_count"] = len(ordered)
    return last


def _resolve_receipt_members(conn, run_id, receipt, outputs, cohort_ref):
    """Resolve each declaration once for both the ledger and the set of possible origins."""
    by_ref = {v["artifact_ref"]: v for v in outputs.values()
              if v.get("artifact_ref") and v.get("run_id", run_id) == run_id}
    by_digest = {}
    for ref, item in by_ref.items():
        by_digest.setdefault(item["sha256"], set()).add(ref)
    versioned = "schema" in receipt
    if versioned:
        declared = (receipt.get("layer1_frozen_intent") or {}).get("cohort_output_name")
        container = outputs.get(declared) if isinstance(declared, str) else None
        cohort_ref = container.get("artifact_ref") if container else None
    container_digest = by_ref.get(cohort_ref, {}).get("sha256")
    rows = []
    groups = {}
    default_criteria = (receipt.get("layer1_frozen_intent") or {}).get("evaluation_criteria_sha256") or receipt.get("criteria_sha256") or ""
    for entry in receipt.get("consumption_eligibility") or ():
        ref = entry.get("artifact_ref")
        name = entry.get("output_name")
        item = None
        if name is not None or ref is not None:
            # A name selects one job output. A second selector must identify that exact
            # instance, even when two files share content. Ref-only reassessments may
            # point to a previously published artifact in this Run.
            if name is not None:
                item = outputs.get(name) if isinstance(name, str) else None
                # Unversioned single-container reviews used an internal member path as
                # a label. Only the container itself has a published instance here.
                if (not item and isinstance(name, str) and name and ref and ref == cohort_ref
                        and set(by_ref) == {cohort_ref} and "schema" not in receipt and "published_outputs" not in receipt):
                    item = by_ref[cohort_ref]
            else:
                item = by_ref.get(ref) if isinstance(ref, str) else None
                if not item and isinstance(ref, str) and "schema" not in receipt and "published_outputs" not in receipt:
                    prior = conn.execute(
                        "SELECT sha256 FROM artifacts WHERE run_id=? AND artifact_ref=? AND published=1",
                        (run_id, ref)).fetchone()
                    if prior:
                        item = {"artifact_ref": ref, "sha256": prior[0]}
        resolved = item.get("artifact_ref") if item else None
        if not resolved or item.get("run_id", run_id) != run_id or (ref is not None and ref != resolved):
            resolved = None
        entry, choices = resolve_member_source(
            entry, by_digest, versioned=versioned, selected=resolved, digest=item.get("sha256") if item else None,
            container=cohort_ref, container_digest=container_digest)
        mid, sha = entry.get("member_id"), entry.get("structure_sha256")
        rows.append(dict(entry, artifact_ref=next(iter(choices)) if len(choices) == 1 else None))
        if not mid or not sha:
            continue
        key = (mid, sha, entry.get("criteria_sha256") or default_criteria, entry.get("downstream_purpose") or PURPOSE_GENERAL)
        # Every original declaration must be accounted for to prove the entire set.
        previous = groups.get(key)
        groups[key] = choices if previous is None else (previous | choices if previous and choices else set())
    sources = [{"member_id": m, "sha256": sha, "criteria": criteria, "purpose": purpose, "refs": sorted(refs)}
               for (m, sha, criteria, purpose), refs in groups.items()]
    return rows, sources


def record_receipt_and_eligibility(
    tx: sqlite3.Connection,
    *,
    run_id: str,
    job_id: str,
    capability: str,
    receipt_artifact_ref: str | None,
    receipt_sha256: str,
    receipt_doc: Mapping[str, Any],
    published_by_name: Mapping[str, Mapping[str, Any]],
    settlement_event_id: int | None = None,
) -> None:
    """Atomically write the scientific verification receipt summary and append-only per-candidate
    consumption eligibility log rows inside `_settle`'s short SQLite write transaction.
    """
    ensure_tables(tx)
    now = clock.now_iso()
    if settlement_event_id is None:
        try:
            ev_row = tx.execute("SELECT COALESCE(MAX(event_id), 0) FROM events WHERE run_id=?", (run_id,)).fetchone()
            settlement_event_id = int(ev_row[0]) if ev_row else 0
        except sqlite3.Error:
            settlement_event_id = 0
    layer1 = receipt_doc.get("layer1_frozen_intent") or {}
    default_criteria_sha = str(layer1.get("evaluation_criteria_sha256") or receipt_doc.get("criteria_sha256") or "")
    failed = evaluation_failed(receipt_doc)
    layer3 = {} if failed else receipt_doc.get("layer3_coordinate_recomputation") or {}
    # The scientific receipt pins the cohort it actually assessed, including a
    # registered port with a provider-specific name. Older receipts used the canonical name.
    cohort_name = layer1.get("cohort_output_name", "candidate-cohort.json")
    cohort_pub = published_by_name.get(cohort_name) if cohort_name else None
    cohort_ref = cohort_pub.get("artifact_ref") if isinstance(cohort_pub, Mapping) else None

    members, sources = _resolve_receipt_members(tx, run_id, receipt_doc, published_by_name, cohort_ref)
    for entry in members:
        member_id = str(entry.get("member_id") or "")
        if not member_id:
            continue
        raw_status = entry.get("eligibility_status")
        if not isinstance(raw_status, str) or not raw_status.strip():
            raise SchemaInvalid(
                f"Verification receipt member {member_id!r} is missing required eligibility_status",
                details={"member_id": member_id, "field": "eligibility_status"},
            )
    conflicts = [i for i, entry in enumerate(members) if "source_conflict" in entry]
    verdict = receipt_doc.get("overall_scientific_verdict")
    if failed:
        # Even an unassessed row could cancel a prior rejection via a stale correction.
        for item in members:
            item.update(verified_dimensions=[], scope_correction=None)
            if item.get("eligibility_status") in ELIGIBLE_STATUSES:
                item.update(eligibility_status="INELIGIBLE_UNASSESSED", reason="evaluation_error")
    if failed or (conflicts and verdict in ("VERIFIED", "BACKBONE_ONLY_VERIFIED")):
        verdict = "UNASSESSED"
    summary = {
        **{key: receipt_doc[key] for key in ("frozen_closure_version", "frozen_closure_missing",
                                             "frozen_closure_observations") if key in receipt_doc},
        "member_sources": sources,
        **({"member_source_conflicts": conflicts} if conflicts else {}),
        "settlement_event_id": settlement_event_id,
        **({"unassessed_measurements": receipt_doc["unassessed_measurements"]}
           if receipt_doc.get("unassessed_measurements") else {}),
        "overall_scientific_verdict": verdict,
        **({"verifier_id": receipt_doc["verifier_id"]} if receipt_doc.get("verifier_id") else {}),
        **({"verifier_digest": receipt_doc["verifier_digest"]} if receipt_doc.get("verifier_digest") else {}),
        **({"verifier_scope": receipt_doc["verifier_scope"]} if receipt_doc.get("verifier_scope") else {}),
        **schema_coverage(receipt_doc),
        **({"evaluation_error": True} if failed else {}),
        **({"evaluation_error_detail": receipt_doc["evaluation_error"]}
           if failed and isinstance(receipt_doc.get("evaluation_error"), dict) else {}),
        "chiral_inversion_count": measured_count(layer3.get("total_chiral_inversions")),
        "receptor_mutation_count": measured_count(layer3.get("total_receptor_mutations")),
        "origin_unplaced_sidechain_atoms": measured_count(layer3.get("total_origin_unplaced_sidechain_atoms")),
        "cross_interface_severe_clashes": measured_count(layer3.get("total_cross_interface_severe_clashes")),
        **({"cross_interface_severe_clash_range": layer3["total_cross_interface_severe_clash_range"]}
           if "total_cross_interface_severe_clash_range" in layer3 else {}),
        "eligible_member_count": sum(
            1
            for item in members
            if (item.get("downstream_purpose") or PURPOSE_GENERAL) == PURPOSE_GENERAL and item.get("eligibility_status") == "ELIGIBLE"
        ),
        "blocked_member_count": sum(
            1
            for item in members
            if (item.get("downstream_purpose") or PURPOSE_GENERAL) == PURPOSE_GENERAL and item.get("eligibility_status") in BLOCKED_STATUSES
        ),
    }
    # The receipt this one replaces stays readable at the cursors that saw it.
    columns = ", ".join(_RECEIPT_COLUMNS)
    tx.execute(f"INSERT INTO p0_sci_verification_receipts_superseded({columns}) "
               f"SELECT {columns} FROM p0_sci_verification_receipts WHERE job_id=?", (job_id,))
    tx.execute(
        """
        INSERT INTO p0_sci_verification_receipts(
            job_id, run_id, capability, receipt_artifact_ref, receipt_sha256,
            overall_scientific_verdict, schema_valid, chiral_inversion_count,
            receptor_mutation_count, operator_version, summary_json, recorded_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(job_id) DO UPDATE SET
            receipt_artifact_ref=excluded.receipt_artifact_ref,
            receipt_sha256=excluded.receipt_sha256,
            operator_version=excluded.operator_version,
            overall_scientific_verdict=excluded.overall_scientific_verdict,
            schema_valid=excluded.schema_valid,
            chiral_inversion_count=excluded.chiral_inversion_count,
            receptor_mutation_count=excluded.receptor_mutation_count,
            summary_json=excluded.summary_json,
            recorded_at=excluded.recorded_at
        """,
        (
            job_id,
            run_id,
            capability,
            receipt_artifact_ref,
            receipt_sha256,
            # The legacy five-state column describes scientific assessment. An empty
            # cohort has none; its precise disposition remains in the receipt and member log.
            "UNASSESSED" if summary["overall_scientific_verdict"] == NATIVE_EMPTY_STATUS
            else str(summary["overall_scientific_verdict"] or "UNASSESSED"),
            # The original SQL columns are NOT NULL. Modern readers use the summary.
            int(summary["schema_valid"] is True),
            summary["chiral_inversion_count"] or 0,
            summary["receptor_mutation_count"] or 0,
            str(receipt_doc.get("operator_version") or "gx_struct_math/1.0.0"),
            json.dumps(summary, sort_keys=True),
            now,
        ),
    )

    for entry in members:
        member_id = str(entry.get("member_id") or "")
        if not member_id:
            continue
        struct_sha = str(entry.get("structure_sha256") or "")
        purpose = str(entry.get("downstream_purpose") or PURPOSE_GENERAL)
        criteria_sha = str(entry.get("criteria_sha256") or default_criteria_sha or "")
        status_str = str(entry["eligibility_status"]).strip()
        if not struct_sha and status_str not in BLOCKED_STATUSES:
            continue
        out_name = entry.get("output_name")
        art_ref = entry["artifact_ref"]
        reason_str = str(entry.get("reason") or "Recorded by scientific verification receipt")
        miss_json = json.dumps(list(entry.get("missing_dimensions") or ()), sort_keys=True)
        ver_json = json.dumps(list(entry.get("verified_dimensions") or ()), sort_keys=True)
        ev_id = int(entry.get("settlement_event_id") if entry.get("settlement_event_id") is not None else settlement_event_id)

        correction = entry.get("scope_correction") if receipt_doc.get("scope_verifier_version") == "gx.scoped_structure/1" else None
        correction = correction or {}
        tx.execute(
            """
            INSERT INTO p0_consumption_eligibility_log(
                run_id, member_id, structure_sha256, criteria_sha256, downstream_purpose,
                job_id, artifact_ref, output_name, cohort_artifact_ref,
                eligibility_status, reason, missing_dimensions_json, verified_dimensions_json,
                receipt_artifact_ref, receipt_sha256, settlement_event_id, recorded_at, scope_correction_json,
                conformer_digest, member_entity_sha256
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                run_id,
                member_id,
                struct_sha,
                criteria_sha,
                purpose,
                job_id,
                art_ref,
                out_name,
                cohort_ref,
                status_str,
                reason_str,
                miss_json,
                ver_json,
                receipt_artifact_ref,
                receipt_sha256,
                ev_id,
                now,
                json.dumps(correction, sort_keys=True) if correction else None,
                entry.get("conformer_digest"),
                entry.get("member_entity_sha256"),
            ),
        )

        group_rows = tx.execute(
            """
            SELECT * FROM p0_consumption_eligibility_log
            WHERE run_id=? AND member_id=? AND structure_sha256=? AND criteria_sha256=? AND downstream_purpose=?
            ORDER BY settlement_event_id ASC, log_id ASC
            """,
            (run_id, member_id, struct_sha, criteria_sha, purpose),
        ).fetchall()
        merged = _merge_eligibility_group(group_rows, artifact_ref=art_ref or cohort_ref, job_id=job_id)
        merged_status = str(merged["eligibility_status"])
        legacy_status = "INELIGIBLE_REJECTED" if merged_status == NATIVE_EMPTY_STATUS else merged_status

        if correction.get("prior_receipt_sha256"):
            tx.execute("""DELETE FROM p0_consumption_eligibility WHERE run_id=? AND member_id=?
                          AND structure_sha256=? AND downstream_purpose=? AND job_id=? AND receipt_sha256=?
                          AND receipt_artifact_ref=? AND reason=? AND eligibility_status='INELIGIBLE_REJECTED'""",
                       (run_id, member_id, struct_sha, purpose, job_id, correction["prior_receipt_sha256"],
                        correction["prior_receipt_ref"], correction["prior_reason"]))
        tx.execute(
            """
            INSERT INTO p0_consumption_eligibility(
                run_id, member_id, structure_sha256, downstream_purpose,
                job_id, artifact_ref, output_name, cohort_artifact_ref,
                eligibility_status, reason, receipt_artifact_ref, receipt_sha256, recorded_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(run_id, member_id, structure_sha256, downstream_purpose) DO UPDATE SET
                job_id=excluded.job_id, artifact_ref=excluded.artifact_ref,
                output_name=excluded.output_name, cohort_artifact_ref=excluded.cohort_artifact_ref,
                eligibility_status=excluded.eligibility_status, reason=excluded.reason,
                receipt_artifact_ref=excluded.receipt_artifact_ref, receipt_sha256=excluded.receipt_sha256,
                recorded_at=excluded.recorded_at
            WHERE p0_consumption_eligibility.eligibility_status <> 'INELIGIBLE_CONTRADICTED'
              AND (p0_consumption_eligibility.eligibility_status <> 'INELIGIBLE_REJECTED'
                   OR excluded.eligibility_status = 'INELIGIBLE_CONTRADICTED')
            """,
            (
                run_id,
                member_id,
                struct_sha,
                purpose,
                str(merged.get("job_id") or job_id),
                merged["artifact_ref"],
                merged["output_name"],
                merged["cohort_artifact_ref"],
                legacy_status,
                str(merged["reason"]),
                merged.get("receipt_artifact_ref"),
                merged.get("receipt_sha256"),
                now,
            ),
        )


def _is_historical_cold_replay(conn: sqlite3.Connection, run_id: str) -> bool:
    try:
        row = conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if row and row[0]:
            doc = json.loads(row[0])
            inputs = doc.get("inputs") if isinstance(doc, dict) else {}
            if isinstance(inputs, dict) and (
                inputs.get("historical_replay")
                or (isinstance(inputs.get("p0_spec"), dict) and inputs["p0_spec"].get("historical_replay"))
            ):
                return True
    except (sqlite3.Error, ValueError):
        pass
    return False


def reported_scope_corrections(conn, run_id, through_event):
    """Project receipt corrections known at the report cursor, retaining the original decision."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(p0_consumption_eligibility_log)")}
    if "scope_correction_json" not in cols:
        return []
    results = []
    for row in conn.execute(
        """SELECT * FROM p0_consumption_eligibility_log
           WHERE run_id=? AND settlement_event_id<=? AND scope_correction_json IS NOT NULL ORDER BY log_id""",
        (run_id, through_event),
    ):
        key = ("job_id", "member_id", "structure_sha256", "criteria_sha256", "downstream_purpose")
        history = conn.execute(
            """SELECT * FROM p0_consumption_eligibility_log WHERE run_id=? AND member_id=?
               AND structure_sha256=? AND criteria_sha256=? AND downstream_purpose=? AND settlement_event_id<=?""",
            (run_id, row["member_id"], row["structure_sha256"], row["criteria_sha256"], row["downstream_purpose"], through_event),
        )
        current = _merge_eligibility_group(history, artifact_ref=row["artifact_ref"] or row["cohort_artifact_ref"],
                                           job_id=row["job_id"])
        results.append({**{k: row[k] for k in key}, **json.loads(row["scope_correction_json"]),
                        "review_receipt_ref": row["receipt_artifact_ref"], "review_receipt_sha256": row["receipt_sha256"],
                        "effective_status": current["eligibility_status"], "effective_reason": current["reason"]})
    return results


def _original_connection_from_archive(conn, run_id, row):
    """Recheck this member's original coordinates when a historical receipt lacks dimension evidence."""
    from gx_struct_math import check_specified_closure, parse_structure_text
    from ..artifacts import ArtifactService
    from ..errors import GxError

    if not _has_table(conn, "artifacts"):
        return False
    assets = ArtifactService(conn)
    digest = row["structure_sha256"]
    report = {}
    try:
        receipt_ref = row.get("receipt_artifact_ref")
        if receipt_ref and row.get("receipt_sha256"):
            if assets.describe(receipt_ref)["run_id"] != run_id:
                return False
            receipt = json.loads(assets.read_bytes(receipt_ref, expected_sha256=row["receipt_sha256"]))
            layer3 = receipt.get("layer3_coordinate_recomputation") if isinstance(receipt, Mapping) else None
            structures = layer3.get("structures") if isinstance(layer3, Mapping) else None
            matches = [s for s in structures or () if isinstance(s, Mapping) and s.get("sha256") == digest]
            if len(matches) > 1:
                matches = [s for s in matches if s.get("output_name") == row.get("output_name")]
            if len(matches) > 1:
                return False
            report = matches[0] if matches else {}
        topology = report.get("topology_evidence") or {}
        if (topology.get("gx_added_annotation") or {}).get("appended"):
            digest = (topology.get("raw_model_connectivity") or {}).get("raw_structure_sha256")
        original = conn.execute(
            "SELECT artifact_ref FROM artifacts WHERE run_id=? AND sha256=? AND published=1 ORDER BY artifact_ref LIMIT 1",
            (run_id, digest)).fetchone()
        if not original:
            return False
        parsed = parse_structure_text(assets.read_bytes(original[0], expected_sha256=digest).decode("utf-8"))
        chain = report.get("ligand_chain")
        if not chain and report.get("evaluated_role") == "target":
            if len(report.get("evaluated_target_chains") or ()) > 1:
                return False
            chain = report.get("receptor_chain")
        if not chain and len(parsed.chains) == 1:
            chain = next(iter(parsed.chains))
        if not chain:
            return False
        closure = report.get("closure") or {}
        evidence = check_specified_closure(
            parsed, chain, chemistry=report.get("resolved_chemistry") or "head_to_tail_amide",
            endpoint_a=closure.get("endpoint_a"), endpoint_b=closure.get("endpoint_b"))
        return bool(evidence.get("matching_original_struct_conn_count"))
    except (GxError, OSError, ValueError, KeyError, TypeError):
        return False


def _raw_connectivity_projection(conn, run_id, row):
    projected = {**row, "receipt_purpose": row["downstream_purpose"], "downstream_purpose": PURPOSE_RAW_COVALENT}
    verified = json.loads(row.get("verified_dimensions_json") or "[]")
    if (row["eligibility_status"] in ELIGIBLE_STATUSES and PURPOSE_RAW_COVALENT not in verified
            and not _original_connection_from_archive(conn, run_id, row)):
        projected.update(eligibility_status="INELIGIBLE_UNASSESSED", reason="missing_original_covalent_connectivity")
    return projected


def _receipt_reader(conn, run_id, through_event=None):
    from . import v62_sources, v621_policy
    cursor = v62_sources.head_seq(conn) if through_event is None else through_event
    return v62_sources.EvidenceQuery(conn, run_id, cursor, v621_policy.pinned(conn, run_id), "LEAD")


def _stored_object(raw):
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def read_receipt_summary(raw):
    """An unreadable summary cannot establish the absence of member-level restrictions."""
    summary = {} if raw is None else _stored_object(raw)
    if summary is not None and "member_sources" in summary:
        sources = summary["member_sources"]
        if not isinstance(sources, list) or not all(isinstance(item, dict) for item in sources):
            return None
    return summary


def legacy_job_covers_output(conn, run_id, job_id, ref, summary):
    """Older job-wide verdicts can credit only a proven output of that job."""
    if not job_id or not ref or "member_sources" in summary or "schema_checked_count" in summary:
        return False
    art = conn.execute("SELECT job_id FROM artifacts WHERE run_id=? AND artifact_ref=? AND published=1",
                       (run_id, ref)).fetchone()
    if not art:
        return False
    if art[0] is None:
        if not _has_table(conn, "v6_nodes") or not conn.execute(
                "SELECT 1 FROM v6_nodes WHERE run_id=? AND job_id=? AND result_ref=? AND status='SUCCEEDED' LIMIT 1",
                (run_id, job_id, ref)).fetchone():
            return False
    elif art[0] != job_id:
        return False
    return not any(_has_table(conn, table) and conn.execute(
        f"SELECT 1 FROM {table} WHERE run_id=? AND job_id=? LIMIT 1", (run_id, job_id)).fetchone()
        for table in ("p0_consumption_eligibility_log", "p0_consumption_eligibility"))


def _legacy_publication_matches(conn, run_id, row, ref):
    """An old projection could combine a grant with a later publication's name."""
    if not _belongs_to(row, ref, None):
        return False
    if not ref:
        return True
    art = conn.execute("SELECT job_id FROM artifacts WHERE run_id=? AND artifact_ref=?", (run_id, ref)).fetchone()
    if not art:
        return False
    if _has_table(conn, "p0_sci_verification_receipts"):
        receipt = conn.execute("""SELECT summary_json FROM p0_sci_verification_receipts
            WHERE run_id=? AND job_id=? AND receipt_sha256=? AND receipt_artifact_ref IS ?""",
            (run_id, row["job_id"], row["receipt_sha256"], row["receipt_artifact_ref"])).fetchone()
        if receipt:
            summary = read_receipt_summary(receipt[0])
            if summary is None or summary.get("evaluation_error"):
                return False
            if ref != row["cohort_artifact_ref"] and "member_sources" in summary:
                return any(item.get("member_id") == row["member_id"] and item.get("sha256") == row["structure_sha256"]
                           and item.get("purpose") == row["downstream_purpose"] and item.get("refs") == [ref]
                           for item in summary["member_sources"])
    return not art["job_id"] or art["job_id"] == row["job_id"]


def _project_for_backbone(row: Mapping[str, Any]) -> dict[str, Any]:
    if row.get("downstream_purpose") == PURPOSE_BACKBONE:
        return dict(row)
    return {**row, "receipt_purpose": row.get("downstream_purpose"), "downstream_purpose": PURPOSE_BACKBONE}


def _earlier_refutation(a: Mapping[str, Any], b: Mapping[str, Any]) -> dict[str, Any]:
    """Compare two refutation rows: INELIGIBLE_CONTRADICTED > INELIGIBLE_REJECTED, then earliest."""
    def _rank(r: Mapping[str, Any]) -> tuple[int, int, int, str]:
        sev = 0 if r.get("eligibility_status") == "INELIGIBLE_CONTRADICTED" else 1
        return (sev, int(r.get("settlement_event_id") or 0), int(r.get("log_id") or 0), str(r.get("recorded_at") or ""))
    return dict(a) if _rank(a) <= _rank(b) else dict(b)


def _query_eligibility_rows(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    artifact_ref: str | None = None,
    structure_sha256: str | None = None,
    job_id: str | None = None,
    purpose: str = PURPOSE_GENERAL,
    member_id: str | None = None,
    through_event: int | None = None,
    criteria_sha256: str | None = None,
    slice_parent: str | None = None,
    selection_purpose: str | None = None,
    requested_purpose: str | None = None,
) -> list[dict[str, Any]]:
    eff_requested_purpose = requested_purpose or purpose
    if purpose == PURPOSE_RAW_COVALENT:
        general = _query_eligibility_rows(conn, run_id, artifact_ref=artifact_ref, structure_sha256=structure_sha256,
                                          job_id=job_id, purpose=PURPOSE_GENERAL, member_id=member_id,
                                          through_event=through_event, criteria_sha256=criteria_sha256,
                                          slice_parent=slice_parent, selection_purpose=purpose if slice_parent else None,
                                          requested_purpose=purpose)
        return [_raw_connectivity_projection(conn, run_id, row) for row in general]
    has_log = _has_table(conn, "p0_consumption_eligibility_log")
    has_entity = has_log and "member_entity_sha256" in {
        r[1] for r in conn.execute("PRAGMA table_info(p0_consumption_eligibility_log)")}
    strict_filter = (through_event is not None) or bool(criteria_sha256)
    is_backbone = (purpose == PURPOSE_BACKBONE)
    if has_log:
        ev_clause = " AND settlement_event_id <= ?" if through_event is not None else ""
        ev_args: tuple[Any, ...] = (int(through_event),) if through_event is not None else ()
        cr_clause = " AND criteria_sha256 = ?" if criteria_sha256 else ""
        cr_args: tuple[Any, ...] = (str(criteria_sha256),) if criteria_sha256 else ()

        # For PURPOSE_BACKBONE, discover member identity keys across BOTH backbone_downstream and
        # general_downstream so (1) a general refutation ALWAYS blocks backbone monotonically in
        # either event order, and (2) mixed cohorts (some members having explicit backbone rows and
        # others only general rows) never drop general-only members.
        if is_backbone:
            disc_clause = "downstream_purpose IN (?, ?)"
            disc_args: tuple[Any, ...] = (selection_purpose or PURPOSE_BACKBONE, PURPOSE_GENERAL)
        else:
            disc_clause = "downstream_purpose=?"
            disc_args = (selection_purpose or purpose,)

        raw_rows: list[sqlite3.Row] = []
        if artifact_ref:
            raw_rows = conn.execute(
                f"""
                SELECT * FROM p0_consumption_eligibility_log
                WHERE run_id=? AND {disc_clause} AND (artifact_ref=? OR cohort_artifact_ref=?)
                {ev_clause}{cr_clause}
                ORDER BY settlement_event_id ASC, log_id ASC
                """,
                (run_id, *disc_args, artifact_ref, artifact_ref, *ev_args, *cr_args),
            ).fetchall()
        if not raw_rows and structure_sha256 and not slice_parent:
            p_clause = "downstream_purpose IN (?, ?)" if is_backbone else "downstream_purpose=?"
            p_args: tuple[Any, ...] = (PURPOSE_BACKBONE, PURPOSE_GENERAL) if is_backbone else (purpose,)
            raw_rows = conn.execute(
                f"""
                SELECT * FROM p0_consumption_eligibility_log
                WHERE run_id=? AND {p_clause} AND structure_sha256=?
                {ev_clause}{cr_clause}
                ORDER BY settlement_event_id ASC, log_id ASC
                """,
                (run_id, *p_args, structure_sha256, *ev_args, *cr_args),
            ).fetchall()
        if not raw_rows and job_id and not artifact_ref:
            p_clause = "downstream_purpose IN (?, ?)" if is_backbone else "downstream_purpose=?"
            p_args = (PURPOSE_BACKBONE, PURPOSE_GENERAL) if is_backbone else (purpose,)
            raw_rows = conn.execute(
                f"""
                SELECT * FROM p0_consumption_eligibility_log
                WHERE run_id=? AND {p_clause} AND job_id=?
                {ev_clause}{cr_clause}
                ORDER BY settlement_event_id ASC, log_id ASC
                """,
                (run_id, *p_args, job_id, *ev_args, *cr_args),
            ).fetchall()

        if raw_rows:
            entities: dict[tuple[str, str, str], set[str]] = {}
            for r in raw_rows:
                key = (r["member_id"], r["structure_sha256"], r["criteria_sha256"])
                entities.setdefault(key, set())
                if has_entity and (entity := (r["member_entity_sha256"] or "").strip()):
                    entities[key].add(entity)
            keys = sorted(((*key, entity) for key, found in entities.items() for entity in (sorted(found) or [None])),
                          key=lambda k: (k[0], k[1], k[2], k[3] or ""))
            evidence = _receipt_reader(conn, run_id, through_event)

            def _valid_for_key(target_purpose: str, mid: str, ssha: str, csha: str, entity: str | None) -> list[sqlite3.Row]:
                all_for_key = conn.execute(
                    f"""
                    SELECT l.* FROM p0_consumption_eligibility_log AS l
                    WHERE run_id=? AND downstream_purpose=? AND member_id=? AND structure_sha256=? AND criteria_sha256=?
                    AND NOT EXISTS (SELECT 1 FROM artifacts a WHERE a.artifact_ref=l.artifact_ref
                                    AND a.put_by='gx_consumption_gate')
                    {ev_clause}
                    ORDER BY settlement_event_id ASC, log_id ASC
                    """,
                    (run_id, target_purpose, mid, ssha, csha, *ev_args),
                ).fetchall()
                return [
                    r for r in all_for_key
                    if (not entity or (r["member_entity_sha256"] or "").strip() in ("", entity))
                    and (not r["receipt_artifact_ref"] or
                         evidence.source(r["receipt_artifact_ref"]).reason_code != "SOURCE_RETRACTED")
                ]

            has_legacy_table = (not strict_filter) and _has_table(conn, "p0_consumption_eligibility")

            def _legacy_uncovered_for_key(
                target_purpose: str,
                mid: str,
                ssha: str,
                log_rows: Sequence[Mapping[str, Any]],
            ) -> list[dict[str, Any]]:
                """Return non-retracted, uncorrected pre-log rows in `p0_consumption_eligibility`
                for `(run_id, target_purpose, mid, ssha)` that have NO original row anywhere in
                `p0_consumption_eligibility_log` (checked unfiltered by criteria/entity/retraction
                so modern dual-written records stay scoped solely to the log's own criteria & entity
                isolation). Never invoked when caller constrained `through_event` or `criteria_sha256`."""
                if not has_legacy_table:
                    return []
                corrected_sigs: set[tuple[Any, ...]] = set()
                for lr in log_rows:
                    sc_raw = lr["scope_correction_json"] if "scope_correction_json" in lr.keys() else None
                    if sc_raw:
                        prior = json.loads(sc_raw)
                        corrected_sigs.add((
                            lr["job_id"], prior["prior_receipt_sha256"], prior["prior_receipt_ref"], prior["prior_reason"],
                        ))
                raw_log_sigs = {
                    (r[0], r[1], r[2], r[3])
                    for r in conn.execute(
                        """
                        SELECT job_id, receipt_sha256, receipt_artifact_ref, eligibility_status
                        FROM p0_consumption_eligibility_log
                        WHERE run_id=? AND downstream_purpose=? AND member_id=? AND structure_sha256=?
                        """,
                        (run_id, target_purpose, mid, ssha),
                    ).fetchall()
                }
                lrows = conn.execute(
                    """
                    SELECT * FROM p0_consumption_eligibility
                    WHERE run_id=? AND downstream_purpose=? AND member_id=? AND structure_sha256=?
                    ORDER BY recorded_at ASC
                    """,
                    (run_id, target_purpose, mid, ssha),
                ).fetchall()
                kept: list[dict[str, Any]] = []
                for row in lrows:
                    if (row["job_id"], row["receipt_sha256"], row["receipt_artifact_ref"], row["eligibility_status"]) in raw_log_sigs:
                        continue
                    if row["receipt_artifact_ref"] and evidence.source(row["receipt_artifact_ref"]).reason_code == "SOURCE_RETRACTED":
                        continue
                    if (
                        row["eligibility_status"] == "INELIGIBLE_REJECTED"
                        and (row["job_id"], row["receipt_sha256"], row["receipt_artifact_ref"], row["reason"]) in corrected_sigs
                    ):
                        continue
                    if row["eligibility_status"] not in REFUTATION_STATUSES:
                        if not _belongs_to(row, slice_parent or artifact_ref, job_id) or not _legacy_publication_matches(
                            conn, run_id, row, slice_parent or artifact_ref
                        ):
                            continue
                    kept.append(dict(row))
                return kept

            def _best_legacy_ref(rows_list: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
                refs = [r for r in rows_list if r["eligibility_status"] in REFUTATION_STATUSES]
                if not refs:
                    return None
                return dict(min(
                    refs,
                    key=lambda r: (0 if r["eligibility_status"] == "INELIGIBLE_CONTRADICTED" else 1, str(r.get("recorded_at") or "")),
                ))

            merged_out = []
            for mid, ssha, csha, entity in keys:
                if not is_backbone:
                    valid = _valid_for_key(purpose, mid, ssha, csha, entity)
                    result = (
                        _merge_eligibility_group(valid, artifact_ref=slice_parent or artifact_ref, job_id=job_id,
                                                 requested_purpose=eff_requested_purpose)
                        if valid else None
                    )
                    if result and result["eligibility_status"] not in REFUTATION_STATUSES and has_legacy_table:
                        leg_ref = _best_legacy_ref(_legacy_uncovered_for_key(purpose, mid, ssha, valid))
                        if leg_ref is not None:
                            result = leg_ref
                    if result and (not member_id or result["member_id"] == member_id):
                        merged_out.append(result)
                else:
                    g_valid = _valid_for_key(PURPOSE_GENERAL, mid, ssha, csha, entity)
                    b_valid = _valid_for_key(PURPOSE_BACKBONE, mid, ssha, csha, entity)
                    g_merged = (
                        _merge_eligibility_group(g_valid, artifact_ref=slice_parent or artifact_ref, job_id=job_id,
                                                 requested_purpose=PURPOSE_BACKBONE)
                        if g_valid else None
                    )
                    b_merged = (
                        _merge_eligibility_group(b_valid, artifact_ref=slice_parent or artifact_ref, job_id=job_id,
                                                 requested_purpose=PURPOSE_BACKBONE)
                        if b_valid else None
                    )
                    leg_b = _legacy_uncovered_for_key(PURPOSE_BACKBONE, mid, ssha, b_valid) if has_legacy_table else []
                    leg_g = _legacy_uncovered_for_key(PURPOSE_GENERAL, mid, ssha, g_valid) if has_legacy_table else []
                    g_ref = g_merged if (g_merged and g_merged["eligibility_status"] in REFUTATION_STATUSES) else None
                    b_ref = b_merged if (b_merged and b_merged["eligibility_status"] in REFUTATION_STATUSES) else None
                    leg_b_ref = _best_legacy_ref(leg_b)
                    leg_g_ref = _best_legacy_ref(leg_g)
                    if leg_b_ref is not None:
                        b_ref = _earlier_refutation(b_ref, leg_b_ref) if b_ref is not None else leg_b_ref
                    if leg_g_ref is not None:
                        g_ref = _earlier_refutation(g_ref, leg_g_ref) if g_ref is not None else leg_g_ref
                    if g_ref and b_ref:
                        result = _earlier_refutation(b_ref, _project_for_backbone(g_ref))
                    elif g_ref:
                        result = _project_for_backbone(g_ref)
                    elif b_ref:
                        result = b_ref
                    elif b_merged is not None:
                        # Explicit backbone history exists and no general refutation contradicts it:
                        # never let a positive general grant override explicit backbone rows.
                        result = b_merged
                    elif leg_b:
                        # Pre-log legacy backbone row exists while log has only general rows:
                        # preserve legacy backbone status instead of projecting a general grant over it.
                        result = leg_b[-1]
                    elif g_merged is not None:
                        result = _project_for_backbone(g_merged)
                    else:
                        result = None
                    if result and (not member_id or result["member_id"] == member_id):
                        merged_out.append(result)
            return merged_out

    # NEVER fall back to the legacy projection when caller explicitly constrained `through_event`
    # or `criteria_sha256`: the legacy table lacks event-cursor and criteria_sha256 columns!
    if strict_filter:
        return []

    if not _has_table(conn, "p0_consumption_eligibility"):
        return []

    def _legacy_rows(target_purpose: str) -> list[dict[str, Any]]:
        lrows: list[sqlite3.Row] = []
        if artifact_ref:
            lrows = conn.execute(
                """
                SELECT * FROM p0_consumption_eligibility
                WHERE run_id=? AND downstream_purpose=? AND (artifact_ref=? OR cohort_artifact_ref=?)
                ORDER BY recorded_at DESC
                """,
                (run_id, target_purpose, artifact_ref, artifact_ref),
            ).fetchall()
        if not lrows and structure_sha256:
            lrows = conn.execute(
                """
                SELECT * FROM p0_consumption_eligibility
                WHERE run_id=? AND downstream_purpose=? AND structure_sha256=?
                ORDER BY recorded_at DESC
                """,
                (run_id, target_purpose, structure_sha256),
            ).fetchall()
        if not lrows and job_id and not artifact_ref:
            lrows = conn.execute(
                """
                SELECT * FROM p0_consumption_eligibility
                WHERE run_id=? AND downstream_purpose=? AND job_id=?
                ORDER BY recorded_at DESC
                """,
                (run_id, target_purpose, job_id),
            ).fetchall()
        evidence_l = None
        kept: list[dict[str, Any]] = []
        for row in lrows:
            if member_id and row["member_id"] != member_id:
                continue
            if row["eligibility_status"] not in REFUTATION_STATUSES:
                if not _belongs_to(row, artifact_ref, job_id) or not _legacy_publication_matches(conn, run_id, row, artifact_ref):
                    continue
            if row["receipt_artifact_ref"]:
                evidence_l = evidence_l or _receipt_reader(conn, run_id)
                if evidence_l.source(row["receipt_artifact_ref"]).reason_code == "SOURCE_RETRACTED":
                    continue
            kept.append(dict(row))
        return kept

    if not is_backbone:
        return _legacy_rows(purpose)

    b_rows = _legacy_rows(PURPOSE_BACKBONE)
    g_rows = _legacy_rows(PURPOSE_GENERAL)
    b_by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
    g_by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in b_rows:
        b_by_key.setdefault((r["member_id"], r["structure_sha256"]), []).append(r)
    for r in g_rows:
        g_by_key.setdefault((r["member_id"], r["structure_sha256"]), []).append(r)
    out: list[dict[str, Any]] = []
    for k in sorted(set(b_by_key) | set(g_by_key)):
        b_list = b_by_key.get(k, [])
        g_list = g_by_key.get(k, [])
        g_refs = [r for r in g_list if r["eligibility_status"] in REFUTATION_STATUSES]
        b_refs = [r for r in b_list if r["eligibility_status"] in REFUTATION_STATUSES]
        if g_refs and b_refs:
            best_g = min(g_refs, key=lambda r: (0 if r["eligibility_status"] == "INELIGIBLE_CONTRADICTED" else 1, str(r.get("recorded_at") or "")))
            best_b = min(b_refs, key=lambda r: (0 if r["eligibility_status"] == "INELIGIBLE_CONTRADICTED" else 1, str(r.get("recorded_at") or "")))
            out.append(_earlier_refutation(best_b, _project_for_backbone(best_g)))
        elif g_refs:
            best_g = min(g_refs, key=lambda r: (0 if r["eligibility_status"] == "INELIGIBLE_CONTRADICTED" else 1, str(r.get("recorded_at") or "")))
            out.append(_project_for_backbone(best_g))
        elif b_list:
            out.append(b_list[0])
        elif g_list:
            out.append(_project_for_backbone(g_list[0]))
    return out


def _candidate_effective_structure_sha(cand: Mapping[str, Any]) -> str:
    s_obj = cand.get("structure") if isinstance(cand.get("structure"), Mapping) else {}
    el = cand.get("evaluation_lineage") if isinstance(cand.get("evaluation_lineage"), Mapping) else {}
    for raw in (
        s_obj.get("sha256"),
        cand.get("conformer_structure_sha256"),
        cand.get("structure_sha256"),
        s_obj.get("post_relax_structure_sha256"),
        el.get("conformer_structure_sha256"),
        el.get("annotated_structure_sha256"),
        el.get("raw_structure_sha256"),
    ):
        if isinstance(raw, str) and raw.strip():
            return raw.strip().lower()
    return ""


def iter_cohort_coordinate_members(candidate: Mapping[str, Any]) -> list[tuple[int | None, dict[str, Any]]]:
    """Single source of truth enumerating `(conformer_member_index_or_None, member_record)` for a
    cohort candidate across verification, consumption, slicing, and archived slice-origin lookup.

    - Candidates without `conformer_members` yield `[(None, dict(candidate))]`.
    - Candidates with `conformer_members` preserve an independent top-level primary coordinate
      (`member_index=None`) whenever its primary structure SHA-256 is not present in
      `conformer_members`, followed by each conformer member merged with shared candidate fields.
    """
    members = [
        (m_idx, m)
        for m_idx, m in enumerate(candidate.get("conformer_members") or ())
        if isinstance(m, Mapping)
    ]
    if not members:
        return [(None, dict(candidate))]
    parent = dict(candidate)
    parent.pop("conformer_members", None)
    parent_sha = _candidate_effective_structure_sha(parent)
    member_shas: set[str] = set()
    for _, m in members:
        for raw in (m.get("conformer_structure_sha256"), _candidate_effective_structure_sha(m)):
            if isinstance(raw, str) and raw.strip():
                member_shas.add(raw.strip().lower())
    out: list[tuple[int | None, dict[str, Any]]] = []
    if parent_sha and parent_sha not in member_shas:
        out.append((None, parent))
    shared = {
        k: parent[k]
        for k in ("candidate_id", "chemistry", "closure_endpoints", "chain_mapping")
        if k in parent
    }
    for m_idx, member in members:
        if member.get("evaluation_id") == parent.get("evaluation_id"):
            out.append((m_idx, {**parent, **member}))
        else:
            out.append((m_idx, {**shared, **member}))
    return out


def _read_cohort_doc_safe(conn: sqlite3.Connection, art_row: sqlite3.Row) -> dict[str, Any] | None:
    try:
        from ..artifacts import ArtifactService
        raw = ArtifactService(conn).read_bytes(art_row["artifact_ref"], expected_sha256=art_row["sha256"])
        doc = json.loads(raw.decode("utf-8"))
        return doc if isinstance(doc, dict) else None
    except Exception:
        return None


def _artifact_producer_info(conn: sqlite3.Connection, art_row: sqlite3.Row) -> tuple[str | None, str | None]:
    jid = art_row["job_id"]
    if not jid:
        return None, None
    try:
        jr = conn.execute("SELECT capability_id, capability_version FROM jobs WHERE job_id=?", (jid,)).fetchone()
        if jr:
            return str(jr["capability_id"] or ""), f"{jr['capability_id']}@{jr['capability_version']}"
    except sqlite3.Error:
        pass
    return None, None


def _verified_slice_parent(conn, run_id, art, purpose, cursor):
    """Validate the whole chain before walking custody. Grants belong to the original publication."""
    views = {}
    while art["put_by"] == "gx_consumption_gate":
        ref = art["artifact_ref"]
        pin = _stored_object(art["provenance_json"]) or {}
        parent = pin.get("parent_cohort_artifact_ref")
        row = None
        if (ref not in views and pin.get("downstream_purpose") == purpose and isinstance(parent, str) and parent
                and isinstance(pin.get("parent_cohort_sha256"), str)):
            row = conn.execute("""SELECT artifact_ref, put_by, provenance_json FROM artifacts
                WHERE run_id=? AND artifact_ref=? AND sha256=? AND published=1""",
                (run_id, parent, pin.get("parent_cohort_sha256"))).fetchone()
        if row is None:
            raise ConsumptionEligibilityBlocked("Filtered view does not match its parent or requested use", details={
                "artifact_ref": ref, "eligibility_status": "INELIGIBLE_UNASSESSED"})
        views[ref] = None
        art = row
    for ref in views:
        _require_current_slice(conn, run_id, ref, cursor, prepare=cursor is None and not conn.in_transaction)
    return art["artifact_ref"] if views else None


def _assessment_expected(conn, run_id, art, purpose):
    """Only facts about this publication or its own job can turn absence into a required assessment."""
    if art["job_id"] and _has_table(conn, "p0_sci_verification_receipts") and conn.execute(
            "SELECT 1 FROM p0_sci_verification_receipts WHERE run_id=? AND job_id=?",
            (run_id, art["job_id"])).fetchone():
        return True
    for table in ("p0_consumption_eligibility_log", "p0_consumption_eligibility"):
        if _has_table(conn, table) and conn.execute(f"""SELECT 1 FROM {table}
                WHERE run_id=? AND downstream_purpose=? AND (artifact_ref=? OR cohort_artifact_ref=?) LIMIT 1""",
                (run_id, purpose, art["artifact_ref"], art["artifact_ref"])).fetchone():
            return True
    return False


def _bound_coordinate_rows(conn, assets, item, lookup, local_rows):
    """Follow only unchanged coordinate edges; keep effective evidence for the same subject."""
    from .v62_outputs import _coordinate_handoff, _is_coordinate_item, recorded_same_instances

    def scope(row):
        return row["member_id"], row.get("criteria_sha256"), row["downstream_purpose"]

    scopes = set(map(scope, local_rows))
    grants = {scope(row) for row in local_rows if row["eligibility_status"] in ELIGIBLE_STATUSES}
    visited, inherited = set(), []
    child = item
    bound = False
    while child["artifact_ref"] not in visited:
        visited.add(child["artifact_ref"])
        handoff = _coordinate_handoff(conn, assets, child)
        parents = [parent for _, parent in handoff[2] if _is_coordinate_item(parent)]
        if not parents:
            break
        bound = True
        same = recorded_same_instances(conn, assets, child, handoff)
        matches = [p for p in parents if same.get(p["artifact_ref"])]
        if len(matches) != 1:
            break
        child, = matches
        # A refutation stays with the transferred file whatever name or rule a later copy's own row carries.
        rows = [r for r in lookup(child["artifact_ref"])
                if not scopes or scope(r) in scopes or r["eligibility_status"] in REFUTATION_STATUSES]
        inherited.extend(r for r in rows if scope(r) not in grants or r["eligibility_status"] in REFUTATION_STATUSES)
        # Grants cover only their own member/rule/use. An older measured refutation
        # of the same transferred instance remains effective until withdrawn or corrected.
        grants.update(scope(r) for r in rows if r["eligibility_status"] in ELIGIBLE_STATUSES)
        if not scopes:
            scopes.update(map(scope, rows))
    return bound, inherited


def check_artifact_consumable(
    conn: sqlite3.Connection,
    run_id: str,
    artifact_ref: str,
    *,
    consumer_capability: str,
    consumption_path: str,
    member_id: str | None = None,
    upstream_node_id: str | None = None,
    output_name: str | None = None,
    through_event: int | None = None,
    criteria_sha256: str | None = None,
    manifest_doc: Mapping[str, Any] | None = None,
    explicit_purpose: str | None = None,
    resolved_use: tuple[str, bool] | None = None,
) -> dict[str, Any]:
    """Verify whether `artifact_ref` is eligible for scientific consumption on `consumption_path`.

    - Never blocks read-only audit or explicit diagnostic consumers (`PURPOSE_AUDIT_READONLY` / `PURPOSE_DIAGNOSTIC`).
    - Blocks rejected or CONTRADICTED structure/cohort artifacts monotonically on all 4 paths:
      `named_port`, `default_result_ref`, `direct_artifact_ref`, `job_cache_reuse`.
    - Fail-closed on governed structural ports when an unverified attachment or unverified governed
      job output has zero eligibility records (no silent `checked=False` bypass!).
    - Distinguishes `NATIVE_EMPTY_COHORT` and `ALL_MEMBERS_REJECTED` (both -> `UpstreamEmptySkip`)
      from `INELIGIBLE_UNASSESSED` (incomplete/missing evidence -> `ConsumptionEligibilityBlocked`).
    - For mixed cohorts (`A` blocked + `B` eligible): flags `mixed_cohort_requires_slicing=True`
      so `v6_jobs` physically slices an immutable `B`-only cohort view for formal consumers!
    """
    if resolved_use is None:
        if manifest_doc is None:
            manifest_doc = registered_manifest(conn, consumer_capability)
        resolved_use = resolve_port_purpose(
            consumer_capability,
            port_role=output_name,
            manifest_doc=manifest_doc,
            explicit_purpose=explicit_purpose,
        )
    purpose, is_governed_port = resolved_use
    if purpose in (PURPOSE_AUDIT_READONLY, PURPOSE_DIAGNOSTIC):
        return {"eligible": True, "purpose": purpose, "checked": False, "readonly_diagnostic": True}
    if not _has_table(conn, "p0_consumption_eligibility") and not _has_table(conn, "p0_consumption_eligibility_log"):
        return {"eligible": True, "purpose": purpose, "checked": False}

    art = conn.execute(
        "SELECT artifact_ref, sha256, kind, job_id, rel_path, origin, put_by, provenance_json FROM artifacts WHERE artifact_ref=? AND run_id=?",
        (artifact_ref, run_id),
    ).fetchone()
    if art is None:
        return {"eligible": True, "purpose": purpose, "checked": False}

    art_kind = str(art["kind"] or "").lower()
    rel_path = str(art["rel_path"] or "").lower()
    is_cohort = art_kind in ("gx_candidate_cohort", "candidate_cohort") or (
        art_kind not in _UNVERIFIED_ATTACHMENT_KINDS and rel_path.endswith("candidate-cohort.json"))
    is_struct_file = (
        art_kind in ("mmcif_structure", "pdb_structure", "predicted_structure", "refolded_complex", "designed_structure")
        or rel_path.endswith((".cif", ".mmcif", ".pdb"))
    )

    slice_parent = _verified_slice_parent(conn, run_id, art, purpose, through_event)

    # A cohort can itself be the data under analysis. Its passing subset is a
    # distinct input selected by a structural port or an explicit member selection.
    if is_cohort and not is_governed_port and not member_id:
        return {"eligible": True, "purpose": purpose, "checked": False}

    def lookup(ref, *, sha=None):
        return _query_eligibility_rows(conn, run_id, artifact_ref=ref, structure_sha256=sha,
                                       slice_parent=slice_parent if ref == artifact_ref else None,
                                       purpose=purpose, member_id=member_id, through_event=through_event,
                                       criteria_sha256=criteria_sha256)

    rows = lookup(artifact_ref)
    bound = False
    if is_struct_file and (art_kind == "derived_transform" or art["job_id"]):
        from ..artifacts import ArtifactService
        assets = ArtifactService(conn)
        bound, inherited = _bound_coordinate_rows(conn, assets, assets.describe(artifact_ref), lookup, rows)
        rows.extend(inherited)
    if not rows and not bound and not is_cohort and art["sha256"]:
        rows = lookup(artifact_ref, sha=art["sha256"])

    if not rows:
        if (through_event is not None or criteria_sha256) and not _is_historical_cold_replay(conn, run_id):
            if is_governed_port or is_cohort or is_struct_file:
                raise ConsumptionEligibilityBlocked(
                    f"No verified eligibility record exists for {artifact_ref} matching explicit "
                    f"through_event={through_event!r} / criteria_sha256={criteria_sha256!r} (purpose={purpose}); "
                    f"refusing fallback to unconstrained legacy projection.",
                    details={
                        "reason": "no_eligibility_matching_event_or_criteria_bound",
                        "consumption_path": consumption_path,
                        "consumer_capability": consumer_capability,
                        "downstream_purpose": purpose,
                        "artifact_ref": artifact_ref,
                        "through_event": through_event,
                        "criteria_sha256": criteria_sha256,
                        "eligibility_status": "INELIGIBLE_UNASSESSED",
                    },
                )
        if is_governed_port and not _is_historical_cold_replay(conn, run_id):
            if slice_parent or _assessment_expected(conn, run_id, art, purpose):
                raise ConsumptionEligibilityBlocked("No current assessment covers this publication", details={
                    "reason": "publication_unassessed", "artifact_ref": artifact_ref,
                    "consumption_path": consumption_path, "consumer_capability": consumer_capability,
                    "downstream_purpose": purpose, "eligibility_status": "INELIGIBLE_UNASSESSED"})
            prod_base, prod_ver = _artifact_producer_info(conn, art)
            from_non_sci = bool(prod_base and prod_base.lower() in NON_STRUCTURAL_PRODUCERS)
            is_unverified_attachment = (art_kind in _UNVERIFIED_ATTACHMENT_KINDS) or from_non_sci
            prod_is_governed_sci = bool(
                prod_ver and governed_structural_method(conn, prod_ver)
            )
            if is_unverified_attachment:
                raise ConsumptionEligibilityBlocked(
                    f"Governed structural port on {consumer_capability} refused unverified attachment {artifact_ref} "
                    f"(kind={art_kind!r}, producer={prod_ver or art['origin']!r}); formal structural evidence requires "
                    f"verified provenance and scientific eligibility receipt.",
                    details={
                        "reason": "unverified_attachment_on_governed_port",
                        "consumption_path": consumption_path,
                        "consumer_capability": consumer_capability,
                        "downstream_purpose": purpose,
                        "artifact_ref": artifact_ref,
                        "eligibility_status": "INELIGIBLE_UNASSESSED",
                    },
                )
            if art["origin"] == "JOB_OUTPUT" and (is_cohort or is_struct_file) and prod_is_governed_sci:
                raise ConsumptionEligibilityBlocked(
                    f"Governed structural port on {consumer_capability} refused {artifact_ref} from {prod_ver}: "
                    f"zero verified eligibility records exist for purpose={purpose}.",
                    details={
                        "reason": "missing_scientific_eligibility_receipt",
                        "consumption_path": consumption_path,
                        "consumer_capability": consumer_capability,
                        "downstream_purpose": purpose,
                        "artifact_ref": artifact_ref,
                        "producer_capability": prod_ver,
                        "eligibility_status": "INELIGIBLE_UNASSESSED",
                    },
                )
        return {"eligible": True, "purpose": purpose, "checked": False}

    if is_cohort and not member_id:
        if all(r["eligibility_status"] == NATIVE_EMPTY_STATUS for r in rows):
            details = {
                "reason": "native_empty_cohort",
                "empty_set_kind": NATIVE_EMPTY_STATUS,
                "consumption_path": consumption_path,
                "consumer_capability": consumer_capability,
                "downstream_purpose": purpose,
                "artifact_ref": artifact_ref,
                "upstream_node_id": upstream_node_id,
                "output_name": output_name,
                "eligible_count": 0,
                "blocked_count": 0,
                "eligibility_status": NATIVE_EMPTY_STATUS,
            }
            msg = f"Upstream cohort {artifact_ref} is a confirmed native empty cohort (0 candidates)"
            if upstream_node_id:
                raise UpstreamEmptySkip(msg, details=details)
            raise ConsumptionEligibilityBlocked(msg, details=details)

        eligible_members = [r for r in rows if _status_allows_purpose(r["eligibility_status"], purpose)]
        blocked_members = [r for r in rows if not _status_allows_purpose(r["eligibility_status"], purpose)]

        # Strict intersection between the full cohort candidates list and verified ELIGIBLE
        # `(member_id, structure_sha256)` pairs: even if a rejected/unverified member B has NO
        # coordinate file and NO eligibility row at all, formal downstream MUST slice to A only!
        eligible_by_pair = _members_by_pair(eligible_members)
        blocked_pair_set: set[tuple[str, str]] = {
            (str(r["member_id"]), str(r["structure_sha256"]).lower()) for r in blocked_members
        }
        blocked_mids: set[str] = {str(r["member_id"]) for r in blocked_members}
        blocked_entries: list[dict[str, Any]] = [
            {
                "member_id": r["member_id"],
                "structure_sha256": r["structure_sha256"],
                "eligibility_status": r["eligibility_status"],
                "reason": r["reason"],
                "receipt_artifact_ref": r.get("receipt_artifact_ref"),
            }
            for r in blocked_members
        ]
        cohort_doc = _read_cohort_doc_safe(conn, art)
        cohort_sha_low = str(art["sha256"] or "").lower()
        selected = []
        unverified_missing_members: list[dict[str, Any]] = []
        cohort_candidates = (
            cohort_doc.get("candidates")
            if isinstance(cohort_doc, dict) and isinstance(cohort_doc.get("candidates"), list)
            else None
        )
        if cohort_candidates is not None and len(cohort_candidates) > 0:
            # The outer file digest cannot stand in for a missing structural member.
            prod_base, prod_ver = _artifact_producer_info(conn, art)
            is_sequence_only_producer = bool(
                (prod_base and prod_base.lower() in SEQUENCE_ONLY_PRODUCERS)
                or (
                    isinstance(cohort_doc, Mapping)
                    and str(cohort_doc.get("eval_role") or "").strip().lower() == "sequence_design"
                )
            )
            has_any_struct_member = any(
                isinstance(c, Mapping) and (
                    bool(_candidate_effective_structure_sha(c))
                    or (isinstance(c.get("structure"), Mapping) and bool(c["structure"]))
                )
                for c in cohort_candidates
            )
            has_any_struct_row = any(
                str(r.get("output_name") or "").lower().endswith((".cif", ".mmcif", ".pdb"))
                for r in rows
            )
            is_structural_cohort = has_any_struct_member or has_any_struct_row or (
                not is_sequence_only_producer
                and bool(prod_ver and governed_structural_method(conn, prod_ver))
            )
            seq_cohort_eligible_mids = {
                str(r["member_id"])
                for r in eligible_members
                if r.get("reason") == "verified_sequence_cohort_eligible"
                and (r.get("artifact_ref") == artifact_ref or r.get("cohort_artifact_ref") == artifact_ref
                     or (slice_parent and r.get("cohort_artifact_ref") == slice_parent)
                     or (not r.get("cohort_artifact_ref") and
                         str(r.get("output_name") or "").lower().endswith("candidate-cohort.json")))
            }

            total_declared_members = 0
            for idx, cand in enumerate(cohort_candidates):
                if not isinstance(cand, Mapping):
                    continue
                coord_members = iter_cohort_coordinate_members(cand)
                is_multi_member = len(coord_members) > 1 or any(mi is not None for mi, _ in coord_members)
                total_declared_members += len(coord_members)
                for m_idx, member in coord_members:
                    mid = str(
                        member.get("member_id")
                        or cand.get("member_id")
                        or cand.get("candidate_id")
                        or f"cand-{idx:03d}"
                    )
                    m_sha = _candidate_effective_structure_sha(member)
                    if not m_sha and m_idx is not None:
                        m_sha = _candidate_effective_structure_sha(cand)
                    m_lin = member.get("evaluation_lineage") if isinstance(member.get("evaluation_lineage"), Mapping) else {}
                    m_in_sha = str(m_lin.get("input_structure_sha256") or "").strip().lower()
                    m_verdict = str(((member.get("verdicts") or {}).get("overall_verdict")) or "").upper()
                    matched_sha: str | None = None
                    if m_verdict not in ("REJECTED", "CONTRADICTED"):
                        if m_sha:
                            if (mid, m_sha) in eligible_by_pair and (mid, m_sha) not in blocked_pair_set:
                                matched_sha = m_sha
                        elif not is_structural_cohort and m_idx is None:
                            if (
                                cohort_sha_low
                                and mid in seq_cohort_eligible_mids
                                and (mid, cohort_sha_low) in eligible_by_pair
                                and (mid, cohort_sha_low) not in blocked_pair_set
                            ):
                                matched_sha = cohort_sha_low
                            elif (
                                m_in_sha
                                and mid in seq_cohort_eligible_mids
                                and (mid, m_in_sha) in eligible_by_pair
                                and (mid, m_in_sha) not in blocked_pair_set
                            ):
                                matched_sha = m_in_sha
                    if matched_sha is not None:
                        sel = _selected_member(idx, mid, matched_sha, member, cohort_doc, eligible_by_pair)
                        if is_multi_member:
                            sel["member_index"] = m_idx
                        selected.append(sel)
                    else:
                        if mid not in blocked_mids and (mid, m_sha) not in blocked_pair_set:
                            if m_verdict in ("REJECTED", "CONTRADICTED"):
                                miss_reason = f"cohort_member_verdict={m_verdict}_missing_verified_eligibility"
                            elif is_structural_cohort and not m_sha:
                                miss_reason = "cohort_member_missing_structure_coordinates"
                            else:
                                miss_reason = "cohort_member_missing_verified_eligibility_or_coordinates"
                            unverified_missing_members.append({
                                "member_id": mid,
                                "structure_sha256": m_sha,
                                "eligibility_status": (
                                    "INELIGIBLE_CONTRADICTED" if m_verdict == "CONTRADICTED"
                                    else ("INELIGIBLE_REJECTED" if m_verdict == "REJECTED" else "INELIGIBLE_UNASSESSED")
                                ),
                                "reason": miss_reason,
                                "receipt_artifact_ref": None,
                            })
            all_excluded = blocked_entries + unverified_missing_members
            if selected:
                kept_pairs = [(m["member_id"], m["structure_sha256"]) for m in selected]
                needs_slicing = (len(kept_pairs) < total_declared_members) or bool(all_excluded)
                snap_digest = ids.sha256_of_obj({
                    "rows": [
                        (r["member_id"], r["structure_sha256"], r["eligibility_status"], r.get("receipt_sha256"))
                        for r in sorted(rows, key=lambda x: (x["member_id"], x["structure_sha256"]))
                    ],
                    "selected_members": selected,
                    "excluded": sorted((e["member_id"], e["structure_sha256"], e["eligibility_status"]) for e in all_excluded),
                })
                decision = {
                    "eligible": True,
                    "purpose": purpose,
                    "checked": True,
                    "is_cohort": True,
                    "mixed_cohort_requires_slicing": needs_slicing,
                    "eligibility_snapshot_digest": snap_digest,
                    "selected_members": selected,
                    "eligible_members": [m for m, _ in kept_pairs],
                    "eligible_structure_shas": [s for _, s in kept_pairs],
                    "eligible_member_pairs": [[m, s] for m, s in kept_pairs],
                    "blocked_members": all_excluded,
                }
                return _checked_slice(conn, run_id, art, decision, cohort_doc, through_event)
            # Zero cohort candidates survived the verified (member_id, structure_sha256) intersection!
            blocked_members = blocked_members + [
                {
                    "member_id": u["member_id"],
                    "structure_sha256": u["structure_sha256"],
                    "eligibility_status": u["eligibility_status"],
                    "reason": u["reason"],
                    "receipt_artifact_ref": None,
                }
                for u in unverified_missing_members
            ]
        elif eligible_members:
            snap_digest = ids.sha256_of_obj([
                (r["member_id"], r["structure_sha256"], r["eligibility_status"], r.get("receipt_sha256"))
                for r in sorted(rows, key=lambda x: (x["member_id"], x["structure_sha256"]))
            ])
            decision = {
                "eligible": True,
                "purpose": purpose,
                "checked": True,
                "is_cohort": True,
                "mixed_cohort_requires_slicing": len(blocked_members) > 0,
                "eligibility_snapshot_digest": snap_digest,
                "eligible_members": [r["member_id"] for r in eligible_members],
                "eligible_structure_shas": [r["structure_sha256"] for r in eligible_members],
                "eligible_member_pairs": [[r["member_id"], r["structure_sha256"]] for r in eligible_members],
                "blocked_members": blocked_entries,
            }
            return _checked_slice(conn, run_id, art, decision, cohort_doc, through_event)

        first = next((r for r in blocked_members if r["eligibility_status"] == "INELIGIBLE_CONTRADICTED"), blocked_members[0])
        all_confirmed_refuted = all(r["eligibility_status"] in REFUTATION_STATUSES for r in blocked_members)
        details = {
            "reason": (
                "upstream_zero_eligible"
                if (upstream_node_id and all_confirmed_refuted)
                else ("upstream_unassessed_incomplete" if not all_confirmed_refuted else "consumption_eligibility_blocked")
            ),
            "empty_set_kind": "ALL_MEMBERS_REJECTED" if all_confirmed_refuted else "INELIGIBLE_UNASSESSED",
            "consumption_path": consumption_path,
            "consumer_capability": consumer_capability,
            "downstream_purpose": purpose,
            "artifact_ref": artifact_ref,
            "upstream_node_id": upstream_node_id,
            "output_name": output_name,
            "eligible_count": 0,
            "blocked_count": len(blocked_members),
            "blocked_members": [
                {
                    "member_id": r["member_id"],
                    "structure_sha256": r["structure_sha256"],
                    "eligibility_status": r["eligibility_status"],
                    "reason": r["reason"],
                    "receipt_artifact_ref": r.get("receipt_artifact_ref"),
                }
                for r in blocked_members[:20]
            ],
            "eligibility_status": first["eligibility_status"],
            "blocking_reason": first["reason"],
            "receipt_artifact_ref": first.get("receipt_artifact_ref"),
        }
        msg = (
            f"Upstream artifact {artifact_ref} has 0 eligible passing candidates for {consumer_capability} "
            f"via {consumption_path} ({first['eligibility_status']}: {first['reason']})"
        )
        if upstream_node_id and all_confirmed_refuted:
            raise UpstreamEmptySkip(msg, details=details)
        raise ConsumptionEligibilityBlocked(msg, details=details)

    blocked = [r for r in rows if not _status_allows_purpose(r["eligibility_status"], purpose)]
    allowed = [r for r in rows if _status_allows_purpose(r["eligibility_status"], purpose)]
    if blocked and (
        any(r["eligibility_status"] in REFUTATION_STATUSES for r in blocked)
        or not allowed
    ):
        primary = next(
            (r for r in blocked if r["eligibility_status"] == "INELIGIBLE_CONTRADICTED"),
            next((r for r in blocked if r["eligibility_status"] == "INELIGIBLE_REJECTED"), blocked[0]),
        )
        sibling_eligible_count = 0
        all_siblings_confirmed_refuted = primary["eligibility_status"] in REFUTATION_STATUSES
        if primary.get("job_id"):
            sib_rows = _query_eligibility_rows(
                conn, run_id, job_id=primary["job_id"], purpose=purpose, through_event=through_event
            )
            sibling_eligible_count = sum(1 for r in sib_rows if _status_allows_purpose(r["eligibility_status"], purpose))
            if sib_rows:
                all_siblings_confirmed_refuted = all(
                    r["eligibility_status"] in REFUTATION_STATUSES or r["eligibility_status"] == NATIVE_EMPTY_STATUS
                    for r in sib_rows
                )
        details = {
            "reason": "consumption_eligibility_blocked",
            "consumption_path": consumption_path,
            "consumer_capability": consumer_capability,
            "downstream_purpose": purpose,
            "artifact_ref": artifact_ref,
            "upstream_node_id": upstream_node_id,
            "output_name": output_name or primary.get("output_name"),
            "member_id": primary["member_id"],
            "structure_sha256": primary["structure_sha256"],
            "eligibility_status": primary["eligibility_status"],
            "blocking_reason": primary["reason"],
            "receipt_artifact_ref": primary.get("receipt_artifact_ref"),
            "receipt_sha256": primary.get("receipt_sha256"),
            "upstream_zero_eligible": sibling_eligible_count == 0 and all_siblings_confirmed_refuted,
        }
        msg = (
            f"Downstream consumption blocked via {consumption_path}: candidate {primary['member_id']} "
            f"(sha256={primary['structure_sha256'][:12]}...) is {primary['eligibility_status']} "
            f"for {purpose} ({primary['reason']})"
        )
        if (
            upstream_node_id
            and sibling_eligible_count == 0
            and all_siblings_confirmed_refuted
            and consumption_path in ("named_port", "default_result_ref", "sibling_job_output")
        ):
            details["reason"] = "upstream_zero_eligible"
            raise UpstreamEmptySkip(msg, details=details)
        raise ConsumptionEligibilityBlocked(msg, details=details)

    return {
        "eligible": True,
        "purpose": purpose,
        "checked": True,
        "member_ids": [r["member_id"] for r in allowed],
    }


def _settled_outputs(items):
    """Only a unique historical path may supplement a published output name."""
    names, paths = {}, {}
    for item in items:
        ref = item["artifact_ref"]
        names.setdefault(item["name"] or ref, {})[ref] = dict(item)
        if item["rel_path"]:
            paths.setdefault(item["rel_path"], {})[ref] = dict(item)
    return {name: next(iter(candidates.values())) for name, candidates in (paths | names).items()
            if len(candidates) == 1}


def _settled_member_groups(conn, run_id, parent_ref, row):
    """Recover the original selectors and the output list of this exact settlement."""
    from .v62_sources import permits_evidence_io
    summary = conn.execute("""SELECT summary_json FROM p0_sci_verification_receipts
        WHERE run_id=? AND job_id=? AND receipt_sha256=? AND receipt_artifact_ref IS ?""",
        (run_id, row["job_id"], row["receipt_sha256"], row["receipt_artifact_ref"])).fetchone()
    facts = json.loads(summary[0]) if summary else {}
    if facts.get("settlement_event_id") == row["settlement_event_id"] and "member_sources" in facts:
        return facts["member_sources"]
    if (not permits_evidence_io(conn) or not row["receipt_artifact_ref"] or not row["receipt_sha256"]):
        return []
    receipt = _read_cohort_doc_safe(conn, {"artifact_ref": row["receipt_artifact_ref"], "sha256": row["receipt_sha256"]})
    if not receipt:
        return []
    settled = conn.execute("""SELECT json_extract(payload_json,'$.outputs') FROM events
        WHERE event_id=? AND run_id=? AND subject_kind='job' AND subject_id=? AND kind='job.transition'
        AND new_state='SUCCEEDED' AND json_type(payload_json,'$.outputs')='array'""",
        (row["settlement_event_id"], run_id, row["job_id"])).fetchone()
    outputs = {}
    if settled:
        items = conn.execute("""SELECT a.artifact_ref,a.sha256,a.rel_path,json_extract(a.provenance_json,'$.output_name') AS name
            FROM json_each(?) item LEFT JOIN artifacts a ON a.artifact_ref=item.value AND a.run_id=?
            AND a.job_id=? AND a.published=1""", (settled[0], run_id, row["job_id"])).fetchall()
        if all(item["artifact_ref"] for item in items):
            outputs = _settled_outputs(items)
    _, sources = _resolve_receipt_members(conn, run_id, receipt, outputs, parent_ref)
    return sources


def _members_by_pair(rows):
    pairs = {}
    for row in rows:
        pairs.setdefault((row["member_id"], row["structure_sha256"].lower()), []).append(row)
    return pairs


def _selected_member(index, mid, sha, candidate, doc, eligible):
    criteria = _member_criteria(candidate, doc)
    structure = candidate.get("structure")
    receipts = []
    for row in eligible.get((mid, sha), ()):
        if criteria and row.get("criteria_sha256") != criteria:
            continue
        receipt = {k: row.get(k) for k in ("job_id", "cohort_artifact_ref", "receipt_artifact_ref",
                                            "receipt_sha256", "settlement_event_id", "criteria_sha256")}
        receipt["downstream_purpose"] = row.get("receipt_purpose", row["downstream_purpose"])
        receipts.append(receipt)
    return {"index": index, "member_id": mid, "structure_sha256": sha, "criteria_sha256": criteria,
            "artifact_ref": structure.get("artifact_ref") if isinstance(structure, Mapping) else None,
            "receipts": receipts}


def _slice_member_groups(conn, run_id, parent, selected, created):
    """Resolve the bindings of the selected receipts; never select eligibility rows a second time."""
    receipts = {}
    groups = []
    for member in selected:
        mid, sha, explicit = member["member_id"], member["structure_sha256"], member["artifact_ref"]
        if explicit:
            matched = conn.execute("""SELECT 1 FROM events WHERE run_id=? AND kind='artifact.published'
                AND subject_id=? AND event_id<=? AND json_extract(payload_json,'$.sha256')=?""",
                (run_id, explicit, created, sha)).fetchone()
            groups.append([explicit] if matched else [])
            continue
        alternatives = []
        for row in member["receipts"]:
            source_cohort = row["cohort_artifact_ref"] or parent
            key = (source_cohort, row["job_id"], row["receipt_artifact_ref"], row["receipt_sha256"], row["settlement_event_id"])
            if key not in receipts:
                proofs = _settled_member_groups(conn, run_id, source_cohort, row)
                receipts[key] = {(g["member_id"], g["sha256"], g["criteria"], g["purpose"]): g["refs"] for g in proofs}
            alternatives.append(receipts[key].get((mid, sha, row["criteria_sha256"] or "", row["downstream_purpose"]), []))
        groups.append(sorted({r for alt in alternatives for r in alt}) if all(alternatives) else [])
    return groups or [[]]


def _slice_origin(groups):
    return {"member_artifact_refs": sorted({group[0] for group in groups if len(group) == 1}),
            "member_source_groups": [group for group in groups if len(group) != 1]}


def archived_slice_origin(conn, run_id, ref, sha, provenance, created, *, prepare=False):
    """Rebuild the immutable member origin; evaluate withdrawals individually at the query cursor."""
    from .v62_sources import permits_evidence_io
    from ..artifacts import ArtifactService
    from ..artifacts.service import STAGING_DIRNAME
    from ..jobs.runner import read_json
    from ..native_release import write_native_bytes
    assets = ArtifactService(conn)
    cache_key = ids.sha256_of_obj(["selected-receipts/1", ref, sha, provenance, created])
    cache = assets.root / STAGING_DIRNAME / run_id / "filtered_views" / ("origin-" + cache_key + ".json")
    cached = read_json(str(cache))
    if cached is not None:
        return cached
    origin = _slice_origin([[]])
    if permits_evidence_io(conn) and _has_table(conn, "p0_consumption_eligibility_log"):
        doc = _read_cohort_doc_safe(conn, {"artifact_ref": ref, "sha256": sha}) or {}
        parent, purpose = provenance["parent_cohort_artifact_ref"], provenance.get("downstream_purpose")
        rows = _query_eligibility_rows(conn, run_id, artifact_ref=parent, purpose=purpose, through_event=created)
        eligible = _members_by_pair(r for r in rows if _status_allows_purpose(r["eligibility_status"], purpose))
        selected = []
        for index, candidate in enumerate(doc.get("candidates", ())):
            if not isinstance(candidate, Mapping):
                return origin
            for m_idx, member in iter_cohort_coordinate_members(candidate):
                mid = member.get("member_id") or candidate.get("member_id") or candidate.get("candidate_id") or f"cand-{index:03d}"
                member_sha = (
                    _candidate_effective_structure_sha(member)
                    or (_candidate_effective_structure_sha(candidate) if m_idx is not None else "")
                    or provenance["parent_cohort_sha256"]
                )
                selected.append(_selected_member(index, mid, member_sha, member, doc, eligible))
        origin = _slice_origin(_slice_member_groups(conn, run_id, parent, selected, created))
        if prepare and (origin["member_artifact_refs"] or any(origin["member_source_groups"])):
            cache.parent.mkdir(parents=True, exist_ok=True)
            write_native_bytes(cache, ids.canonical_json(origin).encode())
    return origin


def _member_criteria(candidate, doc):
    lineage = candidate.get("evaluation_lineage") or {}
    return str(lineage.get("evaluation_criteria_sha256") or candidate.get("criteria_sha256")
               or doc.get("evaluation_criteria_sha256") or "")


def _require_current_slice(conn, run_id, ref, cursor=None, *, prepare=False):
    """A cached instance follows the same sources as the first publication, including subsequent withdrawals."""
    from . import v62_sources, v621_policy
    query = v62_sources.EvidenceQuery(conn, run_id, v62_sources.head_seq(conn) if cursor is None else cursor,
                                      v621_policy.pinned(conn, run_id), "LEAD")
    query.prepare_slice_origins = prepare
    custody = query.source(ref)
    if custody.reason_code == "SOURCE_RETRACTED":
        raise ConsumptionEligibilityBlocked(f"Source withdrawn for filtered cohort {ref}",
            details={"artifact_ref": ref, "reason": custody.reason_code, "provenance_basis": custody.provenance_basis})
    return ref


# A projection policy is part of a materialized view's identity, even if the
# eligibility rows are unchanged. Older artifacts stay readable by their refs.
SLICE_PROJECTOR = "selected-members/2"
SLICE_CONTRACT = {"schema": "gx.filtered_cohort_view/1", "selection": "whole_rows_in_gate_order",
                  "denominators": ["evaluated", "passed", "filtered_out_ineligible", "source_total_candidates"]}


def slice_identity(decision):
    return {"projector_version": SLICE_PROJECTOR,
            "representation_contract_digest": ids.sha256_of_obj(SLICE_CONTRACT),
            "selection_digest": ids.sha256_of_obj(decision.get("selected_members", [])),
            "eligibility_snapshot_digest": decision["eligibility_snapshot_digest"]}


def _slice_locations(assets, run_id, ref, purpose, decision):
    namespace = f"{run_id}/filtered_views"
    key = ids.sha256_of_obj([ref, purpose, slice_identity(decision)])
    return namespace, assets.staging_root() / namespace / ("prepared-" + key)


def _published_slice(conn, run_id, artifact_ref, purpose, decision):
    scope = slice_identity(decision)
    row = conn.execute("""SELECT a.artifact_ref FROM artifacts a JOIN artifacts parent
        ON parent.artifact_ref=json_extract(a.provenance_json,'$.parent_cohort_artifact_ref')
        AND parent.run_id=a.run_id AND parent.sha256=json_extract(a.provenance_json,'$.parent_cohort_sha256')
        WHERE a.run_id=? AND a.put_by='gx_consumption_gate'
        AND a.published=1 AND a.namespace=? AND parent.artifact_ref=?
        AND json_extract(a.provenance_json,'$.eligibility_snapshot_digest')=?
        AND json_extract(a.provenance_json,'$.downstream_purpose')=?
        AND json_extract(a.provenance_json,'$.projector_version')=?
        AND json_extract(a.provenance_json,'$.representation_contract_digest')=?
        AND json_extract(a.provenance_json,'$.selection_digest')=?""",
        (run_id, f"{run_id}/filtered_views", artifact_ref, scope["eligibility_snapshot_digest"], purpose,
         scope["projector_version"], scope["representation_contract_digest"], scope["selection_digest"])).fetchone()
    return row[0] if row else None


def _checked_slice(conn, run_id, art, decision, document, through_event):
    """Seal a reopenable preflight in private staging. The gate reply remains a plain dictionary."""
    from ..artifacts import ArtifactService
    from ..persistence import store
    if (decision["mixed_cohort_requires_slicing"] and through_event is None and not conn.in_transaction and
            isinstance(conn, store.WritableConnection) and not conn.execute("PRAGMA query_only").fetchone()[0]):
        assets = ArtifactService(conn)
        ref, purpose = art["artifact_ref"], decision["purpose"]
        _, folder = _slice_locations(assets, run_id, ref, purpose, decision)
        if existing := _published_slice(conn, run_id, ref, purpose, decision):
            _require_current_slice(conn, run_id, existing, prepare=True)
            if folder.is_dir():
                shutil.rmtree(folder, ignore_errors=True)
        elif not folder.is_dir():
            _prepare_slice(conn, assets, run_id, ref, decision, purpose, art, document, folder)
    return decision


_CANDIDATE_SHARED_KEYS = (
    "candidate_id",
    "chemistry",
    "eval_role",
    "sequence",
    "length",
    "canonical_entity_key",
    "binder_chain",
    "designed_chains",
    "fixed_positions_in_designed_chain",
    "chain_mapping",
    "closure_endpoints",
    "source_sequence_id",
    "origin_kind",
    "lineage_chain",
    "provenance_routes",
)


def _prepare_slice(conn, assets, run_id, artifact_ref, gate_result, eff_purpose, meta, doc, folder):
    from ..artifacts.service import sync_directory_chain
    from ..jobs.runner import write_json_atomic
    if not isinstance(doc, dict) or not isinstance(doc.get("candidates"), list):
        return False
    parent_sha = meta["sha256"]
    selected = gate_result.get("selected_members") or []
    by_cand_idx: dict[int, list[dict[str, Any]]] = {}
    for m in selected:
        by_cand_idx.setdefault(m["index"], []).append(m)
    kept: list[Any] = []
    removed_ids: list[str] = []
    kept_member_keys: set[tuple[int, int | None]] = set()
    for c_idx, sels in by_cand_idx.items():
        orig_cand = doc["candidates"][c_idx]
        if isinstance(orig_cand, Mapping) and isinstance(orig_cand.get("conformer_members"), list) and orig_cand["conformer_members"]:
            kept_parent = any("member_index" not in s or s["member_index"] is None for s in sels)
            kept_m_indices = sorted({s["member_index"] for s in sels if isinstance(s.get("member_index"), int)})
            if kept_parent:
                kept_member_keys.add((c_idx, None))
            for mi in kept_m_indices:
                kept_member_keys.add((c_idx, mi))

            # Collect each evaluation_id's single reading payload once across the original candidate
            # so every surviving evaluation preserves its own unique reading (even if only a format
            # alias survives) and never inherits readings from an eliminated evaluation.
            eval_readings: dict[str, dict[str, Any]] = {}
            orig_eval_id = orig_cand.get("evaluation_id")
            if isinstance(orig_eval_id, str) and orig_eval_id:
                top_read: dict[str, Any] = {}
                if isinstance(orig_cand.get("scores"), list):
                    top_read["scores"] = copy.deepcopy(orig_cand["scores"])
                if isinstance(orig_cand.get("raw_measurements"), Mapping):
                    top_read["raw_measurements"] = copy.deepcopy(dict(orig_cand["raw_measurements"]))
                if top_read:
                    eval_readings[orig_eval_id] = top_read
            for m in orig_cand["conformer_members"]:
                if not isinstance(m, Mapping):
                    continue
                mev = m.get("evaluation_id")
                if not (isinstance(mev, str) and mev):
                    continue
                bucket = eval_readings.setdefault(mev, {})
                if "scores" not in bucket and isinstance(m.get("scores"), list):
                    bucket["scores"] = copy.deepcopy(m["scores"])
                if "raw_measurements" not in bucket and isinstance(m.get("raw_measurements"), Mapping):
                    bucket["raw_measurements"] = copy.deepcopy(dict(m["raw_measurements"]))
            eval_readings = {k: v for k, v in eval_readings.items() if v}

            if kept_parent and not kept_m_indices:
                new_cand = copy.deepcopy(dict(orig_cand))
                new_cand.pop("conformer_members", None)
            else:
                kept_members = [copy.deepcopy(dict(orig_cand["conformer_members"][mi])) for mi in kept_m_indices]
                orig_mid = str(orig_cand.get("member_id") or orig_cand.get("candidate_id") or f"cand-{c_idx:03d}")
                orig_sha = _candidate_effective_structure_sha(orig_cand)
                orig_still_present = kept_parent or any(
                    str(m.get("member_id") or orig_cand.get("member_id") or orig_cand.get("candidate_id") or f"cand-{c_idx:03d}") == orig_mid
                    and (_candidate_effective_structure_sha(m) or orig_sha) == orig_sha
                    for m in kept_members
                )
                if orig_still_present:
                    new_cand = copy.deepcopy(dict(orig_cand))
                else:
                    # Original representative was eliminated: select the first surviving member in
                    # original manifest order and rebuild top-level strictly from candidate-level
                    # shared fields + rep's own file/verdict fields + rep's evaluation_id readings.
                    rep = kept_members[0]
                    new_cand = {k: copy.deepcopy(orig_cand[k]) for k in _CANDIDATE_SHARED_KEYS if k in orig_cand}
                    for k, v in rep.items():
                        if k != "conformer_structure_sha256":
                            new_cand[k] = copy.deepcopy(v)
                    rep_ev = rep.get("evaluation_id")
                    if isinstance(rep_ev, str) and rep_ev in eval_readings:
                        for rk, rv in eval_readings[rep_ev].items():
                            if rk not in new_cand:
                                new_cand[rk] = copy.deepcopy(rv)

                # Enforce single reading per surviving evaluation_id across top-level + conformer_members:
                # prevents double-counting format aliases AND rescues readings when only an alias survives.
                top_eval_id = new_cand.get("evaluation_id")
                placed_evals: set[str] = {top_eval_id} if (isinstance(top_eval_id, str) and top_eval_id) else set()
                for m in kept_members:
                    mev = m.get("evaluation_id")
                    if not (isinstance(mev, str) and mev):
                        continue
                    if mev in placed_evals:
                        m.pop("raw_measurements", None)
                        m.pop("scores", None)
                    else:
                        placed_evals.add(mev)
                        if mev in eval_readings:
                            for rk, rv in eval_readings[mev].items():
                                if rk not in m:
                                    m[rk] = copy.deepcopy(rv)
                new_cand["conformer_members"] = kept_members
            kept.append(new_cand)
        else:
            kept_member_keys.add((c_idx, None))
            kept.append(orig_cand)

    for i, c in enumerate(doc["candidates"]):
        if not isinstance(c, Mapping):
            continue
        for mi, member in iter_cohort_coordinate_members(c):
            if (i, mi) not in kept_member_keys:
                removed_ids.append(
                    str(member.get("member_id") or c.get("member_id") or c.get("candidate_id") or f"cand-{i:03d}")
                )
    if not kept:
        raise ConsumptionEligibilityBlocked(
            f"Physical cohort slicing of {artifact_ref} left 0 eligible members after excluding {removed_ids}",
            details={
                "reason": "consumption_eligibility_blocked",
                "artifact_ref": artifact_ref,
                "excluded_member_ids": removed_ids,
                "eligibility_status": "INELIGIBLE_REJECTED",
            },
        )

    sliced = dict(doc)
    sliced["candidates"] = kept
    sliced["denominators"] = {
        **(doc.get("denominators") if isinstance(doc.get("denominators"), dict) else {}),
        "evaluated": len(kept),
        "passed": len(kept),
        "filtered_out_ineligible": len(removed_ids),
        "source_total_candidates": len(doc["candidates"]),
    }
    sliced["slice_provenance"] = {
        "schema": "gx.filtered_cohort_view/1",
        "parent_cohort_artifact_ref": artifact_ref,
        "parent_cohort_sha256": parent_sha,
        "downstream_purpose": eff_purpose,
        **slice_identity(gate_result),
        "filter_mask": {
            "eligible_member_ids": sorted({m["member_id"] for m in selected}),
            "excluded_member_ids": sorted(removed_ids),
            "excluded_members": gate_result["blocked_members"],
        },
    }
    payload_bytes = ids.canonical_json(sliced).encode("utf-8")
    digest = hashlib.sha256(payload_bytes).hexdigest()
    prepared = assets.stage_bytes(namespace=f"{run_id}/filtered_views", rel_path=f"cohort-slice-{digest}.json",
        kind="gx_candidate_cohort", run_id=run_id, media_type="application/json", data=payload_bytes,
        expected_sha256=digest, actor="gx_consumption_gate")
    try:
        # The same verified stage can be adopted by another connection/process after a replay or rollback.
        # Reuse the member_entity_sha256 settled in `p0_consumption_eligibility_log` for each kept member
        # so slicing always agrees with settlement (including nucleic-acid linear/cyclic identities and
        # structural cohorts whose settled entity is intentionally None). Fall back only when no log row exists.
        from adapters.scientific.method_contracts import member_entity_digest
        settled_entities: list[str | None] = []
        has_log_entity = _has_table(conn, "p0_consumption_eligibility_log") and "member_entity_sha256" in {
            r[1] for r in conn.execute("PRAGMA table_info(p0_consumption_eligibility_log)")
        }
        for sel in selected:
            cand = doc["candidates"][sel["index"]]
            resolved_entity = None
            found_row = False
            if has_log_entity:
                row_ent = conn.execute(
                    """SELECT member_entity_sha256 FROM p0_consumption_eligibility_log
                       WHERE run_id=? AND downstream_purpose=? AND member_id=?
                         AND structure_sha256=? AND criteria_sha256=?
                         AND (cohort_artifact_ref=? OR artifact_ref=?)
                       ORDER BY settlement_event_id DESC, log_id DESC LIMIT 1""",
                    (
                        run_id, eff_purpose, sel["member_id"], sel["structure_sha256"],
                        sel["criteria_sha256"], artifact_ref, artifact_ref,
                    ),
                ).fetchone()
                if row_ent is not None:
                    found_row = True
                    resolved_entity = row_ent[0]
            if not found_row and isinstance(cand, Mapping):
                resolved_entity = member_entity_digest(cand)
            settled_entities.append(resolved_entity)
        write_json_atomic(str(prepared.staging_dir / "plan.json"), {
            "sha256": digest, "bytes": prepared.bytes, "job": meta["job_id"], "selected_members": selected,
            "selected_entities": settled_entities,
            "member_source_groups": _slice_member_groups(conn, run_id, artifact_ref, selected,
                                                         conn.execute("SELECT max(event_id) FROM events").fetchone()[0]),
            "parent_sha": parent_sha})
        sync_directory_chain(prepared.staging_dir, prepared.staging_dir)
        try:
            prepared.staging_dir.rename(folder)
        except OSError as exc:
            if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise
        sync_directory_chain(folder.parent, assets.staging_root())
    finally:
        assets.cleanup_prepared([prepared])
    return True


def materialize_filtered_cohort_if_needed(conn, run_id, artifact_ref, gate_result, *, purpose=None):
    """Adopt the preflight without rereading or rewriting a cohort while holding SQLite's writer."""
    from ..artifacts import ArtifactService, PreparedPublication
    from ..persistence import store
    purpose = str(purpose or gate_result.get("purpose") or PURPOSE_GENERAL)
    if not gate_result.get("mixed_cohort_requires_slicing") or purpose in (PURPOSE_AUDIT_READONLY, PURPOSE_DIAGNOSTIC):
        return artifact_ref
    assets = ArtifactService(conn)
    namespace, folder = _slice_locations(assets, run_id, artifact_ref, purpose, gate_result)
    if not folder.is_dir():
        existing = _published_slice(conn, run_id, artifact_ref, purpose, gate_result)
        if existing:
            return _require_current_slice(conn, run_id, existing)
        # Rebuild an evicted/unprepared legacy reply from current, verified member receipts.
        # Only the host's decision may populate staging, including after a process restart.
        gate_result = check_artifact_consumable(conn, run_id, artifact_ref, consumer_capability="",
            consumption_path="direct_artifact_ref", explicit_purpose=purpose)
        if not gate_result.get("mixed_cohort_requires_slicing"):
            return artifact_ref
        namespace, folder = _slice_locations(assets, run_id, artifact_ref, purpose, gate_result)
        if not folder.is_dir():
            existing = _published_slice(conn, run_id, artifact_ref, purpose, gate_result)
            if existing:
                return _require_current_slice(conn, run_id, existing)
            meta = assets.describe(artifact_ref)
            if not _prepare_slice(conn, assets, run_id, artifact_ref, gate_result, purpose, meta,
                                  assets.read_json(artifact_ref), folder):
                return artifact_ref
    with store.transaction(conn, transaction_owner="ConsumptionGate", operation="publish_slice", run_id=run_id):
        existing = _published_slice(conn, run_id, artifact_ref, purpose, gate_result)
        if existing:
            return _require_current_slice(conn, run_id, existing)
        plan = json.loads((folder / "plan.json").read_text(encoding="utf-8"))
        if plan["selected_members"] != gate_result["selected_members"]:
            raise ConsumptionEligibilityBlocked("Prepared slice differs from the approved selection",
                details={"artifact_ref": artifact_ref, "reason": "slice_selection_changed"})
        digest = plan["sha256"]
        rel_path = f"cohort-slice-{digest}.json"
        scratch = assets.staging_dir(namespace)
        try:
            # A hard link is metadata-only. Keep the sealed stage for a concurrent adopter or rollback.
            local = scratch / rel_path
            os.link(folder / rel_path, local)
            prepared = PreparedPublication(namespace=namespace, rel_path=rel_path, kind="gx_candidate_cohort",
                staged_path=local, staging_dir=scratch, target=assets.resolve_path(namespace, rel_path),
                sha256=digest, bytes=plan["bytes"], media_type="application/json", run_id=run_id,
                actor="gx_consumption_gate", origin="BACKEND",
                provenance={"parent_cohort_artifact_ref": artifact_ref, "parent_cohort_sha256": plan["parent_sha"],
                            "downstream_purpose": purpose, **slice_identity(gate_result)},
                evidence_origin={"kind": "DERIVED_SAME_SOURCE", "parents": [artifact_ref],
                                 "selected_members": plan["selected_members"],
                                 **_slice_origin(plan["member_source_groups"])})
            # A raw outer transaction has no end callback. Its immutable inode is reusable,
            # and a rollback removes the artifact, custody event and membership rows together.
            managed = store.manages_transaction(conn)
            artifact = assets.install_prepared(prepared, cleanup_on_rollback=managed)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        _require_current_slice(conn, run_id, artifact.artifact_ref)
        if managed:
            store.on_transaction_end(conn, on_commit=lambda: shutil.rmtree(folder, ignore_errors=True))
        if not artifact.reused:
            ensure_tables(conn)
            seq = conn.execute("SELECT max(event_id) FROM events WHERE run_id=?", (run_id,)).fetchone()[0]
            # The slice is what a formal consumer reads, so its rows say what their members are, as the plan
            # read it from the members it kept. Without that, a consumer of the slice would again be told
            # about every design that shares the backbone these members are keyed by. A plan prepared before
            # this column read nothing, and leaves the rows as they were.
            entities = plan.get("selected_entities") or [None] * len(plan["selected_members"])
            conn.executemany("""INSERT INTO p0_consumption_eligibility_log(
                run_id, member_id, structure_sha256, criteria_sha256, downstream_purpose,
                job_id, artifact_ref, output_name, cohort_artifact_ref, eligibility_status, reason,
                missing_dimensions_json, verified_dimensions_json, receipt_artifact_ref, receipt_sha256,
                settlement_event_id, recorded_at, member_entity_sha256
                ) VALUES(?,?,?,?,?,?,?,?,?,'ELIGIBLE',?,'[]','[]',NULL,?,?,?,?)""",
                [(run_id, m["member_id"], m["structure_sha256"], m["criteria_sha256"], purpose,
                  plan["job"] or "filtered_slice", artifact.artifact_ref, artifact.rel_path, artifact.artifact_ref,
                  f"filtered_eligible_view_from:{artifact_ref}", gate_result["eligibility_snapshot_digest"],
                  seq, clock.now_iso(), entity)
                 for m, entity in zip(plan["selected_members"], entities)])
    return artifact.artifact_ref



def _current_receipt(conn, run_id, job_id):
    row = conn.execute("""SELECT receipt_sha256, overall_scientific_verdict, receipt_artifact_ref, recorded_at
        FROM p0_sci_verification_receipts WHERE job_id=? AND run_id=?""", (job_id, run_id)).fetchone()
    return tuple(row) if row else None


@dataclass(frozen=True)
class ReuseReceipt:
    run_id: str
    job_id: str
    row: tuple | None
    withdrawals: tuple = ()
    has_table: bool = True

    def matches(self, tx, run_id, job_id):
        from . import v62_sources
        if (run_id, job_id) != (self.run_id, self.job_id):
            return False
        if not self.has_table:
            return not _has_table(tx, "p0_sci_verification_receipts")
        return (self.row == _current_receipt(tx, run_id, job_id)
                and all(v62_sources.withdrawal_still_recorded(tx, *w) for w in self.withdrawals))


def _reuse_receipt(conn, run_id, source_node, capability):
    """Only an established withdrawal can lift a current job veto. It grants no positive credit."""
    job_id = source_node.get("job_id")
    if not job_id:
        return None
    if not _has_table(conn, "p0_sci_verification_receipts"):
        return ReuseReceipt(run_id, job_id, None, has_table=False)
    row = _current_receipt(conn, run_id, job_id)
    if not row or row[1] != "CONTRADICTED":
        return ReuseReceipt(run_id, job_id, row)
    digest, _, ref, _ = row
    if ref and _has_table(conn, "artifacts"):
        from . import v62_sources
        # Pin the reader's cursor and its lineage together, including undated legacy flags.
        with v62_sources.evidence_read(conn):
            if conn.execute("""SELECT 1 FROM artifacts WHERE artifact_ref=? AND sha256=?
                    AND run_id=? AND job_id=? AND published=1""", (ref, digest, run_id, job_id)).fetchone():
                reader = _receipt_reader(conn, run_id)
                if reader.source(ref).reason_code == "SOURCE_RETRACTED":
                    witnesses = reader.withdrawal_witnesses()
                    if witnesses:
                        return ReuseReceipt(run_id, job_id, row, witnesses)
    raise ConsumptionEligibilityBlocked(
        f"Job cache reuse blocked: cached job {job_id} was scientifically CONTRADICTED",
        details={"reason": "consumption_eligibility_blocked", "consumption_path": "job_cache_reuse",
                 "consumer_capability": capability, "source_job_id": job_id,
                 "source_node_id": source_node.get("node_id"), "eligibility_status": "INELIGIBLE_CONTRADICTED",
                 "receipt_artifact_ref": ref})


def check_cache_reuse_consumable(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    source_node: Mapping[str, Any],
    consumer_capability: str,
    input_refs: Sequence[str],
    bound_entries: Sequence[Mapping[str, Any]] = (),
    manifest_doc: Mapping[str, Any] | None = None,
    member_id: str | None = None,
) -> dict[str, Any]:
    """Path 4 gate: refuse job cache reuse (`exec_key` hit) if the cached result OR any bound
    input candidate is `INELIGIBLE_REJECTED` or `INELIGIBLE_CONTRADICTED`.
    """
    if manifest_doc is None:
        manifest_doc = registered_manifest(conn, consumer_capability)
    purpose = downstream_purpose_for_capability(consumer_capability, manifest_doc=manifest_doc)
    has_eligibility = _has_table(conn, "p0_consumption_eligibility") or _has_table(conn, "p0_consumption_eligibility_log")
    inputs = bound_entries or [{"role": None, "artifact_ref": ref} for ref in input_refs]
    for edge in inputs if has_eligibility else ():
        role, ref = edge["role"], edge["artifact_ref"]
        if isinstance(ref, str) and ref.startswith("gxa_"):
            check_artifact_consumable(
                conn,
                run_id,
                ref,
                consumer_capability=consumer_capability,
                consumption_path=edge.get("consumption_path", "job_cache_reuse"),
                upstream_node_id=edge.get("upstream_node_id"),
                member_id=member_id,
                output_name=role,
                manifest_doc=manifest_doc,
                # An edge that recorded the use of its port when it was bound is checked under that use.
                resolved_use=(edge["port_purpose"], edge["governed_port"]) if "port_purpose" in edge else None,
            )
    check_result = has_eligibility and purpose not in (PURPOSE_AUDIT_READONLY, PURPOSE_DIAGNOSTIC)
    res_ref = source_node.get("result_ref")
    if check_result and isinstance(res_ref, str) and res_ref.startswith("gxa_"):
        check_artifact_consumable(
            conn,
            run_id,
            res_ref,
            consumer_capability=consumer_capability,
            manifest_doc=manifest_doc,
            consumption_path="job_cache_reuse",
            member_id=member_id,
            # Returning a result replays its producing method. It does not
            # consume that output on a hypothetical unnamed structure port.
            resolved_use=(purpose, bool(governed_structural_method(conn, consumer_capability, manifest_doc))),
        )
    # Reading an original for audit and adopting the job as a successful result are distinct.
    receipt = _reuse_receipt(conn, run_id, source_node, consumer_capability)
    return {"eligible": True, "checked": check_result, "receipt_fence": receipt}
