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
import os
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
            "stage1": "macrocycle-stage1-filter@7",
            "consensus": "eval-macrocycle-orthogonal-consensus@3",
        },
    },
    "macrocycle_disulfide_fixed_receptor": {
        "chemistry": "disulfide",
        "fixed_receptor": True,
        "applicable_scope": "complex_site_and_pose",
        "operator_versions": {
            "gx_struct_math": _sm.OPERATOR_VERSION if _sm else "gx_struct_math/1.0.0",
            "stage1": "macrocycle-stage1-filter@7",
            "consensus": "eval-macrocycle-orthogonal-consensus@3",
        },
    },
    "linear_protein_binder_fixed_receptor": {
        "chemistry": "linear",
        "fixed_receptor": True,
        "applicable_scope": "globular_protein_binder",
        "operator_versions": {
            "gx_struct_math": _sm.OPERATOR_VERSION if _sm else "gx_struct_math/1.0.0",
            "eval_card": "eval-protein-binder-standard@4",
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


def default_site_archive_path(conn: sqlite3.Connection | None = None) -> Path | None:
    """Resolve the default site-level `site_charters.db` path without requiring manual user config.

    Priority:
    1. Explicit `GX_CHARTER_ARCHIVE_PATH` environment variable (if set).
    2. Sibling `site_charters.db` next to the active SQLite `gx.db` file (from `PRAGMA database_list`).
    3. `GX_STATE_DIR/site_charters.db` (if `GX_STATE_DIR` is set).
    """
    env_override = os.environ.get("GX_CHARTER_ARCHIVE_PATH", "").strip()
    if env_override:
        return Path(env_override)
    if conn is not None:
        try:
            for row in conn.execute("PRAGMA database_list").fetchall():
                db_name = str(row[1] or "")
                db_file = str(row[2] or "").strip()
                if db_name == "main" and db_file and db_file != ":memory:":
                    return Path(db_file).resolve().parent / "site_charters.db"
        except sqlite3.Error:
            pass
    state_dir = os.environ.get("GX_STATE_DIR", "").strip()
    if state_dir:
        return Path(state_dir).resolve() / "site_charters.db"
    return None


def _synthesize_charter_from_run_metadata(conn: sqlite3.Connection, run_id: str) -> dict[str, Any] | None:
    """Deterministically materialize a 5-slot pointer charter from existing run artifacts/goal (0 LLM tokens)."""
    ts_row = conn.execute(
        """SELECT artifact_ref, sha256 FROM artifacts
           WHERE run_id=? AND published=1 AND kind IN ('gx_target_spec', 'target_spec')
           ORDER BY rowid DESC LIMIT 1""",
        (run_id,),
    ).fetchone()
    ec_row = conn.execute(
        """SELECT artifact_ref, sha256 FROM artifacts
           WHERE run_id=? AND published=1 AND kind IN ('gx_evaluation_criteria', 'evaluation_criteria')
           ORDER BY rowid DESC LIMIT 1""",
        (run_id,),
    ).fetchone()
    goal_row = None
    try:
        goal_row = conn.execute("SELECT goal FROM v6_goals WHERE run_id=?", (run_id,)).fetchone()
    except sqlite3.Error:
        goal_row = None
    if ts_row is None and ec_row is None and goal_row is None:
        return None

    goal_text = str(goal_row[0] or "").lower() if goal_row else ""
    if "disulfide" in goal_text or "二硫键" in goal_text:
        chemistry = "disulfide"
        scope = "complex_site_and_pose"
    elif any(tok in goal_text for tok in ("macrocycle", "cyclic", "环肽", "大环")):
        chemistry = "head_to_tail_amide"
        scope = "complex_site_and_pose"
    elif any(tok in goal_text for tok in ("binder", "protein", "蛋白", "结合体", "scaffold", "motif")):
        chemistry = "linear"
        scope = "globular_protein_binder"
    else:
        chemistry = "head_to_tail_amide" if (ts_row or ec_row) else "general"
        scope = "complex_site_and_pose" if (ts_row or ec_row) else "general_research"

    # Collect actually used capability versions in this run (0 disk reads)
    ops: dict[str, str] = {"gx_struct_math": _sm.OPERATOR_VERSION if _sm else "gx_struct_math/1.0.0"}
    try:
        for cid, cver in conn.execute(
            "SELECT DISTINCT capability_id, capability_version FROM jobs WHERE run_id=? AND status='SUCCEEDED' ORDER BY rowid ASC",
            (run_id,),
        ).fetchall():
            if cid and cver:
                ops[str(cid)] = f"{cid}@{cver}"
    except sqlite3.Error:
        pass

    return create_pointer_charter(
        conn,
        run_id,
        target_spec_ref=str(ts_row[0]) if ts_row else None,
        target_spec_sha256=str(ts_row[1]) if ts_row else None,
        evaluation_criteria_ref=str(ec_row[0]) if ec_row else None,
        evaluation_criteria_sha256=str(ec_row[1]) if ec_row else None,
        chemistry=chemistry,
        fixed_receptor=(chemistry in ("head_to_tail_amide", "disulfide", "linear")),
        applicable_scope=scope,
        operator_versions=ops,
    )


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
    site_archive_path: str | Path | None = None,
    evidence_table: Mapping[str, Any] | None = None,
    auto_synthesize: bool = True,
) -> dict[str, Any] | None:
    """0-token programmatic auto-archival on closeout with graceful degradation & idempotent backfill.

    Records charter config, operator versions, applicability scope, and positive/negative hit counts
    into `site_charters.db` with `promotion_status='archived_candidate'` (NEVER auto-promoted to
    domain default without cross-run attribution proof).

    If `site_archive_path` is temporarily unavailable, records a deferred status event (`wait_ms=0`,
    does not block closeout) so `backfill_archived_charters_from_closeout` can idempotently replay it.
    """
    charter = get_charter(conn, run_id)
    if charter is None and auto_synthesize:
        charter = _synthesize_charter_from_run_metadata(conn, run_id)
    if charter is None:
        return None

    resolved_path = Path(site_archive_path) if site_archive_path else default_site_archive_path(conn)
    if resolved_path is None:
        return {
            "status": "DEFERRED_NO_ARCHIVE_PATH",
            "archived": False,
            "charter_id": charter["charter_id"],
            "source_run_id": run_id,
            "wait_ms": 0,
            "tokens_used": 0,
        }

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
    site_conn = _connect_archive(resolved_path, create=True)
    if site_conn is None:
        # Cross-run index temporarily unavailable: record deferred status, NEVER block closeout!
        try:
            def _defer(tx: sqlite3.Connection) -> None:
                store.append_event(
                    tx,
                    run_id=run_id,
                    kind="v63.charter.archive_deferred",
                    actor="gx:design_charter",
                    subject_kind="design_charter",
                    subject_id=charter["charter_id"],
                    payload={
                        "archive_id": archive_id,
                        "charter_id": charter["charter_id"],
                        "site_archive_path": str(resolved_path),
                        "reason": "site_archive_unavailable",
                        "wait_ms": 0,
                        "tokens_used": 0,
                    },
                )
            if conn.in_transaction:
                _defer(conn)
            else:
                with store.transaction(conn, transaction_owner="DesignCharter", operation="defer_archive", run_id=run_id) as tx:
                    _defer(tx)
        except Exception:
            pass
        return {
            "status": "DEFERRED_ARCHIVE_UNAVAILABLE",
            "archived": False,
            "archive_id": archive_id,
            "charter_id": charter["charter_id"],
            "source_run_id": run_id,
            "site_archive_path": str(resolved_path),
            "wait_ms": 0,
            "tokens_used": 0,
        }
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
        "status": "ARCHIVED",
        "archived": True,
        "archive_id": archive_id,
        "charter_id": charter["charter_id"],
        "source_run_id": run_id,
        "site_archive_path": str(resolved_path),
        "promotion_status": "archived_candidate",
        "auto_promoted_to_domain_default": False,
        "tokens_used": 0,
        "wait_ms": 0,
        "positive_hit_count": pos_hits,
        "negative_hit_count": neg_hits,
        "operator_versions": slots["operator_versions"],
        "applicability_scope": slots["chemistry_and_scope"],
    }


