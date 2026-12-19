"""Actionable first-miss prerequisite receipts and persistent cross-seat PrerequisiteBlock.

On the first recognizable missing-input / contract-mismatch refusal in gx_decide_revision:
1. Identifies which node/draft is missing which artifact/contract (node_ref, capability@version,
   input port, expected contract).
2. Lists currently visible relevant materials (real artifact_ref, filename, origin, media_type/kind,
   top relevant entries + entry point to list the rest).
3. Computes actionable conversion entry points dynamically from the actual installed catalog and
   gx_python_transform (pre-filled with visible artifact_refs), plus alternative direct routes if
   another authorized method can directly consume current materials, or states what is still missing.

Identical requests reuse the saved receipt without consuming a retry.
Within the same Run + authorization view + logical missing prerequisite across seats, at most
2 materially changed correction retries are allowed; if still missing, a persistent
PrerequisiteBlock is recorded and survives seat changes, restarts, and reconnects.
Re-evaluation triggers ONLY on relevant input content, available transforms, permissions, or
admission-affecting resource changes — adding unrelated literature never resets the count or
clears the block. Blocking affects ONLY the blocked dependency; transforms and ready branches
continue normally. Pure field-spelling errors with complete materials return valid_syntax directly.
"""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

from ..artifacts.tabular import parsed_content_type
from .. import budgets
from ..artifacts import ArtifactService
from ..capabilities import manifest, registry
from ..domain import clock, ids
from ..errors import SchemaInvalid
from ..jobs.service import JobService
from ..persistence import store
from . import atomic_select, budget_pool, catalog_index, python_transform, v624_operations

EVENT_MISSING = "v625.prerequisite.missing"
EVENT_BLOCKED = "v625.prerequisite.blocked"
MAX_MATERIAL_RETRIES = 2

# Non-material internal artifact kinds excluded from visible-material listings and fingerprints
_INTERNAL_KINDS = frozenset({
    "research_brief",
    "research_decision",
    "v6_claim_proposal",
    "v62_public_method_spec",
    "research_knowledge_skill_card",
    "job_stdout",
    "job_stderr",
    "job_input_manifest",
    "module_report_bundle",
})

# Literature / narrative source kinds that do NOT satisfy structured compute/data input ports
_LITERATURE_KINDS = frozenset({
    "v62_source_extraction",
    "v62_evidence_review",
    "operator_source",
    "source_blob",
    "literature_summary",
    "literature_record",
    "literature_note",
    "literature_attachment",
    "paper_attachment",
    "text_archive",
    "social_source",
})

_OP_ALIASES = {
    "run_job": "add_node",
    "run_node": "add_node",
    "submit_job": "add_node",
    "dispatch": "add_node",
    "dispatch_node": "add_node",
    "create_node": "add_node",
    "add_job": "add_node",
    "create_branch": "open_branch",
    "add_branch": "open_branch",
    "close": "close_run",
}

_ADD_NODE_FIELD_ALIASES = v624_operations.ADD_NODE_FIELD_ALIASES

_INLINE_DATA_FIELDS = frozenset({
    "data", "payload", "inline_inputs", "input_data", "input_values", "request", "body", "content",
})

_STRUCTURE_EXTS = frozenset({".cif", ".mmcif", ".pdb"})
_SEQUENCE_EXTS = frozenset({".fasta", ".fa", ".faa", ".fna", ".a3m", ".seq"})
_JSON_EXTS = frozenset({".json", ".jsonl"})
_TABLE_EXTS = frozenset({".csv", ".tsv"})


def _material_format(media_type):
    subtype = parsed_content_type(media_type).get_content_subtype()
    if subtype == "json" or subtype.endswith("+json"):
        return "json"
    # Common prefixes and vendor trees still denote the same coordinate representation.
    if subtype.rsplit(".", 1)[-1].removeprefix("x-") in {"cif", "mmcif", "pdb", "pdbx"}:
        return "structure"
    return subtype


def _table_exists(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_prerequisite_blocks'"
        ).fetchone()
        is not None
    )


def _contract_profile(method: dict[str, Any], role: str) -> dict[str, Any]:
    """Derive generic contract traits purely from the capability manifest (zero domain hardcoding)."""
    card_domain = (method.get("method_card") or {}).get("applicable_domain") or {}
    prov_domain = method.get("applicable_domain") or {}
    role_info: dict[str, Any] = {}
    raw_roles = method.get("input_roles")
    if isinstance(raw_roles, dict) and isinstance(raw_roles.get(role), dict):
        role_info.update(raw_roles[role])
    elif isinstance(raw_roles, list):
        for entry in raw_roles:
            if isinstance(entry, dict) and (entry.get("role") == role or entry.get("name") == role):
                role_info.update(entry)
                break
    for dom in (card_domain, prov_domain):
        if not isinstance(dom, dict):
            continue
        if isinstance(dom.get(role), dict):
            role_info.update(dom[role])
        if isinstance(dom.get("inputs"), dict) and isinstance(dom["inputs"].get(role), dict):
            role_info.update(dom["inputs"][role])
    accepts = str(role_info.get("accepts") or role_info.get("description") or "").strip()
    formats = role_info.get("media_types") or []
    if isinstance(formats, str):
        formats = [formats]
    declared = [parsed_content_type(m).get_content_type() for m in [role_info.get("media_type"), *formats] if isinstance(m, str)]
    lower = " ".join((role, accepts, *declared)).lower()
    role_l = role.lower()
    explicit_json_media = any(_material_format(m) == "json" for m in declared)
    _NON_STRUCT_JSON_ROLES = {
        "parent_cohort", "cohort", "candidate_cohort", "target_spec",
        "evaluation_criteria", "criteria", "request", "config", "manifest",
        "target_msa_data", "msa_data", "data_json",
    }
    _EXPLICIT_STRUCTURE_ROLES = {
        "structure", "target_structure", "predicted_structure", "refolded_complex",
        "complex", "coordinate", "coordinates", "pdb", "mmcif", "cif",
        "receptor_structure", "binder_structure", "backbone",
    }
    _TEXT_SOURCE_ROLES = {
        "source", "text", "document", "passage", "manuscript", "paper",
        "article", "literature", "notes", "text_source", "literature_source",
    }
    expects_literature = any(tok in lower for tok in ("literature", "citation", "paper", "article", "webpage", "url", "social"))
    # Explicit coordinate structure ports (e.g. in.structure on af3-macrocycle-cofold-eval@1)
    # remain structure ports even when their prose mentions companion files like "optional data.json".
    is_explicit_struct_port = (role_l in _EXPLICIT_STRUCTURE_ROLES) and not explicit_json_media
    expects_json = (
        explicit_json_media
        or (not is_explicit_struct_port and "json" in lower)
    )
    expects_structure = is_explicit_struct_port or (
        role_l not in _NON_STRUCT_JSON_ROLES
        and role_l not in _TEXT_SOURCE_ROLES
        and not expects_json
        and any(tok in lower for tok in ("mmcif", ".cif", "pdb", "structure", "coordinate"))
    )
    expects_sequence = any(tok in lower for tok in ("fasta", "a3m", "sequence"))
    expects_text_source = (
        role_l in _TEXT_SOURCE_ROLES
        or any(tok in lower for tok in ("text/plain", "text/markdown", "text source", "plain text", "markdown", "passage", "document"))
        or expects_literature
    ) and not expects_structure
    strict_json_only = expects_json and not expects_structure and not expects_sequence and not expects_text_source
    is_prediction_port = (
        role in ("prediction", "model_prediction", "predicted_structure", "prediction_evidence")
        or role_info.get("requires_nature") == "model_prediction"
    )
    return {
        "role": role,
        "input_port": f"in.{role}",
        "accepts": accepts or f"Input artifact satisfying role '{role}' for {method.get('capability_id')}@{method.get('version')}",
        "expects_json": expects_json,
        "strict_json_only": strict_json_only,
        "expects_structure": expects_structure,
        "expects_sequence": expects_sequence,
        "expects_literature": expects_literature,
        "expects_text_source": expects_text_source,
        "is_prediction_port": is_prediction_port,
        "family": (method.get("method_card") or {}).get("family") or "",
    }


