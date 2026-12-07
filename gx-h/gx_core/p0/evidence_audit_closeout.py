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

from contextlib import nullcontext
import gzip
from functools import lru_cache
import json
import math
import re
import sqlite3
from typing import Any, Mapping

from adapters.scientific import binding_coverage
from adapters.scientific.method_contracts import cohort_score_mode, entity_key

from .. import metrics
from ..artifacts import ArtifactService
from ..domain import clock, ids
from ..errors import GxError
from ..persistence import store
from .v62_outputs import frozen_confidence_gates
from . import evaluation_roles, handoff_adapters, manifest, molecule_adjudication, scientific_units, upgrade_flags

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


def _participates_in_adjudication(record: Mapping[str, Any]) -> bool:
    return (not record.get("role_assessment") and not record.get("adjudication_exclusion")
            and record.get("affects_promotion") is not False)


def _candidate_comparison(role, dimension):
    return role == "candidate_eval" and dimension in {
        "cross_model_pose_rmsd", "inter_model_consensus", "site_contact_clash_filtered",
        "interface_developability_ec4", "experimental_binding_kd", "scientific_verification", "confidence_gate",
    }


def _exclude_unattributed(reasons, records):
    for record in records:
        record["adjudication_exclusion"] = reasons
        record["affects_promotion"] = False


_OPERATORS = {"ge": ">=", "gt": ">", "le": "<=", "lt": "<", "eq": "==", "=": "=="}


def _compare(value: float, operator: str, threshold: float) -> bool:
    op = _OPERATORS.get(operator, operator)
    return scientific_units.assess_reading(value, {"operator": op, "threshold": threshold}) == "MET"


def _load_published_json(conn: sqlite3.Connection, assets: ArtifactService, run_id: str, ref: str, sha: str | None = None) -> dict[str, Any] | None:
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
    direct_required = (isinstance(cons, dict) and cons.get("required") is True
                       and not isinstance(cons.get("max_inter_model_rmsd_angstrom"), bool)
                       and max_inter_model is not None and math.isfinite(max_inter_model) and max_inter_model > 0)
    min_indep = None
    formal_consensus = isinstance(cons, dict) and ("min_independent_families" in cons or "required" in cons)
    for raw_mi in (
        cons.get("min_independent_families") if isinstance(cons, dict) else None,
        doc.get("min_independent_architectures"),
        doc.get("required_independent_models"),
        cons.get("min_independent_architectures") if isinstance(cons, dict) else None,
        (dims.get("orthogonality") or {}).get("min_independent_architectures") if isinstance(dims.get("orthogonality"), dict) else None,
    ):
        if isinstance(raw_mi, int) and not isinstance(raw_mi, bool) and raw_mi >= 1:
            min_indep = raw_mi
            break
    task_mode = str(doc.get("task_mode") or "").strip().lower() or None
    if min_indep is None and task_mode in ("single_model", "single_model_exploratory", "exploratory_single_model"):
        min_indep = 1
    if formal_consensus and min_indep is None:
        min_indep = 2
    return {
        "schema": doc.get("schema"),
        "source_ref": ref,
        "criteria_sha256": sha,
        "target_spec_sha256": doc.get("target_spec_sha256"),
        "pose_rmsd_max_angstrom": pose_max,
        **({"pose_required": False} if isinstance(dims.get("pose_preservation"), dict)
           and dims["pose_preservation"].get("required") is False else {}),
        "min_hotspot_hits": min_hs,
        "min_hotspot_contacts": min_hs,
        "contact_cutoff_angstrom": contact_cutoff,
        "bond_range_angstrom": bond_range,
        "min_clash_angstrom": min_clash,
        "max_inter_model_rmsd_angstrom": max_inter_model,
        **({"direct_rmsd_required": True} if direct_required else {}),
        "min_independent_architectures": min_indep,
        **({"min_independent_families": min_indep, "consensus_required": cons.get("required", True)}
           if formal_consensus else {}),
        "task_mode": task_mode,
        "applicable_scope": doc.get("applicable_scope"),
        "criteria_unresolved": False,
        "confidence_gates": doc.get("confidence_gates") or [],
        "raw_dimensions": dims,
        **({"divergence_adjudication_policy": molecule_adjudication.SCOPED}
           if doc.get("divergence_adjudication_policy") == molecule_adjudication.SCOPED else {}),
    }


