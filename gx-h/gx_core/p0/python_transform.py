"""General auditable data-transformation tool (gx_python_transform).

Allows the Run Lead and authorized sub-seats to transform visible artifacts with short Python
inside an isolated unprivileged working directory (no nested namespaces/unshare/bwrap),
returning a new persisted artifact_ref, SHA-256, and full parent provenance in the same turn.
Outputs are permanently marked ``derived_transform`` and can never satisfy prediction-evidence
ports that require a real scientific model Job output.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any

from .. import config, schema
from ..artifacts.service import ArtifactService, credentials_in
from ..domain import clock, ids
from ..errors import IdempotencyConflict, SchemaInvalid, ScopeDenied
from ..persistence import store

try:
    import gx_struct_math as _sm
except Exception:  # pragma: no cover
    _sm = None

TOOL_NAME = "gx_python_transform"
ARTIFACT_KIND = "derived_transform"
ARTIFACT_CLASS = "derived_transform"
FORMAL_METRIC_SCHEMA = "gx.formal_metric_submission/1"
EVENT_COMPLETED = "v625.transform.completed"

TIMEOUT_SECONDS = 60
MAX_OUTPUT_BYTES = 16 * 1024 * 1024  # 16 MiB
MAX_CODE_CHARS = 32_768
MAX_INPUT_COUNT = 32
MAX_STDIO_CHARS = 4096

ALLOWED_EXTENSIONS: dict[str, str] = {
    ".json": "application/json",
    ".jsonl": "application/x-ndjson",
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".tsv": "text/tab-separated-values",
    ".fasta": "text/plain",
    ".fa": "text/plain",
    ".faa": "text/plain",
    ".fna": "text/plain",
    ".a3m": "text/plain",
    ".cif": "chemical/x-mmcif",
    ".mmcif": "chemical/x-mmcif",
    ".pdb": "chemical/x-pdb",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".md": "text/markdown",
}

_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

_RUNNER_TEMPLATE = r'''
import builtins
import json
import os
import resource
import socket
import sys

_sm_dir = os.environ.get("GX_STRUCT_MATH_DIR", "").strip()
if _sm_dir and os.path.isdir(_sm_dir) and _sm_dir not in sys.path:
    # Expose ONLY the standalone pure-math library directory (`gx_libs`), NEVER `gx_core`.
    sys.path.insert(0, _sm_dir)

def _block_net(*args, **kwargs):
    raise PermissionError("Outbound network access is disabled inside gx_python_transform")

try:
    import _socket
    _socket.socket = _block_net
except Exception:
    pass

for _attr in ("socket", "create_connection", "socketpair", "fromfd", "getaddrinfo", "gethostbyname", "gethostbyname_ex", "create_server"):
    if hasattr(socket, _attr):
        setattr(socket, _attr, _block_net)

try:
    resource.setrlimit(resource.RLIMIT_CPU, (60, 60))
except Exception:
    pass
try:
    resource.setrlimit(resource.RLIMIT_FSIZE, (32 * 1024 * 1024, 32 * 1024 * 1024))
except Exception:
    pass

_manifest_path = os.environ["GX_INPUTS_JSON"]
with open(_manifest_path, "r", encoding="utf-8") as _fh:
    _inputs = json.load(_fh)

_input_map = {item["artifact_ref"]: item["path"] for item in _inputs}
_input_by_name = {}
for _item in _inputs:
    _input_by_name.setdefault(_item["filename"], _item["path"])

_code_path = sys.argv[1]
with open(_code_path, "r", encoding="utf-8") as _cfh:
    _user_code = _cfh.read()

_ns = {
    "__name__": "__main__",
    "__file__": _code_path,
    "INPUTS": _inputs,
    "INPUT_MAP": _input_map,
    "INPUT_BY_NAME": _input_by_name,
    "INPUT_DIR": os.environ["GX_INPUT_DIR"],
    "OUTPUT_DIR": os.environ["GX_OUTPUT_DIR"],
    "OUTPUT_PATH": os.environ["GX_OUTPUT_PATH"],
}
exec(compile(_user_code, "<gx_python_transform>", "exec"), _ns, _ns)
'''


def tool_spec(*, allow_reuse=False) -> dict[str, Any]:
    spec = {
        "type": "function",
        "name": TOOL_NAME,
        "description": (
            "Run offline Python on visible read-only copies (60s, 16 MiB). Write OUTPUT_PATH. "
            "Use INPUTS[i]['path'] in supplied order for portable code. Each input has artifact_ref, "
            "path, filename, media_type, kind, sha256. Also INPUT_MAP (ref to path), INPUT_BY_NAME "
            "(filename to path), INPUT_DIR, OUTPUT_DIR and gx_struct_math. Returns an immediately usable "
            "derived_transform artifact_ref, sha256 and provenance, not prediction evidence. "
            "Registered formal metrics are independently recomputed."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["inputs", "code", "output_filename"],
            "properties": {
                "inputs": {
                    "type": "array",
                    "uniqueItems": True,
                    "maxItems": MAX_INPUT_COUNT,
                    "items": {"type": "string", "minLength": 1},
                    "description": "Ordered visible refs. Include the specification ref for a PI objective or adopted clause.",
                },
                "code": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": MAX_CODE_CHARS,
                    "description": "Python 3 source.",
                },
                "output_filename": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 128,
                    "description": (
                        "Output basename ending in "
                        + ", ".join(sorted(ALLOWED_EXTENSIONS))
                    ),
                },
                "description": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 512,
                    "description": "Analysis summary.",
                },
                "media_type": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 128,
                    "description": "Defaults from filename.",
                },
                "operation_key": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 128,
                    "description": "Retry key for identical requests.",
                },
                "formal_metric_submission": {
                    "type": "object",
                    "description": (
                        "Optional formal metric verification envelope naming a registered gx_struct_math "
                        "operator, operator_version, input_ref, optional reference_ref, params, and entity/atom mapping."
                    ),
                },
            },
        },
    }
    if allow_reuse:
        spec["description"] += (
            " Run Lead uses code XOR reuse_code_from. GX keeps the script. No separate file needed.")
        spec["inputSchema"]["required"].remove("code")
        spec["inputSchema"]["properties"]["reuse_code_from"] = {
            "type": "string", "minLength": 1,
            "description": "Prior accepted Lead output ref in analysis_methods. Bind new inputs in the same order.",
        }
    return spec


def _authored(conn, run_id, goal_version, ref=None):
    """Resolve only direct Lead code from a committed call in an accepted research task.

    A table is the identifier, never the program. A new Lead may have a different thread.
    """
    return conn.execute("""
        SELECT t.artifact_ref, t.output_filename, t.parent_refs_json, t.script_sha256,
               CASE WHEN :ref IS NOT NULL THEN json_extract(n.request_json,'$.arguments.code') END AS script
        FROM p0_derived_transforms t
        JOIN v6_decision_tasks d ON d.run_id=t.run_id AND d.task_id=t.task_id AND d.scope=t.scope
        JOIN tasks w ON w.task_id=d.task_id AND w.status='ACCEPTED'
        JOIN p0_v6_native_calls n USING(thread_id,turn_id,call_id)
        JOIN p0_root_calls c USING(thread_id,turn_id,call_id)
        JOIN artifacts a ON a.run_id=t.run_id AND a.task_id=t.task_id AND a.artifact_ref=t.artifact_ref
        WHERE t.run_id=:run AND d.goal_version=:version AND t.scope='run'
          AND (:ref IS NULL OR t.artifact_ref=:ref)
          AND a.published=1 AND a.kind=:kind AND a.sha256=t.artifact_sha256
          AND json_extract(a.provenance_json,'$.pi_private_branch') IS NULL
          AND json_extract(a.provenance_json,'$.actor_kind')='root'
          AND json_extract(a.provenance_json,'$.script_sha256')=t.script_sha256
          AND json_extract(n.request_json,'$.tool')=:tool
          AND json_type(n.request_json,'$.arguments.code')='text'
          AND json_extract(c.result_json,'$.actor_kind')='root'
          AND json_extract(c.result_json,'$.artifact_ref')=t.artifact_ref
          AND json_extract(c.result_json,'$.script_sha256')=t.script_sha256
        ORDER BY t.rowid DESC""",
        dict(run=run_id, version=goal_version, ref=ref, kind=ARTIFACT_KIND, tool=TOOL_NAME))


def analysis_methods_with_omitted(conn, run_id, goal_version, visible, *, limit=4):
    """Filter by visibility FIRST, then truncate to limit and count omitted visible methods."""
    allowed = set(visible)
    visible_methods = []
    for row in _authored(conn, run_id, goal_version):
        parents = json.loads(row["parent_refs_json"])
        if parents and row["artifact_ref"] in allowed and allowed.issuperset(parents):
            visible_methods.append(dict(reuse_code_from=row["artifact_ref"], output_filename=row["output_filename"],
                                        inputs=parents))
    kept = visible_methods[:limit]
    omitted = max(0, len(visible_methods) - len(kept))
    return kept, omitted


def analysis_methods(conn, run_id, goal_version, visible, *, limit=4):
    """Bounded hints. Filter by visibility FIRST; do not copy code or extend the recipient's grant."""
    kept, _ = analysis_methods_with_omitted(conn, run_id, goal_version, visible, limit=limit)
    return kept


