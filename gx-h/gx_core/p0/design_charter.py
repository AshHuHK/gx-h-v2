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

from ..artifacts import ArtifactService
from ..domain import clock, ids
from ..errors import GxError
from . import seat_routing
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
    adopted = seat_routing.adopted_branch_versions(conn, run_id, "run")

    def run_pointer(role):
        if pin := adopted.get(role):
            return pin["artifact_ref"], pin["artifact_sha256"]
        # Older runs may have only their original publications. An unresolved
        # choice between two branch-specific versions has no run-wide pointer.
        rows = conn.execute("""SELECT artifact_ref, sha256 FROM artifacts WHERE
            run_id=? AND published=1 AND kind IN (?, ?) ORDER BY rowid LIMIT 2""",
            (run_id, role, f"gx_{role}")).fetchall()
        return rows[0] if len(rows) == 1 else None

    ts_row = run_pointer("target_spec")
    ec_row = run_pointer("evaluation_criteria")
    if not ts_row and not ec_row and (not seat_routing._has_table(conn, "v6_goals") or not conn.execute(
        "SELECT 1 FROM v6_goals WHERE run_id=?", (run_id,)).fetchone()):
        return None
    # Presence of a structure, a protein-related Goal or an evaluation file
    # alone cannot establish topology or whether the receptor is fixed.
    scope = {}
    if ts_row:
        # The run compatibility pointer uses the declaration sealed at adoption.
        event = conn.execute("""SELECT json_extract(payload_json,'$.declared_scope') FROM events
            WHERE run_id=? AND kind='v6.governing_version.adopted'
              AND json_extract(payload_json,'$.artifact_ref')=?
              AND json_type(payload_json,'$.declared_scope')='object'
            ORDER BY event_id DESC LIMIT 1""", (run_id, ts_row[0])).fetchone()
        if event:
            scope = json.loads(event[0])
        elif not conn.in_transaction:
            scope = declared_scope(read_condition_doc(ArtifactService(conn), ts_row[0]))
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
        **scope,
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
    chemistry: str | None = None,
    fixed_receptor: bool | None = None,
    applicable_scope: str | None = None,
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
    preset = KNOWN_PRESETS.get(matched_preset, {})
    chemistry = chemistry or preset.get("chemistry", "general")
    applicable_scope = applicable_scope or preset.get("applicable_scope", "general_research")
    fixed_receptor = preset.get("fixed_receptor") if fixed_receptor is None else fixed_receptor
    if matched_preset is None:
        for pid, pcfg in KNOWN_PRESETS.items():
            if (
                pcfg["chemistry"] == chemistry
                and pcfg["fixed_receptor"] == fixed_receptor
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
        "fixed_receptor": fixed_receptor,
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
        pos_hits = len(facts.get("promotable_scope_labels", facts.get("promotable_candidates")) or ())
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
            if fixed_receptor is not None and scope.get("fixed_receptor") != fixed_receptor:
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


def read_condition_doc(assets, ref):
    from .scientific_units import json_decimal
    try:
        doc = json.loads(assets.read_bytes(ref), parse_float=json_decimal)
    except (GxError, OSError, ValueError):
        return {}
    return doc if isinstance(doc, Mapping) else {}


def declared_scope(target):
    """Project the target author's explicit declarations; presence of a structure is insufficient."""
    from .handoff_adapters import extract_chemistry_kind
    constraints = target.get("design_constraints") if isinstance(target, Mapping) else None
    if not isinstance(constraints, Mapping):
        return {}
    chemistry = extract_chemistry_kind(constraints.get("chemistry"))
    return {key: value for key, value in (
        ("chemistry", chemistry), ("fixed_receptor", constraints.get("fixed_receptor")),
        ("applicable_scope", constraints.get("applicable_scope"))) if value is not None}


def freeze_branch_versions(conn, run_id, graph, ops, adoptions, visible_refs, decision_ref):
    """Version the adopted research materials in the existing immutable graph and node spec."""
    fresh = {(a["branch_id"], a["artifact_role"]): a for a in adoptions}
    touched = {op["spec"]["branch"] for op in ops if op["spec"]["op"] in {"open_branch", "add_node"}}
    touched.update(scope for scope, _ in fresh)
    if any(scope == "run" for scope, _ in fresh):
        touched.update(graph["branches"])
    for branch in touched.intersection(graph["branches"]):
        spec = graph["branches"][branch]
        pins = seat_routing.adopted_branch_versions(conn, run_id, branch)
        for (scope, role), update in fresh.items():
            if scope == branch or (scope == "run" and pins.get(role, {}).get("branch_id", "run") == "run"):
                if scope == "run" and (branch, role) in fresh:
                    continue
                pins[role] = update
        versions = {role: {"artifact_ref": p["artifact_ref"], "sha256": p["artifact_sha256"],
                           "branch": p["branch_id"], "decision_ref": p.get("decision_ref", decision_ref)}
                    for role, p in sorted(pins.items()) if role in seat_routing.RESEARCH_ROLES}
        if versions:
            spec["research_versions"] = versions
    for op in ops:
        spec = op["spec"]
        if spec["op"] == "add_node" and (pins := graph["branches"][spec["branch"]].get("research_versions")):
            visible = {k: p for k, p in pins.items() if p["artifact_ref"] in visible_refs}
            if visible:
                spec["research_versions"] = visible
                graph["nodes"][spec["node"]]["research_versions"] = visible


def declared_conditions(doc):
    from adapters.scientific.condition_fields import condition_fields
    fields = condition_fields(doc)
    if not isinstance(fields, Mapping):
        return {}
    return {key: {k: value[k] for k in ("role", "required_value", "unit", "quantity_kind") if k in value}
            for key, value in fields.items() if isinstance(value, Mapping) and "required_value" in value}


def _parameter_subscription(condition, raw_parameter, fixed_unit):
    """Resolve the scalar once. The receipt retains the original and its unit declaration."""
    from .scientific_units import convert_value, numeric_value, physical_quantity, unit_spec, worker_scalar
    expected = condition["required_value"]
    source_unit = condition.get("unit") or fixed_unit
    kind = condition.get("quantity_kind")
    record = {"required_value": expected, "bound_parameter": raw_parameter}
    if source_unit is None and numeric_value(expected) is None:
        return record, record
    value = convert_value(raw_parameter, source_unit, fixed_unit, quantity_kind=kind)
    required = physical_quantity(expected, source_unit, kind)
    record.update(source_unit=source_unit, parameter_unit=fixed_unit, raw_parameter=raw_parameter)
    if value is None or required is None:
        target = unit_spec(fixed_unit, kind)
        record["unit_status"] = ("UNIT_INCOMPATIBLE" if required and target and required["kind"] != target[1]
                                 else "UNIT_UNKNOWN")
        return record, record
    record.update(unit_status="RESOLVED", bound_parameter=worker_scalar(value))
    return record, {"required": required, "parameter": physical_quantity(value, fixed_unit, kind)}


def condition_slice(conn, branch_id, versions, entries, parameters, projections, *, parameter_units=None):
    """Keep original versions for attribution. Only bound ports and parameters enter the slice."""
    if not versions and not projections:
        return None
    versions = versions or {}
    source = versions.get("research_conditions")
    conditions = declared_conditions(read_condition_doc(ArtifactService(conn), source["artifact_ref"])) if source else {}
    roles_by_ref = {}
    for role, pin in versions.items():
        roles_by_ref.setdefault(pin["artifact_ref"], []).append(role)

    def bound_role(port, ref):
        roles = roles_by_ref.get(ref, ())
        if port in roles:
            return port
        return roles[0] if len(roles) == 1 else None

    ports = {entry["role"]: {"source_role": bound_role(entry["role"], entry["artifact_ref"]), "sha256": entry["sha256"]}
             for entry in entries if entry["artifact_ref"] in roles_by_ref}
    subscribed, physical = {}, {}
    parameter_units = parameter_units or {}
    for name in conditions.keys() & parameters.keys():
        fixed_unit = parameter_units.get(name)
        subscribed[name], physical[name] = _parameter_subscription(conditions[name], parameters[name], fixed_unit)
    for port, view in projections.items():
        role = bound_role(port, view["source_ref"])
        ports[port] = {"source_role": role, "sha256": view["slice_sha256"], "adapter": view["adapter"]}
        if role == "research_conditions":
            for field in view["fields"]:
                if field not in subscribed:
                    subscribed[field] = physical[field] = {"required_value": conditions.get(field, {}).get("required_value")}
    inputs = {"ports": ports, "parameters": physical}
    kinds = {k: field["quantity_kind"] for k, field in conditions.items() if field.get("quantity_kind") is not None}
    worker_digest = ids.sha256_of_obj(inputs)
    identity = {"slice_sha256": worker_digest}
    if kinds:
        identity.update(worker_slice_sha256=worker_digest, slice_sha256=ids.sha256_of_obj(dict(inputs, quantity_kinds=kinds)))
    return {"schema": "gx.research_condition_slice/1", "branch_id": branch_id, "versions": versions, "conditions": conditions,
            "bound_ports": ports, "projected_inputs": projections, "subscribed": subscribed, **identity}


def _reading_scope(condition, reading, *, required_unit, implicit_unit, missing):
    from .scientific_units import canonical_quantity, convert_value, numeric_value, same_value
    if reading is None:
        return missing, None
    observed, unit = ((reading.get("value"), reading.get("unit"))
                      if isinstance(reading, Mapping) else (reading, implicit_unit))
    expected = condition["required_value"]
    if not required_unit and not unit and numeric_value(expected) is None:
        return ("MATCH" if same_value(expected, observed) else "MISMATCH"), None
    kind = condition.get("quantity_kind")
    required = canonical_quantity(expected, required_unit, kind)
    actual = canonical_quantity(observed, unit, reading.get("quantity_kind") if isinstance(reading, Mapping) else None)
    if required is None or actual is None:
        return "UNASSESSED", "UNIT_UNKNOWN"
    if actual["kind"] != required["kind"]:
        return "MISMATCH", None
    if "quantity_kind" in required:
        # Temperature intervals and pH can carry their kind in the unit itself.
        # A Pint dimensionality vector alone cannot establish a scientific kind.
        observed_kind = actual.get("quantity_kind", actual["kind"])
        if isinstance(observed_kind, dict):
            return "UNASSESSED", "QUANTITY_KIND_UNKNOWN"
        if observed_kind != required["quantity_kind"]:
            return "MISMATCH", None
    if actual["value"] == required["value"] and actual["unit"] == required["unit"]:
        return "MATCH", None
    # A nonterminating physical conversion reaches the worker as an exact
    # decimal argv literal. Compare in that wire unit at the same precision.
    equivalent = numeric_value(observed) == convert_value(
        expected, required_unit, unit, quantity_kind=kind)
    return ("MATCH" if equivalent else "MISMATCH"), None


def condition_readings(subscription, *, model_inputs, observations):
    """Model use and independent observations are separate, explicitly evidenced facts."""
    from adapters.scientific.condition_fields import intrinsic_scale
    readings = {}
    for name, condition in subscription["conditions"].items():
        intrinsic = intrinsic_scale(name, condition)
        worker_unit = subscription.get("subscribed", {}).get(name, {}).get("parameter_unit") or intrinsic
        record = dict(condition, model_input=model_inputs.get(name), observed=observations.get(name))
        for prefix, reading, implicit_unit, missing in (
                ("model", record["model_input"], worker_unit, "UNKNOWN"),
                ("observation", record["observed"], intrinsic, "UNASSESSED")):
            status, reason = _reading_scope(condition, reading, required_unit=condition.get("unit") or worker_unit,
                                            implicit_unit=implicit_unit, missing=missing)
            record[prefix + "_scope"] = status
            if reason:
                record[prefix + "_reason"] = reason
        readings[name] = record
    return readings


def collect_condition_facts(subscription, prepared_outputs):
    """Read condition attestations from outputs with a signed nature and original input pins.

    The worker's conditioned_on list identifies features used in inference. A formal
    observed output can independently record its measured_conditions. An analysis or
    arbitrary input that happens to contain these keys cannot attest either fact.
    """
    from ..artifacts.tabular import parsed_content_type
    from adapters.scientific.condition_fields import intrinsic_scale
    from .scientific_units import canonical_quantity, json_decimal, same_value
    actual, observed, evidence = {}, {}, []
    identities, conflicts = {}, set()
    if not subscription["conditions"]:
        return {}, []
    for output, prepared, _ in prepared_outputs:
        nature = output.get("nature")
        if nature not in ("model_prediction", "observed"):
            continue
        media = parsed_content_type(prepared.media_type).get_content_type()
        if media != "application/json" and not media.endswith("+json"):
            continue
        try:
            doc = json.loads(prepared.staged_path.read_bytes(), parse_float=json_decimal)
        except (ValueError, OSError):
            continue
        if not isinstance(doc, dict):
            continue
        used = doc.get("conditioned_on")
        if nature == "model_prediction" and isinstance(used, list):
            values = {k: doc[k] for k in used if isinstance(k, str) and k in doc}
            destination = actual
        elif nature == "observed" and isinstance(doc.get("measured_conditions"), dict):
            values = doc["measured_conditions"]
            destination = observed
        else:
            continue
        values = {k: v for k, v in values.items() if k in subscription["conditions"]}
        if values:
            for key, value in values.items():
                intrinsic = intrinsic_scale(key, subscription["conditions"][key])
                implicit_unit = (subscription.get("subscribed", {}).get(key, {}).get("parameter_unit") or intrinsic
                                 if nature == "model_prediction" else intrinsic)
                field = value if isinstance(value, Mapping) else {"value": value, "unit": implicit_unit}
                identity = canonical_quantity(field.get("value"), field.get("unit"), field.get("quantity_kind"))
                identity = identity if identity is not None else value
                slot = (nature, key)
                if slot in identities and not same_value(identities[slot], identity):
                    conflicts.add(slot)
                    destination[key] = None
                elif slot not in identities:
                    identities[slot] = identity
                    destination[key] = value
            evidence.append({"output": output["output_name"], "sha256": output["sha256"],
                             "nature": nature, "values": values})
    readings = condition_readings(subscription, model_inputs=actual, observations=observed)
    for nature, key in conflicts:
        prefix = "model" if nature == "model_prediction" else "observation"
        readings[key][prefix + "_reason"] = "CONFLICTING_READINGS"
    return readings, evidence


def _same_requirement(earlier, later):
    if earlier is None or later is None:
        return earlier is later
    if earlier.get("quantity_kind") != later.get("quantity_kind"):
        return False
    fields = ("required_value", "unit")
    from .scientific_units import same_value
    if all(same_value(earlier.get(k), later.get(k)) for k in fields):
        return True
    status, _ = _reading_scope(earlier, {"value": later["required_value"], "unit": later.get("unit"),
                                         "quantity_kind": later.get("quantity_kind")},
                               required_unit=earlier.get("unit"), implicit_unit=None, missing="UNKNOWN")
    return status == "MATCH"


def _changed_scope(conn, run_id, cursor, facts):
    """Compare only the job's subscribed fields with immutable adoption events visible here."""
    changed = {}
    for role in facts.get("subscribed_roles", ()):
        original = facts["versions"][role]
        current = conn.execute("""SELECT payload_json FROM events WHERE run_id=?
            AND kind='v6.governing_version.adopted' AND subject_id IN (?, 'run') AND event_id<=?
            AND json_extract(payload_json, '$.artifact_role')=?
            ORDER BY (subject_id=?) DESC, event_id DESC LIMIT 1""",
            (run_id, facts["branch_id"], cursor, role, facts["branch_id"])).fetchone()
        if not current:
            continue
        latest = json.loads(current[0])
        if original["sha256"] == latest["artifact_sha256"]:
            continue
        if role == "research_conditions":
            fields = latest.get("declared_conditions", {})
            affected = sorted(k for k in facts["condition_dependencies"]
                              if not _same_requirement(facts["conditions"].get(k), fields.get(k)))
            if not affected:
                continue
        else:
            affected = [role]
        changed[role] = {"original_ref": original["artifact_ref"], "current_ref": latest["artifact_ref"],
                         "affected": affected}
    return changed


def settlement_view(conn, run_id, through_cursor, *, job_ids):
    """Recover the exact settlement references visible at the specified event (visible jobs only)."""
    if not job_ids:
        return []
    from . import manifest, upcasters, v62_outputs
    claim_jobs = set(v62_outputs.declared_claim_jobs(conn, run_id, job_ids))
    rows = conn.execute("""SELECT subject_id, event_id, new_state, json_extract(payload_json, '$.scientific_settlement')
        FROM events WHERE run_id=? AND kind='job.transition' AND event_id<=?
          AND subject_id IN (SELECT value FROM json_each(?))
          AND (json_type(payload_json, '$.scientific_settlement')='object' OR
               (new_state IN ('FAILED','CANCELLED','SUCCEEDED') AND subject_id IN (SELECT value FROM json_each(?)))) ORDER BY event_id""",
        (run_id, through_cursor, ids.canonical_json(list(job_ids)), ids.canonical_json(sorted(claim_jobs)))).fetchall()
    from . import v621_policy
    from .v62_sources import EvidenceQuery
    query = EvidenceQuery(conn, run_id, through_cursor, v621_policy.pinned(conn, run_id), "LEAD")
    results = []
    failed_attempts = {}
    settled_claim_jobs = set()
    for job, cursor, state, item in rows:
        facts = dict(json.loads(item) if item else {}, job_id=job, settlement_event_id=cursor)
        if job in claim_jobs:
            settled_claim_jobs.add(job)
            sealed = manifest.read_manifest(conn, job)
            admission = v62_outputs.admission_claim_bindings(conn, sealed["admission"])
            owner = admission.get("owner") or {}
            # Reuse the admitted computation identity. Input instances, the branch and the
            # complete scientific contract distinguish independent work with identical bytes.
            retry_key = None
            if owner.get("exec_key"):
                retry_key = (owner.get("branch_id"), owner["exec_key"],
                             tuple(sorted((i["role"], i["artifact_ref"]) for i in admission["inputs"])),
                             ids.canonical_json(admission["science_contract"]))
            if state in ("FAILED", "CANCELLED"):
                facts["required_claim_assessments"] = v62_outputs.assess_required_claims(admission, (), worker_state=state)
                if retry_key:
                    failed_attempts.setdefault(retry_key, []).append(facts)
            elif state == "SUCCEEDED":
                from functools import partial
                from .v62_sources import permits_evidence_io
                facts["required_claim_assessments"] = upcasters.unrecorded_claim_assessments(
                    facts.get("required_claim_assessments"),
                    partial(v62_outputs.replay_required_claims, conn, run_id, job,
                            sealed=dict(sealed, admission=admission), through_cursor=through_cursor),
                    partial(permits_evidence_io, conn))
                for prior in failed_attempts.pop(retry_key, ()):
                    prior["superseded_claim_assessments"] = prior["required_claim_assessments"]
                    prior["required_claim_assessments"] = []
                    prior["superseded_by_job_id"] = job
        # The sealed claim remains reproducible at its original scope. Eligibility for
        # the current projection follows the actual input instances at *this* cursor.
        facts["dependency_status"] = {}
        for ref in facts.get("dependency_refs", ()):
            outcome = query.source(ref)
            facts["dependency_status"][ref] = {"status": outcome.status, "reason_code": outcome.reason_code}
        unavailable = {ref: assessment for ref, assessment in facts["dependency_status"].items()
                       if assessment["status"] != "ELIGIBLE"}
        changed = _changed_scope(conn, run_id, through_cursor, facts)
        if unavailable or changed or facts.get("evaluation_error"):
            facts["current_evidence"] = {"status": "UNASSESSED", "unavailable_dependencies": unavailable,
                                         "revised_scope": changed}
        for claim in facts.get("required_claim_assessments", ()):
            deps = list(claim.get("dependency_refs", ()))
            reasons = {result.reason_code for ref in deps if (result := query.source(ref)).status != "ELIGIBLE"}
            if source := claim.get("source_artifact_ref"):
                outcome = query.endpoint_support(source, claim["metric_id"])
                for pin in outcome.provenance_basis.get("inputs", ()):
                    deps.extend((pin["artifact_ref"], *pin.get("dependency_refs", ())))
                claim["dependency_refs"] = sorted(set(deps))
                if outcome.status != "ELIGIBLE":
                    reasons.add(outcome.reason_code)
            if reasons:
                claim.update(status="UNASSESSED", missing_reasons=sorted(reasons))
        results.append(facts)

    # Project bound required-claim slots while a claim-bearing Job is still in flight
    # (SUBMITTING / SUBMITTED / QUEUED / RUNNING), then update the same slot in place upon settlement.
    pending_claim_jobs = sorted(claim_jobs - settled_claim_jobs)
    if pending_claim_jobs:
        inflight_rows = conn.execute(
            """SELECT e.subject_id, e.event_id, e.new_state
               FROM events e
               JOIN (
                   SELECT subject_id, MAX(event_id) AS max_eid
                   FROM events
                   WHERE run_id=? AND kind='job.transition' AND event_id<=?
                     AND subject_id IN (SELECT value FROM json_each(?))
                     AND new_state IN ('SUBMITTING','SUBMITTED','QUEUED','RUNNING','CANCEL_REQUESTED','OUTCOME_UNKNOWN')
                   GROUP BY subject_id
               ) latest ON latest.subject_id=e.subject_id AND latest.max_eid=e.event_id
               ORDER BY e.event_id""",
            (run_id, through_cursor, ids.canonical_json(pending_claim_jobs)),
        ).fetchall()
        for job, cursor, state in inflight_rows:
            sealed = manifest.read_manifest(conn, job, missing_ok=True)
            if not sealed:
                continue
            admission = v62_outputs.admission_claim_bindings(conn, sealed["admission"])
            projected = v62_outputs.assess_required_claims(admission, (), worker_state=state)
            if not projected:
                continue
            for claim in projected:
                deps = list(claim.get("dependency_refs", ()))
                reasons = {result.reason_code for ref in deps if (result := query.source(ref)).status != "ELIGIBLE"}
                if reasons:
                    claim["missing_reasons"] = sorted(set(claim.get("missing_reasons", ())) | reasons)
            results.append({
                "job_id": job,
                "settlement_event_id": cursor,
                "worker_state": state,
                "in_flight": True,
                "dependency_status": {},
                "required_claim_assessments": projected,
            })
    return results


def settled_condition_uses(conn, run_id, cursor, visible_nodes, settlements):
    """Each node's frozen question refers to its physical measurement exactly once."""
    if not visible_nodes:
        return []
    results = {item["job_id"]: item for item in settlements}
    rows = conn.execute("""SELECT e.subject_id, e.event_id, e.payload_json, j.event_id,
        json_extract(a.request_json, '$.binding.research_condition_slice')
        FROM events e JOIN v6_job_attempts a ON a.run_id=e.run_id AND a.node_id=e.subject_id
        JOIN events j ON j.subject_id=json_extract(e.payload_json,'$.job_id') AND j.run_id=e.run_id
          AND j.kind='job.transition' AND j.new_state='SUCCEEDED' AND j.event_id<=e.event_id
        WHERE e.run_id=? AND e.kind='v6.node.settled' AND e.event_id<=?
          AND e.new_state IN ('SUCCEEDED','REUSED')
          AND a.node_id IN (SELECT value FROM json_each(?)) ORDER BY e.event_id""",
        (run_id, cursor, ids.canonical_json(list(visible_nodes))))
    uses = []
    for node, event_id, payload, job_cursor, frozen in rows:
        use = json.loads(payload)
        subscription = json.loads(frozen) if frozen else {}
        if not subscription.get("conditions"):
            continue
        native = results.get(use["job_id"], {}).get("conditions", {})
        readings = condition_readings(subscription, model_inputs={k: v["model_input"] for k, v in native.items()},
                                      observations={k: v["observed"] for k, v in native.items()})
        support = results.get(use["job_id"], {}).get("current_evidence")
        uses.append({**({"current_evidence": support} if support else {}), "node_id": node, "branch_id": use["branch_id"], "job_id": use["job_id"],
                     "source_settlement_event_id": job_cursor, "node_settled_event_id": event_id,
                     "reused_from": use.get("reused_from"), "condition_version": subscription["versions"]["research_conditions"],
                     "conditions": {k: {field: value for field, value in reading.items() if field not in ("model_input","observed")}
                                    for k, reading in readings.items()}})
    return uses
