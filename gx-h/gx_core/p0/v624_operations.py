"""Expand only the mechanical parts of a decision before canonical graph validation."""
from collections import Counter
from copy import deepcopy
import json
import re
from types import MappingProxyType

from .. import config
from ..capabilities import manifest, registry
from ..errors import SchemaInvalid, ScopeDenied
from ..jobs.service import JobService
from ..plugins import goal as goal_plugins
from . import harness_policy


def _alias(names, label):
    alias = "local:" + label
    index = 1
    while alias in names:
        index += 1
        alias = f"local:{label}-{index}"
    names.add(alias)
    return alias


def _subject_names(ops):
    return {op[k] for op in ops if isinstance(op, dict) for k in ("branch", "node", "intent")
            if isinstance(op.get(k), str)}


_WATCH_EVENT_ALIASES = {
    "job_completed": "job_settled",
    "node_settled": "job_settled",
    "node_completed": "job_settled",
    "module_reported": "module_report",
    "module_completed": "module_report",
}


_TOP_LEVEL_FIELD_ALIASES = {
    "reason": "rationale",
    "summary": "rationale",
    "explanation": "rationale",
    "operations": "ops",
    "actions": "ops",
    "evidence": "evidence_refs",
    "metrics": "metric_refs",
    "watches": "reconsider_when",
}

_OP_NAME_ALIASES = {
    "run_job": "add_node",
    "run_node": "add_node",
    "submit_job": "add_node",
    "dispatch": "add_node",
    "dispatch_node": "add_node",
    "create_node": "add_node",
    "add_job": "add_node",
    "add-node": "add_node",
    "create_branch": "open_branch",
    "add_branch": "open_branch",
    "open-branch": "open_branch",
    "stop-branch": "stop_branch",
    "cancel-node": "cancel_node",
    "close": "close_run",
    "close-run": "close_run",
}

ADD_NODE_FIELD_ALIASES = MappingProxyType({
    "capability_id": "capability",
    "method": "capability",
    "method_id": "capability",
    "tool": "capability",
    "params": "parameters",
    "args": "parameters",
    "arguments": "parameters",
    "input_refs": "inputs",
    "input_artifacts": "inputs",
    "input": "inputs",
    "files": "inputs",
    "branch_id": "branch",
    "node_id": "node",
    "deps": "depends_on",
    "dependencies": "depends_on",
    "scientific_question": "question",
    "purpose": "question",
})
_ADD_NODE_FIELD_ALIASES = ADD_NODE_FIELD_ALIASES

_OTHER_OP_FIELD_ALIASES = {
    "open_branch": {"branch_id": "branch"},
    "stop_branch": {"branch_id": "branch", "rationale": "reason"},
    "cancel_node": {"node_id": "node", "rationale": "reason"},
    "close_run": {"conclusion": "reason", "summary": "reason", "claims": "claim_refs"},
}

_LIST_TARGET_FIELDS = frozenset({"inputs", "depends_on", "evidence_refs", "metric_refs", "claim_refs"})
_INPUT_ALIASES = {"name": "role", "port": "role", "artifact_ref": "ref", "node": "ref", "id": "ref"}


def _apply_alias_map(obj, alias_map, *, field_prefix=""):
    """Normalize uniquely determinable field aliases in-place; refuse conflicting aliases."""
    if not isinstance(obj, dict):
        return obj, False
    grouped = {}
    for raw_k in list(obj):
        if not isinstance(raw_k, str):
            continue
        norm_k = raw_k.strip().lower().replace("-", "_")
        target = alias_map.get(raw_k) or alias_map.get(norm_k)
        if target and target != raw_k:
            grouped.setdefault(target, []).append(raw_k)
    if not grouped:
        return obj, False
    out = dict(obj)
    changed = False
    for target, raw_keys in grouped.items():
        candidates = []
        if target in out:
            candidates.append((target, out[target]))
        for rk in raw_keys:
            val = out[rk]
            if target in _LIST_TARGET_FIELDS and isinstance(val, str) and val.strip():
                val = [val if val.startswith("local:") else val.strip()]
            candidates.append((rk, val))
        # Ensure all supplied spellings agree; refuse ambiguous conflict rather than guessing!
        first_val = candidates[0][1]
        conflict = next((key for key, value in candidates[1:] if value != first_val), None)
        if conflict is not None:
            raise SchemaInvalid(
                f"Conflicting values supplied for {field_prefix}{target} via aliases {[k for k, _ in candidates]}",
                details={
                    "field": f"{field_prefix}{candidates[0][0]}",
                    "other_field": f"{field_prefix}{conflict}",
                    "reason": "ambiguous_field_alias",
                    "conflicting_fields": [k for k, _ in candidates],
                },
            )
        for rk in raw_keys:
            out.pop(rk, None)
        out[target] = first_val
        changed = True
    return out, changed


def normalize_unambiguous_aliases(body):
    """Normalize uniquely determinable field aliases and op spellings in the same request."""
    if not isinstance(body, dict):
        return body
    top, top_changed = _apply_alias_map(body, _TOP_LEVEL_FIELD_ALIASES, field_prefix="")
    ops = top.get("ops")
    ops_changed = False
    if isinstance(ops, list):
        new_ops = []
        for idx, raw_op in enumerate(ops):
            if not isinstance(raw_op, dict):
                new_ops.append(raw_op)
                continue
            op = dict(raw_op)
            op_name = op.get("op")
            if isinstance(op_name, str):
                cleaned = op_name.strip().lower()
                mapped_op = _OP_NAME_ALIASES.get(op_name) or _OP_NAME_ALIASES.get(cleaned)
                if mapped_op and mapped_op != op_name:
                    op["op"] = mapped_op
                    op_name = mapped_op
                    ops_changed = True
            if op_name is None and isinstance(op.get("capability") or op.get("capability_id") or op.get("method") or op.get("method_id"), str) and "hypothesis" not in op:
                op["op"] = "add_node"
                op_name = "add_node"
                ops_changed = True
            if op_name == "add_node":
                op, c = _apply_alias_map(op, _ADD_NODE_FIELD_ALIASES, field_prefix=f"ops[{idx}].")
                ops_changed = ops_changed or c
            elif op_name in _OTHER_OP_FIELD_ALIASES:
                op, c = _apply_alias_map(op, _OTHER_OP_FIELD_ALIASES[op_name], field_prefix=f"ops[{idx}].")
                ops_changed = ops_changed or c
            new_ops.append(op)
        if ops_changed:
            top = {**top, "ops": new_ops}
    return top if (top_changed or ops_changed) else body