def _reuse_script(conn, task, thread_id, ref, inputs, actor_kind):
    from . import derived_handoff, harness_policy, v621_policy
    run_id = task["run_id"]
    visible = set(json.loads(task["visible_refs_json"]))
    row = None
    if (actor_kind == "root" and task["scope"] == "run" and ref in visible
            and harness_policy.current(conn, run_id) and v621_policy.science_execution(conn, run_id)):
        row = _authored(conn, run_id, task["goal_version"], ref).fetchone()
    parents = json.loads(row["parent_refs_json"]) if row else []
    if (not parents or not visible.issuperset(parents)
            or hashlib.sha256(row["script"].encode()).hexdigest() != row["script_sha256"]):
        raise ScopeDenied("Use an original analysis_methods ref from this study or provide code.",
                          details={"field": "reuse_code_from"})
    derived_handoff.require_origins(conn, run_id, [ref], recipient=thread_id)
    if len(inputs) != len(parents):
        raise SchemaInvalid("Rebind the original number of inputs in order.", details={"field": "inputs"})
    return row["script"]


def scope_refs(conn, run_id: str, scope: str, *, through_event: int | None = None) -> list[str]:
    """Return all derived_transform artifact_refs created within ``scope`` (and released to Lead when scope=='run').

    When ``through_event`` is provided, enforces BOTH artifact publication event ``<= through_event``
    AND (for module-scoped transforms read by Lead) module report release visibility via
    ``v62_reports.released_rows(conn, run_id, through_event)`` (preserving L0 consultation inline delivery).
    """
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_derived_transforms'"
    ).fetchone():
        return []
    has_events = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone())
    pub_clause = (
        " AND EXISTS (SELECT 1 FROM events e WHERE e.run_id=t.run_id AND e.kind='artifact.published' "
        "AND e.subject_id=t.artifact_ref AND e.event_id<=?)"
        if (through_event is not None and has_events)
        else ""
    )
    if scope == "run":
        released_scopes = set()
        has_reports = bool(
            conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v62_module_reports'").fetchone()
        )
        if has_reports:
            from . import v62_reports
            cursor = int(through_event) if through_event is not None else None
            released_mids = {r["module_instance_id"] for r in v62_reports.released_rows(conn, run_id, cursor)}
            if released_mids:
                placeholders = ",".join("?" for _ in released_mids)
                released_scopes = {
                    r[0]
                    for r in conn.execute(
                        f"SELECT scope FROM v62_modules WHERE run_id=? AND module_instance_id IN ({placeholders})",
                        (run_id, *sorted(released_mids)),
                    ).fetchall()
                }
        params: list[Any] = [run_id]
        if pub_clause:
            params.append(int(through_event))
        rows = conn.execute(
            f"SELECT DISTINCT t.artifact_ref, t.scope FROM p0_derived_transforms t "
            f"WHERE t.run_id=?{pub_clause} ORDER BY t.rowid",
            params,
        ).fetchall()
        return [r[0] for r in rows if r[1] == "run" or r[1] in released_scopes]
    else:
        params = [run_id, scope]
        if pub_clause:
            params.append(int(through_event))
        rows = conn.execute(
            f"SELECT t.artifact_ref FROM p0_derived_transforms t WHERE t.run_id=? AND t.scope=?{pub_clause} ORDER BY t.rowid",
            params,
        ).fetchall()
    return [row[0] for row in rows]


