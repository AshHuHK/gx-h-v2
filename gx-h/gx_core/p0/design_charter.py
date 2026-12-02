"""Lightweight 5-slot pointer DesignCharter and 0-token site auto-archival (Phase 1B).

Design invariants:
- Reuses frozen `TargetSpec` and `evaluation-criteria.json` strictly by `(artifact_ref, sha256)`
  pointer — NEVER asks researchers to re-enter or duplicate target/criteria forms.
- Zero routine admin overhead: exploratory and preset-matched runs require 0 new forms,
  0 extra approvals, 0 ms wait, and 0 Verifier calls.
- Only novel formal comparisons (`comparison_mode == 'novel_formal_comparison'`) require a
  single lightweight diff-intent confirmation (`confirm_comparison_diff`).
- First-run closeout automatically executes 0-token programmatic archival to a separate site
  archive (`site_charters.db`), storing charter config, operator versions, applicability scope,
  and positive/negative hit counts as `promotion_status = 'archived_candidate'`.
- Archived charters are retrievable by subsequent runs, and are NEVER auto-promoted to
  `domain_default` before explicit cross-run attribution proof (`distinct_runs >= 2`).
"""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
from typing import Any, Mapping

from ..domain import clock, ids
from ..persistence import store

try:
    import gx_struct_math as _sm
except Exception:  # pragma: no cover
    _sm = None

CHARTER_SCHEMA = "gx.design_charter/1"
COMPARISON_MODES = ("exploratory", "preset_matched", "novel_formal_comparison")
PROMOTION_STATUSES = ("archived_candidate", "domain_default", "retracted")

# Known site presets (matched automatically with 0 new forms)
KNOWN_PRESETS: dict[str, dict[str, Any]] = {
    "macrocycle_head_to_tail_fixed_receptor": {
        "chemistry": "head_to_tail_amide",
        "fixed_receptor": True,
        "applicable_scope": "complex_site_and_pose",
        "operator_versions": {
            "gx_struct_math": _sm.OPERATOR_VERSION if _sm else "gx_struct_math/1.0.0",
            "stage1": "macrocycle-stage1-filter@6",
            "consensus": "eval-macrocycle-orthogonal-consensus@2",
        },
    },
    "macrocycle_disulfide_fixed_receptor": {
        "chemistry": "disulfide",
        "fixed_receptor": True,
        "applicable_scope": "complex_site_and_pose",
        "operator_versions": {
            "gx_struct_math": _sm.OPERATOR_VERSION if _sm else "gx_struct_math/1.0.0",
            "stage1": "macrocycle-stage1-filter@6",
            "consensus": "eval-macrocycle-orthogonal-consensus@2",
        },
    },
    "linear_protein_binder_fixed_receptor": {
        "chemistry": "linear",
        "fixed_receptor": True,
        "applicable_scope": "globular_protein_binder",
        "operator_versions": {
            "gx_struct_math": _sm.OPERATOR_VERSION if _sm else "gx_struct_math/1.0.0",
            "eval_card": "eval-protein-binder-standard@2",
        },
    },
}