def validate_port_contracts(
    conn: sqlite3.Connection,
    run_id: str,
    capability: str,
    method: dict[str, Any],
    roles: list[str],
    refs: list[str],
    producers: dict[str, str],
) -> None:
    """Fast generic contract validation on concrete artifact inputs before Job submission."""
    assets = ArtifactService(conn)
    for idx, (role, ref) in enumerate(zip(roles, refs)):
        if ref in producers:
            continue
        meta = assets.describe(ref)
        profile = _contract_profile(method, role)
        filename = Path(meta.get("rel_path") or "").name
        ext = Path(filename).suffix.lower()
        media = parsed_content_type(meta.get("media_type")).get_content_type()

        if profile["expects_structure"] and not profile["expects_text_source"] and not profile["expects_sequence"] and not profile["expects_json"]:
            kind_l = (meta.get("kind") or "").lower()
            fname_l = filename.lower()
            is_struct_ext = fname_l.endswith((".cif", ".mmcif", ".pdb", ".ent", ".cif.gz", ".mmcif.gz", ".pdb.gz"))
            is_struct_media = any(tok in media for tok in ("mmcif", "pdb", "cif"))
            if kind_l in _LITERATURE_KINDS or (not is_struct_ext and not is_struct_media):
                raw_head = b""
                try:
                    raw_head = assets.read_bytes(ref, expected_sha256=meta["sha256"])[:4096]
                except Exception:
                    raw_head = b""
                head_txt = raw_head.decode("utf-8", errors="ignore")
                has_coord_markers = (
                    "_atom_site." in head_txt
                    or head_txt.lstrip().startswith("data_")
                    or any(line.startswith(("ATOM  ", "HETATM", "HEADER", "CRYST1", "MODEL ")) for line in head_txt.splitlines()[:40])
                )
                if not has_coord_markers:
                    raise SchemaInvalid(
                        f"{capability} port {profile['input_port']} expects structure coordinates (mmCIF/PDB), "
                        f"but {ref} ({filename or kind_l}, {media or ext or 'non-structure'}) is not a coordinate file.",
                        details={
                            "reason": "input_contract_mismatch",
                            "capability": capability,
                            "role": role,
                            "input_port": profile["input_port"],
                            "input_index": idx,
                            "artifact_ref": ref,
                            "expected_contract": profile["accepts"],
                        },
                    )
        if profile["strict_json_only"]:
            is_json_meta = media == "application/json" or media.endswith("+json") or ext == ".json"
            raw = assets.read_bytes(ref, expected_sha256=meta["sha256"])
            parsed_doc = None
            try:
                parsed_doc = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                parsed_doc = None
            if not isinstance(parsed_doc, (dict, list)):
                raise SchemaInvalid(
                    f"{capability} port {profile['input_port']} expects JSON matching its contract, "
                    f"but {ref} ({filename}, {media or ext or 'non-JSON'}) is not valid JSON.",
                    details={
                        "reason": "input_contract_mismatch",
                        "capability": capability,
                        "role": role,
                        "input_port": profile["input_port"],
                        "input_index": idx,
                        "artifact_ref": ref,
                        "expected_contract": profile["accepts"],
                    },
                )
            # If the method's contract explicitly describes a JSON document with "sequences"
            # (e.g., sequence-list request JSON) and the supplied JSON dict lacks it, flag early.
            accepts_low = profile["accepts"].lower()
            if (
                isinstance(parsed_doc, dict)
                and role == "request"
                and ("sequences" in accepts_low or "chains to search" in accepts_low)
                and "sequences" not in parsed_doc
            ):
                raise SchemaInvalid(
                    f"{capability} port {profile['input_port']} expects a JSON request containing 'sequences', "
                    f"but {ref} ({filename}) has top-level keys {sorted(parsed_doc.keys())[:10]}.",
                    details={
                        "reason": "input_contract_mismatch",
                        "capability": capability,
                        "role": role,
                        "input_port": profile["input_port"],
                        "input_index": idx,
                        "artifact_ref": ref,
                        "expected_contract": profile["accepts"],
                    },
                )


def detect_field_spelling_fix(
    decision: Any,
    error: SchemaInvalid,
    *,
    wire_body: dict[str, Any] | None = None,
    visible_refs: set[str] | None = None,
) -> dict[str, Any] | None:
    """If a decision failed solely due to misspelled field/op names while materials are complete, return valid_syntax."""
    if not isinstance(decision, dict) or not isinstance(decision.get("ops"), list):
        return None
    fixed = deepcopy(decision)
    changed = False
    inline_data_attempted = False
    corrected_ops: list[dict[str, Any]] = []
    for op in fixed["ops"]:
        if not isinstance(op, dict):
            return None
        new_op = dict(op)
        raw_op = new_op.get("op")
        if isinstance(raw_op, str) and raw_op in _OP_ALIASES:
            new_op["op"] = _OP_ALIASES[raw_op]
            changed = True
        if new_op.get("op") == "add_node":
            for bad, good in _ADD_NODE_FIELD_ALIASES.items():
                if bad in new_op and good not in new_op:
                    val = new_op.pop(bad)
                    if good == "inputs" and isinstance(val, str):
                        val = [val]
                    new_op[good] = val
                    changed = True
            for bad in list(new_op):
                if bad in _INLINE_DATA_FIELDS:
                    inline_data_attempted = True
                    new_op.pop(bad, None)
        corrected_ops.append(new_op)
    if not changed or inline_data_attempted:
        return None
    fixed["ops"] = corrected_ops
    # Verify the corrected decision actually satisfies the wire shape
    if wire_body is not None:
        from . import v6_graph
        try:
            v6_graph._shape(fixed, wire_body)
        except SchemaInvalid:
            return None
    # Verify supplied artifact inputs are already visible (materials complete)
    if visible_refs is not None:
        local_nodes = {op.get("node") for op in corrected_ops if isinstance(op.get("node"), str)}
        for op in corrected_ops:
            if op.get("op") == "add_node":
                inps = op.get("inputs")
                if not isinstance(inps, list) or not inps:
                    return None
                if any(r not in visible_refs and r not in local_nodes for r in inps):
                    return None
    return fixed