def canonical_labels(body):
    """Accept unambiguous field aliases (local labels, branch_id on add_node/stop_branch, omitted add_node op)."""
    if not isinstance(body, dict) or not isinstance(body.get("ops"), list):
        return body
    edited = None
    for index, op in enumerate(body["ops"]):
        if not isinstance(op, dict):
            continue
        op_name = op.get("op")
        if op_name is None and isinstance(op.get("capability"), str) and "hypothesis" not in op:
            if edited is None:
                edited = deepcopy(body)
            edited["ops"][index]["op"] = "add_node"
            op = edited["ops"][index]
            op_name = "add_node"
        if not isinstance(op_name, str):
            continue
        # Accept branch_id -> branch on add_node and stop_branch (matching brief's branch_id field)
        if op_name in ("add_node", "stop_branch") and "branch_id" in op:
            bid = op["branch_id"]
            if isinstance(bid, str) and bid.strip():
                if "branch" in op and op["branch"] != bid:
                    raise SchemaInvalid(f"Use one branch reference in ops[{index}].branch", details={
                        "field": f"ops[{index}].branch", "reason": "ambiguous_local_label",
                        "options": sorted({str(op["branch"]), bid})})
                if edited is None:
                    edited = deepcopy(body)
                target = edited["ops"][index]
                target["branch"] = bid
                del target["branch_id"]
                op = target
        key = {"open_branch": "branch", "add_node": "node"}.get(op_name)
        if not key:
            continue
        spellings = [k for k in (key + "_id", "ref", "id", "name") if k in op]
        if not spellings:
            continue
        values = [op[k] for k in spellings] + ([op[key]] if key in op else [])
        if not all(isinstance(v, str) and v.startswith("local:") and v[6:].strip() for v in values):
            continue  # Let the wire report the invalid field and preserve the original request.
        if len(set(values)) > 1:
            raise SchemaInvalid(f"Use one local label in ops[{index}].{key}", details={
                "field": f"ops[{index}].{key}", "reason": "ambiguous_local_label", "options": sorted(set(values))})
        if edited is None:
            edited = deepcopy(body)
        target = edited["ops"][index]
        for alias in spellings:
            del target[alias]
        target[key] = values[0]
    return edited if edited is not None else body


def _normalize_named_inputs(conn, run_id, op, index, *, scope_info=None, working_plan_policy=False,
                            node_role_orders=None, node_input_edges=None, caller_positions=None, diagnostic_ops_out=None):
    """Normalize {role: artifact_ref} or [{role, artifact_ref}] inputs via the single compiled MethodContract.

    Supports omitting optional fixed slots (middle or trailing) and preserves call order of
    grouped {inputs.json} roles while keeping explicit vs contract-defaulted provenance on
    each NamedInputEdge. Positional lists are left untouched (no biology-kind guessing).
    """
    from ..capabilities import contract as capability_contract
    from . import v6_jobs

    raw = op.get("inputs")
    cap = op.get("capability")
    if not isinstance(cap, str) or not cap.strip():
        return None
    named = isinstance(raw, dict) or (isinstance(raw, list) and any(isinstance(item, dict) for item in raw))
    if not named:
        return None
    # The internal graph only accepts positional strings. A named call must resolve
    # its method first or the wire check will blame the caller's valid input syntax.
    if scope_info is not None:
        if "@" not in cap or cap not in scope_info["enabled"]:
            cap, options, _ = _scoped_method(conn, run_id, scope_info, cap, index)
            if cap is None:
                _require_selection([{"field": f"ops[{index}].capability", "options": options}])
    try:
        method = _manifest_for_cap(conn, cap, scope_info=scope_info)
    except Exception:
        if scope_info is not None:
            raise
        return None

    def _preserve_ref(v: str) -> str:
        return v if v.startswith("local:") else v.strip()

    normalized_raw: list[dict] = []
    source_index_by_role: dict[str, int] = {}
    if isinstance(raw, dict):
        for role, val in raw.items():
            if not isinstance(role, str) or not role.strip():
                return None
            if isinstance(val, dict):
                ref = val.get("ref")
                out_port = val.get("output")
                if not isinstance(ref, str) or not ref.strip():
                    return None
                if "output" in val and not (isinstance(out_port, str) and out_port.strip()):
                    raise SchemaInvalid(
                        "An output selector must be a nonempty string",
                        details={"reason": "invalid_output_selector", "field": f"ops[{index}].inputs.{role}.output"},
                    )
                item = {"role": role.strip(), "ref": _preserve_ref(ref)}
                if out_port:
                    item["output"] = out_port.strip()
                normalized_raw.append(item)
            elif isinstance(val, str) and val.strip():
                normalized_raw.append({"role": role.strip(), "ref": _preserve_ref(val)})
            else:
                return None
    elif isinstance(raw, list) and raw and all(isinstance(item, dict) for item in raw):
        _REF_KEYS = frozenset({"ref", "artifact_ref", "artifact", "id", "node", "source"})
        for source_index, item in enumerate(raw):
            prefix = f"ops[{index}].inputs[{source_index}]."
            item, _ = _apply_alias_map(
                {
                    k: (
                        _preserve_ref(v)
                        if (isinstance(k, str) and k.strip().lower().replace("-", "_") in _REF_KEYS)
                        else v.strip()
                    )
                    if isinstance(v, str)
                    else v
                    for k, v in item.items()
                },
                _INPUT_ALIASES,
                field_prefix=prefix,
            )
            role, ref = item.get("role"), item.get("ref")
            out_port = item.get("output")
            if not (isinstance(role, str) and role.strip() and isinstance(ref, str) and ref.strip()):
                return None
            field = prefix + "output"
            if "output" in item and not (isinstance(out_port, str) and out_port.strip()):
                raise SchemaInvalid("An output selector must be a nonempty string",
                                    details={"reason": "invalid_output_selector", "field": field})
            entry = {"role": role, "ref": ref}
            if out_port:
                entry["output"] = out_port
            normalized_raw.append(entry)
            source_index_by_role.setdefault(role, source_index)
    else:
        return None

    provider = goal_plugins.method(conn, run_id, cap) if (conn is not None and run_id) else None
    mc = v6_jobs.compiled_contract(
        conn,
        run_id,
        cap,
        method,
        provider=provider,
        scope_info=scope_info,
    )
    if diagnostic_ops_out is not None and normalized_raw:
        diagnostic_ops_out.setdefault(index, {"op": dict(op)})["inputs"] = list(normalized_raw)
    edges = capability_contract.resolve_named_inputs(
        mc,
        normalized_raw,
        field=f"ops[{index}].inputs",
        allow_positional=False,
        external_ports=op.get("input_ports"),
        port_field_prefix=f"ops[{index}].",
        source_indices=source_index_by_role,
    )

    roles = [edge.role for edge in edges]
    ordered_refs = [edge.ref for edge in edges]
    requested_named = {edge.role: edge.ref for edge in edges if edge.origin == "explicit"}
    if node_role_orders is not None and isinstance(op.get("node"), str):
        node_role_orders[op["node"]] = roles
    if node_input_edges is not None and isinstance(op.get("node"), str):
        node_input_edges[op["node"]] = [edge.as_dict() for edge in edges]
    if caller_positions is not None:
        for pos, edge in enumerate(edges):
            if edge.origin == "explicit" and edge.role in source_index_by_role:
                caller_positions[index, pos] = source_index_by_role[edge.role]
    # Derive wire input_ports strictly from the single frozen edges tuple (preserving any invalid
    # non-list or out-of-range external input_ports verbatim so wire validation reports them).
    explicit_ports = op.get("input_ports", [])
    if isinstance(explicit_ports, list):
        ports = []
        covered = set()
        for port in explicit_ports:
            ports.append(port)
            if isinstance(port, dict) and type(port.get("index")) is int:
                covered.add(port["index"])
        for pos, edge in enumerate(edges):
            if edge.output is not None and pos not in covered:
                ports.append({"index": pos, "output": edge.output})
    else:
        ports = []
    return ordered_refs, ports, requested_named


