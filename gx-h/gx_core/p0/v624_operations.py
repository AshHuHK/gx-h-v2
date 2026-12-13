"""Expand only the mechanical parts of a decision before canonical graph validation."""
from collections import Counter
from copy import deepcopy
import json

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

_ADD_NODE_FIELD_ALIASES = {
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
}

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
                val = [val.strip()]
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
                            node_role_orders=None, caller_positions=None):
    """Normalize {role: artifact_ref} or [{role, artifact_ref}] inputs into argv_template role order.

    Supports omitting optional roles at any position (trailing or middle) while preserving
    the exact caller-requested {role: ref} mapping for three-way slot reconciliation.
    Under working_plan_policy, also repairs strictly bijective legacy alphabetical positional
    lists (e.g., from pre-fix alphabetical catalog snapshots) without ever altering valid
    ordered lists or masking real version mismatches.
    """
    from . import fault_triage

    raw = op.get("inputs")
    cap = op.get("capability")
    if not isinstance(cap, str) or not cap.strip():
        return None
    named = isinstance(raw, dict) or (isinstance(raw, list) and any(isinstance(item, dict) for item in raw))
    # The internal graph only accepts positional strings. A named call must resolve
    # its method first or the wire check will blame the caller's valid input syntax.
    if named and scope_info is not None:
        if "@" not in cap or cap not in scope_info["enabled"]:
            cap, options, _ = _scoped_method(conn, run_id, scope_info, cap, index)
            if cap is None:
                _require_selection([{"field": f"ops[{index}].capability", "options": options}])
    elif "@" not in cap and scope_info is not None:
        from . import atomic_select
        resolved, _, _ = atomic_select.resolve_capability_ref(cap, scope_info, conn=conn, run_id=run_id)
        if resolved is not None:
            cap = resolved
    try:
        method = _manifest_for_cap(conn, cap, scope_info=scope_info)
    except Exception:
        if named and scope_info is not None:
            raise
        return None

    ordered_roles = manifest.ordered_input_roles(method)

    # Positional list[str]: keep verbatim unless strictly bijective legacy alphabetical order
    if isinstance(raw, list) and all(isinstance(item, str) for item in raw):
        if not working_plan_policy or not ordered_roles or len(raw) != len(ordered_roles):
            return None
        alpha_roles = manifest.input_roles(method)
        if alpha_roles == ordered_roles or op.get("input_ports"):
            return None
        inferred = [fault_triage.infer_role_from_artifact(conn, run_id, ref) for ref in raw]
        # Only reorder if EVERY ref unambiguously matches alpha_roles[i] AND at least one mismatches ordered_roles[i]
        if (
            all(inf is not None and inf == alpha_roles[i] for i, inf in enumerate(inferred))
            and any(inferred[i] != ordered_roles[i] for i in range(len(raw)))
        ):
            # Legacy adapter shorthand only. A fixed method's positional list
            # is authoritative even if artifact provenance suggests other roles.
            provider = goal_plugins.method(conn, run_id, cap)
            if not (provider and provider.bind):
                return None
            by_alpha = {alpha_roles[i]: raw[i] for i in range(len(raw))}
            if node_role_orders is not None and isinstance(op.get("node"), str):
                node_role_orders[op["node"]] = ordered_roles
            reordered = [by_alpha[r] for r in ordered_roles]
            return reordered, [], {r: by_alpha[r] for r in ordered_roles}
        return None

    pairs = []
    if isinstance(raw, dict):
        if not all(isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip() for k, v in raw.items()):
            return None
        pairs = [(k.strip(), v.strip(), None, None) for k, v in raw.items()]
    elif isinstance(raw, list) and raw and all(isinstance(item, dict) for item in raw):
        for source_index, item in enumerate(raw):
            prefix = f"ops[{index}].inputs[{source_index}]."
            item, _ = _apply_alias_map(
                {k: v.strip() if isinstance(v, str) else v for k, v in item.items()},
                _INPUT_ALIASES, field_prefix=prefix)
            role, ref = item.get("role"), item.get("ref")
            out_port = item.get("output")
            if not (isinstance(role, str) and role.strip() and isinstance(ref, str) and ref.strip()):
                return None
            field = prefix + "output"
            if "output" in item and not (isinstance(out_port, str) and out_port.strip()):
                raise SchemaInvalid("An output selector must be a nonempty string",
                                    details={"reason": "invalid_output_selector", "field": field})
            pairs.append((role, ref, out_port, source_index))
    else:
        return None

    if not ordered_roles:
        if not pairs:
            return [], [], {}
        raise SchemaInvalid(
            f"{cap} takes no input artifacts; supply inputs=[]",
            details={
                "field": f"ops[{index}].inputs",
                "reason": "unexpected_inputs",
                "capability": cap,
                "declared_input_roles": [],
                "supplied_roles": [pair[0] for pair in pairs],
            },
        )
    by_role = {}
    unmatched_pairs = []
    for role, ref, out_port, source_index in pairs:
        if role in ordered_roles:
            if role in by_role:
                raise SchemaInvalid(
                    f"Duplicate input role {role!r} for {cap}",
                    details={"field": f"ops[{index}].inputs", "capability": cap, "declared_input_roles": ordered_roles},
                )
            by_role[role] = (ref, out_port, source_index)
        else:
            unmatched_pairs.append((role, ref, out_port, source_index))

    if unmatched_pairs:
        remaining_roles = [r for r in ordered_roles if r not in by_role]
        still_unmatched = []
        for role, ref, out_port, source_index in unmatched_pairs:
            norm = role.lower().replace("-", "_")
            candidates = [
                d for d in remaining_roles
                if d.lower().replace("-", "_") == norm
                or d.lower().replace("-", "_").endswith("_" + norm)
                or norm.endswith("_" + d.lower().replace("-", "_"))
            ]
            if len(candidates) == 1:
                chosen = candidates[0]
                by_role[chosen] = (ref, out_port, source_index)
                remaining_roles.remove(chosen)
            else:
                still_unmatched.append(role)
        if still_unmatched:
            raise SchemaInvalid(
                f"Unknown or ambiguous named input role(s) {still_unmatched} for {cap}; expected roles {ordered_roles}",
                details={
                    "field": f"ops[{index}].inputs",
                    "reason": "unknown_input_role",
                    "capability": cap,
                    "declared_input_roles": ordered_roles,
                    "unknown_roles": still_unmatched,
                },
            )

    # Only the pinned argv declaration can make a fixed slot optional. An older
    # custom binder may fill absent dynamic materials itself, subject to validation.
    optional = manifest.optional_input_roles(method)
    required = set(ordered_roles) - optional
    padding = {}
    if by_role and required.difference(by_role) and not optional and conn is not None:
        provider = goal_plugins.method(conn, run_id, cap)
        if provider and provider.bind:
            desc = (provider.describe(cap) or {}) if provider.describe else {}
            required = set(desc.get("required_governed_roles") or ())
            # Only a versioned compatibility adapter may identify a placeholder.
            # Never fill anonymous holes with the first input of an arbitrary method.
            contract = (goal_plugins.science_contract(provider, cap) or {}
                        if goal_plugins.declared_contract(provider, cap) is None else {})
            gap, source = contract.get("criteria_role"), contract.get("target_role")
            if gap in ordered_roles and gap not in by_role and source in by_role:
                if any(r in by_role for r in ordered_roles[ordered_roles.index(gap) + 1:]):
                    padding[gap] = by_role[source][0]
    missing_required = [r for r in ordered_roles if r in required and r not in by_role and r not in padding]
    if missing_required:
        raise SchemaInvalid(
            f"Missing required input role(s) {missing_required} for {cap}; expected roles {ordered_roles}",
            details={
                "field": f"ops[{index}].inputs",
                "reason": "missing_input_role",
                "role": missing_required[0],
                "capability": cap,
                "declared_input_roles": ordered_roles,
                "missing_roles": missing_required,
            },
        )

    roles = [r for r in ordered_roles if r in by_role or r in padding]
    ordered_refs = [by_role[r][0] if r in by_role else padding[r] for r in roles]
    requested_named = {r: by_role[r][0] for r in roles if r in by_role}
    if node_role_orders is not None and isinstance(op.get("node"), str):
        node_role_orders[op["node"]] = roles
    if caller_positions is not None:
        for pos, role in enumerate(roles):
            if role in by_role and by_role[role][2] is not None:
                caller_positions[index, pos] = by_role[role][2]
    ports = _merge_output_selectors(op, index, roles, by_role)
    return ordered_refs, ports, requested_named