def _visible_material_records(
    conn: sqlite3.Connection,
    run_id: str,
    visible_refs: set[str],
    snapshot: dict[str, Any],
) -> list[dict[str, Any]]:
    if not visible_refs:
        return []
    material_labels: dict[str, dict[str, Any]] = {}
    for item in snapshot.get("materials", ()):
        if isinstance(item, dict) and item.get("artifact_ref"):
            material_labels[item["artifact_ref"]] = item
    for item in snapshot.get("observations", ()):
        if isinstance(item, dict) and item.get("artifact_ref"):
            material_labels.setdefault(item["artifact_ref"], item)

    placeholders = ",".join("?" for _ in visible_refs)
    rows = conn.execute(
        f"SELECT artifact_ref, rel_path, kind, media_type, origin, bytes, sha256, job_id, provenance_json "
        f"FROM artifacts WHERE run_id=? AND published=1 AND artifact_ref IN ({placeholders}) ORDER BY rowid DESC",
        (run_id, *sorted(visible_refs)),
    ).fetchall()
    records: list[dict[str, Any]] = []
    for row in rows:
        kind = row["kind"] or ""
        if kind in _INTERNAL_KINDS:
            continue
        rel = row["rel_path"] or ""
        filename = Path(rel).name or row["artifact_ref"]
        ext = Path(filename).suffix.lower()
        mat = material_labels.get(row["artifact_ref"]) or {}
        origin = row["origin"] or ""
        source = (
            "gx_python_transform"
            if kind == python_transform.ARTIFACT_KIND
            else (f"job:{row['job_id']}" if row["job_id"] else (mat.get("source") or mat.get("role") or origin))
        )
        records.append(
            {
                "artifact_ref": row["artifact_ref"],
                "filename": filename,
                "ext": ext,
                "origin": origin,
                "source": source,
                "kind": kind,
                "media_type": row["media_type"] or "",
                "bytes": row["bytes"],
                "sha256": row["sha256"],
                "role": mat.get("role") or "",
            }
        )
    return records


def _is_literature_record(rec: dict[str, Any]) -> bool:
    kind = (rec.get("kind") or "").lower()
    if kind in _LITERATURE_KINDS or "source_" in kind or "literature" in kind or "review" in kind:
        return True
    role = (rec.get("role") or "").lower()
    if role in ("literature", "paper", "article", "citation"):
        return True
    return False


def _is_relevant_record(rec: dict[str, Any], profile: dict[str, Any]) -> bool:
    """Filter out unrelated literature when determining context fingerprints for non-literature ports."""
    if not profile["expects_literature"] and _is_literature_record(rec):
        return False
    # Generic observation artifacts whose kind is 'observation' and contain pure literature/citation notes
    # are excluded unless they are structured data/sequences/structures/derived transforms.
    if not profile["expects_literature"] and rec.get("kind") == "observation":
        ext = rec.get("ext", "")
        if ext not in (_JSON_EXTS | _STRUCTURE_EXTS | _SEQUENCE_EXTS | _TABLE_EXTS):
            return False
    return True


def _relevance_score(rec: dict[str, Any], profile: dict[str, Any]) -> tuple[int, str]:
    score = 0
    ext = rec.get("ext", "")
    kind = (rec.get("kind") or "").lower()
    format_name = _material_format(rec.get("media_type"))
    if kind == python_transform.ARTIFACT_KIND:
        score += 40
    if profile["expects_json"] and (ext in _JSON_EXTS or format_name == "json"):
        score += 50
    if profile["expects_structure"] and (ext in _STRUCTURE_EXTS or format_name == "structure"):
        score += 50
    if profile["expects_sequence"] and (ext in _SEQUENCE_EXTS or ext == ".txt"):
        score += 40
    if ext in (_STRUCTURE_EXTS | _SEQUENCE_EXTS | _JSON_EXTS | _TABLE_EXTS):
        score += 20
    if rec.get("origin") == "INGEST":
        score += 10
    if _is_literature_record(rec) and not profile["expects_literature"]:
        score -= 100
    return (-score, rec["artifact_ref"])


def _method_accepts_material(method_card: dict[str, Any], rec: dict[str, Any]) -> bool:
    """Check generically if an installed method's first/primary input can consume ``rec``."""
    roles = method_card.get("inputs") or []
    if not roles:
        return False
    first_role = roles[0]
    method_info = method_card.get("method") if isinstance(method_card.get("method"), dict) else {}
    domain = (method_info.get("applicable_domain") or {}).get(first_role) or {}
    if not domain:
        domain = (method_card.get("applicable_domain") or {}).get(first_role) or {}
    accepts = str(domain.get("accepts") or "").lower()
    objective = str(method_info.get("objective") or "").lower()
    mechanism = str(method_info.get("mechanism") or "").lower()
    role_text = f"{first_role} {accepts} {objective} {mechanism}"
    ext = rec.get("ext", "")
    format_name = _material_format(rec.get("media_type"))
    if ext in _STRUCTURE_EXTS or format_name == "structure":
        return any(tok in role_text for tok in ("mmcif", ".cif", "pdb", "structure", "coordinate"))
    if ext in _SEQUENCE_EXTS:
        return any(tok in role_text for tok in ("fasta", "sequence", "a3m"))
    if ext == ".txt":
        return any(tok in role_text for tok in ("fasta", "sequence", "text", "plain"))
    if ext in _JSON_EXTS or format_name == "json":
        return "json" in role_text or "target_spec" in role_text or "spec" in role_text or "request" in role_text
    return False


def _suggest_output_filename(profile: dict[str, Any]) -> str:
    role = re.sub(r"[^a-z0-9_]+", "_", (profile.get("role") or "input").lower()).strip("_") or "input"
    if profile["expects_json"]:
        return f"{role}.json"
    if profile["expects_sequence"]:
        return f"{role}.fasta"
    if profile["expects_structure"]:
        return f"{role}.cif"
    return f"{role}.txt"


def _failing_port_input_refs(
    op: dict[str, Any], error: SchemaInvalid, role: str, method: dict[str, Any],
    node_input_edges: dict[str, list[dict[str, Any]]] | None = None,
    diagnostic_inputs: list[dict[str, Any]] | None = None,
) -> tuple[list[str], set[str]]:
    details, raw = error.details or {}, op.get("inputs")
    edges = ((node_input_edges or {}).get(op.get("node")) if isinstance(op.get("node"), str) else None) or diagnostic_inputs
    pairs: list[tuple[str | None, str]] = []
    if isinstance(edges, list) and edges:
        pairs = [(e.get("role"), e["ref"]) for e in edges if isinstance(e, dict) and isinstance(e.get("ref"), str)]
    elif isinstance(raw, list) and not any(isinstance(x, dict) for x in raw):
        roles, idx = manifest.ordered_input_roles(method), details.get("input_index")
        pos = {idx} if (type(idx) is int and 0 <= idx < len(raw)) else (
            (set(range(len(raw))) if len(roles) == 1 else {roles.index(role)})
            if details.get("reason") not in ("missing_input_role", "selection_required") and role in roles else set()
        )
        pairs = [(role if i in pos else None, ref) for i, ref in enumerate(raw) if isinstance(ref, str)]
    other = {ref for r, ref in pairs if r != role}
    if isinstance(details.get("artifact_ref"), str) and details["artifact_ref"]:
        return [details["artifact_ref"]], other
    explicit = [r for r in (details.get("artifact_refs") or ()) if isinstance(r, str) and r] if isinstance(details.get("artifact_refs"), list) else []
    return list(dict.fromkeys(explicit or [ref for r, ref in pairs if r == role])), other