_RUN_DDL = """
CREATE TABLE IF NOT EXISTS p0_design_charters (
    run_id TEXT PRIMARY KEY,
    charter_id TEXT NOT NULL UNIQUE,
    schema_version TEXT NOT NULL DEFAULT 'gx.design_charter/1',
    preset_id TEXT,
    comparison_mode TEXT NOT NULL CHECK (
        comparison_mode IN ('exploratory', 'preset_matched', 'novel_formal_comparison')
    ),
    target_spec_ref TEXT,
    target_spec_sha256 TEXT,
    evaluation_criteria_ref TEXT,
    evaluation_criteria_sha256 TEXT,
    chemistry_and_scope_json TEXT NOT NULL,
    operator_versions_json TEXT NOT NULL,
    comparison_intent_json TEXT NOT NULL,
    diff_confirmed INTEGER NOT NULL DEFAULT 1,
    archived_at TEXT,
    archive_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

_SITE_ARCHIVE_DDL = """
CREATE TABLE IF NOT EXISTS site_charter_archive (
    archive_id TEXT PRIMARY KEY,
    charter_id TEXT NOT NULL,
    source_run_id TEXT NOT NULL,
    preset_id TEXT,
    promotion_status TEXT NOT NULL DEFAULT 'archived_candidate' CHECK (
        promotion_status IN ('archived_candidate', 'domain_default', 'retracted')
    ),
    charter_config_json TEXT NOT NULL,
    operator_versions_json TEXT NOT NULL,
    applicability_scope_json TEXT NOT NULL,
    positive_hit_count INTEGER NOT NULL DEFAULT 0,
    negative_hit_count INTEGER NOT NULL DEFAULT 0,
    attribution_proof_json TEXT,
    tokens_used INTEGER NOT NULL DEFAULT 0,
    archived_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_site_charter_archive_scope
    ON site_charter_archive(promotion_status, preset_id, archived_at);
"""


def ensure_run_tables(conn: sqlite3.Connection) -> None:
    conn.execute(_RUN_DDL)


def _connect_archive(db_path: str | Path, *, create: bool = True) -> sqlite3.Connection | None:
    p = Path(db_path)
    if not create and not p.is_file():
        return None
    try:
        if create:
            p.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(p), timeout=5.0)
        conn.row_factory = sqlite3.Row
        if create:
            conn.executescript(_SITE_ARCHIVE_DDL)
        return conn
    except (OSError, sqlite3.Error):
        return None


def _resolve_artifact_sha(conn: sqlite3.Connection, run_id: str, artifact_ref: str | None) -> str | None:
    if not artifact_ref:
        return None
    row = conn.execute(
        "SELECT sha256 FROM artifacts WHERE run_id=? AND artifact_ref=?",
        (run_id, artifact_ref),
    ).fetchone()
    return str(row["sha256"]) if row and row["sha256"] else None


def create_pointer_charter(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    target_spec_ref: str | None = None,
    target_spec_sha256: str | None = None,
    evaluation_criteria_ref: str | None = None,
    evaluation_criteria_sha256: str | None = None,
    chemistry: str = "head_to_tail_amide",
    fixed_receptor: bool = True,
    applicable_scope: str = "complex_site_and_pose",
    preset_id: str | None = None,
    operator_versions: Mapping[str, str] | None = None,
    comparison_mode: str | None = None,
    diff_summary: str | None = None,
    diff_confirmed: bool | None = None,
) -> dict[str, Any]:
    """Create or update a 5-slot pointer DesignCharter reusing TargetSpec and Criteria by SHA.

    - Exploratory and preset-matched tasks require 0 new forms and 0 extra confirmation (`diff_confirmed=True`).
    - Novel formal comparisons (`comparison_mode='novel_formal_comparison'`) record a single
      lightweight diff-intent confirmation (`requires_diff_confirmation=True`).
    """
    ts_sha = target_spec_sha256 or _resolve_artifact_sha(conn, run_id, target_spec_ref)
    ec_sha = evaluation_criteria_sha256 or _resolve_artifact_sha(conn, run_id, evaluation_criteria_ref)

    # Auto-match known preset if preset_id not supplied
    matched_preset = preset_id if preset_id in KNOWN_PRESETS else None
    if matched_preset is None:
        for pid, pcfg in KNOWN_PRESETS.items():
            if (
                pcfg["chemistry"] == chemistry
                and bool(pcfg["fixed_receptor"]) == bool(fixed_receptor)
                and pcfg["applicable_scope"] == applicable_scope
            ):
                matched_preset = pid
                break

    default_ops = dict(KNOWN_PRESETS[matched_preset]["operator_versions"]) if matched_preset else {
        "gx_struct_math": _sm.OPERATOR_VERSION if _sm else "gx_struct_math/1.0.0",
    }
    if operator_versions:
        default_ops.update({str(k): str(v) for k, v in operator_versions.items()})

    if comparison_mode is None:
        comparison_mode = "preset_matched" if matched_preset else "exploratory"
    if comparison_mode not in COMPARISON_MODES:
        raise ValueError(f"Unsupported comparison_mode {comparison_mode!r}")

    requires_confirm = (comparison_mode == "novel_formal_comparison")
    confirmed = (not requires_confirm) if diff_confirmed is None else bool(diff_confirmed)

    # 5 compact slots
    slot1_target = {"artifact_ref": target_spec_ref, "sha256": ts_sha}
    slot2_criteria = {"artifact_ref": evaluation_criteria_ref, "sha256": ec_sha}
    slot3_chem_scope = {
        "chemistry": chemistry,
        "fixed_receptor": bool(fixed_receptor),
        "applicable_scope": applicable_scope,
        "preset_id": matched_preset,
    }
    slot4_operators = default_ops
    slot5_intent = {
        "mode": comparison_mode,
        "requires_diff_confirmation": requires_confirm,
        "diff_confirmed": confirmed,
        "diff_summary": diff_summary or (
            "Matches known site preset; 0 extra forms required."
            if comparison_mode == "preset_matched"
            else ("Exploratory run; 0 extra forms required." if comparison_mode == "exploratory" else "Novel formal comparison diff pending confirmation.")
        ),
        "new_forms_required": 0,
        "extra_approvals_required": 0,
    }

    charter_id = "chr_" + ids.sha256_of_obj([
        run_id, slot1_target, slot2_criteria, slot3_chem_scope, slot4_operators, comparison_mode,
    ])[:24]
    now = clock.now_iso()

    def _write(tx: sqlite3.Connection) -> None:
        ensure_run_tables(tx)
        tx.execute(
            """INSERT INTO p0_design_charters(
                run_id, charter_id, schema_version, preset_id, comparison_mode,
                target_spec_ref, target_spec_sha256, evaluation_criteria_ref, evaluation_criteria_sha256,
                chemistry_and_scope_json, operator_versions_json, comparison_intent_json,
                diff_confirmed, created_at, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(run_id) DO UPDATE SET
                charter_id=excluded.charter_id,
                preset_id=excluded.preset_id,
                comparison_mode=excluded.comparison_mode,
                target_spec_ref=excluded.target_spec_ref,
                target_spec_sha256=excluded.target_spec_sha256,
                evaluation_criteria_ref=excluded.evaluation_criteria_ref,
                evaluation_criteria_sha256=excluded.evaluation_criteria_sha256,
                chemistry_and_scope_json=excluded.chemistry_and_scope_json,
                operator_versions_json=excluded.operator_versions_json,
                comparison_intent_json=excluded.comparison_intent_json,
                diff_confirmed=excluded.diff_confirmed,
                updated_at=excluded.updated_at""",
            (
                run_id,
                charter_id,
                CHARTER_SCHEMA,
                matched_preset,
                comparison_mode,
                target_spec_ref,
                ts_sha,
                evaluation_criteria_ref,
                ec_sha,
                ids.canonical_json(slot3_chem_scope),
                ids.canonical_json(slot4_operators),
                ids.canonical_json(slot5_intent),
                1 if confirmed else 0,
                now,
                now,
            ),
        )

    if conn.in_transaction:
        _write(conn)
    else:
        with store.transaction(conn, transaction_owner="DesignCharter", operation="save_charter", run_id=run_id) as tx:
            _write(tx)

    return {
        "schema": CHARTER_SCHEMA,
        "charter_id": charter_id,
        "run_id": run_id,
        "slots": {
            "target_spec": slot1_target,
            "evaluation_criteria": slot2_criteria,
            "chemistry_and_scope": slot3_chem_scope,
            "operator_versions": slot4_operators,
            "comparison_intent": slot5_intent,
        },
        "diff_confirmed": confirmed,
    }


def confirm_comparison_diff(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    diff_summary: str,
    confirmed_by: str = "lead",
) -> dict[str, Any]:
    """Confirm the single diff-intent record for a novel formal comparison."""
    now = clock.now_iso()
    with store.transaction(conn, transaction_owner="DesignCharter", operation="confirm_diff", run_id=run_id) as tx:
        ensure_run_tables(tx)
        row = tx.execute("SELECT * FROM p0_design_charters WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            raise ValueError(f"No DesignCharter registered for run {run_id}")
        intent = json.loads(row["comparison_intent_json"])
        intent["diff_confirmed"] = True
        intent["diff_summary"] = str(diff_summary)
        intent["confirmed_by"] = confirmed_by
        intent["confirmed_at"] = now
        tx.execute(
            "UPDATE p0_design_charters SET comparison_intent_json=?, diff_confirmed=1, updated_at=? WHERE run_id=?",
            (ids.canonical_json(intent), now, run_id),
        )
    return get_charter(conn, run_id)  # type: ignore[return-value]


def get_charter(conn: sqlite3.Connection, run_id: str) -> dict[str, Any] | None:
    try:
        row = conn.execute("SELECT * FROM p0_design_charters WHERE run_id=?", (run_id,)).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    return {
        "schema": row["schema_version"],
        "charter_id": row["charter_id"],
        "run_id": row["run_id"],
        "preset_id": row["preset_id"],
        "comparison_mode": row["comparison_mode"],
        "diff_confirmed": bool(row["diff_confirmed"]),
        "archived_at": row["archived_at"],
        "archive_id": row["archive_id"],
        "slots": {
            "target_spec": {"artifact_ref": row["target_spec_ref"], "sha256": row["target_spec_sha256"]},
            "evaluation_criteria": {
                "artifact_ref": row["evaluation_criteria_ref"],
                "sha256": row["evaluation_criteria_sha256"],
            },
            "chemistry_and_scope": json.loads(row["chemistry_and_scope_json"]),
            "operator_versions": json.loads(row["operator_versions_json"]),
            "comparison_intent": json.loads(row["comparison_intent_json"]),
        },
    }


def archive_on_closeout(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    site_archive_path: str | Path,
    evidence_table: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """0-token programmatic auto-archival on first-run closeout.

    Records charter config, operator versions, applicability scope, and positive/negative hit counts
    into `site_charters.db` with `promotion_status='archived_candidate'` (NEVER auto-promoted to
    domain default without cross-run attribution proof).
    """
    charter = get_charter(conn, run_id)
    if charter is None:
        return None

    pos_hits = 0
    neg_hits = 0
    if isinstance(evidence_table, Mapping):
        facts = evidence_table.get("summary_facts") or {}
        pos_hits = len(facts.get("promotable_candidates") or ())
        mols = evidence_table.get("molecule_adjudications") or ()
        if mols:
            neg_hits = sum(1 for m in mols if m.get("molecule_verdict") in ("UNMET", "CONTRADICTED", "REJECTED"))
        else:
            neg_hits = int(facts.get("unmet_checks_count") or 0) + int(facts.get("contradicted_checks_count") or 0)

    archive_id = "arch_" + ids.sha256_of_obj([charter["charter_id"], run_id])[:24]
    now = clock.now_iso()
    slots = charter["slots"]
    site_conn = _connect_archive(site_archive_path, create=True)
    if site_conn is None:
        return None
    with closing(site_conn):
        with site_conn:
            site_conn.execute(
                """INSERT INTO site_charter_archive(
                    archive_id, charter_id, source_run_id, preset_id, promotion_status,
                    charter_config_json, operator_versions_json, applicability_scope_json,
                    positive_hit_count, negative_hit_count, tokens_used, archived_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(archive_id) DO UPDATE SET
                    positive_hit_count=excluded.positive_hit_count,
                    negative_hit_count=excluded.negative_hit_count,
                    updated_at=excluded.updated_at""",
                (
                    archive_id,
                    charter["charter_id"],
                    run_id,
                    charter.get("preset_id"),
                    "archived_candidate",  # NEVER auto-promoted to domain_default on first run!
                    ids.canonical_json(slots),
                    ids.canonical_json(slots["operator_versions"]),
                    ids.canonical_json(slots["chemistry_and_scope"]),
                    pos_hits,
                    neg_hits,
                    0,  # Strictly 0 LLM tokens
                    now,
                    now,
                ),
            )

    def _mark(tx: sqlite3.Connection) -> None:
        ensure_run_tables(tx)
        tx.execute(
            "UPDATE p0_design_charters SET archived_at=?, archive_id=?, updated_at=? WHERE run_id=?",
            (now, archive_id, now, run_id),
        )

    if conn.in_transaction:
        _mark(conn)
    else:
        with store.transaction(conn, transaction_owner="DesignCharter", operation="mark_archived", run_id=run_id) as tx:
            _mark(tx)

    return {
        "archive_id": archive_id,
        "charter_id": charter["charter_id"],
        "source_run_id": run_id,
        "promotion_status": "archived_candidate",
        "auto_promoted_to_domain_default": False,
        "tokens_used": 0,
        "positive_hit_count": pos_hits,
        "negative_hit_count": neg_hits,
        "operator_versions": slots["operator_versions"],
        "applicability_scope": slots["chemistry_and_scope"],
    }


def retrieve_archived_charters(
    site_archive_path: str | Path,
    *,
    chemistry: str | None = None,
    fixed_receptor: bool | None = None,
    applicable_scope: str | None = None,
    preset_id: str | None = None,
    include_candidates: bool = True,
) -> list[dict[str, Any]]:
    """Retrieve matching archived charters for a subsequent run (0 tokens, read-only)."""
    site_conn = _connect_archive(site_archive_path, create=False)
    if site_conn is None:
        return []
    out: list[dict[str, Any]] = []
    with closing(site_conn):
        statuses = ("domain_default", "archived_candidate") if include_candidates else ("domain_default",)
        placeholders = ",".join("?" for _ in statuses)
        rows = site_conn.execute(
            f"SELECT * FROM site_charter_archive WHERE promotion_status IN ({placeholders}) ORDER BY archived_at DESC",
            statuses,
        ).fetchall()
        for r in rows:
            scope = json.loads(r["applicability_scope_json"])
            if preset_id is not None and r["preset_id"] != preset_id:
                continue
            if chemistry is not None and scope.get("chemistry") != chemistry:
                continue
            if fixed_receptor is not None and bool(scope.get("fixed_receptor")) != bool(fixed_receptor):
                continue
            if applicable_scope is not None and scope.get("applicable_scope") != applicable_scope:
                continue
            out.append({
                "archive_id": r["archive_id"],
                "charter_id": r["charter_id"],
                "source_run_id": r["source_run_id"],
                "preset_id": r["preset_id"],
                "promotion_status": r["promotion_status"],
                "is_domain_default": r["promotion_status"] == "domain_default",
                "charter_config": json.loads(r["charter_config_json"]),
                "operator_versions": json.loads(r["operator_versions_json"]),
                "applicability_scope": scope,
                "positive_hit_count": int(r["positive_hit_count"]),
                "negative_hit_count": int(r["negative_hit_count"]),
                "tokens_used": int(r["tokens_used"]),
                "archived_at": r["archived_at"],
            })
    return out


def promote_to_domain_default(
    site_archive_path: str | Path,
    *,
    archive_id: str,
    cross_run_attribution_proof: Mapping[str, Any],
) -> dict[str, Any]:
    """Promote an archived charter to `domain_default` ONLY with verified cross-run attribution proof."""
    distinct_runs = int(cross_run_attribution_proof.get("distinct_runs") or 0)
    attr_ok = bool(cross_run_attribution_proof.get("attribution_verified"))
    controls_ok = bool(cross_run_attribution_proof.get("controls_verified"))
    if distinct_runs < 2 or not attr_ok or not controls_ok:
        raise ValueError(
            "Cannot promote charter to domain_default without cross-run attribution proof "
            "(requires distinct_runs >= 2, attribution_verified=True, controls_verified=True)."
        )
    site_conn = _connect_archive(site_archive_path, create=False)
    if site_conn is None:
        raise RuntimeError(f"Charter archive unavailable at {site_archive_path}")
    now = clock.now_iso()
    with closing(site_conn):
        with site_conn:
            cur = site_conn.execute(
                "UPDATE site_charter_archive SET promotion_status='domain_default', "
                "attribution_proof_json=?, updated_at=? WHERE archive_id=?",
                (ids.canonical_json(dict(cross_run_attribution_proof)), now, archive_id),
            )
            if cur.rowcount == 0:
                raise ValueError(f"Unknown archived charter {archive_id}")
    return {"archive_id": archive_id, "promotion_status": "domain_default", "promoted_at": now}
