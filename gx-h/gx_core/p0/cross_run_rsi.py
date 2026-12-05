"""Module 3: Dual-seat mid-run self-correction + site-separated closed-loop RSI with post-use outcome tracking.

Design invariants:
- Site experience store lives in its own SQLite DB (`site_rsi.db`), strictly separated from per-run
  execution graphs (`gx.db`) so sealed runs' graphs and settled budget ledgers are never mutated.
- Strict 5-tuple fault coalescing `(run_id, handoff_edge, input_origin, method_version, error_signature)`:
  identical `exit_code` alone NEVER coalesces distinct root causes.
- Anti-blind-pairing: temporal proximity between failure and success NEVER promotes an experience;
  explicit retry linkage (`p0_node_retry_links`) and verified locked-chain integrity are mandatory,
  otherwise records stay `pending_verification`.
- Per-seat bounded delivery: max 2 matching hints (0 matches -> 0 hints, zero clicks/ratings);
  offline experience store fails open cleanly with 0 hints and 0 overhead.
- Shadow -> Canary (tool/version/input_condition) -> Active rollout + instant single-experience
  narrowing or retraction (`retract_experience`).
- Post-use outcomes are automatically reconciled from existing run events (`source_run -> experience
  -> exposure -> dispatch/acceptance outcome`), with `telemetry_purpose` recorded on existing metrics.
"""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
from typing import Any, Mapping

from .. import metrics
from ..domain import clock, ids
from ..persistence import store
from . import fault_triage, upgrade_flags, version_routing

MAX_HINTS_PER_SEAT = 2
TELEMETRY_PURPOSE_EXTRACT = "rsi_extraction"
TELEMETRY_PURPOSE_REPLAY = "offline_replay"
TELEMETRY_PURPOSE_DIAG = "background_diagnosis"

EXPERIENCE_KINDS = ("ToolPrior", "TransformMacro")
EXPERIENCE_STATUSES = ("pending_verification", "shadow", "canary", "active", "narrowed", "retracted")
RECOVERY_KINDS = ("env_reprobe", "transient_retry", "verified_transform_macro")

_ERROR_SIGNATURES = (
    ("ambiguous_multi_chain_design_mapping", re.compile(
        r"ambiguous\s+multi[- ]chain\s+design\s+mapping|without\s+an\s+explicit\s+binder/design\s+chain", re.I
    )),
    ("missing_target_spec_schema", re.compile(r"unsupported\s+target_spec\s+schema|target_spec\s+must\s+declare", re.I)),
    ("receptor_chain_rewritten", re.compile(r"receptor\s+chain\s+(?:rewritten|mutated|modified)|fixed_receptor_violation", re.I)),
    ("mixed_coupled_enzyme_misattribution", re.compile(
        r"coupled[\s-]enzyme|mixed\s+(?:coupled\s+)?system|no\s+direct\s+single[- ]enzyme\s+evidence", re.I
    )),
    ("env_not_ready", re.compile(r"env_not_ready|missing\s+executable|module\s+not\s+found|no\s+module\s+named", re.I)),
    ("transient_network_or_io", re.compile(r"timed?\s*out|connection\s+reset|temporar(?:y|ily)\s+unavailable|503|429", re.I)),
)


# ---------------------------------------------------------------------------
# 1. Strict 5-tuple coalescing, pure engineering recovery & retry links
# ---------------------------------------------------------------------------

def ensure_run_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS p0_node_retry_links (
            node_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            retry_of_node_id TEXT NOT NULL,
            retry_of_job_id TEXT,
            recovery_kind TEXT NOT NULL,
            transform_macro_id TEXT,
            chain_integrity_verified INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )"""
    )
    conn.execute(
        """CREATE INDEX IF NOT EXISTS idx_p0_node_retry_links_run
        ON p0_node_retry_links(run_id, retry_of_node_id)"""
    )


def extract_error_signature(reason: str | None, stderr_text: str | None = None, failure_detail: Mapping[str, Any] | None = None) -> str:
    """Derive a structured root-cause signature; NEVER collapses distinct causes sharing only exit_code."""
    parts = [
        str((failure_detail or {}).get("error_signature") or ""),
        str((failure_detail or {}).get("reason_code") or ""),
        str(stderr_text or ""),
        str(reason or ""),
    ]
    blob = "\n".join(p for p in parts if p).strip()
    for sig, pat in _ERROR_SIGNATURES:
        if pat.search(blob):
            return sig
    # Strip generic exit-code boilerplate so distinct messages produce distinct hashes
    cleaned = re.sub(r"\b(?:exit[_ ]code|returncode)\s*[=:]?\s*\d+\b", "", blob, flags=re.I)
    for pat, repl in fault_triage._ID_PATTERNS:
        cleaned = pat.sub(repl, cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().lower()
    if not cleaned:
        return "unspecified_error"
    return "sig_" + ids.sha256_of_obj(cleaned[:240])[:16]


def compute_5tuple_coalescing_key(
    *,
    run_id: str,
    handoff_edge: str,
    input_origin: str,
    method_version: str,
    error_signature: str,
) -> dict[str, str]:
    """Build strict 5-tuple coalescing key `(run_id, handoff_edge, input_origin, method_version, error_signature)`."""
    tup = {
        "run_id": str(run_id),
        "handoff_edge": str(handoff_edge or "direct_input"),
        "input_origin": str(input_origin or "unknown_origin"),
        "method_version": str(method_version),
        "error_signature": str(error_signature),
    }
    tup["fingerprint"] = ids.sha256_of_obj([
        tup["handoff_edge"],
        tup["input_origin"],
        tup["method_version"],
        tup["error_signature"],
    ])[:24]
    return tup


def record_retry_link(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    node_id: str,
    retry_of_node_id: str,
    retry_of_job_id: str | None = None,
    recovery_kind: str = "explicit_retry",
    transform_macro_id: str | None = None,
    chain_integrity_verified: bool = False,
) -> dict[str, Any]:
    """Persist explicit Runner/Lead retry lineage so RSI extraction never blind-pairs."""
    now = clock.now_iso()

    def _write(tx: sqlite3.Connection) -> None:
        ensure_run_tables(tx)
        tx.execute(
            """INSERT INTO p0_node_retry_links(
                node_id, run_id, retry_of_node_id, retry_of_job_id,
                recovery_kind, transform_macro_id, chain_integrity_verified, created_at
            ) VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(node_id) DO UPDATE SET
                retry_of_node_id=excluded.retry_of_node_id,
                retry_of_job_id=excluded.retry_of_job_id,
                recovery_kind=excluded.recovery_kind,
                transform_macro_id=excluded.transform_macro_id,
                chain_integrity_verified=excluded.chain_integrity_verified""",
            (
                node_id,
                run_id,
                retry_of_node_id,
                retry_of_job_id,
                recovery_kind,
                transform_macro_id,
                1 if chain_integrity_verified else 0,
                now,
            ),
        )
        store.append_event(
            tx,
            run_id=run_id,
            kind="v63.node.retry_linked",
            actor="gx:runner",
            subject_kind="node",
            subject_id=node_id,
            payload={
                "node_id": node_id,
                "retry_of_node_id": retry_of_node_id,
                "retry_of_job_id": retry_of_job_id,
                "recovery_kind": recovery_kind,
                "transform_macro_id": transform_macro_id,
                "chain_integrity_verified": bool(chain_integrity_verified),
            },
        )

    if conn.in_transaction:
        _write(conn)
    else:
        with store.transaction(conn, transaction_owner="CrossRunRSI", operation="record_retry_link", run_id=run_id) as tx:
            _write(tx)
    return {
        "node_id": node_id,
        "retry_of_node_id": retry_of_node_id,
        "retry_of_job_id": retry_of_job_id,
        "recovery_kind": recovery_kind,
        "transform_macro_id": transform_macro_id,
        "chain_integrity_verified": bool(chain_integrity_verified),
    }


def plan_engineering_recovery(
    *,
    error_signature: str,
    prior_same_fix_attempts: int,
    proposed_scientific_param_changes: Mapping[str, Any] | None = None,
    proposed_locked_chain_changes: bool = False,
    verified_transform_macro: Mapping[str, Any] | None = None,
    upstream_succeeded_gpu_refs: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """Decide whether a pure engineering auto-recovery is safe and intent-preserving.

    - Strictly forbids silent scientific parameter changes or locked receptor mask changes.
    - Immediately returns to original decision entry if the same fix already failed on identical input.
    - Reuses upstream completed GPU artifacts.
    """
    if proposed_locked_chain_changes or (proposed_scientific_param_changes and len(proposed_scientific_param_changes) > 0):
        return {
            "auto_recover": False,
            "return_to_decision_entry": True,
            "reason": "prohibited_scientific_or_locked_chain_mutation",
            "reused_upstream_gpu_refs": list(upstream_succeeded_gpu_refs),
        }
    if prior_same_fix_attempts >= 1:
        return {
            "auto_recover": False,
            "return_to_decision_entry": True,
            "reason": "same_fix_already_failed_on_same_input",
            "reused_upstream_gpu_refs": list(upstream_succeeded_gpu_refs),
        }
    if error_signature == "env_not_ready":
        return {
            "auto_recover": True,
            "recovery_kind": "env_reprobe",
            "return_to_decision_entry": False,
            "reused_upstream_gpu_refs": list(upstream_succeeded_gpu_refs),
        }
    if error_signature == "transient_network_or_io":
        return {
            "auto_recover": True,
            "recovery_kind": "transient_retry",
            "return_to_decision_entry": False,
            "reused_upstream_gpu_refs": list(upstream_succeeded_gpu_refs),
        }
    if isinstance(verified_transform_macro, Mapping):
        preserves = (
            bool(verified_transform_macro.get("preserves_identity"))
            and bool(verified_transform_macro.get("preserves_locked_chains"))
            and bool(verified_transform_macro.get("preserves_units"))
        )
        if preserves:
            return {
                "auto_recover": True,
                "recovery_kind": "verified_transform_macro",
                "transform_macro_id": verified_transform_macro.get("macro_id"),
                "return_to_decision_entry": False,
                "reused_upstream_gpu_refs": list(upstream_succeeded_gpu_refs),
            }
    return {
        "auto_recover": False,
        "return_to_decision_entry": True,
        "reason": "no_known_intent_preserving_engineering_fix",
        "reused_upstream_gpu_refs": list(upstream_succeeded_gpu_refs),
    }


def isolate_on_fixed_object_or_misattribution(
    tx: sqlite3.Connection,
    run_id: str,
    *,
    affected_node_id: str,
    damaged_artifact_refs: list[str] | tuple[str, ...] = (),
    structure_text: str | None = None,
    target_spec: Mapping[str, Any] | None = None,
    claimed_entity_key: str | None = None,
    artifact_entity_key: str | None = None,
) -> dict[str, Any]:
    """Hard-check fixed receptor integrity and artifact attribution; isolate ONLY affected branch/descendants."""
    violations: list[str] = []
    if structure_text is not None and isinstance(target_spec, Mapping):
        chk = version_routing.check_receptor_chain_integrity(structure_text, target_spec)
        if chk["checked_chains"] and not chk["intact"]:
            violations.append(f"fixed_receptor_rewritten:{chk['mismatches']}")
    if claimed_entity_key and artifact_entity_key and claimed_entity_key != artifact_entity_key:
        violations.append(f"misattributed_artifact_reference:{claimed_entity_key}!={artifact_entity_key}")
    if not violations:
        return {"isolated": False, "violations": [], "isolated_node_ids": [], "unaffected_active_node_ids": []}
    iso = fault_triage.isolate_blast_radius(
        tx,
        run_id,
        failed_node_id=affected_node_id,
        damaged_artifact_refs=damaged_artifact_refs,
        reason="; ".join(violations)[:240],
    )
    return {
        "isolated": True,
        "violations": violations,
        **iso,
    }


# ---------------------------------------------------------------------------
# 2. Site-separated Experience Store (`site_rsi.db`) + Anti-Blind-Pairing +
#    Per-Seat Bounded Hints + Automatic Outcome Tracking + Instant Rollback
# ---------------------------------------------------------------------------

_SITE_DDL = """
CREATE TABLE IF NOT EXISTS rsi_experiences (
    experience_id TEXT NOT NULL,
    experience_version INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('ToolPrior', 'TransformMacro')),
    status TEXT NOT NULL CHECK (
        status IN ('pending_verification', 'shadow', 'canary', 'active', 'narrowed', 'retracted')
    ),
    capability_id TEXT NOT NULL,
    capability_version TEXT NOT NULL,
    handoff_edge TEXT,
    applicability_json TEXT NOT NULL,
    hint_title TEXT NOT NULL,
    hint_body TEXT NOT NULL,
    macro_spec_json TEXT,
    source_run_id TEXT NOT NULL,
    source_failed_job_id TEXT,
    source_recovery_job_id TEXT,
    explicit_retry_link_verified INTEGER NOT NULL DEFAULT 0,
    chain_integrity_verified INTEGER NOT NULL DEFAULT 0,
    distinct_runs INTEGER NOT NULL DEFAULT 1,
    distinct_original_objects INTEGER NOT NULL DEFAULT 1,
    derived_same_origin_samples INTEGER NOT NULL DEFAULT 0,
    verifier_explanation TEXT,
    controls_verified_json TEXT,
    provenance_json TEXT,
    verified_at TEXT,
    retract_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (experience_id, experience_version)
);
CREATE INDEX IF NOT EXISTS idx_rsi_experiences_lookup
    ON rsi_experiences(capability_id, capability_version, status);