def _discover_conversion_entries(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    capability: str,
    method: dict[str, Any],
    profile: dict[str, Any],
    materials: list[dict[str, Any]],
    scope_info: dict[str, Any],
    has_python_transform: bool,
    actual_input_refs: list[str] | None = None,
    other_slot_refs: set[str] | None = None,
) -> dict[str, Any]:
    """Dynamically compute conversion entries & alternative direct routes from the real catalog."""
    eligible_caps = scope_info["enabled"] | set(scope_info["selectable"])
    installed_by_cap = {row["capability_version"]: row for row in catalog_index.installed_methods()}

    conversion_methods: list[dict[str, Any]] = []
    alternative_routes: list[dict[str, Any]] = []

    target_family = profile["family"]
    target_outputs = {out.get("name") for out in method.get("outputs", ()) if isinstance(out, dict) and out.get("name")}
    relevant_mats = [m for m in materials if _is_relevant_record(m, profile)]
    top_refs = [m["artifact_ref"] for m in relevant_mats[:3]]

    for other_cap in sorted(eligible_caps):
        if other_cap == capability:
            continue
        card = installed_by_cap.get(other_cap)
        if not card:
            continue
        other_family = (card.get("method") or {}).get("family") or card.get("family") or ""
        other_outputs = {
            (o.get("name") if isinstance(o, dict) else str(o))
            for o in (card.get("outputs") or ())
        }
        # 1. Alternative direct route: same family or overlapping output contract AND directly consumes current materials
        same_role_family = bool(
            (target_family and other_family == target_family)
            or (target_outputs and len(target_outputs & other_outputs) >= 2)
        )
        if same_role_family:
            consumable = [m["artifact_ref"] for m in relevant_mats if _method_accepts_material(card, m)]
            if consumable:
                alternative_routes.append(
                    {
                        "kind": "alternative_direct_route",
                        "capability": other_cap,
                        "status": "enabled" if other_cap in scope_info["enabled"] else "selectable_atomically",
                        "consumes_artifact_refs": consumable[:3],
                        "minimal_call": {
                            "tool": "gx_decide_revision",
                            "arguments": {
                                "decision": {
                                    "rationale": f"Directly run {other_cap} on currently visible material(s).",
                                    "ops": [
                                        {
                                            "op": "add_node",
                                            "capability": other_cap,
                                            "inputs": [consumable[0]],
                                            "question": f"Execute {other_cap} using visible material {consumable[0]}.",
                                        }
                                    ],
                                }
                            },
                        },
                    }
                )
                continue

        # 2. Upstream producer/converter method whose outputs match the missing role name
        role_token = profile["role"].lower()
        produces_missing = any(
            role_token in (out_name or "").lower()
            or (role_token == "target_spec" and "target-spec" in (out_name or "").lower())
            for out_name in other_outputs
        )
        if produces_missing:
            consumable = [m["artifact_ref"] for m in relevant_mats if _method_accepts_material(card, m)]
            if consumable:
                conversion_methods.append(
                    {
                        "kind": "installed_method",
                        "capability": other_cap,
                        "status": "enabled" if other_cap in scope_info["enabled"] else "selectable_atomically",
                        "minimal_call": {
                            "tool": "gx_decide_revision",
                            "arguments": {
                                "decision": {
                                    "rationale": f"Produce missing '{profile['role']}' input via {other_cap}.",
                                    "ops": [
                                        {
                                            "op": "add_node",
                                            "capability": other_cap,
                                            "inputs": [consumable[0]],
                                            "question": f"Generate {profile['role']} from visible input {consumable[0]}.",
                                        }
                                    ],
                                }
                            },
                        },
                    }
                )

    entries: list[dict[str, Any]] = list(conversion_methods[:3])
    if has_python_transform and not profile["is_prediction_port"] and relevant_mats:
        suggested_out = _suggest_output_filename(profile)
        has_explicit = bool(actual_input_refs)
        actual = [r for r in dict.fromkeys(actual_input_refs or ()) if r in {m["artifact_ref"] for m in relevant_mats}]
        other = set(other_slot_refs or ())
        unassigned = [r for r in top_refs if r not in other]
        chosen = actual[0] if len(actual) == 1 else (unassigned[0] if (not has_explicit and not other and len(unassigned) == 1) else None)
        cands = None if chosen else (actual if len(actual) > 1 else unassigned)
        load_line, desc, note = (
            (f"src = open(INPUT_MAP[{chosen!r}], 'r', encoding='utf-8').read()\n",
             f"Convert visible material {chosen} to satisfy {capability} {profile['input_port']}.",
             "Invoke gx_python_transform first to produce a persisted derived_transform artifact_ref, then pass that artifact_ref to gx_decide_revision in the same turn.")
            if chosen is not None else
            ("# Populate arguments.inputs from candidate_inputs before running\nsrc = ''\n",
             f"Select candidate input(s) to satisfy {capability} {profile['input_port']}.",
             "Multiple or unpinned candidate inputs apply; populate arguments.inputs from candidate_inputs before invoking gx_python_transform.")
        )
        skeleton = (
            f"import json\n{load_line}payload = {{}}\nwith open(OUTPUT_PATH, 'w', encoding='utf-8') as f:\n    json.dump(payload, f, indent=2)\n"
            if profile["expects_json"] else f"{load_line}with open(OUTPUT_PATH, 'w', encoding='utf-8') as f:\n    f.write(src)\n"
        )
        entries.append({
            "kind": "python_transform", "tool": python_transform.TOOL_NAME,
            **({"candidate_inputs": cands} if cands is not None else {}),
            "minimal_call": {"tool": python_transform.TOOL_NAME, "arguments": {"inputs": [chosen] if chosen else [], "output_filename": suggested_out, "code": skeleton, "description": desc}},
            "note": note,
        })

    result: dict[str, Any] = {
        "entries": entries,
        "alternative_direct_routes": alternative_routes[:3],
    }
    if not entries and not alternative_routes:
        if profile["is_prediction_port"]:
            result["missing_externally"] = (
                f"Port {profile['input_port']} requires a real scientific model Job output "
                "(derived_transform cannot satisfy prediction-evidence ports). Run an authorized model Job first."
            )
        elif not relevant_mats:
            result["missing_externally"] = (
                f"No currently visible materials can be converted into {profile['input_port']} "
                f"({profile['accepts']}). Acquire or request the missing upstream material first."
            )
        else:
            result["missing_externally"] = (
                f"No authorized conversion method or transform tool is available in this scope to produce "
                f"{profile['input_port']} ({profile['accepts']})."
            )
    return result