def _extract_criteria_index(
    conn: sqlite3.Connection,
    assets: ArtifactService,
    run_id: str,
    *,
    through_event: int | None = None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Read all visible versioned evaluation criteria up to `through_event` (outside write tx)."""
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
        "min_independent_architectures": None,
        "task_mode": None,
        "criteria_unresolved": False,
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


def _read_admission(conn, job_id):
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
        return json.loads(row[0])
    except (TypeError, ValueError):
        return {}


def _read_admission_inputs(conn, job_id):
    adm = _read_admission(conn, job_id)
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
) -> list[dict[str, Any]]:
    """Walk each bound candidate input, including the sequence input of a structure bridge."""
    chain = [dict(step) for step in (explicit_chain or ()) if isinstance(step, dict)]
    if _sm is None:
        return chain
    recorded = {(step.get("job_id"), step.get("capability")) for step in chain}
    visited = set()
    pending = [(job_id, current_cap, False)]
    while pending:
        job, cap, expanded = pending.pop()
        if expanded or not job:
            if cap and (job, cap) not in recorded:
                chain = _sm.append_lineage_chain(chain, {"capability": cap, "job_id": job})
                recorded.add((job, cap))
            continue
        if job in visited:
            continue
        visited.add(job)
        pending.append((job, cap, True))
        inputs = _read_admission_inputs(conn, job)
        pins = [inputs[role] for role in ("parent_cohort", "sequence_cohort", "structure", "backbone", "input_structure")
                if role in inputs]
        if not pins:
            continue
        parents = conn.execute("""
            SELECT j.job_id, j.capability_id, j.capability_version
            FROM json_each(?) i
            JOIN artifacts a ON a.artifact_ref=json_extract(i.value,'$.artifact_ref')
            JOIN jobs j ON j.job_id=a.job_id
            WHERE a.sha256=coalesce(json_extract(i.value,'$.sha256'),a.sha256)
              AND j.run_id=(SELECT run_id FROM jobs WHERE job_id=?)
            ORDER BY i.key DESC""", (json.dumps(pins), job))
        for parent, method, version in parents:
            if not str(method).startswith("macrocycle-target-prep"):
                pending.append((parent, f"{method}@{version}" if version else method, False))
    return chain


def _classify_origin_and_eval_role(
    conn: sqlite3.Connection,
    *,
    job_id: str | None,
    capability: str,
    lineage: Mapping[str, Any],
    lineage_chain: list[dict[str, Any]],
    admission_inputs: Mapping[str, Any],
    science_contract: Mapping[str, Any],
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

    struct_inp = admission_inputs.get("structure") or {}
    struct_ref = struct_inp.get("artifact_ref")
    struct_meta = None
    if struct_ref:
        try:
            struct_meta = conn.execute(
                "SELECT kind, origin FROM artifacts WHERE artifact_ref=?",
                (struct_ref,),
            ).fetchone()
        except sqlite3.Error:
            struct_meta = None

    # The bound input can explicitly represent a sequence carrier. How its
    # bytes were transferred describes custody, not the purpose of this review.
    if eval_role is None and (origin == "carrier_sequence" or
            (struct_meta and (struct_meta[0] == "sequence_carrier" or struct_meta[1] == "carrier_sequence"))):
        if lineage.get("parent_match_type") in (None, "", "standalone", "none"):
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

    if eval_role is None:
        eval_role = evaluation_roles.parent_comparison_role(c_obj, lineage, admission_inputs, science_contract)
    return origin or ("UNKNOWN" if eval_role == "UNKNOWN" else "de_novo"), eval_role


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
            "bond_range_angstrom": frozen_bond_range,
        },
        "model_diagnostic_window": diag,
    }


def _job_settled_through_event(conn: sqlite3.Connection, run_id: str, job_id: str | None, through_event: int | None) -> bool:
    """Return True if `job_id` has reached terminal SUCCEEDED by `through_event` (or has no job-transition events)."""
    if through_event is None or not job_id:
        return True
    try:
        has_terminal = conn.execute(
            """SELECT 1 FROM events
               WHERE run_id=? AND subject_id=? AND kind='job.transition'
                 AND new_state IN ('SUCCEEDED', 'FAILED', 'CANCELLED')
               LIMIT 1""",
            (run_id, job_id),
        ).fetchone()
        if has_terminal is None:
            # Also check if any v6.node.settled event exists for this job
            has_node_settled = conn.execute(
                """SELECT 1 FROM events e
                   LEFT JOIN v6_nodes n ON n.run_id=e.run_id AND n.node_id=e.subject_id
                   WHERE e.run_id=? AND e.kind='v6.node.settled'
                     AND (e.subject_id=? OR n.job_id=? OR json_extract(e.payload_json, '$.job_id')=?)
                   LIMIT 1""",
                (run_id, job_id, job_id, job_id),
            ).fetchone()
            if has_node_settled is None:
                return True
        ok_job = conn.execute(
            """SELECT 1 FROM events
               WHERE run_id=? AND subject_id=? AND kind='job.transition'
                 AND new_state='SUCCEEDED' AND event_id<=?
               LIMIT 1""",
            (run_id, job_id, int(through_event)),
        ).fetchone()
        if ok_job is not None:
            return True
        ok_node = conn.execute(
            """SELECT 1 FROM events e
               LEFT JOIN v6_nodes n ON n.run_id=e.run_id AND n.node_id=e.subject_id
               WHERE e.run_id=? AND e.kind='v6.node.settled'
                 AND e.new_state IN ('SUCCEEDED', 'REUSED')
                 AND (e.subject_id=? OR n.job_id=? OR json_extract(e.payload_json, '$.job_id')=?)
                 AND e.event_id<=?
               LIMIT 1""",
            (run_id, job_id, job_id, job_id, int(through_event)),
        ).fetchone()
        return ok_node is not None
    except sqlite3.Error:
        return True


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
        jid = str(r[0]) if r[0] else None
        if through_event is not None:
            if r[1]:
                ev = conn.execute(
                    "SELECT 1 FROM events WHERE run_id=? AND kind='artifact.published' "
                    "AND subject_id=? AND event_id<=? LIMIT 1",
                    (run_id, r[1], int(through_event)),
                ).fetchone()
                if not ev:
                    continue
            if jid and not _job_settled_through_event(conn, run_id, jid, through_event):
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


def _load_bound_target_structure(
    conn: sqlite3.Connection,
    assets: ArtifactService,
    run_id: str,
    spec: Mapping[str, Any],
    *,
    through_event: int | None = None,
):
    """Load the bound target structure (`target_spec.structure.sha256`, e.g. prepared-target.cif) outside write tx."""
    if _sm is None or not isinstance(spec, Mapping):
        return None
    ts_struct = spec.get("structure")
    ts_sha = str(ts_struct.get("sha256") or "").strip() if isinstance(ts_struct, Mapping) else ""
    if not ts_sha:
        return None
    try:
        if through_event is not None:
            row = conn.execute(
                """SELECT a.artifact_ref, a.sha256, a.rel_path FROM artifacts a
                   WHERE a.run_id=? AND a.sha256=? AND a.published=1
                     AND (a.rel_path LIKE '%.cif' OR a.rel_path LIKE '%.pdb' OR a.kind='mmcif_structure')
                     AND EXISTS (
                         SELECT 1 FROM events e
                         WHERE e.run_id=a.run_id AND e.kind='artifact.published'
                           AND e.subject_id=a.artifact_ref AND e.event_id<=?
                     )
                   ORDER BY a.rowid ASC LIMIT 1""",
                (run_id, ts_sha, int(through_event)),
            ).fetchone()
        else:
            row = conn.execute(
                """SELECT artifact_ref, sha256, rel_path FROM artifacts
                   WHERE run_id=? AND sha256=? AND published=1
                     AND (rel_path LIKE '%.cif' OR rel_path LIKE '%.pdb' OR kind='mmcif_structure')
                   ORDER BY rowid ASC LIMIT 1""",
                (run_id, ts_sha),
            ).fetchone()
        if not row:
            return None
        raw = assets.read_bytes(row[0], expected_sha256=row[1]).decode("utf-8", errors="replace")
        return _sm.parse_structure_text(raw, source_path=str(row[2]), strip_origin_sidechains=False)
    except Exception:
        return None


_MSA_INPUT_ROLES = frozenset({"target_msa", "receptor_msa", "msa", "msa_json", "af3_msa", "a3m", "msa_a3m"})
_TEMPLATE_INPUT_ROLES = frozenset({"template", "templates", "receptor_template", "template_cif", "template_pdb"})
_MSA_CAPABLE_TOKENS = ("protenix", "af2", "af3", "alphafold", "boltz", "colabfold", "cofold", "fold")


def _extract_job_execution_conditions(
    conn: sqlite3.Connection,
    run_id: str,
    job_id: str | None,
    capability: str,
    doc: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Extract purely objective execution conditions from a job's existing admission manifest (no causal prose)."""
    cap_str = str(capability or "")
    cap_low = cap_str.lower()
    inputs = _read_admission_inputs(conn, job_id)
    ts_ref = str((inputs.get("target_spec") or {}).get("artifact_ref") or "").strip()

    def _is_real_bound(role_names: frozenset[str]) -> tuple[bool | None, str | None]:
        matched_role = None
        for rname, pin in inputs.items():
            if str(rname).lower() in role_names and isinstance(pin, dict):
                matched_role = (rname, pin)
                break
        if matched_role is None:
            return None, None
        _, pin = matched_role
        aref = str(pin.get("artifact_ref") or "").strip()
        if not aref or (ts_ref and aref == ts_ref):
            # Placeholder sentinel pointing at target_spec.json itself -> not a bound MSA/template artifact
            return False, None
        try:
            arow = conn.execute(
                "SELECT kind, rel_path FROM artifacts WHERE run_id=? AND artifact_ref=? LIMIT 1",
                (run_id, aref),
            ).fetchone()
            if arow and str(arow[0] or "").lower() in ("gx_target_spec", "target_spec", "gx_evaluation_criteria"):
                return False, None
        except sqlite3.Error:
            pass
        return True, aref

    msa_bound, msa_ref = _is_real_bound(_MSA_INPUT_ROLES)
    tpl_bound, tpl_ref = _is_real_bound(_TEMPLATE_INPUT_ROLES)

    # Corroborate with objective msa_reuse field in cohort document when present
    if isinstance(doc, Mapping) and isinstance(doc.get("msa_reuse"), Mapping):
        used_flag = doc["msa_reuse"].get("used")
        if isinstance(used_flag, bool):
            msa_bound = used_flag

    tags_zh: list[str] = []
    tags_en: list[str] = []
    if msa_bound is True:
        tags_zh.append("含受体MSA")
        tags_en.append("receptor_msa=bound")
    elif msa_bound is False:
        tags_zh.append("无受体MSA")
        tags_en.append("receptor_msa=none")
    if tpl_bound is True:
        tags_zh.append("含模板")
        tags_en.append("template=bound")

    return {
        "capability": cap_str,
        "receptor_msa_bound": msa_bound,
        "receptor_msa_ref": msa_ref,
        "template_bound": tpl_bound,
        "template_ref": tpl_ref,
        "summary_zh": "、".join(tags_zh),
        "summary_en": ", ".join(tags_en),
    }


def _published_model_structure(conn, assets, job_id, structure, sha, through_event):
    """Identify a real coordinate output bound to this candidate and the same evaluator job."""
    ref = structure.get("artifact_ref")
    path = structure.get("path") or structure.get("rel_path")
    if not job_id or not (ref or sha or path):
        return None
    row = conn.execute("""
        SELECT a.artifact_ref, a.sha256, a.rel_path FROM artifacts a
        WHERE a.job_id=? AND a.published=1
          AND (? IS NULL OR a.artifact_ref=?) AND (? IS NULL OR a.sha256=?)
          AND (? IS NULL OR a.rel_path IN (?, 'files/' || ?))
          AND (? IS NULL OR EXISTS (SELECT 1 FROM events e WHERE e.run_id=a.run_id
               AND e.kind='artifact.published' AND e.subject_id=a.artifact_ref AND e.event_id<=?))
        ORDER BY a.rowid LIMIT 1""",
        (job_id, ref, ref, sha, sha, path, path, path, through_event, through_event)).fetchone()
    if row is None:
        return None
    try:
        raw = assets.read_bytes(row[0], expected_sha256=row[1])
        if raw.startswith(b"\x1f\x8b"):
            raw = gzip.decompress(raw)
        parsed = _sm.parse_structure_text(raw.decode("utf-8"), source_path=str(row[2]).removesuffix(".gz"))
        return row[0] if parsed.chains else None
    except Exception:
        return None


_SITE_METRICS = ("effective_hotspot_hits", "hotspot_contacts_count", "hotspot_hits", "site_contact_hits")
_POSE_METRIC = "complex_binder_pose_rmsd_angstrom"


def _required_readings(criteria, gates=None):
    """Only an explicitly binding, numerically comparable rule requires a measurement."""
    dims = criteria.get("raw_dimensions") or {}
    rules = {}
    for name, metrics, operator, key, unit in (
        ("site_contact", _SITE_METRICS, ">=", "min_hotspot_hits", "1"),
        ("pose_preservation", (_POSE_METRIC,), "<=", "max_pose_rmsd_angstrom", "angstrom"),
    ):
        dim = dims.get(name) or {}
        threshold = dim.get(key)
        valid = type(threshold) in (int, float) and math.isfinite(threshold)
        if valid:
            valid = (threshold >= 0 and threshold == int(threshold)) if name == "site_contact" else threshold > 0
        if dim.get("required") is True and valid:
            rules[name] = dict(metrics=metrics, operator=operator, threshold=threshold, unit=unit)
    site = dims.get("site_contact") or {}
    coverage = site.get("min_hotspot_coverage")
    # Zero is the schema-required neutral coverage floor in historical hit-count-only profiles.
    if site.get("required") is True and type(coverage) in (int, float) and coverage > 0:
        rules["site_coverage"] = dict(metrics=("hotspot_coverage", "hotspot_coverage_fraction"),
                                      operator=">=", threshold=coverage, unit="1")
    mode = str(criteria.get("applicable_scope") or "").partition("_")[0]
    for i, gate in enumerate(frozen_confidence_gates(criteria) if gates is None else gates):
        if (isinstance(gate, Mapping) and gate.get("required") and gate.get("scope") in ("all", mode)
                and gate.get("operator") in _OPERATORS and isinstance(gate.get("metric"), str)
                and type(gate.get("threshold")) in (int, float)):
            op = _OPERATORS[gate["operator"]]
            rules[f"confidence_gates/{i}"] = dict(metrics=(gate["metric"],), operator=op,
                                                  threshold=gate["threshold"], scope=gate["scope"], unit=gate["unit"])
    if criteria.get("direct_rmsd_required"):
        rules["inter_model_consensus"] = dict(metrics=("direct_inter_model_ligand_rmsd_angstrom",), operator="<=",
                                              threshold=criteria["max_inter_model_rmsd_angstrom"], unit="angstrom")
    return rules


def _assess_score(metric, value, unit, rule, *, quantity_kind=None):
    """Carry the observation and the independent frozen cutoff into both projections."""
    threshold = rule.get("threshold")
    threshold_unit = rule.get("unit")
    if threshold is None:
        status = "OBSERVED_NO_THRESHOLD" if value is not None else "UNASSESSED"
    elif threshold_unit is None:
        status = "UNASSESSED"
    else:
        status = scientific_units.assess_reading(value, rule, unit=unit, quantity_kind=quantity_kind)
    return dict(metric_id=metric, value=value, unit=unit, operator=rule.get("operator"),
                threshold=threshold, threshold_unit=threshold_unit, status=status)


def _audit_job_structure_hotspots(
    conn: sqlite3.Connection,
    assets: ArtifactService,
    run_id: str,
    job_id: str | None,
    *,
    candidate_struct_sha: str | None = None,
    candidate_struct_path: str | None = None,
    read_job_receipt=None,
    contact_cutoff: float = 4.0,
    clash_cutoff: float = 2.0,
    min_hotspot_hits: int | None = None,
    through_event: int | None = None,
    target_struct_cache: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Independently compute clash-filtered hotspot hits from that candidate's bound coordinates (outside write tx)."""
    if _sm is None or not job_id:
        return None
    if through_event is not None and not _job_settled_through_event(conn, run_id, job_id, through_event):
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
    chosen = None
    # Strictly bind to this candidate's own structure file when declared (never share crows[0] across distinct candidates!)
    if candidate_struct_sha:
        chosen = next((r for r in crows if str(r[1]) == str(candidate_struct_sha)), None)
        if chosen is None:
            # Look up by exact SHA across the run (respecting through_event)
            if through_event is not None:
                chosen = conn.execute(
                    """SELECT a.artifact_ref, a.sha256, a.rel_path FROM artifacts a
                       WHERE a.run_id=? AND a.sha256=? AND a.published=1
                         AND (a.rel_path LIKE '%.cif' OR a.rel_path LIKE '%.pdb' OR a.kind='mmcif_structure')
                         AND EXISTS (
                             SELECT 1 FROM events e
                             WHERE e.run_id=a.run_id AND e.kind='artifact.published'
                               AND e.subject_id=a.artifact_ref AND e.event_id<=?
                         )
                       ORDER BY a.rowid ASC LIMIT 1""",
                    (run_id, str(candidate_struct_sha), int(through_event)),
                ).fetchone()
            else:
                chosen = conn.execute(
                    """SELECT artifact_ref, sha256, rel_path FROM artifacts
                       WHERE run_id=? AND sha256=? AND published=1
                         AND (rel_path LIKE '%.cif' OR rel_path LIKE '%.pdb' OR kind='mmcif_structure')
                       ORDER BY rowid ASC LIMIT 1""",
                    (run_id, str(candidate_struct_sha)),
                ).fetchone()
            if chosen is None:
                # Candidate explicitly declared a specific structure SHA that isn't published/visible -> do NOT borrow another candidate's structure!
                return None
    if chosen is None and candidate_struct_path:
        base_name = str(candidate_struct_path).replace("\\", "/").rsplit("/", 1)[-1]
        if base_name:
            chosen = next(
                (r for r in crows if str(r[2]).replace("\\", "/").endswith("/" + base_name) or str(r[2]) == base_name),
                None,
            )
            if chosen is None and len(crows) > 1:
                return None
    if chosen is None:
        if not crows:
            return None
        if len(crows) > 1:
            chosen = next(
                (r for r in crows if str(r[2]).endswith(("refolded-complex.cif", "passing-candidate.cif", "bridged-candidate.cif"))),
                None,
            )
            if chosen is None:
                return None
        else:
            chosen = crows[0]
    try:
        raw_text = assets.read_bytes(chosen[0], expected_sha256=chosen[1]).decode("utf-8", errors="replace")
        parsed = _sm.parse_structure_text(raw_text, source_path=str(chosen[2]), strip_origin_sidechains=True)
        from .sci_verification import _extract_target_intent, _infer_ligand_and_receptor_chains, evaluated_coordinate_row
        receipt = read_job_receipt(job_id) if read_job_receipt else None
        settled = evaluated_coordinate_row(receipt or {}, chosen[1])
        bound = _extract_target_intent(spec)
        structure = spec.get("structure") or {}
        ts_struct_sha = structure.get("sha256")
        if ts_struct_sha == chosen[1] and structure.get("model") is not None:
            parsed = parsed.select_model(structure["model"])
        rec_id, lig_id = _infer_ligand_and_receptor_chains(
            parsed, locked_receptors=bound["target_chains"], bound_binders=bound["binder_chains"])
        if not bound["target_chains"] or not rec_id or not lig_id:
            return None
        if target_struct_cache is not None and ts_struct_sha and ts_struct_sha in target_struct_cache:
            bound_target_struct = target_struct_cache[ts_struct_sha]
        else:
            bound_target_struct = _load_bound_target_structure(conn, assets, run_id, spec, through_event=through_event)
            if target_struct_cache is not None and ts_struct_sha:
                target_struct_cache[ts_struct_sha] = bound_target_struct
        audit = _sm.check_clashes_and_hotspots(
            parsed,
            ligand_chain_id=lig_id,
            receptor_chain_id=rec_id,
            hotspots=spec.get("hotspot_residues") or (),
            clash_cutoff_angstrom=clash_cutoff,
            hotspot_contact_cutoff_angstrom=contact_cutoff,
            min_hotspot_hits=min_hotspot_hits,
            closure=settled.get("closure"),
            target_spec=spec,
            reference_structure=bound_target_struct,
        )
        audit["structure_artifact_ref"] = chosen[0]
        audit["structure_sha256"] = chosen[1]
        return audit
    except Exception:
        return None


_MOLECULAR_COHORT_KINDS = frozenset({
    "gx_candidate_cohort",
    "candidate_cohort",
    "ec4_developability_report",
})
_MOLECULAR_SCHEMA_PREFIXES = (
    "gx.macrocycle",
    "gx.eval_card",
    "gx.candidate_cohort",
    "gx.ec4",
    "gx.target_spec",
    "gx.evaluation_criteria",
)
_MOLECULAR_CAP_TOKENS = (
    "macrocycle",
    "protenix",
    "af2",
    "af3",
    "boltz",
    "rfpeptides",
    "highfold",
    "bindcraft",
    "cofold",
    "refold",
    "developability",
    "stage1-filter",
    "eval-macrocycle",
    "ligandmpnn",
    "proteinmpnn",
    "rfd",
)
_LITERATURE_CAP_OR_DOMAIN_TOKENS = (
    "literature",
    "pubmed",
    "europepmc",
    "scholar",
    "citation",
    "survey",
    "review",
    "search",
    "web_fetch",
    "web-fetch",
)
_MOLECULAR_MEASUREMENT_KEYS = frozenset({
    "iptm",
    "ptm",
    "plddt",
    "pae",
    "min_pae",
    "interface_pae",
    "rmsd",
    "ligand_rmsd",
    "pose_rmsd",
    "hotspot_contact_count",
    "hotspot_contacts",
    "cyclization_bond_length_angstrom",
    "bond_length",
    "ddg",
    "dg_separated",
    "sasa",
    "sc_value",
    "kd",
    "ic50",
    "ki",
    "dockq",
    "clash_count",
})


_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_MOLECULAR_VERDICT_TOKENS = (
    "pose", "rmsd", "hotspot", "bond", "clash", "ec4", "interface", "cycliz",
    "developability", "orthogonal", "criteria", "receptor", "ligand", "peptide",
    "macrocycle", "iptm", "plddt", "pae", "sasa", "ddg",
)
_MOLECULAR_LINEAGE_KEYS = frozenset({
    "chemistry", "target_spec_sha256", "criteria_sha256", "evaluation_criteria_sha256",
    "conformer_structure_sha256", "annotated_structure_sha256", "raw_structure_sha256",
    "reference_structure_sha256", "input_structure_sha256", "parent_cohort_artifact_ref",
})


def _is_hex64(val: Any) -> bool:
    return isinstance(val, str) and bool(_HEX64_RE.match(val.strip()))


def _declared_shas(*fields: Any) -> list[str]:
    """Keep every distinct SHA declared for one input, including aggregate side receipts."""
    shas = []
    for field in fields:
        for value in (field if isinstance(field, list) else (field,)):
            if _is_hex64(value):
                digest = value.strip().lower()
                if digest not in shas:
                    shas.append(digest)
    return shas


def _is_molecular_cohort_artifact(kind: str | None, cap_id: str | None, doc: Mapping[str, Any]) -> bool:
    """Return True only when an artifact with `candidates` is a genuine molecular/macrocycle evaluation cohort.

    Protects ordinary literature reports or non-molecular summaries whose JSON happens to contain generic
    keys like `target_id` and `candidates` from being misclassified as macrocycle promotion cohorts or
    injected with EC4 / wet-lab Kd / '0 candidates promotable' rewrites.
    """
    kind_l = str(kind or "").strip().lower()
    cap_l = str(cap_id or "").strip().lower()
    schema_l = str(doc.get("schema") or "").strip().lower()
    if kind_l in _MOLECULAR_COHORT_KINDS:
        return True
    if any(schema_l.startswith(pfx) for pfx in _MOLECULAR_SCHEMA_PREFIXES):
        return True
    domain_hint = " ".join(
        str(doc.get(k) or "").strip().lower()
        for k in ("domain", "report_type", "artifact_type", "study_type", "kind")
    )
    if any(tok in domain_hint for tok in _LITERATURE_CAP_OR_DOMAIN_TOKENS):
        return False
    if any(tok in cap_l for tok in _LITERATURE_CAP_OR_DOMAIN_TOKENS):
        return False
    if any(tok in cap_l for tok in _MOLECULAR_CAP_TOKENS):
        return True
    if _is_hex64(doc.get("target_spec_sha256")) or _is_hex64(doc.get("evaluation_criteria_sha256")):
        return True

    cands = doc.get("candidates")
    if not isinstance(cands, list) or not cands:
        return False
    for cand in cands:
        if not isinstance(cand, Mapping):
            continue
        verdicts = cand.get("verdicts")
        if isinstance(verdicts, Mapping) and verdicts:
            v_keys = " ".join(str(k).lower() for k in verdicts.keys())
            if any(tok in v_keys for tok in _MOLECULAR_VERDICT_TOKENS):
                return True
        lineage = cand.get("evaluation_lineage")
        if isinstance(lineage, Mapping) and (set(lineage.keys()) & _MOLECULAR_LINEAGE_KEYS):
            return True
        raw_m = cand.get("raw_measurements")
        if isinstance(raw_m, Mapping) and raw_m:
            lower_keys = {str(k).strip().lower() for k in raw_m}
            if lower_keys & _MOLECULAR_MEASUREMENT_KEYS or any(
                any(tok in k for tok in ("rmsd", "iptm", "plddt", "pae", "hotspot", "bond", "clash", "sasa", "ddg"))
                for k in lower_keys
            ):
                return True
    return False


def _apply_required_claims(query, evaluations, rows):
    """Use the settlement's evaluation, linking it only to the exact assessed molecular scope."""
    from .design_charter import settlement_view
    from .v62_outputs import declared_claim_jobs
    job_ids = declared_claim_jobs(query.conn, query.scope_id)
    cohort_rows = {(r["source_artifact_ref"], r.get("cohort_pointer")): r for r in evaluations
                   if r.get("eval_role") == "candidate_eval" and _participates_in_adjudication(r)}
    formal_scopes = {}
    for settlement in settlement_view(query.conn, query.scope_id, query.as_of_seq, job_ids=job_ids):
        for claim in settlement.get("required_claim_assessments", ()):
            scope = claim["scope"]
            row = dict(claim, affects_promotion=False)
            if claim.get("scope_type") == "conformer":
                row["candidate"] = row.get("candidate") or scope.get("candidate")
                records = [
                    cohort_rows[key]
                    for subject in claim.get("bound_evaluations", ())
                    if subject.get("cohort_ref") and subject.get("cohort_pointer")
                    and (key := (subject["cohort_ref"], subject["cohort_pointer"])) in cohort_rows
                    and (
                        not subject.get("conformer_structure_sha256")
                        or not cohort_rows[key].get("conformer_structure_sha256")
                        or cohort_rows[key]["conformer_structure_sha256"] == subject["conformer_structure_sha256"]
                    )
                ]
                if records:
                    row.update(affects_promotion=True, eval_role="candidate_eval")
                if len(records) == 1:
                    rec = records[0]
                    row.update({k: rec[k] for k in ("candidate", "canonical_entity_key", "evaluation_id",
                                                    "conformer_structure_sha256")})
                for rec in records:
                    rec["metrics"].append(dict(row))
                if not records and row.get("conformer_relation") == "new_conformer":
                    cscope = {
                        "candidate": row.get("candidate"),
                        "conformer_structure_sha256": row.get("conformer_structure_sha256"),
                        "conformer_artifact_ref": row.get("conformer_artifact_ref"),
                    }
                    key = (claim["job_id"], scientific_units.identity_key(cscope))
                    decision = formal_scopes.setdefault(key, dict(job_id=claim["job_id"], scope=cscope, claims={}))
                    decision["claims"][claim["dimension"]] = row["status"]
            else:
                # Benchmark clauses and solver inputs adjudicate their own task/port.
                key = (claim["job_id"], scientific_units.identity_key(scope))
                decision = formal_scopes.setdefault(key, dict(job_id=claim["job_id"], scope=scope, claims={}))
                decision["claims"][claim["dimension"]] = row["status"]
            rows.append(row)
    for decision in formal_scopes.values():
        statuses = decision["claims"].values()
        decision["status"] = next((s for s in ("CONTRADICTED", "UNMET", "UNASSESSED") if s in statuses), "MET")
    return list(formal_scopes.values())


def build_evidence_table(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    through_event: int | None = None,
    explicit_observations: list[dict[str, Any]] | None = None,
    frozen_criteria_override: dict[str, Any] | None = None,
    evidence_query=None,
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
    from .v62_sources import permits_evidence_io
    if not permits_evidence_io(conn):
        raise RuntimeError("build_evidence_table must run outside the SQLite write transaction")
    if evidence_query is None:
        from .v62_sources import EvidenceQuery, head_seq
        from .v621_policy import pinned
        evidence_query = EvidenceQuery(conn, run_id, head_seq(conn) if through_event is None else through_event,
                                       pinned(conn, run_id), "LEAD")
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

    @lru_cache(maxsize=None)
    def read_job_receipt(job_id):
        ref = sci_receipts.get(job_id, {}).get("receipt_artifact_ref")
        return _load_published_json(conn, assets, run_id, ref) if ref else None

    from . import macrocycle_assessment
    closure_claims = (macrocycle_assessment.projections(evidence_query, job_ids=sci_receipts)
                      if explicit_observations is None else [])
    # Current admissions freeze the requirement before outputs exist. For old workers,
    # the same scoped evaluation receipt used by the Lead also proves the legacy contract.
    def measured_requirement(row):
        return dict(metric_id=row["metric_id"], operator=row["operator"], threshold=row["threshold"],
                    unit=row.get("threshold_unit", row["unit"]))

    bound_closures = {(s["cohort_ref"], s["cohort_pointer"])
                      for r in closure_claims for s in r.get("bound_evaluations", ())}
    historic_closures = {(r["job_id"], r["criteria_sha256"], r["target_spec_sha256"]): measured_requirement(r)
                         for r in closure_claims if "bound_evaluations" not in r}
    target_struct_cache: dict[str, Any] = {}
    job_conditions_cache: dict[str, dict[str, Any]] = {}

    job_rules = {}
    rows: list[dict[str, Any]] = []
    structure_inventory = []
    parent_bindings = {}
    evaluation_records: list[dict[str, Any]] = []
    role_sources = evaluation_roles.Publications(conn, run_id, through_event,
        lambda ref, sha: _load_published_json(conn, assets, run_id, ref, sha), EVAL_ROLES)
    selected_criteria_shas = set()
    ec3_observations = []
    ec4_executed = False
    ec4_artifact_refs: list[str] = []
    candidate_ids: set[str] = set()
    pose_unmet_candidates: set[str] = set()
    contradicted_candidates: set[str] = set()
    pose_met_by_model: dict[str, set[str]] = {}
    pose_models_seen: dict[str, set[str]] = {}

    def _unresolved_criteria_stub(cited_sha: str | None) -> dict[str, Any]:
        return {
            "source_ref": None,
            "criteria_sha256": cited_sha,
            "target_spec_sha256": None,
            "pose_rmsd_max_angstrom": None,
            "min_hotspot_hits": None,
            "min_hotspot_contacts": None,
            "contact_cutoff_angstrom": 4.0,
            "bond_range_angstrom": None,
            "min_clash_angstrom": 2.0,
            "max_inter_model_rmsd_angstrom": None,
            "min_independent_architectures": None,
            "task_mode": None,
            "criteria_unresolved": True,
            "confidence_gates": [],
            "raw_dimensions": {},
        }

    def _resolve_eval_criteria(
        job_id: str | None,
        lineage: Mapping[str, Any],
        *,
        explicit_criteria_sha: str | None = None,
    ) -> dict[str, Any]:
        # Each evaluation strictly reads its OWN bound criteria_sha (never silently falls back to newer looser criteria!)
        inputs = _read_admission_inputs(conn, job_id)
        crit_inp = inputs.get("evaluation_criteria")
        cited_sha: str | None = None
        if isinstance(crit_inp, dict):
            c_sha = crit_inp.get("sha256")
            c_ref = crit_inp.get("artifact_ref")
            if isinstance(c_sha, str) and c_sha.strip():
                cited_sha = c_sha.strip()
                if cited_sha in criteria_by_sha:
                    return criteria_by_sha[cited_sha]
            if isinstance(c_ref, str) and c_ref.strip():
                if c_ref in criteria_by_ref:
                    found = criteria_by_ref[c_ref]
                    if not cited_sha or found.get("criteria_sha256") == cited_sha:
                        return found
                # Respect through_event strictly before loading from disk
                visible = True
                if through_event is not None:
                    ev = conn.execute(
                        "SELECT 1 FROM events WHERE run_id=? AND kind='artifact.published' "
                        "AND subject_id=? AND event_id<=? LIMIT 1",
                        (run_id, c_ref, int(through_event)),
                    ).fetchone()
                    visible = ev is not None
                if visible:
                    cdoc = _load_published_json(conn, assets, run_id, c_ref, cited_sha)
                    if cdoc:
                        parsed_c = _parse_criteria_doc(cdoc, ref=c_ref, sha=cited_sha)
                        if cited_sha:
                            criteria_by_sha[cited_sha] = parsed_c
                        criteria_by_ref[c_ref] = parsed_c
                        return parsed_c
        lin_sha = (
            explicit_criteria_sha
            or lineage.get("evaluation_criteria_sha256")
            or lineage.get("criteria_sha256")
        )
        if isinstance(lin_sha, str) and lin_sha.strip():
            lin_sha = lin_sha.strip()
            if lin_sha in criteria_by_sha:
                return criteria_by_sha[lin_sha]
            cited_sha = cited_sha or lin_sha
        if cited_sha:
            # Allow explicit frozen_criteria_override only if it explicitly matches cited_sha
            if (
                isinstance(frozen_criteria_override, Mapping)
                and frozen_criteria_override.get("criteria_sha256") == cited_sha
            ):
                return frozen
            # Historical criteria lock: NEVER fall back to a newer/different frozen criteria in the run!
            return _unresolved_criteria_stub(cited_sha)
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

        published_evaluations = {}
        measured_rows = {}
        transform_parents = {}
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_derived_transforms'").fetchone():
            # Only Lead-owned or officially released transforms may contribute their cohort declarations.
            from . import v62_reports
            shared = set(v62_reports.released_evidence_refs(conn, run_id, through_cursor=through_event))
            role_sources.granted.update(shared)
            for r in conn.execute("""SELECT t.artifact_ref,t.artifact_sha256,t.parent_sha256s_json,t.scope
                    FROM p0_derived_transforms t JOIN artifacts a ON a.artifact_ref=t.artifact_ref AND a.run_id=t.run_id
                    JOIN events e ON e.run_id=t.run_id AND e.subject_id=t.artifact_ref AND e.kind='artifact.published'
                    WHERE t.run_id=? AND a.published=1 AND a.sha256=t.artifact_sha256
                    AND t.media_type='application/json' AND (? IS NULL OR e.event_id<=?) ORDER BY e.event_id""",
                    (run_id, through_event, through_event)):
                if r[3] == "run" or r[0] in shared:
                    pins = json.loads(r[2])
                    transform_parents[r[0]] = pins if r[3] == "run" else {p:h for p,h in pins.items() if p in role_sources.granted}
                    role_sources.granted.add(r[0])
                    art_rows.append((r[0],r[1],"derived_transform",None,None,None))
        for aref, sha, kind, cap_id, cap_ver, job_id in art_rows:
            if through_event is not None and job_id and not _job_settled_through_event(conn, run_id, job_id, through_event):
                continue
            cap = f"{cap_id}@{cap_ver}" if cap_id and cap_ver else (cap_id or kind)
            if cap_id == "eval-macrocycle-interface-developability":
                ec4_executed = True
                ec4_artifact_refs.append(aref)
            doc = _load_published_json(conn, assets, run_id, aref, sha)
            if not doc:
                continue
            # Ingest EC3@2 and EC3@3 consensus reports into BOTH rows AND atomic evaluation_records!
            if doc.get("schema") in ("gx.eval_card_consensus/2", "gx.eval_card_consensus/3"):
                for mol_index, mol in enumerate(doc.get("molecules") or ()):
                    if not isinstance(mol, dict):
                        continue
                    key = str(mol.get("canonical_entity_key") or "").strip()
                    if not key:
                        continue
                    cand_label = str(mol.get("sequence") or mol.get("candidate") or key).strip()
                    rmsd_val = mol.get("direct_inter_model_ligand_rmsd_angstrom")

                    p_eng = mol.get("primary_engine") if isinstance(mol.get("primary_engine"), dict) else {}
                    s_eng = mol.get("secondary_engine") if isinstance(mol.get("secondary_engine"), dict) else {}

                    p_structures = _declared_shas(p_eng.get("structure_sha256"), mol.get("primary_structure_sha256"), doc.get("primary_structure_sha256"))
                    s_structures = _declared_shas(s_eng.get("structure_sha256"), mol.get("secondary_structure_sha256"), doc.get("secondary_structure_sha256"))
                    p_struct_sha = next(iter(p_structures), None)
                    s_struct_sha = next(iter(s_structures), None)
                    p_decl_shas = _declared_shas(p_eng.get("all_declared_structure_shas"), p_eng.get("declared_structure_sha256"))
                    s_decl_shas = _declared_shas(s_eng.get("all_declared_structure_shas"), s_eng.get("declared_structure_sha256"))
                    p_crit_list = _declared_shas(p_eng.get("all_criteria_shas"), p_eng.get("evaluation_criteria_sha256"), mol.get("primary_criteria_sha256"))
                    s_crit_list = _declared_shas(s_eng.get("all_criteria_shas"), s_eng.get("evaluation_criteria_sha256"), mol.get("secondary_criteria_sha256"))
                    molecule_criteria = _declared_shas(mol.get("criteria_sha256"), mol.get("evaluation_criteria_sha256"))
                    report_criteria = _declared_shas(doc.get("evaluation_criteria_sha256"))
                    criteria_declarations = list(dict.fromkeys(molecule_criteria + report_criteria))
                    mol_crit_sha = next(iter(criteria_declarations), None)
                    if not mol_crit_sha and len(p_crit_list) == 1 and p_crit_list == s_crit_list:
                        mol_crit_sha = p_crit_list[0]

                    if mol_crit_sha:
                        selected_criteria_shas.add(mol_crit_sha)
                    ec3_criteria = _resolve_eval_criteria(
                        job_id,
                        {"evaluation_criteria_sha256": mol_crit_sha},
                        explicit_criteria_sha=mol_crit_sha,
                    )
                    crit_unresolved = bool(ec3_criteria.get("criteria_unresolved"))
                    thr_val = None if crit_unresolved else mol.get("inter_model_rmsd_threshold_angstrom")
                    direct_required = ec3_criteria.get("direct_rmsd_required") is True
                    if not crit_unresolved and (thr_val is None or direct_required):
                        thr_val = ec3_criteria.get("max_inter_model_rmsd_angstrom")
                    disp = str(mol.get("consensus_disposition") or "").upper()
                    raw_stat = str(mol.get("inter_model_rmsd_status") or "").upper()

                    # Strict proof completeness & conformer-SHA binding checks on BOTH sides
                    ec3_proof_gaps: list[str] = []
                    if crit_unresolved:
                        ec3_proof_gaps.append(f"unresolved_frozen_criteria({ec3_criteria.get('criteria_sha256')})")
                    if not mol_crit_sha:
                        ec3_proof_gaps.append("missing_criteria_sha256")
                    elif not crit_unresolved:
                        bound_criteria = ec3_criteria.get("criteria_sha256")
                        for sha in criteria_declarations or [mol_crit_sha]:
                            if sha != bound_criteria:
                                ec3_proof_gaps.append(f"report_criteria_differs_from_bound_criteria({sha} != {bound_criteria})")
                    if len(criteria_declarations) > 1:
                        ec3_proof_gaps.append(f"conflicting_report_criteria_sha256({', '.join(criteria_declarations)})")
                    for side, shas in (("primary", p_structures), ("secondary", s_structures)):
                        if len(shas) > 1:
                            ec3_proof_gaps.append(f"conflicting_{side}_structure_sha256({', '.join(shas)})")
                    if p_eng or ("primary_criteria_sha256" in mol):
                        if not p_crit_list:
                            ec3_proof_gaps.append("missing_primary_criteria_sha256")
                        elif len(set(p_crit_list)) > 1:
                            ec3_proof_gaps.append("conflicting_primary_criteria_sha256")
                    if s_eng or ("secondary_criteria_sha256" in mol):
                        if not s_crit_list:
                            ec3_proof_gaps.append("missing_secondary_criteria_sha256")
                        elif len(set(s_crit_list)) > 1:
                            ec3_proof_gaps.append("conflicting_secondary_criteria_sha256")
                    if p_crit_list and s_crit_list and p_crit_list[0] != s_crit_list[0]:
                        ec3_proof_gaps.append("side_criteria_sha256_mismatch")
                    if mol_crit_sha and p_crit_list and p_crit_list[0] != mol_crit_sha:
                        ec3_proof_gaps.append("primary_criteria_sha256_mismatch")
                    if mol_crit_sha and s_crit_list and s_crit_list[0] != mol_crit_sha:
                        ec3_proof_gaps.append("secondary_criteria_sha256_mismatch")
                    if not p_struct_sha:
                        ec3_proof_gaps.append("missing_primary_structure_sha256")
                    if not s_struct_sha:
                        ec3_proof_gaps.append("missing_secondary_structure_sha256")
                    if p_struct_sha and p_decl_shas and (len(set(p_decl_shas)) > 1 or p_struct_sha not in p_decl_shas):
                        ec3_proof_gaps.append("primary_conformer_structure_sha_mismatch")
                    if s_struct_sha and s_decl_shas and (len(set(s_decl_shas)) > 1 or s_struct_sha not in s_decl_shas):
                        ec3_proof_gaps.append("secondary_conformer_structure_sha_mismatch")

                    target_declarations = _declared_shas(mol.get("target_spec_sha256"), doc.get("target_spec_sha256"))
                    if len(target_declarations) > 1:
                        ec3_proof_gaps.append(f"conflicting_target_spec_sha256({', '.join(target_declarations)})")
                    declared_target = next(iter(target_declarations), mol.get("target_spec_sha256") or doc.get("target_spec_sha256"))
                    bound_target = ec3_criteria.get("target_spec_sha256")
                    if _is_hex64(bound_target):
                        bound_target = bound_target.strip().lower()
                    mol_ts_sha = declared_target or bound_target
                    if direct_required and declared_target and bound_target and declared_target != bound_target:
                        ec3_proof_gaps.append(f"report_target_differs_from_frozen_target({declared_target} != {bound_target})")

                    status_override = None
                    note_txt = None
                    valid_rmsd = (isinstance(rmsd_val, (int, float)) and math.isfinite(float(rmsd_val))
                                  and (not direct_required or not isinstance(rmsd_val, bool) and rmsd_val >= 0))
                    measured_unmet = bool(
                        valid_rmsd
                        and thr_val is not None
                        and not crit_unresolved
                        and not _compare(float(rmsd_val), "<=", float(thr_val))
                    )
                    if disp == "CONTRADICTED" or raw_stat == "CONTRADICTED":
                        ec3_status = "CONTRADICTED"
                        status_override = "CONTRADICTED"
                    elif measured_unmet or disp == "CONSENSUS_REJECTED" or raw_stat == "UNMET":
                        # Measured refutation is monotonically preserved (never weakened to UNASSESSED)
                        ec3_status = "UNMET"
                        status_override = "UNMET"
                    elif crit_unresolved:
                        ec3_status = "UNASSESSED"
                        status_override = "UNASSESSED"
                        note_txt = f"CRITERIA_UNRESOLVED: criteria_sha256={mol_crit_sha}"
                    elif direct_required and (raw_stat == "UNASSESSED" or disp in ("UNASSESSED", "INSUFFICIENT_EVIDENCE")):
                        ec3_status = "UNASSESSED"
                        status_override = "UNASSESSED"
                    elif valid_rmsd:
                        if thr_val is not None:
                            ec3_status = "MET" if _compare(float(rmsd_val), "<=", float(thr_val)) else "UNMET"
                        elif disp in ("UNASSESSED", "INSUFFICIENT_EVIDENCE"):
                            ec3_status = "UNASSESSED"
                            status_override = "UNASSESSED"
                        else:
                            ec3_status = "OBSERVED_NO_THRESHOLD"
                    else:
                        ec3_status = "UNASSESSED"
                        status_override = "UNASSESSED"

                    ec3_eval_id = str(mol.get("evaluation_id") or f"{job_id or aref}:ec3:{key}")
                    obs_entry: dict[str, Any] = {
                        "evaluation_id": ec3_eval_id,
                        "candidate": cand_label,
                        "canonical_entity_key": key,
                        "chemistry": handoff_adapters.extract_chemistry_kind(mol.get("chemistry")) or "unknown",
                        "dimension": "inter_model_consensus",
                        "capability": cap,
                        "job_id": job_id,
                        "metric_id": "direct_inter_model_ligand_rmsd_angstrom",
                        "value": float(rmsd_val) if valid_rmsd else None,
                        "unit": "angstrom",
                        "operator": "<=" if thr_val is not None and not crit_unresolved and not ec3_proof_gaps else None,
                        "threshold": float(thr_val) if thr_val is not None and not crit_unresolved and not ec3_proof_gaps else None,
                        "reference_pose_ref": s_struct_sha,
                        "source_artifact_ref": aref,
                        "source_pointer": f"/molecules/{mol_index}",
                        "reported_metric_status": mol.get("inter_model_rmsd_status"),
                        "criteria_sha256": ec3_criteria.get("criteria_sha256") or mol_crit_sha,
                        "target_spec_sha256": mol_ts_sha,
                        "origin_kind": "de_novo",
                        "eval_role": "candidate_eval",
                        "reported_verdict": mol.get("consensus_disposition"),
                    }
                    reference_only = ec3_criteria.get("consensus_required") is False and ec3_status != "CONTRADICTED"
                    if "consensus_required" in ec3_criteria and not direct_required and ec3_status == "UNASSESSED":
                        reference_only = True
                    if reference_only:
                        obs_entry["affects_promotion"] = False
                    if status_override is not None:
                        obs_entry["status_override"] = status_override
                    if note_txt:
                        obs_entry["note"] = note_txt
                    obs_list.append(obs_entry)
                    evaluation_records.append({
                        "evaluation_id": ec3_eval_id,
                        "job_id": job_id,
                        "source_artifact_ref": aref,
                        "source_pointer": f"/molecules/{mol_index}",
                        "reported_metric_status": mol.get("inter_model_rmsd_status"),
                        "capability": cap,
                        "architecture_family": "gx_consensus",
                        **({"affects_promotion": False} if reference_only else {}),
                        "lineage_chain": _trace_lineage_chain(conn, job_id, cap),
                        "canonical_entity_key": key,
                        "candidate": cand_label,
                        "chemistry": handoff_adapters.extract_chemistry_kind(mol.get("chemistry")) or "unknown",
                        "conformer_structure_sha256": p_struct_sha,
                        "secondary_structure_sha256": s_struct_sha,
                        "ec3_side_provenance": {
                            "primary_capability": p_eng.get("capability"),
                            "primary_family": p_eng.get("architecture_family"),
                            "primary_structure_sha256": p_struct_sha,
                            "primary_criteria_sha256": p_crit_list[0] if p_crit_list else None,
                            "secondary_capability": s_eng.get("capability"),
                            "secondary_family": s_eng.get("architecture_family"),
                            "secondary_structure_sha256": s_struct_sha,
                            "secondary_criteria_sha256": s_crit_list[0] if s_crit_list else None,
                            "report_criteria_sha256": next(iter(report_criteria), None),
                            **({"molecule_criteria_sha256": molecule_criteria[0]} if molecule_criteria else {}),
                            "proof_gaps": ec3_proof_gaps,
                        },
                        "target_spec_sha256": mol_ts_sha,
                        "criteria_sha256": ec3_criteria.get("criteria_sha256") or mol_crit_sha,
                        "criteria_unresolved": crit_unresolved,
                        "origin_kind": "de_novo",
                        "eval_role": "candidate_eval",
                        "dual_window": _model_diagnostic_window(cap, ec3_criteria.get("bond_range_angstrom")),
                        "hotspot_audit": None,
                        "scientific_receipt": sci_receipts.get(str(job_id)) if job_id else None,
                        "reported_verdict": mol.get("consensus_disposition"),
                        "metrics": [{
                            "metric_id": "direct_inter_model_ligand_rmsd_angstrom",
                            "value": float(rmsd_val) if valid_rmsd else None,
                            "threshold": float(thr_val) if thr_val is not None and not crit_unresolved and not ec3_proof_gaps else None,
                            "status": ec3_status,
                            "consensus_disposition": mol.get("consensus_disposition"),
                            **({"note": note_txt} if note_txt else {}),
                        }],
                    })
                    comparison = evaluation_records[-1]
                    evaluation_roles.identify_readings(comparison, [obs_entry], activity=job_id or aref,
                        binding=[key, ec3_eval_id, mol_ts_sha, comparison["criteria_sha256"], p_struct_sha, s_struct_sha])
                    obs_entry["source_sha256"] = sha
                    ec3_observations.append((comparison, obs_entry, raw_stat))
                continue

            if kind == "derived_transform" and doc.get("schema") != "gx.candidate_cohort/4":
                continue
            if not isinstance(doc.get("candidates"), list):
                continue
            for cand in doc["candidates"]:
                if not isinstance(cand, dict) or not isinstance(cand.get("structure"), dict):
                    continue
                structure = cand["structure"]
                path = structure.get("path") or structure.get("rel_path") or structure.get("filename")
                if isinstance(path, str) and (path.lower().endswith((".cif", ".mmcif", ".pdb", ".sdf", ".mol2"))
                                              or structure.get("format") in ("mmcif", "cif", "pdb", "sdf", "mol2")):
                    structure_inventory.append({"candidate": cand.get("candidate_id") or cand.get("sequence"),
                                                "path": path, "source_artifact_ref": aref})
            if not _is_molecular_cohort_artifact(kind, cap_id, doc):
                continue

            job_receipt = sci_receipts.get(str(job_id)) if job_id else None
            cond_key = f"{job_id or ''}|{cap}|{aref}"
            if cond_key not in job_conditions_cache:
                job_conditions_cache[cond_key] = _extract_job_execution_conditions(conn, run_id, job_id, cap, doc=doc)
            exec_conds = job_conditions_cache[cond_key]
            target_id = doc.get("target_id")
            doc_chain = doc.get("lineage_chain") if isinstance(doc.get("lineage_chain"), list) else None

            admission = _read_admission(conn, job_id)
            score_units = {}
            if any(port.get("metric_specs") for port in admission.get("output_declarations", ())):
                sealed = manifest.read_manifest(conn, job_id)
                ports = {port["name"]: port for port in admission["output_declarations"]}
                output = next((o for o in (sealed["completion"] or {}).get("outputs", ())
                               if o["artifact_ref"] == aref and o["sha256"] == sha), {})
                specs = ports.get(output.get("declaration_name"), {}).get("metric_specs", {})
                score_units = {(metric, spec["pointer"]): spec.get("source_unit", spec["unit"])
                               for metric, spec in specs.items() if "pointer" in spec}
            admission_pins = {p["role"]: p for p in admission.get("inputs", ()) if p.get("role")}
            job_rule = admission_pins.get("evaluation_criteria") or {}
            job_target = admission_pins.get("target_spec") or {}
            contract = admission.get("science_contract") or {}
            legacy_requirement = None
            if "claim_bindings" not in contract:
                legacy_requirement = (contract.get("required_claims", {}).get("frozen_closure_geometry")
                                      or historic_closures.get((job_id, job_rule.get("sha256"), job_target.get("sha256"))))
            for row_index, cand in enumerate(doc["candidates"]):
                if not isinstance(cand, dict):
                    continue
                seq = str(cand.get("sequence") or cand.get("candidate_id") or "").strip()
                if not seq:
                    continue
                declared_role, role_group, same_record = role_sources.collect(
                    cand, doc, aref, row_index, job_id, transform_parents.get(aref, {}))
                if same_record in measured_rows:
                    original_index, original, readings = measured_rows[same_record]
                    rec, *observations = [evaluation_roles.republished_reading(r, original_index, aref, sha, row_index)
                                          for r in (original, *readings)]
                    if (aref, row_index) in role_sources.changed_bindings:
                        reason = "republished_binding_differs_from_original_evaluation"
                        _exclude_unattributed([reason], [rec, *observations])
                        for obs in observations:
                            obs.update(status_override="UNASSESSED", value=None, note=reason)
                    measured_rows[(aref, row_index)] = (row_index, rec, observations)
                    role_group["records"].append((rec, observations))
                    evaluation_records.append(rec)
                    parent_bindings[id(rec)] = parent_bindings[id(original)]
                    obs_list.extend(observations)
                    continue
                chem = handoff_adapters.extract_chemistry_kind(cand.get("chemistry")) or "unknown"
                raw_m = cand.get("raw_measurements") if isinstance(cand.get("raw_measurements"), dict) else {}
                verdicts = cand.get("verdicts") if isinstance(cand.get("verdicts"), dict) else {}
                lineage = cand.get("evaluation_lineage") if isinstance(cand.get("evaluation_lineage"), dict) else {}
                declared_key = cand.get("canonical_entity_key") or lineage.get("canonical_entity_key")
                explicit_crit_sha = cand.get("criteria_sha256") or doc.get("evaluation_criteria_sha256")
                eval_criteria = _resolve_eval_criteria(job_id, lineage, explicit_criteria_sha=explicit_crit_sha)
                legacy_ring = (legacy_requirement if job_rule.get("sha256") == eval_criteria.get("criteria_sha256")
                               and job_target.get("sha256") else None)
                canon_key = declared_key or seq
                if (aref, f"/candidates/{row_index}") in bound_closures or legacy_ring:
                    canon_key = entity_key(cand, "head_to_tail_amide", seq, declared_key) or f"unresolved:{aref}:{row_index}"
                canon_key = str(canon_key)
                crit_unresolved = bool(eval_criteria.get("criteria_unresolved"))
                crit_sha = eval_criteria.get("criteria_sha256") or lineage.get("evaluation_criteria_sha256") or explicit_crit_sha
                if (job_id, crit_sha) not in job_rules:
                    gates = contract.get("confidence_gates") if contract.get("criteria_sha256") == crit_sha else None
                    if gates is None:
                        gates = frozen_confidence_gates(eval_criteria)
                    job_rules[job_id, crit_sha] = _required_readings(eval_criteria, gates)
                required_metrics = job_rules[job_id, crit_sha]
                ts_sha = lineage.get("target_spec_sha256") or eval_criteria.get("target_spec_sha256") or doc.get("target_spec_sha256")
                struct_info = cand.get("structure") if isinstance(cand.get("structure"), dict) else {}
                pred_struct_sha = (
                    struct_info.get("sha256")
                    or lineage.get("annotated_structure_sha256")
                    or lineage.get("raw_structure_sha256")
                )
                conf_sha = (
                    pred_struct_sha
                    or lineage.get("conformer_structure_sha256")
                )
                conf_path = (
                    struct_info.get("artifact_ref")
                    or struct_info.get("path")
                    or struct_info.get("rel_path")
                    or cand.get("structure_path")
                )
                cand_chain = cand.get("lineage_chain") if isinstance(cand.get("lineage_chain"), list) else doc_chain
                full_chain = _trace_lineage_chain(conn, job_id, cap, explicit_chain=cand_chain)
                producer = doc.get("produced_by") or {}
                model = {**(doc.get("model_identity") or {}), **(producer.get("model_identity") or {}),
                         **(cand.get("model_identity") or {})}
                # A current producer's own lineage step can also carry its architecture and weights.
                current = next((step for step in reversed(cand_chain or ())
                                if (job_id and step.get("job_id") == job_id)
                                or (not step.get("job_id") and step.get("capability") == cap)), {})
                model_identity = {**current, **model}
                if lineage.get("stage"):
                    model_identity.setdefault("stage", lineage["stage"])
                arch_fam, eval_stage = (_sm.infer_architecture_family(cap, model_identity) if _sm is not None
                                        else ("unknown", "unknown"))
                origin_kind, eval_role = _classify_origin_and_eval_role(
                    conn,
                    job_id=job_id,
                    capability=cap,
                    lineage=lineage,
                    lineage_chain=full_chain,
                    admission_inputs=admission_pins,
                    science_contract=contract,
                    explicit_origin_kind=cand.get("origin_kind") or doc.get("origin_kind"),
                    explicit_eval_role=declared_role,
                    target_id=target_id,
                    candidate=cand,
                    cohort_doc=doc,
                )
                if eval_role == "candidate_eval" and (explicit_crit_sha or lineage.get("evaluation_criteria_sha256")
                                                      or lineage.get("criteria_sha256")):
                    selected_criteria_shas.add(crit_sha)
                # Two output names can carry the very same evaluation from a settled job.
                # Rows with different conformers, seeds, values, criteria or roles remain distinct.
                explicit_id = cand.get("evaluation_id") or lineage.get("evaluation_id")
                identity = ids.sha256_of_obj([job_id, explicit_id or [sha, row_index], cand, target_id,
                                              ts_sha, crit_sha, origin_kind, eval_role, doc_chain,
                                              doc.get("produced_by"), doc.get("model_identity"), doc.get("seed")])
                if job_id and identity in published_evaluations:
                    aliases, location = published_evaluations[identity]
                    measured_rows[(aref, row_index)] = measured_rows[location]
                    if aref not in aliases:
                        aliases.append(aref)
                    continue
                first_observation = len(obs_list)
                dual_win = _model_diagnostic_window(cap, eval_criteria.get("bond_range_angstrom"))
                ref_pose = (
                    lineage.get("reference_structure_sha256")
                    or lineage.get("input_structure_sha256")
                    or lineage.get("parent_cohort_artifact_ref")
                    or (cand.get("pose_alignment") or {}).get("reference_ref")
                )

                # Clash-filtered hotspot verification strictly on THIS candidate's bound structure file
                min_hs_for_audit = None if crit_unresolved else eval_criteria.get("min_hotspot_hits")
                hs_audit = _audit_job_structure_hotspots(
                    conn,
                    assets,
                    run_id,
                    job_id,
                    candidate_struct_sha=conf_sha,
                    candidate_struct_path=conf_path,
                    read_job_receipt=read_job_receipt,
                    contact_cutoff=float(eval_criteria.get("contact_cutoff_angstrom") or 4.0),
                    clash_cutoff=float(eval_criteria.get("min_clash_angstrom") or 2.0),
                    min_hotspot_hits=int(min_hs_for_audit) if min_hs_for_audit is not None else None,
                    through_event=through_event,
                    target_struct_cache=target_struct_cache,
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

                pose_rmsd = raw_m.get(_POSE_METRIC)
                pose_unit = "angstrom"  # The raw measurement field has a schema-defined unit.
                pose_pointer = f"/candidates/{row_index}/raw_measurements/{_POSE_METRIC}"
                if pose_rmsd is None:
                    for i, score in enumerate(cand.get("scores") or ()):
                        if isinstance(score, dict) and score.get("metric") == _POSE_METRIC:
                            pose_rmsd = score.get("value")
                            pose_pointer = f"/candidates/{row_index}/scores/{i}/value"
                            pose_unit = score.get("unit") or score_units.get((_POSE_METRIC, pose_pointer), "angstrom")
                            break
                pose_value = (pose_rmsd if type(pose_rmsd) in (int, float)
                              and math.isfinite(float(pose_rmsd)) else None)
                # Only a candidate evaluation on an applied pose comparison can lack that measurement.
                # A generator or a structure inventory need not have measured a pose at all.
                missing_pose = (pose_value is None and eval_criteria.get("pose_required") is False
                                and eval_role == "candidate_eval" and eval_stage == "stage2")
                if pose_value is not None or missing_pose:
                    thr_pose = None if crit_unresolved or eval_role in ("reference_creation", "UNKNOWN") else eval_criteria.get("pose_rmsd_max_angstrom")
                    metric = _assess_score(_POSE_METRIC, pose_value, pose_unit,
                                           dict(threshold=thr_pose, unit="angstrom", operator="<=" if thr_pose is not None else None))
                    if crit_unresolved:
                        metric.update(status="UNASSESSED", note=f"CRITERIA_UNRESOLVED: criteria_sha256={crit_sha}")
                    if eval_criteria.get("pose_required") is False:
                        metric["affects_promotion"] = False
                    obs_list.append({
                        **metric,
                        "candidate": seq, "canonical_entity_key": canon_key, "chemistry": chem,
                        "dimension": "cross_model_pose_rmsd", "capability": cap, "job_id": job_id,
                        "status_override": metric["status"], "criteria_source_ref": eval_criteria.get("source_ref"),
                        "source_pointer": pose_pointer,
                        "reference_pose_ref": ref_pose,
                        "source_artifact_ref": aref, "criteria_sha256": crit_sha, "target_spec_sha256": ts_sha,
                        "origin_kind": origin_kind, "eval_role": eval_role,
                        "reported_verdict": verdicts.get("overall_verdict"),
                        **({"execution_conditions": exec_conds} if not crit_unresolved else {}),
                    })
                    eval_metrics.append(metric)

                # Effective clash-filtered hotspot hits vs `min_hotspot_hits`
                min_hs_thr = None if crit_unresolved else eval_criteria.get("min_hotspot_hits")
                if hs_audit is not None:
                    eff_hits = int(hs_audit["effective_hotspot_hits"])
                    raw_hits = int(hs_audit["raw_hotspot_hits"])
                    severe_clashes = int(hs_audit["cross_interface_severe_clash_count"])
                    unresolved_hs = int(hs_audit.get("unresolved_hotspot_count") or 0)
                    audit_verdict = str(hs_audit.get("hotspot_verdict") or "")
                    res_strategy = str(hs_audit.get("hotspot_resolution_strategy") or "")
                    excl_by_clash = max(0, raw_hits - eff_hits)
                    hs_unresolved_affects_gate = (not crit_unresolved) and (audit_verdict == "UNASSESSED")
                    site_value = eff_hits
                    if ("site_contact" in required_metrics and
                            (unresolved_hs or audit_verdict == "UNASSESSED") and
                            not any(detail.get("resolved") for detail in hs_audit.get("hotspot_details") or ())):
                        site_value = None
                        hs_unresolved_affects_gate = True
                    hs_note = (
                        f"CRITERIA_UNRESOLVED: criteria_sha256={crit_sha}; "
                        if crit_unresolved else ""
                    ) + (
                        f"raw_hotspot_hits={raw_hits}, "
                        f"cross_interface_severe_clashes={severe_clashes}, "
                        f"excluded_by_clash={excl_by_clash}"
                    )
                    if unresolved_hs > 0:
                        hs_note += f", unresolved_hotspots={unresolved_hs}"
                    if res_strategy:
                        hs_note += f", resolution={res_strategy}"
                    obs_list.append({
                        "candidate": seq,
                        "canonical_entity_key": canon_key,
                        "chemistry": chem,
                        "dimension": "site_contact_clash_filtered",
                        "capability": cap,
                        "job_id": job_id,
                        "metric_id": "effective_hotspot_hits",
                        "value": float(site_value) if site_value is not None else None,
                        "unit": "1",
                        "operator": ">=" if min_hs_thr is not None else None,
                        "threshold": float(min_hs_thr) if min_hs_thr is not None else None,
                        **({"status_override": "UNASSESSED"} if (crit_unresolved or hs_unresolved_affects_gate) else {}),
                        "reference_pose_ref": hs_audit.get("structure_sha256"),
                        "source_artifact_ref": aref,
                        "criteria_sha256": crit_sha,
                        "target_spec_sha256": ts_sha,
                        "origin_kind": origin_kind,
                        "eval_role": eval_role,
                        "reported_verdict": verdicts.get("site_contact_verdict"),
                        "execution_conditions": exec_conds,
                        "note": hs_note,
                    })
                    hs_status = (
                        "UNASSESSED"
                        if (crit_unresolved or hs_unresolved_affects_gate)
                        else (
                            "OBSERVED_NO_THRESHOLD"
                            if min_hs_thr is None
                            else ("MET" if eff_hits >= int(min_hs_thr) else "UNMET")
                        )
                    )
                    eval_metrics.append({
                        "metric_id": "effective_hotspot_hits",
                        "value": site_value,
                        "raw_hotspot_hits": raw_hits,
                        "cross_interface_severe_clash_count": severe_clashes,
                        "unresolved_hotspot_count": unresolved_hs,
                        "hotspot_resolution_strategy": res_strategy or None,
                        "threshold": min_hs_thr,
                        "status": hs_status,
                    })

                # Record additional computed scores (without fabricating MET if threshold is absent)
                unassessed = ((job_receipt or {}).get("summary") or {}).get("unassessed_measurements", {}).get(sha, {})
                subject_pointer = f"/candidates/{row_index}/closure/measured"
                scores = [(score, f"/candidates/{row_index}/scores/{j}/value")
                          for j, score in enumerate(cand.get("scores") or ()) if isinstance(score, dict)]
                if subject_pointer in unassessed and not any(s.get("metric") == "closure_distance_angstrom" for s, _ in scores):
                    scores.append(({"metric": "closure_distance_angstrom", "unit": "angstrom"}, subject_pointer))
                # Read each frozen bound at the same candidate endpoint as its observation.
                # Some publishers expose a raw field, others project it into the scores table.
                score_rules = {k: v for k, v in required_metrics.items()
                               if k not in {"site_contact", "pose_preservation", "inter_model_consensus"}}
                if hs_audit is None and min_hs_thr is not None:
                    score_rules["site_contact"] = dict(metrics=_SITE_METRICS, operator=">=", threshold=min_hs_thr, unit="1")
                mode = cohort_score_mode(model_identity, verdicts.get("applicable_scope") or eval_criteria.get("applicable_scope"))
                score_ids = {(sc.get("metric"), cohort_score_mode(sc.get("scope"), mode)) for sc, _ in scores}
                raw_endpoints = {mid for rule in score_rules.values() for mid in rule["metrics"]}
                raw_endpoints.update(g["metric"] for g in eval_criteria.get("confidence_gates", ())
                                     if isinstance(g, Mapping) and isinstance(g.get("metric"), str))
                for mid in sorted(raw_endpoints.intersection(raw_m)):
                    if (mid, mode) not in score_ids:
                        scores.append(({"metric": mid, "value": raw_m[mid]}, f"/candidates/{row_index}/raw_measurements/{mid}"))
                for sc, pointer in scores:
                    mid = str(sc.get("metric") or "").strip()
                    score_mode = cohort_score_mode(sc.get("scope"), mode)
                    val = sc.get("value")
                    if not mid or mid == "complex_binder_pose_rmsd_angstrom":
                        continue
                    gap = unassessed.get(pointer)
                    if not gap and (type(val) not in (int, float) or not math.isfinite(float(val))):
                        continue
                    dim = "interface_developability_ec4" if cap_id == "eval-macrocycle-interface-developability" else "auxiliary_score"
                    observation = {
                        "candidate": seq,
                        "canonical_entity_key": canon_key,
                        "chemistry": chem,
                        "dimension": dim,
                        "capability": cap,
                        "job_id": job_id,
                        "metric_id": mid,
                        "value": None if gap else val,
                        "source_pointer": pointer, "score_scope": score_mode,
                        **({"status_override": "UNASSESSED", "note": gap} if gap else {}),
                        "unit": (sc.get("unit") or score_units.get((mid, pointer))
                                 or scientific_units.confidence_unit(doc.get("schema"), mid)),
                        "operator": None,
                        "threshold": None,
                        "reference_pose_ref": ref_pose,
                        "source_artifact_ref": aref,
                        "criteria_sha256": crit_sha,
                        "target_spec_sha256": ts_sha,
                        "origin_kind": origin_kind,
                        "eval_role": eval_role,
                        "reported_verdict": verdicts.get("overall_verdict"),
                    }
                    bounds = {name: rule for name, rule in score_rules.items()
                              if mid in rule["metrics"] and rule.get("scope", "all") in ("all", score_mode)}
                    if not bounds:
                        obs_list.append(observation)
                    for name, rule in bounds.items():
                        unit = observation["unit"]
                        if unit is None and name in ("site_contact", "site_coverage"):
                            unit = "1"  # These site endpoints report counts and fractions.
                        measurement = _assess_score(mid, observation["value"], unit, rule, quantity_kind=sc.get("quantity_kind"))
                        measurement.update(score_scope=score_mode, frozen_clause=name,
                                           affects_promotion=eval_role == "candidate_eval" and name in required_metrics)
                        dimension = "site_contact_clash_filtered" if name in ("site_contact", "site_coverage") else "confidence_gate"
                        obs_list.append({**observation, **measurement, "dimension": dimension,
                                         "status_override": measurement["status"], "criteria_source_ref": eval_criteria.get("source_ref")})
                        eval_metrics.append(measurement)

                # An explicit missing-pose row is not evidence that a folding family ran.
                # Independent numerical output still identifies an assessed model when no pose was available.
                structure_evidence = None
                if missing_pose:
                    other_observed = any(isinstance(v, (int, float)) and math.isfinite(v) for v in raw_m.values())
                    other_observed = other_observed or any(
                        obs["metric_id"] != "complex_binder_pose_rmsd_angstrom" and obs.get("value") is not None
                        for obs in obs_list[first_observation:]
                    )
                    if not other_observed:
                        structure_evidence = _published_model_structure(
                            conn, assets, job_id, struct_info, conf_sha, through_event)
                        other_observed = structure_evidence is not None

                evaluation_records.append({
                    "evaluation_id": str(cand.get("evaluation_id") or lineage.get("evaluation_id") or f"{job_id or aref}:{seq}"),
                    "cohort_pointer": f"/candidates/{row_index}",
                    "job_id": job_id,
                    "source_artifact_ref": aref,
                    "capability": cap,
                    "architecture_family": arch_fam, "stage_role": eval_stage,
                    "model_identity": model_identity,
                    "lineage_chain": full_chain,
                    "canonical_entity_key": canon_key,
                    "candidate": seq,
                    "chemistry": chem,
                    **({"frozen_closure_window": legacy_ring.get("threshold"), "closure_rule": legacy_ring} if legacy_ring else {}),
                    "conformer_structure_sha256": conf_sha,
                    "target_spec_sha256": ts_sha,
                    "criteria_sha256": crit_sha,
                    "criteria_unresolved": crit_unresolved,
                    "origin_kind": origin_kind,
                    "eval_role": eval_role,
                    "dual_window": dual_win,
                    "execution_conditions": exec_conds,
                    "hotspot_audit": hs_audit,
                    "scientific_receipt": job_receipt,
                    "reported_verdict": verdicts.get("overall_verdict"),
                    "metrics": eval_metrics,
                    **({"observed_model_output": other_observed} if missing_pose else {}),
                    **({"observed_structure_ref": structure_evidence} if structure_evidence else {}),
                })
                rec = evaluation_records[-1]
                observations = obs_list[first_observation:]
                evaluation_roles.identify_readings(rec, observations, activity=job_id or aref,
                    binding=[canon_key, explicit_id or row_index, ts_sha, crit_sha, conf_sha,
                             role_group.get("conditions")])
                rec["source_sha256"] = sha
                for observation in observations:
                    observation["source_sha256"] = sha
                if eval_role == "UNKNOWN":
                    for item in (rec, *observations):
                        item.update(role_assessment="EVALUATION_ROLE_UNPROVEN", affects_promotion=False)
                measured_rows[(aref, row_index)] = (row_index, rec, observations)
                role_group["records"].append((rec, observations))
                # A named rule on an evaluation must agree with the job that produced it.
                if (eval_role == "candidate_eval" and crit_sha and job_rule.get("sha256") == crit_sha
                        and required_metrics.keys() - {"inter_model_consensus"}):
                    declared = _declared_shas(lineage.get("evaluation_criteria_sha256"), lineage.get("criteria_sha256"),
                                              cand.get("criteria_sha256"), doc.get("evaluation_criteria_sha256"))
                    conflicts = [sha for sha in declared if sha != crit_sha.lower()]
                    if conflicts:
                        reasons = [f"report_criteria_differs_from_job_pin({sha} != {crit_sha})" for sha in conflicts]
                        rec["job_criteria_sha256"] = crit_sha
                        rec["source_pointer"] = f"/candidates/{row_index}"
                        rec["reported_verdicts"] = verdicts
                        for observation in observations:
                            observation["source_pointer"] = rec["source_pointer"]
                            metric_id = observation["metric_id"]
                            if metric_id == _POSE_METRIC:
                                observation["reported_metric_status"] = verdicts.get("pose_preservation_verdict")
                            elif metric_id in _SITE_METRICS:
                                observation["reported_metric_status"] = verdicts.get("site_contact_verdict")
                        _exclude_unattributed(reasons, [rec, *eval_metrics, *observations])
                parent_bindings[id(rec)] = (lineage, cand, (doc.get("produced_by") or {}).get("model_identity") or {})
                if job_id:
                    aliases = [aref]
                    published_evaluations[identity] = aliases, (aref, row_index)
                    evaluation_records[-1]["source_artifact_refs"] = aliases
                    for observation in obs_list[first_observation:]:
                        observation["source_artifact_refs"] = aliases


    if explicit_observations is None:
        eligibility_by_ref = {}
        for item in (*evaluation_records, *obs_list):
            ref = item.get("source_artifact_ref")
            if not ref:
                continue
            if ref not in eligibility_by_ref:
                eligibility_by_ref[ref] = evidence_query.assess(ref, "REPORT_FORMAL_METRIC")
            verdict = eligibility_by_ref[ref]
            if verdict.status != "ELIGIBLE":
                _exclude_unattributed([*item.get("adjudication_exclusion", []), verdict.reason_code], [item])

    role_conflicts, unknown_identity = role_sources.resolve()
    claim_scope_decisions = []
    if explicit_observations is None:
        macrocycle_assessment.apply_to_ledger(closure_claims, evaluation_records, rows)
        claim_scope_decisions = _apply_required_claims(evidence_query, evaluation_records, rows)

    # Also check if any EC4 job reached terminal SUCCEEDED by `through_event` (never match pre-settlement RUNNING!)
    try:
        if through_event is not None:
            ec4_job = conn.execute(
                """SELECT j.job_id FROM jobs j
                   WHERE j.run_id=? AND j.capability_id='eval-macrocycle-interface-developability'
                     AND j.status='SUCCEEDED'
                     AND (
                         EXISTS (
                             SELECT 1 FROM events e
                             WHERE e.run_id=j.run_id AND e.subject_id=j.job_id
                               AND e.kind='job.transition' AND e.new_state='SUCCEEDED'
                               AND e.event_id<=?
                         )
                         OR EXISTS (
                             SELECT 1 FROM events e
                             LEFT JOIN v6_nodes n ON n.run_id=e.run_id AND n.node_id=e.subject_id
                             WHERE e.run_id=j.run_id AND e.kind='v6.node.settled'
                               AND e.new_state IN ('SUCCEEDED', 'REUSED')
                               AND (e.subject_id=j.job_id OR n.job_id=j.job_id OR json_extract(e.payload_json, '$.job_id')=j.job_id)
                               AND e.event_id<=?
                         )
                     )
                   LIMIT 1""",
                (run_id, int(through_event), int(through_event)),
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
            arch_fam, eval_stage = (_sm.infer_architecture_family(cap, obs.get("model_identity") or obs) if _sm
                                    else ("unknown", "unknown"))
            lchain = obs.get("lineage_chain") if isinstance(obs.get("lineage_chain"), list) else (
                _sm.append_lineage_chain([], {"capability": cap}) if _sm is not None and cap else []
            )
            erole = str(obs.get("eval_role") or "candidate_eval")
            if _candidate_comparison(erole, obs.get("dimension")) and obs.get("criteria_sha256"):
                selected_criteria_shas.add(obs["criteria_sha256"])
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
                "architecture_family": arch_fam, "stage_role": eval_stage,
                "lineage_chain": lchain,
                "canonical_entity_key": str(obs.get("canonical_entity_key") or cand),
                "candidate": cand,
                "chemistry": str(obs.get("chemistry") or "unknown"),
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

    # Cross-check EC3 conformer structure SHAs against non-EC3 candidate evaluations for the
    # same canonical molecule: borrowing a different conformer's SHA -> UNASSESSED (never promote!).
    known_conformers = {}
    candidate_scopes = {}

    def conformer_scope(rec):
        return (rec.get("canonical_entity_key") or rec.get("candidate"),
                rec.get("target_spec_sha256"), rec.get("criteria_sha256"))

    for rec in evaluation_records:
        if (rec.get("role_assessment") or rec.get("adjudication_exclusion")
                or rec.get("architecture_family") == "gx_consensus" or rec.get("eval_role") != "candidate_eval"):
            continue
        mk = str(rec.get("canonical_entity_key") or rec.get("candidate") or "")
        if mk:
            candidate_scopes.setdefault(mk, set()).add(conformer_scope(rec))
        csha = str(rec.get("conformer_structure_sha256") or "").strip().lower()
        if not mk or not csha:
            continue
        for scope in ((mk,), conformer_scope(rec)):
            known_conformers.setdefault((scope, "all"), set()).add(csha)
            for field in ("capability", "architecture_family"):
                if rec.get(field):
                    known_conformers.setdefault((scope, field, rec[field]), set()).add(csha)

    for rec, obs, source_status in ec3_observations:
        sp = rec["ec3_side_provenance"]
        mk = str(rec.get("canonical_entity_key") or rec.get("candidate") or "")
        p_sha = str(sp.get("primary_structure_sha256") or "").strip().lower()
        s_sha = str(sp.get("secondary_structure_sha256") or "").strip().lower()
        p_cap = str(sp.get("primary_capability") or "").strip()
        s_cap = str(sp.get("secondary_capability") or "").strip()
        p_fam = str(sp.get("primary_family") or "").strip()
        s_fam = str(sp.get("secondary_family") or "").strip()

        borrow_reasons = list(sp["proof_gaps"])
        scope = conformer_scope(rec) if rec.get("criteria_sha256") and rec.get("target_spec_sha256") else (mk,)
        established = candidate_scopes.get(mk, ())
        if len(scope) == 3 and established and not any(
            (not target or scope[1] == target) and (not lock or scope[2] == lock) for _, target, lock in established
        ):
            borrow_reasons.append(f"no_matching_candidate_target_and_criteria({scope[1]}, {scope[2]})")
        p_expected = known_conformers.get((scope, "capability", p_cap)) or known_conformers.get((scope, "architecture_family", p_fam)) or set()
        s_expected = known_conformers.get((scope, "capability", s_cap)) or known_conformers.get((scope, "architecture_family", s_fam)) or set()
        all_known = known_conformers.get((scope, "all")) or set()

        if p_sha and p_expected and p_sha not in p_expected:
            borrow_reasons.append(f"primary_conformer_sha_borrowed({p_sha[:12]} not in {sorted(x[:12] for x in p_expected)})")
        if s_sha and s_expected and s_sha not in s_expected:
            borrow_reasons.append(f"secondary_conformer_sha_borrowed({s_sha[:12]} not in {sorted(x[:12] for x in s_expected)})")
        if p_sha and not p_expected and all_known and p_sha not in all_known:
            borrow_reasons.append(f"primary_conformer_sha_unknown_for_molecule({p_sha[:12]})")
        if s_sha and not s_expected and all_known and s_sha not in all_known:
            borrow_reasons.append(f"secondary_conformer_sha_unknown_for_molecule({s_sha[:12]})")
        if p_sha and s_sha and p_sha == s_sha and p_expected and s_expected and p_expected.isdisjoint(s_expected):
            borrow_reasons.append("cross_side_duplicate_borrowed_conformer_sha")

        if borrow_reasons:
            metric, = rec["metrics"]
            # Keep the source reading intact, including adverse or explicitly unassessed outcomes.
            if source_status in METRIC_STATES and rec.get("reported_verdict") != "CONTRADICTED":
                metric["status"] = source_status
            obs["status_override"] = metric["status"]
            _exclude_unattributed(borrow_reasons, (rec, metric, obs))

    # The evaluation job pins its object and rule even if the published readings cite a different rule.
    candidate_ids.update(r["candidate"] for r in evaluation_records
                         if r.get("job_criteria_sha256") and not r.get("role_assessment"))
    for obs in obs_list:
        cand = str(obs.get("candidate") or "").strip()
        if not cand:
            continue
        erole = str(obs.get("eval_role") or "candidate_eval")
        okind = str(obs.get("origin_kind") or "de_novo")
        if erole == "candidate_eval" and not obs.get("role_assessment") and not obs.get("adjudication_exclusion"):
            candidate_ids.add(cand)
        dim = str(obs.get("dimension") or "measurement")
        cap = str(obs.get("capability") or "")
        if dim == "interface_developability_ec4" or cap.startswith("eval-macrocycle-interface-developability"):
            ec4_executed = True
        val = obs.get("value")
        thr = obs.get("threshold")
        op = obs.get("operator")
        if obs.get("status_override") in METRIC_STATES:
            status = str(obs["status_override"])
            raw_display = f"{val:g} {obs.get('unit') or ''}".strip() if isinstance(val, (int, float)) else status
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
            "chemistry": str(obs.get("chemistry") or "unknown"),
            "dimension": dim,
            "capability": cap,
            "job_id": obs.get("job_id"),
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
        if obs.get("affects_promotion") is False:
            row["affects_promotion"] = False
        if obs.get("measurement_key"):
            row.update({k: obs[k] for k in ("measurement_key", "measurement_activity_id", "measurement_row_key", "object_binding")})
        if obs.get("source_sha256"):
            row["source_sha256"] = obs["source_sha256"]
        if obs.get("original_measurement_ref"):
            row["original_measurement_ref"] = obs["original_measurement_ref"]
        if obs.get("score_scope"):
            row["score_scope"] = obs["score_scope"]
        if "threshold_unit" in obs:
            row.update(threshold_unit=obs["threshold_unit"], criteria_source_ref=obs.get("criteria_source_ref"))
        if obs.get("frozen_clause"):
            row.update(frozen_clause=obs["frozen_clause"], affects_promotion=obs["affects_promotion"])
        if obs.get("source_pointer"):
            row["source_pointer"] = obs["source_pointer"]
        if obs.get("adjudication_exclusion"):
            row["adjudication_exclusion"] = obs["adjudication_exclusion"]
            row["reported_metric_status"] = obs.get("reported_metric_status")
            row["reported_verdict"] = obs.get("reported_verdict")
        if obs.get("evaluation_source_id"):
            row["evaluation_source_id"] = obs["evaluation_source_id"]
        if obs.get("role_assessment"):
            row["role_assessment"] = obs["role_assessment"]
        if obs.get("source_artifact_refs"):
            row["source_artifact_refs"] = obs["source_artifact_refs"]
        if obs.get("note"):
            row["note"] = str(obs["note"])
        if isinstance(obs.get("execution_conditions"), Mapping):
            row["execution_conditions"] = dict(obs["execution_conditions"])
        rows.append(row)

        if erole == "candidate_eval" and _participates_in_adjudication(obs):
            if status == "CONTRADICTED":
                contradicted_candidates.add(cand)
            if dim == "cross_model_pose_rmsd" and obs.get("affects_promotion") is not False:
                pose_models_seen.setdefault(cand, set()).add(cap or "unknown")
                if status == "UNMET":
                    pose_unmet_candidates.add(cand)
                elif status == "MET":
                    pose_met_by_model.setdefault(cand, set()).add(cap or "unknown")

    # Add explicit UNASSESSED rows for unexecuted required/independent dimensions ONLY on tasks
    # whose actual evaluation purpose involves molecular promotion / frozen molecular criteria
    # (never stamp macrocycle EC4 / wet-lab KD boilerplate onto literature surveys or pure sequence-inventory runs!).
    def has_other_frozen_rule(criteria, excluded_dimensions):
        gates = criteria.get("confidence_gates") or ()
        if any(gate.get("required", True) for gate in gates if isinstance(gate, dict)):
            return True
        return any(isinstance(rule, dict) and rule and rule.get("required", True)
                   for name, rule in (criteria.get("raw_dimensions") or {}).items() if name not in excluded_dimensions)

    def has_promotion_rule(criteria):
        if criteria.get("pose_required") is False:
            return has_other_frozen_rule(criteria, {"pose_preservation"})
        return bool(criteria.get("confidence_gates") or any(criteria.get(key) is not None for key in (
            "pose_rmsd_max_angstrom", "max_inter_model_rmsd_angstrom", "min_iptm", "min_plddt",
            "min_hotspot_hits", "bond_range_angstrom", "min_independent_architectures")))

    # An attachment can be useful reference material without commissioning any candidate evaluation.
    # A candidate's own comparison also establishes an applied rule in older event exports without a criteria SHA.
    candidate_comparisons = [row for row in rows
                             if _candidate_comparison(row["eval_role"], row["dimension"])
                             and not row.get("adjudication_exclusion")]
    has_molecular_promotion_criteria = bool(
        frozen_criteria_override and has_promotion_rule(frozen_criteria_override)
        or any((row["operator"] and row["threshold"] is not None and row.get("affects_promotion") is not False)
               or (row.get("criteria_sha256") in selected_criteria_shas
                   and has_promotion_rule(criteria_by_sha.get(row["criteria_sha256"], {})))
               for row in candidate_comparisons)
    )
    if (not has_molecular_promotion_criteria and criteria_by_ref and conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_execution_manifests'"
    ).fetchone()):
        # Before results arrive, a job's immutable admission can establish which rule the Run selected.
        pins = conn.execute("""SELECT j.capability_id, json_extract(pin.value,'$.artifact_ref') AS ref,
            json_extract(pin.value,'$.sha256') AS sha FROM jobs j JOIN p0_execution_manifests m USING(job_id),
            json_each(m.admission_json,'$.inputs') pin WHERE j.run_id=? AND json_extract(pin.value,'$.role')='evaluation_criteria'
            AND (? IS NULL OR EXISTS(SELECT 1 FROM events e WHERE e.run_id=j.run_id AND e.subject_kind='job'
                AND e.subject_id=j.job_id AND e.kind IN ('job.created','job.transition') AND e.event_id<=?))
            ORDER BY j.rowid DESC""", (run_id, through_event, through_event))
        for pin in pins:
            rule = criteria_by_ref.get(pin["ref"]) if pin["ref"] else criteria_by_sha.get(pin["sha"])
            if (rule and (not pin["sha"] or pin["sha"] == rule["criteria_sha256"]) and has_promotion_rule(rule)
                    and _is_molecular_cohort_artifact(None, pin["capability_id"], {})):
                frozen = rule
                has_molecular_promotion_criteria = True
                break
    unassessed_dimensions: list[str] = []
    # Bound EC4 claims already have rows. Legacy tables without a versioned
    # criteria document also exposed independent coverage in their rows array.
    # Preserve that run-level diagnostic without assigning it to any candidate.
    if any(row.get("dimension") == "interface_developability_ec4" and row["status"] == "UNASSESSED"
           and _participates_in_adjudication(row) for row in rows):
        unassessed_dimensions.append("interface_developability_ec4")
    elif has_molecular_promotion_criteria and not criteria_by_sha and not ec4_executed:
        rows.append({
            "candidate": "", "scope_type": "run", "affects_promotion": False, "required": False,
            "dimension": "interface_developability_ec4", "capability": "eval-macrocycle-interface-developability@1",
            "metric_id": "pyrosetta_cyclic_interface_and_spps_developability", "value": None,
            "unit": "", "operator": None, "threshold": None, "status": "UNASSESSED",
            "raw_display": "UNASSESSED", "note": "Independent EC4 evidence coverage for this run.",
        })

    # Top layer: MoleculeAdjudication grouped by (canonical_entity_key, target_spec_sha256, criteria_sha256)
    # Harmonize missing target_spec_sha256 on same (canonical_entity_key, criteria_sha256) when unique non-empty exists
    known_ts_per_mc: dict[tuple[str, str], set[str]] = {}
    for rec in evaluation_records:
        mk = str(rec.get("canonical_entity_key") or rec.get("candidate") or "")
        ck = str(rec.get("criteria_sha256") or "")
        tk = str(rec.get("target_spec_sha256") or "")
        if tk and not rec.get("adjudication_exclusion"):
            known_ts_per_mc.setdefault((mk, ck), set()).add(tk)

    mol_groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for rec in evaluation_records:
        mk = str(rec.get("canonical_entity_key") or rec.get("candidate") or "")
        ck = str(rec.get("criteria_sha256") or "")
        tk = str(rec.get("target_spec_sha256") or "")
        if not tk and len(known_ts_per_mc.get((mk, ck), ())) == 1:
            tk = next(iter(known_ts_per_mc[(mk, ck)]))
        gkey = (mk, tk, ck)
        mol_groups.setdefault(gkey, []).append(rec)

    _NON_FOLDING_EVAL_FAMILIES = frozenset({
        "", "unknown", "rosetta", "gx_stage1", "proteinmpnn",
        "gx_consensus", "gx_ec3", "gx_ec4", "gx_ec5",
    })
    # Track EC3 consensus proof status per (canonical_entity_key, target_spec_sha256) so an
    # incomplete/borrowed EC3 (e.g. missing criteria_sha256 or structure_sha256) blocks promotion
    # even if its missing criteria_sha256 caused it to group separately from upstream refold cohorts!
    ec3_met_mol_targets: set[tuple[str, str | None]] = set()
    ec3_unassessed_mol_targets: set[tuple[str, str | None]] = set()
    for rec in evaluation_records:
        if rec.get("architecture_family") != "gx_consensus" or not _participates_in_adjudication(rec):
            continue
        rmk = str(rec.get("canonical_entity_key") or rec.get("candidate") or "")
        rts = rec.get("target_spec_sha256")
        if not rmk:
            continue
        m_stats = {str(m.get("status") or "") for m in (rec.get("metrics") or ())}
        if "MET" in m_stats and "UNASSESSED" not in m_stats and "UNMET" not in m_stats and "CONTRADICTED" not in m_stats:
            ec3_met_mol_targets.add((rmk, rts))
        elif "UNASSESSED" in m_stats:
            ec3_unassessed_mol_targets.add((rmk, rts))

    @lru_cache(maxsize=None)
    def conformer_output(job, digest):
        return _published_model_structure(conn, assets, job, {}, digest, through_event) if digest else None

    @lru_cache(maxsize=None)
    def visible_pin(ref, digest):
        return conn.execute("""SELECT a.job_id, j.capability_id, a.created_at, j.created_at, a.bytes
            FROM artifacts a LEFT JOIN jobs j USING(job_id)
            WHERE a.run_id=? AND a.artifact_ref=? AND a.sha256=? AND a.published=1
            AND EXISTS (SELECT 1 FROM events e WHERE e.run_id=a.run_id AND e.kind='artifact.published'
                        AND e.subject_id=a.artifact_ref AND (? IS NULL OR e.event_id<=?))""",
            (run_id, ref, digest, through_event, through_event)).fetchone()

    @lru_cache(maxsize=None)
    def bound_parent(ref, digest):
        return _load_published_json(conn, assets, run_id, ref, digest) if visible_pin(ref, digest) else None

    @lru_cache(maxsize=None)
    def sealed_job(job):
        if not job or not _job_settled_through_event(conn, run_id, job, through_event):
            return {}
        try:
            proof = manifest.read_manifest(conn, job, missing_ok=True) or {}
        except GxError:
            return {}
        if (proof.get("admission") or {}).get("run_id") != run_id or (proof.get("completion") or {}).get("status") != "SUCCEEDED":
            return {}
        return proof

    def certified(ref, digest):
        pin = visible_pin(ref, digest)
        if not pin:
            return False
        return any(o.get("artifact_ref") == ref and o.get("sha256") == digest == o.get("runner_sha256")
                   and o.get("bytes") == pin[4] for o in sealed_job(pin[0]).get("completion", {}).get("outputs", ()))

    def sealed_inputs(job):
        return {p["role"]: p for p in sealed_job(job).get("admission", {}).get("inputs", ())}

    def proven_scope(rec, rule, cand, lineage):
        # Use only the admitted structure and cohort at this cutoff. A predicted output
        # structure is a separate coordinate system from the parent's declared conformer.
        inputs = sealed_inputs(rec.get("job_id"))
        structure, criterion, target = (inputs.get(k) or {} for k in ("structure", "evaluation_criteria", "target_spec"))
        parent = inputs.get("parent_cohort") or inputs.get("candidate_cohort") or {}
        member = cand.get("member_id") or lineage.get("member_id") or cand.get("candidate_id")
        d = structure.get("sha256")
        match = lineage.get("parent_match_evidence") or {}
        key = rec["canonical_entity_key"]
        if not (d and molecule_adjudication.SHA256.fullmatch(d) and member and
                d == lineage.get("input_structure_sha256") == lineage.get("conformer_structure_sha256") == match.get("matched_sha256")
                and lineage.get("parent_match_type") == "exact_structure_sha256"
                and match.get("member_id") == member and match.get("canonical_entity_key") == key
                and parent.get("sha256") == lineage.get("parent_cohort_sha256")
                and lineage.get("parent_cohort_artifact_ref", parent.get("artifact_ref")) == parent.get("artifact_ref")
                and rule.get("source_ref") == criterion.get("artifact_ref") and rule.get("criteria_sha256") == criterion.get("sha256")
                and rule.get("target_spec_sha256") == target.get("sha256")
                and all(visible_pin(p.get("artifact_ref"), p.get("sha256")) for p in (structure,parent,criterion,target))):
            return None
        parent_doc = bound_parent(parent["artifact_ref"], parent["sha256"])
        if not parent_doc:
            return None
        source_sha = conn.execute("SELECT sha256 FROM artifacts WHERE artifact_ref=? AND run_id=?",
                                  (rec.get("source_artifact_ref"), run_id)).fetchone()
        if not source_sha or not certified(rec["source_artifact_ref"], source_sha[0]):
            return None
        if not certified(parent["artifact_ref"], parent["sha256"]):
            return None
        hint = sealed_job(rec["job_id"]).get("admission", {}).get("parameters", {}).get("parent_member_id")
        try:
            members = {pair for k, row in molecule_adjudication._candidates(parent_doc) if k == key
                       for pair in molecule_adjudication._member_pairs(key, row) if pair[1] == d and (not hint or pair[0] == hint)}
        except GxError:
            return None
        if members != {(member, d, match.get("parent_evaluation_id"))}:
            return None
        # The scoped policy must already have been bound before generation, including
        # the native profile-freeze and target-prep forms used by historic Runs.
        source = visible_pin(parent["artifact_ref"], parent["sha256"])
        generators = {source[0]} if molecule_adjudication.STAGES.get(source[1]) == "generation" else set()
        for other in evaluations_by_key.get(key, ()):
            if molecule_adjudication.STAGES.get(str(other.get("capability", "")).split("@")[0]) == "generation":
                generators.add(other.get("job_id"))
        frozen = visible_pin(criterion["artifact_ref"], criterion["sha256"])
        target_source = visible_pin(target["artifact_ref"], target["sha256"])
        special_freeze = (frozen[0] and certified(criterion["artifact_ref"], criterion["sha256"]) and (
            (frozen[1] == "macrocycle-target-prep" and frozen[0] == target_source[0]
             and certified(target["artifact_ref"], target["sha256"])) or
            (frozen[1] == "eval-macrocycle-profile-freeze" and sealed_inputs(frozen[0]).get("target_spec") == target)))
        if not generators:
            return None
        for gen in generators:
            gen_inputs = sealed_inputs(gen)
            created = conn.execute("SELECT created_at FROM jobs WHERE run_id=? AND job_id=?", (run_id,gen)).fetchone()
            if (not created or not frozen[2] or frozen[2] > created[0] or gen_inputs.get("target_spec") != target
                    or (gen_inputs.get("evaluation_criteria") != criterion and not special_freeze)):
                return None
        return {"member_id": member, "conformer_structure_sha256": d, "parent_identity_verified": True,
                "target_spec_sha256": target["sha256"], "pre_frozen_policy": molecule_adjudication.SCOPED,
                "evaluation_criteria_artifact_ref": criterion["artifact_ref"], "evaluation_criteria_sha256": criterion["sha256"]}

    def evaluation_sources(records):
        # The contributing evaluations already carry their original output instance
        # and producer at this cursor. Keep the pairing even for imported outputs.
        return [dict(job_id=job, artifact_ref=ref) for job, ref in dict.fromkeys(
            (record.get("job_id"), record.get("source_artifact_ref")) for record in records)]

    evaluations_by_key = {}
    for record in evaluation_records:
        evaluations_by_key.setdefault(record.get("canonical_entity_key"), []).append(record)
    molecule_adjudications: list[dict[str, Any]] = []
    unresolved_locks = set()
    for (mkey, ts_sha, cr_sha), recs in sorted(mol_groups.items()):
        eligible = [r for r in recs if not r.get("role_assessment") and not r.get("adjudication_exclusion")]
        cand_evals = [r for r in eligible if r.get("eval_role") == "candidate_eval"]
        # Preserve the attempted frozen lock when no attributable reading survives.
        # An unrelated available ruleset must not replace that unassessed comparison.
        selected = cand_evals or [r for r in recs if r.get("eval_role") == "candidate_eval"]
        any_criteria_unresolved = any(r.get("criteria_unresolved") for r in selected)
        if any_criteria_unresolved and cr_sha in selected_criteria_shas:
            unresolved_locks.add(cr_sha)
        elif not has_molecular_promotion_criteria:
            continue
        ref_creations = [r for r in eligible if r.get("eval_role") == "reference_creation"]
        parent_baselines = [r for r in eligible if r.get("eval_role") == "parent_baseline"]
        pos_controls = [r for r in eligible if r.get("eval_role") == "positive_control"]

        group_criteria = criteria_by_sha.get(cr_sha) if cr_sha and cr_sha in criteria_by_sha else frozen
        if any_criteria_unresolved:
            group_criteria = _unresolved_criteria_stub(cr_sha)
        min_indep = group_criteria.get("min_independent_architectures") if isinstance(group_criteria, Mapping) else None
        if not isinstance(min_indep, int) or min_indep < 1:
            min_indep = 2

        formal_consensus = "consensus_required" in group_criteria
        consensus_required = group_criteria.get("consensus_required", True)
        qualified_families = set()
        # Full append-only lineage_chain orthogonality across candidate_eval records!
        if _sm is not None and cand_evals:
            eval_fams: list[str] = []
            gen_fams_all: list[str] = []
            circular = False
            per_eval_ortho: list[dict[str, Any]] = []
            seen_source_checks = set()
            for r in cand_evals:
                lchain = r.get("lineage_chain") or []
                ef = str(r.get("architecture_family") or "unknown")
                if ef not in _NON_FOLDING_EVAL_FAMILIES and ef not in eval_fams:
                    eval_fams.append(ef)
                for gf in _sm.generator_families_in_lineage(lchain):
                    if gf not in gen_fams_all:
                        gen_fams_all.append(gf)
                o = _sm.check_orthogonality(lchain, evaluator_capability=r.get("capability"), evaluator_family=ef)
                if formal_consensus:
                    stage = r.get("stage_role")
                    if stage == "stage2" and r.get("observed_model_output", bool(r.get("metrics"))):
                        qualified_families.add(ef)
                    if stage != "stage2" or ef == "unknown":
                        o.update(orthogonality_status="unconfirmed_evaluator_family",
                                 is_cross_architecture_orthogonal=None, requires_additional_independent_family=True)
                source_id = r.get("evaluation_source_id")
                if source_id:
                    source_check = (source_id, ids.sha256_of_obj(o))
                    if source_check not in seen_source_checks:
                        per_eval_ortho.append(dict(o, evaluation_source_id=source_id))
                        seen_source_checks.add(source_check)
                else:
                    per_eval_ortho.append(o)
                if o.get("orthogonality_status") == "same_architecture_heldout_weights":
                    circular = True
            independent_eval_fams = [f for f in eval_fams if f not in gen_fams_all]
            if min_indep <= 1:
                is_ortho = len(eval_fams) >= 1 and not (circular and not independent_eval_fams)
            else:
                is_ortho = (len(eval_fams) >= min_indep and not (circular and not independent_eval_fams))
            ortho = {
                "unique_model_families": eval_fams,
                "generator_families": gen_fams_all,
                "independent_evaluator_families": independent_eval_fams,
                "min_independent_architectures": min_indep,
                "is_orthogonal": is_ortho,
                "circular_validation_risk": circular,
                "per_evaluation": per_eval_ortho,
            }
        else:
            ortho = {
                "unique_model_families": [],
                "generator_families": [],
                "independent_evaluator_families": [],
                "min_independent_architectures": min_indep,
                "is_orthogonal": False,
                "circular_validation_risk": False,
                "per_evaluation": [],
            }
        if formal_consensus:
            # Repeated publications, conformers and seeds do not establish new families.
            qualified_families.intersection_update(ortho["independent_evaluator_families"])
            enough_families = len(qualified_families) >= min_indep
            ortho.update(required=consensus_required, min_independent_families=min_indep,
                         qualified_families=sorted(qualified_families),
                         independent_evaluator_families=sorted(qualified_families), is_orthogonal=enough_families)
            family_gate_missing = consensus_required and not enough_families
        else:
            # Historical flattened rules allowed exploratory single-model evidence without a family pin.
            family_gate_missing = min_indep >= 2 and not ortho["is_orthogonal"]
        state_counts = {s: 0 for s in METRIC_STATES}
        candidate_groups = evaluation_roles.grouped_evaluations(cand_evals)
        for group in candidate_groups:
            seen_states = set()
            for rec in group:
                if not _participates_in_adjudication(rec):
                    continue
                for metric in rec.get("metrics") or ():
                    if not _participates_in_adjudication(metric):
                        continue
                    st = str(metric.get("status") or "UNASSESSED")
                    key = (metric.get("metric_id"), st)
                    if st in state_counts and (len(group) == 1 or key not in seen_states):
                        state_counts[st] += 1
                    seen_states.add(key)
        required_readings = _required_readings(group_criteria)
        local_rules = {name: rule for name, rule in required_readings.items() if name != "inter_model_consensus"}
        scoped = group_criteria.get("divergence_adjudication_policy") == molecule_adjudication.SCOPED
        scope_records, certified_scopes = {}, {}
        for index, group in enumerate(candidate_groups):
            group = [r for r in group if not r.get("ec3_side_provenance") and _participates_in_adjudication(r)]
            if not group or not (local_rules or any(m.get("required_claim") for r in group for m in r["metrics"])):
                continue
            rec = group[0]
            stage = rec.get("stage_role", "unknown")
            if stage not in ("unknown", "stage2"):
                continue
            lineage, candidate, model = parent_bindings.get(id(rec), ({}, {}, {}))
            proof = proven_scope(rec, group_criteria, candidate, lineage) if scoped and len(candidate_groups) > 1 else None
            # Different jobs can publish a common coordinate without having permission to
            # select a divergent conformer. The exception additionally requires proven_scope.
            d = rec.get("conformer_structure_sha256")
            verified = None
            if proof:
                verified = proof["conformer_structure_sha256"]
            elif len(candidate_groups) > 1:
                bound = sealed_inputs(rec.get("job_id")).get("structure") or {}
                claimed = lineage.get("conformer_structure_sha256") or lineage.get("input_structure_sha256")
                if claimed and claimed == bound.get("sha256") and visible_pin(bound.get("artifact_ref"), claimed):
                    verified = claimed
                elif not claimed and d and conformer_output(rec.get("job_id"), d):
                    verified = d
            source = rec.get("evaluation_source_id") or f"{rec.get('source_artifact_ref')}:{rec['evaluation_id']}:{index}"
            coord = verified or f"evaluation:{source}"
            scope_records.setdefault(coord, []).extend(group)
            certified_scopes.setdefault(coord, []).append((proof, rec, candidate, model))

        bound_candidate = any(r.get("job_criteria_sha256") == cr_sha and not r.get("role_assessment")
                              for r in recs if r.get("job_criteria_sha256"))
        if local_rules and not scope_records and (bound_candidate or any(r.get("ec3_side_provenance") for r in cand_evals)):
            scope_records["candidate"] = []

        missing_readings, scoped_dispositions = {}, []
        non_orthogonal = set()
        locally_covered = {mid for rule in local_rules.values() for mid in rule["metrics"]}
        for scope, records in scope_records.items():
            states = {}
            for name, rule in local_rules.items():
                states[name] = {m.get("status") for r in records for m in r.get("metrics", ())
                                if m.get("metric_id") in rule["metrics"] and m.get("frozen_clause", name) == name
                                and _participates_in_adjudication(m)}
                if not states[name]:
                    missing_readings.setdefault(name, []).append(scope)
            if scoped and len(scope_records) > 1:
                families = {r.get("architecture_family") for r in records} & set(ortho["independent_evaluator_families"])
                complete = all(s == {"MET"} for s in states.values()) and all(
                    m["status"] == "MET" for r in records for m in r.get("metrics", ()) if m.get("required_claim"))
                if consensus_required and len(families) < min_indep:
                    complete = False
                for proof, rec, cand, model in certified_scopes.get(scope, ()):
                    chemistry = cand.get("chemical_identity") or {}
                    raw = cand.get("raw_measurements") or {}
                    invalid = (any(chemistry.get(key) is False for key in ("confirmed", "required_endpoints_present", "receptor_present"))
                               or bool(chemistry.get("proxy_substitution_count") or chemistry.get("same_sequence_entity_collision"))
                               or any(raw.get(key) == 0 for key in ("chemical_identity_confirmed_flag",
                                          "required_endpoints_present_flag", "receptor_present_flag"))
                               or bool(raw.get("proxy_substitution_count") or raw.get("same_sequence_entity_collision_flag")))
                    if (raw.get("orthogonality_non_af2_required_flag") or
                            model.get("orthogonality_status") == "same_architecture_heldout_weights"):
                        non_orthogonal.add(rec["evaluation_id"])
                    reported = rec.get("reported_verdict")
                    disposition = ("REJECTED" if reported == "REJECTED" else "PROMOTABLE"
                            if reported == "PROMOTABLE" and complete and not invalid else "INSUFFICIENT_EVIDENCE")
                    info = dict(proof or {}, canonical_entity_key=mkey, evaluation_id=rec["evaluation_id"],
                                stage="stage2", disposition=disposition)
                    scoped_dispositions.append(info)
                    if any("MET" in s and "UNMET" in s for s in states.values()):
                        scoped_dispositions.append(dict(info, disposition="REJECTED"))

        # Direct RMSD is a comparison across engines on this molecule, target and rule.
        # The pose/site checks above retain the scope of each evaluated conformer.
        direct_missing = "inter_model_consensus" in required_readings and (bool(cand_evals) or bound_candidate) and not any(
            _participates_in_adjudication(r) and r.get("ec3_side_provenance") and cr_sha and r.get("criteria_sha256") == cr_sha
            and ts_sha and r.get("target_spec_sha256") == ts_sha for r in cand_evals
        )
        if direct_missing:
            missing_readings["inter_model_consensus"] = []
        state_counts["UNASSESSED"] += len(missing_readings)
        if state_counts["CONTRADICTED"] > 0:
            mol_verdict = "CONTRADICTED"
        elif state_counts["UNMET"] > 0:
            mol_verdict = "UNMET"
        elif any_criteria_unresolved or not cand_evals:
            mol_verdict = "UNASSESSED"
        elif family_gate_missing:
            mol_verdict = "UNASSESSED"
        elif formal_consensus:
            family_pass = (group_criteria.get("pose_required") is False and consensus_required and ortho["is_orthogonal"]
                           and not has_other_frozen_rule(group_criteria, {"pose_preservation", "inter_model_consensus"}))
            has_support = state_counts["MET"] > 0 or family_pass
            mol_verdict = "PROMOTABLE" if has_support and not state_counts["UNASSESSED"] else "UNASSESSED"
        elif state_counts["MET"] > 0 and state_counts["UNASSESSED"] == 0:
            has_unassessed_ec3 = (
                (mkey, ts_sha or None) in ec3_unassessed_mol_targets
                or (mkey, None) in ec3_unassessed_mol_targets
            )
            has_valid_ec3 = (
                (mkey, ts_sha or None) in ec3_met_mol_targets
                or (mkey, None) in ec3_met_mol_targets
            )
            mol_verdict = "UNASSESSED" if (consensus_required and has_unassessed_ec3 and not has_valid_ec3) else "PROMOTABLE"
        else:
            mol_verdict = "UNASSESSED"

        promoted_conformers = []
        if (scoped_dispositions and mol_verdict != "PROMOTABLE" and not direct_missing
                and not family_gate_missing and not any_criteria_unresolved and not state_counts["CONTRADICTED"]):
            other_block = any(m.get("status") in {"UNMET", "UNASSESSED", "CONTRADICTED"}
                for r in cand_evals if _participates_in_adjudication(r)
                for m in r.get("metrics", ()) if _participates_in_adjudication(m)
                and not m.get("required_claim") and m.get("metric_id") not in locally_covered)
            if not other_block:
                for rec in cand_evals:
                    cap = str(rec.get("capability") or "").split("@")[0]
                    if molecule_adjudication.STAGES.get(cap) == "stage1":
                        raw = rec.get("reported_verdict") or "INSUFFICIENT_EVIDENCE"
                        lineage, _, _ = parent_bindings.get(id(rec), ({}, {}, {}))
                        scoped_dispositions.append({"canonical_entity_key": mkey, "stage": "stage1",
                            "evaluation_id": rec["evaluation_id"], "conformer_structure_sha256": lineage.get("conformer_structure_sha256"),
                            "disposition": "STAGE1_PASSED" if raw == "PROMOTABLE" else raw})
                scoped_result = molecule_adjudication.adjudicate(scoped_dispositions, [mkey], non_orthogonal_eval_ids=non_orthogonal)
                promoted_conformers = scoped_result["unique_molecules"][0]["promoted_conformers"]
            if promoted_conformers:
                mol_verdict = "PROMOTABLE"

        # Prefer sequence-like candidate display name over canonical_entity_key prefix if available
        cand_display = next(
            (str(r.get("candidate")) for r in recs if r.get("candidate") and ":" not in str(r.get("candidate"))),
            recs[0].get("candidate") if recs else mkey,
        )
        for name, scopes in missing_readings.items():
            rule = required_readings[name]
            units = {job_rules[r.get("job_id"), cr_sha][name].get("unit")
                     for r in selected if name in job_rules.get((r.get("job_id"), cr_sha), {})} or {rule.get("unit")}
            unit = next(iter(units)) if len(units) == 1 else None
            rows.append({
                "candidate": cand_display, "canonical_entity_key": mkey,
                "dimension": {"site_contact": "site_contact_clash_filtered", "pose_preservation": "cross_model_pose_rmsd",
                              "inter_model_consensus": "inter_model_consensus",
                              "site_coverage": "site_contact_clash_filtered"}.get(name, "confidence_gate"),
                "capability": "frozen_evaluation_criteria", "metric_id": rule["metrics"][0],
                "value": None, "unit": unit, "threshold_unit": unit, "operator": rule["operator"], "threshold": rule["threshold"],
                "source_artifact_ref": None, "criteria_sha256": cr_sha, "target_spec_sha256": ts_sha,
                "raw_display": "UNASSESSED", "eval_role": "candidate_eval", "status": "UNASSESSED",
                "criteria_source_ref": group_criteria.get("source_ref"), "uncovered_scopes": scopes,
                "evaluation_sources": evaluation_sources([r for scope in scopes for r in scope_records.get(scope, ())]
                                                         or selected),
                "missing_reasons": ["required_measurement_unavailable"],
            })
        if formal_consensus and cand_evals:
            rows.append({
                "candidate": cand_display, "canonical_entity_key": mkey, "dimension": "inter_model_consensus",
                "capability": "frozen_evaluation_criteria", "metric_id": "independent_evaluator_families",
                "value": len(ortho["qualified_families"]), "unit": "families", "operator": ">=", "threshold": min_indep,
                "raw_display": f"{len(ortho['qualified_families'])}/{min_indep}",
                "qualified_families": ortho["qualified_families"], "affects_promotion": consensus_required,
                "evaluation_sources": evaluation_sources(cand_evals),
                "status": "MET" if ortho["is_orthogonal"] else "UNASSESSED", "eval_role": "candidate_eval",
                "source_artifact_ref": group_criteria.get("source_ref"), "criteria_sha256": cr_sha, "target_spec_sha256": ts_sha,
            })
        molecule_adjudications.append({
            "canonical_entity_key": mkey,
            "candidate": cand_display,
            "target_spec_sha256": ts_sha or None,
            "criteria_sha256": cr_sha or None,
            "criteria_unresolved": any_criteria_unresolved,
            "min_independent_architectures": min_indep,
            "origin_kinds": sorted({str(r.get("origin_kind") or "de_novo") for r in recs}),
            "candidate_eval_count": len(candidate_groups),
            "excluded_non_candidate_evals": {
                "reference_creation": len(evaluation_roles.grouped_evaluations(ref_creations)),
                "parent_baseline": len(evaluation_roles.grouped_evaluations(parent_baselines)),
                "positive_control": len(evaluation_roles.grouped_evaluations(pos_controls)),
            },
            "orthogonality": ortho,
            "metric_state_counts": state_counts,
            "molecule_verdict": mol_verdict,
            **({"adjudication_basis": "pre_frozen:" + molecule_adjudication.SCOPED,
                "promoted_conformers": promoted_conformers} if promoted_conformers else {}),
            "evaluation_ids": [group[0]["evaluation_id"] for group in candidate_groups],
        })

    # SINGLE SOURCE OF TRUTH: `promotable_candidates` projects directly from `molecule_adjudications`!
    # Never compute a divergent second promotion list.
    scopes = {(criteria_by_sha[sha]["target_spec_sha256"], sha) for sha in selected_criteria_shas
              if sha in criteria_by_sha and criteria_by_sha[sha].get("target_spec_sha256")}
    # A bound scope with no published candidate still restricts interpretation of the bare list.
    for job in sci_receipts:
        pins = _read_admission_inputs(conn, job)
        target, rule = pins.get("target_spec", {}), pins.get("evaluation_criteria", {})
        definition = criteria_by_sha.get(rule.get("sha256"))
        if definition and (target_sha := target.get("sha256") or definition.get("target_spec_sha256")):
            scopes.add((target_sha, rule["sha256"]))
    passing_scopes = {(m["target_spec_sha256"], m["criteria_sha256"]) for m in molecule_adjudications
                      if m["molecule_verdict"] == "PROMOTABLE"}
    scope_required = bool(scopes or molecule_adjudications) and (len(scopes) != 1 or not passing_scopes <= scopes)
    for molecule in molecule_adjudications:
        if scope_required:
            molecule["scope_label"] = (f"{molecule['candidate']} "
                f"(target {molecule['target_spec_sha256'] or 'UNKNOWN'}, criteria {molecule['criteria_sha256'] or 'UNKNOWN'})")
    passing = sorted({
        str(m["candidate"])
        for m in molecule_adjudications
        if m["molecule_verdict"] == "PROMOTABLE"
    })

    promotable_candidates = [] if scope_required else passing

    # Track divergence & blocked EC4 override attempts strictly for transparency/diagnostics
    divergent_candidates: list[str] = []
    ec4_override_blocked = 0
    for cand in sorted(candidate_ids):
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

    if explicit_observations is None:
        rows.extend(evidence_query.inherited_measurements())
    if has_molecular_promotion_criteria:
        scopes_to_cover = [m for m in molecule_adjudications if m["candidate_eval_count"]]
        if explicit_observations is None and scopes_to_cover:
            from . import v62_outputs
            for ref, digest in v62_outputs.acquired_cohort_pins(conn, run_id, evidence_query.as_of_seq):
                doc = _load_published_json(conn, assets, run_id, ref, digest)
                reads = list(binding_coverage.measured_rows(doc or {}, ref, digest))
                support = evidence_query.source(ref)
                if support.status != "ELIGIBLE":
                    _exclude_unattributed([support.reason_code], reads)
                rows.extend(reads)
        gaps = list(binding_coverage.missing_rows(scopes_to_cover, rows))
        rows.extend(gaps)
        if gaps:
            unassessed_dimensions.append(binding_coverage.DIMENSION)
    counted_rows = [r for r in rows if not r.get("role_assessment")]
    governing_rows = [r for r in counted_rows if _participates_in_adjudication(r)]
    contradicted_rows = [r for r in governing_rows if r["status"] == "CONTRADICTED" and r.get("eval_role") == "candidate_eval"]
    unmet_rows = [r for r in governing_rows if r["status"] == "UNMET" and r.get("eval_role") == "candidate_eval"]
    unassessed_rows = [r for r in governing_rows if r["status"] == "UNASSESSED"]
    no_thr_rows = [r for r in counted_rows if r["status"] == "OBSERVED_NO_THRESHOLD"]

    if not has_molecular_promotion_criteria:
        overall_gate = "UNMET_OR_UNASSESSED" if unresolved_locks else "NON_MOLECULAR_TASK"
        if unresolved_locks:
            frozen = _unresolved_criteria_stub(next(iter(unresolved_locks)) if len(unresolved_locks) == 1 else None)
    elif contradicted_rows:
        overall_gate = "CONTRADICTED"
    elif passing and not unmet_rows and not unassessed_rows:
        overall_gate = "ALL_FROZEN_CRITERIA_MET"
    elif divergent_candidates:
        overall_gate = "DIVERGENT"
    elif unmet_rows or unassessed_rows:
        overall_gate = "UNMET_OR_UNASSESSED"
    else:
        overall_gate = "NEGATIVE_OR_INSUFFICIENT"

    control_results = evaluation_roles.control_results(evaluation_records)
    canonical_body = {
        "schema": EVIDENCE_TABLE_SCHEMA,
        "run_id": run_id,
        "through_event": through_event,
        "frozen_criteria": frozen,
        "rows": rows,
        **({"structure_inventory": structure_inventory} if structure_inventory else {}),
        **({"closure_assessments": closure_claims} if closure_claims else {}),
        **({"claim_scope_adjudications": claim_scope_decisions} if claim_scope_decisions else {}),
        "evaluation_records": evaluation_records,
        "molecule_adjudications": molecule_adjudications,
        **({"control_results": control_results} if control_results else {}),
        **({"role_conflicts": role_conflicts} if role_conflicts else {}),
        **({"uncertain_evaluation_identities": unknown_identity} if unknown_identity else {}),
        "ec4_independence": {
            "executed": ec4_executed,
            "status": "ASSESSED" if ec4_executed else ("UNASSESSED" if has_molecular_promotion_criteria or unresolved_locks else "NOT_APPLICABLE"),
            "artifact_refs": ec4_artifact_refs,
            "cannot_override_pose_rmsd_failure": True,
            "override_attempts_blocked": ec4_override_blocked,
        },
        "summary_facts": {
            "has_molecular_promotion_criteria": has_molecular_promotion_criteria,
            "total_candidates": len(candidate_ids),
            "promotable_candidates": promotable_candidates,
            "promotable_candidates_scope_required": scope_required,
            "promotable_scope_labels": sorted({m.get("scope_label", m["candidate"]) for m in molecule_adjudications
                                              if m["molecule_verdict"] == "PROMOTABLE"}),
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
    if explicit_observations is None:
        evidence_query.index_scientific_rows(rows)
    digest = ids.sha256_of_obj(canonical_body)
    return {**canonical_body, "evidence_table_digest": digest}


def enforce_evidence_grounded_presentation(
    *,
    draft_title: str | None,
    draft_summary: str,
    draft_rationale: str,
    evidence_table: Mapping[str, Any],
    zh: bool = True,
) -> dict[str, Any]:
    """Render formal findings from measured rows and retain the Lead's authored discussion."""
    facts = evidence_table.get("summary_facts") or {}
    rows = list(evidence_table.get("rows") or ())
    mol_adjs = list(evidence_table.get("molecule_adjudications") or ())
    frozen_c = evidence_table.get("frozen_criteria") or {}
    has_mol_criteria = facts.get("has_molecular_promotion_criteria")
    if has_mol_criteria is None:  # archived evidence tables predating applicability
        has_mol_criteria = bool(mol_adjs or frozen_c.get("criteria_sha256"))
    hypothesis_heading = "## 假设与下一步建议" if zh else "## Hypotheses & Next-Step Recommendations"
    if not has_mol_criteria:
        # Tasks without molecule promotion criteria (e.g. literature survey, pure structure QC)
        # preserve their native research summary instead of stamping molecular-promotion boilerplate.
        inventory = evidence_table.get("structure_inventory") or []
        if inventory or rows:
            title = "# 研究结论" if zh else "# Research findings"
            summary = (f"已登记 {len(inventory)} 份候选结构附件。结构证据表收录 {len(rows)} 项评价读数。" if zh else
                       f"Recorded {len(inventory)} candidate structure attachments. The structure evidence table contains {len(rows)} assessment readings.")
            if not inventory and rows and all(r.get("required_claim") for r in rows):
                summary = (f"正式证据表收录 {len(rows)} 项冻结判据及其测量状态。" if zh else
                           f"The evidence table records {len(rows)} frozen criteria and their measurement statuses.")
            if any(_candidate_comparison(r.get("eval_role"), r.get("dimension")) for r in rows):
                summary += (" 候选评估缺少适用的冻结判据（UNASSESSED）。" if zh else
                            " Candidate adjudication lacks applicable frozen criteria (UNASSESSED).")
            return {"schema": "gx.grounded_presentation/1", "title": title, "summary": summary,
                    "core_conclusion": summary, "evidence_table_digest": evidence_table.get("evidence_table_digest"),
                    "grounded_from_evidence_table": True, "overclaim_detected": False,
                    "overclaim_findings": [],
                    "hypotheses_heading": hypothesis_heading,
                    "hypotheses_and_next_steps": "\n\n".join(dict.fromkeys(t for t in (draft_summary, draft_rationale) if t))}
        native_title = (
            draft_title.strip()
            if isinstance(draft_title, str) and draft_title.strip()
            else ("# 研究结论" if zh else "# Research Findings")
        )
        native_summary = (draft_summary or "").strip()
        native_rationale = (draft_rationale or "").strip()
        core = native_summary or native_rationale
        extra = native_rationale if (native_rationale and native_rationale != core) else ""
        return {
            "schema": "gx.grounded_presentation/1",
            "evidence_table_digest": evidence_table.get("evidence_table_digest"),
            "title": native_title,
            "summary": native_summary,
            "core_conclusion": core,
            "promotable_candidates": [],
            "molecule_adjudications": [],
            "hypotheses_heading": "## 分析与依据" if zh else "## Analysis & Rationale",
            "hypotheses_and_next_steps": extra,
            "overclaim_detected": False,
            "overclaim_findings": [],
            "grounded_from_evidence_table": False,
            "non_molecular_native_preserved": True,
        }

    counted_rows = [r for r in rows if not r.get("role_assessment")]
    governing_rows = [r for r in counted_rows if _participates_in_adjudication(r)]
    unmet_rows = [r for r in governing_rows if r.get("status") == "UNMET"]
    unassessed_rows = [r for r in governing_rows if r.get("status") == "UNASSESSED"]
    no_thr_rows = [r for r in counted_rows if r.get("status") == "OBSERVED_NO_THRESHOLD"]
    promotable = list(facts.get("promotable_scope_labels", facts.get("promotable_candidates")) or ())

    def _cond_tag(row: Mapping[str, Any]) -> str:
        ec = row.get("execution_conditions")
        if not isinstance(ec, Mapping):
            return ""
        txt = str(ec.get("summary_zh" if zh else "summary_en") or "").strip()
        return f" [{txt}]" if txt else ""

    # Build deterministic factual snippets strictly from evidence_table
    promotion_labels = facts.get("promotable_scope_labels", promotable)
    unmet_bits = [
        f"{r['candidate']} ({r['capability'] or r['dimension']}{_cond_tag(r)}: {r['metric_id']}={r['value']} {r['unit']} "
        f"vs {r['operator']} {r['threshold']} {r['unit']}, ref={r.get('reference_pose_ref') or 'N/A'} -> UNMET)"
        for r in unmet_rows[:4]
    ]
    unassessed_bits = [
        (
            f"{r['candidate']} ({r['capability'] or r['dimension']}{_cond_tag(r)}: {r['metric_id']} -> UNASSESSED)"
            if (r.get("candidate") and "," not in str(r.get("candidate")) and r.get("candidate") != "ALL"
                and r.get("dimension") not in ("interface_developability_ec4", "experimental_binding_kd"))
            else f"{r['dimension']} ({r['capability']} -> UNASSESSED)"
        )
        for r in unassessed_rows[:6]
    ]
    no_thr_bits = [
        f"{r['candidate']} {r['metric_id']}={r['raw_display']} (source={r.get('source_artifact_ref') or 'N/A'}, OBSERVED_NO_THRESHOLD)"
        for r in no_thr_rows[:3]
    ]

    if zh:
        if promotable and not unmet_rows and not unassessed_rows:
            grounded_title = f"# 研究结论（冻结标准已满足：{len(promotable)} 个可晋级候选）"
            grounded_summary = f"依据同源程序证据表，以下候选满足全部冻结判据：{', '.join(promotion_labels)}。"
        else:
            status_tag = "跨模型门槛未完全达标" if unmet_rows else "含未评估维度"
            if unmet_rows and unassessed_rows:
                status_tag = "冻结门槛未完全达标 · 含未评估维度"
            grounded_title = f"# 研究结论（{status_tag}）"
            parts = []
            if not promotable:
                parts.append("依据同源程序证据表，本轮尚无候选满足全部冻结跨模型晋级判据（可晋级候选数：0）。")
            else:
                parts.append(f"依据同源程序证据表，满足结构门槛候选：{', '.join(promotion_labels)}，但仍存在未评估维度。")
            if unmet_bits:
                parts.append("未达标项（UNMET）：" + "；".join(unmet_bits) + "。")
            if unassessed_bits:
                parts.append("未评估项（UNASSESSED）：" + "；".join(unassessed_bits) + "。")
            if no_thr_bits:
                parts.append("无冻结通过线的实测分值（仅展示数值与来源，不判 MET）：" + "；".join(no_thr_bits) + "。")
            grounded_summary = " ".join(parts)
        grounded_core = grounded_summary
    else:
        if promotable and not unmet_rows and not unassessed_rows:
            grounded_title = f"# Research Findings (Frozen Criteria Met: {len(promotable)} Promotable)"
            grounded_summary = f"Per the programmatic evidence table, promotable candidates meeting all frozen gates: {', '.join(promotion_labels)}."
        else:
            status_tag = "Frozen Criteria Unmet / Unassessed Dimensions"
            grounded_title = f"# Research Findings ({status_tag})"
            parts = []
            if not promotable:
                parts.append("Per the programmatic evidence table, 0 candidates satisfied all frozen cross-model promotion criteria.")
            else:
                parts.append(f"Per the programmatic evidence table, structure-passing candidates: {', '.join(promotion_labels)}, with unassessed dimensions remaining.")
            if unmet_bits:
                parts.append("UNMET: " + "; ".join(unmet_bits) + ".")
            if unassessed_bits:
                parts.append("UNASSESSED: " + "; ".join(unassessed_bits) + ".")
            if no_thr_bits:
                parts.append("Observed without frozen threshold (value + source only, not MET): " + "; ".join(no_thr_bits) + ".")
            grounded_summary = " ".join(parts)
        grounded_core = grounded_summary

    title, summary, core_conclusion = grounded_title, grounded_summary, grounded_core
    exploratory_text = "\n\n".join(dict.fromkeys(p.strip() for p in (draft_summary, draft_rationale) if p.strip()))

    return {
        "schema": "gx.grounded_presentation/1",
        "evidence_table_digest": evidence_table.get("evidence_table_digest"),
        "title": title,
        "summary": summary,
        "core_conclusion": core_conclusion,
        "promotable_candidates": list(facts.get("promotable_candidates") or ()),
        "promotable_candidates_scope_required": facts.get("promotable_candidates_scope_required", False),
        "molecule_adjudications": mol_adjs,
        "hypotheses_heading": hypothesis_heading,
        "hypotheses_and_next_steps": exploratory_text,
        "overclaim_detected": False,
        "overclaim_findings": [],
        "grounded_from_evidence_table": True,
    }


MEASUREMENT_TABLE_SEPARATOR = "|---|---|---|---|---|---|---|---|"


def read_scientific_table(conn, run_id, cursor):
    """Public projections share the report's event-bounded adjudication and feature policy."""
    from . import upgrade_flags
    from .v62_sources import evidence_read
    if upgrade_flags.evidence_table_and_async_audit(conn, run_id):
        with evidence_read(conn):
            return build_evidence_table(conn, run_id, through_event=cursor)
    return {}


def measurement_table_cells(r, *, zh):
    """Project the frozen row's eight ordered cells, retaining its object and bindings."""
    rule = (
        f"{r['operator']} {r['threshold']} {r.get('threshold_unit', r.get('unit')) or ''}".strip()
        if r.get("threshold") is not None and r.get("operator")
        else ("无冻结通过线" if zh else "No frozen cutoff")
    )
    if r.get("affects_promotion") is False and not r.get("required_claim"):
        if zh and r.get("dimension") == "cross_model_pose_rmsd":
            rule += "（仅供参考）"
        else:
            rule += " (仅参考)" if zh else " (reference only)"
    val_txt = r.get("raw_display") or ("UNASSESSED" if r.get("value") is None else str(r.get("value")))
    ref_pose = r.get("reference_pose_ref") or "—"
    primary_ref = r.get("source_artifact_ref")
    refs = r.get("source_artifact_refs") or ([primary_ref] if primary_ref else [])
    src = ", ".join(f"{ref} (SHA-256 {r['source_sha256']})"
                    if ref == primary_ref and r.get("evaluation_source_id") and r.get("source_sha256")
                    else ref for ref in refs)
    if not src:
        source_rule = r.get("criteria_source_ref")
        src = (("冻结判据 " if zh else "frozen criteria ") + source_rule) if source_rule else "—"
    if binding := r.get("claim_binding_id"):
        subjects = [s["cohort_ref"] + "#" + s["cohort_pointer"] for s in r.get("bound_evaluations", ())
                    if s.get("cohort_ref") and s.get("cohort_pointer")]
        src = " · ".join((src, binding, *subjects))
    ec = r.get("execution_conditions") if isinstance(r.get("execution_conditions"), Mapping) else None
    cond_txt = str(ec.get("summary_zh" if zh else "summary_en") or "").strip() if ec else ""
    dim_tool = f"{r.get('dimension', '')} · {r.get('capability', '')}".strip(" ·")
    if r.get("score_scope"):
        dim_tool += f" [{r['score_scope']}]"
    if cond_txt:
        dim_tool = f"{dim_tool} [{cond_txt}]"
    if r.get("role_assessment"):
        dim_tool += " · " + r["role_assessment"]
    if r.get("source_pointer") and r.get("note") and r["status"] == "UNASSESSED":
        dim_tool += " · " + r["note"]
    if r.get("adjudication_exclusion"):
        if r.get("source_pointer"):
            src += "#" + r["source_pointer"]
        reason = ", ".join(r["adjudication_exclusion"])
        dim_tool += (" · 归属不符或未核实：" if zh else " · Attribution excluded: ") + reason
        original = r.get("reported_metric_status")
        if original and original != r["status"]:
            dim_tool += (" · 原件判定 " if zh else " · Source verdict ") + original
    return (str(r.get("candidate", "")), dim_tool, str(r.get("metric_id", "")), str(val_txt), str(ref_pose),
            rule, f"**{r.get('status', '')}**", src)


def render_evidence_table_markdown(evidence_table: Mapping[str, Any], *, zh: bool = True) -> str:
    lines: list[str] = []
    append_evidence_table_markdown(lines, evidence_table, zh=zh, row_section=nullcontext())
    return "\n".join(lines)


def append_evidence_table_markdown(lines, evidence_table: Mapping[str, Any], *, zh: bool, row_section):
    rows = list(evidence_table.get("rows") or ())
    mol_adjs = list(evidence_table.get("molecule_adjudications") or ())
    inventory = evidence_table.get("structure_inventory") or []
    if not rows and not mol_adjs and not inventory and not evidence_table.get("role_conflicts") and not evidence_table.get("uncertain_evaluation_identities"):
        return
    for decision in evidence_table.get("claim_scope_adjudications", ()):
        title = "冻结主张裁决" if zh else "Frozen claim adjudication"
        details = ", ".join(f"{name}={state}" for name, state in decision["claims"].items())
        lines.extend([f"{title} · {decision['job_id']} · {ids.canonical_json(decision['scope'])} · "
                      f"**{decision['status']}** ({details})", ""])
    if controls := evidence_table.get("control_results"):
        lines.extend(["## 对照结果" if zh else "## Control results", ""])
        for item in controls:
            refs = ", ".join(f"`{ref}`" for ref in (item.get("source_artifact_refs") or [item["source_artifact_ref"]]))
            lines.append(f"- {item['candidate']} · {item['eval_role']} · {item['evaluation_id']} · {refs}")
        lines.append("")
    conflicts = evidence_table.get("role_conflicts")
    if conflicts is None:  # Archived tables recorded only the declarations on each evaluation.
        conflicts = [{"candidate":r["candidate"], "evaluation_id":r.get("evaluation_id"), "declarations":r["eval_role_conflict"]}
                     for r in evidence_table.get("evaluation_records", ()) if r.get("eval_role_conflict")]
    for item in conflicts:
        location = ", ".join(f"{r['role']} (`{r['source_ref']}#{r['pointer']}`)" for r in item["declarations"])
        reason = "此次评价排除于正式候选和对照计数" if zh else "evaluation excluded from candidate and control counts"
        job = f" · {item['job_id']}" if item.get("job_id") else ""
        lines.append(("评价角色出处冲突" if zh else "Conflicting evaluation roles")
                     + f" · {item['candidate']} · {item['evaluation_id'] or '—'}{job} · {reason} · {location}")
    for item in evidence_table.get("uncertain_evaluation_identities", ()):
        lines.append(("独立评价数未知" if zh else "Independent evaluation count unknown")
                     + f" · {item['candidate']} · " + ", ".join(item["source_refs"]))
        for source in item.get("declarations", ()):
            lines.append(f"- {source['role']} · `{source['source_ref']}#{source['pointer']}`")
    if inventory:
        lines.extend(["## 候选结构附件" if zh else "## Candidate structure attachments", ""])
        for item in inventory:
            lines.append(f"- {item['candidate'] or '—'} · `{item['path']}` · `{item['source_artifact_ref']}`")
        lines.append("")
    applicable = (evidence_table.get("summary_facts") or {}).get("has_molecular_promotion_criteria", bool(mol_adjs))
    if applicable and mol_adjs:
        facts = evidence_table.get("summary_facts") or {}
        prom = list(facts.get("promotable_scope_labels", facts.get("promotable_candidates")) or ())
        lines.extend([
            "## 分子裁决清单（唯一晋级事实源）" if zh else "## Molecule Adjudications (Single Source of Truth)",
            "",
            (f"可晋级候选（{len(prom)}）：{', '.join(prom) if prom else '无（0）'}"
             if zh else f"Promotable candidates ({len(prom)}): {', '.join(prom) if prom else 'None (0)'}"),
            "",
            "| 分子 / 候选 | 正交模型家族 | 指标计数 (MET/UNMET/CONTRADICTED/UNASSESSED) | 正式裁决 |"
            if zh else "| Molecule / Candidate | Independent Model Families | Metric Counts (MET/UNMET/CONTRADICTED/UNASSESSED) | Formal Verdict |",
            "|---|---|---|---|",
        ])
        for m in mol_adjs:
            ortho = m.get("orthogonality") or {}
            fams = ", ".join(ortho.get("unique_model_families") or ()) or "—"
            if "qualified_families" in ortho:
                qualified = ortho["qualified_families"]
                role = ("必需" if zh else "required") if ortho["required"] else ("参考" if zh else "reference only")
                fams = f"{len(qualified)}/{ortho['min_independent_families']} · {role} · {', '.join(qualified) or '—'}"
            sc = m.get("metric_state_counts") or {}
            cnt_txt = f"{sc.get('MET', 0)}/{sc.get('UNMET', 0)}/{sc.get('CONTRADICTED', 0)}/{sc.get('UNASSESSED', 0)}"
            scope = ", ".join(f"{c['member_id']} ({c['conformer_structure_sha256']})" for c in m.get("promoted_conformers", ()))
            verdict = f"**{m.get('molecule_verdict')}**"
            if scope:
                verdict += (" · 通过构象 " if zh else " · passing conformer ") + scope
            candidate = m.get("candidate") or m.get("canonical_entity_key")
            if m.get("scope_label") and m["scope_label"] != candidate:
                verdict += " · " + m["scope_label"]
            lines.append(f"| {candidate} | {fams} | {cnt_txt} | {verdict} |")
        lines.append("")
    if rows:
        header = "## 客观证据表（同源事实）" if zh else "## Programmatic Evidence Table (Same-Source Facts)"
        cols = (
            "| 候选 | 维度 / 工具 | 指标 | 实测值 | 参照姿态 | 冻结判据 | 状态 | 来源原件 |"
            if zh
            else "| Candidate | Dimension / Tool | Metric | Observed | Ref Pose | Frozen Rule | Status | Source Artifact |"
        )
        lines.extend([header, "", cols, MEASUREMENT_TABLE_SEPARATOR])
        with row_section:
            lines.extend("| " + " | ".join(measurement_table_cells(r, zh=zh)) + " |" for r in rows)
        lines.append("")
    digest = str(evidence_table.get("evidence_table_digest") or "")[:16]
    if applicable:
        lines.append(
            (f"证据表摘要：`{digest}` · EC4 独立物理/可开发性不可覆盖跨模型姿态 RMSD 未达标。"
             if zh else f"Evidence table digest: `{digest}` · EC4 independent physics/developability never overrides an unmet pose RMSD gate.")
        )
    else:
        lines.append(
            (f"证据表摘要：`{digest}`。"
             if zh else f"Evidence table digest: `{digest}`.")
        )
    lines.append("")


def verify_gate11_snapshot_integrity(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    claimed_result: Mapping[str, Any],
    through_event: int | None = None,
) -> dict[str, Any]:
    """Gate 11 offline independent recomputation to detect tampering of promotable_candidates or adjudication digest.

    Formal report export NEVER calls this to fabricate a second set of conclusions; this is strictly an
    independent offline integrity audit against frozen criteria and original evidence at the exact `through_event`.
    """
    recomputed = build_evidence_table(conn, run_id, through_event=through_event)
    expected_prom = list(recomputed["summary_facts"]["promotable_candidates"])
    expected_adjs = list(recomputed["molecule_adjudications"])
    expected_digest = str(recomputed["evidence_table_digest"])

    claimed_et = claimed_result.get("evidence_table") if isinstance(claimed_result.get("evidence_table"), Mapping) else {}
    claimed_facts = claimed_et.get("summary_facts") if isinstance(claimed_et.get("summary_facts"), Mapping) else {}
    claimed_prom = claimed_result.get("promotable_candidates")
    if claimed_prom is None:
        claimed_prom = claimed_facts.get("promotable_candidates")
    claimed_prom_list = sorted(str(x) for x in (claimed_prom or ()))

    claimed_adjs = claimed_result.get("molecule_adjudications")
    if claimed_adjs is None:
        claimed_adjs = claimed_et.get("molecule_adjudications")
    claimed_digest = str(
        claimed_result.get("evidence_table_digest")
        or claimed_et.get("evidence_table_digest")
        or ""
    )

    mismatches: list[dict[str, Any]] = []
    scope_required = recomputed["summary_facts"]["promotable_candidates_scope_required"]
    claimed_scope = claimed_result.get("promotable_candidates_scope_required", claimed_facts.get("promotable_candidates_scope_required", False))
    if claimed_scope != scope_required:
        mismatches.append({"field": "promotable_candidates_scope_required", "claimed": claimed_scope, "recomputed": scope_required})
    if claimed_prom_list != sorted(expected_prom):
        mismatches.append({
            "field": "promotable_candidates",
            "claimed": claimed_prom_list,
            "recomputed": sorted(expected_prom),
        })
    if claimed_adjs is not None and list(claimed_adjs) != expected_adjs:
        mismatches.append({
            "field": "molecule_adjudications",
            "claimed_verdicts": [(m.get("canonical_entity_key"), m.get("molecule_verdict")) for m in claimed_adjs if isinstance(m, Mapping)],
            "recomputed_verdicts": [(m.get("canonical_entity_key"), m.get("molecule_verdict")) for m in expected_adjs],
        })
    if claimed_digest and claimed_digest != expected_digest:
        mismatches.append({
            "field": "evidence_table_digest",
            "claimed": claimed_digest,
            "recomputed": expected_digest,
        })
    return {
        "gate": "Gate11_OfflineIndependentRecomputation",
        "run_id": run_id,
        "through_event": through_event,
        "integrity_ok": not mismatches,
        "tamper_detected": bool(mismatches),
        "mismatches": mismatches,
        "recomputed_digest": expected_digest,
        "recomputed_promotable_candidates": expected_prom,
        "recomputed_molecule_adjudications": expected_adjs,
    }


def coalesce_contradiction_verifier_triggers(
    triggers: list[Mapping[str, Any]],
    *,
    snapshot_digest: str,
) -> dict[str, Any]:
    """Coalesce unknown, conclusion-changing original contradictions by `(root_cause, snapshot_digest)`.

    - Known deterministic errors, missing inputs, clear failures, and normal zero-pass NEVER wake Verifier.
    - Multiple members sharing the same `(root_cause, snapshot_digest)` wake read-only Verifier AT MOST ONCE,
      suspending ONLY the disputed `(purpose, claim)` while unrelated branches & confirmable reports continue.
    """
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    suppressed_known: list[dict[str, Any]] = []
    for item in triggers or ():
        if not isinstance(item, Mapping):
            continue
        if bool(item.get("known_deterministic")) or not bool(item.get("changes_formal_conclusion", True)):
            suppressed_known.append(dict(item))
            continue
        rc = str(item.get("root_cause") or "unexplained_original_contradiction").strip()
        snap = str(item.get("snapshot_digest") or snapshot_digest or "").strip()
        key = (rc, snap)
        grp = grouped.setdefault(key, {
            "wakeup_id": "ver_" + ids.sha256_of_obj([rc, snap])[:20],
            "root_cause": rc,
            "snapshot_digest": snap,
            "affected_members": set(),
            "suspended_purposes": set(),
            "suspended_claims": set(),
            "evidence_refs": set(),
            "raw_trigger_count": 0,
            "unaffected_branches_continue": True,
            "verifier_mode": "read_only",
        })
        grp["raw_trigger_count"] += 1
        if item.get("member_id"):
            grp["affected_members"].add(str(item["member_id"]))
        if item.get("disputed_purpose"):
            grp["suspended_purposes"].add(str(item["disputed_purpose"]))
        if item.get("disputed_claim"):
            grp["suspended_claims"].add(str(item["disputed_claim"]))
        for ref in item.get("evidence_refs") or ():
            if ref:
                grp["evidence_refs"].add(str(ref))

    wakeups: list[dict[str, Any]] = []
    for _, grp in sorted(grouped.items()):
        wakeups.append({
            "wakeup_id": grp["wakeup_id"],
            "root_cause": grp["root_cause"],
            "snapshot_digest": grp["snapshot_digest"],
            "affected_members": sorted(grp["affected_members"]),
            "suspended_purposes": sorted(grp["suspended_purposes"]),
            "suspended_claims": sorted(grp["suspended_claims"]),
            "evidence_refs": sorted(grp["evidence_refs"]),
            "raw_trigger_count": grp["raw_trigger_count"],
            "unaffected_branches_continue": True,
            "verifier_mode": "read_only",
        })
    return {
        "snapshot_digest": snapshot_digest,
        "verifier_wakeup_count": len(wakeups),
        "wakeups": wakeups,
        "suppressed_deterministic_count": len(suppressed_known),
        "global_run_paused": False,
    }


# ---------------------------------------------------------------------------
# Zero-blocking async optional closeout audit (single per-run ticket)
# ---------------------------------------------------------------------------

def is_pure_template_restatement(text: str, evidence_table: Mapping[str, Any]) -> bool:
    """Return True if text merely restates template/measured facts with no free-text recommendation/attribution."""
    cleaned = (text or "").strip()
    if not cleaned:
        return True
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
    source_refs=(),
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
                **({"draft_text": draft_text, "source_refs": list(source_refs)} if not template_only else {}),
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


def dispatch_queued_audit(conn, run_id):
    """Make the already-claimed ticket runnable through the normal read-only worker queue."""
    if not upgrade_flags.evidence_table_and_async_audit(conn, run_id):
        return False
    row = conn.execute(
        "SELECT a.audit_id,a.draft_version,a.evidence_table_digest,e.payload_json "
        "FROM p0_async_closeout_audits a JOIN events e ON e.run_id=a.run_id AND e.subject_id=a.audit_id "
        "WHERE a.run_id=? AND a.status='QUEUED' AND a.audit_module_id IS NULL AND e.kind=?",
        (run_id, EVENT_AUDIT_QUEUED)).fetchone()
    if not row:
        return False
    queued = json.loads(row["payload_json"])
    if not queued.get("draft_text"):
        return False  # Historical tickets without a recoverable draft stay in the audit trail.
    from .fault_triage import open_readonly_worker
    binding = {key: row[key] for key in ("audit_id", "draft_version", "evidence_table_digest")}
    return bool(open_readonly_worker(conn, run_id, reason=queued["draft_text"], audit_ticket=binding,
                                    input_refs=queued.get("source_refs", ()), actor="gx:closeout_audit"))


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
    try:
        from . import design_charter
        resolved_archive = site_charter_archive_path or design_charter.default_site_archive_path(conn)
        if resolved_archive:
            charter_archived = design_charter.archive_on_closeout(
                conn,
                run_id,
                site_archive_path=resolved_archive,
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