def transform_record(conn, run_id: str, artifact_ref: str) -> dict[str, Any] | None:
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_derived_transforms'"
    ).fetchone():
        return None
    row = conn.execute(
        "SELECT * FROM p0_derived_transforms WHERE run_id=? AND artifact_ref=? LIMIT 1",
        (run_id, artifact_ref),
    ).fetchone()
    if row is None:
        return None
    rec = dict(row)
    rec["parent_artifact_refs"] = json.loads(rec.pop("parent_refs_json"))
    rec["parent_sha256s"] = json.loads(rec.pop("parent_sha256s_json"))
    return rec


def is_derived_transform(conn, run_id: str, artifact_ref: str) -> bool:
    if transform_record(conn, run_id, artifact_ref) is not None:
        return True
    row = conn.execute(
        "SELECT kind FROM artifacts WHERE run_id=? AND artifact_ref=?",
        (run_id, artifact_ref),
    ).fetchone()
    return bool(row and row["kind"] == ARTIFACT_KIND)


def _gx_struct_math_dir() -> str:
    cand = config.HARNESS_ROOT / "gx_libs"
    if (cand / "gx_struct_math").is_dir():
        return str(cand.resolve())
    return ""


_REQUIRED_OPERATOR_FIELDS: dict[str, tuple[str, ...]] = {
    "receptor_aligned_ligand_rmsd": ("ligand_rmsd_angstrom",),
    "check_chirality": ("verdict", "inverted_centers"),
    "check_specified_closure": ("verdict",),
    "check_clashes_and_hotspots": ("cross_interface_severe_clash_count",),
    "check_receptor_conservation": ("conserved", "mutation_count"),
}


def _reject_nonstandard_json_constant(token: str) -> Any:
    raise ValueError(f"Non-standard JSON numeric constant {token!r} (NaN/Infinity) is forbidden")