def _auth_view_digest(scope_info: dict[str, Any], *, has_python_transform: bool, module: sqlite3.Row | None) -> str:
    """Stable digest of the caller's authorization view (shared across seats with identical view)."""
    isolation = "isolated" if (module is not None and json.loads(module["grant_json"]).get("communication") == "isolated") else "shared"
    payload = {
        "enabled": sorted(scope_info["enabled"]),
        "selectable": sorted(scope_info["selectable"]),
        "disabled": sorted(scope_info["disabled"]),
        "has_python_transform": bool(has_python_transform),
        "isolation": isolation,
    }
    return ids.sha256_of_obj(payload)


def _resource_admission_signature(
    conn: sqlite3.Connection,
    run_id: str,
    capability: str,
    method: dict[str, Any],
    module: sqlite3.Row | None,
) -> dict[str, Any]:
    """Capture admission-affecting resource availability (booleans, not noisy exact seconds)."""
    amounts = JobService._budget_amounts(manifest.effective_resources(method, {}))
    budget_ref = module["budget_ref"] if module is not None else budgets.budget_for(conn, run_id=run_id)
    row = conn.execute("SELECT * FROM budgets WHERE budget_ref=?", (budget_ref,)).fetchone()
    if row is None:
        return {"fundable": False, "short_keys": sorted(amounts)}
    shortfalls = budget_pool.check_child_or_root_room(conn, budget_row=row, amounts=amounts, subject_kind="job")
    return {
        "fundable": not shortfalls,
        "short_keys": sorted(s["key"] for s in shortfalls),
    }


def _context_fingerprint(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    capability: str,
    method: dict[str, Any],
    profile: dict[str, Any],
    materials: list[dict[str, Any]],
    scope_info: dict[str, Any],
    has_python_transform: bool,
    module: sqlite3.Row | None,
) -> str:
    """Fingerprint ONLY relevant inputs, available transforms/methods, permissions, and resource admission."""
    relevant = sorted(
        (m["sha256"], m["kind"], m["media_type"])
        for m in materials
        if _is_relevant_record(m, profile)
    )
    transforms = sorted(
        (m["artifact_ref"], m["sha256"])
        for m in materials
        if m["kind"] == python_transform.ARTIFACT_KIND
    )
    payload = {
        "relevant_materials": relevant,
        "derived_transforms": transforms,
        "enabled": sorted(scope_info["enabled"]),
        "selectable": sorted(scope_info["selectable"]),
        "disabled": sorted(scope_info["disabled"]),
        "has_python_transform": bool(has_python_transform),
        "resource_admission": _resource_admission_signature(conn, run_id, capability, method, module),
    }
    return ids.sha256_of_obj(payload)


def _extract_failing_add_node(
    decision: dict[str, Any], error: SchemaInvalid, scope_info: dict[str, Any],
    diagnostic_ops: dict[int, dict[str, Any]] | None = None,
) -> tuple[int, dict[str, Any], str, str] | None:
    """Identify the failing add_node, its resolved capability, and its missing/mismatched role."""
    raw_ops = decision.get("ops") if isinstance(decision, dict) else None
    if not isinstance(raw_ops, list):
        return None
    ops = [diagnostic_ops[i]["op"] if (diagnostic_ops and i in diagnostic_ops) else op for i, op in enumerate(raw_ops)]
    details = error.details or {}
    # Match by explicit field ops[i]... or node/capability in details (never jump across nodes on explicit ops[i])
    target_idx = None
    field = str(details.get("field") or "")
    m = re.match(r"ops\[(\d+)\]", field)
    if m:
        idx = int(m.group(1))
        if not (0 <= idx < len(ops) and isinstance(ops[idx], dict) and ops[idx].get("op") == "add_node"):
            return None
        target_idx = idx
    if target_idx is None and details.get("node"):
        node_matches = [
            idx for idx, op in enumerate(ops)
            if isinstance(op, dict) and op.get("op") == "add_node" and op.get("node") == details["node"]
        ]
        if len(node_matches) == 1:
            target_idx = node_matches[0]
    if target_idx is None and details.get("capability"):
        cap_matches = [
            idx for idx, op in enumerate(ops)
            if isinstance(op, dict) and op.get("op") == "add_node" and op.get("capability") == details["capability"]
        ]
        if len(cap_matches) == 1:
            target_idx = cap_matches[0]
    if target_idx is None:
        add_indices = [idx for idx, op in enumerate(ops) if isinstance(op, dict) and op.get("op") == "add_node"]
        if len(add_indices) == 1:
            target_idx = add_indices[0]
    if target_idx is None:
        return None
    op = ops[target_idx]
    raw_cap = details.get("capability") or op.get("capability")
    if not isinstance(raw_cap, str) or not raw_cap.strip():
        return None
    resolved_cap, _, _ = atomic_select.resolve_capability_ref(raw_cap, scope_info)
    cap = resolved_cap or (raw_cap if "@" in raw_cap else None)
    if not cap:
        return None
    role = str(details.get("role") or "")
    if not role and isinstance(details.get("missing_roles"), list) and details["missing_roles"]:
        role = str(details["missing_roles"][0])
    if not role and isinstance(details.get("declared_input_roles"), list) and details["declared_input_roles"]:
        roles = details["declared_input_roles"]
        raw_inputs = op.get("inputs")
        if isinstance(raw_inputs, dict):
            missing_named = [r for r in roles if r not in raw_inputs]
            role = str(missing_named[0]) if missing_named else str(roles[0])
        else:
            supplied_count = int(details.get("input_count") if details.get("input_count") is not None else len(raw_inputs or []))
            role = roles[min(supplied_count, len(roles) - 1)]
    if not role and isinstance(details.get("choices"), list):
        for ch in details["choices"]:
            if isinstance(ch, dict) and str(ch.get("field", "")).endswith(".inputs") and ch.get("roles"):
                ch_roles = list(ch["roles"])
                raw_inputs = op.get("inputs")
                if isinstance(raw_inputs, dict):
                    missing_named = [r for r in ch_roles if r not in raw_inputs]
                    role = str(missing_named[0]) if missing_named else str(ch_roles[0])
                else:
                    supplied_count = len(raw_inputs) if isinstance(raw_inputs, list) else 0
                    role = str(ch_roles[min(supplied_count, len(ch_roles) - 1)])
                break
    return target_idx, op, cap, role


def is_prerequisite_error(error: SchemaInvalid) -> bool:
    """Only an explicit input diagnosis may change material-retry state."""
    details = error.details or {}
    field = str(details.get("field") or "")
    if "parameter" in details or field.startswith("parameters.") or ".parameters" in field:
        return False
    reason = details.get("reason")
    if reason == "selection_required" and field.endswith(".inputs"):
        return any(isinstance(choice, dict) and choice.get("field") == field and choice.get("roles")
                   for choice in details.get("choices") or ())
    return reason in ("input_contract_mismatch", "prerequisite_blocked", "missing_input_role")


