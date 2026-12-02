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

import json
import sqlite3
from typing import Any, Mapping, Sequence

from ..domain import clock
from ..errors import DependencyUnmet

ELIGIBLE_STATUSES = frozenset({"ELIGIBLE", "BACKBONE_ONLY_ELIGIBLE"})
BLOCKED_STATUSES = frozenset({"INELIGIBLE_REJECTED", "INELIGIBLE_CONTRADICTED", "INELIGIBLE_UNASSESSED"})

PURPOSE_GENERAL = "general_downstream"
PURPOSE_BACKBONE = "backbone_downstream"
PURPOSE_AUDIT_READONLY = "audit_readonly"

_BACKBONE_CAPABILITY_PREFIXES = (
    "mpnn-sequence-design",
    "rosetta-macrocycle-bridge",
    "macrocycle-stage1-filter",
)

# Read-only / audit / freeze utilities that inspect metadata without claiming candidate promotion
_AUDIT_ONLY_CAPABILITIES = (
    "eval-macrocycle-profile-freeze",
    "macrocycle-target-prep",
)


class ConsumptionEligibilityBlocked(DependencyUnmet):
    """Raised when a downstream scientific consumer attempts to bind a rejected or CONTRADICTED candidate."""


class UpstreamEmptySkip(DependencyUnmet):
    """Raised when a pending downstream node depends on an upstream node whose eligible passing set is empty."""


def ensure_tables(conn: sqlite3.Connection) -> None:
    """Idempotently ensure Phase 1 eligibility & scientific receipt tables exist."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS p0_sci_verification_receipts (
            job_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            capability TEXT NOT NULL,
            receipt_artifact_ref TEXT,
            receipt_sha256 TEXT NOT NULL,
            overall_scientific_verdict TEXT NOT NULL,
            schema_valid INTEGER NOT NULL DEFAULT 1,
            chiral_inversion_count INTEGER NOT NULL DEFAULT 0,
            receptor_mutation_count INTEGER NOT NULL DEFAULT 0,
            operator_version TEXT NOT NULL,
            summary_json TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
        """
    )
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