def _assert_finite_json_numbers(obj: Any, path: str = "$") -> None:
    """Reject any non-finite float (e.g. overflow 1e400 -> inf or NaN) while preserving strings and nulls."""
    if isinstance(obj, bool) or obj is None or isinstance(obj, str):
        return
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise SchemaInvalid(
                f"Non-finite numeric value {obj!r} at {path} is forbidden in formal JSON output",
                details={"reason": "non_finite_numeric_value", "path": path, "value": str(obj)},
            )
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            _assert_finite_json_numbers(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _assert_finite_json_numbers(item, f"{path}[{idx}]")


def _parse_strict_json(text: str, *, context: str) -> Any:
    try:
        parsed = json.loads(text, parse_constant=_reject_nonstandard_json_constant)
    except ValueError as exc:
        raise SchemaInvalid(
            f"{context} is not valid strict JSON: {exc}",
            details={"reason": "transform_invalid_json", "field": "output_filename"},
        ) from exc
    _assert_finite_json_numbers(parsed)
    return parsed


def _verify_formal_metric_submission(
    *,
    submission_meta: dict[str, Any] | None,
    parsed_output: Any,
    staged_paths_by_ref: dict[str, Path],
    parent_sha256s: dict[str, str],
) -> dict[str, Any] | None:
    """Validate and independently recompute a formal metric submission via `gx_struct_math`.

    Checks input SHA, reference SHA, entity/atom mapping, operator_version, and exact agreement
    between claimed values and independent recomputation; refuses any tampered or mismatched value.
    """
    envelope: dict[str, Any] | None = None
    claimed_result: dict[str, Any] | None = None
    if isinstance(parsed_output, dict) and parsed_output.get("schema") == FORMAL_METRIC_SCHEMA:
        envelope = dict(parsed_output)
        if isinstance(submission_meta, dict):
            for k, v in submission_meta.items():
                envelope.setdefault(k, v)
        claimed_result = parsed_output.get("result") if isinstance(parsed_output.get("result"), dict) else None
    elif isinstance(submission_meta, dict):
        envelope = dict(submission_meta)
        if isinstance(parsed_output, dict):
            claimed_result = (
                parsed_output.get("result")
                if isinstance(parsed_output.get("result"), dict)
                else parsed_output
            )
    if envelope is None:
        return None
    if _sm is None:
        raise SchemaInvalid(
            "gx_struct_math is unavailable for formal metric verification",
            details={"reason": "formal_metric_library_unavailable"},
        )

    op_name = str(envelope.get("operator_name") or "").strip()
    op_ver = str(envelope.get("operator_version") or "").strip()
    if op_name not in _sm.REGISTERED_OPERATORS:
        raise SchemaInvalid(
            f"Unregistered formal metric operator {op_name!r}; allowed: {sorted(_sm.REGISTERED_OPERATORS)}",
            details={"reason": "formal_metric_unknown_operator", "operator_name": op_name},
        )
    if op_ver != _sm.OPERATOR_VERSION:
        raise SchemaInvalid(
            f"Formal metric operator_version mismatch: got {op_ver!r}, expected {_sm.OPERATOR_VERSION!r}",
            details={"reason": "formal_metric_operator_version_mismatch", "expected": _sm.OPERATOR_VERSION, "got": op_ver},
        )

    in_ref = str(envelope.get("input_ref") or "").strip()
    if not in_ref or in_ref not in staged_paths_by_ref:
        raise SchemaInvalid(
            f"Formal metric submission input_ref {in_ref!r} must be one of the transform's bound input artifacts",
            details={"reason": "formal_metric_missing_input_ref", "input_ref": in_ref},
        )
    actual_in_sha = parent_sha256s[in_ref]
    claimed_in_sha = envelope.get("input_sha256")
    if claimed_in_sha is not None and str(claimed_in_sha) != actual_in_sha:
        raise SchemaInvalid(
            "Formal metric submission input_sha256 does not match the bound immutable artifact",
            details={"reason": "formal_metric_input_sha_mismatch", "expected": actual_in_sha, "got": claimed_in_sha},
        )

    ref_ref = str(envelope.get("reference_ref") or "").strip() or None
    actual_ref_sha: str | None = None
    ref_path_str: str | None = None
    if ref_ref is not None:
        if ref_ref not in staged_paths_by_ref:
            raise SchemaInvalid(
                f"Formal metric submission reference_ref {ref_ref!r} must be one of the transform's bound input artifacts",
                details={"reason": "formal_metric_missing_reference_ref", "reference_ref": ref_ref},
            )
        actual_ref_sha = parent_sha256s[ref_ref]
        ref_path_str = str(staged_paths_by_ref[ref_ref])
        claimed_ref_sha = envelope.get("reference_sha256")
        if claimed_ref_sha is not None and str(claimed_ref_sha) != actual_ref_sha:
            raise SchemaInvalid(
                "Formal metric submission reference_sha256 does not match the bound immutable artifact",
                details={"reason": "formal_metric_reference_sha_mismatch", "expected": actual_ref_sha, "got": claimed_ref_sha},
            )

    params = dict(envelope.get("params") or {})
    if isinstance(envelope.get("entity_mapping"), dict):
        params.update(envelope["entity_mapping"])
    if isinstance(envelope.get("atom_mapping"), dict):
        params.update(envelope["atom_mapping"])

    if claimed_result is None or not claimed_result:
        raise SchemaInvalid(
            "Formal metric submission output JSON must contain a non-empty `result` object to verify",
            details={"reason": "formal_metric_missing_claimed_result"},
        )

    # Independent authoritative recomputation on the exact immutable staged input files
    op_fn = _sm.REGISTERED_OPERATORS[op_name]
    try:
        recomputed = op_fn(str(staged_paths_by_ref[in_ref]), ref_path_str, params)
    except Exception as exc:
        raise SchemaInvalid(
            f"Formal metric independent recomputation failed for {op_name}: {exc}",
            details={"reason": "formal_metric_recomputation_error", "operator_name": op_name},
        ) from exc

    # Enforce operator-declared required output fields
    req_fields = _REQUIRED_OPERATOR_FIELDS.get(op_name, ())
    missing_req = [f for f in req_fields if f not in claimed_result]
    if missing_req:
        raise SchemaInvalid(
            f"Formal metric submission for {op_name} is missing required output field(s): {missing_req}",
            details={"reason": "formal_metric_missing_required_fields", "operator_name": op_name, "missing": missing_req},
        )

    mismatches: list[dict[str, Any]] = []
    verified_fields: list[str] = []
    for k, claimed_val in claimed_result.items():
        if k not in recomputed:
            continue
        truth_val = recomputed[k]
        if isinstance(claimed_val, float) and not math.isfinite(claimed_val):
            raise SchemaInvalid(
                f"Formal metric submission field {k!r} contains non-finite value {claimed_val!r}",
                details={"reason": "formal_metric_non_finite_value", "field": k, "operator_name": op_name},
            )
        if isinstance(truth_val, float) and not math.isfinite(truth_val):
            raise SchemaInvalid(
                f"Formal metric recomputation field {k!r} produced non-finite value {truth_val!r}",
                details={"reason": "formal_metric_non_finite_recomputation", "field": k, "operator_name": op_name},
            )
        if isinstance(truth_val, bool) or isinstance(claimed_val, bool):
            if claimed_val is not truth_val:
                mismatches.append({"field": k, "claimed": claimed_val, "recomputed": truth_val})
            else:
                verified_fields.append(k)
        elif isinstance(truth_val, (int, float)) and isinstance(claimed_val, (int, float)):
            if abs(float(claimed_val) - float(truth_val)) > 1e-6:
                mismatches.append({"field": k, "claimed": claimed_val, "recomputed": truth_val})
            else:
                verified_fields.append(k)
        elif isinstance(truth_val, (str, type(None))):
            if claimed_val != truth_val:
                mismatches.append({"field": k, "claimed": claimed_val, "recomputed": truth_val})
            else:
                verified_fields.append(k)
        elif isinstance(truth_val, (int, float)) and claimed_val is None:
            mismatches.append({"field": k, "claimed": None, "recomputed": truth_val})
        elif isinstance(truth_val, (int, float)) or isinstance(claimed_val, (int, float)):
            mismatches.append({"field": k, "claimed": claimed_val, "recomputed": truth_val})

    if not verified_fields:
        raise SchemaInvalid(
            "Formal metric submission claimed result contains zero verifiable fields from the registered operator",
            details={"reason": "formal_metric_no_verifiable_fields", "operator_name": op_name},
        )
    if mismatches:
        raise SchemaInvalid(
            f"Formal metric submission tampered or mismatched independent recomputation ({len(mismatches)} field(s))",
            details={
                "reason": "formal_metric_recomputation_mismatch",
                "operator_name": op_name,
                "operator_version": _sm.OPERATOR_VERSION,
                "mismatches": mismatches,
            },
        )

    return {
        "verified": True,
        "operator_name": op_name,
        "operator_version": _sm.OPERATOR_VERSION,
        "input_ref": in_ref,
        "input_sha256": actual_in_sha,
        "reference_ref": ref_ref,
        "reference_sha256": actual_ref_sha,
        "verified_fields": sorted(verified_fields),
        "recomputed_summary": {k: recomputed[k] for k in verified_fields},
    }


def _validate_output_filename(name: str) -> tuple[str, str]:
    if not isinstance(name, str) or not _FILENAME_RE.fullmatch(name) or "/" in name or "\\" in name or ".." in name:
        raise SchemaInvalid(
            "output_filename must be a clean basename without path separators",
            details={"field": "output_filename"},
        )
    ext = Path(name).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise SchemaInvalid(
            f"Unsupported output_filename extension {ext!r}; allowed: {', '.join(sorted(ALLOWED_EXTENSIONS))}",
            details={"field": "output_filename", "allowed_extensions": sorted(ALLOWED_EXTENSIONS)},
        )
    return name, ALLOWED_EXTENSIONS[ext]


def _allowed_input_refs(conn, task, lease_id: str, thread_id: str, turn_id: str, module) -> set[str]:
    from . import v6_claims, v62_modules, v62_sources
    rid, tid, scope = task["run_id"], task["task_id"], task["scope"]
    refs = set(json.loads(task["visible_refs_json"]))
    refs.update(v6_claims.evaluation_refs(conn, rid, tid, lease_id, thread_id, turn_id))
    refs.update(scope_refs(conn, rid, scope))
    if module is not None:
        refs.update(v62_modules.visible_refs(conn, module))
    # Also include any source artifacts delivered on this turn.
    extra_candidates = {
        r[0]
        for r in conn.execute(
            "SELECT subject_id FROM events WHERE run_id=? AND kind IN ('v62.source.extracted','v62.source.reviewed')",
            (rid,),
        )
    }
    if extra_candidates:
        refs.update(v62_sources.decision_citations(conn, task, lease_id, thread_id, turn_id, extra_candidates))
    return refs


def prepare(
    conn,
    *,
    run_id: str,
    task_id: str,
    lease_id: str,
    thread_id: str,
    turn_id: str,
    call_id: str,
    args: dict[str, Any],
    actor_kind: str = "root",
    actor_thread_id: str | None = None,
    actor_turn_id: str | None = None,
    actor_call_id: str | None = None,
) -> dict[str, Any]:
    """Validate authorization and execute the isolated Python transform outside the SQLite writer."""
    if conn.in_transaction:
        raise RuntimeError("Run gx_python_transform outside the SQLite writer")
    failures = schema.validate(args, tool_spec(allow_reuse=True)["inputSchema"])
    if failures:
        raise SchemaInvalid("Invalid arguments to gx_python_transform: " + ", ".join(failures))
    output_filename, inferred_media = _validate_output_filename(args["output_filename"])
    media_type = args.get("media_type") or inferred_media
    if ("code" in args) == ("reuse_code_from" in args) or not (args.get("code") or args.get("reuse_code_from")):
        raise SchemaInvalid("Supply exactly one of code or reuse_code_from.", details={"field": "code"})
    method_ref = args.get("reuse_code_from")
    input_refs = list(args["inputs"])
    op_key = args.get("operation_key")

    from . import v6_decisions
    _, task, _, _, module = v6_decisions._authority(
        conn, run_id=run_id, task_id=task_id, lease_id=lease_id, thread_id=thread_id, turn_id=turn_id
    )
    scope = task["scope"]
    if module is not None:
        grant = json.loads(module["grant_json"])
        if TOOL_NAME not in grant.get("tools", ()):
            raise ScopeDenied("This module's grant does not include gx_python_transform")

    visible = _allowed_input_refs(conn, task, lease_id, thread_id, turn_id, module)
    denied = [ref for ref in input_refs if ref not in visible]
    if denied:
        raise ScopeDenied(
            f"gx_python_transform input artifact(s) outside authorized visibility: {', '.join(denied)}",
            details={"field": "inputs", "denied_refs": denied},
        )

    code = (_reuse_script(conn, task, thread_id, method_ref, input_refs, actor_kind)
            if method_ref else args["code"])
    script_sha = hashlib.sha256(code.encode("utf-8")).hexdigest()
    source = {"reuse_code_from": method_ref} if method_ref else {}

    # Idempotent reuse by operation_key within (run_id, scope)
    if op_key:
        existing = conn.execute(
            """SELECT t.*, json_extract(a.provenance_json,'$.reuse_code_from') AS method_ref
               FROM p0_derived_transforms t JOIN artifacts a ON a.artifact_ref=t.artifact_ref
               WHERE t.run_id=? AND t.scope=? AND t.operation_key=? LIMIT 1""",
            (run_id, scope, op_key),
        ).fetchone()
        if existing is not None:
            if (
                json.loads(existing["parent_refs_json"]) != input_refs
                or existing["method_ref"] != method_ref
                or existing["script_sha256"] != script_sha
                or existing["output_filename"] != output_filename
            ):
                raise IdempotencyConflict(
                    "operation_key was already used for a different gx_python_transform request",
                    details={"operation_key": op_key},
                )
            return {
                "reused": True,
                "result": {
                    "transform_id": existing["transform_id"],
                    "artifact_ref": existing["artifact_ref"],
                    "sha256": existing["artifact_sha256"],
                    "bytes": existing["bytes"],
                    "media_type": existing["media_type"],
                    "output_filename": existing["output_filename"],
                    "artifact_class": ARTIFACT_CLASS,
                    "kind": ARTIFACT_KIND,
                    "parent_artifact_refs": json.loads(existing["parent_refs_json"]),
                    "parent_sha256s": json.loads(existing["parent_sha256s_json"]),
                    "script_sha256": existing["script_sha256"],
                    **source,
                    "reused": True,
                },
            }

    assets = ArtifactService(conn)
    staged_meta = []
    parent_sha256s: dict[str, str] = {}
    raw_inputs: list[tuple[dict[str, Any], bytes]] = []
    for ref in input_refs:
        meta = assets.describe(ref)
        if meta["run_id"] != run_id:
            raise ScopeDenied(f"Artifact {ref} does not belong to run {run_id}")
        data = assets.read_bytes(ref, expected_sha256=meta["sha256"])
        parent_sha256s[ref] = meta["sha256"]
        raw_inputs.append((meta, data))

    with tempfile.TemporaryDirectory(prefix="gx_py_xform_") as tmp_root:
        root = Path(tmp_root)
        root.chmod(0o700)
        in_dir = root / "in"
        out_dir = root / "out"
        home_dir = root / "tmp"
        in_dir.mkdir(mode=0o700)
        out_dir.mkdir(mode=0o700)
        home_dir.mkdir(mode=0o700)

        used_names: set[str] = set()
        for idx, (meta, data) in enumerate(raw_inputs):
            base = Path(meta.get("rel_path") or f"input_{idx}").name
            if not base or base in used_names or "/" in base or ".." in base:
                base = f"{idx}_{base or 'input'}"
            used_names.add(base)
            target = in_dir / base
            target.write_bytes(data)
            target.chmod(0o444)
            staged_meta.append(
                {
                    "artifact_ref": meta["artifact_ref"],
                    "path": str(target),
                    "filename": base,
                    "rel_path": meta.get("rel_path") or base,
                    "media_type": meta.get("media_type") or "",
                    "kind": meta.get("kind") or "",
                    "sha256": meta["sha256"],
                    "bytes": len(data),
                }
            )
        manifest_path = in_dir / "_gx_inputs_manifest.json"
        manifest_path.write_text(json.dumps(staged_meta, indent=2), encoding="utf-8")
        manifest_path.chmod(0o444)

        user_script = root / "_user_transform.py"
        user_script.write_text(code, encoding="utf-8")
        user_script.chmod(0o444)

        runner_script = root / "_runner.py"
        runner_script.write_text(_RUNNER_TEMPLATE, encoding="utf-8")
        runner_script.chmod(0o444)

        expected_out = out_dir / output_filename
        clean_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "HOME": str(home_dir),
            "TMPDIR": str(home_dir),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
            "GX_INPUTS_JSON": str(manifest_path),
            "GX_INPUT_DIR": str(in_dir),
            "GX_OUTPUT_DIR": str(out_dir),
            "GX_OUTPUT_PATH": str(expected_out),
            **({"GX_STRUCT_MATH_DIR": sm_dir} if (sm_dir := _gx_struct_math_dir()) else {}),
        }

        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-B", str(runner_script), str(user_script)],
                cwd=str(root),
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            raise SchemaInvalid(
                f"gx_python_transform timed out after {TIMEOUT_SECONDS}s",
                details={"reason": "transform_timeout", "timeout_seconds": TIMEOUT_SECONDS},
            ) from exc

        stdout = (proc.stdout or "")[:MAX_STDIO_CHARS]
        stderr = (proc.stderr or "")[:MAX_STDIO_CHARS]
        if proc.returncode != 0:
            raise SchemaInvalid(
                f"gx_python_transform script exited with status {proc.returncode}: {(stderr or stdout).strip()[:500]}",
                details={
                    "reason": "transform_script_failed",
                    "returncode": proc.returncode,
                    "stderr_excerpt": stderr[:1000],
                    "stdout_excerpt": stdout[:1000],
                },
            )

        if not expected_out.exists():
            produced = sorted(p.name for p in out_dir.iterdir() if p.is_file())
            raise SchemaInvalid(
                f"gx_python_transform did not write OUTPUT_PATH ({output_filename})",
                details={"reason": "transform_output_missing", "expected": output_filename, "found": produced[:10]},
            )
        if expected_out.is_symlink() or expected_out.resolve().parent != out_dir.resolve() or not expected_out.is_file():
            raise SchemaInvalid(
                "gx_python_transform output must be a regular file inside OUTPUT_DIR",
                details={"reason": "transform_output_invalid_path"},
            )
        out_bytes = expected_out.read_bytes()
        if not out_bytes:
            raise SchemaInvalid("gx_python_transform produced an empty output file", details={"reason": "transform_output_empty"})
        if len(out_bytes) > MAX_OUTPUT_BYTES:
            raise SchemaInvalid(
                f"gx_python_transform output exceeds {MAX_OUTPUT_BYTES} byte limit ({len(out_bytes)} bytes)",
                details={"reason": "transform_output_too_large", "bytes": len(out_bytes), "limit_bytes": MAX_OUTPUT_BYTES},
            )
        if credentials_in(expected_out):
            raise ScopeDenied(
                "gx_python_transform output appears to contain credential material and was refused",
                details={"reason": "transform_credential_refused"},
            )
        # Validate JSON outputs strictly (RFC 8259: reject NaN/Infinity/-Infinity & float overflow,
        # while preserving quoted string literals like "NaN" and schema-allowed null).
        ext = Path(output_filename).suffix.lower()
        parsed_json_out: Any = None
        if ext == ".json":
            try:
                decoded = out_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise SchemaInvalid(
                    f"gx_python_transform output {output_filename} is not valid UTF-8 JSON: {exc}",
                    details={"reason": "transform_invalid_json", "field": "output_filename"},
                ) from exc
            parsed_json_out = _parse_strict_json(decoded, context=f"gx_python_transform output {output_filename}")
        elif ext == ".jsonl":
            try:
                decoded = out_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise SchemaInvalid(
                    f"gx_python_transform output {output_filename} is not valid UTF-8 JSONL: {exc}",
                    details={"reason": "transform_invalid_jsonl", "field": "output_filename"},
                ) from exc
            for lineno, line in enumerate(decoded.splitlines(), 1):
                if line.strip():
                    try:
                        _parse_strict_json(line, context=f"gx_python_transform output {output_filename} line {lineno}")
                    except SchemaInvalid as exc:
                        if exc.details.get("reason") == "transform_invalid_json":
                            raise SchemaInvalid(
                                exc.message,
                                details={**exc.details, "reason": "transform_invalid_jsonl", "line": lineno},
                            ) from exc
                        raise

        # Formal-metric independent recomputation & tamper rejection (strictly OUTSIDE SQLite write tx!)
        staged_paths_by_ref = {item["artifact_ref"]: Path(item["path"]) for item in staged_meta}
        formal_verification = _verify_formal_metric_submission(
            submission_meta=args.get("formal_metric_submission"),
            parsed_output=parsed_json_out,
            staged_paths_by_ref=staged_paths_by_ref,
            parent_sha256s=parent_sha256s,
        )

    return {
        "reused": False,
        "run_id": run_id,
        "scope": scope,
        "task_id": task_id,
        "lease_id": lease_id,
        "thread_id": thread_id,
        "turn_id": turn_id,
        "call_id": call_id,
        "actor_kind": actor_kind,
        "actor_thread_id": actor_thread_id or thread_id,
        "actor_turn_id": actor_turn_id or turn_id,
        "actor_call_id": actor_call_id or call_id,
        "module_instance_id": module["module_instance_id"] if module is not None else None,
        "operation_key": op_key,
        "output_filename": output_filename,
        "media_type": media_type,
        "description": args.get("description") or "",
        "parent_artifact_refs": input_refs,
        "parent_sha256s": parent_sha256s,
        "script_sha256": script_sha,
        **source,
        "data": out_bytes,
        "sha256": hashlib.sha256(out_bytes).hexdigest(),
        "stdout_excerpt": stdout[:1000],
        "formal_metric_verification": formal_verification,
    }