def pinpoint_op_field(
    decision: dict[str, Any],
    error: SchemaInvalid,
    scope_info: dict[str, Any] | None = None,
    *,
    original_decision: dict[str, Any] | None = None,
    source_indices: dict[str, int] | None = None,
) -> SchemaInvalid:
    """Narrow unambiguously attributable op errors to caller's ops[i] without fabricating unknown slots."""
    ops = decision.get("ops") if isinstance(decision, dict) else None
    if not isinstance(ops, list) or not ops:
        return error
    details = error.details if isinstance(error.details, dict) else None
    if details is None:
        return error
    raw_field = str(details.get("field") or "")
    src_map = source_indices or {}

    orig_idx = None
    norm_idx = None
    m = re.match(r"^ops\[(\d+)\](.*)$", raw_field)
    if m:
        norm_idx = int(m.group(1))
        if 0 <= norm_idx < len(ops) and isinstance(ops[norm_idx], dict):
            cur_op = ops[norm_idx]
            op_kind = cur_op.get("op")
            subj_key = {"add_node": "node", "open_branch": "branch", "open_intent": "intent"}.get(op_kind)
            subj_name = cur_op.get(subj_key) if subj_key else None
            orig_idx = src_map.get(subj_name) if isinstance(subj_name, str) else None
            if orig_idx is None:
                if (
                    isinstance(original_decision, dict)
                    and isinstance(original_decision.get("ops"), list)
                    and len(ops) == len(original_decision["ops"]) + 1
                    and norm_idx > 0
                    and isinstance(ops[0], dict)
                    and ops[0].get("op") == "open_branch"
                    and (not original_decision["ops"] or not isinstance(original_decision["ops"][0], dict)
                         or original_decision["ops"][0].get("op") != "open_branch")
                ):
                    orig_idx = norm_idx - 1
                else:
                    orig_idx = norm_idx
    if orig_idx is None and isinstance(details.get("node"), str):
        node_name = details["node"]
        if node_name in src_map:
            orig_idx = src_map[node_name]
        else:
            node_matches = [
                idx for idx, op in enumerate(ops)
                if isinstance(op, dict) and op.get("node") == node_name
            ]
            if len(node_matches) == 1:
                orig_idx = node_matches[0]
    if orig_idx is None and isinstance(details.get("capability"), str):
        cap_matches = [
            idx for idx, op in enumerate(ops)
            if isinstance(op, dict) and op.get("op") == "add_node" and op.get("capability") == details["capability"]
        ]
        if len(cap_matches) == 1:
            node_name = ops[cap_matches[0]].get("node")
            orig_idx = src_map.get(node_name, cap_matches[0]) if isinstance(node_name, str) else cap_matches[0]
    if orig_idx is None:
        return error

    if m:
        suffix = m.group(2)
        if orig_idx != norm_idx:
            mapped = f"ops[{orig_idx}]{suffix}"
            details["field"] = mapped
            if isinstance(details.get("public_field"), str):
                pub_m = re.match(r"^ops\[(\d+)\](.*)$", details["public_field"])
                if pub_m and int(pub_m.group(1)) == norm_idx:
                    details["public_field"] = f"ops[{orig_idx}]{pub_m.group(2)}"
                else:
                    details["public_field"] = mapped
    elif not raw_field:
        mapped = f"ops[{orig_idx}]"
        details["field"] = mapped
        if "public_field" in details:
            details["public_field"] = mapped
    elif (
        raw_field in ("inputs", "input_ports", "parameters", "capability", "node", "branch")
        or raw_field.startswith(("parameters.", "inputs[", "input_ports["))
    ):
        mapped = f"ops[{orig_idx}].{raw_field}"
        details["field"] = mapped
        if isinstance(details.get("public_field"), str) and not details["public_field"].startswith("ops["):
            details["public_field"] = f"ops[{orig_idx}].{details['public_field']}"
    return error


def attach_non_prerequisite_syntax(
    decision: dict[str, Any],
    error: SchemaInvalid,
    scope_info: dict[str, Any],
    *,
    original_decision=None,
    source_indices=None,
) -> SchemaInvalid:
    """Return a correction without silently removing caller-specified conditions."""
    details = error.details
    reason = details.get("reason")
    if reason not in ("unexpected_inputs", "invalid_parameter"):
        return pinpoint_op_field(decision, error, scope_info, source_indices=source_indices)
    extracted = _extract_failing_add_node(decision, error, scope_info)
    if extracted is None:
        return error
    idx, op, cap, _ = extracted
    original_index = (source_indices or {}).get(op.get("node"))
    if original_index is not None:
        idx, decision = original_index, original_decision
    error.retryable = True
    if reason == "unexpected_inputs":
        fixed = deepcopy(decision)
        fixed["ops"][idx]["inputs"] = []
        details["valid_syntax"] = fixed
        error.suggested_recovery = f"{cap} takes no input artifacts. Resubmit with inputs=[]."
        return error
    name = details.get("parameter")
    field = f"ops[{idx}].parameters"
    if isinstance(name, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,63}", name):
        field += "." + name
    details["field"] = field
    error.suggested_recovery = (
        f"Check {field} against the method contract for {cap}. Preserve the other inputs and conditions."
    )
    return error