_PERSISTED_ID_RE = re.compile(r"^(?:gxa|node|branch|hyp|intent|gxj|gxt|gxr)_[A-Za-z0-9_.-]*$")
_DECLARING_SUBJECT_KEY = {"open_branch": "branch", "add_node": "node", "open_intent": "intent"}
_RESERVED_BARE_REFS = frozenset({"run"})


def _resolve_draft_subject_names(conn, run_id, ops, body, _mut):
    """Single-pass draft subject name resolution for open_branch, add_node, and open_intent.

    1) Reserve explicit `local:<name>` declarations and validate/promote unique bare subject
       names (rejecting persisted-ID-shaped bare names, existing persisted IDs, empty `local:`,
       and duplicates).
    2) Assign omitted `add_node.node` aliases AFTER reserving all declared names.
    3) Rewrite ONLY typed reference slots (never free text, parameters, or original request).
    """
    existing_all: set[str] = set()
    if conn is not None and run_id:
        for sql in (
            "SELECT branch_id FROM v6_branches WHERE run_id=?",
            "SELECT node_id FROM v6_nodes WHERE run_id=?",
            "SELECT DISTINCT subject_id FROM events WHERE run_id=? AND subject_kind='research_intent'",
        ):
            try:
                existing_all.update(r[0] for r in conn.execute(sql, (run_id,)).fetchall() if isinstance(r[0], str))
            except Exception:
                pass

    declared_locals: dict[str, tuple[str, int]] = {}
    bare_by_kind: dict[str, dict[str, list[str]]] = {"branch": {}, "node": {}, "intent": {}}
    bare_all: dict[str, list[str]] = {}
    reserved_names = _subject_names(ops)
    mutated_decl = False

    def _register_bare(kind: str, raw_key: str, target: str) -> None:
        alias_key = raw_key.strip() if isinstance(raw_key, str) else ""
        if (
            not alias_key
            or alias_key.startswith("local:")
            or alias_key in _RESERVED_BARE_REFS
            or _PERSISTED_ID_RE.match(alias_key)
            or alias_key in existing_all
        ):
            return
        bucket = bare_by_kind[kind].setdefault(alias_key, [])
        if target not in bucket:
            bucket.append(target)
        all_bucket = bare_all.setdefault(alias_key, [])
        if target not in all_bucket:
            all_bucket.append(target)

    # Pass 1: validate & reserve explicit local: and unique bare subject declarations.
    for index, op in enumerate(ops):
        if not isinstance(op, dict):
            continue
        op_name = op.get("op")
        key = _DECLARING_SUBJECT_KEY.get(op_name)
        if key is None or key not in op:
            continue
        val = op[key]
        if not isinstance(val, str):
            continue  # Wire validation reports non-string.
        field = f"ops[{index}].{key}"
        stripped = val.strip()
        if not stripped:
            continue  # Wire/alias validation reports empty name.
        if stripped.startswith("local:"):
            tail = stripped[6:].strip()
            if not tail:
                raise SchemaInvalid(
                    "New graph subjects require a local:<name> identifier",
                    details={"field": field, "public_field": field, "reason": "invalid_local_subject_name"},
                )
            if val in declared_locals:
                raise SchemaInvalid(
                    "New graph subjects require distinct local: names",
                    details={"field": field, "public_field": field, "reason": "duplicate_local_subject_name"},
                )
            declared_locals[val] = (key, index)
            reserved_names.add(val)
            _register_bare(key, tail, val)
            continue

        # Bare subject name: refuse persisted-ID patterns, existing persisted IDs, or reserved 'run'.
        if _PERSISTED_ID_RE.match(stripped) or stripped in existing_all or stripped in _RESERVED_BARE_REFS:
            raise SchemaInvalid(
                f"New graph subject in {field} cannot use a persisted or reserved identifier; use a distinct local:<name> label",
                details={"field": field, "public_field": field, "reason": "invalid_local_subject_name"},
            )
        slug = re.sub(r"\s+", "_", stripped)
        target = "local:" + slug
        if target in declared_locals:
            raise SchemaInvalid(
                "New graph subjects require distinct local: names",
                details={"field": field, "public_field": field, "reason": "duplicate_local_subject_name"},
            )
        declared_locals[target] = (key, index)
        reserved_names.add(target)
        _register_bare(key, stripped, target)
        if slug != stripped:
            _register_bare(key, slug, target)
        _mut()["ops"][index][key] = target
        mutated_decl = True

    # Pass 2: assign omitted add_node.node aliases after all declared names are reserved.
    cur_ops = _mut()["ops"] if mutated_decl else ops
    for index, op in enumerate(cur_ops):
        if isinstance(op, dict) and op.get("op") == "add_node" and "node" not in op:
            _mut()["ops"][index]["node"] = _alias(reserved_names, "measurement")
            mutated_decl = True

    # Pass 3: rewrite ONLY typed reference slots when the normalized bare name maps uniquely;
    # raise an explicit ambiguity error at the original reference slot when multiple declarations match.
    # Exact explicit `local:...` references are never rewritten or treated as ambiguous.
    if not bare_all:
        return
    b_map = bare_by_kind["branch"]
    n_map = bare_by_kind["node"]
    i_map = bare_by_kind["intent"]

    def _resolve_ref(val, mapping, field, *, public_field=None):
        if not isinstance(val, str):
            return val
        stripped_ref = val.strip()
        if not stripped_ref or stripped_ref.startswith("local:") or stripped_ref in _RESERVED_BARE_REFS:
            return val
        targets = mapping.get(stripped_ref)
        if not targets:
            return val
        if len(targets) > 1:
            pub = public_field or field
            raise SchemaInvalid(
                f"Ambiguous bare local subject reference in {field}; specify an explicit local: identifier",
                details={
                    "field": field,
                    "public_field": pub,
                    "reason": "ambiguous_local_subject_name",
                    "options": sorted(targets),
                },
            )
        return targets[0]

    def _map_node_inputs(raw_inputs, op_index):
        if isinstance(raw_inputs, list):
            changed = False
            out = []
            for j, item in enumerate(raw_inputs):
                slot_field = f"ops[{op_index}].inputs[{j}]"
                if isinstance(item, str):
                    resolved = _resolve_ref(item, n_map, slot_field)
                    out.append(resolved)
                    changed = changed or (resolved != item)
                elif isinstance(item, dict):
                    item_copy = dict(item)
                    item_changed = False
                    for rk in ("ref", "artifact_ref", "node", "id"):
                        rv = item_copy.get(rk)
                        if isinstance(rv, str):
                            resolved = _resolve_ref(rv, n_map, slot_field)
                            if resolved != rv:
                                item_copy[rk] = resolved
                                item_changed = True
                    out.append(item_copy if item_changed else item)
                    changed = changed or item_changed
                else:
                    out.append(item)
            return out if changed else raw_inputs
        if isinstance(raw_inputs, dict):
            changed = False
            out_dict = {}
            pub_inputs = f"ops[{op_index}].inputs"
            for role, val in raw_inputs.items():
                slot_field = f"ops[{op_index}].inputs.{role}"
                if isinstance(val, str):
                    resolved = _resolve_ref(val, n_map, slot_field, public_field=pub_inputs)
                    out_dict[role] = resolved
                    changed = changed or (resolved != val)
                elif isinstance(val, dict) and isinstance(val.get("ref"), str):
                    resolved = _resolve_ref(val["ref"], n_map, slot_field, public_field=pub_inputs)
                    if resolved != val["ref"]:
                        out_dict[role] = {**val, "ref": resolved}
                        changed = True
                    else:
                        out_dict[role] = val
                else:
                    out_dict[role] = val
            return out_dict if changed else raw_inputs
        return raw_inputs

    scan_ops = _mut()["ops"] if mutated_decl else ops
    for index, op in enumerate(scan_ops):
        if not isinstance(op, dict):
            continue
        op_name = op.get("op")
        if op_name == "add_node":
            if b_map and isinstance(op.get("branch"), str):
                resolved = _resolve_ref(op["branch"], b_map, f"ops[{index}].branch")
                if resolved != op["branch"]:
                    _mut()["ops"][index]["branch"] = resolved
            if n_map:
                if "inputs" in op:
                    new_inputs = _map_node_inputs(op["inputs"], index)
                    if new_inputs is not op["inputs"]:
                        _mut()["ops"][index]["inputs"] = new_inputs
                if isinstance(op.get("depends_on"), list):
                    new_deps = [
                        _resolve_ref(r, n_map, f"ops[{index}].depends_on[{j}]")
                        for j, r in enumerate(op["depends_on"])
                    ]
                    if new_deps != op["depends_on"]:
                        _mut()["ops"][index]["depends_on"] = new_deps
                gate = op.get("evidence_gate")
                if isinstance(gate, dict) and isinstance(gate.get("producer_node"), str):
                    resolved = _resolve_ref(
                        gate["producer_node"], n_map, f"ops[{index}].evidence_gate.producer_node"
                    )
                    if resolved != gate["producer_node"]:
                        _mut()["ops"][index]["evidence_gate"]["producer_node"] = resolved
        elif op_name == "stop_branch":
            if b_map and isinstance(op.get("branch"), str):
                resolved = _resolve_ref(op["branch"], b_map, f"ops[{index}].branch")
                if resolved != op["branch"]:
                    _mut()["ops"][index]["branch"] = resolved
        elif op_name == "cancel_node":
            if n_map and isinstance(op.get("node"), str):
                resolved = _resolve_ref(op["node"], n_map, f"ops[{index}].node")
                if resolved != op["node"]:
                    _mut()["ops"][index]["node"] = resolved
        elif op_name == "open_intent":
            if i_map and isinstance(op.get("parent_intent"), str):
                resolved = _resolve_ref(op["parent_intent"], i_map, f"ops[{index}].parent_intent")
                if resolved != op["parent_intent"]:
                    _mut()["ops"][index]["parent_intent"] = resolved
            wc = op.get("wake_condition")
            if isinstance(wc, dict) and isinstance(wc.get("subject_ref"), str):
                resolved = _resolve_ref(wc["subject_ref"], bare_all, f"ops[{index}].wake_condition.subject_ref")
                if resolved != wc["subject_ref"]:
                    _mut()["ops"][index]["wake_condition"]["subject_ref"] = resolved
        elif op_name == "bind_intent":
            if i_map and isinstance(op.get("intent"), str):
                resolved = _resolve_ref(op["intent"], i_map, f"ops[{index}].intent")
                if resolved != op["intent"]:
                    _mut()["ops"][index]["intent"] = resolved
            if n_map and isinstance(op.get("nodes"), list):
                new_nodes = [
                    _resolve_ref(r, n_map, f"ops[{index}].nodes[{j}]")
                    for j, r in enumerate(op["nodes"])
                ]
                if new_nodes != op["nodes"]:
                    _mut()["ops"][index]["nodes"] = new_nodes
        elif op_name in ("resolve_intent", "converge_intent", "reopen_intent", "wait_capability"):
            if i_map and isinstance(op.get("intent"), str):
                resolved = _resolve_ref(op["intent"], i_map, f"ops[{index}].intent")
                if resolved != op["intent"]:
                    _mut()["ops"][index]["intent"] = resolved

    if b_map:
        for j, item in enumerate(body.get("adopt_governing_versions") or ()):
            if isinstance(item, dict):
                for bk in ("branch", "branch_id"):
                    bv = item.get(bk)
                    if isinstance(bv, str):
                        resolved = _resolve_ref(bv, b_map, f"adopt_governing_versions[{j}].{bk}")
                        if resolved != bv:
                            _mut()["adopt_governing_versions"][j][bk] = resolved
    for j, w in enumerate(body.get("reconsider_when") or ()):
        if isinstance(w, dict):
            sref = w.get("subject_ref")
            if isinstance(sref, str):
                resolved = _resolve_ref(sref, bare_all, f"reconsider_when[{j}].subject_ref")
                if resolved != sref:
                    _mut()["reconsider_when"][j]["subject_ref"] = resolved