CREATE TABLE IF NOT EXISTS rsi_exposures (
    exposure_id TEXT PRIMARY KEY,
    experience_id TEXT NOT NULL,
    experience_version INTEGER NOT NULL,
    run_id TEXT NOT NULL,
    task_ref TEXT NOT NULL,
    node_ref TEXT,
    handoff_edge TEXT,
    resolved_capability TEXT,
    exposure_event_seq INTEGER NOT NULL DEFAULT 0,
    seat_scope TEXT NOT NULL,
    capability_version TEXT NOT NULL,
    rollout_mode TEXT NOT NULL,
    displayed_to_seat INTEGER NOT NULL DEFAULT 0,
    matched_conditions_json TEXT NOT NULL,
    exposed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rsi_exposures_run
    ON rsi_exposures(run_id, experience_id, experience_version);

CREATE TABLE IF NOT EXISTS rsi_outcomes (
    exposure_id TEXT PRIMARY KEY,
    experience_id TEXT NOT NULL,
    experience_version INTEGER NOT NULL,
    run_id TEXT NOT NULL,
    task_ref TEXT NOT NULL,
    node_ref TEXT,
    first_valid_dispatch_succeeded INTEGER,
    recovery_rounds INTEGER NOT NULL DEFAULT 0,
    legitimate_input_false_blocks INTEGER,
    legitimate_input_false_blocks_status TEXT NOT NULL DEFAULT 'UNKNOWN',
    technical_execution_succeeded INTEGER,
    scientific_acceptance_applicable INTEGER NOT NULL DEFAULT 1,
    scientific_acceptance_status TEXT NOT NULL DEFAULT 'UNKNOWN',
    final_artifact_accepted INTEGER,
    scientific_rejection_detected INTEGER NOT NULL DEFAULT 0,
    linked_event_ids_json TEXT NOT NULL DEFAULT '[]',
    recorded_at TEXT NOT NULL,
    FOREIGN KEY (exposure_id) REFERENCES rsi_exposures(exposure_id) ON DELETE CASCADE
);
"""


def _ensure_site_schema_upgrades(conn: sqlite3.Connection) -> None:
    """Idempotently upgrade legacy `site_rsi.db` schemas including SQLite table rebuild for NOT NULL removal."""
    rx_cols = {r[1] for r in conn.execute("PRAGMA table_info(rsi_experiences)").fetchall()}
    for col, ddl in (
        ("provenance_json", "TEXT"),
        ("verified_at", "TEXT"),
    ):
        if col not in rx_cols:
            conn.execute(f"ALTER TABLE rsi_experiences ADD COLUMN {col} {ddl}")
    exp_cols = {r[1] for r in conn.execute("PRAGMA table_info(rsi_exposures)").fetchall()}
    for col, ddl in (
        ("node_ref", "TEXT"),
        ("handoff_edge", "TEXT"),
        ("resolved_capability", "TEXT"),
        ("exposure_event_seq", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if col not in exp_cols:
            conn.execute(f"ALTER TABLE rsi_exposures ADD COLUMN {col} {ddl}")

    out_info = {
        str(r[1]): {"notnull": int(r[3] or 0), "type": str(r[2] or "")}
        for r in conn.execute("PRAGMA table_info(rsi_outcomes)").fetchall()
    }
    needs_rebuild = (
        out_info.get("legitimate_input_false_blocks", {}).get("notnull", 0) == 1
        or out_info.get("final_artifact_accepted", {}).get("notnull", 0) == 1
    )
    if needs_rebuild:
        fk_row = conn.execute("PRAGMA foreign_keys").fetchone()
        fk_prev = int(fk_row[0]) if fk_row else 1
        conn.execute("PRAGMA foreign_keys=OFF")
        try:
            with conn:
                conn.execute("DROP TABLE IF EXISTS rsi_outcomes__v1c_rebuild")
                conn.execute(
                    """CREATE TABLE rsi_outcomes__v1c_rebuild (
                        exposure_id TEXT PRIMARY KEY,
                        experience_id TEXT NOT NULL,
                        experience_version INTEGER NOT NULL,
                        run_id TEXT NOT NULL,
                        task_ref TEXT NOT NULL,
                        node_ref TEXT,
                        first_valid_dispatch_succeeded INTEGER,
                        recovery_rounds INTEGER NOT NULL DEFAULT 0,
                        legitimate_input_false_blocks INTEGER,
                        legitimate_input_false_blocks_status TEXT NOT NULL DEFAULT 'UNKNOWN',
                        technical_execution_succeeded INTEGER,
                        scientific_acceptance_applicable INTEGER NOT NULL DEFAULT 1,
                        scientific_acceptance_status TEXT NOT NULL DEFAULT 'UNKNOWN',
                        final_artifact_accepted INTEGER,
                        scientific_rejection_detected INTEGER NOT NULL DEFAULT 0,
                        linked_event_ids_json TEXT NOT NULL DEFAULT '[]',
                        recorded_at TEXT NOT NULL,
                        FOREIGN KEY (exposure_id) REFERENCES rsi_exposures(exposure_id) ON DELETE CASCADE
                    )"""
                )
                existing = set(out_info.keys())
                sel_node = "node_ref" if "node_ref" in existing else "NULL"
                sel_fb_st = (
                    "legitimate_input_false_blocks_status"
                    if "legitimate_input_false_blocks_status" in existing
                    else "'UNKNOWN'"
                )
                sel_tech = (
                    "technical_execution_succeeded"
                    if "technical_execution_succeeded" in existing
                    else "final_artifact_accepted"
                )
                sel_sci_app = (
                    "scientific_acceptance_applicable"
                    if "scientific_acceptance_applicable" in existing
                    else "1"
                )
                sel_sci_st = (
                    "scientific_acceptance_status"
                    if "scientific_acceptance_status" in existing
                    else "CASE WHEN final_artifact_accepted=1 THEN 'ACCEPTED' WHEN final_artifact_accepted=0 THEN 'REJECTED' ELSE 'UNKNOWN' END"
                )
                sel_sci_rej = (
                    "scientific_rejection_detected"
                    if "scientific_rejection_detected" in existing
                    else "0"
                )
                conn.execute(
                    f"""INSERT INTO rsi_outcomes__v1c_rebuild(
                        exposure_id, experience_id, experience_version, run_id, task_ref, node_ref,
                        first_valid_dispatch_succeeded, recovery_rounds,
                        legitimate_input_false_blocks, legitimate_input_false_blocks_status,
                        technical_execution_succeeded, scientific_acceptance_applicable,
                        scientific_acceptance_status, final_artifact_accepted,
                        scientific_rejection_detected, linked_event_ids_json, recorded_at
                    ) SELECT
                        exposure_id, experience_id, experience_version, run_id, task_ref, {sel_node},
                        first_valid_dispatch_succeeded, recovery_rounds,
                        legitimate_input_false_blocks, {sel_fb_st},
                        {sel_tech}, {sel_sci_app}, {sel_sci_st}, final_artifact_accepted,
                        {sel_sci_rej}, linked_event_ids_json, recorded_at
                    FROM rsi_outcomes"""
                )
                conn.execute("DROP TABLE rsi_outcomes")
                conn.execute("ALTER TABLE rsi_outcomes__v1c_rebuild RENAME TO rsi_outcomes")
        finally:
            conn.execute(f"PRAGMA foreign_keys={'ON' if fk_prev else 'OFF'}")
        out_info = {
            str(r[1]): {"notnull": int(r[3] or 0), "type": str(r[2] or "")}
            for r in conn.execute("PRAGMA table_info(rsi_outcomes)").fetchall()
        }

    out_cols = set(out_info.keys())
    for col, ddl in (
        ("node_ref", "TEXT"),
        ("legitimate_input_false_blocks_status", "TEXT NOT NULL DEFAULT 'UNKNOWN'"),
        ("technical_execution_succeeded", "INTEGER"),
        ("scientific_acceptance_applicable", "INTEGER NOT NULL DEFAULT 1"),
        ("scientific_acceptance_status", "TEXT NOT NULL DEFAULT 'UNKNOWN'"),
        ("scientific_rejection_detected", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if col not in out_cols:
            conn.execute(f"ALTER TABLE rsi_outcomes ADD COLUMN {col} {ddl}")


def _connect_site_db(db_path: str | Path, *, create: bool = True) -> sqlite3.Connection | None:
    p = Path(db_path)
    if not create and not p.is_file():
        return None
    try:
        if create:
            p.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(p), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        if create:
            conn.executescript(_SITE_DDL)
        _ensure_site_schema_upgrades(conn)
        return conn
    except (OSError, sqlite3.Error):
        return None


def _matches_conditions(required: Mapping[str, Any], observed: Mapping[str, Any]) -> bool:
    """Strict predicate matcher for applicability conditions (never blindly matches heterogeneous inputs)."""
    for key, expected in required.items():
        if key not in observed:
            return False
        actual = observed[key]
        if isinstance(expected, dict):
            if "min" in expected and not (isinstance(actual, (int, float)) and actual >= expected["min"]):
                return False
            if "max" in expected and not (isinstance(actual, (int, float)) and actual <= expected["max"]):
                return False
            if "in" in expected and actual not in expected["in"]:
                return False
            if "not_in" in expected and actual in expected["not_in"]:
                return False
            if "eq" in expected and actual != expected["eq"]:
                return False
        elif isinstance(expected, list):
            if actual not in expected:
                return False
        else:
            if actual != expected:
                return False
    return True


def _canary_allows(canary_rules: list[dict[str, Any]], cap_id: str, cap_ver: str, input_conditions: Mapping[str, Any]) -> bool:
    if not canary_rules:
        return False
    for rule in canary_rules:
        if not isinstance(rule, Mapping):
            continue
        r_cid = rule.get("capability_id")
        r_cver = rule.get("capability_version")
        if r_cid and r_cid != cap_id:
            continue
        if r_cver and r_cver != cap_ver:
            continue
        r_conds = rule.get("input_conditions")
        if isinstance(r_conds, Mapping) and not _matches_conditions(r_conds, input_conditions):
            continue
        return True
    return False


def _normalize_provenance(
    *,
    source_run_id: str,
    source_recovery_job_id: str | None = None,
    source_failed_job_id: str | None = None,
    verifier_explanation: str | None = None,
    provenance: Mapping[str, Any] | str | None = None,
) -> dict[str, Any]:
    prov: dict[str, Any] = {"source_run_id": str(source_run_id)}
    if source_recovery_job_id:
        prov["source_ref"] = str(source_recovery_job_id)
    if source_failed_job_id:
        prov["source_context_id"] = str(source_failed_job_id)
    if verifier_explanation:
        prov["verifier_explanation"] = str(verifier_explanation)
    if isinstance(provenance, Mapping):
        for k, v in provenance.items():
            if v is not None and k != "provenance_key":
                prov[str(k)] = v
    elif isinstance(provenance, str) and provenance.strip():
        prov["source_label"] = provenance.strip()
    prov["provenance_key"] = ids.sha256_of_obj(prov)[:16]
    return prov


class SiteRsiStore:
    """Site-level experience store separated from per-run execution graphs."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)

    def extract_experience(
        self,
        *,
        experience_id: str,
        experience_version: int = 1,
        kind: str,
        capability_id: str,
        capability_version: str,
        handoff_edge: str | None,
        applicability: Mapping[str, Any],
        hint_title: str,
        hint_body: str,
        source_run_id: str,
        source_failed_job_id: str | None = None,
        source_recovery_job_id: str | None = None,
        explicit_retry_link_verified: bool = False,
        chain_integrity_verified: bool = False,
        distinct_runs: int = 1,
        distinct_original_objects: int = 1,
        derived_same_origin_samples: int = 0,
        verifier_explanation: str | None = None,
        macro_spec: Mapping[str, Any] | None = None,
        controls_verified: Mapping[str, bool] | None = None,
        requested_status: str = "shadow",
        provenance: Mapping[str, Any] | str | None = None,
    ) -> dict[str, Any]:
        """Register an extracted experience with strict anti-blind-pairing & multi-provenance coexistence.

        - If `explicit_retry_link_verified` OR `chain_integrity_verified` is False, status is
          forced to `pending_verification` (never promoted by temporal proximity alone).
        - Promotion to `canary` / `active` requires verified positive, boundary, and
          legitimate-heterogeneous controls.
        - For `ToolPrior`: distinct `(capability_version, applicability, provenance)` records
          NEVER overwrite older evidence sources; colliding IDs from distinct provenances or
          conditions coexist under a provenance-qualified ID while leaving prior records intact.
        """
        if kind not in EXPERIENCE_KINDS:
            raise ValueError(f"Unsupported experience kind {kind!r}")
        if requested_status not in EXPERIENCE_STATUSES:
            raise ValueError(f"Unsupported experience status {requested_status!r}")

        ctrl = dict(controls_verified or {})
        controls_ok = (
            bool(ctrl.get("positive"))
            and bool(ctrl.get("boundary"))
            and bool(ctrl.get("legitimate_heterogeneous"))
        )
        if not (explicit_retry_link_verified and chain_integrity_verified):
            effective_status = "pending_verification"
            quarantine_reason = "missing_explicit_retry_link_or_chain_integrity_proof"
        elif requested_status in ("canary", "active") and not controls_ok:
            effective_status = "shadow"
            quarantine_reason = "controls_not_yet_verified_kept_in_shadow"
        else:
            effective_status = requested_status
            quarantine_reason = None

        prov = _normalize_provenance(
            source_run_id=source_run_id,
            source_recovery_job_id=source_recovery_job_id,
            source_failed_job_id=source_failed_job_id,
            verifier_explanation=verifier_explanation,
            provenance=provenance,
        )
        app_json = ids.canonical_json(dict(applicability))
        now = clock.now_iso()
        verified_at = now if effective_status in ("canary", "active") else None
        eff_experience_id = experience_id
        coexisting_with: list[str] = []
        preserved_retracted = False
        preserved_retract_reason: str | None = None

        conn = _connect_site_db(self.db_path, create=True)
        if conn is None:
            raise RuntimeError(f"Unable to open site RSI store at {self.db_path}")
        with closing(conn):
            with conn:
                if kind == "ToolPrior":
                    existing = conn.execute(
                        "SELECT * FROM rsi_experiences WHERE experience_id=? AND experience_version=?",
                        (eff_experience_id, int(experience_version)),
                    ).fetchone()
                    if existing is not None:
                        old_prov_raw = existing["provenance_json"] if "provenance_json" in existing.keys() else None
                        try:
                            old_prov = json.loads(old_prov_raw) if old_prov_raw else {}
                        except ValueError:
                            old_prov = {}
                        old_pkey = old_prov.get("provenance_key") or ids.sha256_of_obj([
                            existing["source_run_id"],
                            existing["source_recovery_job_id"],
                            existing["verifier_explanation"],
                        ])[:16]
                        different_identity = (
                            old_pkey != prov["provenance_key"]
                            or existing["source_run_id"] != source_run_id
                            or (existing["source_recovery_job_id"] or "") != (source_recovery_job_id or "")
                            or existing["capability_version"] != capability_version
                            or existing["applicability_json"] != app_json
                        )
                        if different_identity:
                            # Coexist cleanly rather than overwriting the older evidence source!
                            coexisting_with.append(eff_experience_id)
                            ident_sig = ids.sha256_of_obj([
                                capability_version,
                                app_json,
                                prov["provenance_key"],
                            ])[:12]
                            eff_experience_id = f"{experience_id}__p_{ident_sig}"

                existing_final = conn.execute(
                    "SELECT * FROM rsi_experiences WHERE experience_id=? AND experience_version=?",
                    (eff_experience_id, int(experience_version)),
                ).fetchone()
                if existing_final is not None:
                    ekeys = set(existing_final.keys())
                    if existing_final["status"] == "retracted":
                        # Idempotent resubmission MUST NEVER resurrect a retracted experience!
                        preserved_retracted = True
                        effective_status = "retracted"
                        preserved_retract_reason = (
                            existing_final["retract_reason"] if "retract_reason" in ekeys else None
                        )
                        verified_at = existing_final["verified_at"] if "verified_at" in ekeys else None
                    elif existing_final["status"] in ("active", "canary") and effective_status in ("shadow", "pending_verification"):
                        # Never silently downgrade an already verified prior back to shadow/pending_verification.
                        effective_status = existing_final["status"]
                        verified_at = (existing_final["verified_at"] if "verified_at" in ekeys else None) or now
                    elif existing_final["status"] == "narrowed" and effective_status in ("shadow", "pending_verification"):
                        effective_status = "narrowed"
                        verified_at = existing_final["verified_at"] if "verified_at" in ekeys else None

                if not preserved_retracted:
                    conn.execute(
                        """INSERT INTO rsi_experiences(
                            experience_id, experience_version, kind, status,
                            capability_id, capability_version, handoff_edge, applicability_json,
                            hint_title, hint_body, macro_spec_json,
                            source_run_id, source_failed_job_id, source_recovery_job_id,
                            explicit_retry_link_verified, chain_integrity_verified,
                            distinct_runs, distinct_original_objects, derived_same_origin_samples,
                            verifier_explanation, controls_verified_json, provenance_json, verified_at,
                            created_at, updated_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(experience_id, experience_version) DO UPDATE SET
                            status=CASE WHEN rsi_experiences.status='retracted' THEN 'retracted' ELSE excluded.status END,
                            applicability_json=excluded.applicability_json,
                            hint_title=excluded.hint_title,
                            hint_body=excluded.hint_body,
                            macro_spec_json=excluded.macro_spec_json,
                            explicit_retry_link_verified=excluded.explicit_retry_link_verified,
                            chain_integrity_verified=excluded.chain_integrity_verified,
                            distinct_runs=excluded.distinct_runs,
                            distinct_original_objects=excluded.distinct_original_objects,
                            derived_same_origin_samples=excluded.derived_same_origin_samples,
                            verifier_explanation=excluded.verifier_explanation,
                            controls_verified_json=excluded.controls_verified_json,
                            provenance_json=excluded.provenance_json,
                            verified_at=COALESCE(excluded.verified_at, rsi_experiences.verified_at),
                            updated_at=excluded.updated_at""",
                        (
                            eff_experience_id,
                            int(experience_version),
                            kind,
                            effective_status,
                            capability_id,
                            capability_version,
                            handoff_edge,
                            app_json,
                            hint_title,
                            hint_body,
                            ids.canonical_json(dict(macro_spec)) if macro_spec is not None else None,
                            source_run_id,
                            source_failed_job_id,
                            source_recovery_job_id,
                            1 if explicit_retry_link_verified else 0,
                            1 if chain_integrity_verified else 0,
                            int(distinct_runs),
                            int(distinct_original_objects),
                            int(derived_same_origin_samples),
                            verifier_explanation,
                            ids.canonical_json(ctrl),
                            ids.canonical_json(prov),
                            verified_at,
                            now,
                            now,
                        ),
                    )
        metrics.record(
            "rsi_experience_extracted",
            run_id=source_run_id,
            telemetry_purpose=TELEMETRY_PURPOSE_EXTRACT,
            experience_id=eff_experience_id,
            experience_version=int(experience_version),
            effective_status=effective_status,
        )
        return {
            "experience_id": eff_experience_id,
            "experience_version": int(experience_version),
            "kind": kind,
            "status": effective_status,
            "quarantine_reason": quarantine_reason,
            "capability_version": capability_version,
            "applicability": dict(applicability),
            "provenance": prov,
            "identity": {
                "experience_id": eff_experience_id,
                "experience_version": int(experience_version),
                "capability_version": capability_version,
                "applicability": dict(applicability),
                "provenance_key": prov["provenance_key"],
            },
            "verified_at": verified_at,
            **({"preserved_retracted": True, "retract_reason": preserved_retract_reason} if preserved_retracted else {}),
            **({"coexisting_with": coexisting_with} if coexisting_with else {}),
            "denominators": {
                "distinct_runs": int(distinct_runs),
                "distinct_original_objects": int(distinct_original_objects),
                "derived_same_origin_samples": int(derived_same_origin_samples),
            },
            "explicit_retry_link_verified": bool(explicit_retry_link_verified),
            "chain_integrity_verified": bool(chain_integrity_verified),
            "controls_verified": ctrl,
        }

    def match_hints_for_seat(
        self,
        *,
        run_id: str,
        task_ref: str,
        seat_scope: str,
        capability_version: str,
        input_conditions: Mapping[str, Any],
        rollout_policy: Mapping[str, Any],
        max_hints: int = MAX_HINTS_PER_SEAT,
        node_ref: str | None = None,
        handoff_edge: str | None = None,
        resolved_capability: str | None = None,
        exposure_event_seq: int = 0,
        record_exposures: bool = True,
        displayed_only_keys: set[tuple[str, int]] | frozenset[tuple[str, int]] | None = None,
    ) -> dict[str, Any]:
        """Match up to 2 applicable hints per seat with exact `(run_id, task/node_ref, handoff_edge,
        resolved_capability, exposure_event_seq)` binding and zero rating ceremony.

        - Gracefully returns 0 hints if RSI is off or site_rsi.db is offline/unavailable.
        - `shadow` mode logs exposure (`displayed_to_seat=0`) and injects 0 hints.
        - `canary` mode displays only allowlisted `(tool, version, input_condition)` hints.
        - `retracted` and `pending_verification` items are never matched.
        """
        if not rollout_policy.get("enabled") or rollout_policy.get("mode") == "off":
            return {"hints": [], "exposures": [], "mode": "off"}
        conn = _connect_site_db(self.db_path, create=False)
        if conn is None:
            # Experience store offline -> 0 hints, 0 errors, 0 overhead
            return {"hints": [], "exposures": [], "mode": "offline"}

        mode = str(rollout_policy.get("mode") or "shadow")
        canary_rules = list(rollout_policy.get("canary_rules") or ())
        eff_resolved_cap = str(resolved_capability or capability_version)
        cap_id = eff_resolved_cap.rpartition("@")[0] if "@" in eff_resolved_cap else eff_resolved_cap
        cap_limit = max(0, min(int(max_hints), MAX_HINTS_PER_SEAT))

        displayed: list[dict[str, Any]] = []
        exposures: list[dict[str, Any]] = []
        now = clock.now_iso()
        with closing(conn):
            rows = conn.execute(
                """SELECT * FROM rsi_experiences
                   WHERE (capability_version=? OR (capability_id=? AND capability_version='*'))
                     AND status IN ('active', 'canary', 'shadow')
                     AND explicit_retry_link_verified=1
                     AND chain_integrity_verified=1""",
                (eff_resolved_cap, cap_id),
            ).fetchall()
            # Preload post-use outcome counts per (experience_id, experience_version) for verified ranking.
            outcome_stats: dict[tuple[str, int], tuple[int, int]] = {}
            for orow in conn.execute(
                """SELECT experience_id, experience_version,
                          SUM(CASE WHEN scientific_acceptance_applicable=1 AND final_artifact_accepted=1 THEN 1 ELSE 0 END) AS acc,
                          SUM(CASE WHEN scientific_acceptance_applicable=1 AND (final_artifact_accepted=0 OR scientific_rejection_detected=1) THEN 1 ELSE 0 END) AS rej
                   FROM rsi_outcomes GROUP BY experience_id, experience_version"""
            ).fetchall():
                outcome_stats[(orow["experience_id"], int(orow["experience_version"]))] = (
                    int(orow["acc"] or 0),
                    int(orow["rej"] or 0),
                )

            candidates: list[tuple[Any, dict[str, Any], dict[str, Any]]] = []
            for r in rows:
                if handoff_edge and r["handoff_edge"] and r["handoff_edge"] != handoff_edge:
                    continue
                try:
                    app = json.loads(r["applicability_json"] or "{}")
                except ValueError:
                    continue
                if not isinstance(app, dict):
                    continue
                if not _matches_conditions(app, input_conditions):
                    continue
                rkeys = set(r.keys())
                raw_prov = r["provenance_json"] if "provenance_json" in rkeys else None
                try:
                    prov = json.loads(raw_prov) if raw_prov else {}
                except ValueError:
                    prov = {}
                if not isinstance(prov, dict):
                    prov = {}
                prov.setdefault("source_run_id", r["source_run_id"])
                if r["source_recovery_job_id"]:
                    prov.setdefault("source_ref", r["source_recovery_job_id"])
                if r["verifier_explanation"]:
                    prov.setdefault("verifier_explanation", r["verifier_explanation"])
                if not prov.get("provenance_key"):
                    prov["provenance_key"] = ids.sha256_of_obj(prov)[:16]
                candidates.append((r, app, prov))

            def _rank_key(item: tuple[Any, dict[str, Any], dict[str, Any]]) -> tuple[Any, ...]:
                r, app, _ = item
                st = r["status"]
                status_tier = 0 if st == "active" else (1 if st == "canary" else 2)
                acc, rej = outcome_stats.get((r["experience_id"], int(r["experience_version"])), (0, 0))
                rkeys = set(r.keys())
                ver_ts = str((r["verified_at"] if "verified_at" in rkeys else None) or "")
                upd_ts = str(r["updated_at"] or "")
                # Rank verified experiences strictly ahead of unverified shadow; among verified priors,
                # prefer zero rejections, stronger verified acceptance, more distinct runs, higher condition
                # specificity, and more recently verified evidence (only after verification!).
                return (
                    status_tier,
                    1 if rej > 0 else 0,
                    -acc,
                    -int(r["distinct_runs"] or 0),
                    -len(app),
                    "" if status_tier == 2 else ("~" if not ver_ts else ""),
                    tuple(-ord(c) for c in (ver_ts if status_tier < 2 else upd_ts)),
                    -int(r["experience_version"]),
                    str(r["experience_id"]),
                )

            candidates.sort(key=_rank_key)

            # Separate verified display slots from shadow observation logging so unverified shadow
            # experiences NEVER displace verified recommendations or consume display slots.
            matched_rows: list[tuple[Any, dict[str, Any], dict[str, Any], bool]] = []
            display_candidates = []
            relays_by_advice = {}
            shadow_slots = 0
            shadow_cap = max(cap_limit, MAX_HINTS_PER_SEAT)
            for r, app, prov in candidates:
                can_display = False
                if mode == "on" and r["status"] in ("active", "canary"):
                    can_display = True
                elif mode == "canary" and r["status"] in ("active", "canary"):
                    can_display = _canary_allows(canary_rules, cap_id, eff_resolved_cap, input_conditions)
                if can_display:
                    sources = prov.get("cited_source_refs")
                    origins = (tuple(sorted({ref for ref in sources if isinstance(ref, str) and ref}))
                               if r["kind"] == "ToolPrior" and isinstance(sources, list) else ())
                    if origins:
                        advice = prov.get("finding_id") or prov.get("finding_digest") or " ".join(r["hint_body"].split())
                        key = (r["capability_version"], ids.canonical_json(app), origins, str(advice))
                        report = {"report_ref": prov.get("source_ref"), "experience_id": r["experience_id"],
                                  "version": r["experience_version"]}
                        if key in relays_by_advice:
                            relays_by_advice[key].append(report)
                            continue
                        relays_by_advice[key] = [report]
                        prov["corroborating_reports"] = relays_by_advice[key]
                    display_candidates.append((r, app, prov, origins))
                else:
                    if shadow_slots >= shadow_cap:
                        continue
                    shadow_slots += 1
                    matched_rows.append((r, app, prov, False))

            # Reports sometimes paraphrase an original without a shared finding ID. Retain those
            # records and prefer a second applicable original while the existing slots are limited.
            seen_origins = set()
            distinct, remaining = [], []
            for row, applicability, provenance, origins in display_candidates:
                batch = remaining if origins and origins in seen_origins else distinct
                batch.append((row, applicability, provenance, True))
                if origins:
                    seen_origins.add(origins)
            matched_rows[:0] = (distinct + remaining)[:cap_limit]

            def _build_exposure_and_hint(r, app, prov, can_display, *, write_db: bool):
                eff_edge = handoff_edge or r["handoff_edge"]
                hash_parts: list[Any] = [
                    r["experience_id"], r["experience_version"], run_id, task_ref, seat_scope, eff_resolved_cap
                ]
                if node_ref:
                    hash_parts.append(node_ref)
                if eff_edge and node_ref:
                    hash_parts.append(eff_edge)
                exp_id = "exp_" + ids.sha256_of_obj(hash_parts)[:24]
                exp_key = (str(r["experience_id"]), int(r["experience_version"]))
                actual_displayed = bool(
                    can_display and (displayed_only_keys is None or exp_key in displayed_only_keys)
                )
                if write_db:
                    conn.execute(
                        """INSERT INTO rsi_exposures(
                            exposure_id, experience_id, experience_version, run_id, task_ref,
                            node_ref, handoff_edge, resolved_capability, exposure_event_seq,
                            seat_scope, capability_version, rollout_mode, displayed_to_seat,
                            matched_conditions_json, exposed_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(exposure_id) DO UPDATE SET
                            displayed_to_seat=MAX(rsi_exposures.displayed_to_seat, excluded.displayed_to_seat)""",
                        (
                            exp_id,
                            r["experience_id"],
                            int(r["experience_version"]),
                            run_id,
                            task_ref,
                            node_ref,
                            eff_edge,
                            eff_resolved_cap,
                            int(exposure_event_seq or 0),
                            seat_scope,
                            eff_resolved_cap,
                            mode,
                            1 if actual_displayed else 0,
                            ids.canonical_json(app),
                            now,
                        ),
                    )
                exposures.append({
                    "exposure_id": exp_id,
                    "experience_id": r["experience_id"],
                    "experience_version": int(r["experience_version"]),
                    "node_ref": node_ref,
                    "handoff_edge": eff_edge,
                    "resolved_capability": eff_resolved_cap,
                    "exposure_event_seq": int(exposure_event_seq or 0),
                    "displayed_to_seat": actual_displayed,
                    "rollout_mode": mode,
                })
                if actual_displayed:
                    rkeys = set(r.keys())
                    displayed.append({
                        "experience_id": r["experience_id"],
                        "experience_version": int(r["experience_version"]),
                        "kind": r["kind"],
                        "status": r["status"],
                        "capability_version": r["capability_version"],
                        "applicability": app,
                        "title": r["hint_title"],
                        "hint": r["hint_body"],
                        "macro_spec": json.loads(r["macro_spec_json"]) if r["macro_spec_json"] else None,
                        "source_run_id": r["source_run_id"],
                        "provenance": prov,
                        "identity": {
                            "experience_id": r["experience_id"],
                            "experience_version": int(r["experience_version"]),
                            "capability_version": r["capability_version"],
                            "applicability": app,
                            "provenance_key": prov.get("provenance_key"),
                        },
                        "verified_at": r["verified_at"] if "verified_at" in rkeys else None,
                        "denominators": {
                            "distinct_runs": int(r["distinct_runs"]),
                            "distinct_original_objects": int(r["distinct_original_objects"]),
                            "derived_same_origin_samples": int(r["derived_same_origin_samples"]),
                        },
                        "exposure_id": exp_id,
                    })

            if record_exposures:
                with conn:
                    for r, app, prov, can_display in matched_rows:
                        _build_exposure_and_hint(r, app, prov, can_display, write_db=True)
            else:
                for r, app, prov, can_display in matched_rows:
                    _build_exposure_and_hint(r, app, prov, can_display, write_db=False)
        return {"hints": displayed, "exposures": exposures, "mode": mode}

    def split_or_record_node_exposures(
        self,
        *,
        run_id: str,
        task_ref: str,
        seat_scope: str,
        nodes: list[Mapping[str, Any]],
        input_conditions: Mapping[str, Any],
        rollout_policy: Mapping[str, Any],
        exposure_event_seq: int = 0,
    ) -> list[dict[str, Any]]:
        """Mint distinct per-node exposures for sibling nodes spawned from a task/catalog query.

        When a single catalog query leads to N sibling nodes sharing the same capability,
        replaces any unsplit `node_ref IS NULL` preview exposure for that `(run_id, task_ref,
        experience_id, resolved_capability)` with N distinct `(node_ref, handoff_edge,
        resolved_capability)` exposure records so sibling outcomes NEVER cross-credit.
        """
        if not nodes or not rollout_policy.get("enabled") or rollout_policy.get("mode") == "off":
            return []
        minted: list[dict[str, Any]] = []
        minted_keys: set[tuple[str, str]] = set()
        for item in nodes:
            n_ref = str(item.get("node_ref") or "").strip()
            cap = str(item.get("resolved_capability") or item.get("capability") or "").strip()
            if not n_ref or not cap:
                continue
            edge = item.get("handoff_edge")
            res = self.match_hints_for_seat(
                run_id=run_id,
                task_ref=task_ref,
                seat_scope=seat_scope,
                capability_version=cap,
                resolved_capability=cap,
                node_ref=n_ref,
                handoff_edge=str(edge) if edge else None,
                exposure_event_seq=int(exposure_event_seq or 0),
                input_conditions=input_conditions,
                rollout_policy=rollout_policy,
            )
            for exp in res.get("exposures") or ():
                minted.append(exp)
                minted_keys.add((str(exp["experience_id"]), str(exp["resolved_capability"])))

        if minted_keys:
            conn = _connect_site_db(self.db_path, create=False)
            if conn is not None:
                with closing(conn):
                    with conn:
                        for exp_id_key, res_cap in minted_keys:
                            conn.execute(
                                """DELETE FROM rsi_exposures
                                   WHERE run_id=? AND experience_id=?
                                     AND (resolved_capability=? OR capability_version=?)
                                     AND node_ref IS NULL
                                     AND NOT EXISTS (
                                         SELECT 1 FROM rsi_outcomes o WHERE o.exposure_id=rsi_exposures.exposure_id
                                     )""",
                                (run_id, exp_id_key, res_cap, res_cap),
                            )
        return minted

    def record_outcome_from_run_events(
        self,
        *,
        exposure_id: str,
        first_valid_dispatch_succeeded: bool,
        recovery_rounds: int,
        legitimate_input_false_blocks: int | None,
        final_artifact_accepted: bool | None,
        linked_event_ids: list[int] | tuple[int, ...] = (),
        scientific_rejection_detected: bool = False,
        technical_execution_succeeded: bool | None = None,
        scientific_acceptance_applicable: bool = True,
        scientific_acceptance_status: str | None = None,
    ) -> dict[str, Any]:
        """Automatically link post-use task outcome from run events (zero Lead rating).

        - Separates `technical_execution_succeeded` from `final_artifact_accepted`.
        - `legitimate_input_false_blocks` is stored as SQL `NULL` (`status='UNKNOWN'`) whenever unobserved.
        - `final_artifact_accepted` is stored as SQL `NULL` whenever `UNKNOWN` (missing receipt / `UNASSESSED`)
          or `NOT_APPLICABLE` (non-scientific literature/text/archive nodes excluded from scientific denominator).
        """
        conn = _connect_site_db(self.db_path, create=False)
        if conn is None:
            raise RuntimeError(f"Site RSI store unavailable at {self.db_path}")
        now = clock.now_iso()
        fb_val = int(legitimate_input_false_blocks) if legitimate_input_false_blocks is not None else None
        fb_status = "OBSERVED" if fb_val is not None else "UNKNOWN"
        faa_val = (1 if final_artifact_accepted else 0) if final_artifact_accepted is not None else None
        tech_val = (
            (1 if technical_execution_succeeded else 0)
            if technical_execution_succeeded is not None
            else (1 if (final_artifact_accepted or first_valid_dispatch_succeeded) else 0)
        )
        sci_app = bool(scientific_acceptance_applicable)
        if scientific_acceptance_status is None:
            if not sci_app:
                sci_status = "NOT_APPLICABLE"
                faa_val = None
            elif final_artifact_accepted is True:
                sci_status = "ACCEPTED"
            elif final_artifact_accepted is False:
                sci_status = "CONTRADICTED" if scientific_rejection_detected else "REJECTED"
            else:
                sci_status = "UNKNOWN"
        else:
            sci_status = str(scientific_acceptance_status)
            if not sci_app:
                faa_val = None
        with closing(conn):
            row = conn.execute("SELECT * FROM rsi_exposures WHERE exposure_id=?", (exposure_id,)).fetchone()
            if row is None:
                raise ValueError(f"Unknown RSI exposure {exposure_id}")
            node_ref = row["node_ref"] if "node_ref" in row.keys() else None
            with conn:
                conn.execute(
                    """INSERT INTO rsi_outcomes(
                        exposure_id, experience_id, experience_version, run_id, task_ref, node_ref,
                        first_valid_dispatch_succeeded, recovery_rounds,
                        legitimate_input_false_blocks, legitimate_input_false_blocks_status,
                        technical_execution_succeeded, scientific_acceptance_applicable,
                        scientific_acceptance_status, final_artifact_accepted,
                        scientific_rejection_detected, linked_event_ids_json, recorded_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(exposure_id) DO UPDATE SET
                        node_ref=excluded.node_ref,
                        first_valid_dispatch_succeeded=excluded.first_valid_dispatch_succeeded,
                        recovery_rounds=excluded.recovery_rounds,
                        legitimate_input_false_blocks=excluded.legitimate_input_false_blocks,
                        legitimate_input_false_blocks_status=excluded.legitimate_input_false_blocks_status,
                        technical_execution_succeeded=excluded.technical_execution_succeeded,
                        scientific_acceptance_applicable=excluded.scientific_acceptance_applicable,
                        scientific_acceptance_status=excluded.scientific_acceptance_status,
                        final_artifact_accepted=excluded.final_artifact_accepted,
                        scientific_rejection_detected=excluded.scientific_rejection_detected,
                        linked_event_ids_json=excluded.linked_event_ids_json,
                        recorded_at=excluded.recorded_at""",
                    (
                        exposure_id,
                        row["experience_id"],
                        int(row["experience_version"]),
                        row["run_id"],
                        row["task_ref"],
                        node_ref,
                        1 if first_valid_dispatch_succeeded else 0,
                        int(recovery_rounds),
                        fb_val,
                        fb_status,
                        tech_val,
                        1 if sci_app else 0,
                        sci_status,
                        faa_val,
                        1 if scientific_rejection_detected else 0,
                        ids.canonical_json(list(linked_event_ids)),
                        now,
                    ),
                )
        return {
            "exposure_id": exposure_id,
            "experience_id": row["experience_id"],
            "experience_version": int(row["experience_version"]),
            "run_id": row["run_id"],
            "task_ref": row["task_ref"],
            "node_ref": node_ref,
            "first_valid_dispatch_succeeded": bool(first_valid_dispatch_succeeded),
            "recovery_rounds": int(recovery_rounds),
            "legitimate_input_false_blocks": fb_val,
            "legitimate_input_false_blocks_status": fb_status,
            "technical_execution_succeeded": bool(tech_val),
            "scientific_acceptance_applicable": sci_app,
            "scientific_acceptance_status": sci_status,
            "final_artifact_accepted": (bool(faa_val) if faa_val is not None else None),
            "scientific_rejection_detected": bool(scientific_rejection_detected),
            "linked_event_ids": list(linked_event_ids),
        }

    def summarize_experience_outcomes(
        self,
        *,
        experience_id: str,
        experience_version: int | None = None,
    ) -> dict[str, Any]:
        """Aggregate outcomes excluding `NOT_APPLICABLE` nodes from the scientific acceptance denominator."""
        conn = _connect_site_db(self.db_path, create=False)
        if conn is None:
            return {
                "total_outcomes": 0,
                "scientific_denominator": 0,
                "scientific_accepted": 0,
                "scientific_rejected": 0,
                "scientific_unknown": 0,
                "non_scientific_excluded": 0,
            }
        with closing(conn):
            if experience_version is not None:
                rows = conn.execute(
                    "SELECT * FROM rsi_outcomes WHERE experience_id=? AND experience_version=?",
                    (experience_id, int(experience_version)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM rsi_outcomes WHERE experience_id=?",
                    (experience_id,),
                ).fetchall()
        sci_denom = 0
        sci_acc = 0
        sci_rej = 0
        sci_unk = 0
        non_sci = 0
        for r in rows:
            app = bool(r["scientific_acceptance_applicable"]) if "scientific_acceptance_applicable" in r.keys() else True
            if not app:
                non_sci += 1
                continue
            sci_denom += 1
            val = r["final_artifact_accepted"]
            if val == 1:
                sci_acc += 1
            elif val == 0:
                sci_rej += 1
            else:
                sci_unk += 1
        return {
            "total_outcomes": len(rows),
            "scientific_denominator": sci_denom,
            "scientific_accepted": sci_acc,
            "scientific_rejected": sci_rej,
            "scientific_unknown": sci_unk,
            "non_scientific_excluded": non_sci,
        }

    @staticmethod
    def _expand_retry_nodes(run_conn: sqlite3.Connection, run_id: str, seed_nodes: set[str]) -> set[str]:
        expanded = set(seed_nodes)
        try:
            has_tbl = run_conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_node_retry_links'"
            ).fetchone()
            if not has_tbl:
                return expanded
            frontier = set(seed_nodes)
            while frontier:
                ph = ",".join("?" for _ in frontier)
                rows = run_conn.execute(
                    f"SELECT node_id FROM p0_node_retry_links WHERE run_id=? AND retry_of_node_id IN ({ph})",
                    (run_id, *sorted(frontier)),
                ).fetchall()
                nxt = {str(r[0]) for r in rows if str(r[0]) not in expanded}
                expanded.update(nxt)
                frontier = nxt
        except sqlite3.Error:
            pass
        return expanded

    @staticmethod
    def _evaluate_node_scientific_acceptance(
        run_conn: sqlite3.Connection,
        run_id: str,
        *,
        capability: str | None,
        job_id: str | None,
        result_ref: str | None,
        member_id: str | None = None,
        structure_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Separate technical completion from contract-governed scientific acceptance at member/artifact granularity.

        Returns dict:
        - `applicable`: True for governed scientific capabilities; False for literature/text/archive nodes.
        - `accepted`: True ONLY on affirmative passing same-member/artifact receipt;
                      False on CONTRADICTED/REJECTED;
                      None on missing receipt / UNASSESSED / NOT_APPLICABLE.
        - `status`: 'ACCEPTED' | 'CONTRADICTED' | 'REJECTED' | 'UNKNOWN' | 'NOT_APPLICABLE'.
        - `rejected`: True iff scientific contradiction/rejection was detected for this member/artifact.
        - `attribution_scope`: 'member' | 'artifact' | 'job_receipt' | 'not_applicable'.
        """
        from . import consumption_gate, sci_verification

        cap_str = str(capability or "").strip()
        cap_id, _, _ = cap_str.partition("@")

        # Check contract-driven applicability first (0 manual forms!)
        document = consumption_gate.registered_manifest(run_conn, cap_str)
        governed = consumption_gate.governed_structural_method(run_conn, cap_str, document)
        if governed is not None:
            applicable = governed
        else:
            applicable = bool(
                cap_id
                and sci_verification.should_run_scientific_verification(cap_str, None, (), {})
            )

        # Check if a sci-verification receipt row explicitly exists for this job
        rec_row = None
        if job_id:
            try:
                has_rec = run_conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_sci_verification_receipts'"
                ).fetchone()
                if has_rec:
                    rec_row = run_conn.execute(
                        "SELECT overall_scientific_verdict, schema_valid, summary_json "
                        "FROM p0_sci_verification_receipts WHERE job_id=? AND run_id=?",
                        (job_id, run_id),
                    ).fetchone()
            except sqlite3.Error:
                rec_row = None

        if rec_row is not None:
            applicable = True

        if not applicable:
            return {
                "applicable": False,
                "accepted": None,
                "status": "NOT_APPLICABLE",
                "rejected": False,
                "attribution_scope": "not_applicable",
                "member_id": member_id,
                "artifact_ref": result_ref,
                "structure_sha256": structure_sha256,
            }

        if not result_ref and not structure_sha256:
            return {
                "applicable": True,
                "accepted": False if rec_row and str(rec_row[0] or "").upper() in ("CONTRADICTED", "REJECTED") else None,
                "status": str(rec_row[0] or "UNKNOWN").upper() if rec_row else "UNKNOWN",
                "rejected": bool(rec_row and str(rec_row[0] or "").upper() in ("CONTRADICTED", "REJECTED")),
                "attribution_scope": "job_receipt" if rec_row else "artifact",
                "member_id": member_id,
                "artifact_ref": result_ref,
                "structure_sha256": structure_sha256,
            }

        # Resolve exact artifact SHA/kind so attribution stays strictly member/artifact-scoped
        # (NEVER sweep unrelated sibling artifacts from the same job_id!).
        art_sha = structure_sha256
        is_cohort_art = False
        if result_ref:
            try:
                arow = run_conn.execute(
                    "SELECT sha256, kind, rel_path FROM artifacts WHERE run_id=? AND artifact_ref=?",
                    (run_id, result_ref),
                ).fetchone()
                if arow is not None:
                    akind = str(arow[1] or "").lower()
                    arel = str(arow[2] or "").lower()
                    is_cohort_art = (
                        akind in ("gx_candidate_cohort", "candidate_cohort")
                        or arel.endswith("candidate-cohort.json")
                    )
                    if not art_sha and not is_cohort_art and arow[0]:
                        art_sha = str(arow[0])
            except sqlite3.Error:
                pass

        purpose, _ = consumption_gate.resolve_port_purpose(cap_str, manifest_doc=document)
        if purpose in (consumption_gate.PURPOSE_AUDIT_READONLY, consumption_gate.PURPOSE_DIAGNOSTIC):
            purpose = consumption_gate.PURPOSE_GENERAL

        # Query authoritative append-only eligibility ledger strictly scoped to THIS artifact / SHA / member
        elig_rows: list[dict[str, Any]] = []
        try:
            if consumption_gate._has_table(run_conn, "p0_consumption_eligibility_log") or consumption_gate._has_table(run_conn, "p0_consumption_eligibility"):
                elig_rows = consumption_gate._query_eligibility_rows(
                    run_conn,
                    run_id,
                    artifact_ref=result_ref,
                    structure_sha256=None if is_cohort_art else art_sha,
                    job_id=None,  # Strictly forbid job-wide cross-artifact sweep!
                    purpose=purpose,
                    member_id=member_id,
                )
                if not elig_rows and art_sha and not is_cohort_art:
                    elig_rows = consumption_gate._query_eligibility_rows(
                        run_conn,
                        run_id,
                        structure_sha256=art_sha,
                        purpose=purpose,
                        member_id=member_id,
                    )
                if not elig_rows and purpose != consumption_gate.PURPOSE_GENERAL:
                    elig_rows = consumption_gate._query_eligibility_rows(
                        run_conn,
                        run_id,
                        artifact_ref=result_ref,
                        structure_sha256=None if is_cohort_art else art_sha,
                        job_id=None,
                        purpose=consumption_gate.PURPOSE_GENERAL,
                        member_id=member_id,
                    )
        except sqlite3.Error:
            elig_rows = []

        scope_label = "member" if member_id else ("artifact" if elig_rows else "job_receipt")
        elig_statuses = [str(r.get("eligibility_status") or "").upper() for r in elig_rows]
        has_elig_contra = any(s == "INELIGIBLE_CONTRADICTED" for s in elig_statuses)
        has_elig_rej = any(s == "INELIGIBLE_REJECTED" for s in elig_statuses)
        has_elig_pass = any(consumption_gate._status_allows_purpose(s, purpose) for s in elig_statuses)
        schema_ok = True if rec_row is None else (int(rec_row[1] if rec_row[1] is not None else 1) != 0)

        if elig_rows:
            # Authoritative member/artifact-level verdict overrides coarse job-level verdict!
            if has_elig_contra:
                return {
                    "applicable": True,
                    "accepted": False,
                    "status": "CONTRADICTED",
                    "rejected": True,
                    "attribution_scope": scope_label,
                    "member_id": member_id,
                    "artifact_ref": result_ref,
                    "structure_sha256": art_sha,
                }
            if has_elig_rej and (member_id or not is_cohort_art or not has_elig_pass):
                return {
                    "applicable": True,
                    "accepted": False,
                    "status": "REJECTED",
                    "rejected": True,
                    "attribution_scope": scope_label,
                    "member_id": member_id,
                    "artifact_ref": result_ref,
                    "structure_sha256": art_sha,
                }
            if not schema_ok:
                return {
                    "applicable": True,
                    "accepted": False,
                    "status": "REJECTED",
                    "rejected": True,
                    "attribution_scope": scope_label,
                    "member_id": member_id,
                    "artifact_ref": result_ref,
                    "structure_sha256": art_sha,
                }
            if has_elig_pass and not has_elig_rej:
                return {
                    "applicable": True,
                    "accepted": True,
                    "status": "ACCEPTED",
                    "rejected": False,
                    "attribution_scope": scope_label,
                    "member_id": member_id,
                    "artifact_ref": result_ref,
                    "structure_sha256": art_sha,
                }
            return {
                "applicable": True,
                "accepted": None,
                "status": "UNKNOWN",
                "rejected": False,
                "attribution_scope": scope_label,
                "member_id": member_id,
                "artifact_ref": result_ref,
                "structure_sha256": art_sha,
            }

        # Fallback to job-level receipt ONLY when no member/artifact eligibility rows were recorded
        if member_id:
            # Explicit member requested with 0 verified eligibility rows -> UNKNOWN (never borrow sibling/job pass!)
            return {
                "applicable": True,
                "accepted": None,
                "status": "UNKNOWN",
                "rejected": False,
                "attribution_scope": "member",
                "member_id": member_id,
                "artifact_ref": result_ref,
                "structure_sha256": art_sha,
            }
        if rec_row is not None:
            verdict = str(rec_row[0] or "").upper()
            if verdict in ("CONTRADICTED", "REJECTED", "FAIL", "FAILED") or not schema_ok:
                st = "CONTRADICTED" if verdict == "CONTRADICTED" else "REJECTED"
                return {
                    "applicable": True,
                    "accepted": False,
                    "status": st,
                    "rejected": True,
                    "attribution_scope": "job_receipt",
                    "member_id": member_id,
                    "artifact_ref": result_ref,
                    "structure_sha256": art_sha,
                }
            if verdict in ("VERIFIED", "PASS", "PASSED", "ELIGIBLE"):
                return {
                    "applicable": True,
                    "accepted": True,
                    "status": "ACCEPTED",
                    "rejected": False,
                    "attribution_scope": "job_receipt",
                    "member_id": member_id,
                    "artifact_ref": result_ref,
                    "structure_sha256": art_sha,
                }
            return {
                "applicable": True,
                "accepted": None,
                "status": "UNKNOWN",
                "rejected": False,
                "attribution_scope": "job_receipt",
                "member_id": member_id,
                "artifact_ref": result_ref,
                "structure_sha256": art_sha,
            }

        # Missing receipt & missing eligibility for a scientific node -> UNKNOWN (`None`), NEVER credit as accepted!
        return {
            "applicable": True,
            "accepted": None,
            "status": "UNKNOWN",
            "rejected": False,
            "attribution_scope": "artifact",
            "member_id": member_id,
            "artifact_ref": result_ref,
            "structure_sha256": art_sha,
        }

    @staticmethod
    def _node_scientifically_accepted(
        run_conn: sqlite3.Connection,
        run_id: str,
        *,
        job_id: str | None,
        result_ref: str | None,
        capability: str | None = None,
    ) -> tuple[bool | None, bool]:
        """Backward-compatible wrapper returning `(accepted_or_none, scientific_rejection_detected)`."""
        res = SiteRsiStore._evaluate_node_scientific_acceptance(
            run_conn, run_id, capability=capability, job_id=job_id, result_ref=result_ref
        )
        return res["accepted"], res["rejected"]

    def reconcile_outcomes_from_run_db(self, run_conn: sqlite3.Connection, run_id: str) -> list[dict[str, Any]]:
        """Passively derive isolated post-use outcomes per exposure from post-exposure events only.

        - Matches ONLY events with `event_id > exposure_event_seq`.
        - When `node_ref` (or node-typed `task_ref`) is bound, attributes ONLY that exact node
          and its explicit `p0_node_retry_links` descendants — NEVER cross-crediting sibling nodes
          in the same run/method family!
        - Checks `p0_sci_verification_receipts` / `p0_consumption_eligibility` so a `SUCCEEDED` node
          whose output is scientifically `CONTRADICTED` or `REJECTED` is NEVER credited as
          `final_artifact_accepted=True`.
        - Leaves `legitimate_input_false_blocks=None` (`UNKNOWN`) when no legitimate-input control
          was observed (never hardcodes `0`).
        """
        site_conn = _connect_site_db(self.db_path, create=False)
        if site_conn is None:
            return []
        results: list[dict[str, Any]] = []
        with closing(site_conn):
            exposures = site_conn.execute(
                "SELECT * FROM rsi_exposures WHERE run_id=? ORDER BY exposed_at ASC", (run_id,)
            ).fetchall()

        for exp in exposures:
            exp_keys = set(exp.keys())
            res_cap = str((exp["resolved_capability"] if "resolved_capability" in exp_keys else None) or exp["capability_version"])
            exp_seq = int((exp["exposure_event_seq"] if "exposure_event_seq" in exp_keys else 0) or 0)
            node_ref = exp["node_ref"] if "node_ref" in exp_keys else None
            task_ref = str(exp["task_ref"] or "")
            handoff_edge = exp["handoff_edge"] if "handoff_edge" in exp_keys else None

            # Determine exact scoped target nodes for THIS exposure (no run-wide family sweep!)
            target_nodes: set[str] = set()
            if node_ref:
                target_nodes.add(str(node_ref))
            elif task_ref:
                n_direct = run_conn.execute(
                    "SELECT node_id FROM v6_nodes WHERE run_id=? AND node_id=?",
                    (run_id, task_ref),
                ).fetchone()
                if n_direct:
                    target_nodes.add(str(n_direct[0]))

            ev_rows = []
            if target_nodes:
                scoped_nodes = self._expand_retry_nodes(run_conn, run_id, target_nodes)
                ph = ",".join("?" for _ in scoped_nodes)
                ev_rows = run_conn.execute(
                    f"""SELECT e.event_id, e.new_state, n.node_id, n.status, n.result_ref, n.job_id
                        FROM events e JOIN v6_nodes n ON n.node_id=e.subject_id
                        WHERE e.run_id=? AND e.kind='v6.node.settled'
                          AND e.event_id > ?
                          AND n.node_id IN ({ph})
                        ORDER BY e.event_id ASC""",
                    (run_id, exp_seq, *sorted(scoped_nodes)),
                ).fetchall()
            else:
                # Try matching decisions authored by this exact task_ref first
                dec_nodes = run_conn.execute(
                    """SELECT DISTINCT n.node_id
                       FROM v6_nodes n JOIN v6_decisions d ON d.run_id=n.run_id AND d.decision_ref=n.decision_ref
                       WHERE n.run_id=? AND d.task_id=? AND json_extract(n.spec_json,'$.capability')=?""",
                    (run_id, task_ref, res_cap),
                ).fetchall()
                if dec_nodes:
                    scoped_nodes = self._expand_retry_nodes(run_conn, run_id, {str(r[0]) for r in dec_nodes})
                    ph = ",".join("?" for _ in scoped_nodes)
                    ev_rows = run_conn.execute(
                        f"""SELECT e.event_id, e.new_state, n.node_id, n.status, n.result_ref, n.job_id
                            FROM events e JOIN v6_nodes n ON n.node_id=e.subject_id
                            WHERE e.run_id=? AND e.kind='v6.node.settled'
                              AND e.event_id > ?
                              AND n.node_id IN ({ph})
                            ORDER BY e.event_id ASC""",
                        (run_id, exp_seq, *sorted(scoped_nodes)),
                    ).fetchall()
                else:
                    # Fallback for legacy fixtures without v6_decisions linkage: strict exact resolved_capability + post-exposure only
                    ev_rows = run_conn.execute(
                        """SELECT e.event_id, e.new_state, n.node_id, n.status, n.result_ref, n.job_id
                           FROM events e JOIN v6_nodes n ON n.node_id=e.subject_id
                           WHERE e.run_id=? AND e.kind='v6.node.settled'
                             AND e.event_id > ?
                             AND json_extract(n.spec_json,'$.capability')=?
                           ORDER BY e.event_id ASC""",
                        (run_id, exp_seq, res_cap),
                    ).fetchall()

            if not ev_rows:
                continue

            first_row = ev_rows[0]
            first_exec_ok = first_row["new_state"] in ("SUCCEEDED", "REUSED")
            first_eval = (
                self._evaluate_node_scientific_acceptance(
                    run_conn,
                    run_id,
                    capability=res_cap,
                    job_id=first_row["job_id"],
                    result_ref=first_row["result_ref"],
                )
                if first_exec_ok
                else {"applicable": True, "accepted": False, "status": "FAILED", "rejected": False}
            )
            if first_exec_ok and not first_eval["applicable"]:
                first_ok = True
            else:
                first_ok = bool(first_exec_ok and first_eval["accepted"] is True)

            failed_count = sum(1 for r in ev_rows if r["new_state"] == "FAILED")
            any_exec_ok = any(r["new_state"] in ("SUCCEEDED", "REUSED") for r in ev_rows)
            any_sci_applicable = False
            any_accepted = False
            any_sci_rejected = bool(first_eval["rejected"])
            any_sci_unknown = False
            for r in ev_rows:
                if r["new_state"] in ("SUCCEEDED", "REUSED"):
                    ev_s = self._evaluate_node_scientific_acceptance(
                        run_conn,
                        run_id,
                        capability=res_cap,
                        job_id=r["job_id"],
                        result_ref=r["result_ref"],
                    )
                    if ev_s["applicable"]:
                        any_sci_applicable = True
                        if ev_s["rejected"]:
                            any_sci_rejected = True
                        if ev_s["accepted"] is True:
                            any_accepted = True
                        elif ev_s["accepted"] is None:
                            any_sci_unknown = True

            if not any_exec_ok:
                # Never succeeded technically
                final_acc: bool | None = False if any_sci_applicable else None
                sci_app_flag = True
                sci_status_out = "REJECTED" if any_sci_rejected else "UNKNOWN"
            elif not any_sci_applicable:
                final_acc = None
                sci_app_flag = False
                sci_status_out = "NOT_APPLICABLE"
            elif any_accepted:
                final_acc = True
                sci_app_flag = True
                sci_status_out = "ACCEPTED"
            elif any_sci_rejected:
                final_acc = False
                sci_app_flag = True
                sci_status_out = "CONTRADICTED"
            elif any_sci_unknown:
                final_acc = None
                sci_app_flag = True
                sci_status_out = "UNKNOWN"
            else:
                final_acc = None
                sci_app_flag = True
                sci_status_out = "UNKNOWN"

            # Check if an explicit legitimate-control false-block observation exists in run events;
            # NEVER hardcode 0 when unobserved -> leave None (UNKNOWN)!
            fb_observed: int | None = None
            try:
                ctrl_rows = run_conn.execute(
                    """SELECT payload_json FROM events
                       WHERE run_id=? AND kind='v63.rsi.legitimate_control_checked' AND event_id > ?""",
                    (run_id, exp_seq),
                ).fetchall()
                matched_ctrl = 0
                false_blocks = 0
                for cr in ctrl_rows:
                    p = json.loads(cr[0] or "{}")
                    if p.get("exposure_id") in (None, exp["exposure_id"]):
                        matched_ctrl += 1
                        if p.get("false_blocked"):
                            false_blocks += 1
                if matched_ctrl > 0:
                    fb_observed = false_blocks
            except (sqlite3.Error, ValueError):
                fb_observed = None

            out = self.record_outcome_from_run_events(
                exposure_id=exp["exposure_id"],
                first_valid_dispatch_succeeded=first_ok,
                recovery_rounds=failed_count,
                legitimate_input_false_blocks=fb_observed,
                final_artifact_accepted=final_acc,
                technical_execution_succeeded=any_exec_ok,
                scientific_acceptance_applicable=sci_app_flag,
                scientific_acceptance_status=sci_status_out,
                scientific_rejection_detected=any_sci_rejected,
                linked_event_ids=[int(r["event_id"]) for r in ev_rows],
            )
            results.append(out)
        return results

    def narrow_experience(
        self,
        *,
        experience_id: str,
        previous_version: int,
        new_version: int,
        narrowed_applicability: Mapping[str, Any],
        reason: str,
    ) -> dict[str, Any]:
        """Precisely narrow applicability into a new version and mark previous version `narrowed`."""
        conn = _connect_site_db(self.db_path, create=False)
        if conn is None:
            raise RuntimeError(f"Site RSI store unavailable at {self.db_path}")
        now = clock.now_iso()
        with closing(conn):
            prev = conn.execute(
                "SELECT * FROM rsi_experiences WHERE experience_id=? AND experience_version=?",
                (experience_id, int(previous_version)),
            ).fetchone()
            if prev is None:
                raise ValueError(f"Unknown experience {experience_id}@{previous_version}")
            with conn:
                conn.execute(
                    "UPDATE rsi_experiences SET status='narrowed', retract_reason=?, updated_at=? "
                    "WHERE experience_id=? AND experience_version=?",
                    (reason, now, experience_id, int(previous_version)),
                )
                conn.execute(
                    """INSERT INTO rsi_experiences(
                        experience_id, experience_version, kind, status,
                        capability_id, capability_version, handoff_edge, applicability_json,
                        hint_title, hint_body, macro_spec_json,
                        source_run_id, source_failed_job_id, source_recovery_job_id,
                        explicit_retry_link_verified, chain_integrity_verified,
                        distinct_runs, distinct_original_objects, derived_same_origin_samples,
                        verifier_explanation, controls_verified_json, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        experience_id,
                        int(new_version),
                        prev["kind"],
                        "active" if prev["status"] == "active" else prev["status"],
                        prev["capability_id"],
                        prev["capability_version"],
                        prev["handoff_edge"],
                        ids.canonical_json(dict(narrowed_applicability)),
                        prev["hint_title"],
                        prev["hint_body"],
                        prev["macro_spec_json"],
                        prev["source_run_id"],
                        prev["source_failed_job_id"],
                        prev["source_recovery_job_id"],
                        prev["explicit_retry_link_verified"],
                        prev["chain_integrity_verified"],
                        prev["distinct_runs"],
                        prev["distinct_original_objects"],
                        prev["derived_same_origin_samples"],
                        prev["verifier_explanation"],
                        prev["controls_verified_json"],
                        now,
                        now,
                    ),
                )
        return {
            "experience_id": experience_id,
            "previous_version": int(previous_version),
            "new_version": int(new_version),
            "status": "active" if prev["status"] == "active" else prev["status"],
            "applicability": dict(narrowed_applicability),
        }

    def retract_experience(self, *, experience_id: str, experience_version: int, reason: str) -> dict[str, Any]:
        """One-click instant rollback of a single experience version (zero impact on main workflow or other flags)."""
        conn = _connect_site_db(self.db_path, create=False)
        if conn is None:
            raise RuntimeError(f"Site RSI store unavailable at {self.db_path}")
        now = clock.now_iso()
        with closing(conn):
            with conn:
                cur = conn.execute(
                    "UPDATE rsi_experiences SET status='retracted', retract_reason=?, updated_at=? "
                    "WHERE experience_id=? AND experience_version=?",
                    (reason, now, experience_id, int(experience_version)),
                )
                if cur.rowcount == 0:
                    raise ValueError(f"Unknown experience {experience_id}@{experience_version}")
        return {
            "experience_id": experience_id,
            "experience_version": int(experience_version),
            "status": "retracted",
            "retract_reason": reason,
        }

    def record_consultation_prior(
        self,
        *,
        capability_id: str,
        capability_version: str,
        input_conditions: Mapping[str, Any],
        hint_title: str,
        hint_body: str,
        source_run_id: str,
        source_report_ref: str,
        source_module_instance_id: str | None = None,
        controls_verified: Mapping[str, bool] | None = None,
        requested_status: str = "shadow",
        provenance: Mapping[str, Any] | str | None = None,
    ) -> dict[str, Any]:
        """Record a sourced consultation ToolPrior into `site_rsi.db` (`shadow` by default).

        Track 2.1 multi-provenance coexistence:
        - Keyed by `(capability_id, capability_version, input_conditions, hint_title, provenance_key)`
          so records from distinct runs, reports, or provenance sources coexist side-by-side
          without overwriting older evidence.
        - Observe-only in `shadow` mode; adjusts active recommendations ONLY after explicit
          verification and promotion (`canary`/`active` with verified controls).
        """
        if not source_run_id or not source_report_ref or not capability_id or not capability_version or not hint_body:
            raise ValueError("Consultation ToolPrior requires capability, hint_body, source_run_id, and source_report_ref")
        conds = dict(input_conditions or {})
        prov = _normalize_provenance(
            source_run_id=source_run_id,
            source_recovery_job_id=source_report_ref,
            source_failed_job_id=source_module_instance_id,
            verifier_explanation=f"consultation_report:{source_report_ref}",
            provenance=provenance,
        )
        exp_id = "cprior_" + ids.sha256_of_obj([
            capability_id,
            capability_version,
            conds,
            hint_title,
            prov["provenance_key"],
        ])[:20]
        return self.extract_experience(
            experience_id=exp_id,
            experience_version=1,
            kind="ToolPrior",
            capability_id=capability_id,
            capability_version=capability_version,
            handoff_edge=None,
            applicability=conds,
            hint_title=hint_title[:160],
            hint_body=hint_body[:600],
            source_run_id=source_run_id,
            source_failed_job_id=source_module_instance_id,
            source_recovery_job_id=source_report_ref,
            explicit_retry_link_verified=True,
            chain_integrity_verified=True,
            distinct_runs=1,
            distinct_original_objects=1,
            derived_same_origin_samples=0,
            verifier_explanation=f"consultation_report:{source_report_ref}",
            controls_verified=controls_verified,
            requested_status=requested_status,
            provenance=provenance,
        )

    def list_tool_priors(
        self,
        *,
        capability_version: str | None = None,
        capability_id: str | None = None,
        input_conditions: Mapping[str, Any] | None = None,
        include_unverified: bool = True,
    ) -> list[dict[str, Any]]:
        """List coexisting ToolPrior records preserving method version, applicability conditions, and provenance."""
        conn = _connect_site_db(self.db_path, create=False)
        if conn is None:
            return []
        clauses = ["kind='ToolPrior'", "status != 'retracted'"]
        params: list[Any] = []
        if capability_version:
            clauses.append("capability_version=?")
            params.append(capability_version)
        if capability_id:
            clauses.append("capability_id=?")
            params.append(capability_id)
        if not include_unverified:
            clauses.append("status IN ('active', 'canary')")
        sql = f"SELECT * FROM rsi_experiences WHERE {' AND '.join(clauses)} ORDER BY created_at ASC, experience_id ASC"
        out: list[dict[str, Any]] = []
        with closing(conn):
            for r in conn.execute(sql, params).fetchall():
                try:
                    app = json.loads(r["applicability_json"] or "{}")
                except ValueError:
                    app = {}
                if input_conditions is not None and isinstance(app, dict) and not _matches_conditions(app, input_conditions):
                    continue
                rkeys = set(r.keys())
                raw_prov = r["provenance_json"] if "provenance_json" in rkeys else None
                try:
                    prov = json.loads(raw_prov) if raw_prov else {}
                except ValueError:
                    prov = {}
                if not isinstance(prov, dict):
                    prov = {}
                prov.setdefault("source_run_id", r["source_run_id"])
                if r["source_recovery_job_id"]:
                    prov.setdefault("source_ref", r["source_recovery_job_id"])
                if not prov.get("provenance_key"):
                    prov["provenance_key"] = ids.sha256_of_obj(prov)[:16]
                out.append({
                    "experience_id": r["experience_id"],
                    "experience_version": int(r["experience_version"]),
                    "capability_id": r["capability_id"],
                    "capability_version": r["capability_version"],
                    "status": r["status"],
                    "applicability": app,
                    "hint_title": r["hint_title"],
                    "hint_body": r["hint_body"],
                    "source_run_id": r["source_run_id"],
                    "source_report_ref": r["source_recovery_job_id"],
                    "provenance": prov,
                    "identity": {
                        "experience_id": r["experience_id"],
                        "experience_version": int(r["experience_version"]),
                        "capability_version": r["capability_version"],
                        "applicability": app,
                        "provenance_key": prov.get("provenance_key"),
                    },
                    "verified_at": r["verified_at"] if "verified_at" in rkeys else None,
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                })
        return out

    def promote_experience(
        self,
        *,
        experience_id: str,
        experience_version: int = 1,
        target_status: str,
        controls_verified: Mapping[str, bool] | None = None,
    ) -> dict[str, Any]:
        """Promote a shadow experience to canary/active once controls are verified."""
        if target_status not in ("shadow", "canary", "active"):
            raise ValueError(f"Unsupported promotion target {target_status!r}")
        ctrl = dict(controls_verified or {})
        controls_ok = (
            bool(ctrl.get("positive"))
            and bool(ctrl.get("boundary"))
            and bool(ctrl.get("legitimate_heterogeneous"))
        )
        eff_status = target_status if (target_status == "shadow" or controls_ok) else "shadow"
        conn = _connect_site_db(self.db_path, create=False)
        if conn is None:
            raise RuntimeError(f"Site RSI store unavailable at {self.db_path}")
        now = clock.now_iso()
        verified_at = now if eff_status in ("canary", "active") else None
        with closing(conn):
            with conn:
                cur = conn.execute(
                    "UPDATE rsi_experiences SET status=?, controls_verified_json=?, "
                    "verified_at=COALESCE(?, verified_at), updated_at=? "
                    "WHERE experience_id=? AND experience_version=? AND status != 'retracted'",
                    (eff_status, ids.canonical_json(ctrl), verified_at, now, experience_id, int(experience_version)),
                )
                if cur.rowcount == 0:
                    raise ValueError(f"Unknown or retracted experience {experience_id}@{experience_version}")
        return {
            "experience_id": experience_id,
            "experience_version": int(experience_version),
            "status": eff_status,
            "verified_at": verified_at,
            "controls_verified": ctrl,
        }

    def trace_chain(self, experience_id: str, experience_version: int | None = None) -> dict[str, Any]:
        """Return full closed-loop audit chain: source_run -> experience -> exposures -> outcomes."""
        conn = _connect_site_db(self.db_path, create=False)
        if conn is None:
            return {"experiences": [], "exposures": [], "outcomes": []}
        with closing(conn):
            if experience_version is not None:
                exps = [dict(r) for r in conn.execute(
                    "SELECT * FROM rsi_experiences WHERE experience_id=? AND experience_version=?",
                    (experience_id, int(experience_version)),
                ).fetchall()]
                exposures = [dict(r) for r in conn.execute(
                    "SELECT * FROM rsi_exposures WHERE experience_id=? AND experience_version=? ORDER BY exposed_at ASC",
                    (experience_id, int(experience_version)),
                ).fetchall()]
                outcomes = [dict(r) for r in conn.execute(
                    "SELECT * FROM rsi_outcomes WHERE experience_id=? AND experience_version=? ORDER BY recorded_at ASC",
                    (experience_id, int(experience_version)),
                ).fetchall()]
            else:
                exps = [dict(r) for r in conn.execute(
                    "SELECT * FROM rsi_experiences WHERE experience_id=? ORDER BY experience_version ASC",
                    (experience_id,),
                ).fetchall()]
                exposures = [dict(r) for r in conn.execute(
                    "SELECT * FROM rsi_exposures WHERE experience_id=? ORDER BY exposed_at ASC",
                    (experience_id,),
                ).fetchall()]
                outcomes = [dict(r) for r in conn.execute(
                    "SELECT * FROM rsi_outcomes WHERE experience_id=? ORDER BY recorded_at ASC",
                    (experience_id,),
                ).fetchall()]
        return {
            "experience_id": experience_id,
            "experiences": exps,
            "exposures": exposures,
            "outcomes": outcomes,
        }


def infer_input_conditions_from_materials(
    conn: sqlite3.Connection,
    run_id: str,
    materials: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...],
) -> dict[str, Any]:
    """Derive objective input applicability predicates from visible materials (outside write tx)."""
    conds: dict[str, Any] = {}
    if not materials or conn.in_transaction:
        return conds
    from ..artifacts import ArtifactService
    assets = ArtifactService(conn)
    for item in materials:
        if not isinstance(item, Mapping):
            continue
        ref = item.get("artifact_ref")
        role = str(item.get("role") or item.get("kind") or "").lower()
        name = str(item.get("name") or "").lower()
        if not isinstance(ref, str) or not ref:
            continue
        if role in ("target_spec", "gx_target_spec") or "target_spec" in name:
            conds["has_target_spec"] = True
            try:
                raw = assets.read_bytes(ref)
                if len(raw) <= 65536:
                    doc = json.loads(raw.decode("utf-8"))
                    if isinstance(doc, dict):
                        ents = doc.get("entities") or ()
                        has_rec = any(
                            isinstance(e, dict) and str(e.get("role") or "").lower() in ("target", "receptor")
                            for e in ents
                        )
                        has_binder = any(
                            isinstance(e, dict) and str(e.get("role") or "").lower() in ("binder", "design", "peptide")
                            for e in ents
                        )
                        has_cm = bool((doc.get("chain_mapping") or {}).get("designable_chains"))
                        conds["protected_receptor_declared"] = has_rec
                        conds["binder_chain_declared_in_spec"] = has_binder or has_cm
                        if (doc.get("design_constraints") or {}).get("fixed_receptor") is True:
                            conds["fixed_receptor"] = True
            except Exception:
                pass
        elif role in ("structure", "mmcif_structure", "pdb_structure") or name.endswith((".cif", ".mmcif")):
            conds["has_structure"] = True
            try:
                raw = assets.read_bytes(ref)
                if len(raw) <= 524288:
                    chains = version_routing.extract_chain_sequences_from_mmcif(raw.decode("utf-8", errors="ignore"))
                    if chains:
                        conds["chain_count"] = len(chains)
                        conds["multi_chain_complex"] = len(chains) >= 2
            except Exception:
                pass
    return conds


