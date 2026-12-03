"""Module 2: Same-source programmatic evidence table + zero-blocking async closeout audit.

Design invariants:
- Both `REPORT.md` (title, summary, core conclusion, evidence table) and `result.json` are
  generated from the EXACT SAME `gx.evidence_table/1` object (`evidence_table_digest`).
- Exact 4-state row accounting: `MET`, `UNMET` (preserving raw precision and reference pose),
  `UNASSESSED` (not run & no equivalent evidence), and `OBSERVED_NO_THRESHOLD` (value + source
  only; never fabricates `MET`).
- EC4 (`eval-macrocycle-interface-developability@1`) provides an independent interface-physics /
  developability dimension and NEVER overrides an `UNMET` cross-model pose RMSD failure.
- Async closeout audit listens ONLY to existing recommendation events (zero new Lead draft step),
  claims at most 1 per-run ticket in `p0_async_closeout_audits` (independent of fault_triage),
  makes 0 Verifier calls on pure template restatements, and ALWAYS closes with 0 ms wait and 0
  extra model calls when pending/timed-out/stale/second close.
- Disk artifact reads run strictly outside SQLite write transactions.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
from typing import Any, Mapping

from .. import metrics
from ..artifacts import ArtifactService
from ..domain import clock, ids
from ..persistence import store
from . import upgrade_flags

try:
    import gx_struct_math as _sm
except Exception:  # pragma: no cover
    _sm = None

EVIDENCE_TABLE_SCHEMA = "gx.evidence_table/1"
METRIC_STATES = ("MET", "UNMET", "CONTRADICTED", "UNASSESSED", "OBSERVED_NO_THRESHOLD")
EVAL_ROLES = ("candidate_eval", "parent_baseline", "reference_creation", "positive_control")
ORIGIN_KINDS = ("de_novo", "literature_parent", "external_control", "carrier_sequence", "parent_skeleton")
TELEMETRY_PURPOSE = "async_closeout_audit"

EVENT_AUDIT_QUEUED = "v63.closeout_audit.queued"
EVENT_AUDIT_COMPLETED = "v63.closeout_audit.completed"
EVENT_AUDIT_SKIPPED = "v63.closeout_audit.skipped"
EVENT_AUDIT_BYPASSED_ZERO_WAIT = "v63.closeout_audit.bypassed_zero_wait"

_OVERCLAIM_PATTERNS = (
    ("claimed_confirmed_high_affinity", re.compile(
        r"已证实高亲和力|证实了?高亲和力|验证了?高亲和力|高亲和力已证实|高亲和力已验证|"
        r"confirmed\s+high[\s-]affinity|proven\s+high[\s-]affinity|validated\s+high[\s-]affinity|"
        r"established\s+nanomolar\s+affinity", re.I
    )),
    ("claimed_full_validation_pass", re.compile(
        r"全面验证通过|全部标准均?已?通过|完全通过全部|跨模型验证全部通过|完全满足预设标准|"
        r"fully\s+verified|all\s+(?:frozen\s+)?criteria\s+met|passed\s+all\s+(?:validation\s+)?gates", re.I
    )),
    ("claimed_unconditional_promotion", re.compile(
        r"可直接进入临床|无条件推进|完全达标可晋级|unconditionally\s+promotable", re.I
    )),
)

_RECOMMENDATION_SIGNAL = re.compile(
    r"建议|推荐|值得推进|最值得|首选|优先推进|归因|因为|由于|因此推断|亲和力|SPR|实验验证|"
    r"recommend|promot|top\s+candidate|prioritize|attribut|affinity|suggest|exploratory",
    re.I,
)

_PRO_PRO_HEURISTIC = re.compile(r"pro[\s-]*pro|\bPP\b", re.I)
_RUNTIME_OR_SYNTHESIS_ASSERTION = re.compile(
    r"必定|必然|肯定无法合成|无法合成|耗时必然|will\s+certainly\s+fail\s+synthesis|guaranteed\s+runtime",
    re.I,
)


def ensure_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS p0_async_closeout_audits (
            run_id TEXT PRIMARY KEY,
            audit_id TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL CHECK (
                status IN ('QUEUED', 'RUNNING', 'COMPLETED', 'TIMED_OUT', 'STALE', 'SKIPPED_TEMPLATE_ONLY')
            ),
            trigger_event_id INTEGER,
            trigger_kind TEXT NOT NULL,
            draft_version TEXT NOT NULL,
            evidence_table_digest TEXT NOT NULL,
            audit_module_id TEXT,
            seat_category TEXT NOT NULL DEFAULT 'evidence_audit',
            actionable_comment_json TEXT,
            model_calls INTEGER NOT NULL DEFAULT 0,
            close_calls INTEGER NOT NULL DEFAULT 0,
            telemetry_purpose TEXT NOT NULL DEFAULT 'async_closeout_audit',
            created_at TEXT NOT NULL,
            completed_at TEXT,
            updated_at TEXT NOT NULL
        )"""
    )


def _compare(value: float, operator: str, threshold: float) -> bool:
    op = str(operator or "").strip().lower()
    if op in ("<=", "le"):
        return value <= threshold
    if op in ("<", "lt"):
        return value < threshold
    if op in (">=", "ge"):
        return value >= threshold
    if op in (">", "gt"):
        return value > threshold
    if op in ("==", "=", "eq"):
        return math.isclose(value, threshold, rel_tol=0.0, abs_tol=1e-9)
    return False


def _load_published_json(conn: sqlite3.Connection, assets: ArtifactService, run_id: str, ref: str, sha: str | None = None) -> dict[str, Any] | None:
    if conn.in_transaction:
        raise RuntimeError("Read sealed artifacts for evidence_table outside the SQLite writer")
    try:
        raw = assets.read_bytes(ref, expected_sha256=sha)
        doc = json.loads(raw.decode("utf-8"))
        return doc if isinstance(doc, dict) else None
    except Exception:
        return None


def _parse_criteria_doc(doc: Mapping[str, Any], *, ref: str | None = None, sha: str | None = None) -> dict[str, Any]:
    dims = doc.get("dimensions") if isinstance(doc.get("dimensions"), dict) else {}
    pose = dims.get("pose_preservation") or dims.get("pose") or {}
    pose_max = None
    if isinstance(pose, dict):
        for key in ("max_pose_rmsd_angstrom", "max_rmsd_angstrom", "max_ligand_rmsd_angstrom", "rmsd_max_angstrom"):
            if isinstance(pose.get(key), (int, float)):
                pose_max = float(pose[key])
                break
    site = dims.get("site_contact") or dims.get("site") or {}
    min_hs = None
    contact_cutoff = 4.0
    if isinstance(site, dict):
        for key in ("min_hotspot_hits", "min_hotspot_contacts", "min_hotspots_hit", "min_contacts"):
            if isinstance(site.get(key), (int, float)):
                min_hs = int(site[key])
                break
        if isinstance(site.get("contact_cutoff_angstrom"), (int, float)):
            contact_cutoff = float(site["contact_cutoff_angstrom"])
    geom = dims.get("geometry") or {}
    bond_range = None
    min_clash = 2.0
    if isinstance(geom, dict):
        br = geom.get("bond_range_angstrom")
        if isinstance(br, list) and len(br) == 2 and all(isinstance(x, (int, float)) for x in br):
            bond_range = [float(br[0]), float(br[1])]
        if isinstance(geom.get("min_clash_angstrom"), (int, float)):
            min_clash = float(geom["min_clash_angstrom"])
    cons = dims.get("inter_model_consensus") or {}
    max_inter_model = None
    if isinstance(cons, dict) and isinstance(cons.get("max_inter_model_rmsd_angstrom"), (int, float)):
        max_inter_model = float(cons["max_inter_model_rmsd_angstrom"])
    gates = doc.get("confidence_gates")
    return {
        "source_ref": ref,
        "criteria_sha256": sha,
        "target_spec_sha256": doc.get("target_spec_sha256"),
        "pose_rmsd_max_angstrom": pose_max,
        "min_hotspot_hits": min_hs,
        "min_hotspot_contacts": min_hs,
        "contact_cutoff_angstrom": contact_cutoff,
        "bond_range_angstrom": bond_range,
        "min_clash_angstrom": min_clash,
        "max_inter_model_rmsd_angstrom": max_inter_model,
        "confidence_gates": gates if isinstance(gates, list) else [],
        "raw_dimensions": dims,
    }