def prepare_shorthand(
    conn,
    run_id,
    body,
    *,
    scope_info=None,
    working_plan_policy=False,
    named_inputs_out=None,
    node_role_orders=None,
    node_input_edges=None,
    source_indices_out=None, caller_positions=None, diagnostic_ops_out=None,
):
    """Resolve unambiguous mechanical shorthands before wire shape validation.

    Preserves all semantic refusals (unknown mode, ambiguous roles, digest mismatch,
    PI bans, budget limits, invalid parameters).
    """
    body = normalize_unambiguous_aliases(body)
    body = draft_fields(body)
    if not isinstance(body, dict):
        return body
    edited = None

    def _mut():
        nonlocal edited
        if edited is None:
            edited = deepcopy(body)
        return edited

    ops = body.get("ops")
    # 1) Align mode='resolve' -> 'amend' only when non-empty non-comparison ops are supplied
    #    (preserve explicit SchemaInvalid(field='mode') for ops=[] with mode='amend', and preserve
    #    comparison_action_ambiguous when top-level comparison fields disposition/affected_scope are present).
    if (
        isinstance(ops, list)
        and ops
        and body.get("mode") == "resolve"
        and not (body.get("disposition") or body.get("affected_scope"))
    ):
        _mut()["mode"] = "amend"

    # 2) Normalize field-name synonyms (adopt_governing_versions[].branch_id -> branch) BEFORE single-pass
    #    draft subject name resolution so canonical fields are written ONCE and never overwritten from raw body.
    raw_adopts = body.get("adopt_governing_versions")
    if isinstance(raw_adopts, list):
        for idx, item in enumerate(raw_adopts):
            if (
                isinstance(item, dict)
                and "branch_id" in item
                and "branch" not in item
                and isinstance(item["branch_id"], str)
                and item["branch_id"].strip()
            ):
                t_item = _mut()["adopt_governing_versions"][idx]
                t_item["branch"] = item["branch_id"]
                del t_item["branch_id"]

    # 3) Single-pass draft subject name resolution (open_branch, add_node, open_intent)
    #    before recording original op indices and normalizing named inputs.
    if isinstance(ops, list):
        active_body = edited if edited is not None else body
        _resolve_draft_subject_names(conn, run_id, active_body["ops"], active_body, _mut)
        active_ops = edited["ops"] if edited is not None else ops
        for index, op in enumerate(active_ops):
            if not isinstance(op, dict):
                continue
            op_name = op.get("op")
            subj_key = _DECLARING_SUBJECT_KEY.get(op_name)
            if source_indices_out is not None and subj_key and isinstance(op.get(subj_key), str):
                source_indices_out[op[subj_key]] = index
            if op_name != "add_node" or not isinstance(op.get("node"), str):
                continue
            if diagnostic_ops_out is not None:
                diagnostic_ops_out[index] = {"op": dict(op), "inputs": None}
            if "inputs" in op:
                converted = _normalize_named_inputs(
                    conn,
                    run_id,
                    op,
                    index,
                    scope_info=scope_info,
                    working_plan_policy=working_plan_policy,
                    node_role_orders=node_role_orders,
                    node_input_edges=node_input_edges, caller_positions=caller_positions,
                    diagnostic_ops_out=diagnostic_ops_out,
                )
                if converted is not None:
                    ordered_refs, extra_ports, requested_named = converted
                    target = _mut()["ops"][index]
                    target["inputs"] = ordered_refs
                    if extra_ports:
                        target["input_ports"] = extra_ports
                    if named_inputs_out is not None and requested_named:
                        named_inputs_out[op["node"]] = dict(requested_named)

    # 4) Normalize reconsider_when unambiguous event synonyms
    watches = body.get("reconsider_when")
    if isinstance(watches, list):
        for idx, w in enumerate(watches):
            if isinstance(w, dict) and isinstance(w.get("event"), str):
                mapped = _WATCH_EVENT_ALIASES.get(w["event"].strip())
                if mapped:
                    _mut()["reconsider_when"][idx]["event"] = mapped

    # 5) adopt_governing_versions: verify/strip redundant DB-matching sha256 (branch_id already canonicalized above)
    adopts = (edited if edited is not None else body).get("adopt_governing_versions")
    if isinstance(adopts, list):
        for idx, item in enumerate(adopts):
            if not isinstance(item, dict):
                continue
            for sha_key in ("sha256", "artifact_sha256"):
                if sha_key in item:
                    supplied = item[sha_key]
                    ref = item.get("artifact_ref")
                    if isinstance(ref, str) and ref.strip():
                        row = conn.execute(
                            "SELECT sha256 FROM artifacts WHERE artifact_ref=? AND (run_id=? OR run_id IS NULL)",
                            (ref, run_id),
                        ).fetchone()
                        if row is not None and row["sha256"] and supplied != row["sha256"]:
                            raise SchemaInvalid(
                                f"Supplied {sha_key} for governing artifact {ref!r} does not match the registered artifact digest",
                                details={
                                    "field": f"adopt_governing_versions[{idx}].{sha_key}",
                                    "reason": "artifact_sha256_mismatch",
                                    "expected_sha256": row["sha256"],
                                    "supplied_sha256": supplied,
                                },
                            )
                    t_item = _mut()["adopt_governing_versions"][idx]
                    t_item.pop(sha_key, None)

    # 6) Ordinary PI inquiries default to asynchronous (blocking=False) when omitted.
    pi_questions = body.get("pi_questions")
    if isinstance(pi_questions, list):
        for idx, item in enumerate(pi_questions):
            if isinstance(item, dict) and "blocking" not in item:
                _mut()["pi_questions"][idx]["blocking"] = False

    return edited if edited is not None else body