def check_existing_block(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    task: sqlite3.Row,
    goal_row: sqlite3.Row,
    module: sqlite3.Row | None,
    decision: dict[str, Any],
    visible_refs: set[str],
    scope_info: dict[str, Any],
    has_python_transform: bool,
) -> None:
    """Fail fast with persisted PrerequisiteBlock if an add_node hits an unchanged blocked dependency."""
    if not _table_exists(conn):
        return
    ops = decision.get("ops") if isinstance(decision, dict) else None
    if not isinstance(ops, list):
        return
    snapshot = json.loads(task["snapshot_json"] or "{}")
    materials = _visible_material_records(conn, run_id, visible_refs, snapshot)
    auth_digest = _auth_view_digest(scope_info, has_python_transform=has_python_transform, module=module)

    for idx, op in enumerate(ops):
        if not isinstance(op, dict) or op.get("op") != "add_node":
            continue
        raw_cap = op.get("capability")
        if not isinstance(raw_cap, str):
            continue
        cap, _, _ = atomic_select.resolve_capability_ref(raw_cap, scope_info)
        if not cap:
            continue
        rows = conn.execute(
            "SELECT * FROM p0_prerequisite_blocks WHERE run_id=? AND auth_view_digest=? AND blocked=1",
            (run_id, auth_digest),
        ).fetchall()
        if not rows:
            continue
        try:
            from . import v624_operations
            method = v624_operations._manifest_for_cap(conn, cap, scope_info=scope_info)
        except Exception:
            continue
        for row in rows:
            saved = json.loads(row["receipt_json"])
            missing = saved.get("missing_prerequisite") or {}
            if missing.get("capability") != cap:
                continue
            role = missing.get("role") or (manifest.ordered_input_roles(method)[0] if manifest.ordered_input_roles(method) else "input")
            profile = _contract_profile(method, role)
            fp = _context_fingerprint(
                conn,
                run_id=run_id,
                capability=cap,
                method=method,
                profile=profile,
                materials=materials,
                scope_info=scope_info,
                has_python_transform=has_python_transform,
                module=module,
            )
            if fp != row["context_fingerprint"]:
                # Material context changed -> allow re-evaluation!
                continue
            block_payload = {
                "blocked": True,
                "reason": "prerequisite_blocked",
                "run_id": run_id,
                "auth_view_digest": auth_digest,
                "logical_key": row["logical_key"],
                "context_fingerprint": fp,
                "retries_used": row["retry_count"],
                "max_retries": MAX_MATERIAL_RETRIES,
                "block_event_id": row["block_event_id"],
                "first_event_id": row["first_event_id"],
            }
            exc = SchemaInvalid(
                f"PrerequisiteBlock active for {cap} ({missing.get('input_port')}): "
                f"exhausted {MAX_MATERIAL_RETRIES} materially changed retries without resolving missing prerequisite. "
                "Produce the missing artifact (e.g. via gx_python_transform or an upstream method) or take an "
                "alternative/independent branch.",
                details={
                    "reason": "prerequisite_blocked",
                    "field": f"ops[{idx}].inputs",
                    "capability": cap,
                    "node": op.get("node") or f"ops[{idx}]",
                    "prerequisite_block": block_payload,
                    "prerequisite_receipt": saved,
                    "reused_receipt": True,
                },
            )
            exc.retryable = False
            exc.suggested_recovery = (
                "Do not retry the same missing dependency unchanged. Run the conversion entry in "
                "prerequisite_receipt.conversion_entries, choose an alternative_direct_route, or continue independent branches."
            )
            raise exc