_CAP_VER_PATTERN = re.compile(r"\b([a-z][a-z0-9_.-]+@[0-9]+(?:\.[0-9]+)*)\b")


def record_priors_from_consultation_report(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    module_instance_id: str,
    report_ref: str,
    site_db_path: str | Path,
) -> list[dict[str, Any]]:
    """Extract candidate ToolPriors from a sourced L2 consultation report into `site_rsi.db` in `shadow` mode.

    Runs outside the per-run SQLite write transaction; never mutates per-run execution graphs or budgets.
    """
    if conn.in_transaction or not report_ref or not site_db_path:
        return []
    from ..artifacts import ArtifactService
    from . import module_hierarchy

    if not module_hierarchy.is_consultation_worker(conn, module_instance_id):
        return []
    try:
        bundle = ArtifactService(conn).read_json(report_ref)
    except Exception:
        return []
    if not isinstance(bundle, dict):
        return []
    mrow = conn.execute(
        "SELECT snapshot_json, focus FROM v62_modules WHERE run_id=? AND module_instance_id=?",
        (run_id, module_instance_id),
    ).fetchone()
    if mrow is None:
        return []
    try:
        snap = json.loads(mrow["snapshot_json"] or "{}")
    except ValueError:
        snap = {}
    materials = snap.get("materials") if isinstance(snap, dict) else ()
    conds = infer_input_conditions_from_materials(conn, run_id, materials or ())
    known_caps: set[str] = set()
    try:
        from ..plugins import goal as goal_plugins
        known_caps = {str(c.get("capability_version")) for c in goal_plugins.catalog(conn, run_id) if c.get("capability_version")}
    except Exception:
        known_caps = set()

    store_rsi = SiteRsiStore(site_db_path)
    recorded: list[dict[str, Any]] = []
    seen_identities: set[tuple[str, str, tuple[str, ...], str]] = set()
    for finding in bundle.get("findings") or ():
        if not isinstance(finding, dict):
            continue
        text = str(finding.get("text") or "").strip()
        raw_sources = finding.get("source_refs") or ()
        cited_refs = sorted(str(ref).strip() for ref in raw_sources if isinstance(ref, str) and ref.strip())
        if not text or not cited_refs:
            continue
        finding_conds = dict(conds)
        for ckey in ("applicability", "conditions"):
            extra_c = finding.get(ckey)
            if isinstance(extra_c, Mapping):
                for k, v in extra_c.items():
                    if isinstance(k, str) and k.strip():
                        finding_conds[k.strip()] = v
        conds_canon = ids.canonical_json(finding_conds)
        text_digest = ids.sha256_of_obj(text)[:16]
        matches = list(dict.fromkeys(_CAP_VER_PATTERN.findall(text)))
        for cap_ver in matches:
            if known_caps and cap_ver not in known_caps:
                continue
            cap_id = cap_ver.rpartition("@")[0]
            dedup_key = (cap_ver, conds_canon, tuple(cited_refs), text_digest)
            if dedup_key in seen_identities:
                continue
            seen_identities.add(dedup_key)
            title = f"Consultation prior for {cap_ver}: {str(mrow['focus'] or 'method guidance')[:80]}"
            prov_payload: dict[str, Any] = {
                "cited_source_refs": cited_refs,
                "finding_digest": text_digest,
            }
            if finding.get("finding_id"):
                prov_payload["finding_id"] = str(finding["finding_id"])
            try:
                rec = store_rsi.record_consultation_prior(
                    capability_id=cap_id,
                    capability_version=cap_ver,
                    input_conditions=finding_conds,
                    hint_title=title,
                    hint_body=text,
                    source_run_id=run_id,
                    source_report_ref=report_ref,
                    source_module_instance_id=module_instance_id,
                    requested_status="shadow",
                    provenance=prov_payload,
                )
                recorded.append(rec)
            except Exception:
                continue
    return recorded
