"""General auditable data-transformation tool (gx_python_transform).

Allows the Run Lead and authorized sub-seats to transform visible artifacts with short Python
inside an isolated unprivileged working directory (no nested namespaces/unshare/bwrap),
returning a new persisted artifact_ref, SHA-256, and full parent provenance in the same turn.
Outputs are permanently marked ``derived_transform`` and can never satisfy prediction-evidence
ports that require a real scientific model Job output.
"""
from __future__ import annotations

import ast
from fractions import Fraction
import hashlib
import importlib.metadata as _im
import importlib.util as _iu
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
from ..capabilities import contract as capability_contract
from ..domain import clock, ids
from ..errors import IdempotencyConflict, SchemaInvalid, ScopeDenied
from ..persistence import store

TOOL_NAME = "gx_python_transform"
ARTIFACT_KIND = "derived_transform"
ARTIFACT_CLASS = "derived_transform"
FORMAL_METRIC_SCHEMA = "gx.formal_metric_submission/1"
DOMAIN_PACK_SCHEMA = "gx.domain_pack/1"
EVENT_COMPLETED = "v625.transform.completed"

TIMEOUT_SECONDS = 60
MAX_OUTPUT_BYTES = 16 * 1024 * 1024  # 16 MiB
MAX_CODE_CHARS = 32_768
MAX_INPUT_COUNT = 32
MAX_STDIO_CHARS = 4096