def commit(conn, prepared: dict[str, Any]) -> dict[str, Any]:
    """Persist the derived_transform artifact and provenance inside the native receipt transaction."""
    if prepared.get("reused"):
        return prepared["result"]
    run_id = prepared["run_id"]
    scope = prepared["scope"]
    actor_kind = prepared.get("actor_kind") or "root"
    eff_thread = prepared.get("actor_thread_id") or prepared["thread_id"]
    eff_turn = prepared.get("actor_turn_id") or prepared["turn_id"]
    eff_call = prepared.get("actor_call_id") or prepared["call_id"]
    transform_id = "xform_" + ids.sha256_of_obj([
        run_id, scope, eff_thread, eff_turn, eff_call,
    ])[:24]
    source = {}
    if ref := prepared.get("reuse_code_from"):
        from . import derived_handoff
        derived_handoff.require_origins(conn, run_id, [ref], recipient=eff_thread)
        source["reuse_code_from"] = ref
    provenance = {
        "artifact_class": ARTIFACT_CLASS,
        "tool": TOOL_NAME,
        "transform_id": transform_id,
        "scope": scope,
        "task_id": prepared["task_id"],
        "actor_kind": actor_kind,
        "thread_id": eff_thread,
        "turn_id": eff_turn,
        "call_id": eff_call,
        **({"parent_thread_id": prepared["thread_id"], "parent_turn_id": prepared["turn_id"]}
           if actor_kind == "native_subagent" else {}),
        "parent_artifact_refs": prepared["parent_artifact_refs"],
        "parent_sha256s": prepared["parent_sha256s"],
        "script_sha256": prepared["script_sha256"],
        **source,
        "output_filename": prepared["output_filename"],
        **({"description": prepared["description"]} if prepared["description"] else {}),
        **({"formal_metric_verification": prepared["formal_metric_verification"]}
           if prepared.get("formal_metric_verification") else {}),
    }
    assets = ArtifactService(conn)
    art = assets.publish_bytes(
        namespace=f"{run_id}/transforms",
        rel_path=f"{transform_id}/{prepared['output_filename']}",
        kind=ARTIFACT_KIND,
        data=prepared["data"],
        expected_sha256=prepared["sha256"],
        media_type=prepared["media_type"],
        run_id=run_id,
        task_id=prepared["task_id"],
        origin="BACKEND",
        actor=eff_thread,
        provenance=provenance,
        evidence_origin={"kind": "DERIVED_SAME_SOURCE", "activity_id": transform_id,
                         "parents": prepared["parent_artifact_refs"]},
    )
    assets.discard_on_rollback(art)
    now = clock.now_iso()
    conn.execute(
        """INSERT INTO p0_derived_transforms(
            transform_id, run_id, scope, task_id, thread_id, turn_id, call_id, operation_key,
            artifact_ref, artifact_sha256, parent_refs_json, parent_sha256s_json, script_sha256,
            output_filename, media_type, bytes, created_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            transform_id,
            run_id,
            scope,
            prepared["task_id"],
            eff_thread,
            eff_turn,
            eff_call,
            prepared["operation_key"],
            art.artifact_ref,
            art.sha256,
            ids.canonical_json(prepared["parent_artifact_refs"]),
            ids.canonical_json(prepared["parent_sha256s"]),
            prepared["script_sha256"],
            prepared["output_filename"],
            prepared["media_type"],
            len(prepared["data"]),
            now,
        ),
    )
    event_payload = {
        "transform_id": transform_id,
        "scope": scope,
        "task_id": prepared["task_id"],
        "actor_kind": actor_kind,
        "thread_id": eff_thread,
        **({"parent_thread_id": prepared["thread_id"]} if actor_kind == "native_subagent" else {}),
        "artifact_ref": art.artifact_ref,
        "sha256": art.sha256,
        "artifact_class": ARTIFACT_CLASS,
        "kind": ARTIFACT_KIND,
        "output_filename": prepared["output_filename"],
        "media_type": prepared["media_type"],
        "bytes": len(prepared["data"]),
        "parent_artifact_refs": prepared["parent_artifact_refs"],
        "parent_sha256s": prepared["parent_sha256s"],
        "script_sha256": prepared["script_sha256"],
        **source,
        **({"formal_metric_verification": prepared["formal_metric_verification"]}
           if prepared.get("formal_metric_verification") else {}),
    }
    event_id = store.append_event(
        conn,
        run_id=run_id,
        kind=EVENT_COMPLETED,
        actor=eff_thread,
        subject_kind="artifact",
        subject_id=art.artifact_ref,
        evidence_level="EXECUTION_OBSERVED",
        payload=event_payload,
    )
    result = {
        "transform_id": transform_id,
        "event_id": event_id,
        "actor_kind": actor_kind,
        "thread_id": eff_thread,
        **({"parent_thread_id": prepared["thread_id"]} if actor_kind == "native_subagent" else {}),
        "artifact_ref": art.artifact_ref,
        "sha256": art.sha256,
        "bytes": len(prepared["data"]),
        "media_type": prepared["media_type"],
        "output_filename": prepared["output_filename"],
        "artifact_class": ARTIFACT_CLASS,
        "kind": ARTIFACT_KIND,
        "parent_artifact_refs": prepared["parent_artifact_refs"],
        "parent_sha256s": prepared["parent_sha256s"],
        "script_sha256": prepared["script_sha256"],
        **source,
        **({"formal_metric_verification": prepared["formal_metric_verification"]}
           if prepared.get("formal_metric_verification") else {}),
        **({"stdout_excerpt": prepared["stdout_excerpt"]} if prepared["stdout_excerpt"] else {}),
    }
    if prepared["module_instance_id"]:
        op_key = prepared["operation_key"] or transform_id
        pins = {**prepared["parent_sha256s"], art.artifact_ref: art.sha256}
        store.append_event(
            conn,
            run_id=run_id,
            kind="v62.module.tool_completed",
            actor=eff_thread,
            subject_kind="module",
            subject_id=prepared["module_instance_id"],
            evidence_level="EXECUTION_OBSERVED",
            payload={
                "tool": TOOL_NAME,
                "scope": scope,
                "actor_kind": actor_kind,
                "module_instance_id": prepared["module_instance_id"],
                "operation_key": op_key,
                "task_id": prepared["task_id"],
                "lease_id": prepared["lease_id"],
                "thread_id": eff_thread,
                "turn_id": eff_turn,
                "call_id": eff_call,
                **({"parent_thread_id": prepared["thread_id"]} if actor_kind == "native_subagent" else {}),
                "artifact_refs": [art.artifact_ref],
                "source_refs": prepared["parent_artifact_refs"],
                "source_sha256": art.sha256,
                "artifact_sha256": pins,
                "result_sha256": ids.sha256_of_obj(result),
                "transform_id": transform_id,
            },
        )
    return result