def draft_fields(body):
    """Reuse only values fixed by one explicit operation. Keep the original callback for replay."""
    body = canonical_labels(body)
    if not isinstance(body, dict) or not isinstance(body.get("ops"), list) or len(body["ops"]) != 1:
        return body
    op = body["ops"][0]
    if not isinstance(op, dict):
        return body
    if op.get("op") == "open_intent":
        if "intent" not in op:
            return dict(body, ops=[dict(op, intent="local:intent")])
    if op.get("op") == "close_run":
        body = dict(body)
        if "reason" not in op and isinstance(body.get("rationale"), str) and body["rationale"].strip():
            body["ops"] = [dict(op, reason=body["rationale"])]
        # A sole, explicit close is already a graph amendment. The canonical validator
        # still checks all scientific fields and rejects unknown mode values.
        if body.get("mode") == "resolve":
            body["mode"] = "amend"
    return body


def _choice(field, message, options=()):
    return SchemaInvalid(message, details={"reason": "branch_selection_required",
                                          "field": field, "options": sorted(options)})


def raise_choices(issues):
    """Keep the first owner's error and list all independently decidable selections."""
    first = issues[0]
    if len(issues) > 1:
        choices = []
        for exc in issues:
            d = exc.details
            choices.extend(d.get("choices") or [{
                "field": d.get("public_field", d["field"]), "options": d.get("allowed_units", d.get("options", [])),
                **({"unknown_units": d["unknown_units"]} if "unknown_units" in d else {})}])
        first.details["choices"] = choices
    raise first