def enrich_and_record_miss(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    task: sqlite3.Row,
    goal_row: sqlite3.Row,
    module: sqlite3.Row | None,
    decision: dict[str, Any],
    error: SchemaInvalid,
    visible_refs: set[str],
    scope_info: dict[str, Any],
    has_python_transform: bool,
    actor: str,
    pending_bindings: dict[str, dict[str, Any]] | None = None,
    source_indices: dict[str, int] | None = None, node_input_edges: dict[str, list[dict[str, Any]]] | None = None,
    diagnostic_ops: dict[int, dict[str, Any]] | None = None,
) -> SchemaInvalid:
    """Attach the 3-part prerequisite receipt, persist retry/block state, and emit dual-notification events."""
    if not _table_exists(conn) or not is_prerequisite_error(error):
        return error
    extracted = _extract_failing_add_node(decision, error, scope_info, diagnostic_ops=diagnostic_ops)
    if extracted is None:
        return error
    idx, op, cap, role = extracted
    idx = (source_indices or {}).get(op.get("node"), idx)

    # Resolve capability manifest (including selectable / atomic-preview descriptors not yet in SQLite)
    method = None
    try:
        from . import v624_operations
        method = v624_operations._manifest_for_cap(conn, cap, scope_info=scope_info)
    except Exception:
        if pending_bindings and cap in pending_bindings:
            desc = pending_bindings[cap].get("descriptor") or {}
            method = desc.get("manifest")
    if not isinstance(method, dict):
        return error

    roles = manifest.ordered_input_roles(method)
    if error.details.get("reason") == "selection_required":
        # The picker lists all possible slots, including optional ports.
        required = [r for r in roles if r not in manifest.optional_input_roles(method)]
        if not required:
            return error
        role = required[0]
    if not role:
        role = roles[0] if roles else "input"
    profile = _contract_profile(method, role)
    snapshot = json.loads(task["snapshot_json"] or "{}")
    materials = _visible_material_records(conn, run_id, visible_refs, snapshot)
    ranked = sorted(materials, key=lambda r: _relevance_score(r, profile))

    node_ref = str(op.get("node") or f"ops[{idx}]")
    diag_in = (diagnostic_ops or {}).get(idx, {}).get("inputs")
    actual_refs, other_refs = _failing_port_input_refs(op, error, role, method, node_input_edges, diag_in)
    conversion = _discover_conversion_entries(
        conn,
        run_id=run_id,
        capability=cap,
        method=method,
        profile=profile,
        materials=ranked,
        scope_info=scope_info,
        has_python_transform=has_python_transform,
        actual_input_refs=actual_refs,
        other_slot_refs=other_refs,
    )

    receipt = {
        "schema": "gx.prerequisite_receipt/1",
        "source_scope": task["scope"],
        **({"module_instance_id": module["module_instance_id"]} if module is not None else {}),
        "missing_prerequisite": {
            "node_ref": node_ref,
            "capability": cap,
            "input_port": profile["input_port"],
            "role": role,
            "expected_contract": profile["accepts"],
            "diagnostic": error.message,
        },
        "available_materials": {
            "items": [
                {
                    "artifact_ref": m["artifact_ref"],
                    "filename": m["filename"],
                    "origin": m["origin"],
                    "source": m["source"],
                    "kind": m["kind"],
                    "media_type": m["media_type"],
                    "bytes": m["bytes"],
                }
                for m in ranked[:5]
            ],
            "total_visible_count": len(ranked),
            "list_more_entry": {
                "tool": "gx_task_context",
                "read_tool": "gx_read_artifact",
                "hint": "Inspect additional visible materials in gx_task_context or read any artifact_ref via gx_read_artifact.",
            },
        },
        "conversion_entries": conversion,
    }

    auth_digest = _auth_view_digest(scope_info, has_python_transform=has_python_transform, module=module)
    logical_key = ids.sha256_of_obj([cap, profile["input_port"], role])
    fp = _context_fingerprint(
        conn,
        run_id=run_id,
        capability=cap,
        method=method,
        profile=profile,
        materials=materials,
        scope_info=scope_info,
        has_python_transform=has_python_transform,
        module=module,
    )
    request_sha = ids.sha256_of_obj([
        cap, diag_in if diag_in is not None else (op.get("inputs") or []),
        op.get("parameters") or {}, op.get("input_ports") or [],
    ])

    now = clock.now_iso()
    reused = False
    blocked = False
    retries_used = 0
    first_event_id = None
    block_event_id = None

    with store.transaction(conn, transaction_owner="Prerequisites", operation="record_prerequisite", run_id=run_id) as tx:
        existing = tx.execute(
            "SELECT * FROM p0_prerequisite_blocks WHERE run_id=? AND auth_view_digest=? AND logical_key=?",
            (run_id, auth_digest, logical_key),
        ).fetchone()
        if existing is None or existing["context_fingerprint"] != fp:
            # First miss (or material context changed -> fresh evaluation)
            first_event_id = store.append_event(
                tx,
                run_id=run_id,
                kind=EVENT_MISSING,
                actor=actor,
                subject_kind="prerequisite",
                subject_id=logical_key,
                evidence_level="EXECUTION_OBSERVED",
                payload={
                    "scope": task["scope"],
                    "source_scope": task["scope"],
                    **({"module_instance_id": module["module_instance_id"]} if module is not None else {}),
                    "auth_view_digest": auth_digest,
                    "logical_key": logical_key,
                    "context_fingerprint": fp,
                    "capability": cap,
                    "input_port": profile["input_port"],
                    "retries_used": 0,
                    "max_retries": MAX_MATERIAL_RETRIES,
                    "blocked": False,
                    "receipt": receipt,
                },
            )
            tx.execute(
                """INSERT INTO p0_prerequisite_blocks(
                    run_id, auth_view_digest, logical_key, context_fingerprint, last_request_sha,
                    retry_count, blocked, first_event_id, block_event_id, receipt_json, updated_at
                ) VALUES(?,?,?,?,?,0,0,?,NULL,?,?)
                ON CONFLICT(run_id, auth_view_digest, logical_key) DO UPDATE SET
                    context_fingerprint=excluded.context_fingerprint,
                    last_request_sha=excluded.last_request_sha,
                    retry_count=0,
                    blocked=0,
                    first_event_id=excluded.first_event_id,
                    block_event_id=NULL,
                    receipt_json=excluded.receipt_json,
                    updated_at=excluded.updated_at""",
                (run_id, auth_digest, logical_key, fp, request_sha, first_event_id, ids.canonical_json(receipt), now),
            )
        elif existing["blocked"]:
            reused = True
            blocked = True
            retries_used = existing["retry_count"]
            first_event_id = existing["first_event_id"]
            block_event_id = existing["block_event_id"]
            receipt = json.loads(existing["receipt_json"])
        elif existing["last_request_sha"] == request_sha:
            # Identical request: reuse saved receipt without consuming a retry
            reused = True
            blocked = False
            retries_used = existing["retry_count"]
            first_event_id = existing["first_event_id"]
            receipt = json.loads(existing["receipt_json"])
        else:
            # Materially changed retry within unchanged context
            retries_used = int(existing["retry_count"]) + 1
            first_event_id = existing["first_event_id"]
            blocked = retries_used >= MAX_MATERIAL_RETRIES
            if blocked:
                block_event_id = store.append_event(
                    tx,
                    run_id=run_id,
                    kind=EVENT_BLOCKED,
                    actor=actor,
                    subject_kind="prerequisite",
                    subject_id=logical_key,
                    evidence_level="EXECUTION_OBSERVED",
                    payload={
                        "scope": task["scope"],
                        "source_scope": task["scope"],
                        **({"module_instance_id": module["module_instance_id"]} if module is not None else {}),
                        "auth_view_digest": auth_digest,
                        "logical_key": logical_key,
                        "context_fingerprint": fp,
                        "capability": cap,
                        "input_port": profile["input_port"],
                        "retries_used": retries_used,
                        "max_retries": MAX_MATERIAL_RETRIES,
                        "blocked": True,
                        "receipt": receipt,
                    },
                )
            tx.execute(
                """UPDATE p0_prerequisite_blocks
                SET last_request_sha=?, retry_count=?, blocked=?, block_event_id=COALESCE(?, block_event_id),
                    receipt_json=?, updated_at=?
                WHERE run_id=? AND auth_view_digest=? AND logical_key=?""",
                (
                    request_sha,
                    retries_used,
                    1 if blocked else 0,
                    block_event_id,
                    ids.canonical_json(receipt),
                    now,
                    run_id,
                    auth_digest,
                    logical_key,
                ),
            )

    display_receipt = receipt
    if reused and isinstance(receipt, dict) and isinstance(receipt.get("missing_prerequisite"), dict):
        display_receipt = {**receipt, "missing_prerequisite": {**receipt["missing_prerequisite"], "node_ref": node_ref}}
    details = dict(error.details or {})
    details.update(
        {
            "reason": "prerequisite_blocked" if blocked else "prerequisite_missing",
            "field": f"ops[{idx}].inputs",
            "capability": cap,
            "node": node_ref,
            "prerequisite_receipt": display_receipt,
            "reused_receipt": reused,
            "retries_used": retries_used,
            "max_retries": MAX_MATERIAL_RETRIES,
        }
    )
    if blocked:
        details["prerequisite_block"] = {
            "blocked": True,
            "reason": "prerequisite_blocked",
            "run_id": run_id,
            "auth_view_digest": auth_digest,
            "logical_key": logical_key,
            "context_fingerprint": fp,
            "retries_used": retries_used,
            "max_retries": MAX_MATERIAL_RETRIES,
            "first_event_id": first_event_id,
            "block_event_id": block_event_id,
        }
        msg = (
            f"PrerequisiteBlock recorded for {node_ref} ({cap} {profile['input_port']}): "
            f"still missing required input after {retries_used}/{MAX_MATERIAL_RETRIES} materially changed retries. "
            "Use prerequisite_receipt.conversion_entries or an alternative_direct_route."
        )
    else:
        msg = (
            f"Missing prerequisite for {node_ref} ({cap} {profile['input_port']}): {error.message} "
            "See prerequisite_receipt for available_materials and conversion_entries."
        )
    out = SchemaInvalid(msg, details=details)
    out.retryable = not blocked
    out.suggested_recovery = (
        "Run a conversion entry in prerequisite_receipt.conversion_entries (e.g. gx_python_transform) or choose "
        "an alternative_direct_route, then submit the corrected decision."
    )
    return out


def clear_resolved_for_caps(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    capabilities: set[str],
) -> None:
    """Clear any prerequisite block rows for capabilities that just passed full admission."""
    if not capabilities or not _table_exists(conn):
        return
    rows = conn.execute(
        "SELECT auth_view_digest, logical_key, receipt_json FROM p0_prerequisite_blocks WHERE run_id=?",
        (run_id,),
    ).fetchall()
    for row in rows:
        cap = (json.loads(row["receipt_json"]).get("missing_prerequisite") or {}).get("capability")
        if cap in capabilities:
            conn.execute(
                "DELETE FROM p0_prerequisite_blocks WHERE run_id=? AND auth_view_digest=? AND logical_key=?",
                (run_id, row["auth_view_digest"], row["logical_key"]),
            )


def active_receipts(conn: sqlite3.Connection, run_id: str, *, scope: str | None = None) -> list[dict[str, Any]]:
    """Return active prerequisite receipts/blocks for inclusion in Lead and module briefs."""
    if not _table_exists(conn):
        return []
    rows = conn.execute(
        "SELECT * FROM p0_prerequisite_blocks WHERE run_id=? ORDER BY updated_at DESC LIMIT 12",
        (run_id,),
    ).fetchall()
    out = []
    for row in rows:
        receipt = json.loads(row["receipt_json"])
        if scope and scope != "run" and receipt.get("source_scope") != scope:
            continue
        out.append(
            {
                "logical_key": row["logical_key"],
                "blocked": bool(row["blocked"]),
                "retries_used": row["retry_count"],
                "max_retries": MAX_MATERIAL_RETRIES,
                "first_event_id": row["first_event_id"],
                "block_event_id": row["block_event_id"],
                "receipt": receipt,
            }
        )
    return out