def _merge_output_selectors(op, index, roles, by_role):
    """Numeric selectors address the compact, declared-order inputs. Keep both error paths."""
    selected = {i: by_role[r][1:] for i, r in enumerate(roles) if r in by_role and by_role[r][1]}
    explicit = op.get("input_ports", [])
    if not selected or not isinstance(explicit, list):
        return []  # Preserve the original wire shape, including invalid values, for validation.
    merged = []
    for pos, port in enumerate(explicit):
        if isinstance(port, dict) and type(port.get("index")) is int and port["index"] in selected:
            expected, source_index = selected.pop(port["index"])
            if port.get("output") != expected:
                raise SchemaInvalid("Conflicting output selectors for one input", details={
                    "reason": "conflicting_input_output", "input_index": port["index"],
                    "field": f"ops[{index}].input_ports[{pos}].output",
                    "other_field": f"ops[{index}].inputs[{source_index}].output",
                    "requested_output": port.get("output"), "inline_output": expected,
                })
        merged.append(port)
    merged.extend({"index": i, "output": name} for i, (name, _) in selected.items())
    return merged


def prepare_shorthand(
    conn,
    run_id,
    body,
    *,
    scope_info=None,
    working_plan_policy=False,
    named_inputs_out=None,
    node_role_orders=None,
    source_indices_out=None,
    caller_positions=None,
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

    # 2) Reserve explicit names before assigning aliases. The graph compiler consumes these
    # same aliases even when normalize() later inserts a branch ahead of the jobs.
    if isinstance(ops, list):
        names = _subject_names(ops)
        for index, op in enumerate(ops):
            if not isinstance(op, dict) or op.get("op") != "add_node":
                continue
            if "node" not in op:
                op = dict(op, node=_alias(names, "measurement"))
                _mut()["ops"][index] = deepcopy(op)
            if not isinstance(op["node"], str):
                continue  # Wire validation reports the invalid name.
            if source_indices_out is not None:
                source_indices_out[op["node"]] = index
            if "inputs" in op:
                converted = _normalize_named_inputs(
                    conn,
                    run_id,
                    op,
                    index,
                    scope_info=scope_info,
                    working_plan_policy=working_plan_policy, node_role_orders=node_role_orders,
                    caller_positions=caller_positions,
                )
                if converted is not None:
                    ordered_refs, extra_ports, requested_named = converted
                    target = _mut()["ops"][index]
                    target["inputs"] = ordered_refs
                    if extra_ports:
                        target["input_ports"] = extra_ports
                    if named_inputs_out is not None and requested_named:
                        named_inputs_out[op["node"]] = dict(requested_named)

    # 3) Under working_plan policy, normalize bare new open_branch labels -> local:<slug>
    #    and fill omitted boilerplate prose on open_branch from rationale / attached node
    if working_plan_policy and isinstance(ops, list):
        import re as _re
        existing_branches = {
            r[0] for r in conn.execute("SELECT branch_id FROM v6_branches WHERE run_id=?", (run_id,)).fetchall()
        }
        branch_renames: dict[str, str] = {}
        for index, op in enumerate(ops):
            if not (isinstance(op, dict) and op.get("op") == "open_branch"):
                continue
            b_ref = op.get("branch")
            if isinstance(b_ref, str) and b_ref.strip() and not b_ref.startswith("local:") and b_ref not in existing_branches:
                slug = _re.sub(r"\s+", "_", b_ref.strip())
                if slug:
                    branch_renames[b_ref] = "local:" + slug
        if branch_renames:
            mut = _mut()
            for o in mut["ops"]:
                if isinstance(o, dict) and isinstance(o.get("branch"), str) and o["branch"] in branch_renames:
                    o["branch"] = branch_renames[o["branch"]]
            for item in mut.get("adopt_governing_versions") or ():
                if isinstance(item, dict) and isinstance(item.get("branch"), str) and item["branch"] in branch_renames:
                    item["branch"] = branch_renames[item["branch"]]
            for w in mut.get("reconsider_when") or ():
                if isinstance(w, dict) and isinstance(w.get("subject_ref"), str) and w["subject_ref"] in branch_renames:
                    w["subject_ref"] = branch_renames[w["subject_ref"]]
            ops = mut["ops"]

        rationale = str(body.get("rationale") or "").strip() or "Explore selected scientific route."
        for index, op in enumerate(ops):
            if not (isinstance(op, dict) and op.get("op") == "open_branch"):
                continue
            b_ref = op.get("branch")
            attached = [
                o for o in ops
                if isinstance(o, dict) and o.get("op") == "add_node"
                and (b_ref is None or o.get("branch") == b_ref or "branch" not in o)
            ]
            caps = [str(o.get("capability")) for o in attached if o.get("capability")]
            q = next((str(o.get("question")).strip() for o in attached if isinstance(o.get("question"), str) and o["question"].strip()), "")
            defaults = {
                "hypothesis": q or rationale[:240],
                "method_family": caps[0].split("@")[0] if caps else "research_route",
                "alternative": "Pivot or stop if intermediate evidence falsifies or fails to support this route.",
                "discriminating_observation": q or "Settled output artifacts and metrics from this branch.",
                "stop_condition": "Stop when evidence answers the branch question or remaining routes dominate.",
            }
            missing = [k for k in defaults if k not in op]
            if missing and (attached or rationale):
                target = _mut()["ops"][index]
                for k in missing:
                    target[k] = defaults[k]

    # 4) Normalize reconsider_when unambiguous event synonyms
    watches = body.get("reconsider_when")
    if isinstance(watches, list):
        for idx, w in enumerate(watches):
            if isinstance(w, dict) and isinstance(w.get("event"), str):
                mapped = _WATCH_EVENT_ALIASES.get(w["event"].strip())
                if mapped:
                    _mut()["reconsider_when"][idx]["event"] = mapped

    # 5) adopt_governing_versions: accept branch_id -> branch and verify/strip redundant DB-matching sha256
    adopts = body.get("adopt_governing_versions")
    if isinstance(adopts, list):
        for idx, item in enumerate(adopts):
            if not isinstance(item, dict):
                continue
            if "branch_id" in item and "branch" not in item and isinstance(item["branch_id"], str) and item["branch_id"].strip():
                t_item = _mut()["adopt_governing_versions"][idx]
                t_item["branch"] = item["branch_id"]
                del t_item["branch_id"]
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
        if isinstance(op["intent"], str) and not op["intent"].startswith("local:"):
            raise SchemaInvalid("ops[0].intent must be a new local: label, or omit it for a single open_intent.",
                                details={"field":"ops[0].intent"})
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
                    roles = list(card.get("inputs") or [])
                    if roles:
                        visible = snapshot.get("materials", [])
                        choices.append({"field": prefix + ".inputs", "roles": roles,
                                        "options": [item["artifact_ref"] for item in visible]})
                    continue
            roles = manifest.ordered_input_roles(method)
            if roles or "{inputs.json}" in method["entry"]["argv_template"]:
                visible = snapshot.get("materials", [])
                binding = local.get(op["capability"])
                provider = goal_plugins.method(conn, run_id, op["capability"],
                                               module_binding={"descriptor": binding} if binding else None)
                simple = not (provider and provider.bind) and "{inputs.json}" not in method["entry"]["argv_template"]
                automatic = []
                for role in roles:
                    matches = [item["artifact_ref"] for item in visible if item.get("role") == role]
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
                               "and add_node in the same ops list. Supply your hypothesis, method_family, "
                               "alternative, discriminating_observation and stop_condition as text. Give the "
                               "branch and node distinct local: names. Set open_branch.branch=local:study, "
                               "add_node.branch=local:study and add_node.node=local:measurement, or omit all three. "
                               "This Job requires budget_limits of at least " + json.dumps(needed, sort_keys=True))
                    raise _choice("ops[].branch", msg, candidates)
                job["branch"] = candidates[0]
        for op in opens:
            if "budget_limits" not in op:
                same_branch = [job for job in jobs if job["branch"] == op["branch"]]
                minimum = (
                    _probe_budget(conn, allowed, same_branch, scope_info=scope_info, run_id=goal["run_id"])
                    if modern or len(jobs) == len(same_branch) == 1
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