def _has_table(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def downstream_purpose_for_capability(capability: str | None) -> str:
    """Map a downstream scientific capability to its required eligibility purpose."""
    cap_base = str(capability or "").split("@", 1)[0].strip().lower()
    if cap_base in _AUDIT_ONLY_CAPABILITIES:
        return PURPOSE_AUDIT_READONLY
    if any(cap_base.startswith(p) for p in _BACKBONE_CAPABILITY_PREFIXES):
        return PURPOSE_BACKBONE
    return PURPOSE_GENERAL


def _status_allows_purpose(status: str, purpose: str) -> bool:
    if purpose == PURPOSE_AUDIT_READONLY:
        return True
    if status == "ELIGIBLE":
        return True
    if status == "BACKBONE_ONLY_ELIGIBLE":
        return purpose == PURPOSE_BACKBONE
    return False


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
) -> None:
    """Atomically write the scientific verification receipt summary and per-candidate
    consumption eligibility rows inside `_settle`'s short SQLite write transaction.
    """
    ensure_tables(tx)
    now = clock.now_iso()
    layer3 = receipt_doc.get("layer3_coordinate_recomputation") or {}
    schema_val = receipt_doc.get("schema_validation") or {}
    summary = {
        "overall_scientific_verdict": receipt_doc.get("overall_scientific_verdict"),
        "schema_valid": bool(schema_val.get("valid", True)),
        "schema_errors_count": len(schema_val.get("errors") or ()),
        "chiral_inversion_count": int(layer3.get("total_chiral_inversions") or 0),
        "receptor_mutation_count": int(layer3.get("total_receptor_mutations") or 0),
        "origin_unplaced_sidechain_atoms": int(layer3.get("total_origin_unplaced_sidechain_atoms") or 0),
        "cross_interface_severe_clashes": int(layer3.get("total_cross_interface_severe_clashes") or 0),
        "eligible_member_count": sum(
            1
            for item in (receipt_doc.get("consumption_eligibility") or ())
            if item.get("downstream_purpose") == PURPOSE_GENERAL and item.get("eligibility_status") == "ELIGIBLE"
        ),
        "blocked_member_count": sum(
            1
            for item in (receipt_doc.get("consumption_eligibility") or ())
            if item.get("downstream_purpose") == PURPOSE_GENERAL and item.get("eligibility_status") in BLOCKED_STATUSES
        ),
    }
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
            str(receipt_doc.get("overall_scientific_verdict") or "UNASSESSED"),
            1 if schema_val.get("valid", True) else 0,
            int(layer3.get("total_chiral_inversions") or 0),
            int(layer3.get("total_receptor_mutations") or 0),
            str(receipt_doc.get("operator_version") or "gx_struct_math/1.0.0"),
            json.dumps(summary, sort_keys=True),
            now,
        ),
    )

    cohort_pub = published_by_name.get("candidate-cohort.json")
    cohort_ref = cohort_pub.get("artifact_ref") if isinstance(cohort_pub, Mapping) else None

    for entry in receipt_doc.get("consumption_eligibility") or ():
        member_id = str(entry.get("member_id") or "")
        struct_sha = str(entry.get("structure_sha256") or "")
        purpose = str(entry.get("downstream_purpose") or PURPOSE_GENERAL)
        if not member_id or not struct_sha:
            continue
        out_name = entry.get("output_name")
        pub_match = published_by_name.get(str(out_name)) if out_name else None
        art_ref = (pub_match.get("artifact_ref") if isinstance(pub_match, Mapping) else None) or entry.get("artifact_ref")
        # If no direct name match, match by exact published SHA-256
        if not art_ref:
            for pname, pinfo in published_by_name.items():
                if isinstance(pinfo, Mapping) and pinfo.get("sha256") == struct_sha:
                    art_ref = pinfo.get("artifact_ref")
                    out_name = out_name or pname
                    break
        tx.execute(
            """
            INSERT INTO p0_consumption_eligibility(
                run_id, member_id, structure_sha256, downstream_purpose,
                job_id, artifact_ref, output_name, cohort_artifact_ref,
                eligibility_status, reason, receipt_artifact_ref, receipt_sha256, recorded_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(run_id, member_id, structure_sha256, downstream_purpose) DO UPDATE SET
                job_id=excluded.job_id,
                artifact_ref=COALESCE(excluded.artifact_ref, p0_consumption_eligibility.artifact_ref),
                output_name=COALESCE(excluded.output_name, p0_consumption_eligibility.output_name),
                cohort_artifact_ref=COALESCE(excluded.cohort_artifact_ref, p0_consumption_eligibility.cohort_artifact_ref),
                eligibility_status=CASE
                    WHEN excluded.eligibility_status = 'INELIGIBLE_CONTRADICTED' THEN 'INELIGIBLE_CONTRADICTED'
                    WHEN p0_consumption_eligibility.eligibility_status = 'INELIGIBLE_CONTRADICTED' THEN 'INELIGIBLE_CONTRADICTED'
                    ELSE excluded.eligibility_status
                END,
                reason=excluded.reason,
                receipt_artifact_ref=excluded.receipt_artifact_ref,
                receipt_sha256=excluded.receipt_sha256,
                recorded_at=excluded.recorded_at
            """,
            (
                run_id,
                member_id,
                struct_sha,
                purpose,
                job_id,
                art_ref,
                out_name,
                cohort_ref,
                str(entry.get("eligibility_status") or "INELIGIBLE_UNASSESSED"),
                str(entry.get("reason") or "Recorded by scientific verification receipt"),
                receipt_artifact_ref,
                receipt_sha256,
                now,
            ),
        )