def _manifest_for_cap(conn, capability, scope_info=None):
    try:
        return registry.candidate(conn, capability)["manifest"]
    except Exception:
        if scope_info and capability in scope_info.get("selectable", {}):
            from ..capabilities import shipped
            from ..plugins import loader
            from ..plugins.catalog import Pin
            choice = scope_info["selectable"][capability]
            provider = choice.get("provider")
            if not provider and capability in shipped.MANIFESTS:
                decl_path = config.HARNESS_ROOT / shipped.MANIFESTS[capability]
                if decl_path.is_file():
                    from . import v62_catalog
                    card = v62_catalog._release_method_card(capability, decl_path, with_manifest=True)
                    if not choice.get("digest") or card.get("portable_sha256") == choice["digest"]:
                        return card["_manifest"]
            if provider and "@" in provider:
                pid, pver = provider.rsplit("@", 1)
                saved_digest = choice.get("provider_digest")
                owner = Pin(pid, pver, saved_digest) if saved_digest else (pid, pver)
                loaded = loader.bootstrap(selected=[owner])
                for pkg in loaded.plugins.values():
                    ref = goal_plugins._methods(pkg).get(capability)
                    if ref is not None:
                        return shipped._package_bundle(pkg, ref)["manifest"]
        raise


def _job_requirements(conn, allowed, node, *, scope_info=None):
    capability = node.get("capability")
    if not isinstance(capability, str):
        raise SchemaInvalid("Specify the measurement's pinned capability in ops[].capability")
    if capability not in allowed:
        raise ScopeDenied("Capability is outside the assigned method catalog")
    method = _manifest_for_cap(conn, capability, scope_info=scope_info)
    return method, JobService._budget_amounts(manifest.effective_resources(method, {}))


def _probe_budget(conn, allowed, jobs, *, scope_info=None, run_id=None):
    """Account for every proposed Job using the Job owner's resource calculation."""
    if not jobs:
        return None
    from . import budget_pool
    from .. import budgets as _budgets
    pooled = bool(run_id and budget_pool.enabled(conn, run_id))
    ceiling = None if pooled else config.limits()["budget_profiles"]["native_mvp"]
    totals = Counter()
    for job in jobs:
        method, demand = _job_requirements(conn, allowed, job, scope_info=scope_info)
        if method["kind"] == manifest.STDIO_KIND:
            return None
        if not pooled and ("gpu_jobs" in demand or
                           any(quantity > ceiling.get(unit, 0) for unit, quantity in demand.items())):
            return None
        totals.update(demand)
    if pooled:
        root_ref = _budgets.budget_for(conn, run_id=run_id)
        headroom = budget_pool.root_pool_headroom(conn, run_id, root_ref, totals)
        shortfalls = []
        for key, requested in sorted(totals.items()):
            info = headroom.get(key) or {"limit": None, "spent": 0, "reserved": 0, "available": 0}
            if info["limit"] is None:
                shortfalls.append({
                    "key": key, "requested": requested, "limit": None, "spent": info["spent"],
                    "reserved": info["reserved"], "available": 0, "short_by": requested,
                    "funding_source": "root_pool", "parent_budget_ref": root_ref,
                    "why": "the Run root budget has no line for this resource",
                })
            elif info["limit"] == 0:
                shortfalls.append({
                    "key": key, "requested": requested, "limit": 0, "spent": info["spent"],
                    "reserved": info["reserved"], "available": 0, "short_by": requested,
                    "funding_source": "root_pool", "parent_budget_ref": root_ref, "prohibited": True,
                    "why": "the Run root budget prohibits this resource (limit is 0)",
                })
            elif requested > info["available"]:
                shortfalls.append({
                    "key": key, "requested": requested, "limit": info["limit"], "spent": info["spent"],
                    "reserved": info["reserved"], "branch_promises": info.get("branch_promises", 0),
                    "available": info["available"], "short_by": requested - info["available"],
                    "funding_source": "root_pool", "parent_budget_ref": root_ref,
                    "why": "not enough unallocated headroom left in the Run root pool",
                })
        if shortfalls:
            budget_pool.raise_shortfalls(
                conn,
                budget_ref=root_ref,
                shortfalls=shortfalls,
                subject=["implicit_branch", jobs[0].get("node") or "add_node"],
                scope="run",
            )
    return dict(totals)


def _scoped_method(conn, run_id, scope_info, cap, index):
    from . import atomic_select
    receipt = {}
    resolved, options, refusal = atomic_select.resolve_capability_ref(
        cap, scope_info, conn=conn, run_id=run_id, receipt_out=receipt
    )
    if resolved is not None or (refusal == "selection_required" and options):
        return resolved, options, receipt
    details = {"capability": cap, "field": f"ops[{index}].capability"}
    if refusal == "banned":
        raise ScopeDenied(f"Current human intent forbids method {cap}", details=details)
    if refusal == "explicitly_disabled":
        raise ScopeDenied(f"Method {cap} was explicitly disabled and cannot be auto-selected",
                          details=dict(details, reason="capability_disabled"))
    if refusal == "no_verified_default_version":
        raise ScopeDenied(
            f"No verified default version is available for {cap}; visible version(s) failed admission verification",
            details=dict(details, reason=refusal, gap_report=receipt.get("gap_report")),
        )
    raise ScopeDenied("Capability is outside the assigned method catalog", details=details)


def _require_selection(choices):
    first = choices[0]
    raise SchemaInvalid("Choose the scientific inputs or outputs listed in choices", details={
        "reason": "selection_required", "field": first["field"], "options": first["options"], "choices": choices})