def backfill_archived_charters_from_closeout(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    site_archive_path: str | Path | None = None,
    evidence_table: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Idempotently backfill a closed run's DesignCharter into `site_charters.db` from its closeout event."""
    close_ev = conn.execute(
        """SELECT event_id FROM events
           WHERE run_id=? AND kind IN ('v6.run.closed', 'v6.run.close_requested', 'v6.decision.committed', 'v63.charter.archive_deferred')
           ORDER BY event_id DESC LIMIT 1""",
        (run_id,),
    ).fetchone()
    if close_ev is None and get_charter(conn, run_id) is None:
        return None
    res = archive_on_closeout(
        conn,
        run_id,
        site_archive_path=site_archive_path,
        evidence_table=evidence_table,
        auto_synthesize=True,
    )
    if isinstance(res, dict):
        res["backfilled_from_event_id"] = int(close_ev[0]) if close_ev else None
    return res


def retrieve_archived_charters(
    site_archive_path: str | Path | None,
    *,
    chemistry: str | None = None,
    fixed_receptor: bool | None = None,
    applicable_scope: str | None = None,
    preset_id: str | None = None,
    include_candidates: bool = True,
    exclude_run_id: str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Retrieve matching archived charters for a subsequent run (0 tokens, read-only, advisory only)."""
    if site_archive_path is None:
        return []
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
            if exclude_run_id and str(r["source_run_id"]) == str(exclude_run_id):
                continue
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
                "advisory_only": True,
                "governs_current_run": False,
                "charter_config": json.loads(r["charter_config_json"]),
                "operator_versions": json.loads(r["operator_versions_json"]),
                "applicability_scope": scope,
                "positive_hit_count": int(r["positive_hit_count"]),
                "negative_hit_count": int(r["negative_hit_count"]),
                "tokens_used": int(r["tokens_used"]),
                "archived_at": r["archived_at"],
            })
            if limit is not None and len(out) >= int(limit):
                break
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