def _query_eligibility_rows(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    artifact_ref: str | None = None,
    structure_sha256: str | None = None,
    job_id: str | None = None,
    purpose: str = PURPOSE_GENERAL,
    member_id: str | None = None,
) -> list[dict[str, Any]]:
    if not _has_table(conn, "p0_consumption_eligibility"):
        return []
    rows: list[sqlite3.Row] = []
    if artifact_ref:
        rows = conn.execute(
            """
            SELECT * FROM p0_consumption_eligibility
            WHERE run_id=? AND downstream_purpose=? AND (artifact_ref=? OR cohort_artifact_ref=?)
            ORDER BY recorded_at DESC
            """,
            (run_id, purpose, artifact_ref, artifact_ref),
        ).fetchall()
    if not rows and structure_sha256:
        rows = conn.execute(
            """
            SELECT * FROM p0_consumption_eligibility
            WHERE run_id=? AND downstream_purpose=? AND structure_sha256=?
            ORDER BY recorded_at DESC
            """,
            (run_id, purpose, structure_sha256),
        ).fetchall()
    if not rows and job_id:
        rows = conn.execute(
            """
            SELECT * FROM p0_consumption_eligibility
            WHERE run_id=? AND downstream_purpose=? AND job_id=?
            ORDER BY recorded_at DESC
            """,
            (run_id, purpose, job_id),
        ).fetchall()
    out = [dict(r) for r in rows]
    if member_id:
        filtered = [r for r in out if r["member_id"] == member_id]
        if filtered:
            return filtered
    return out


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
) -> dict[str, Any]:
    """Verify whether `artifact_ref` is eligible for scientific consumption on `consumption_path`.

    - Never blocks read-only audit consumers.
    - Blocks rejected or CONTRADICTED structure artifacts on all 4 paths:
      `named_port`, `default_result_ref`, `direct_artifact_ref`, `job_cache_reuse`.
    - For cohort JSONs containing multiple members: allows healthy siblings to continue while
      raising `UpstreamEmptySkip` (or `ConsumptionEligibilityBlocked`) if 0 eligible members remain.
    """
    purpose = downstream_purpose_for_capability(consumer_capability)
    if purpose == PURPOSE_AUDIT_READONLY or not _has_table(conn, "p0_consumption_eligibility"):
        return {"eligible": True, "purpose": purpose, "checked": False}

    art = conn.execute(
        "SELECT artifact_ref, sha256, kind, job_id, rel_path FROM artifacts WHERE artifact_ref=? AND run_id=?",
        (artifact_ref, run_id),
    ).fetchone()
    if art is None:
        return {"eligible": True, "purpose": purpose, "checked": False}

    is_cohort = (art["kind"] == "gx_candidate_cohort") or str(art["rel_path"] or "").endswith("candidate-cohort.json")
    rows = _query_eligibility_rows(
        conn,
        run_id,
        artifact_ref=artifact_ref,
        structure_sha256=None if is_cohort else art["sha256"],
        job_id=art["job_id"] if is_cohort else None,
        purpose=purpose,
        member_id=member_id,
    )
    if not rows:
        # Also check by exact structure SHA-256 even if the file was copied/re-published under another artifact_ref
        if not is_cohort and art["sha256"]:
            rows = _query_eligibility_rows(
                conn,
                run_id,
                structure_sha256=art["sha256"],
                purpose=purpose,
                member_id=member_id,
            )
    if not rows:
        return {"eligible": True, "purpose": purpose, "checked": False}

    # For a cohort artifact: check if ANY member in the cohort is eligible (sibling independence!)
    if is_cohort and not member_id:
        eligible_members = [r for r in rows if _status_allows_purpose(r["eligibility_status"], purpose)]
        blocked_members = [r for r in rows if not _status_allows_purpose(r["eligibility_status"], purpose)]
        if eligible_members:
            return {
                "eligible": True,
                "purpose": purpose,
                "checked": True,
                "eligible_members": [r["member_id"] for r in eligible_members],
                "blocked_members": [
                    {
                        "member_id": r["member_id"],
                        "structure_sha256": r["structure_sha256"],
                        "eligibility_status": r["eligibility_status"],
                        "reason": r["reason"],
                    }
                    for r in blocked_members
                ],
            }
        # Zero eligible members in the entire upstream cohort!
        first = blocked_members[0]
        details = {
            "reason": "upstream_zero_eligible" if upstream_node_id else "consumption_eligibility_blocked",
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
                }
                for r in blocked_members[:20]
            ],
            "eligibility_status": first["eligibility_status"],
            "receipt_artifact_ref": first.get("receipt_artifact_ref"),
        }
        msg = (
            f"Upstream artifact {artifact_ref} has 0 eligible passing candidates for {consumer_capability} "
            f"via {consumption_path} ({first['eligibility_status']}: {first['reason']})"
        )
        if upstream_node_id:
            raise UpstreamEmptySkip(msg, details=details)
        raise ConsumptionEligibilityBlocked(msg, details=details)

    # Single structure artifact (or explicit member_id selection)
    # Any CONTRADICTED or REJECTED entry for this exact (member, sha256, purpose) hard-blocks it.
    blocked = [r for r in rows if not _status_allows_purpose(r["eligibility_status"], purpose)]
    allowed = [r for r in rows if _status_allows_purpose(r["eligibility_status"], purpose)]
    if blocked and (
        any(r["eligibility_status"] == "INELIGIBLE_CONTRADICTED" for r in blocked)
        or not allowed
    ):
        # Prefer CONTRADICTED as the primary blocking reason when present
        primary = next((r for r in blocked if r["eligibility_status"] == "INELIGIBLE_CONTRADICTED"), blocked[0])
        # Check if the upstream job had ANY healthy sibling member at all
        sibling_eligible_count = 0
        if primary.get("job_id"):
            sib_rows = _query_eligibility_rows(conn, run_id, job_id=primary["job_id"], purpose=purpose)
            sibling_eligible_count = sum(1 for r in sib_rows if _status_allows_purpose(r["eligibility_status"], purpose))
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
            "upstream_zero_eligible": sibling_eligible_count == 0,
        }
        msg = (
            f"Downstream consumption blocked via {consumption_path}: candidate {primary['member_id']} "
            f"(sha256={primary['structure_sha256'][:12]}...) is {primary['eligibility_status']} "
            f"for {purpose} ({primary['reason']})"
        )
        # If this is an upstream node dependency whose entire output set has 0 eligible passing candidates,
        # signal UpstreamEmptySkip so advance() can settle the dependent node as SKIPPED_UPSTREAM_EMPTY
        # rather than deadlocking in PENDING.
        if upstream_node_id and sibling_eligible_count == 0 and consumption_path in ("named_port", "default_result_ref"):
            details["reason"] = "upstream_zero_eligible"
            raise UpstreamEmptySkip(msg, details=details)
        raise ConsumptionEligibilityBlocked(msg, details=details)

    return {
        "eligible": True,
        "purpose": purpose,
        "checked": True,
        "member_ids": [r["member_id"] for r in allowed],
    }