def _probe_fields(conn, run_id, snapshot, ops, allowed, local, *, scope_info=None, routing_receipts_out=None,
                  caller_positions=None):
    """Resolve only references whose identity follows from this actor's visible choices."""
    from . import catalog_index
    choices, producers = [], {}
    wanted = {ref for op in ops if op.get("op") == "add_node" for ref in op.get("inputs", ())}
    own_branch = snapshot.get("module", {}).get("branch_id")
    for row in snapshot.get("nodes", ()):
        ref = row["node_id"]
        if ref not in wanted:
            continue
        if cap := row.get("commission", {}).get("capability"):
            producers[ref] = cap
        elif own_branch and row.get("branch_id") == own_branch:
            node = conn.execute("SELECT spec_json FROM v6_nodes WHERE run_id=? AND node_id=? AND branch_id=?",
                                (run_id, ref, own_branch)).fetchone()
            if node:
                producers[ref] = json.loads(node[0])["capability"]
    selectable = set(scope_info["selectable"]) if scope_info else set()
    effective_allowed = set(allowed) | selectable
    for index, op in enumerate(ops):
        if op["op"] != "add_node":
            continue
        cap = op["capability"]
        orig_cap = cap
        if scope_info is not None:
            resolved, cap_options, receipt = _scoped_method(conn, run_id, scope_info, cap, index)
            if resolved is None:
                choices.append({"field": f"ops[{index}].capability", "options": cap_options})
                continue
            cap = op["capability"] = resolved
            if routing_receipts_out is not None and receipt:
                routing_receipts_out[op["node"]] = receipt
        else:
            if "@" not in cap:
                options = sorted(k for k in effective_allowed if k.rpartition("@")[0] == cap)
                if len(options) == 1:
                    cap = op["capability"] = options[0]
                elif options:
                    choices.append({"field": f"ops[{index}].capability", "options": options})
                    continue
            if cap not in effective_allowed:
                raise ScopeDenied("Capability is outside the assigned method catalog")
            if routing_receipts_out is not None:
                routing_receipts_out[op["node"]] = {
                    "requested_capability": orig_cap,
                    "resolved_capability": cap,
                    "resolution_source": "explicit_pin" if "@" in orig_cap else "single_authorized_version",
                }
        producers[op["node"]] = cap

    installed_by_cap = None
    for index, op in enumerate(ops):
        if op["op"] != "add_node" or op["capability"] not in effective_allowed:
            continue
        # Pure-format normalization: coerce JSON bool -> "true"/"false" when manifest parameter defaults expect strings.
        params_map = op.get("parameters")
        if isinstance(params_map, dict) and any(isinstance(v, bool) for v in params_map.values()):
            try:
                m_doc = _manifest_for_cap(conn, op["capability"], scope_info=scope_info)
            except Exception:
                m_doc = None
            if isinstance(m_doc, dict):
                p_defaults = m_doc.get("parameter_defaults") or {}
                for pk, pv in list(params_map.items()):
                    if isinstance(pv, bool) and p_defaults.get(pk) in ("true", "false"):
                        params_map[pk] = "true" if pv else "false"
        prefix = f"ops[{index}]"
        refs = op.setdefault("inputs", [])
        if not refs:
            method = None
            try:
                method = registry.candidate(conn, op["capability"])["manifest"]
            except Exception:
                if installed_by_cap is None:
                    installed_by_cap = {row["capability_version"]: row for row in catalog_index.installed_methods()}
                card = installed_by_cap.get(op["capability"])
                if card is not None:
                    card_manifest = card.get("manifest") if isinstance(card.get("manifest"), dict) else None
                    opt_roles = manifest.optional_input_roles(card_manifest) if card_manifest else set()
                    roles = [r for r in (card.get("inputs") or []) if r not in opt_roles]
                    if roles:
                        visible = snapshot.get("materials", [])
                        choices.append({"field": prefix + ".inputs", "roles": roles,
                                        "options": [item["artifact_ref"] for item in visible]})
                    continue
            opt_roles = manifest.optional_input_roles(method)
            roles = [r for r in manifest.ordered_input_roles(method) if r not in opt_roles]
            if roles or "{inputs.json}" in method["entry"]["argv_template"]:
                visible = snapshot.get("materials", [])
                binding = local.get(op["capability"])
                provider = goal_plugins.method(conn, run_id, op["capability"],
                                               module_binding={"descriptor": binding} if binding else None)
                simple = not (provider and provider.bind) and "{inputs.json}" not in method["entry"]["argv_template"]
                automatic = []
                from ..capabilities import contract as capability_contract
                slot_types = capability_contract.manifest_input_object_types(method)
                for role in roles:
                    matches = [item["artifact_ref"] for item in visible if item.get("role") == role]
                    if not matches:
                        expected_otype = slot_types.get(role)
                        if expected_otype:
                            matches = [
                                item["artifact_ref"] for item in visible
                                if item.get("object_type") == expected_otype
                            ]
                    if len(matches) == 1:
                        automatic.extend(matches)
                if simple and roles and len(automatic) == len(roles) and len(set(automatic)) == len(roles):
                    op["inputs"] = refs = automatic
                else:
                    choices.append({"field": prefix + ".inputs", "roles": roles,
                                    "options": [item["artifact_ref"] for item in visible]})
        selected = {p["index"] for p in op.get("input_ports", [])}
        for i, ref in enumerate(refs):
            if i in selected or ref not in producers:
                continue
            try:
                parent = registry.candidate(conn, producers[ref])["manifest"]
            except Exception:
                continue
            names = sorted(out["name"] for out in parent["outputs"] if not manifest.is_dir_output(out))
            if len(names) == 1:
                op.setdefault("input_ports", []).append({"index": i, "output": names[0]})
            elif names:
                source = (caller_positions or {}).get((index, i))
                field = f"{prefix}.inputs[{source}].output" if source is not None else f"{prefix}.input_ports[{i}]"
                choices.append({"field": field, "producer": ref, "options": names,
                                "input_index": source if source is not None else i})
    return choices