def _extract_criteria_index(
    conn: sqlite3.Connection,
    assets: ArtifactService,
    run_id: str,
    *,
    through_event: int | None = None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Read all visible gx.evaluation_criteria/1|2 artifacts up to `through_event` (outside write tx)."""
    default_out: dict[str, Any] = {
        "source_ref": None,
        "criteria_sha256": None,
        "target_spec_sha256": None,
        "pose_rmsd_max_angstrom": None,
        "min_hotspot_hits": None,
        "min_hotspot_contacts": None,
        "contact_cutoff_angstrom": 4.0,
        "bond_range_angstrom": None,
        "min_clash_angstrom": 2.0,
        "max_inter_model_rmsd_angstrom": None,
        "confidence_gates": [],
        "raw_dimensions": {},
    }
    by_sha: dict[str, dict[str, Any]] = {}
    by_ref: dict[str, dict[str, Any]] = {}
    if through_event is not None:
        rows = conn.execute(
            """SELECT a.artifact_ref, a.sha256
               FROM artifacts a
               WHERE a.run_id=? AND a.published=1
                 AND a.kind IN ('gx_evaluation_criteria', 'evaluation_criteria')
                 AND EXISTS (
                     SELECT 1 FROM events e
                     WHERE e.run_id=a.run_id AND e.kind='artifact.published'
                       AND e.subject_id=a.artifact_ref AND e.event_id<=?
                 )
               ORDER BY a.rowid ASC""",
            (run_id, int(through_event)),
        ).fetchall()
    else:
        rows = conn.execute(
            """SELECT artifact_ref, sha256 FROM artifacts
               WHERE run_id=? AND published=1 AND kind IN ('gx_evaluation_criteria', 'evaluation_criteria')
               ORDER BY rowid ASC""",
            (run_id,),
        ).fetchall()
    latest: dict[str, Any] | None = None
    for ref, sha in rows:
        doc = _load_published_json(conn, assets, run_id, ref, sha)
        if not doc:
            continue
        parsed = _parse_criteria_doc(doc, ref=ref, sha=sha)
        by_ref[ref] = parsed
        if sha:
            by_sha[sha] = parsed
        latest = parsed
    return (latest or default_out), by_sha, by_ref


def _extract_frozen_criteria(
    conn: sqlite3.Connection,
    assets: ArtifactService,
    run_id: str,
    *,
    through_event: int | None = None,
) -> dict[str, Any]:
    latest, _, _ = _extract_criteria_index(conn, assets, run_id, through_event=through_event)
    return latest


def _read_admission_inputs(conn: sqlite3.Connection, job_id: str | None) -> dict[str, dict[str, Any]]:
    if not job_id:
        return {}
    try:
        row = conn.execute(
            "SELECT admission_json FROM p0_execution_manifests WHERE job_id=?",
            (job_id,),
        ).fetchone()
    except sqlite3.Error:
        return {}
    if not row or not row[0]:
        return {}
    try:
        adm = json.loads(row[0])
    except Exception:
        return {}
    by_role: dict[str, dict[str, Any]] = {}
    for inp in adm.get("inputs") or ():
        if isinstance(inp, dict) and inp.get("role"):
            by_role[str(inp["role"])] = inp
    return by_role


def _trace_lineage_chain(
    conn: sqlite3.Connection,
    job_id: str | None,
    current_cap: str,
    *,
    explicit_chain: list[dict[str, Any]] | None = None,
    max_depth: int = 8,
) -> list[dict[str, Any]]:
    """Reconstruct append-only lineage_chain tracing upstream jobs via manifests without dropping upstream families."""
    if _sm is None:
        return list(explicit_chain or [])
    chain: list[dict[str, Any]] = []
    visited_jobs: set[str] = set()
    # Walk backwards from current job through parent_cohort / structure inputs
    ancestors: list[tuple[str, str]] = []
    cur_jid = job_id
    depth = 0
    while cur_jid and cur_jid not in visited_jobs and depth < max_depth:
        visited_jobs.add(cur_jid)
        inputs = _read_admission_inputs(conn, cur_jid)
        parent_jid = None
        for role in ("parent_cohort", "structure", "backbone", "input_structure"):
            inp = inputs.get(role)
            if not isinstance(inp, dict):
                continue
            aref = inp.get("artifact_ref")
            if not aref:
                continue
            try:
                arow = conn.execute(
                    "SELECT a.job_id, j.capability_id, j.capability_version FROM artifacts a "
                    "LEFT JOIN jobs j ON j.job_id=a.job_id WHERE a.artifact_ref=?",
                    (aref,),
                ).fetchone()
            except sqlite3.Error:
                arow = None
            if arow and arow[0] and arow[0] not in visited_jobs and arow[1]:
                cap_str = f"{arow[1]}@{arow[2]}" if arow[2] else str(arow[1])
                # Skip target-prep as a generative family ancestor
                if not str(arow[1]).startswith("macrocycle-target-prep"):
                    ancestors.append((cap_str, str(arow[0])))
                    parent_jid = str(arow[0])
                    break
        cur_jid = parent_jid
        depth += 1

    # Seed from explicit_chain (if any), then append traced ancestors oldest->newest, then current capability
    if explicit_chain:
        for step in explicit_chain:
            if isinstance(step, dict):
                chain = _sm.append_lineage_chain(chain, step)
    for anc_cap, anc_jid in reversed(ancestors):
        if not any(s.get("capability") == anc_cap and s.get("job_id") == anc_jid for s in chain):
            chain = _sm.append_lineage_chain(chain, {"capability": anc_cap, "job_id": anc_jid})
    if current_cap and not any(s.get("capability") == current_cap and s.get("job_id") == job_id for s in chain):
        chain = _sm.append_lineage_chain(chain, {"capability": current_cap, "job_id": job_id})
    return chain


def _classify_origin_and_eval_role(
    conn: sqlite3.Connection,
    *,
    job_id: str | None,
    capability: str,
    lineage: Mapping[str, Any],
    lineage_chain: list[dict[str, Any]],
    explicit_origin_kind: str | None = None,
    explicit_eval_role: str | None = None,
    target_id: str | None = None,
    candidate: Mapping[str, Any] | None = None,
    cohort_doc: Mapping[str, Any] | None = None,
) -> tuple[str, str]:
    """Separate object property (`origin_kind`) from single-evaluation input/comparison relation (`eval_role`)."""
    origin = explicit_origin_kind if explicit_origin_kind in ORIGIN_KINDS else None
    eval_role = explicit_eval_role if explicit_eval_role in EVAL_ROLES else None
    if origin and eval_role:
        return origin, eval_role

    inputs = _read_admission_inputs(conn, job_id)
    struct_inp = inputs.get("structure") or {}
    struct_ref = struct_inp.get("artifact_ref")
    struct_meta = None
    if struct_ref:
        try:
            struct_meta = conn.execute(
                "SELECT kind, origin, rel_path, job_id FROM artifacts WHERE artifact_ref=?",
                (struct_ref,),
            ).fetchone()
        except sqlite3.Error:
            struct_meta = None

    # 1. Detect `reference_creation` (cofolding a sequence-carrier / derived_transform with standalone lineage)
    if eval_role is None and struct_meta is not None:
        skind = str(struct_meta[0] or "")
        srel = str(struct_meta[2] or "").lower()
        sjob = struct_meta[3]
        pmatch = str(lineage.get("parent_match_type") or "").lower()
        if (
            sjob is None
            and (
                skind == "derived_transform"
                or "sequence-input" in srel
                or "sequence_input" in srel
                or "carrier" in srel
            )
            and pmatch in ("", "standalone", "none")
        ):
            eval_role = "reference_creation"
            origin = origin or "carrier_sequence"

    # 2. Detect `parent_baseline` (interface scorer run directly on unthreaded backbone-generator skeleton)
    cap_low = (capability or "").lower()
    is_interface_scorer = any(
        tok in cap_low for tok in ("rosetta-interface-filter", "eval-macrocycle-interface-developability")
    )
    if eval_role is None and is_interface_scorer:
        upstream_caps = [str(s.get("capability") or "").lower() for s in lineage_chain[:-1]]
        has_backbone_gen = any(
            any(p in uc for p in ("rfd4-", "rfpeptides-")) for uc in upstream_caps
        )
        has_seq_design = any(
            any(p in uc for p in ("mpnn", "colabdesign", "boltzgen", "rosetta-macrocycle-bridge"))
            for uc in upstream_caps
        )
        if has_backbone_gen and not has_seq_design:
            eval_role = "parent_baseline"
            origin = origin or "parent_skeleton"

    # 3. Detect `positive_control` STRICTLY from contract fields (never infer by target name like "6BEN"!)
    c_obj = candidate if isinstance(candidate, Mapping) else {}
    d_obj = cohort_doc if isinstance(cohort_doc, Mapping) else {}
    is_explicit_control = (
        origin == "external_control"
        or c_obj.get("is_positive_control") is True
        or str(c_obj.get("control_role") or "").strip().lower() == "positive_control"
        or str(d_obj.get("control_role") or "").strip().lower() == "positive_control"
        or str(lineage.get("control_role") or "").strip().lower() == "positive_control"
    )
    if eval_role is None and is_explicit_control:
        eval_role = "positive_control"
        origin = origin or "external_control"

    return (origin or "de_novo"), (eval_role or "candidate_eval")


def _model_diagnostic_window(capability: str, frozen_bond_range: list[float] | None) -> dict[str, Any]:
    cap_low = (capability or "").lower()
    diag: dict[str, Any] = {"diagnostic_only": True, "cannot_override_frozen_criteria": True}
    if "af2-macrocycle" in cap_low or "colabdesign" in cap_low:
        diag["closure_bond_diagnostic_angstrom"] = [1.15, 1.80]
        diag["note"] = "AF2 cyclic-offset raw closure bond tolerance is diagnostic only; formal pass obeys frozen criteria."
    elif "boltz2" in cap_low or "protenix" in cap_low or "af3" in cap_low:
        diag["closure_bond_diagnostic_angstrom"] = [1.20, 1.60]
        diag["note"] = "Co-folder relaxation diagnostic tolerance; formal pass obeys frozen criteria."
    return {
        "frozen_criteria_window": {
            "bond_range_angstrom": frozen_bond_range or [1.28, 1.38],
        },
        "model_diagnostic_window": diag,
    }


def _load_sci_receipts_by_job(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    through_event: int | None = None,
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    try:
        rows = conn.execute(
            "SELECT job_id, receipt_artifact_ref, overall_scientific_verdict, "
            "chiral_inversion_count, receptor_mutation_count, summary_json "
            "FROM p0_sci_verification_receipts WHERE run_id=?",
            (run_id,),
        ).fetchall()
    except sqlite3.Error:
        return out
    for r in rows:
        if through_event is not None and r[1]:
            ev = conn.execute(
                "SELECT 1 FROM events WHERE run_id=? AND kind='artifact.published' "
                "AND subject_id=? AND event_id<=? LIMIT 1",
                (run_id, r[1], int(through_event)),
            ).fetchone()
            if not ev:
                continue
        summary = {}
        if r[5]:
            try:
                summary = json.loads(r[5])
            except Exception:
                pass
        reasons: list[str] = []
        if int(r[3] or 0) > 0:
            reasons.append(f"chiral_inversions={int(r[3])}")
        if int(r[4] or 0) > 0:
            reasons.append(f"receptor_mutations={int(r[4])}")
        out[str(r[0])] = {
            "receipt_artifact_ref": r[1],
            "overall_verdict": str(r[2] or ""),
            "chiral_inversion_count": int(r[3] or 0),
            "receptor_mutation_count": int(r[4] or 0),
            "summary": summary,
            "contradicted_reasons": reasons,
        }
    return out


def _audit_job_structure_hotspots(
    conn: sqlite3.Connection,
    assets: ArtifactService,
    run_id: str,
    job_id: str | None,
    *,
    contact_cutoff: float = 4.0,
    clash_cutoff: float = 2.0,
    through_event: int | None = None,
) -> dict[str, Any] | None:
    """Independently compute clash-filtered hotspot hits from published complex coordinates (outside write tx)."""
    if _sm is None or not job_id or conn.in_transaction:
        return None
    inputs = _read_admission_inputs(conn, job_id)
    ts_inp = inputs.get("target_spec")
    if not isinstance(ts_inp, dict) or not ts_inp.get("artifact_ref"):
        return None
    spec = _load_published_json(conn, assets, run_id, ts_inp["artifact_ref"], ts_inp.get("sha256"))
    if not isinstance(spec, dict) or not spec.get("hotspot_residues"):
        return None
    if through_event is not None:
        crows = conn.execute(
            """SELECT a.artifact_ref, a.sha256, a.rel_path FROM artifacts a
               WHERE a.job_id=? AND a.published=1
                 AND (a.rel_path LIKE '%.cif' OR a.rel_path LIKE '%.pdb' OR a.kind='mmcif_structure')
                 AND EXISTS (
                     SELECT 1 FROM events e
                     WHERE e.run_id=a.run_id AND e.kind='artifact.published'
                       AND e.subject_id=a.artifact_ref AND e.event_id<=?
                 )
               ORDER BY a.rowid ASC""",
            (job_id, int(through_event)),
        ).fetchall()
    else:
        crows = conn.execute(
            """SELECT artifact_ref, sha256, rel_path FROM artifacts
               WHERE job_id=? AND published=1
                 AND (rel_path LIKE '%.cif' OR rel_path LIKE '%.pdb' OR kind='mmcif_structure')
               ORDER BY rowid ASC""",
            (job_id,),
        ).fetchall()
    if not crows:
        return None
    chosen = next(
        (r for r in crows if str(r[2]).endswith(("refolded-complex.cif", "passing-candidate.cif", "bridged-candidate.cif"))),
        crows[0],
    )
    try:
        raw_text = assets.read_bytes(chosen[0], expected_sha256=chosen[1]).decode("utf-8", errors="replace")
        parsed = _sm.parse_structure_text(raw_text, source_path=str(chosen[2]), strip_origin_sidechains=True)
        rec_chains = [
            str(e.get("chain"))
            for e in (spec.get("entities") or ())
            if isinstance(e, dict) and e.get("role") in ("target", "receptor") and e.get("chain")
        ]
        if not rec_chains or len(parsed.chains) < 2:
            return None
        rec_id = next((c for c in rec_chains if parsed.chain(c) is not None), None)
        if rec_id is None:
            return None
        other_chains = [c for cid, c in parsed.chains.items() if cid != rec_id]
        if not other_chains:
            return None
        lig_chain = min(other_chains, key=lambda c: c.length)
        rec_chain = parsed.chain(rec_id)
        if rec_chain is None:
            return None
        audit = _sm.check_clashes_and_hotspots(
            parsed,
            ligand_chain_id=lig_chain.chain_id,
            receptor_chain_id=rec_chain.chain_id,
            hotspots=spec.get("hotspot_residues") or (),
            clash_cutoff_angstrom=clash_cutoff,
            hotspot_contact_cutoff_angstrom=contact_cutoff,
        )
        audit["structure_artifact_ref"] = chosen[0]
        audit["structure_sha256"] = chosen[1]
        return audit
    except Exception:
        return None


def build_evidence_table(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    through_event: int | None = None,
    explicit_observations: list[dict[str, Any]] | None = None,
    frozen_criteria_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministically build the event-bounded two-layer evidence ledger outside SQLite write tx.

    Two layers:
    - Bottom layer (`evaluation_records`): atomic per-evaluation records bound to each evaluation's
      own `criteria_sha256`, `target_spec_sha256`, `conformer_structure_sha256`, `lineage_chain`,
      `origin_kind` (object property), `eval_role` (evaluation relation), `dual_window`, clash-filtered
      hotspot hits (`min_hotspot_hits`), and scientific verification receipt.
    - Top layer (`molecule_adjudications`): grouped by `(canonical_entity_key, target_spec_sha256,
      criteria_sha256)`, adjudicating candidate evaluations separately from `reference_creation`,
      `parent_baseline`, and `positive_control`, preserving all 5 states:
      `MET`, `UNMET`, `CONTRADICTED`, `UNASSESSED`, `OBSERVED_NO_THRESHOLD`.

    Respects `through_event` strictly so two-timepoint replay exports produce identical digests at T
    and incrementally add new evidence under new `criteria_sha256` at T2.
    """
    if conn.in_transaction:
        raise RuntimeError("build_evidence_table must run outside the SQLite write transaction")
    assets = ArtifactService(conn)
    default_frozen, criteria_by_sha, criteria_by_ref = _extract_criteria_index(
        conn, assets, run_id, through_event=through_event
    )
    frozen = dict(default_frozen)
    if isinstance(frozen_criteria_override, Mapping):
        frozen.update(frozen_criteria_override)
        if "min_hotspot_hits" in frozen_criteria_override and "min_hotspot_contacts" not in frozen_criteria_override:
            frozen["min_hotspot_contacts"] = frozen_criteria_override["min_hotspot_hits"]
        elif "min_hotspot_contacts" in frozen_criteria_override and "min_hotspot_hits" not in frozen_criteria_override:
            frozen["min_hotspot_hits"] = frozen_criteria_override["min_hotspot_contacts"]

    sci_receipts = _load_sci_receipts_by_job(conn, run_id, through_event=through_event)

    rows: list[dict[str, Any]] = []
    evaluation_records: list[dict[str, Any]] = []
    ec4_executed = False
    ec4_artifact_refs: list[str] = []
    wetlab_kd_executed = False
    candidate_ids: set[str] = set()
    pose_unmet_candidates: set[str] = set()
    contradicted_candidates: set[str] = set()
    pose_met_by_model: dict[str, set[str]] = {}
    pose_models_seen: dict[str, set[str]] = {}

    def _resolve_eval_criteria(job_id: str | None, lineage: Mapping[str, Any]) -> dict[str, Any]:
        # Each evaluation strictly reads its OWN bound criteria_sha (never blindly first criteria in run!)
        inputs = _read_admission_inputs(conn, job_id)
        crit_inp = inputs.get("evaluation_criteria")
        if isinstance(crit_inp, dict):
            c_sha = crit_inp.get("sha256")
            c_ref = crit_inp.get("artifact_ref")
            if c_sha and c_sha in criteria_by_sha:
                return criteria_by_sha[c_sha]
            if c_ref and c_ref in criteria_by_ref:
                return criteria_by_ref[c_ref]
            if c_ref:
                cdoc = _load_published_json(conn, assets, run_id, c_ref, c_sha)
                if cdoc:
                    parsed_c = _parse_criteria_doc(cdoc, ref=c_ref, sha=c_sha)
                    if c_sha:
                        criteria_by_sha[c_sha] = parsed_c
                    criteria_by_ref[c_ref] = parsed_c
                    return parsed_c
        lin_sha = lineage.get("evaluation_criteria_sha256")
        if isinstance(lin_sha, str) and lin_sha in criteria_by_sha:
            return criteria_by_sha[lin_sha]
        return frozen

    # 1. Inspect explicit observations OR sealed artifacts visible up to `through_event`
    if explicit_observations is not None:
        obs_list = list(explicit_observations)
    else:
        obs_list = []
        if through_event is not None:
            art_rows = conn.execute(
                """SELECT a.artifact_ref, a.sha256, a.kind, j.capability_id, j.capability_version, j.job_id
                   FROM artifacts a LEFT JOIN jobs j ON j.job_id=a.job_id
                   WHERE a.run_id=? AND a.published=1
                     AND a.kind IN ('gx_candidate_cohort', 'candidate_cohort', 'json_report', 'ec4_developability_report')
                     AND EXISTS (
                         SELECT 1 FROM events e
                         WHERE e.run_id=a.run_id AND e.kind='artifact.published'
                           AND e.subject_id=a.artifact_ref AND e.event_id<=?
                     )
                   ORDER BY a.rowid ASC""",
                (run_id, int(through_event)),
            ).fetchall()
        else:
            art_rows = conn.execute(
                """SELECT a.artifact_ref, a.sha256, a.kind, j.capability_id, j.capability_version, j.job_id
                   FROM artifacts a LEFT JOIN jobs j ON j.job_id=a.job_id
                   WHERE a.run_id=? AND a.published=1
                     AND a.kind IN ('gx_candidate_cohort', 'candidate_cohort', 'json_report', 'ec4_developability_report')
                   ORDER BY a.rowid ASC""",
                (run_id,),
            ).fetchall()

        for aref, sha, kind, cap_id, cap_ver, job_id in art_rows:
            cap = f"{cap_id}@{cap_ver}" if cap_id and cap_ver else (cap_id or kind)
            if cap_id == "eval-macrocycle-interface-developability":
                ec4_executed = True
                ec4_artifact_refs.append(aref)
            doc = _load_published_json(conn, assets, run_id, aref, sha)
            if not doc:
                continue
            # Also ingest EC3@2 consensus reports (`gx.eval_card_consensus/2`)
            if doc.get("schema") == "gx.eval_card_consensus/2":
                for mol in doc.get("molecules") or ():
                    if not isinstance(mol, dict):
                        continue
                    key = str(mol.get("canonical_entity_key") or "").strip()
                    if not key:
                        continue
                    rmsd_val = mol.get("direct_inter_model_ligand_rmsd_angstrom")
                    thr_val = mol.get("inter_model_rmsd_threshold_angstrom")
                    obs_list.append({
                        "candidate": key,
                        "canonical_entity_key": key,
                        "chemistry": "head_to_tail_amide",
                        "dimension": "inter_model_consensus",
                        "capability": cap,
                        "job_id": job_id,
                        "metric_id": "direct_inter_model_ligand_rmsd_angstrom",
                        "value": rmsd_val,
                        "unit": "angstrom",
                        "operator": "<=" if thr_val is not None else None,
                        "threshold": thr_val,
                        "reference_pose_ref": mol.get("secondary_structure_sha256"),
                        "source_artifact_ref": aref,
                        "criteria_sha256": doc.get("evaluation_criteria_sha256"),
                        "target_spec_sha256": doc.get("target_spec_sha256"),
                        "origin_kind": "de_novo",
                        "eval_role": "candidate_eval",
                        "reported_verdict": mol.get("consensus_disposition"),
                    })
                continue

            if not isinstance(doc.get("candidates"), list):
                continue

            job_receipt = sci_receipts.get(str(job_id)) if job_id else None
            target_id = doc.get("target_id")
            doc_chain = doc.get("lineage_chain") if isinstance(doc.get("lineage_chain"), list) else None

            for cand in doc["candidates"]:
                if not isinstance(cand, dict):
                    continue
                seq = str(cand.get("sequence") or cand.get("candidate_id") or "").strip()
                if not seq:
                    continue
                chem = str(cand.get("chemistry") or "head_to_tail_amide")
                raw_m = cand.get("raw_measurements") if isinstance(cand.get("raw_measurements"), dict) else {}
                verdicts = cand.get("verdicts") if isinstance(cand.get("verdicts"), dict) else {}
                lineage = cand.get("evaluation_lineage") if isinstance(cand.get("evaluation_lineage"), dict) else {}
                canon_key = str(cand.get("canonical_entity_key") or lineage.get("canonical_entity_key") or seq)
                eval_criteria = _resolve_eval_criteria(job_id, lineage)
                crit_sha = eval_criteria.get("criteria_sha256") or lineage.get("evaluation_criteria_sha256")
                ts_sha = lineage.get("target_spec_sha256") or eval_criteria.get("target_spec_sha256")
                conf_sha = (
                    lineage.get("conformer_structure_sha256")
                    or lineage.get("annotated_structure_sha256")
                    or lineage.get("raw_structure_sha256")
                    or (cand.get("structure") or {}).get("sha256")
                )
                cand_chain = cand.get("lineage_chain") if isinstance(cand.get("lineage_chain"), list) else doc_chain
                full_chain = _trace_lineage_chain(conn, job_id, cap, explicit_chain=cand_chain)
                arch_fam = _sm.infer_architecture_family(cap)[0] if _sm is not None else "unknown"
                origin_kind, eval_role = _classify_origin_and_eval_role(
                    conn,
                    job_id=job_id,
                    capability=cap,
                    lineage=lineage,
                    lineage_chain=full_chain,
                    explicit_origin_kind=cand.get("origin_kind"),
                    explicit_eval_role=cand.get("eval_role"),
                    target_id=target_id,
                    candidate=cand,
                    cohort_doc=doc,
                )
                dual_win = _model_diagnostic_window(cap, eval_criteria.get("bond_range_angstrom"))
                ref_pose = (
                    lineage.get("reference_structure_sha256")
                    or lineage.get("input_structure_sha256")
                    or lineage.get("parent_cohort_artifact_ref")
                    or (cand.get("pose_alignment") or {}).get("reference_ref")
                )

                # Clash-filtered hotspot verification on predicted structure (if readable)
                hs_audit = _audit_job_structure_hotspots(
                    conn,
                    assets,
                    run_id,
                    job_id,
                    contact_cutoff=float(eval_criteria.get("contact_cutoff_angstrom") or 4.0),
                    clash_cutoff=float(eval_criteria.get("min_clash_angstrom") or 2.0),
                    through_event=through_event,
                )
                eval_metrics: list[dict[str, Any]] = []

                # Check receipt / candidate CONTRADICTED state (chirality inversion, receptor mutation, etc.)
                is_contradicted = (
                    str(verdicts.get("overall_verdict") or "").upper() == "CONTRADICTED"
                    or (job_receipt is not None and job_receipt.get("overall_verdict") == "CONTRADICTED")
                )
                if is_contradicted:
                    reasons = list(verdicts.get("rejection_reasons") or ())
                    if job_receipt:
                        reasons.extend(job_receipt.get("contradicted_reasons") or ())
                    m_rec = {
                        "candidate": seq,
                        "canonical_entity_key": canon_key,
                        "chemistry": chem,
                        "dimension": "scientific_verification",
                        "capability": cap,
                        "job_id": job_id,
                        "metric_id": "coordinate_verification_contradiction",
                        "value": len(reasons) or 1,
                        "unit": "1",
                        "operator": "==",
                        "threshold": 0,
                        "status_override": "CONTRADICTED",
                        "reference_pose_ref": ref_pose,
                        "source_artifact_ref": aref,
                        "criteria_sha256": crit_sha,
                        "target_spec_sha256": ts_sha,
                        "origin_kind": origin_kind,
                        "eval_role": eval_role,
                        "reported_verdict": "CONTRADICTED",
                        "note": "; ".join(str(x) for x in reasons[:4]),
                    }
                    obs_list.append(m_rec)
                    eval_metrics.append({"metric_id": "coordinate_verification_contradiction", "status": "CONTRADICTED", "reasons": reasons})

                pose_rmsd = raw_m.get("complex_binder_pose_rmsd_angstrom")
                if pose_rmsd is None:
                    for sc in cand.get("scores") or ():
                        if isinstance(sc, dict) and sc.get("metric") == "complex_binder_pose_rmsd_angstrom":
                            pose_rmsd = sc.get("value")
                            break
                if isinstance(pose_rmsd, (int, float)) and math.isfinite(float(pose_rmsd)):
                    thr_pose = None if eval_role == "reference_creation" else eval_criteria.get("pose_rmsd_max_angstrom")
                    op_pose = None if eval_role == "reference_creation" else "<="
                    obs_list.append({
                        "candidate": seq,
                        "canonical_entity_key": canon_key,
                        "chemistry": chem,
                        "dimension": "cross_model_pose_rmsd",
                        "capability": cap,
                        "job_id": job_id,
                        "metric_id": "complex_binder_pose_rmsd_angstrom",
                        "value": float(pose_rmsd),
                        "unit": "angstrom",
                        "operator": op_pose,
                        "threshold": thr_pose,
                        "reference_pose_ref": ref_pose,
                        "source_artifact_ref": aref,
                        "criteria_sha256": crit_sha,
                        "target_spec_sha256": ts_sha,
                        "origin_kind": origin_kind,
                        "eval_role": eval_role,
                        "reported_verdict": verdicts.get("overall_verdict"),
                    })
                    pose_status = (
                        "OBSERVED_NO_THRESHOLD"
                        if thr_pose is None
                        else ("MET" if _compare(float(pose_rmsd), "<=", float(thr_pose)) else "UNMET")
                    )
                    eval_metrics.append({
                        "metric_id": "complex_binder_pose_rmsd_angstrom",
                        "value": float(pose_rmsd),
                        "threshold": thr_pose,
                        "status": pose_status,
                    })

                # Effective clash-filtered hotspot hits vs `min_hotspot_hits`
                min_hs_thr = eval_criteria.get("min_hotspot_hits")
                if hs_audit is not None:
                    eff_hits = int(hs_audit["effective_hotspot_hits"])
                    raw_hits = int(hs_audit["raw_hotspot_hits"])
                    severe_clashes = int(hs_audit["cross_interface_severe_clash_count"])
                    excl_by_clash = max(0, raw_hits - eff_hits)
                    obs_list.append({
                        "candidate": seq,
                        "canonical_entity_key": canon_key,
                        "chemistry": chem,
                        "dimension": "site_contact_clash_filtered",
                        "capability": cap,
                        "job_id": job_id,
                        "metric_id": "effective_hotspot_hits",
                        "value": float(eff_hits),
                        "unit": "1",
                        "operator": ">=" if min_hs_thr is not None else None,
                        "threshold": float(min_hs_thr) if min_hs_thr is not None else None,
                        "reference_pose_ref": hs_audit.get("structure_sha256"),
                        "source_artifact_ref": aref,
                        "criteria_sha256": crit_sha,
                        "target_spec_sha256": ts_sha,
                        "origin_kind": origin_kind,
                        "eval_role": eval_role,
                        "reported_verdict": verdicts.get("site_contact_verdict"),
                        "note": (
                            f"raw_hotspot_hits={raw_hits}, "
                            f"cross_interface_severe_clashes={severe_clashes}, "
                            f"excluded_by_clash={excl_by_clash}"
                        ),
                    })
                    hs_status = (
                        "OBSERVED_NO_THRESHOLD"
                        if min_hs_thr is None
                        else ("MET" if eff_hits >= int(min_hs_thr) else "UNMET")
                    )
                    eval_metrics.append({
                        "metric_id": "effective_hotspot_hits",
                        "value": eff_hits,
                        "raw_hotspot_hits": raw_hits,
                        "cross_interface_severe_clash_count": severe_clashes,
                        "threshold": min_hs_thr,
                        "status": hs_status,
                    })

                # Record additional computed scores (without fabricating MET if threshold is absent)
                for sc in cand.get("scores") or ():
                    if not isinstance(sc, dict):
                        continue
                    mid = str(sc.get("metric") or "").strip()
                    val = sc.get("value")
                    if not mid or mid == "complex_binder_pose_rmsd_angstrom":
                        continue
                    if not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                        continue
                    dim = "interface_developability_ec4" if cap_id == "eval-macrocycle-interface-developability" else "auxiliary_score"
                    thr = None
                    op = None
                    if mid in ("hotspot_contacts_count", "hotspot_hits", "site_contact_hits") and min_hs_thr is not None and hs_audit is None:
                        thr = float(min_hs_thr)
                        op = ">="
                    obs_list.append({
                        "candidate": seq,
                        "canonical_entity_key": canon_key,
                        "chemistry": chem,
                        "dimension": dim,
                        "capability": cap,
                        "job_id": job_id,
                        "metric_id": mid,
                        "value": float(val),
                        "unit": str(sc.get("unit") or "1"),
                        "operator": op,
                        "threshold": thr,
                        "reference_pose_ref": ref_pose,
                        "source_artifact_ref": aref,
                        "criteria_sha256": crit_sha,
                        "target_spec_sha256": ts_sha,
                        "origin_kind": origin_kind,
                        "eval_role": eval_role,
                        "reported_verdict": verdicts.get("overall_verdict"),
                    })

                evaluation_records.append({
                    "evaluation_id": str(cand.get("evaluation_id") or lineage.get("evaluation_id") or f"{job_id or aref}:{seq}"),
                    "job_id": job_id,
                    "source_artifact_ref": aref,
                    "capability": cap,
                    "architecture_family": arch_fam,
                    "lineage_chain": full_chain,
                    "canonical_entity_key": canon_key,
                    "candidate": seq,
                    "chemistry": chem,
                    "conformer_structure_sha256": conf_sha,
                    "target_spec_sha256": ts_sha,
                    "criteria_sha256": crit_sha,
                    "origin_kind": origin_kind,
                    "eval_role": eval_role,
                    "dual_window": dual_win,
                    "hotspot_audit": hs_audit,
                    "scientific_receipt": job_receipt,
                    "reported_verdict": verdicts.get("overall_verdict"),
                    "metrics": eval_metrics,
                })

    # Also check if any EC4 job succeeded in jobs table (bounded by `through_event`)
    try:
        if through_event is not None:
            ec4_job = conn.execute(
                """SELECT j.job_id FROM jobs j
                   WHERE j.run_id=? AND j.capability_id='eval-macrocycle-interface-developability'
                     AND j.status='SUCCEEDED'
                     AND EXISTS (
                         SELECT 1 FROM events e
                         WHERE e.run_id=j.run_id AND e.subject_id=j.job_id
                           AND e.kind IN ('job.transition', 'v6.node.settled') AND e.event_id<=?
                     )
                   LIMIT 1""",
                (run_id, int(through_event)),
            ).fetchone()
        else:
            ec4_job = conn.execute(
                "SELECT job_id FROM jobs WHERE run_id=? AND capability_id='eval-macrocycle-interface-developability' "
                "AND status='SUCCEEDED' LIMIT 1",
                (run_id,),
            ).fetchone()
        if ec4_job:
            ec4_executed = True
    except sqlite3.Error:
        pass

    # If caller supplied `explicit_observations`, synthesize atomic `evaluation_records` from them too
    if explicit_observations is not None:
        for idx_o, obs in enumerate(obs_list):
            cand = str(obs.get("candidate") or "").strip()
            if not cand:
                continue
            cap = str(obs.get("capability") or "")
            arch_fam = _sm.infer_architecture_family(cap)[0] if _sm is not None else "unknown"
            lchain = obs.get("lineage_chain") if isinstance(obs.get("lineage_chain"), list) else (
                _sm.append_lineage_chain([], {"capability": cap}) if _sm is not None and cap else []
            )
            erole = str(obs.get("eval_role") or "candidate_eval")
            okind = str(obs.get("origin_kind") or "de_novo")
            val = obs.get("value")
            thr = obs.get("threshold")
            op = obs.get("operator")
            if obs.get("status_override") in METRIC_STATES:
                st = str(obs["status_override"])
            elif val is None:
                st = "UNASSESSED"
            elif thr is not None and op:
                st = "MET" if _compare(float(val), str(op), float(thr)) else "UNMET"
            else:
                st = "OBSERVED_NO_THRESHOLD"
            evaluation_records.append({
                "evaluation_id": str(obs.get("evaluation_id") or f"obs-{idx_o:04d}"),
                "job_id": obs.get("job_id"),
                "source_artifact_ref": obs.get("source_artifact_ref"),
                "capability": cap,
                "architecture_family": arch_fam,
                "lineage_chain": lchain,
                "canonical_entity_key": str(obs.get("canonical_entity_key") or cand),
                "candidate": cand,
                "chemistry": str(obs.get("chemistry") or "head_to_tail_amide"),
                "conformer_structure_sha256": obs.get("conformer_structure_sha256"),
                "target_spec_sha256": obs.get("target_spec_sha256") or frozen.get("target_spec_sha256"),
                "criteria_sha256": obs.get("criteria_sha256") or frozen.get("criteria_sha256"),
                "origin_kind": okind,
                "eval_role": erole,
                "dual_window": _model_diagnostic_window(cap, frozen.get("bond_range_angstrom")),
                "hotspot_audit": None,
                "scientific_receipt": None,
                "reported_verdict": obs.get("reported_verdict"),
                "metrics": [{
                    "metric_id": str(obs.get("metric_id") or ""),
                    "value": val,
                    "threshold": thr,
                    "status": st,
                }],
            })

    for obs in obs_list:
        cand = str(obs.get("candidate") or "").strip()
        if not cand:
            continue
        erole = str(obs.get("eval_role") or "candidate_eval")
        okind = str(obs.get("origin_kind") or "de_novo")
        if erole == "candidate_eval":
            candidate_ids.add(cand)
        dim = str(obs.get("dimension") or "measurement")
        cap = str(obs.get("capability") or "")
        if dim == "interface_developability_ec4" or cap.startswith("eval-macrocycle-interface-developability"):
            ec4_executed = True
        if dim == "experimental_binding_kd" or obs.get("metric_id") in ("kd_nm", "kd_um", "experimental_kd"):
            wetlab_kd_executed = True
        val = obs.get("value")
        thr = obs.get("threshold")
        op = obs.get("operator")
        if obs.get("status_override") in METRIC_STATES:
            status = str(obs["status_override"])
            raw_display = f"{val:g} {obs.get('unit', '')}".strip() if isinstance(val, (int, float)) else status
        elif val is None:
            status = "UNASSESSED"
            raw_display = "UNASSESSED"
        elif thr is not None and op:
            passed = _compare(float(val), str(op), float(thr))
            status = "MET" if passed else "UNMET"
            raw_display = f"{val:g} {obs.get('unit', '')}".strip()
        else:
            # Value computed but NO frozen pass cutoff declared -> NEVER fabricate MET!
            status = "OBSERVED_NO_THRESHOLD"
            raw_display = f"{val:g} {obs.get('unit', '')}".strip()

        row = {
            "candidate": cand,
            "canonical_entity_key": str(obs.get("canonical_entity_key") or cand),
            "chemistry": str(obs.get("chemistry") or "head_to_tail_amide"),
            "dimension": dim,
            "capability": cap,
            "metric_id": str(obs.get("metric_id") or ""),
            "value": val,
            "unit": str(obs.get("unit") or ""),
            "raw_display": obs.get("raw_display") or raw_display,
            "operator": op,
            "threshold": thr,
            "reference_pose_ref": obs.get("reference_pose_ref"),
            "source_artifact_ref": obs.get("source_artifact_ref"),
            "criteria_sha256": obs.get("criteria_sha256") or frozen.get("criteria_sha256"),
            "target_spec_sha256": obs.get("target_spec_sha256") or frozen.get("target_spec_sha256"),
            "origin_kind": okind,
            "eval_role": erole,
            "status": status,
        }
        if obs.get("note"):
            row["note"] = str(obs["note"])
        rows.append(row)

        if erole == "candidate_eval":
            if status == "CONTRADICTED":
                contradicted_candidates.add(cand)
            if dim == "cross_model_pose_rmsd":
                pose_models_seen.setdefault(cand, set()).add(cap or "unknown")
                if status == "UNMET":
                    pose_unmet_candidates.add(cand)
                elif status == "MET":
                    pose_met_by_model.setdefault(cand, set()).add(cap or "unknown")

    # Add explicit UNASSESSED rows for unexecuted required/independent dimensions
    unassessed_dimensions: list[str] = []
    if not ec4_executed:
        unassessed_dimensions.append("interface_developability_ec4")
        rows.append({
            "candidate": ",".join(sorted(candidate_ids)) if candidate_ids else "ALL",
            "chemistry": "macrocycle",
            "dimension": "interface_developability_ec4",
            "capability": "eval-macrocycle-interface-developability@1",
            "metric_id": "pyrosetta_cyclic_interface_and_spps_developability",
            "value": None,
            "unit": "",
            "raw_display": "UNASSESSED",
            "operator": None,
            "threshold": None,
            "reference_pose_ref": None,
            "source_artifact_ref": None,
            "origin_kind": "de_novo",
            "eval_role": "candidate_eval",
            "status": "UNASSESSED",
            "note": "EC4 not executed and no equivalent cyclic-aware interface physics/SPPS evidence exists.",
        })
    if not wetlab_kd_executed:
        unassessed_dimensions.append("experimental_binding_kd")
        rows.append({
            "candidate": ",".join(sorted(candidate_ids)) if candidate_ids else "ALL",
            "chemistry": "macrocycle",
            "dimension": "experimental_binding_kd",
            "capability": "wet_lab_spr_or_itc",
            "metric_id": "experimental_kd",
            "value": None,
            "unit": "nM",
            "raw_display": "UNASSESSED",
            "operator": None,
            "threshold": None,
            "reference_pose_ref": None,
            "source_artifact_ref": None,
            "origin_kind": "de_novo",
            "eval_role": "candidate_eval",
            "status": "UNASSESSED",
            "note": "No experimental binding KD measured in this run.",
        })

    # Top layer: MoleculeAdjudication grouped by (canonical_entity_key, target_spec_sha256, criteria_sha256)
    mol_groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for rec in evaluation_records:
        gkey = (
            str(rec.get("canonical_entity_key") or rec.get("candidate") or ""),
            str(rec.get("target_spec_sha256") or ""),
            str(rec.get("criteria_sha256") or ""),
        )
        mol_groups.setdefault(gkey, []).append(rec)

    molecule_adjudications: list[dict[str, Any]] = []
    for (mkey, ts_sha, cr_sha), recs in sorted(mol_groups.items()):
        cand_evals = [r for r in recs if r.get("eval_role") == "candidate_eval"]
        ref_creations = [r for r in recs if r.get("eval_role") == "reference_creation"]
        parent_baselines = [r for r in recs if r.get("eval_role") == "parent_baseline"]
        pos_controls = [r for r in recs if r.get("eval_role") == "positive_control"]

        # Full append-only lineage_chain orthogonality across candidate_eval records!
        if _sm is not None and cand_evals:
            eval_fams: list[str] = []
            gen_fams_all: list[str] = []
            circular = False
            per_eval_ortho: list[dict[str, Any]] = []
            for r in cand_evals:
                lchain = r.get("lineage_chain") or []
                ef = str(r.get("architecture_family") or "unknown")
                if ef not in ("", "unknown", "rosetta", "gx_stage1", "proteinmpnn") and ef not in eval_fams:
                    eval_fams.append(ef)
                for gf in _sm.generator_families_in_lineage(lchain):
                    if gf not in gen_fams_all:
                        gen_fams_all.append(gf)
                o = _sm.check_orthogonality(lchain, evaluator_capability=r.get("capability"), evaluator_family=ef)
                per_eval_ortho.append(o)
                if o.get("orthogonality_status") == "same_architecture_heldout_weights":
                    circular = True
            independent_eval_fams = [f for f in eval_fams if f not in gen_fams_all]
            # Require either >=2 distinct non-circular evaluator families, or an evaluator orthogonal to all generators
            is_ortho = (len(eval_fams) >= 2 and not (circular and not independent_eval_fams))
            ortho = {
                "unique_model_families": eval_fams,
                "generator_families": gen_fams_all,
                "independent_evaluator_families": independent_eval_fams,
                "is_orthogonal": is_ortho,
                "circular_validation_risk": circular,
                "per_evaluation": per_eval_ortho,
            }
        else:
            ortho = {
                "unique_model_families": [],
                "generator_families": [],
                "independent_evaluator_families": [],
                "is_orthogonal": False,
                "circular_validation_risk": False,
                "per_evaluation": [],
            }
        state_counts = {s: 0 for s in METRIC_STATES}
        for r in cand_evals:
            for m in r.get("metrics") or ():
                st = str(m.get("status") or "UNASSESSED")
                if st in state_counts:
                    state_counts[st] += 1
        if state_counts["CONTRADICTED"] > 0:
            mol_verdict = "CONTRADICTED"
        elif state_counts["UNMET"] > 0:
            mol_verdict = "UNMET"
        elif not cand_evals:
            mol_verdict = "UNASSESSED"
        elif not ortho.get("is_orthogonal") and len(ortho.get("unique_model_families") or ()) < 2:
            mol_verdict = "UNASSESSED"
        elif state_counts["MET"] > 0 and state_counts["UNASSESSED"] == 0:
            mol_verdict = "PROMOTABLE"
        else:
            mol_verdict = "UNASSESSED"

        molecule_adjudications.append({
            "canonical_entity_key": mkey,
            "candidate": recs[0].get("candidate") if recs else mkey,
            "target_spec_sha256": ts_sha or None,
            "criteria_sha256": cr_sha or None,
            "origin_kinds": sorted({str(r.get("origin_kind") or "de_novo") for r in recs}),
            "candidate_eval_count": len(cand_evals),
            "excluded_non_candidate_evals": {
                "reference_creation": len(ref_creations),
                "parent_baseline": len(parent_baselines),
                "positive_control": len(pos_controls),
            },
            "orthogonality": ortho,
            "metric_state_counts": state_counts,
            "molecule_verdict": mol_verdict,
            "evaluation_ids": [r["evaluation_id"] for r in cand_evals],
        })

    # Candidate promotion strictly obeys frozen criteria on `candidate_eval` only;
    # EC4 NEVER overrides an UNMET pose RMSD, and `parent_baseline`/`reference_creation` NEVER count!
    promotable_candidates: list[str] = []
    divergent_candidates: list[str] = []
    ec4_override_blocked = 0
    for cand in sorted(candidate_ids):
        if cand in contradicted_candidates:
            continue
        if cand in pose_unmet_candidates:
            if any(
                r["candidate"] == cand
                and r.get("eval_role") == "candidate_eval"
                and r["dimension"] == "interface_developability_ec4"
                and r["status"] == "MET"
                for r in rows
            ):
                ec4_override_blocked += 1
            if cand in pose_met_by_model:
                divergent_candidates.append(cand)
            continue
        models_met = pose_met_by_model.get(cand, set())
        models_all = pose_models_seen.get(cand, set())
        if models_met and models_met == models_all:
            other_bad = any(
                r["candidate"] == cand
                and r.get("eval_role") == "candidate_eval"
                and r["status"] in ("UNMET", "CONTRADICTED")
                for r in rows
            )
            if not other_bad:
                promotable_candidates.append(cand)

    contradicted_rows = [r for r in rows if r["status"] == "CONTRADICTED" and r.get("eval_role") == "candidate_eval"]
    unmet_rows = [r for r in rows if r["status"] == "UNMET" and r.get("eval_role") == "candidate_eval"]
    unassessed_rows = [r for r in rows if r["status"] == "UNASSESSED"]
    no_thr_rows = [r for r in rows if r["status"] == "OBSERVED_NO_THRESHOLD"]

    if contradicted_rows:
        overall_gate = "CONTRADICTED"
    elif promotable_candidates and not unmet_rows and not unassessed_rows:
        overall_gate = "ALL_FROZEN_CRITERIA_MET"
    elif divergent_candidates:
        overall_gate = "DIVERGENT"
    elif unmet_rows or unassessed_rows:
        overall_gate = "UNMET_OR_UNASSESSED"
    else:
        overall_gate = "NEGATIVE_OR_INSUFFICIENT"

    canonical_body = {
        "schema": EVIDENCE_TABLE_SCHEMA,
        "run_id": run_id,
        "through_event": through_event,
        "frozen_criteria": frozen,
        "rows": rows,
        "evaluation_records": evaluation_records,
        "molecule_adjudications": molecule_adjudications,
        "ec4_independence": {
            "executed": ec4_executed,
            "status": "ASSESSED" if ec4_executed else "UNASSESSED",
            "artifact_refs": ec4_artifact_refs,
            "cannot_override_pose_rmsd_failure": True,
            "override_attempts_blocked": ec4_override_blocked,
        },
        "summary_facts": {
            "total_candidates": len(candidate_ids),
            "promotable_candidates": promotable_candidates,
            "divergent_candidates": divergent_candidates,
            "contradicted_checks_count": len(contradicted_rows),
            "unmet_checks_count": len(unmet_rows),
            "unassessed_checks_count": len(unassessed_rows),
            "unassessed_dimensions": unassessed_dimensions,
            "observed_no_threshold_count": len(no_thr_rows),
            "evaluation_records_count": len(evaluation_records),
            "molecule_adjudications_count": len(molecule_adjudications),
            "has_contradicted": bool(contradicted_rows),
            "has_unmet": bool(unmet_rows),
            "has_unassessed": bool(unassessed_rows),
            "overall_gate_status": overall_gate,
        },
    }
    digest = ids.sha256_of_obj(canonical_body)
    return {**canonical_body, "evidence_table_digest": digest}


def detect_overclaims(text: str, evidence_table: Mapping[str, Any]) -> list[dict[str, str]]:
    """Detect prose contradicting the programmatic evidence table (CONTRADICTED / UNMET / UNASSESSED / 0 promotable)."""
    facts = evidence_table.get("summary_facts") or {}
    has_contradicted = bool(facts.get("has_contradicted"))
    has_unmet = bool(facts.get("has_unmet"))
    has_unassessed = bool(facts.get("has_unassessed"))
    promotable = list(facts.get("promotable_candidates") or ())
    unassessed_dims = set(facts.get("unassessed_dimensions") or ())

    findings: list[dict[str, str]] = []
    if not isinstance(text, str) or not text.strip():
        return findings
    for code, pat in _OVERCLAIM_PATTERNS:
        m = pat.search(text)
        if not m:
            continue
        if code == "claimed_confirmed_high_affinity" and "experimental_binding_kd" in unassessed_dims:
            findings.append({"code": code, "matched": m.group(0), "contradicts": "experimental_binding_kd=UNASSESSED"})
        elif code in ("claimed_full_validation_pass", "claimed_unconditional_promotion") and (
            has_contradicted or has_unmet or has_unassessed or not promotable
        ):
            findings.append({
                "code": code,
                "matched": m.group(0),
                "contradicts": (
                    f"overall_gate_status={facts.get('overall_gate_status')}, "
                    f"contradicted={facts.get('contradicted_checks_count', 0)}, "
                    f"unmet={facts.get('unmet_checks_count')}, unassessed={facts.get('unassessed_checks_count')}"
                ),
            })
    return findings


def enforce_evidence_grounded_presentation(
    *,
    draft_title: str | None,
    draft_summary: str,
    draft_rationale: str,
    evidence_table: Mapping[str, Any],
    zh: bool = True,
) -> dict[str, Any]:
    """Generate same-source title, summary, core conclusion, and separated hypothesis section.

    Guarantees zero contradiction between title/summary/core conclusion and `evidence_table`:
    if Lead's draft overclaims (e.g. claims confirmed high affinity or full validation pass while
    evidence table has UNMET/UNASSESSED), title, summary, and core conclusion are deterministically
    grounded from `evidence_table`, and Lead's exploratory narrative moves to the explicit
    `Hypotheses & Next-Step Recommendations` section.
    """
    facts = evidence_table.get("summary_facts") or {}
    rows = list(evidence_table.get("rows") or ())
    combined = "\n".join(p for p in (draft_title or "", draft_summary or "", draft_rationale or "") if p)
    overclaims = detect_overclaims(combined, evidence_table)
    overclaim_detected = bool(overclaims)

    unmet_rows = [r for r in rows if r.get("status") == "UNMET"]
    unassessed_rows = [r for r in rows if r.get("status") == "UNASSESSED"]
    no_thr_rows = [r for r in rows if r.get("status") == "OBSERVED_NO_THRESHOLD"]
    promotable = list(facts.get("promotable_candidates") or ())

    # Build deterministic factual snippets strictly from evidence_table
    unmet_bits = [
        f"{r['candidate']} ({r['capability'] or r['dimension']}: {r['metric_id']}={r['value']} {r['unit']} "
        f"vs {r['operator']} {r['threshold']} {r['unit']}, ref={r.get('reference_pose_ref') or 'N/A'} -> UNMET)"
        for r in unmet_rows[:4]
    ]
    unassessed_bits = [
        f"{r['dimension']} ({r['capability']} -> UNASSESSED)"
        for r in unassessed_rows[:4]
    ]
    no_thr_bits = [
        f"{r['candidate']} {r['metric_id']}={r['raw_display']} (source={r.get('source_artifact_ref') or 'N/A'}, OBSERVED_NO_THRESHOLD)"
        for r in no_thr_rows[:3]
    ]

    if zh:
        if promotable and not unmet_rows and not unassessed_rows:
            grounded_title = f"# 研究结论（冻结标准已满足：{len(promotable)} 个可晋级候选）"
            grounded_summary = f"依据同源程序证据表，以下候选满足全部冻结判据：{', '.join(promotable)}。"
        else:
            status_tag = "跨模型门槛未完全达标" if unmet_rows else "含未评估维度"
            if unmet_rows and unassessed_rows:
                status_tag = "冻结门槛未完全达标 · 含未评估维度"
            grounded_title = f"# 研究结论（{status_tag}）"
            parts = []
            if not promotable:
                parts.append("依据同源程序证据表，本轮尚无候选满足全部冻结跨模型晋级判据（可晋级候选数：0）。")
            else:
                parts.append(f"依据同源程序证据表，满足结构门槛候选：{', '.join(promotable)}，但仍存在未评估维度。")
            if unmet_bits:
                parts.append("未达标项（UNMET）：" + "；".join(unmet_bits) + "。")
            if unassessed_bits:
                parts.append("未评估项（UNASSESSED）：" + "；".join(unassessed_bits) + "。")
            if no_thr_bits:
                parts.append("无冻结通过线的实测分值（仅展示数值与来源，不判 MET）：" + "；".join(no_thr_bits) + "。")
            grounded_summary = " ".join(parts)
        grounded_core = grounded_summary
        hyp_heading = "## 假设与下一步建议"
    else:
        if promotable and not unmet_rows and not unassessed_rows:
            grounded_title = f"# Research Findings (Frozen Criteria Met: {len(promotable)} Promotable)"
            grounded_summary = f"Per the programmatic evidence table, promotable candidates meeting all frozen gates: {', '.join(promotable)}."
        else:
            status_tag = "Frozen Criteria Unmet / Unassessed Dimensions"
            grounded_title = f"# Research Findings ({status_tag})"
            parts = []
            if not promotable:
                parts.append("Per the programmatic evidence table, 0 candidates satisfied all frozen cross-model promotion criteria.")
            else:
                parts.append(f"Per the programmatic evidence table, structure-passing candidates: {', '.join(promotable)}, with unassessed dimensions remaining.")
            if unmet_bits:
                parts.append("UNMET: " + "; ".join(unmet_bits) + ".")
            if unassessed_bits:
                parts.append("UNASSESSED: " + "; ".join(unassessed_bits) + ".")
            if no_thr_bits:
                parts.append("Observed without frozen threshold (value + source only, not MET): " + "; ".join(no_thr_bits) + ".")
            grounded_summary = " ".join(parts)
        grounded_core = grounded_summary
        hyp_heading = "## Hypotheses & Next-Step Recommendations"

    # Preserve Lead's exploratory reasoning strictly in the Hypotheses / Next Steps section
    if overclaim_detected:
        title = grounded_title
        summary = grounded_summary
        core_conclusion = grounded_core
        exploratory_text = (
            (
                "以下为 Lead 探索性说明（已因与客观证据表冲突而自动隔离为假设／建议，不作为已证实结论）：\n"
                if zh
                else "Exploratory Lead notes (quarantined as hypotheses/recommendations because draft wording exceeded programmatic evidence table facts):\n"
            )
            + (draft_summary.strip() or draft_rationale.strip())
        )
    else:
        # Even without overclaim, keep title/summary strictly aligned with same-source evidence_table
        title = grounded_title
        summary = grounded_summary
        core_conclusion = draft_summary.strip() if draft_summary and draft_summary.strip() else grounded_core
        exploratory_text = draft_rationale.strip() if draft_rationale and draft_rationale.strip() != core_conclusion else ""

    return {
        "schema": "gx.grounded_presentation/1",
        "evidence_table_digest": evidence_table.get("evidence_table_digest"),
        "title": title,
        "summary": summary,
        "core_conclusion": core_conclusion,
        "hypotheses_heading": hyp_heading,
        "hypotheses_and_next_steps": exploratory_text,
        "overclaim_detected": overclaim_detected,
        "overclaim_findings": overclaims,
        "grounded_from_evidence_table": True,
    }


def render_evidence_table_markdown(evidence_table: Mapping[str, Any], *, zh: bool = True) -> str:
    rows = list(evidence_table.get("rows") or ())
    if not rows:
        return ""
    header = "## 客观证据表（同源事实）" if zh else "## Programmatic Evidence Table (Same-Source Facts)"
    cols = (
        "| 候选 | 维度 / 工具 | 指标 | 实测值 | 参照姿态 | 冻结判据 | 状态 | 来源原件 |"
        if zh
        else "| Candidate | Dimension / Tool | Metric | Observed | Ref Pose | Frozen Rule | Status | Source Artifact |"
    )
    lines = [header, "", cols, "|---|---|---|---|---|---|---|---|"]
    for r in rows:
        rule = (
            f"{r['operator']} {r['threshold']} {r.get('unit', '')}".strip()
            if r.get("threshold") is not None and r.get("operator")
            else ("无冻结通过线" if zh else "No frozen cutoff")
        )
        val_txt = r.get("raw_display") or ("UNASSESSED" if r.get("value") is None else str(r.get("value")))
        ref_pose = r.get("reference_pose_ref") or "—"
        src = r.get("source_artifact_ref") or "—"
        dim_tool = f"{r.get('dimension', '')} · {r.get('capability', '')}".strip(" ·")
        lines.append(
            f"| {r.get('candidate', '')} | {dim_tool} | {r.get('metric_id', '')} | {val_txt} | {ref_pose} | {rule} | **{r.get('status', '')}** | {src} |"
        )
    lines.append("")
    digest = str(evidence_table.get("evidence_table_digest") or "")[:16]
    lines.append(
        (f"证据表摘要：`{digest}` · EC4 独立物理/可开发性不可覆盖跨模型姿态 RMSD 未达标。"
         if zh else f"Evidence table digest: `{digest}` · EC4 independent physics/developability never overrides an unmet pose RMSD gate.")
    )
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Zero-blocking async optional closeout audit (single per-run ticket)
# ---------------------------------------------------------------------------

def is_pure_template_restatement(text: str, evidence_table: Mapping[str, Any]) -> bool:
    """Return True if text merely restates template/measured facts with no free-text recommendation/attribution."""
    cleaned = (text or "").strip()
    if not cleaned:
        return True
    if detect_overclaims(cleaned, evidence_table):
        return False
    if _RECOMMENDATION_SIGNAL.search(cleaned):
        return False
    return True


def validate_verifier_comment(comment: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Enforce the single-actionable-comment contract for read-only Verifier closeout audit."""
    if not isinstance(comment, Mapping):
        return None
    sentence = str(comment.get("sentence") or "").strip()
    source_ref = str(comment.get("source_ref") or "").strip()
    narrowed = str(comment.get("narrowed_wording") or "").strip()
    if not (sentence and source_ref and narrowed):
        return None
    out: dict[str, Any] = {
        "sentence": sentence[:400],
        "source_ref": source_ref[:160],
        "narrowed_wording": narrowed[:400],
    }
    ec4_sug = comment.get("ec4_suggestion")
    if isinstance(ec4_sug, Mapping):
        changes_decision = bool(ec4_sug.get("changes_ranking_or_next_decision"))
        rationale = str(ec4_sug.get("rationale") or "").strip()
        # Never allow single-sequence Pro-Pro heuristic to assert runtime or synthesis verdict
        bad_heuristic = bool(_PRO_PRO_HEURISTIC.search(rationale) and _RUNTIME_OR_SYNTHESIS_ASSERTION.search(rationale))
        if changes_decision and rationale and not bad_heuristic:
            out["ec4_suggestion"] = {
                "changes_ranking_or_next_decision": True,
                "rationale": rationale[:300],
            }
    return out


def trigger_async_closeout_audit(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    trigger_kind: str,
    trigger_event_id: int | None,
    draft_text: str,
    draft_version: str,
    evidence_table: Mapping[str, Any],
    flag_overrides: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Persistently claim the unique per-run closeout audit ticket on an existing recommendation event.

    - Completely separate from `p0_fault_incidents` mid-run diagnostic quota.
    - Pure template restatement with no free-text recommendation/attribution -> 0 Verifier model calls.
    - Second trigger in the same run -> idempotent no-op (never claims a second audit).
    """
    if not upgrade_flags.evidence_table_and_async_audit(conn, run_id, overrides=flag_overrides):
        return None
    if conn.in_transaction:
        raise RuntimeError("trigger_async_closeout_audit must run outside an outer write transaction")

    et_digest = str(evidence_table.get("evidence_table_digest") or "")
    template_only = is_pure_template_restatement(draft_text, evidence_table)
    now = clock.now_iso()

    with store.transaction(conn, transaction_owner="CloseoutAudit", operation="claim_async_audit", run_id=run_id) as tx:
        ensure_tables(tx)
        existing = tx.execute(
            "SELECT * FROM p0_async_closeout_audits WHERE run_id=?", (run_id,)
        ).fetchone()
        if existing is not None:
            return {
                "audit_id": existing["audit_id"],
                "claimed": False,
                "status": existing["status"],
                "model_calls": int(existing["model_calls"] or 0),
                "draft_version": existing["draft_version"],
                "evidence_table_digest": existing["evidence_table_digest"],
            }
        audit_id = "aud_" + ids.sha256_of_obj([run_id, draft_version, et_digest])[:24]
        status = "SKIPPED_TEMPLATE_ONLY" if template_only else "QUEUED"
        model_calls = 0 if template_only else 1
        tx.execute(
            """INSERT INTO p0_async_closeout_audits(
                run_id, audit_id, status, trigger_event_id, trigger_kind,
                draft_version, evidence_table_digest, seat_category,
                model_calls, close_calls, telemetry_purpose, created_at, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                run_id,
                audit_id,
                status,
                trigger_event_id,
                trigger_kind,
                str(draft_version),
                et_digest,
                "evidence_audit",
                model_calls,
                0,
                TELEMETRY_PURPOSE,
                now,
                now,
            ),
        )
        store.append_event(
            tx,
            run_id=run_id,
            kind=EVENT_AUDIT_SKIPPED if template_only else EVENT_AUDIT_QUEUED,
            actor="gx:closeout_audit",
            subject_kind="closeout_audit",
            subject_id=audit_id,
            payload={
                "audit_id": audit_id,
                "status": status,
                "trigger_kind": trigger_kind,
                "trigger_event_id": trigger_event_id,
                "draft_version": str(draft_version),
                "evidence_table_digest": et_digest,
                "seat_category": "evidence_audit",
                "model_calls": model_calls,
                "telemetry_purpose": TELEMETRY_PURPOSE,
            },
        )
    metrics.record(
        "async_closeout_audit_trigger",
        run_id=run_id,
        telemetry_purpose=TELEMETRY_PURPOSE,
        audit_id=audit_id,
        status=status,
        model_calls=model_calls,
    )
    return {
        "audit_id": audit_id,
        "claimed": True,
        "status": status,
        "model_calls": model_calls,
        "seat_category": "evidence_audit",
        "draft_version": str(draft_version),
        "evidence_table_digest": et_digest,
        "telemetry_purpose": TELEMETRY_PURPOSE,
    }


def complete_async_closeout_audit(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    audit_id: str,
    draft_version: str,
    evidence_table_digest: str,
    actionable_comment: Mapping[str, Any] | None = None,
    timed_out: bool = False,
) -> dict[str, Any]:
    """Record the asynchronous Verifier completion (or timeout) bound to `(draft_version, evidence_table_digest)`."""
    now = clock.now_iso()
    validated = None if timed_out else validate_verifier_comment(actionable_comment)
    new_status = "TIMED_OUT" if timed_out else "COMPLETED"
    with store.transaction(conn, transaction_owner="CloseoutAudit", operation="complete_async_audit", run_id=run_id) as tx:
        ensure_tables(tx)
        row = tx.execute(
            "SELECT * FROM p0_async_closeout_audits WHERE run_id=? AND audit_id=?", (run_id, audit_id)
        ).fetchone()
        if row is None:
            raise ValueError(f"Unknown closeout audit {audit_id} for run {run_id}")
        if row["draft_version"] != str(draft_version) or row["evidence_table_digest"] != str(evidence_table_digest):
            new_status = "STALE"
            validated = None
        tx.execute(
            """UPDATE p0_async_closeout_audits
               SET status=?, actionable_comment_json=?, completed_at=?, updated_at=?
               WHERE run_id=? AND audit_id=?""",
            (
                new_status,
                ids.canonical_json(validated) if validated is not None else None,
                now,
                now,
                run_id,
                audit_id,
            ),
        )
        store.append_event(
            tx,
            run_id=run_id,
            kind=EVENT_AUDIT_COMPLETED,
            actor="gx:closeout_audit",
            subject_kind="closeout_audit",
            subject_id=audit_id,
            payload={
                "audit_id": audit_id,
                "status": new_status,
                "draft_version": str(draft_version),
                "evidence_table_digest": str(evidence_table_digest),
                "has_actionable_comment": validated is not None,
                "telemetry_purpose": TELEMETRY_PURPOSE,
            },
        )
    metrics.record(
        "async_closeout_audit_completed",
        run_id=run_id,
        telemetry_purpose=TELEMETRY_PURPOSE,
        audit_id=audit_id,
        status=new_status,
    )
    return {
        "audit_id": audit_id,
        "status": new_status,
        "actionable_comment": validated,
    }


def consume_for_closeout(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    current_draft_version: str,
    evidence_table: Mapping[str, Any],
    draft_title: str | None = None,
    draft_summary: str = "",
    draft_rationale: str = "",
    zh: bool = True,
    flag_overrides: dict[str, Any] | None = None,
    site_charter_archive_path: str | Any | None = None,
) -> dict[str, Any]:
    """Zero-blocking closeout hook called on `gx_close_run`.

    Guarantees:
    - `wait_ms == 0` and `extra_model_calls == 0` in ALL cases (pending, timed out, stale,
      mismatched digest, or 2nd `gx_close_run` call).
    - Always returns the same-source `grounded_presentation` so title, summary, and conclusion
      can never contradict `evidence_table`.
    """
    grounded = enforce_evidence_grounded_presentation(
        draft_title=draft_title,
        draft_summary=draft_summary,
        draft_rationale=draft_rationale,
        evidence_table=evidence_table,
        zh=zh,
    )
    et_digest = str(evidence_table.get("evidence_table_digest") or "")
    if not upgrade_flags.evidence_table_and_async_audit(conn, run_id, overrides=flag_overrides):
        return {
            "enabled": False,
            "wait_ms": 0,
            "extra_model_calls": 0,
            "adopted_comment": None,
            "grounded_presentation": grounded,
        }

    adopted_comment = None
    audit_status = "NOT_TRIGGERED"
    bypass_reason = None
    close_call_num = 1
    now = clock.now_iso()

    def _consume_tx(tx: sqlite3.Connection) -> None:
        nonlocal adopted_comment, audit_status, bypass_reason, close_call_num
        ensure_tables(tx)
        row = tx.execute("SELECT * FROM p0_async_closeout_audits WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            bypass_reason = "no_async_audit_claimed"
            return
        close_call_num = int(row["close_calls"] or 0) + 1
        tx.execute(
            "UPDATE p0_async_closeout_audits SET close_calls=?, updated_at=? WHERE run_id=?",
            (close_call_num, now, run_id),
        )
        audit_status = str(row["status"])
        if close_call_num >= 2:
            bypass_reason = "second_close_run_zero_wait"
        elif audit_status != "COMPLETED":
            bypass_reason = f"audit_status_{audit_status.lower()}_zero_wait"
        elif row["draft_version"] != str(current_draft_version):
            bypass_reason = "draft_version_changed_zero_wait"
        elif row["evidence_table_digest"] != et_digest:
            bypass_reason = "evidence_table_digest_changed_zero_wait"
        else:
            raw_c = row["actionable_comment_json"]
            adopted_comment = json.loads(raw_c) if raw_c else None

        if bypass_reason:
            store.append_event(
                tx,
                run_id=run_id,
                kind=EVENT_AUDIT_BYPASSED_ZERO_WAIT,
                actor="gx:closeout_audit",
                subject_kind="closeout_audit",
                subject_id=row["audit_id"],
                payload={
                    "audit_id": row["audit_id"],
                    "reason": bypass_reason,
                    "close_call_num": close_call_num,
                    "wait_ms": 0,
                    "extra_model_calls": 0,
                    "overclaim_corrected_programmatically": grounded["overclaim_detected"],
                    "telemetry_purpose": TELEMETRY_PURPOSE,
                },
            )

    if conn.in_transaction:
        _consume_tx(conn)
    else:
        with store.transaction(conn, transaction_owner="CloseoutAudit", operation="consume_closeout_audit", run_id=run_id) as tx:
            _consume_tx(tx)

    metrics.record(
        "async_closeout_audit_closeout",
        run_id=run_id,
        telemetry_purpose=TELEMETRY_PURPOSE,
        audit_status=audit_status,
        close_call_num=close_call_num,
        wait_ms=0,
        extra_model_calls=0,
        overclaim_detected=grounded["overclaim_detected"],
    )
    charter_archived = None
    if site_charter_archive_path:
        try:
            from . import design_charter
            charter_archived = design_charter.archive_on_closeout(
                conn,
                run_id,
                site_archive_path=site_charter_archive_path,
                evidence_table=evidence_table,
            )
        except Exception:
            charter_archived = None

    return {
        "enabled": True,
        "audit_status": audit_status,
        "close_call_num": close_call_num,
        "wait_ms": 0,
        "extra_model_calls": 0,
        "adopted_comment": adopted_comment,
        "bypass_reason": bypass_reason,
        "grounded_presentation": grounded,
        "charter_archived": charter_archived,
    }