def _head_tail_excerpt(text: str, limit: int) -> str:
    """Keep opening context and trailing exception lines within ``limit`` characters."""
    if len(text) <= limit:
        return text
    marker = "\n...\n"
    if limit <= len(marker) + 2:
        return text[-limit:]
    avail = limit - len(marker)
    head_len = min(avail // 3, 200)
    tail_len = avail - head_len
    return f"{text[:head_len]}{marker}{text[-tail_len:]}"

_ROLE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")
_MODULE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")
_REGISTERED_FORMAL_PROVIDERS: dict[str, dict[str, Any]] = {}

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

_domain_dirs = os.environ.get("GX_DOMAIN_LIB_DIRS", "").strip()
if _domain_dirs:
    # Expose ONLY host-approved read-only domain library directories (`gx_libs`), NEVER `gx_core`.
    for _dir in reversed(_domain_dirs.split(os.pathsep)):
        _dir = _dir.strip()
        if _dir and os.path.isdir(_dir) and _dir not in sys.path:
            sys.path.insert(0, _dir)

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

_input_by_role = {}
_input_path_by_role = {}
_roles_path = os.environ.get("GX_INPUT_ROLES_JSON", "").strip()
if _roles_path and os.path.isfile(_roles_path):
    with open(_roles_path, "r", encoding="utf-8") as _rfh:
        _role_map = json.load(_rfh)
    for _role, _spec in _role_map.items():
        _idx = _spec["index"]
        if 0 <= _idx < len(_inputs):
            _input_by_role[_role] = _inputs[_idx]
            _input_path_by_role[_role] = _inputs[_idx]["path"]

_code_path = sys.argv[1]
with open(_code_path, "r", encoding="utf-8") as _cfh:
    _user_code = _cfh.read()

_ns = {
    "__name__": "__main__",
    "__file__": _code_path,
    "INPUTS": _inputs,
    "INPUT_MAP": _input_map,
    "INPUT_BY_NAME": _input_by_name,
    "INPUT_BY_ROLE": _input_by_role,
    "INPUT_PATH_BY_ROLE": _input_path_by_role,
    "INPUT_DIR": os.environ["GX_INPUT_DIR"],
    "OUTPUT_DIR": os.environ["GX_OUTPUT_DIR"],
    "OUTPUT_PATH": os.environ["GX_OUTPUT_PATH"],
}
exec(compile(_user_code, "<gx_python_transform>", "exec"), _ns, _ns)
'''


_WAIT_HINT = (
    "For slow scripts, avoid short yields or 1s wait loops: do independent work first or wait 30-60s "
    "(returns immediately when done; never re-run on wait timeout)."
)
_SAME_CELL_READ_HINT = (
    "If you intend to inspect a small output immediately, you may call gx_read_artifact on the returned "
    "artifact_ref in the same exec cell (stop on failure; index large outputs first)."
)
_REUSE_DESC_WITH_READ = (
    "Prior direct transform ref in this scope (same task or accepted). Readable via gx_read_artifact "
    "if inputs are unchanged; pass input_roles or slot_0/slot_1 when rebinding same-type tables."
)
_REUSE_DESC_NO_READ = (
    "Prior direct transform ref in this scope (same task or accepted). Bind inputs in slot order or via input_roles/slot_0..N."
)


def project_tool_spec_for_menu(spec: dict[str, Any], *, can_read_artifacts: bool) -> dict[str, Any]:
    """Project gx_python_transform wording strictly from the final delivered tool menu."""
    if not isinstance(spec, dict) or spec.get("name") != TOOL_NAME:
        return spec
    out = dict(spec)
    desc = str(out.get("description") or "")
    if can_read_artifacts:
        if _SAME_CELL_READ_HINT not in desc:
            out["description"] = (desc + " " + _SAME_CELL_READ_HINT).strip()
    else:
        out["description"] = desc.replace(" " + _SAME_CELL_READ_HINT, "").replace(_SAME_CELL_READ_HINT, "").strip()
        schema_obj = out.get("inputSchema")
        if isinstance(schema_obj, dict) and isinstance(schema_obj.get("properties"), dict):
            props = dict(schema_obj["properties"])
            reuse_prop = props.get("reuse_code_from")
            if isinstance(reuse_prop, dict) and "gx_read_artifact" in str(reuse_prop.get("description") or ""):
                props["reuse_code_from"] = {**reuse_prop, "description": _REUSE_DESC_NO_READ}
                out["inputSchema"] = {**schema_obj, "properties": props}
    return out


def tool_spec(*, allow_reuse=False, allow_draft_ref=False) -> dict[str, Any]:
    spec = {
        "type": "function",
        "name": TOOL_NAME,
        "description": (
            f"Run offline Python on visible read-only copies (60s, 16 MiB). Write OUTPUT_PATH. {_WAIT_HINT} "
            "Use INPUTS[i]['path'] or INPUT_PATH_BY_ROLE[role] (each input has index, artifact_ref, path, filename, "
            "media_type, kind, sha256, optional object_type); also INPUT_MAP, INPUT_BY_NAME, INPUT_BY_ROLE, "
            "INPUT_DIR, OUTPUT_DIR and mounted domain libraries. Returns derived_transform artifact_ref, sha256 "
            "and provenance (not prediction evidence); registered formal metrics are recomputed."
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
                "input_roles": {
                    "type": "object",
                    "description": (
                        "Optional mapping of named input roles to 0-based index in inputs or exact artifact_ref in inputs. "
                        "Two distinct roles may point to the same physical artifact_ref."
                    ),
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
                "output_object_type": {
                    "type": "string",
                    "minLength": 5,
                    "maxLength": 128,
                    "description": (
                        "Optional semantic object_type '<namespace>.<name>/<major>' tag on the derived_transform output. "
                        "Never elevates derived_transform into prediction Job evidence."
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
                        "Optional formal metric verification envelope naming a registered domain-pack "
                        "operator, operator_version, input_ref, optional reference_ref, params, and entity/atom mapping."
                    ),
                },
            },
        },
    }
    if allow_reuse:
        spec["description"] += " Use code XOR reuse_code_from (same task or accepted in scope). GX keeps the script."
        spec["inputSchema"]["required"].remove("code")
        spec["inputSchema"]["properties"]["reuse_code_from"] = {
            "type": "string", "minLength": 1,
            "description": _REUSE_DESC_WITH_READ,
        }
    if allow_draft_ref:
        spec["inputSchema"]["required"] = [r for r in spec["inputSchema"]["required"] if r != "code"]
        spec["inputSchema"]["properties"]["draft_ref"] = {"type": "string", "minLength": 1, "description": "Granted draft_id from gx_task_context.project_drafts (code XOR reuse_code_from XOR draft_ref)."}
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


def _module_accepted_authored(conn, run_id, goal_version, scope, ref):
    """Resolve accepted direct Module Lead code committed within the same module instance scope."""
    return conn.execute("""
        SELECT t.artifact_ref, t.output_filename, t.parent_refs_json, t.script_sha256,
               a.provenance_json, json_extract(n.request_json,'$.arguments.code') AS script
        FROM p0_derived_transforms t
        JOIN v6_decision_tasks d ON d.run_id=t.run_id AND d.task_id=t.task_id AND d.scope=t.scope
        JOIN tasks w ON w.task_id=d.task_id AND w.status='ACCEPTED'
        JOIN p0_v6_native_calls n USING(thread_id,turn_id,call_id)
        JOIN p0_root_calls c USING(thread_id,turn_id,call_id)
        JOIN artifacts a ON a.run_id=t.run_id AND a.task_id=t.task_id AND a.artifact_ref=t.artifact_ref
        WHERE t.run_id=:run AND d.goal_version=:version AND t.scope=:scope AND t.artifact_ref=:ref
          AND a.published=1 AND a.kind=:kind AND a.sha256=t.artifact_sha256
          AND json_extract(a.provenance_json,'$.pi_private_branch') IS NULL
          AND json_extract(a.provenance_json,'$.actor_kind')='root'
          AND json_extract(a.provenance_json,'$.script_sha256')=t.script_sha256
          AND json_extract(n.request_json,'$.tool')=:tool
          AND json_type(n.request_json,'$.arguments.code')='text'
          AND json_extract(c.result_json,'$.actor_kind')='root'
          AND json_extract(c.result_json,'$.artifact_ref')=t.artifact_ref
          AND json_extract(c.result_json,'$.script_sha256')=t.script_sha256
        ORDER BY t.rowid DESC LIMIT 1""",
        dict(run=run_id, version=goal_version, scope=scope, ref=ref, kind=ARTIFACT_KIND, tool=TOOL_NAME))


def _same_task_owned_script(conn, identity, ref):
    """Resolve a direct gx_python_transform committed earlier in the SAME active task by this root."""
    from . import derived_handoff
    owned = derived_handoff.owned_transform(conn, identity, ref)
    if not owned:
        return None
    return conn.execute("""
        SELECT t.artifact_ref, t.output_filename, t.parent_refs_json, t.script_sha256,
               a.provenance_json, json_extract(n.request_json,'$.arguments.code') AS script
        FROM p0_derived_transforms t
        JOIN p0_v6_native_calls n USING(thread_id,turn_id,call_id)
        JOIN p0_root_calls c USING(thread_id,turn_id,call_id)
        JOIN artifacts a ON a.run_id=t.run_id AND a.task_id=t.task_id AND a.artifact_ref=t.artifact_ref
        WHERE t.run_id=:run AND t.task_id=:task AND t.scope=:scope AND t.thread_id=:thread
          AND t.artifact_ref=:ref AND a.published=1 AND a.kind=:kind AND a.sha256=t.artifact_sha256
          AND json_extract(a.provenance_json,'$.pi_private_branch') IS NULL
          AND json_extract(a.provenance_json,'$.actor_kind')='root'
          AND json_extract(a.provenance_json,'$.script_sha256')=t.script_sha256
          AND json_extract(n.request_json,'$.tool')=:tool
          AND json_type(n.request_json,'$.arguments.code')='text'
          AND json_extract(c.result_json,'$.actor_kind')='root'
          AND json_extract(c.result_json,'$.artifact_ref')=t.artifact_ref
          AND json_extract(c.result_json,'$.script_sha256')=t.script_sha256
        ORDER BY t.rowid DESC LIMIT 1""",
        dict(run=identity["run_id"], task=identity["task_id"], scope=identity["scope"],
             thread=identity["thread_id"], ref=ref, kind=ARTIFACT_KIND, tool=TOOL_NAME)).fetchone()


def _effective_artifact_sig(assets: ArtifactService, ref: str, object_types: dict[str, str]) -> dict[str, Any]:
    meta = assets.describe(ref)
    dmeta = assets.display_metadata(ref)
    mt = meta.get("media_type") or dmeta.get("media_type") or ""
    if not mt and dmeta.get("logical_name"):
        import mimetypes
        mt = mimetypes.guess_type(dmeta["logical_name"])[0] or ""
    return {
        "ref": ref,
        "kind": meta.get("kind") or "",
        "media_type": str(mt).lower(),
        "object_type": object_types.get(ref),
        "example_filename": dmeta.get("logical_name") or "",
    }


def _sigs_compatible(orig_sig: dict[str, Any], cand_sig: dict[str, Any], *, allow_untyped_rebind: bool = False) -> bool:
    orig_ot = orig_sig.get("object_type")
    cand_ot = cand_sig.get("object_type")
    if orig_ot is not None:
        if cand_ot is None:
            if not allow_untyped_rebind:
                return False
        elif cand_ot != orig_ot:
            return False
    orig_mt = str(orig_sig.get("media_type") or "").lower()
    cand_mt = str(cand_sig.get("media_type") or "").lower()
    if orig_mt and cand_mt and orig_mt != cand_mt:
        return False
    return True


def _find_compatible_bijections(adj: list[list[int]], *, limit: int = 2) -> list[tuple[int, ...]]:
    """Return up to `limit` complete slot->candidate bijections (each a tuple of candidate indices)."""
    n = len(adj)
    if n == 0:
        return [()]
    if any(not row for row in adj):
        return []
    used = [False] * n
    assign = [-1] * n
    solutions: list[tuple[int, ...]] = []

    def dfs(i: int) -> None:
        if len(solutions) >= limit:
            return
        if i == n:
            solutions.append(tuple(assign))
            return
        for j in adj[i]:
            if not used[j]:
                used[j] = True
                assign[i] = j
                dfs(i + 1)
                used[j] = False
                if len(solutions) >= limit:
                    return

    dfs(0)
    return solutions


def _count_compatible_bijections(orig_sigs: list[dict[str, Any]], cand_sigs: list[dict[str, Any]], *, limit: int = 2) -> int:
    n = len(orig_sigs)
    if n != len(cand_sigs):
        return 0
    adj = [[j for j in range(n) if _sigs_compatible(orig_sigs[i], cand_sigs[j])] for i in range(n)]
    return len(_find_compatible_bijections(adj, limit=limit))


def _undetermined_unpinned_indices(adj: list[list[int]], base_sol: tuple[int, ...]) -> list[int]:
    """Identify ONLY the unpinned slot indices that admit >1 distinct candidate across valid bijections."""
    n = len(adj)
    undetermined: list[int] = []
    for u in range(n):
        base_c = base_sol[u]
        if len(adj[u]) <= 1:
            continue
        # Test whether assigning any alternative candidate c != base_c to slot u extends to a valid bijection
        alt_possible = False
        for alt_c in adj[u]:
            if alt_c == base_c:
                continue
            sub_adj = [
                ([alt_c] if i == u else [c for c in adj[i] if c != alt_c])
                for i in range(n)
            ]
            if _find_compatible_bijections(sub_adj, limit=1):
                alt_possible = True
                break
        if alt_possible:
            undetermined.append(u)
    return undetermined


def _solve_slot_bijection(
    slots: list[dict[str, Any]],
    orig_sigs: list[dict[str, Any]],
    input_refs: list[str],
    input_roles: dict[str, dict[str, Any]],
    input_object_types: dict[str, str],
    cand_sigs: list[dict[str, Any]],
    *,
    slot_descriptors: list[dict[str, Any]] | None = None,
    allow_untyped_rebind: bool = False,
    swap_orig_parents: list[str] | None = None,
) -> tuple[list[str], dict[str, dict[str, Any]], str]:
    """Unified slot-binding solver shared by same-run reuse and cross-run project_drafts.

    1) Pin explicitly supplied declared roles and temporary `slot_i` mappings first.
    2) Solve remaining unpinned slots against remaining unclaimed candidates:
       - 0 solutions -> raise SchemaInvalid pointing to conflicting slot.
       - 1 solution  -> apply the ACTUAL permuted mapping (and infer uniquely-determined declared roles).
       - >=2 solutions -> refuse on missing ambiguous declared roles, partial `slot_i` pinning, or
         same-run pure same-set swap, naming ONLY the undetermined slots; otherwise preserve positional
         order for ambiguous unnamed fresh inputs and honestly label `positional_unverified`.
    """
    n = len(slots)
    if len(input_refs) != n:
        raise SchemaInvalid(
            "Bind the exact declared number of input slots.",
            details={"field": "inputs", "expected_count": n, "actual_count": len(input_refs)},
        )
    declared_role_names: set[str] = {r for s in slots for r in s["roles"]}
    slot_key_prefix = "_slot_" if any(f"slot_{i}" in declared_role_names for i in range(n)) else "slot_"
    synth_key_for = {i: f"{slot_key_prefix}{i}" for i in range(n) if not slots[i]["roles"]}
    allowed_keys = declared_role_names | set(synth_key_for.values())
    unknown_keys = set(input_roles) - allowed_keys
    if unknown_keys:
        raise SchemaInvalid(
            f"Unknown reuse input_roles key(s): {', '.join(sorted(unknown_keys))}",
            details={
                "field": "input_roles",
                "reason": "unknown_reuse_slot",
                **({"original_slots": slot_descriptors} if slot_descriptors else {}),
            },
        )

    descriptors = slot_descriptors or [
        {
            "slot": synth_key_for.get(i, slots[i]["roles"][0] if slots[i]["roles"] else f"slot_{i}"),
            "index": i,
            "declared_roles": list(slots[i]["roles"]),
            "media_type": str(orig_sigs[i].get("media_type") or ""),
            "object_type": slots[i].get("object_type"),
        }
        for i in range(n)
    ]

    # Step 1: Pin explicitly mapped slots (declared roles and/or temporary slot_i keys)
    pinned: list[str | None] = [None] * n
    claimed: set[str] = set()
    used_synth = False
    cand_sig_by_ref = {ref: cand_sigs[idx] for idx, ref in enumerate(input_refs)}
    for i, slot in enumerate(slots):
        s_roles = slot["roles"]
        if s_roles:
            present = [r for r in s_roles if r in input_roles]
            if present:
                if len(present) != len(s_roles):
                    raise SchemaInvalid(
                        "Co-located slot roles must all be provided together and share one unique physical input.",
                        details={"field": "input_roles", "slot": i, "original_slots": descriptors},
                    )
                refs = {input_roles[r]["artifact_ref"] for r in s_roles}
                if len(refs) != 1 or (ref := next(iter(refs))) in claimed:
                    raise SchemaInvalid(
                        "Co-located slot roles must share one unique physical input",
                        details={"field": "input_roles", "slot": i, "original_slots": descriptors},
                    )
                pinned[i] = ref
                claimed.add(ref)
        else:
            skey = synth_key_for[i]
            if skey in input_roles:
                ref = input_roles[skey]["artifact_ref"]
                if ref in claimed:
                    raise SchemaInvalid(
                        "Each input slot must bind a distinct physical input.",
                        details={"field": "input_roles", "slot": i, "original_slots": descriptors},
                    )
                pinned[i] = ref
                claimed.add(ref)
                used_synth = True

    # Validate object_type compatibility on every explicitly pinned slot
    for i, ref in enumerate(pinned):
        if ref is None:
            continue
        req_ot = slots[i].get("object_type")
        cand_ot = input_object_types.get(ref)
        if req_ot is not None:
            if cand_ot is None:
                if not allow_untyped_rebind:
                    raise SchemaInvalid(
                        f"Slot {i} requires object_type {req_ot!r}",
                        details={"field": "inputs", "slot": i, "original_slots": descriptors},
                    )
            elif cand_ot != req_ot:
                raise SchemaInvalid(
                    f"Slot {i} requires object_type {req_ot!r}",
                    details={"field": "inputs", "slot": i, "original_slots": descriptors},
                )

    unpinned_slots = [i for i in range(n) if pinned[i] is None]
    rem_refs = [r for r in input_refs if r not in claimed]

    if not unpinned_slots:
        ordered = [r for r in pinned if r is not None]
        bound_roles = {r: {"index": i, "artifact_ref": ordered[i]} for i, s in enumerate(slots) for r in s["roles"]}
        mode = "explicit_slot_mapping" if used_synth else "declared_roles"
        return ordered, bound_roles, mode

    # Step 2: Solve remaining unpinned slots against remaining candidates
    # Never relax unpinned slots with allow_untyped_rebind (strictly scoped to caller-pinned slots only).
    adj = [
        [
            c_idx
            for c_idx, ref in enumerate(rem_refs)
            if _sigs_compatible(orig_sigs[u], cand_sig_by_ref[ref], allow_untyped_rebind=False)
        ]
        for u in unpinned_slots
    ]
    solutions = _find_compatible_bijections(adj, limit=2)
    if not solutions:
        conflict_u = next((unpinned_slots[idx] for idx, row in enumerate(adj) if not row), unpinned_slots[0])
        req_ot = slots[conflict_u].get("object_type")
        req_mt = str(orig_sigs[conflict_u].get("media_type") or "")
        msg = (
            f"Slot {conflict_u} requires object_type {req_ot!r}"
            if req_ot is not None
            else (f"Slot {conflict_u} requires media_type {req_mt!r}" if req_mt else f"No compatible input matches slot {conflict_u}")
        )
        raise SchemaInvalid(
            msg,
            details={"field": "inputs", "slot": conflict_u, "reason": "input_contract_mismatch", "original_slots": descriptors},
        )

    if len(solutions) == 1:
        # UNIQUE BIJECTION: actually permute unpinned candidates into their uniquely matched slots!
        ordered_opt = list(pinned)
        for u_idx, c_idx in enumerate(solutions[0]):
            ordered_opt[unpinned_slots[u_idx]] = rem_refs[c_idx]
        ordered = [r for r in ordered_opt if r is not None]
        bound_roles = {r: {"index": i, "artifact_ref": ordered[i]} for i, s in enumerate(slots) for r in s["roles"]}
        unpinned_had_roles = any(slots[u]["roles"] for u in unpinned_slots)
        if used_synth:
            mode = "explicit_slot_mapping"
        elif unpinned_had_roles:
            mode = "unambiguous_inferred_roles"
        else:
            mode = "unambiguous_positional"
        return ordered, bound_roles, mode

    # >= 2 compatible bijections: identify ONLY the undetermined slots
    undet_u_indices = _undetermined_unpinned_indices(adj, solutions[0])
    undet_slot_indices = [unpinned_slots[u_idx] for u_idx in undet_u_indices]
    undet_descriptors = [descriptors[i] for i in undet_slot_indices]

    # (a) Unpinned declared roles that remain ambiguous -> ask ONLY for those roles
    if any(slots[i]["roles"] for i in undet_slot_indices):
        raise SchemaInvalid(
            "Rebinding ambiguous named-role slots requires passing their declared input_roles.",
            details={
                "field": "input_roles",
                "reason": "missing_declared_input_roles",
                "undetermined_slots": undet_descriptors,
                "original_slots": descriptors,
            },
        )

    # (b) Caller supplied partial input_roles / slot_i pinning yet left >=2 ambiguous unpinned slots -> refuse!
    if input_roles:
        raise SchemaInvalid(
            "Partial slot mapping leaves multiple ambiguous slots; specify the remaining undetermined slot keys in input_roles.",
            details={
                "field": "input_roles",
                "reason": "ambiguous_reuse_input_binding",
                "undetermined_slots": undet_descriptors,
                "original_slots": descriptors,
            },
        )

    # (c) Same-run pure same-set swap of unnamed same-type inputs -> refuse!
    if swap_orig_parents is not None and set(input_refs) == set(swap_orig_parents) and input_refs != swap_orig_parents:
        swapped_indices = [i for i in range(n) if input_refs[i] != swap_orig_parents[i]]
        if _count_compatible_bijections(
            [orig_sigs[i] for i in swapped_indices],
            [cand_sigs[i] for i in swapped_indices],
            limit=2,
        ) >= 2:
            raise SchemaInvalid(
                "Refusing silent same-type input swap on unnamed transform; pass input_roles with slot_0/slot_1 to confirm intended slot binding.",
                details={
                    "field": "input_roles",
                    "reason": "ambiguous_reuse_input_binding",
                    "undetermined_slots": undet_descriptors,
                    "original_slots": descriptors,
                },
            )

    # (d) Distinct fresh unnamed inputs with >=2 compatible bijections: use the first full compatible
    # bijection solutions[0] directly (preserving caller order within each compatible type class while
    # guaranteeing every slot satisfies _sigs_compatible), and honestly label `positional_unverified`.
    ordered_opt = list(pinned)
    for u_idx, c_idx in enumerate(solutions[0]):
        ordered_opt[unpinned_slots[u_idx]] = rem_refs[c_idx]
    ordered = [r for r in ordered_opt if r is not None]
    bound_roles = {r: {"index": i, "artifact_ref": ordered[i]} for i, s in enumerate(slots) for r in s["roles"]}
    return ordered, bound_roles, "positional_unverified"


def _rebind_reused_inputs(
    conn,
    run_id: str,
    orig_parents: list[str],
    orig_prov: dict[str, Any],
    input_refs: list[str],
    input_roles: dict[str, dict[str, Any]],
    input_object_types: dict[str, str],
) -> tuple[list[str], dict[str, dict[str, Any]], str]:
    """Bind new inputs onto a reused transform using the unified slot-bijection solver."""
    if len(input_refs) != len(orig_parents):
        raise SchemaInvalid(
            "Rebind the original number of inputs in order.",
            details={"field": "inputs", "expected_count": len(orig_parents), "actual_count": len(input_refs)},
        )
    orig_roles_raw = orig_prov.get("input_roles") if isinstance(orig_prov.get("input_roles"), dict) else {}
    from ..artifacts.service import object_types_for_refs
    orig_ots = object_types_for_refs(conn, run_id, orig_parents)
    assets = ArtifactService(conn)
    orig_sigs = [_effective_artifact_sig(assets, r, orig_ots) for r in orig_parents]
    declared_role_names: set[str] = set()
    slots: list[dict[str, Any]] = []
    for i, r in enumerate(orig_parents):
        slot_roles = sorted(
            role for role, rs in orig_roles_raw.items()
            if isinstance(rs, dict) and rs.get("index") == i
        )
        declared_role_names.update(slot_roles)
        slots.append({"index": i, "roles": slot_roles, "object_type": orig_ots.get(r), "sig": orig_sigs[i]})

    slot_key_prefix = "_slot_" if any(f"slot_{i}" in declared_role_names for i in range(len(slots))) else "slot_"
    slot_descriptors = [
        {
            "slot": f"{slot_key_prefix}{s['index']}",
            "index": s["index"],
            "declared_roles": s["roles"],
            "kind": s["sig"]["kind"],
            "media_type": s["sig"]["media_type"],
            "object_type": s["object_type"],
            "example_filename": s["sig"]["example_filename"],
        }
        for s in slots
    ]

    # Identical ordered physical refs with no explicit remapping
    if input_refs == orig_parents and not input_roles:
        rebound_roles = {r: {"index": s["index"], "artifact_ref": input_refs[s["index"]]} for s in slots for r in s["roles"]}
        return list(input_refs), rebound_roles, "exact_same_inputs"

    cand_sigs = [_effective_artifact_sig(assets, r, input_object_types) for r in input_refs]
    # Allow untyped same-run explicit rebind ONLY when caller passed input_roles explicitly.
    allow_untyped = bool(input_roles)
    return _solve_slot_bijection(
        [{"roles": s["roles"], "object_type": s["object_type"]} for s in slots],
        orig_sigs,
        input_refs,
        input_roles,
        input_object_types,
        cand_sigs,
        slot_descriptors=slot_descriptors,
        allow_untyped_rebind=allow_untyped,
        swap_orig_parents=orig_parents,
    )


def _reuse_script(conn, task, thread_id, lease_id, ref, inputs, input_roles, input_object_types, actor_kind, visible):
    from . import derived_handoff, harness_policy, v621_policy
    run_id = task["run_id"]
    scope = task["scope"]
    row = None
    orig_prov: dict[str, Any] = {}
    identity = {"run_id": run_id, "task_id": task["task_id"], "lease_id": lease_id, "thread_id": thread_id, "scope": scope}
    if (actor_kind == "root" and ref in visible
            and harness_policy.current(conn, run_id) and v621_policy.science_execution(conn, run_id)):
        # 1) Same-task immediate self-reuse (Run Lead or Module Lead, no task acceptance wait).
        row = _same_task_owned_script(conn, identity, ref)
        # 2) Cross-task accepted direct original in the same scope.
        if row is None and scope == "run":
            lead_row = _authored(conn, run_id, task["goal_version"], ref).fetchone()
            if lead_row is not None:
                art_row = conn.execute("SELECT provenance_json FROM artifacts WHERE run_id=? AND artifact_ref=?", (run_id, ref)).fetchone()
                row = dict(lead_row)
                row["provenance_json"] = art_row[0] if art_row else None
        elif row is None and str(scope).startswith("module:"):
            row = _module_accepted_authored(conn, run_id, task["goal_version"], scope, ref).fetchone()
    parents = json.loads(row["parent_refs_json"]) if row else []
    if (not parents or not visible.issuperset(parents)
            or not isinstance(row["script"], str)
            or hashlib.sha256(row["script"].encode()).hexdigest() != row["script_sha256"]):
        raise ScopeDenied("Use your own direct transform ref from this scope or provide code.",
                          details={"field": "reuse_code_from"})
    if row["provenance_json"]:
        try:
            orig_prov = json.loads(row["provenance_json"])
        except Exception:
            orig_prov = {}
    derived_handoff.require_origins(conn, run_id, [ref], recipient=thread_id, owner=identity, visible=visible)
    require_no_retracted_transforms(conn, run_id, [ref], recipient=thread_id)
    ordered_inputs, rebound_roles, binding_mode = _rebind_reused_inputs(
        conn, run_id, parents, orig_prov, inputs, input_roles, input_object_types,
    )
    return row["script"], ordered_inputs, rebound_roles, binding_mode


def task_input_refs(conn, task) -> set[str]:
    """Return frozen task visible_refs_json plus published derived_transforms committed in this task."""
    refs = set(json.loads(task["visible_refs_json"]))
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_derived_transforms'"
    ).fetchone():
        return refs
    rows = conn.execute(
        """SELECT t.artifact_ref
           FROM p0_derived_transforms t
           JOIN artifacts a
             ON a.run_id=t.run_id AND a.task_id=t.task_id AND a.artifact_ref=t.artifact_ref
           WHERE t.run_id=? AND t.scope=? AND t.task_id=?
             AND a.published=1 AND a.kind=? AND a.sha256=t.artifact_sha256
             AND json_extract(a.provenance_json,'$.pi_private_branch') IS NULL
           ORDER BY t.rowid""",
        (task["run_id"], task["scope"], task["task_id"], ARTIFACT_KIND),
    ).fetchall()
    refs.update(r[0] for r in rows)
    return refs


def require_no_retracted_transforms(conn, run_id: str, refs, *, recipient: str = "LEAD") -> None:
    """Reject selected derived_transform artifacts whose direct or indirect parent source is retracted.

    Uses a fresh EvidenceQuery.current snapshot at each call site and rejects ONLY SOURCE_RETRACTED,
    so zero-parent pure computations (ORIGIN_UNPROVEN) stay usable for computation while formal
    provenance/handoff paths continue enforcing derived_handoff.require_origins.
    """
    unique_refs = list(dict.fromkeys(r for r in (refs or ()) if isinstance(r, str) and r))
    if not unique_refs:
        return
    marks = ",".join("?" for _ in unique_refs)
    transform_refs = [
        r[0]
        for r in conn.execute(
            f"SELECT artifact_ref FROM artifacts WHERE run_id=? AND kind=? AND artifact_ref IN ({marks})",
            (run_id, ARTIFACT_KIND, *unique_refs),
        ).fetchall()
    ]
    if not transform_refs:
        return
    from . import v62_sources
    query = v62_sources.EvidenceQuery.current(conn, run_id, recipient)
    mcache: dict = {}
    lcache: dict = {}
    tcache: dict = {}
    for ref in transform_refs:
        if v62_sources.instance_retracted(
            conn, run_id, ref, scope=recipient, eq=query,
            _manifest_cache=mcache, _local_retracted_cache=lcache, _table_cache=tcache,
        ):
            raise ScopeDenied(
                f"Derived transform {ref} depends on a retracted source and cannot be used",
                details={"reason": "derived_origin_retracted", "artifact_ref": ref},
            )


def _require_no_retracted_transform_inputs(conn, run_id: str, refs, *, recipient: str = "LEAD") -> None:
    """Reject any retracted input or output artifact at gx_python_transform boundaries.

    Unlike `require_no_retracted_transforms` (which intentionally scopes to `kind='derived_transform'`
    for job-execution callers that keep same-run primary settlement semantics), transform boundaries
    must also reject cross-Goal / upstream-job-input retracted INGEST/JOB_OUTPUT inputs and cached
    transform results, while keeping zero-parent `inputs=[]` pure computations usable.
    """
    unique_refs = list(dict.fromkeys(r for r in (refs or ()) if isinstance(r, str) and r))
    if not unique_refs:
        return
    marks = ",".join("?" for _ in unique_refs)
    derived_refs = {
        r[0]
        for r in conn.execute(
            f"SELECT artifact_ref FROM artifacts WHERE run_id=? AND kind=? AND artifact_ref IN ({marks})",
            (run_id, ARTIFACT_KIND, *unique_refs),
        ).fetchall()
    }
    from . import v62_sources
    query = v62_sources.EvidenceQuery.current(conn, run_id, recipient)
    mcache: dict = {}
    lcache: dict = {}
    tcache: dict = {}
    for ref in unique_refs:
        if v62_sources.instance_retracted(
            conn, run_id, ref, scope=recipient, eq=query,
            _manifest_cache=mcache, _local_retracted_cache=lcache, _table_cache=tcache,
        ):
            if ref in derived_refs:
                raise ScopeDenied(
                    f"Derived transform {ref} depends on a retracted source and cannot be used",
                    details={"reason": "derived_origin_retracted", "artifact_ref": ref},
                )
            raise ScopeDenied(
                f"Transform input {ref} is retracted or derived from a retracted source",
                details={"reason": "source_retracted", "artifact_ref": ref},
            )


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


def register_formal_metric_provider(
    operator_version: str,
    *,
    operators: dict[str, dict[str, Any]],
    recompute: Any,
) -> None:
    """Register an in-process formal metric verification provider (for plugins or isolated tests)."""
    if not isinstance(operator_version, str) or not operator_version.strip():
        raise SchemaInvalid("operator_version must be a non-empty string")
    if not isinstance(operators, dict) or not operators or not callable(recompute):
        raise SchemaInvalid("formal metric provider requires non-empty operators map and callable recompute")
    _REGISTERED_FORMAL_PROVIDERS[operator_version.strip()] = {
        "operator_version": operator_version.strip(),
        "operators": {
            str(k): {"required_fields": tuple(str(f) for f in (v.get("required_fields") or ()))}
            for k, v in operators.items()
            if isinstance(k, str) and k.strip() and isinstance(v, dict)
        },
        "recompute": recompute,
        "pythonpaths": (),
        "module": None,
    }


def unregister_formal_metric_provider(operator_version: str) -> None:
    """Remove a previously registered in-process formal metric provider."""
    _REGISTERED_FORMAL_PROVIDERS.pop(operator_version, None)


def _domain_packs_disabled() -> bool:
    raw = os.environ.get("GX_DISABLE_DOMAIN_PACKS", "").strip().lower()
    return raw in ("1", "true", "yes")


def _discover_domain_packs(libs_root: Path | None = None) -> dict[str, Any]:
    """Discover host-approved read-only domain library mounts and formal metric providers under `gx_libs`.

    Supports both external pack descriptors in `gx_libs/_packs/<pack>/gx_domain_pack.json`
    (keeping frozen algorithm trees untouched at 0-byte diff) and co-located `gx_libs/<pack>/gx_domain_pack.json`.
    Never mounts `gx_core` and never imports domain modules into the `gx_core` host process.
    """
    pythonpaths: list[str] = []
    seen_dirs: set[str] = set()
    providers: dict[str, dict[str, Any]] = dict(_REGISTERED_FORMAL_PROVIDERS)
    pack_digests: list[list[str]] = []
    pack_signatures: dict[str, list[dict[str, Any]]] = {}
    seen_packs: set[str] = set()

    def _resolve_confined_dirs(owner_dir: Path, rel_items: Any, base_resolved: Path) -> list[str]:
        out: list[str] = []
        for rel in rel_items or ():
            if not isinstance(rel, str) or not rel.strip():
                continue
            cand = (owner_dir / rel).resolve()
            try:
                cand.relative_to(base_resolved)
            except ValueError:
                continue
            if cand.is_dir():
                cstr = str(cand)
                if cstr not in out:
                    out.append(cstr)
        return out

    if not _domain_packs_disabled():
        base = libs_root if libs_root is not None else (config.HARNESS_ROOT / "gx_libs")
        if base.is_dir() and not base.is_symlink():
            base_resolved = base.resolve()
            candidate_dirs: list[Path] = []
            packs_dir = base / "_packs"
            if packs_dir.is_dir() and not packs_dir.is_symlink():
                for child in sorted(packs_dir.iterdir(), key=lambda p: p.name):
                    if child.is_dir() and not child.is_symlink():
                        candidate_dirs.append(child)
            for child in sorted(base.iterdir(), key=lambda p: p.name):
                if child.name == "_packs" or not child.is_dir() or child.is_symlink():
                    continue
                candidate_dirs.append(child)

            for child in candidate_dirs:
                manifest_file = child / "gx_domain_pack.json"
                if not manifest_file.is_file() or manifest_file.is_symlink():
                    continue
                try:
                    raw_bytes = manifest_file.read_bytes()
                    doc = json.loads(raw_bytes.decode("utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(doc, dict) or doc.get("schema") != DOMAIN_PACK_SCHEMA:
                    continue
                pack_id = str(doc.get("pack_id") or child.name).strip()
                if pack_id in seen_packs:
                    continue
                seen_packs.add(pack_id)
                pack_paths = _resolve_confined_dirs(child, doc.get("pythonpath"), base_resolved)
                for cstr in pack_paths:
                    if cstr not in seen_dirs:
                        seen_dirs.add(cstr)
                        pythonpaths.append(cstr)
                pack_digests.append([pack_id, hashlib.sha256(raw_bytes).hexdigest()])
                ns = str(doc.get("namespace") or "").strip()
                if ns and isinstance(doc.get("entry_signatures"), list):
                    sigs = [{"pack": pack_id, "module": str(e["module"]), "symbol": str(e["symbol"]),
                             "signature": str(e["signature"]), "object_types": [str(t) for t in (e.get("object_types") or ())]}
                            for e in doc["entry_signatures"] if isinstance(e, dict) and all(isinstance(e.get(k), str) and e.get(k) for k in ("module", "symbol", "signature"))]
                    if sigs:
                        pack_signatures.setdefault(ns, []).extend(sigs)
                for prov in doc.get("formal_metric_providers") or ():
                    if not isinstance(prov, dict):
                        continue
                    op_ver = str(prov.get("operator_version") or "").strip()
                    mod_name = str(prov.get("module") or "").strip()
                    ops_raw = prov.get("operators")
                    if (
                        not op_ver
                        or not mod_name
                        or not _MODULE_NAME_RE.fullmatch(mod_name)
                        or not isinstance(ops_raw, dict)
                        or not ops_raw
                    ):
                        continue
                    ops_clean = {
                        str(k): {"required_fields": tuple(str(f) for f in (v.get("required_fields") or ()))}
                        for k, v in ops_raw.items()
                        if isinstance(k, str) and k.strip() and isinstance(v, dict)
                    }
                    prov_extra = _resolve_confined_dirs(child, prov.get("pythonpath"), base_resolved)
                    prov_paths = list(dict.fromkeys([*prov_extra, *pack_paths]))
                    if ops_clean and op_ver not in providers:
                        providers[op_ver] = {
                            "operator_version": op_ver,
                            "operators": ops_clean,
                            "module": mod_name,
                            "pythonpaths": tuple(prov_paths),
                            "recompute": None,
                        }

    return {
        "pythonpaths": tuple(pythonpaths),
        "providers": providers,
        "pack_signatures": pack_signatures,
        "digest": ids.sha256_of_obj(pack_digests),
    }


def pack_signatures_for_namespaces(namespaces: Any) -> dict[str, list[dict[str, Any]]]:
    """Return declared domain-pack signatures for authorized/matched namespaces (opt-in; never imports domain code)."""
    if os.environ.get("GX_STAGE62_PACK_SIGNATURES", "0").strip().lower() not in ("1", "true", "yes"):
        return {}
    wanted = {str(n).strip() for n in (namespaces or ()) if isinstance(n, str) and n.strip()}
    discovered = _discover_domain_packs().get("pack_signatures") or {} if wanted else {}
    return {ns: list(discovered[ns]) for ns in sorted(wanted) if ns in discovered}


_PROBED_PKG_DISTS = (("numpy", "numpy"), ("scipy", "scipy"), ("pandas", "pandas"), ("Bio", "biopython"), ("rdkit", "rdkit"), ("networkx", "networkx"), ("sympy", "sympy"), ("sklearn", "scikit-learn"), ("matplotlib", "matplotlib"), ("statsmodels", "statsmodels"))
_EXCLUDED_DOMAIN_LIBS = frozenset({"gx_plugin_build"})
_PROBED_PACKAGES_CACHE: dict[str, str] | None = None
_RUNTIME_ENV_IDENTITY_CACHE: dict[str, Any] | None = None
_MISSING_MOD_RE = re.compile(r"No module named ['\"]([^'\"]+)['\"]")


def clear_runtime_hint_cache() -> None:
    """Reset process-level probed package and runtime-identity caches (for tests)."""
    global _PROBED_PACKAGES_CACHE, _RUNTIME_ENV_IDENTITY_CACHE
    _PROBED_PACKAGES_CACHE = None
    _RUNTIME_ENV_IDENTITY_CACHE = None


def warm_runtime_hint_cache() -> dict[str, str]:
    """Populate the process-level probed scientific package map without subprocesses or full scans."""
    global _PROBED_PACKAGES_CACHE
    if _PROBED_PACKAGES_CACHE is None:
        found: dict[str, str] = {}
        for imp, dist in _PROBED_PKG_DISTS:
            try:
                if _iu.find_spec(imp) is not None:
                    found[imp] = _im.version(dist)
            except Exception:
                continue
        _PROBED_PACKAGES_CACHE = found
    return dict(_PROBED_PACKAGES_CACHE)


def runtime_environment_identity() -> dict[str, Any]:
    """Process-cached controlled interpreter + probed package lock identity (paid once per process)."""
    global _RUNTIME_ENV_IDENTITY_CACHE
    if _RUNTIME_ENV_IDENTITY_CACHE is None:
        from ..capabilities import pkg_digest
        pkgs = warm_runtime_hint_cache()
        dist_by_imp = dict(_PROBED_PKG_DISTS)
        pkg_digests: dict[str, str] = {}
        for imp in sorted(pkgs):
            dist = dist_by_imp.get(imp, imp)
            sha = pkg_digest.compute_distribution_digest(dist)
            if sha:
                pkg_digests[dist] = sha
        py_ver = sys.version.split()[0]
        lock_doc = {"python": py_ver, "packages": pkgs, "package_digests": pkg_digests}
        _RUNTIME_ENV_IDENTITY_CACHE = {
            "python": py_ver,
            "packages": pkgs,
            "package_digests": pkg_digests,
            "lock_sha256": ids.sha256_of_obj(lock_doc),
        }
    return {
        "python": _RUNTIME_ENV_IDENTITY_CACHE["python"],
        "packages": dict(_RUNTIME_ENV_IDENTITY_CACHE["packages"]),
        "package_digests": dict(_RUNTIME_ENV_IDENTITY_CACHE["package_digests"]),
        "lock_sha256": _RUNTIME_ENV_IDENTITY_CACHE["lock_sha256"],
    }


def runtime_hint(*, authorized_object_types: Any = None, include_domain_libs: bool = True) -> dict[str, Any] | None:
    """Compact read-only offline runtime hint (python + verified probed_packages + optional domain_libs)."""
    try:
        env_id = runtime_environment_identity()
        out: dict[str, Any] = {
            "python": env_id["python"],
            "probed_packages": env_id["packages"],
            "runtime_env_sha256": env_id["lock_sha256"],
            "probed_subset_only": True,
        }
        if include_domain_libs:
            names = {
                (c.name if c.is_dir() else c.stem)
                for d in (_discover_domain_packs().get("pythonpaths") or ()) if Path(d).is_dir()
                for c in Path(d).iterdir()
                if not c.name.startswith("_") and (c.name if c.is_dir() else c.stem) not in _EXCLUDED_DOMAIN_LIBS
                and ((c.is_dir() and (c / "__init__.py").is_file()) or (c.is_file() and c.suffix == ".py"))
            }
            out["domain_libs"] = sorted(names)
            auth_ns = {ot.split(".", 1)[0] for ot in (authorized_object_types or ()) if isinstance(ot, str) and "." in ot}
            if sigs := pack_signatures_for_namespaces(auth_ns):
                out["pack_signatures"] = sigs
        return out
    except Exception:
        return None


def _run_subprocess_formal_provider(
    provider: dict[str, Any],
    *,
    operator_name: str,
    operator_version: str,
    input_path: str,
    reference_path: str | None,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Execute a domain-pack formal verifier strictly in an isolated `python -I -B` subprocess."""
    mod_name = provider["module"]
    pypaths = [p for p in provider.get("pythonpaths") or () if os.path.isdir(p)]
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
    }
    req_payload = json.dumps(
        {
            "operator_name": operator_name,
            "operator_version": operator_version,
            "input_path": input_path,
            "reference_path": reference_path,
            "params": params,
        },
        ensure_ascii=False,
    )
    bootstrap = (
        "import json, runpy, sys\n"
        "for _p in reversed(json.loads(sys.argv[1])):\n"
        "    if _p not in sys.path:\n"
        "        sys.path.insert(0, _p)\n"
        "runpy.run_module(sys.argv[2], run_name='__main__', alter_sys=True)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-c", bootstrap, json.dumps(pypaths), mod_name],
        input=req_payload,
        env=env,
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout).strip()[:400] or f"exit {proc.returncode}")
    doc = _parse_strict_json(proc.stdout, context=f"formal metric provider {mod_name}")
    if not isinstance(doc, dict) or not isinstance(doc.get("recomputed"), dict):
        raise RuntimeError(f"formal metric provider {mod_name} returned invalid response envelope")
    return doc["recomputed"]


def _resolve_input_roles(
    raw_roles: Any,
    input_refs: list[str],
) -> dict[str, dict[str, Any]]:
    """Validate optional role -> (index | artifact_ref) bindings against ordered physical `inputs`."""
    if raw_roles is None:
        return {}
    if not isinstance(raw_roles, dict):
        raise SchemaInvalid(
            "input_roles must be a JSON object mapping role names to input indices or bound artifact_refs",
            details={"field": "input_roles"},
        )
    ref_to_idx = {ref: idx for idx, ref in enumerate(input_refs)}
    resolved: dict[str, dict[str, Any]] = {}
    for role in sorted(raw_roles):
        if not isinstance(role, str) or not _ROLE_NAME_RE.fullmatch(role):
            raise SchemaInvalid(
                f"Invalid input role name {role!r}",
                details={"field": "input_roles", "role": role},
            )
        target = raw_roles[role]
        if type(target) is int:
            if not (0 <= target < len(input_refs)):
                raise SchemaInvalid(
                    f"input_roles.{role} index {target} out of range for {len(input_refs)} input(s)",
                    details={"field": "input_roles", "role": role, "index": target},
                )
            idx = target
        elif isinstance(target, str) and target in ref_to_idx:
            idx = ref_to_idx[target]
        else:
            raise SchemaInvalid(
                f"input_roles.{role} must reference a valid 0-based index or artifact_ref in inputs",
                details={"field": "input_roles", "role": role, "target": target},
            )
        resolved[role] = {"index": idx, "artifact_ref": input_refs[idx]}
    return resolved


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
    providers: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Validate and independently recompute a formal metric submission via a registered provider.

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
    if not providers:
        raise SchemaInvalid(
            "No formal metric verification provider is available",
            details={"reason": "formal_metric_library_unavailable"},
        )

    op_name = str(envelope.get("operator_name") or "").strip()
    op_ver = str(envelope.get("operator_version") or "").strip()
    all_ops = sorted({name for p in providers.values() for name in p["operators"]})
    if op_name not in all_ops:
        raise SchemaInvalid(
            f"Unregistered formal metric operator {op_name!r}; allowed: {all_ops}",
            details={"reason": "formal_metric_unknown_operator", "operator_name": op_name},
        )
    provider = providers.get(op_ver)
    if provider is None or op_name not in provider["operators"]:
        expected_versions = sorted(v for v, p in providers.items() if op_name in p["operators"])
        expected_v = expected_versions[0] if len(expected_versions) == 1 else expected_versions
        raise SchemaInvalid(
            f"Formal metric operator_version mismatch: got {op_ver!r}, expected {expected_v!r}",
            details={"reason": "formal_metric_operator_version_mismatch", "expected": expected_v, "got": op_ver},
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
    try:
        if callable(provider.get("recompute")):
            recomputed = provider["recompute"](op_name, str(staged_paths_by_ref[in_ref]), ref_path_str, params)
        else:
            recomputed = _run_subprocess_formal_provider(
                provider,
                operator_name=op_name,
                operator_version=op_ver,
                input_path=str(staged_paths_by_ref[in_ref]),
                reference_path=ref_path_str,
                params=params,
            )
    except Exception as exc:
        raise SchemaInvalid(
            f"Formal metric independent recomputation failed for {op_name}: {exc}",
            details={"reason": "formal_metric_recomputation_error", "operator_name": op_name},
        ) from exc

    # Enforce provider-declared required output fields on BOTH submission and independent recomputation.
    req_fields = tuple(provider["operators"][op_name].get("required_fields") or ())
    missing_req = [f for f in req_fields if f not in claimed_result]
    if missing_req:
        raise SchemaInvalid(
            f"Formal metric submission for {op_name} is missing required output field(s): {missing_req}",
            details={"reason": "formal_metric_missing_required_fields", "operator_name": op_name, "missing": missing_req},
        )
    missing_recomputed = [f for f in req_fields if f not in recomputed]
    if missing_recomputed:
        raise SchemaInvalid(
            f"Formal metric independent recomputation for {op_name} is missing required output field(s): {missing_recomputed}",
            details={
                "reason": "formal_metric_recomputed_missing_required_fields",
                "operator_name": op_name,
                "missing": missing_recomputed,
            },
        )

    def _compare_formal_value(field_path: str, claimed_val: Any, truth_val: Any) -> bool:
        supported_types = (bool, int, float, str, type(None), list, tuple, dict)
        if not isinstance(truth_val, supported_types) or not isinstance(claimed_val, supported_types):
            raise SchemaInvalid(
                f"Formal metric field {field_path!r} uses unsupported comparison type",
                details={
                    "reason": "formal_metric_unsupported_field_type",
                    "field": field_path,
                    "operator_name": op_name,
                    "claimed_type": type(claimed_val).__name__,
                    "recomputed_type": type(truth_val).__name__,
                },
            )
        if isinstance(claimed_val, float) and not math.isfinite(claimed_val):
            raise SchemaInvalid(
                f"Formal metric submission field {field_path!r} contains non-finite value {claimed_val!r}",
                details={"reason": "formal_metric_non_finite_value", "field": field_path, "operator_name": op_name},
            )
        if isinstance(truth_val, float) and not math.isfinite(truth_val):
            raise SchemaInvalid(
                f"Formal metric recomputation field {field_path!r} produced non-finite value {truth_val!r}",
                details={"reason": "formal_metric_non_finite_recomputation", "field": field_path, "operator_name": op_name},
            )
        if isinstance(truth_val, bool) or isinstance(claimed_val, bool):
            return type(claimed_val) is bool and type(truth_val) is bool and claimed_val is truth_val
        if type(truth_val) is int and type(claimed_val) is int:
            return claimed_val == truth_val
        if isinstance(truth_val, (int, float)) and isinstance(claimed_val, (int, float)):
            if type(truth_val) is float and type(claimed_val) is float:
                return abs(claimed_val - truth_val) <= 1e-6
            # Preserve exact integer precision (>2**53) on mixed int/float comparisons.
            return abs(Fraction(claimed_val) - Fraction(truth_val)) <= Fraction(1, 1_000_000)
        if truth_val is None or claimed_val is None:
            return claimed_val is None and truth_val is None
        if isinstance(truth_val, str) and isinstance(claimed_val, str):
            return claimed_val == truth_val
        if isinstance(truth_val, (list, tuple)) and isinstance(claimed_val, (list, tuple)):
            if len(claimed_val) != len(truth_val):
                return False
            return all(
                _compare_formal_value(f"{field_path}[{i}]", cv, tv)
                for i, (cv, tv) in enumerate(zip(claimed_val, truth_val))
            )
        if isinstance(truth_val, dict) and isinstance(claimed_val, dict):
            if set(claimed_val) != set(truth_val):
                return False
            return all(
                _compare_formal_value(f"{field_path}.{dk}", claimed_val[dk], truth_val[dk])
                for dk in truth_val
            )
        return False

    mismatches: list[dict[str, Any]] = []
    verified_fields: list[str] = []
    fields_to_check = list(dict.fromkeys([*req_fields, *(k for k in claimed_result if k in recomputed)]))
    for k in fields_to_check:
        claimed_val = claimed_result[k]
        truth_val = recomputed[k]
        if _compare_formal_value(k, claimed_val, truth_val):
            verified_fields.append(k)
        else:
            mismatches.append({"field": k, "claimed": claimed_val, "recomputed": truth_val})

    if mismatches:
        raise SchemaInvalid(
            f"Formal metric submission tampered or mismatched independent recomputation ({len(mismatches)} field(s))",
            details={
                "reason": "formal_metric_recomputation_mismatch",
                "operator_name": op_name,
                "operator_version": op_ver,
                "mismatches": mismatches,
            },
        )
    if not verified_fields or any(f not in verified_fields for f in req_fields):
        raise SchemaInvalid(
            "Formal metric submission claimed result contains zero verifiable fields from the registered operator",
            details={"reason": "formal_metric_no_verifiable_fields", "operator_name": op_name},
        )

    return {
        "verified": True,
        "operator_name": op_name,
        "operator_version": op_ver,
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
    rid, tid = task["run_id"], task["task_id"]
    base = task_input_refs(conn, task)
    extra: set[str] = set(v6_claims.evaluation_refs(conn, rid, tid, lease_id, thread_id, turn_id))
    if module is not None:
        extra.update(v62_modules.visible_refs(conn, module, through_event=task["event_cursor"]))
    # Also include any source artifacts delivered on this turn.
    extra_candidates = {
        r[0]
        for r in conn.execute(
            "SELECT subject_id FROM events WHERE run_id=? AND kind IN ('v62.source.extracted','v62.source.reviewed')",
            (rid,),
        )
    }
    if extra_candidates:
        extra.update(v62_sources.decision_citations(conn, task, lease_id, thread_id, turn_id, extra_candidates))
    delta = extra - base
    if delta:
        marks = ",".join("?" for _ in delta)
        transform_delta = {
            r[0]
            for r in conn.execute(
                f"SELECT artifact_ref FROM artifacts WHERE run_id=? AND kind=? AND artifact_ref IN ({marks})",
                (rid, ARTIFACT_KIND, *sorted(delta)),
            ).fetchall()
        }
        delta -= transform_delta
    return base | delta


def _script_pkg_digests(code: str, domain_packs: dict[str, Any]) -> dict[str, str] | None:
    """Fail-closed reader fingerprints (outside tx): `{}` pure stdlib, `{k: sha}` verified, `None` unverified."""
    from ..capabilities import pkg_digest
    stdlib, dyn = sys.stdlib_module_names | {"builtins"}, frozenset({"__import__", "importlib", "exec", "eval", "compile", "runpy", "pkgutil"})
    try:
        nodes = list(ast.walk(ast.parse(code)))
    except SyntaxError:
        return None
    mods: set[str] = set()
    for n in nodes:
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "getattr" and len(n.args) >= 2 and isinstance(n.args[1], ast.Constant) and n.args[1].value in dyn:
            return None
        tops = [a.name.split(".", 1)[0] for a in n.names] if isinstance(n, ast.Import) else ([n.module.split(".", 1)[0]] if isinstance(n, ast.ImportFrom) and n.module else ())
        if any(t in dyn for t in tops) or (isinstance(n, ast.ImportFrom) and any(a.name in dyn or a.name == "*" for a in n.names)) or (isinstance(n, ast.Name) and n.id in dyn) or (isinstance(n, ast.Attribute) and n.attr in dyn):
            return None
        mods.update(t for t in tops if t not in stdlib)
    if not mods:
        return {}
    digests, pkg_map = {}, _im.packages_distributions()
    for mod in sorted(mods):
        if dists := sorted(set(pkg_map.get(mod) or ())):
            entries = [(f"dist:{d}", pkg_digest.compute_distribution_digest(d)) for d in dists]
        else:
            pairs = [p for base in (domain_packs.get("pythonpaths") or ()) for p in (pkg_digest._walk_tree(os.path.join(base, mod), mod + "/") if os.path.isdir(os.path.join(base, mod)) else ([(f"{mod}.py", os.path.join(base, f"{mod}.py"))] if os.path.isfile(os.path.join(base, f"{mod}.py")) else []))]
            entries = [(f"pack:{mod}", pkg_digest.hash_file_pairs(pairs) if pairs else pkg_digest.compute_distribution_digest(mod))]
        if any(not sha for _, sha in entries):
            return None
        digests.update(entries)
    return digests

def _bind_draft_inputs(
    slots,
    input_refs,
    input_roles,
    input_object_types,
    *,
    slot_sigs: list[dict[str, Any]] | None = None,
    cand_sigs: list[dict[str, Any]] | None = None,
    return_mode: bool = False,
):
    eff_slot_sigs = slot_sigs if slot_sigs is not None else [
        {"object_type": s.get("object_type"), "media_type": str(s.get("media_type") or "").lower()}
        for s in slots
    ]
    eff_cand_sigs = cand_sigs if cand_sigs is not None else [
        {"object_type": input_object_types.get(r), "media_type": ""}
        for r in input_refs
    ]
    ordered, bound_roles, mode = _solve_slot_bijection(
        slots,
        eff_slot_sigs,
        input_refs,
        input_roles,
        input_object_types,
        eff_cand_sigs,
        allow_untyped_rebind=False,
    )
    return (ordered, bound_roles, mode) if return_mode else (ordered, bound_roles)

_SIG_KEYS = ("parent_artifact_refs", "reuse_code_from", "draft_ref", "draft_sha256", "script_sha256", "output_filename", "media_type", "input_roles", "object_type", "reader_package_digests", "formal_metric_submission_sha256")

EVENT_DRAFT_FAILED = "v6.project_draft.execution_failed"


def _record_draft_execution_failure(
    conn,
    *,
    run_id: str,
    thread_id: str,
    turn_id: str,
    call_id: str,
    draft_id: str,
    draft_sha256: str,
    input_refs: list[str],
    input_roles: dict[str, Any] | None,
    reason: str,
    returncode: int | None,
) -> None:
    """Best-effort, call-identity-deduped, non-waking typed event for direct Run Lead draft failures."""
    if not (draft_id and draft_sha256 and thread_id and call_id) or conn.in_transaction:
        return
    try:
        norm_roles = input_roles if isinstance(input_roles, dict) else {}
        with store.transaction(conn, transaction_owner="v6.project_draft", operation="record_failure", run_id=run_id):
            existing = conn.execute(
                "SELECT 1 FROM events WHERE run_id=? AND kind=? "
                "AND json_extract(payload_json,'$.thread_id')=? "
                "AND json_extract(payload_json,'$.turn_id')=? "
                "AND json_extract(payload_json,'$.call_id')=? LIMIT 1",
                (run_id, EVENT_DRAFT_FAILED, thread_id, turn_id or "", call_id),
            ).fetchone()
            if existing is not None:
                return
            store.append_event(
                conn,
                run_id=run_id,
                kind=EVENT_DRAFT_FAILED,
                actor=thread_id,
                subject_kind="project_draft",
                subject_id=draft_id,
                evidence_level="EXECUTION_OBSERVED",
                payload={
                    "thread_id": thread_id,
                    "turn_id": turn_id or "",
                    "call_id": call_id,
                    "draft_id": draft_id,
                    "draft_sha256": draft_sha256,
                    "input_refs": list(input_refs),
                    "input_roles": norm_roles,
                    "reason": reason,
                    "returncode": returncode,
                },
            )
    except Exception:
        return


def _recorded_call(conn, call_key: tuple[str, str, str]) -> tuple[str | None, str | None]:
    """Return (tool, arguments.ref) from p0_v6_native_calls for (thread_id, turn_id, call_id)."""
    rec = conn.execute(
        "SELECT request_json FROM p0_v6_native_calls WHERE thread_id=? AND turn_id=? AND call_id=?",
        call_key,
    ).fetchone()
    if rec is None:
        return None, None
    try:
        doc = json.loads(rec[0])
    except Exception:
        return None, None
    if not isinstance(doc, dict):
        return None, None
    tool = doc.get("tool")
    args = doc.get("arguments")
    ref = args.get("ref") if isinstance(args, dict) else None
    return (tool if isinstance(tool, str) and tool else None), (ref if isinstance(ref, str) and ref else None)


def _looks_like_transform_receipt(result: dict[str, Any]) -> bool:
    return (
        result.get("kind") == ARTIFACT_KIND
        or result.get("artifact_class") == ARTIFACT_CLASS
        or (isinstance(result.get("transform_id"), str) and result["transform_id"].startswith("xform_"))
    )


def check_live_receipt(
    conn,
    run_id: str,
    tool: str | None,
    result: Any,
    *,
    recipient: str = "LEAD",
    call_key: tuple[str, str, str] | None = None,
) -> None:
    """Re-verify source retraction and origin eligibility before returning or redelivering a cached receipt."""
    recorded_tool = recorded_ref = None
    if call_key is not None:
        recorded_tool, recorded_ref = _recorded_call(conn, call_key)
    if tool is None:
        if recorded_tool is not None:
            tool = recorded_tool
        elif isinstance(result, dict) and _looks_like_transform_receipt(result):
            tool = TOOL_NAME
    if tool == "gx_read_artifact":
        if recorded_ref:
            _require_no_retracted_transform_inputs(conn, run_id, [recorded_ref], recipient=recipient)
        return
    if tool != TOOL_NAME or not isinstance(result, dict):
        return
    check_refs: list[str] = []
    parents = result.get("parent_artifact_refs")
    if isinstance(parents, list):
        check_refs.extend(r for r in parents if isinstance(r, str) and r)
    out_ref = result.get("artifact_ref")
    if isinstance(out_ref, str) and out_ref:
        check_refs.append(out_ref)
    if check_refs:
        _require_no_retracted_transform_inputs(conn, run_id, check_refs, recipient=recipient)
    if ref := result.get("reuse_code_from"):
        from . import derived_handoff
        require_no_retracted_transforms(conn, run_id, [ref], recipient=recipient)
        derived_handoff.require_origins(conn, run_id, [ref], recipient=recipient)


def _match_idempotent(conn, run_id: str, scope: str, op_key: str, req_sig: dict[str, Any], *, recipient: str = "LEAD", identity: dict[str, Any] | None = None, visible: set[str] | None = None) -> dict[str, Any] | None:
    row = conn.execute("SELECT t.*, a.provenance_json FROM p0_derived_transforms t JOIN artifacts a ON a.artifact_ref=t.artifact_ref WHERE t.run_id=? AND t.scope=? AND t.operation_key=? LIMIT 1", (run_id, scope, op_key)).fetchone()
    if row is None:
        return None
    prov = json.loads(row["provenance_json"]) if row["provenance_json"] else {}
    raw_pkg = prov.get("reader_package_digests", {})
    row_view = {**prov, "parent_artifact_refs": json.loads(row["parent_refs_json"]), "script_sha256": row["script_sha256"], "output_filename": row["output_filename"], "media_type": row["media_type"], "input_roles": prov.get("input_roles") or {}, "reader_package_digests": raw_pkg if isinstance(raw_pkg, dict) else None}
    sig = {k: row_view.get(k) for k in _SIG_KEYS}
    req_cmp = {k: req_sig.get(k) for k in _SIG_KEYS}
    # Enforce controlled runtime environment digest on new rows while keeping legacy rows readable.
    env_mismatch = bool(
        prov.get("runtime_env_sha256")
        and req_sig.get("runtime_env_sha256")
        and prov.get("runtime_env_sha256") != req_sig.get("runtime_env_sha256")
    )
    if sig["reader_package_digests"] is None or req_cmp["reader_package_digests"] is None or sig != req_cmp or env_mismatch:
        raise IdempotencyConflict("operation_key was already used for a different or unverifiable gx_python_transform request", details={"operation_key": op_key})
    # Re-verify current source retraction & origin eligibility BEFORE returning cached hit.
    _require_no_retracted_transform_inputs(
        conn, run_id, [*(sig["parent_artifact_refs"] or ()), row["artifact_ref"]], recipient=recipient,
    )
    if ref := prov.get("reuse_code_from"):
        from . import derived_handoff
        require_no_retracted_transforms(conn, run_id, [ref], recipient=recipient)
        derived_handoff.require_origins(conn, run_id, [ref], recipient=recipient, owner=identity, visible=visible or ())
    src = {k: prov[k] for k in ("reuse_code_from", "draft_ref", "draft_sha256", "source_identity_sha256", "input_binding_mode") if prov.get(k)}
    return {"transform_id": row["transform_id"], "artifact_ref": row["artifact_ref"], "sha256": row["artifact_sha256"], "bytes": row["bytes"], "media_type": row["media_type"], "output_filename": row["output_filename"], "artifact_class": ARTIFACT_CLASS, "kind": ARTIFACT_KIND, "parent_artifact_refs": sig["parent_artifact_refs"], "parent_sha256s": json.loads(row["parent_sha256s_json"]), "script_sha256": row["script_sha256"], **({"input_roles": sig["input_roles"]} if sig["input_roles"] else {}), **({"object_type": sig["object_type"]} if sig["object_type"] else {}), **({"formal_metric_verification": prov["formal_metric_verification"]} if prov.get("formal_metric_verification") else {}), **({"runtime_env_sha256": prov["runtime_env_sha256"]} if prov.get("runtime_env_sha256") else {}), **src, "reused": True}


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
    failures = schema.validate(args, tool_spec(allow_reuse=True, allow_draft_ref=True)["inputSchema"])
    if failures:
        raise SchemaInvalid("Invalid arguments to gx_python_transform: " + ", ".join(failures))
    output_filename, inferred_media = _validate_output_filename(args["output_filename"])
    media_type = args.get("media_type") or inferred_media
    code_sources = [k for k in ("code", "reuse_code_from", "draft_ref") if args.get(k) is not None]
    if len(code_sources) != 1 or not args.get(code_sources[0]):
        raise SchemaInvalid("Supply exactly one of code, reuse_code_from, or draft_ref.", details={"field": "code"})
    method_ref, draft_ref = args.get("reuse_code_from"), args.get("draft_ref")
    input_refs = list(args["inputs"])
    if len(set(input_refs)) != len(input_refs):
        raise SchemaInvalid(
            "inputs must list distinct physical artifact_refs; use input_roles to bind multiple roles to the same artifact_ref",
            details={"field": "inputs", "reason": "duplicate_physical_input_ref"},
        )
    input_roles = _resolve_input_roles(args.get("input_roles"), input_refs)
    output_object_type = (
        capability_contract.validate_object_type(args["output_object_type"], where="output_object_type")
        if "output_object_type" in args and args["output_object_type"] is not None
        else None
    )
    op_key = args.get("operation_key")
    domain_packs = _discover_domain_packs()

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
    _require_no_retracted_transform_inputs(conn, run_id, input_refs, recipient=actor_thread_id or thread_id)

    from ..artifacts.service import object_types_for_refs
    input_object_types = object_types_for_refs(conn, run_id, input_refs)

    source: dict[str, Any] = {}
    if draft_ref:
        from . import harness_policy, project_drafts, v621_policy
        if actor_kind != "root" or scope != "run" or not harness_policy.current(conn, run_id) or not v621_policy.science_execution(conn, run_id):
            raise ScopeDenied("draft_ref is restricted to the direct Run Lead on current-policy studies", details={"field": "draft_ref"})
        grant, code = project_drafts.verify_run_draft(conn, run_id, draft_ref)
        slot_mts, _ = project_drafts._parent_slot_metadata(conn, grant)
        draft_slot_sigs = [
            {
                "object_type": s.get("object_type"),
                "media_type": str(slot_mts[i]).lower() if i < len(slot_mts) else "",
            }
            for i, s in enumerate(grant["declared_input_slots"])
        ]
        cand_sigs = [_effective_artifact_sig(ArtifactService(conn), r, input_object_types) for r in input_refs]
        input_refs, input_roles, binding_mode = _bind_draft_inputs(
            grant["declared_input_slots"],
            input_refs,
            input_roles,
            input_object_types,
            slot_sigs=draft_slot_sigs,
            cand_sigs=cand_sigs,
            return_mode=True,
        )
        source = {
            "draft_ref": draft_ref,
            "draft_sha256": grant["draft_sha256"],
            "source_identity_sha256": grant["source_identity_sha256"],
            "input_binding_mode": binding_mode,
        }
    elif method_ref:
        code, input_refs, input_roles, binding_mode = _reuse_script(
            conn, task, thread_id, lease_id, method_ref, input_refs, input_roles, input_object_types, actor_kind, visible,
        )
        source = {"reuse_code_from": method_ref, "input_binding_mode": binding_mode}
    else:
        code = args["code"]
    runtime_env = runtime_environment_identity()
    script_sha, pkg_start = hashlib.sha256(code.encode("utf-8")).hexdigest(), _script_pkg_digests(code, domain_packs)
    formal_sub_sha = ids.sha256_of_obj(args["formal_metric_submission"]) if args.get("formal_metric_submission") is not None else None
    req_sig = {"parent_artifact_refs": input_refs, "reuse_code_from": method_ref, "draft_ref": draft_ref, "draft_sha256": source.get("draft_sha256"), "script_sha256": script_sha, "output_filename": output_filename, "media_type": media_type, "input_roles": input_roles, "object_type": output_object_type, "reader_package_digests": pkg_start, "formal_metric_submission_sha256": formal_sub_sha, "runtime_env_sha256": runtime_env["lock_sha256"]}
    identity_ctx = {"run_id": run_id, "task_id": task_id, "lease_id": lease_id, "thread_id": thread_id, "scope": scope}
    if op_key and _match_idempotent(conn, run_id, scope, op_key, req_sig, recipient=actor_thread_id or thread_id, identity=identity_ctx, visible=visible) is not None:
        return {"reused": True, "run_id": run_id, "scope": scope, "task_id": task_id, "lease_id": lease_id, "operation_key": op_key, "draft_ref": draft_ref, "draft_sha256": source.get("draft_sha256"), "reuse_code_from": method_ref, "req_sig": req_sig, "thread_id": thread_id, "actor_thread_id": actor_thread_id, "visible_refs": sorted(visible)}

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
        meta_dir = root / "meta"
        out_dir = root / "out"
        home_dir = root / "tmp"
        in_dir.mkdir(mode=0o700)
        meta_dir.mkdir(mode=0o700)
        out_dir.mkdir(mode=0o700)
        home_dir.mkdir(mode=0o700)

        sanitized_bases: list[str] = []
        display_metas: list[dict[str, Any]] = []
        for idx, (meta, _data) in enumerate(raw_inputs):
            dmeta = assets.display_metadata(meta["artifact_ref"], fallback_name=f"input_{idx}")
            display_metas.append(dmeta)
            sanitized_bases.append(dmeta["logical_name"] or f"input_{idx}")
        real_bases = set(sanitized_bases)
        used_aliases: set[str] = set()
        for idx, ((meta, data), base, dmeta) in enumerate(zip(raw_inputs, sanitized_bases, display_metas, strict=True)):
            alias = base
            if alias in used_aliases:
                alias = f"{idx}_{base}"
                if alias in used_aliases or alias in real_bases:
                    slot_n = idx
                    while f"slot{slot_n}_{base}" in used_aliases or f"slot{slot_n}_{base}" in real_bases:
                        slot_n += 1
                    alias = f"slot{slot_n}_{base}"
            used_aliases.add(alias)
            slot_dir = in_dir / f"slot_{idx}"
            slot_dir.mkdir(mode=0o700)
            target = slot_dir / base
            target.write_bytes(data)
            target.chmod(0o444)
            src_ot = input_object_types.get(meta["artifact_ref"])
            staged_meta.append(
                {
                    "index": idx,
                    "artifact_ref": meta["artifact_ref"],
                    "path": str(target),
                    "filename": alias,
                    "logical_name": base,
                    "rel_path": meta.get("rel_path") or base,
                    "media_type": meta.get("media_type") or "",
                    "kind": meta.get("kind") or "",
                    "sha256": meta["sha256"],
                    "bytes": len(data),
                    **({"role": dmeta["source_role"]} if dmeta.get("source_role") else {}),
                    **({"source": dmeta["source"]} if dmeta.get("source") else {}),
                    **({"object_type": src_ot} if src_ot else {}),
                }
            )
        manifest_path = meta_dir / "inputs_manifest.json"
        manifest_path.write_text(json.dumps(staged_meta, indent=2), encoding="utf-8")
        manifest_path.chmod(0o444)

        roles_env: dict[str, str] = {}
        if input_roles:
            roles_path = meta_dir / "input_roles.json"
            roles_path.write_text(json.dumps(input_roles, indent=2), encoding="utf-8")
            roles_path.chmod(0o444)
            roles_env["GX_INPUT_ROLES_JSON"] = str(roles_path)

        user_script = root / "_user_transform.py"
        user_script.write_text(code, encoding="utf-8")
        user_script.chmod(0o444)

        runner_script = root / "_runner.py"
        runner_script.write_text(_RUNNER_TEMPLATE, encoding="utf-8")
        runner_script.chmod(0o444)

        expected_out = out_dir / output_filename
        domain_lib_dirs = os.pathsep.join(domain_packs["pythonpaths"])
        clean_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "HOME": str(home_dir),
            "TMPDIR": str(home_dir),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
            **{
                k: os.environ[k]
                for k in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS")
                if k in os.environ
            },
            "GX_INPUTS_JSON": str(manifest_path),
            "GX_INPUT_DIR": str(in_dir),
            "GX_OUTPUT_DIR": str(out_dir),
            "GX_OUTPUT_PATH": str(expected_out),
            **roles_env,
            **({"GX_DOMAIN_LIB_DIRS": domain_lib_dirs} if domain_lib_dirs else {}),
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
            if draft_ref and actor_kind == "root" and scope == "run":
                _record_draft_execution_failure(
                    conn,
                    run_id=run_id,
                    thread_id=thread_id,
                    turn_id=turn_id,
                    call_id=call_id,
                    draft_id=draft_ref,
                    draft_sha256=str(source.get("draft_sha256") or ""),
                    input_refs=input_refs,
                    input_roles=input_roles,
                    reason="transform_timeout",
                    returncode=None,
                )
            raise SchemaInvalid(
                f"gx_python_transform timed out after {TIMEOUT_SECONDS}s",
                details={"reason": "transform_timeout", "timeout_seconds": TIMEOUT_SECONDS},
            ) from exc

        if proc.returncode != 0:
            if draft_ref and actor_kind == "root" and scope == "run":
                _record_draft_execution_failure(
                    conn,
                    run_id=run_id,
                    thread_id=thread_id,
                    turn_id=turn_id,
                    call_id=call_id,
                    draft_id=draft_ref,
                    draft_sha256=str(source.get("draft_sha256") or ""),
                    input_refs=input_refs,
                    input_roles=input_roles,
                    reason="transform_script_failed",
                    returncode=proc.returncode,
                )
            from ..research import screening

            raw_stderr, _ = screening.redact(proc.stderr or "")
            raw_stdout, _ = screening.redact(proc.stdout or "")
            primary = raw_stderr.strip() or raw_stdout.strip()
            extra_details: dict[str, Any] = {}
            if "ModuleNotFoundError" in raw_stderr or "ImportError" in raw_stderr:
                avail = warm_runtime_hint_cache()
                extra_details["available_packages"] = avail
                if mm := _MISSING_MOD_RE.search(raw_stderr):
                    extra_details["missing_module"] = mm.group(1)
            msg = f"gx_python_transform script exited with status {proc.returncode}: {_head_tail_excerpt(primary, 500)}"
            if extra_details.get("available_packages"):
                pkgs_str = ", ".join(f"{k}=={v}" for k, v in sorted(extra_details["available_packages"].items()))
                msg += f" (available offline packages: {pkgs_str})"
            raise SchemaInvalid(
                msg,
                details={
                    "reason": "transform_script_failed",
                    "returncode": proc.returncode,
                    "stderr_excerpt": _head_tail_excerpt(raw_stderr, 1000),
                    "stdout_excerpt": _head_tail_excerpt(raw_stdout, 1000),
                    **extra_details,
                },
            )
        stdout = (proc.stdout or "")[:MAX_STDIO_CHARS]
        stderr = (proc.stderr or "")[:MAX_STDIO_CHARS]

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
            providers=domain_packs["providers"],
        )
    if pkg_start is not None and _script_pkg_digests(code, domain_packs) != pkg_start:
        raise ScopeDenied("Script dependency content changed during transform execution", details={"reason": "transform_dependency_mutated"})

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
        "input_roles": input_roles,
        "output_object_type": output_object_type,
        "domain_packs_digest": domain_packs["digest"],
        "runtime_env_sha256": runtime_env["lock_sha256"],
        "runtime_python": runtime_env["python"],
        "req_sig": req_sig,
        "script_sha256": script_sha,
        "visible_refs": sorted(visible),
        **source,
        "data": out_bytes,
        "sha256": hashlib.sha256(out_bytes).hexdigest(),
        "stdout_excerpt": stdout[:1000],
        "formal_metric_verification": formal_verification,
    }


def commit(conn, prepared: dict[str, Any]) -> dict[str, Any]:
    """Persist the derived_transform artifact and provenance inside the native receipt transaction."""
    run_id, scope = prepared["run_id"], prepared["scope"]
    eff_thread = prepared.get("actor_thread_id") or prepared.get("thread_id") or "LEAD"
    _require_no_retracted_transform_inputs(
        conn,
        run_id,
        (prepared.get("req_sig") or {}).get("parent_artifact_refs") or prepared.get("parent_artifact_refs") or (),
        recipient=eff_thread,
    )
    if prepared.get("draft_ref"):
        from . import project_drafts
        project_drafts.verify_run_draft(conn, run_id, prepared["draft_ref"], expected_sha256=prepared.get("draft_sha256"))
    id_ctx = (
        {"run_id": run_id, "task_id": prepared["task_id"], "lease_id": prepared["lease_id"],
         "thread_id": prepared["thread_id"], "scope": scope}
        if prepared.get("task_id") and prepared.get("lease_id") and prepared.get("thread_id")
        else None
    )
    vis_set = set(prepared.get("visible_refs") or ())
    if prepared.get("operation_key") and (hit := _match_idempotent(conn, run_id, scope, prepared["operation_key"], prepared["req_sig"], recipient=eff_thread, identity=id_ctx, visible=vis_set)) is not None:
        return hit
    if prepared.get("reused"):
        raise IdempotencyConflict("Cached transform record disappeared before commit", details={"operation_key": prepared.get("operation_key")})
    actor_kind = prepared.get("actor_kind") or "root"
    eff_turn = prepared.get("actor_turn_id") or prepared["turn_id"]
    eff_call = prepared.get("actor_call_id") or prepared["call_id"]
    transform_id = "xform_" + ids.sha256_of_obj([
        run_id, scope, eff_thread, eff_turn, eff_call,
    ])[:24]
    source = {k: prepared[k] for k in ("draft_ref", "draft_sha256", "source_identity_sha256", "input_binding_mode") if prepared.get(k)}
    if ref := prepared.get("reuse_code_from"):
        from . import derived_handoff
        require_no_retracted_transforms(conn, run_id, [ref], recipient=eff_thread)
        derived_handoff.require_origins(conn, run_id, [ref], recipient=eff_thread, owner=id_ctx, visible=vis_set)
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
        **({"input_roles": prepared["input_roles"]} if prepared.get("input_roles") else {}),
        **({"object_type": prepared["output_object_type"]} if prepared.get("output_object_type") else {}),
        **({"domain_packs_digest": prepared["domain_packs_digest"]} if prepared.get("domain_packs_digest") else {}),
        **({"runtime_env_sha256": prepared["runtime_env_sha256"]} if prepared.get("runtime_env_sha256") else {}),
        **({"runtime_python": prepared["runtime_python"]} if prepared.get("runtime_python") else {}),
        **({"reader_package_digests": "unverified" if rpd is None else rpd} if (rpd := prepared["req_sig"]["reader_package_digests"]) is None or rpd else {}),
        **({"formal_metric_submission_sha256": fss} if (fss := prepared["req_sig"]["formal_metric_submission_sha256"]) else {}),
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
        **({"input_roles": prepared["input_roles"]} if prepared.get("input_roles") else {}),
        **({"object_type": prepared["output_object_type"]} if prepared.get("output_object_type") else {}),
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
        **({"input_roles": prepared["input_roles"]} if prepared.get("input_roles") else {}),
        **({"object_type": prepared["output_object_type"]} if prepared.get("output_object_type") else {}),
        "script_sha256": prepared["script_sha256"],
        **({"runtime_env_sha256": prepared["runtime_env_sha256"]} if prepared.get("runtime_env_sha256") else {}),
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


def reconnection_friction_metrics(conn, run_id: str) -> dict[str, Any]:
    """Compute Phase 21 reconnection friction telemetry purely from existing tables (zero new tables)."""
    direct_calls = 0
    reuse_calls = 0
    draft_calls = 0
    verbatim_reposts = 0
    seen_scripts_by_scope: dict[str, set[str]] = {}

    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_derived_transforms'").fetchone():
        rows = conn.execute(
            """SELECT t.scope, t.script_sha256, n.request_json
               FROM p0_derived_transforms t
               LEFT JOIN p0_v6_native_calls n USING(thread_id, turn_id, call_id)
               WHERE t.run_id=?
               ORDER BY t.rowid ASC""",
            (run_id,),
        ).fetchall()
        for r in rows:
            try:
                req = json.loads(r["request_json"]) if r["request_json"] else {}
            except Exception:
                req = {}
            args = req.get("arguments") if isinstance(req, dict) else {}
            if not isinstance(args, dict):
                args = {}
            scope_key = str(r["scope"] or "run")
            sha = str(r["script_sha256"] or "")
            if args.get("draft_ref"):
                draft_calls += 1
            elif args.get("reuse_code_from"):
                reuse_calls += 1
            else:
                direct_calls += 1
                if sha and sha in seen_scripts_by_scope.setdefault(scope_key, set()):
                    verbatim_reposts += 1
            if sha:
                seen_scripts_by_scope.setdefault(scope_key, set()).add(sha)

    pending_script_slots = 0
    rebind_ambiguity_refusals = 0
    counted_refusal_keys: set[tuple[str, str, str]] = set()
    if (
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_root_calls'").fetchone()
        and conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_roots'").fetchone()
    ):
        for r in conn.execute(
            """SELECT DISTINCT c.thread_id, c.turn_id, c.call_id, c.result_json, n.request_json
               FROM p0_root_calls c
               JOIN p0_v6_native_calls n USING(thread_id, turn_id, call_id)
               JOIN p0_roots rt ON rt.thread_id=c.thread_id
               WHERE rt.run_id=?""",
            (run_id,),
        ):
            try:
                req = json.loads(r["request_json"]) if r["request_json"] else {}
                res = json.loads(r["result_json"]) if r["result_json"] else {}
            except Exception:
                continue
            tool = req.get("tool") if isinstance(req, dict) else None
            if tool == "gx_query_catalog" and isinstance(res, dict):
                hv = res.get("hybrid_workflow_view")
                if isinstance(hv, dict) and isinstance(hv.get("unsatisfied_input_slots"), list):
                    pending_script_slots += len(hv["unsatisfied_input_slots"])
            elif tool == TOOL_NAME and isinstance(res, dict):
                if res.get("reason") == "ambiguous_reuse_input_binding":
                    key = (str(r["thread_id"] or ""), str(r["turn_id"] or ""), str(r["call_id"] or ""))
                    if key not in counted_refusal_keys:
                        counted_refusal_keys.add(key)
                        rebind_ambiguity_refusals += 1

    # Also read native callback refusal diagnostics from p0_response_tools (where rejected prepare() calls land).
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_response_tools'").fetchone():
        cols = {row[1] for row in conn.execute("PRAGMA table_info(p0_response_tools)")}
        if "diagnostic_json" in cols:
            source_filter = "AND source IN ('GX', 'GX_UNLINKED')" if "source" in cols else ""
            for r in conn.execute(
                f"SELECT thread_id, turn_id, call_id, diagnostic_json FROM p0_response_tools "
                f"WHERE run_id=? AND tool=? {source_filter} ORDER BY rowid ASC",
                (run_id, TOOL_NAME),
            ):
                key = (str(r["thread_id"] or ""), str(r["turn_id"] or ""), str(r["call_id"] or ""))
                if key in counted_refusal_keys:
                    continue
                raw_diag = r["diagnostic_json"]
                if not raw_diag:
                    continue
                try:
                    diag = json.loads(raw_diag)
                except Exception:
                    continue
                if isinstance(diag, dict) and diag.get("reason") == "ambiguous_reuse_input_binding":
                    counted_refusal_keys.add(key)
                    rebind_ambiguity_refusals += 1

    draft_failures = 0
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone():
        row = conn.execute(
            "SELECT COUNT(*) FROM events WHERE run_id=? AND kind=?", (run_id, EVENT_DRAFT_FAILED)
        ).fetchone()
        draft_failures = int(row[0]) if row else 0

    return {
        "run_id": run_id,
        "direct_code_calls": direct_calls,
        "reuse_code_calls": reuse_calls,
        "draft_ref_calls": draft_calls,
        "verbatim_script_reposts": verbatim_reposts,
        "pending_script_slots": pending_script_slots,
        "rebind_ambiguity_refusals": rebind_ambiguity_refusals,
        "draft_execution_failures": draft_failures,
    }