def normalize(conn, task, goal, body, *, module=None, scope_info=None, routing_receipts_out=None,
              caller_positions=None):
    decision = deepcopy(body)
    if not isinstance(decision, dict) or not isinstance(decision.get("ops"), list):
        raise SchemaInvalid("Supply the decision's operations in ops")
    ops = decision["ops"]
    if any(not isinstance(op, dict) for op in ops):
        raise SchemaInvalid("Each graph operation must be an object")
    decision.setdefault("mode", "amend" if ops else "resolve")
    # Unambiguously normalize empty-ops amend to resolve when the caller only intends to wait
    # (never when closure/comparison fields are present).
    if (
        decision.get("mode") == "amend"
        and not ops
        and harness_policy.active(conn, goal["run_id"])
        and not ({"stop_reason", "closeout_evidence_table", "disposition"} & set(decision))
    ):
        decision["mode"] = "resolve"
    decision.setdefault("evidence_refs", [])
    opens = [op for op in ops if op.get("op") == "open_branch"]
    jobs = [op for op in ops if op.get("op") == "add_node"]
    names = _subject_names(ops)
    modern = bool(jobs) and harness_policy.active(conn, goal["run_id"])
    referenced = {j["branch"] for j in jobs if isinstance(j.get("branch"), str) and j["branch"].startswith("local:")}
    referenced -= {op.get("branch") for op in opens}
    for op in opens:
        if "branch" not in op:
            if len(opens) != 1 and not (modern and sum("branch" not in b for b in opens) == len(referenced) == 1):
                raise _choice("ops[].branch", "Assign a distinct local: branch name to each new branch")
            op["branch"] = next(iter(referenced)) if modern and len(referenced) == 1 else _alias(names, "branch")
    for job in jobs:
        if "node" not in job:
            job["node"] = _alias(names, "measurement")
        job.setdefault("parameters", {})
    snapshot = json.loads(task["snapshot_json"]) if jobs else {}
    allowed = set(json.loads(goal["capabilities_json"]))
    local = {}
    if modern and module is not None:
        from . import module_methods, v62_catalog
        local = {r["capability_version"]: r for r in module_methods.catalog(conn, goal["run_id"], task["scope"])}
        allowed.intersection_update(v62_catalog.effective_methods(conn, goal["run_id"], json.loads(module["grant_json"])))
        allowed.update(local)
    if scope_info is not None:
        allowed = set(scope_info["enabled"]) | set(scope_info["selectable"])
    choices = (
        _probe_fields(
            conn,
            goal["run_id"],
            snapshot,
            ops,
            allowed,
            local,
            scope_info=scope_info,
            routing_receipts_out=routing_receipts_out,
            caller_positions=caller_positions,
        )
        if modern
        else []
    )
    if not modern and routing_receipts_out is not None:
        for job in jobs:
            cap = job.get("capability")
            if isinstance(cap, str) and "@" in cap:
                routing_receipts_out[job["node"]] = {
                    "requested_capability": cap,
                    "resolved_capability": cap,
                    "resolution_source": "explicit_pin",
                }

    nodes = {row["node_id"] for row in snapshot.get("nodes", ())}
    nodes.update(job["node"] for job in jobs if isinstance(job["node"], str))
    for job in jobs:
        if isinstance(job.get("inputs"), list):
            inferred = list(dict.fromkeys(ref for ref in job["inputs"] if isinstance(ref, str) and ref in nodes))
            declared = job.setdefault("depends_on", inferred)
            if modern and isinstance(declared, list):
                declared.extend(ref for ref in inferred if ref not in declared)

    implicit = None
    if jobs:
        if module is not None:
            candidates = [module["branch_id"]]
        elif task["scope"] != "run":
            candidates = [task["scope"].removeprefix("branch:")]
        else:
            candidates = [row["branch_id"] for row in snapshot.get("branches", ())
                          if row["status"] == "OPEN" and not row.get("spec", {}).get("module_instance_id")]
            candidates.extend(op["branch"] for op in opens if isinstance(op["branch"], str))
            if (not candidates and not choices and all("branch" not in j for j in jobs) and
                    ((modern and all(op["op"] in ("add_node", "open_intent", "bind_intent") for op in ops))
                     or (len(ops) == 1 and json.loads(task["base_json"] or "null") is None))):
                minimum = _probe_budget(conn, allowed, jobs, scope_info=scope_info, run_id=goal["run_id"])
                if minimum is not None:
                    implicit = _alias(names, "measurement-branch")
                    ops.insert(0, {"op": "open_branch", "branch": implicit, "budget_limits": minimum})
                    candidates.append(implicit)
        if choices:
            if len(candidates) > 1:
                choices.extend({"field": f"ops[{i}].branch", "options": candidates} for i, op in enumerate(ops)
                               if op["op"] == "add_node" and "branch" not in op)
            _require_selection(choices)
        for job in jobs:
            if "branch" not in job:
                if len(candidates) != 1:
                    if candidates:
                        msg = "Choose the measurement branch from options"
                    else:
                        _, needed = _job_requirements(conn, allowed, job, scope_info=scope_info)
                        msg = ("Open an explicit funded branch for this measurement. Include open_branch "
                               "and add_node in the same ops list (hypothesis, method_family, alternative, "
                               "discriminating_observation and stop_condition are optional). Give the "
                               "branch and node distinct local: names. Set open_branch.branch=local:study, "
                               "add_node.branch=local:study and add_node.node=local:measurement, or omit all three. "
                               "This Job requires budget_limits of at least " + json.dumps(needed, sort_keys=True))
                    raise _choice("ops[].branch", msg, candidates)
                job["branch"] = candidates[0]
    if opens and harness_policy.active(conn, goal["run_id"]):
        from . import budget_pool
        from .. import budgets as _budgets
        pooled_run = budget_pool.enabled(conn, goal["run_id"])
        for op in opens:
            if "budget_limits" not in op:
                same_branch = [job for job in jobs if job["branch"] == op["branch"]]
                minimum = (
                    _probe_budget(conn, allowed, same_branch, scope_info=scope_info, run_id=goal["run_id"])
                    if same_branch
                    else None
                )
                if minimum is None and pooled_run:
                    # Standalone open_branch without explicit budget_limits draws atomically from
                    # the Run root pool under root_on_demand/1. Supply a minimal schema-valid line
                    # so contracts/mcp_tools.json (minProperties=1) stays intact without phantom locks.
                    root_ref = _budgets.budget_for(conn, run_id=goal["run_id"])
                    root_limits = _budgets.state(conn, root_ref)["limits"] if root_ref else {}
                    placeholder_key = next(
                        (k for k in ("job_submissions", "cpu_seconds", "api_calls", "worker_tasks") if root_limits.get(k, 0) > 0),
                        None,
                    )
                    if placeholder_key is None:
                        placeholder_key = next((k for k, v in root_limits.items() if isinstance(v, (int, float)) and v > 0), "job_submissions")
                    minimum = {placeholder_key: 1}
                if minimum is None:
                    msg = "Set budget_limits for this branch's work"
                    if len(same_branch) == 1:
                        _, needed = _job_requirements(conn, allowed, same_branch[0], scope_info=scope_info)
                        msg += ". The attached Job requires at least " + json.dumps(needed, sort_keys=True)
                    raise _choice("ops[].budget_limits", msg)
                op["budget_limits"] = minimum
    elif jobs:
        for op in opens:
            if "budget_limits" not in op:
                same_branch = [job for job in jobs if job["branch"] == op["branch"]]
                minimum = (
                    _probe_budget(conn, allowed, same_branch, scope_info=scope_info, run_id=goal["run_id"])
                    if len(jobs) == len(same_branch) == 1
                    else None
                )
                if minimum is None:
                    msg = "Set budget_limits for this branch's work"
                    if len(same_branch) == 1:
                        _, needed = _job_requirements(conn, allowed, same_branch[0], scope_info=scope_info)
                        msg += ". The attached Job requires at least " + json.dumps(needed, sort_keys=True)
                    raise _choice("ops[].budget_limits", msg)
                op["budget_limits"] = minimum
    if "reconsider_when" not in decision:
        watches = [{"event": "job_settled", "subject_ref": job["node"]} for job in jobs]
        # Existing owner coalesces these events and filters private module observations.
        watches += [{"event": "evidence_added", "subject_ref": "run"},
                    {"event": "budget_changed", "subject_ref": "run"}]
        decision["reconsider_when"] = watches
    return decision, implicit