def check_cache_reuse_consumable(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    source_node: Mapping[str, Any],
    consumer_capability: str,
    input_refs: Sequence[str],
    member_id: str | None = None,
) -> dict[str, Any]:
    """Path 4 gate: refuse job cache reuse (`exec_key` hit) if the cached result OR any bound
    input candidate is `INELIGIBLE_REJECTED` or `INELIGIBLE_CONTRADICTED`.
    """
    purpose = downstream_purpose_for_capability(consumer_capability)
    if purpose == PURPOSE_AUDIT_READONLY or not _has_table(conn, "p0_consumption_eligibility"):
        return {"eligible": True, "checked": False}
    for ref in input_refs:
        if isinstance(ref, str) and ref.startswith("gxa_"):
            check_artifact_consumable(
                conn,
                run_id,
                ref,
                consumer_capability=consumer_capability,
                consumption_path="job_cache_reuse",
                member_id=member_id,
            )
    res_ref = source_node.get("result_ref")
    if isinstance(res_ref, str) and res_ref.startswith("gxa_"):
        check_artifact_consumable(
            conn,
            run_id,
            res_ref,
            consumer_capability=consumer_capability,
            consumption_path="job_cache_reuse",
            member_id=member_id,
        )
    # Also check receipt verdict of source job itself
    src_job = source_node.get("job_id")
    if src_job and _has_table(conn, "p0_sci_verification_receipts"):
        rec = conn.execute(
            "SELECT overall_scientific_verdict, receipt_artifact_ref, summary_json FROM p0_sci_verification_receipts WHERE job_id=?",
            (src_job,),
        ).fetchone()
        if rec and rec["overall_scientific_verdict"] == "CONTRADICTED":
            raise ConsumptionEligibilityBlocked(
                f"Job cache reuse blocked: cached job {src_job} was scientifically CONTRADICTED",
                details={
                    "reason": "consumption_eligibility_blocked",
                    "consumption_path": "job_cache_reuse",
                    "consumer_capability": consumer_capability,
                    "source_job_id": src_job,
                    "source_node_id": source_node.get("node_id"),
                    "eligibility_status": "INELIGIBLE_CONTRADICTED",
                    "receipt_artifact_ref": rec["receipt_artifact_ref"],
                },
            )
    return {"eligible": True, "checked": True}
