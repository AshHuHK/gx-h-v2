"""Fulfil accepted graph nodes with the existing GX Job owner, including after cold restart."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from functools import cache, lru_cache
import json
import stat

from ..capabilities import contract as capability_contract, environments, input_domain, manifest, registry, shipped, storage
from ..domain import clock, ids, machines
from ..errors import (
    ApprovalRequired,
    ArtifactHashMismatch,
    ArtifactNotFound,
    BudgetExceeded,
    DependencyUnmet,
    EnvNotReady,
    GxError,
    HoldActive,
    IdempotencyConflict,
    PhaseDenied,
    ResourceDenied,
    SchemaInvalid,
    ScopeDenied,
)
from ..jobs import cpu_queue
from ..jobs import diagnostics
from ..jobs.service import JobService, PURPOSE_WORKFLOW, TERMINAL
from ..persistence import store
from . import manifest as execution
from . import harness_policy, module_methods, research_window, upcasters, v6_method_context, v6_prospective, v62_evidence
from ..plugins import goal as goal_plugins

def _is_publication_original(cap: Any) -> bool:
    return isinstance(cap, str) and cap.rpartition("@")[0] == "literature-original"
NODE_TERMINAL = {"SUCCEEDED", "FAILED", "CANCELLED", "REUSED", "BLOCKED", "SKIPPED_UPSTREAM_EMPTY"}


def _tx(conn, run_id, operation):
    return store.transaction(conn, transaction_owner="V6Jobs", operation=operation, run_id=run_id)


def compiled_contract(
    conn,
    run_id,
    cap,
    method_manifest,
    *,
    portable_sha256=None,
    module_binding=None,
    provider=None,
    scope_info=None,
):
    """Compile the single canonical MethodContract shared by catalog, dispatch, and binding."""
    from adapters.scientific import legacy_slot_contracts
    from ..capabilities import contract as capability_contract

    prov_name = None
    prov_digest = None
    descriptor = None
    if module_binding and isinstance(module_binding.get("descriptor"), dict):
        descriptor = module_binding["descriptor"]
    elif conn is not None and run_id:
        descriptor = next(
            (d for d in goal_plugins.catalog(conn, run_id) if d.get("capability_version") == cap),
            None,
        )
    if descriptor:
        portable_sha256 = portable_sha256 or descriptor.get("portable_sha256")
        plugin_doc = descriptor.get("plugin")
        if isinstance(plugin_doc, dict) and plugin_doc.get("id") and plugin_doc.get("version"):
            prov_name = f"{plugin_doc['id']}@{plugin_doc['version']}"
            prov_digest = plugin_doc.get("sha256") or plugin_doc.get("digest")
    elif scope_info and cap in (scope_info.get("selectable") or {}):
        choice = scope_info["selectable"][cap]
        if isinstance(choice, dict):
            portable_sha256 = portable_sha256 or choice.get("digest") or choice.get("portable_sha256")
            prov_name = choice.get("provider")
            prov_digest = choice.get("provider_digest") or choice.get("provider_sha256")

    if provider is None and conn is not None and run_id:
        provider = goal_plugins.method(conn, run_id, cap, module_binding=module_binding)

    pinned_rules = legacy_slot_contracts.slot_rules_for(
        cap,
        provider=prov_name,
        portable_sha256=portable_sha256,
        provider_sha256=prov_digest,
    )
    has_bind = bool(provider and getattr(provider, "bind", None)) or bool(pinned_rules)
    has_sc = bool(provider and getattr(provider, "science_contract", None) is not None)
    return capability_contract.compile_contract(
        method_manifest,
        capability_version=cap,
        portable_sha256=portable_sha256,
        provider=prov_name,
        provider_sha256=prov_digest,
        has_custom_bind=has_bind,
        has_declared_science_contract=has_sc,
        slot_rules=pinned_rules,
    )


def _roles(method, count, named_roles=None):
    roles = manifest.ordered_input_roles(method)
    optional = manifest.optional_input_roles(method)
    if optional:
        supplied = set(named_roles if named_roles is not None else roles[:count])
        roles = [role for role in roles if role in supplied or role not in optional]
    if "{inputs.json}" in method["entry"]["argv_template"]:
        extra = count - len(roles)
        if not 1 <= extra <= 8:
            raise SchemaInvalid("A grouped capability accepts one to eight additional inputs", details={
                "declared_input_roles": roles, "additional_input_range": [1, 8], "input_count": count})
        if named_roles is not None and len(named_roles) == count:
            fixed_set = set(roles)
            grouped = [r for r in named_roles if r not in fixed_set]
            if (
                len(grouped) == extra
                and len(set(grouped)) == extra
                and all(isinstance(r, str) and manifest.GROUPED_ROLE.fullmatch(r) for r in grouped)
            ):
                roles = [*roles, *grouped]
            else:
                roles += ["input_" + chr(ord("A") + i) for i in range(extra)]
        else:
            roles += ["input_" + chr(ord("A") + i) for i in range(extra)]
    if len(roles) != count:
        if len(roles) == 0 and count > 0:
            raise SchemaInvalid(
                f"{method.get('capability_id', 'Capability')}@{method.get('version', '')} takes no input artifacts; supply inputs=[]",
                details={
                    "reason": "unexpected_inputs",
                    "declared_input_roles": [],
                    "input_count": count,
                    "correction": "Set inputs=[] for this capability.",
                },
            )
        missing = roles[count:] if count < len(roles) else []
        if missing:
            raise SchemaInvalid(
                f"Capability requires missing input role(s) {missing} (ordered input roles: {roles})",
                details={
                    "reason": "missing_input_role",
                    "role": missing[0],
                    "missing_roles": missing,
                    "declared_input_roles": roles,
                    "input_count": count,
                    "correction": f"Supply missing required input role(s) {missing} in order.",
                },
            )
        raise SchemaInvalid(f"Capability requires the ordered input roles {roles}", details={
            "declared_input_roles": roles, "input_count": count, "correction": "Supply each required role in order."})
    return roles


def _validate_contract_inputs(mc, method, spec, *, has_custom_bind: bool) -> None:
    """Validate declared input roles against the compiled MethodContract without truncating by count."""
    inputs, spec_edges, role_order = spec["inputs"], spec.get("input_edges"), spec.get("input_role_order")
    if isinstance(spec_edges, list) and len(spec_edges) == len(inputs):
        roles = [str(e.get("role") or "") for e in spec_edges]
    elif isinstance(role_order, list) and len(role_order) == len(inputs):
        roles = [str(r) for r in role_order]
    else:
        if has_custom_bind and any(not s.required for s in mc.fixed_slots):
            min_req = sum(1 for s in mc.fixed_slots if s.required)
            if (mc.grouped_inputs is None and min_req <= len(inputs) <= len(mc.fixed_slots)) or (
                mc.grouped_inputs is not None and len(inputs) >= min_req + mc.grouped_inputs.min_count
            ):
                return
        _roles(method, len(inputs), role_order)
        return
    fixed_order = list(mc.ordered_fixed_roles)
    if len(set(roles)) != len(roles):
        raise SchemaInvalid(f"Duplicate input role in {mc.capability_version}: {roles}",
                            details={"reason": "duplicate_input_role", "capability": mc.capability_version, "declared_input_roles": fixed_order})
    grouped = [r for r in roles if r not in set(fixed_order)]
    if grouped:
        unknown = grouped if mc.grouped_inputs is None else [r for r in grouped if not manifest.GROUPED_ROLE.fullmatch(r)]
        if unknown:
            raise SchemaInvalid(f"Unknown input role(s) {unknown} for {mc.capability_version}; expected roles {fixed_order}",
                                details={"reason": "unknown_input_role", "capability": mc.capability_version, "declared_input_roles": fixed_order, "unknown_roles": unknown})
        if not (mc.grouped_inputs.min_count <= len(grouped) <= mc.grouped_inputs.max_count):
            raise SchemaInvalid(f"{mc.capability_version} requires {mc.grouped_inputs.min_count}–{mc.grouped_inputs.max_count} grouped inputs; got {len(grouped)}",
                                details={"reason": "grouped_inputs_out_of_range", "capability": mc.capability_version})
    elif mc.grouped_inputs is not None and mc.grouped_inputs.min_count > 0:
        raise SchemaInvalid(f"{mc.capability_version} requires {mc.grouped_inputs.min_count}–{mc.grouped_inputs.max_count} grouped inputs",
                            details={"reason": "grouped_inputs_out_of_range", "capability": mc.capability_version})
    if missing := [s.role for s in mc.fixed_slots if s.required and s.role not in set(roles)]:
        raise SchemaInvalid(f"Capability requires missing input role(s) {missing} (ordered input roles: {fixed_order})",
                            details={"reason": "missing_input_role", "role": missing[0], "missing_roles": missing, "declared_input_roles": fixed_order, "input_count": len(inputs)})


def _sync_authorized_lookup_spec(spec, method, actual_bindings, edge_origins, bound_edges=None) -> None:
    """Atomically synchronize (inputs, input_role_order, input_edges, input_ports) after authorized_lookup binding."""
    lookup_roles = [
        r for r in _ordered_roles(method, actual_bindings)
        if edge_origins.get(r) in ("authorized_lookup", "sibling_job_output")
    ]
    if not lookup_roles:
        return
    old_inputs = list(spec.get("inputs") or ())
    old_ports = {int(p["index"]): str(p["output"]) for p in (spec.get("input_ports") or ())
                 if isinstance(p, dict) and type(p.get("index")) is int and isinstance(p.get("output"), str)}
    raw_edges, role_order = spec.get("input_edges"), spec.get("input_role_order")
    if isinstance(raw_edges, list) and len(raw_edges) == len(old_inputs):
        existing = {
            e["role"]: (i, dict(e))
            for i, e in enumerate(raw_edges)
            if isinstance(e, dict) and isinstance(e.get("role"), str)
        }
    elif isinstance(role_order, list) and len(role_order) == len(old_inputs):
        existing = {
            str(r): (i, {
                "role": str(r), "ref": str(old_inputs[i]), "seq": i, "origin": "explicit",
                **({"output": old_ports[i]} if i in old_ports else {}),
            })
            for i, r in enumerate(role_order)
        }
    else:
        explicit_roles = [
            r for r in _ordered_roles(method, actual_bindings)
            if edge_origins.get(r, "explicit") == "explicit"
        ]
        if len(explicit_roles) == len(old_inputs) and all(
            str(actual_bindings.get(r)) == str(old_inputs[i])
            or ((bound_edges or {}).get(r) is not None and bound_edges[r].source_artifact_ref == str(old_inputs[i]))
            for i, r in enumerate(explicit_roles)
        ):
            existing = {
                r: (i, {
                    "role": r, "ref": str(old_inputs[i]), "seq": i, "origin": "explicit",
                    **({"output": old_ports[i]} if i in old_ports else {}),
                })
                for i, r in enumerate(explicit_roles)
            }
        else:
            existing = None

    def _lookup_edge_record(role: str) -> dict:
        origin = edge_origins.get(role, "authorized_lookup")
        rec = {"role": role, "ref": str(actual_bindings[role]), "seq": -1, "origin": origin}
        be = (bound_edges or {}).get(role)
        if origin == "sibling_job_output" and be is not None:
            if be.sibling_anchor_ref:
                rec["sibling_anchor_ref"] = be.sibling_anchor_ref
            if be.sibling_job_id:
                rec["sibling_job_id"] = be.sibling_job_id
            if be.upstream_output_name:
                rec["sibling_output_name"] = be.upstream_output_name
        return rec

    if existing is not None:
        synced, new_ports = [], []
        for new_idx, role in enumerate(_ordered_roles(method, {**existing, **{r: actual_bindings[r] for r in lookup_roles}})):
            if role in existing:
                old_idx, edge = existing[role]
                synced.append(edge)
                if (out_name := edge.get("output") or old_ports.get(old_idx)) is not None:
                    new_ports.append({"index": new_idx, "output": out_name})
            elif role in actual_bindings:
                synced.append(_lookup_edge_record(role))
        spec["inputs"] = [e["ref"] for e in synced]
        spec["input_role_order"] = [e["role"] for e in synced]
        spec["input_edges"] = synced
        if "input_ports" in spec or new_ports:
            spec["input_ports"] = new_ports
        return
    ordered = [r for r in _ordered_roles(method, actual_bindings) if r in actual_bindings]
    new_inputs = [str(actual_bindings[r]) for r in ordered]
    synced_fallback, exp_idx, remapped = [], 0, []
    for i, role in enumerate(ordered):
        origin = (edge_origins or {}).get(role, "explicit")
        if origin in ("authorized_lookup", "sibling_job_output"):
            synced_fallback.append(_lookup_edge_record(role))
        else:
            rec = {"role": role, "ref": str(actual_bindings[role]), "seq": exp_idx, "origin": origin}
            if origin == "explicit" and exp_idx in old_ports:
                rec["output"] = old_ports[exp_idx]
                remapped.append({"index": i, "output": old_ports[exp_idx]})
            synced_fallback.append(rec)
            if origin == "explicit":
                exp_idx += 1
    if new_inputs != old_inputs:
        spec["inputs"] = new_inputs
        spec["input_role_order"] = list(ordered)
        spec["input_edges"] = synced_fallback
        if "input_ports" in spec:
            spec["input_ports"] = remapped


def _ordered_roles(method, bound):
    """Fixed slots in contract order, followed by grouped/extra roles in exact call order (never alphabetical)."""
    declared = [role for role in manifest.ordered_input_roles(method) if role in bound]
    declared_set = set(declared)
    return [*declared, *(role for role in bound if role not in declared_set)]


def _explicit_bound_ports(method, actual_bindings, edge_origins):
    """Select explicitly caller-supplied AND sibling_job_output bound ports for full port-contract validation."""
    if not isinstance(actual_bindings, dict) or not actual_bindings:
        return [], []
    bound_roles: list[str] = []
    bound_refs: list[str] = []
    for role in _ordered_roles(method, actual_bindings):
        origin = (edge_origins or {}).get(role, "explicit")
        if origin not in ("explicit", "sibling_job_output"):
            continue
        bound_roles.append(role)
        bound_refs.append(actual_bindings[role])
    return bound_roles, bound_refs


def _forbid_derived_on_prediction_ports(conn, run_id, capability, method, roles, refs, producers):
    """Only real scientific model Job outputs may satisfy prediction-evidence ports."""
    from . import prerequisites, python_transform
    for idx, (role, ref) in enumerate(zip(roles, refs)):
        if ref in producers:
            continue
        profile = prerequisites._contract_profile(method, role)
        if not profile["is_prediction_port"]:
            continue
        if python_transform.is_derived_transform(conn, run_id, ref):
            raise ScopeDenied(
                f"{capability} port {profile['input_port']} requires a real scientific model Job output; "
                f"derived_transform artifact {ref} cannot satisfy a prediction-evidence port.",
                details={
                    "reason": "derived_transform_not_prediction",
                    "capability": capability,
                    "role": role,
                    "input_port": profile["input_port"],
                    "input_index": idx,
                    "artifact_ref": ref,
                },
            )


def _validate_input_object_types(conn, run_id, capability, method, roles, refs, producers):
    """Enforce three-state semantic object_type compatibility on fixed and grouped inputs."""
    slot_ots = capability_contract.manifest_input_object_types(method)
    grouped_ot = capability_contract.manifest_grouped_item_object_type(method)
    if not slot_ots and not grouped_ot:
        return
    from ..artifacts.service import object_types_for_refs
    fixed = set(manifest.ordered_input_roles(method)) if grouped_ot else set()
    ref_strs = [str(r) for r in refs]
    actuals = object_types_for_refs(conn, run_id, [r for r in ref_strs if r not in producers and r.startswith("gxa_")])
    for idx, (role, raw_ref, ref) in enumerate(zip(roles, refs, ref_strs)):
        if ref in producers or not ref.startswith("gxa_"):
            continue
        expected = slot_ots.get(role) or (grouped_ot if (grouped_ot and role not in fixed) else None)
        if not expected:
            continue
        actual = actuals.get(ref)
        if capability_contract.object_types_compatible(expected, actual) is False:
            raise SchemaInvalid(
                f"{capability} input role {role!r} expects object_type {expected!r}, got {actual!r}",
                details={"reason": "object_type_incompatible", "capability": capability, "role": role,
                         "input_index": getattr(raw_ref, "input_index", idx), "artifact_ref": ref,
                         "expected_object_type": expected, "actual_object_type": actual},
            )


def authorized_method(conn, run_id, spec, pending_bindings=None):
    """Resolve the exact active method under the Goal or a scoped binding."""
    capability = spec["capability"]
    local = module_methods.for_spec(conn, run_id, spec)
    if local is None and pending_bindings and capability in pending_bindings:
        local = pending_bindings[capability]
    execution.check_capability(conn, run_id, capability, module_binding=local)
    view = registry.candidate(conn, capability)
    goal = conn.execute("SELECT capabilities_json FROM v6_goals WHERE run_id=?", (run_id,)).fetchone()
    catalog = json.loads(goal[0]) if goal else {}
    expected = local["descriptor"]["portable_sha256"] if local else catalog.get(capability)
    if expected != shipped.portable_digest(view["bundle"]):
        raise SchemaInvalid("Capability differs from this Goal's granted content pin")
    registry.active_view(conn, view, run_id=run_id, module_binding=local)
    return view, local


def validate_node(conn, run_id, spec, *, node_ids=(), limits=None, pending_bindings=None, budget_ref=None,
                  visible_refs=(), material_dependencies=()):
    """Check the declared call before adoption. The decision owner checks reference visibility."""
    capability = spec["capability"]
    view, local = authorized_method(conn, run_id, spec, pending_bindings)
    method = view["manifest"]
    producers = dict(node_ids)
    ports = _ports(spec)
    for index, name in ports.items():
        producer = spec["inputs"][index]
        if producer not in spec["depends_on"] or producer not in producers:
            raise SchemaInvalid("A named output needs a declared upstream node dependency", details={
                "input_index": index, "upstream": producer, "requested_output": name,
                "expected_type": "upstream_node",
                "correction": "Use an upstream node with a depends_on edge, or omit input_ports for an artifact."})
        declaration = registry.candidate(conn, producers[producer])["manifest"]
        available = [out for out in declaration["outputs"] if not manifest.is_dir_output(out)]
        if not any(out["name"] == name for out in available):
            raise SchemaInvalid(f"{name!r} is not a declared file output of {producers[producer]}", details={
                "input_index": index, "upstream": producer, "requested_output": name,
                "expected_type": "named_file_output",
                "available_file_outputs": [{k: out[k] for k in ("name", "kind", "media_type") if k in out}
                                           for out in available],
                "correction": "Bind a declared file output by its exact name."})
        # Check selected named output's declared object_type against the consumer's input slot contract at plan time.
        consumer_role = None
        spec_edges = spec.get("input_edges")
        if isinstance(spec_edges, list) and index < len(spec_edges) and isinstance(spec_edges[index], dict):
            consumer_role = spec_edges[index].get("role")
        elif isinstance(spec.get("input_role_order"), list) and index < len(spec["input_role_order"]):
            consumer_role = spec["input_role_order"][index]
        else:
            try:
                pos_roles = _roles(method, len(spec["inputs"]), spec.get("input_role_order"))
                if index < len(pos_roles):
                    consumer_role = pos_roles[index]
            except Exception:
                consumer_role = None
        if isinstance(consumer_role, str):
            consumer_ot = capability_contract.manifest_input_object_types(method).get(consumer_role)
            if consumer_ot:
                producer_out_ots = capability_contract.manifest_output_object_types(declaration)
                producer_slot_ot = producer_out_ots.get(name)
                if producer_slot_ot is None and name.endswith(".json"):
                    producer_slot_ot = producer_out_ots.get(name[:-5])
                if (
                    producer_slot_ot is not None
                    and capability_contract.object_types_compatible(producer_slot_ot, consumer_ot) is False
                ):
                    raise SchemaInvalid(
                        f"Selected output {name!r} of {producers[producer]} "
                        f"(object_type={producer_slot_ot!r}) does not satisfy {capability} "
                        f"input role {consumer_role!r} (expects {consumer_ot!r})",
                        details={
                            "reason": "input_contract_mismatch",
                            "capability": capability,
                            "role": consumer_role,
                            "input_index": index,
                            "upstream": producer,
                            "requested_output": name,
                            "expected_object_type": consumer_ot,
                            "actual_object_type": producer_slot_ot,
                        },
                    )
    assets = storage.artifact_service(conn)
    member_hint = (spec.get("parameters") or {}).get("parent_member_id")
    for ref in spec["inputs"]:
        if ref in producers:
            continue
        meta = assets.describe(ref)
        if meta["run_id"] != run_id or not assets.verify(ref)["ok"]:
            raise SchemaInvalid("Input is not an intact artifact in this Run")
    parameters = manifest.effective_parameters(method, spec["parameters"])
    provider = goal_plugins.method(conn, run_id, capability, module_binding=local)
    portable_sha = shipped.portable_digest(view["bundle"]) if isinstance(view, dict) and view.get("bundle") else None
    mc = compiled_contract(
        conn, run_id, capability, method,
        portable_sha256=portable_sha, module_binding=local, provider=provider,
    )
    if not mc.fixed_slots and mc.grouped_inputs is None and spec["inputs"]:
        raise SchemaInvalid(
            f"{capability} takes no input artifacts; supply inputs=[]",
            details={
                "reason": "unexpected_inputs",
                "capability": capability,
                "declared_input_roles": [],
                "input_count": len(spec["inputs"]),
                "correction": "Set inputs=[] for this capability.",
            },
        )
    if capability_contract.manifest_parameter_specs(method) is not None:
        try:
            capability_contract.validate_declared_parameters(method, parameters)
        except SchemaInvalid as exc:
            exc.details.setdefault("capability", capability)
            v6_method_context.annotate_parameters(exc, method, parameters)
            raise
    if provider and provider.validate:
        ctx = v6_method_context.MethodContext(conn, run_id, spec["inputs"])
        try:
            v6_method_context.invoke(provider.validate, ctx, capability, spec["inputs"], parameters,
                                     producers=producers, _gx_stage="validate")
        except SchemaInvalid as exc:
            exc.details.setdefault("capability", capability)
            v6_method_context.annotate_parameters(exc, method, parameters)
            raise
    else:
        _validate_contract_inputs(mc, method, spec, has_custom_bind=bool(provider and provider.bind))
        names = manifest.parameter_names(method)
        try:
            if set(parameters) != set(names):
                raise SchemaInvalid(f"{capability} expects parameters {names}",
                                    details={"reason": "invalid_parameter"})
            for name, value in parameters.items():
                manifest.coerce_parameter(
                    name,
                    value,
                    whole_token="{param." + name + "}" in method["entry"]["argv_template"],
                    allow_negative_number=manifest.allows_negative_number(method, name),
                )
        except SchemaInvalid as exc:
            exc.details.update(validation_stage="manifest", capability=capability)
            v6_method_context.annotate_parameters(exc, method, parameters)
            raise
    # Preflight and formal binding share the exact actual consumed ports (argv_template order or provider.bind mapping).
    ordered_roles = manifest.ordered_input_roles(method)
    bound_roles: list[str] = []
    bound_refs: list[str] = []
    def material_scope():
        return _binding_materials(conn, run_id, spec["branch"], material_dependencies, visible_refs)

    deferred = False
    preflight_edges: dict[str, InputEdge] = {}
    if provider and provider.bind and not any(ref in producers for ref in spec["inputs"]):
        try:
            actual_bindings, _ = bind_inputs(
                conn, run_id, capability, view, spec["inputs"], parameters, writable=False, module_binding=local,
                visible_refs=material_scope, bound_edges=preflight_edges,
                input_role_order=spec.get("input_role_order"), input_edges=spec.get("input_edges"),
            )
            edge_origins = {r: (e.origin or "explicit") for r, e in preflight_edges.items()}
            _sync_authorized_lookup_spec(spec, method, actual_bindings, edge_origins, bound_edges=preflight_edges)
            bound_roles, bound_refs = _explicit_bound_ports(method, actual_bindings, edge_origins)
        except SchemaInvalid as error:
            # Only an omitted material with no current matches may still be
            # produced. Explicit wrong identities and ambiguous matches stand.
            if (not material_dependencies or len(spec["inputs"]) >= len(ordered_roles)
                    or error.details.get("options") != [] or error.details.get("field") not in ordered_roles):
                raise
            deferred = any(not conn.execute(
                "SELECT 1 FROM v6_nodes WHERE run_id=? AND node_id=? AND status IN ('SUCCEEDED','REUSED')",
                (run_id, dep)).fetchone() for dep in material_dependencies)
            if not deferred:
                raise
        except ScopeDenied as error:
            if error.details.get("reason") != "binding_needs_materialization":
                raise
    if not bound_roles and not (provider and provider.bind) and (
        len(ordered_roles) >= len(spec["inputs"]) or "{inputs.json}" in method["entry"]["argv_template"]
    ):
        spec_edges = spec.get("input_edges")
        if isinstance(spec_edges, list) and len(spec_edges) == len(spec["inputs"]):
            bound_roles = [e["role"] for e in spec_edges if (e.get("origin") or "explicit") == "explicit"]
            bound_refs = [spec["inputs"][i] for i, e in enumerate(spec_edges) if (e.get("origin") or "explicit") == "explicit"]
        else:
            bound_roles = list(_roles(method, len(spec["inputs"]), spec.get("input_role_order")))
            bound_refs = list(spec["inputs"])
        for role, ref in zip(bound_roles, bound_refs):
            if ref not in producers:
                _check_bound_edge(conn, run_id, capability, _bound_edge(capability, method, ref, {
                    "role": role, "source_artifact_ref": ref, "consumption_path": "direct_artifact_ref"}),
                    member_id=member_hint)
    if bound_roles:
        _forbid_derived_on_prediction_ports(conn, run_id, capability, method, bound_roles, bound_refs, producers)
        _validate_input_object_types(conn, run_id, capability, method, bound_roles, bound_refs, producers)
        from . import prerequisites
        prerequisites.validate_port_contracts(conn, run_id, capability, method, bound_roles, bound_refs, producers)
    domains = input_domain.declarations(method["method_card"].get("applicable_domain"), method.get("applicable_domain"))
    if domains:
        if not (provider and provider.bind):
            bindings = dict(zip(_roles(method, len(spec["inputs"]), spec.get("input_role_order")), spec["inputs"], strict=True))
            available = {role: ref for role, ref in bindings.items() if ref not in producers}
            input_domain.require(domains, available, input_domain.InputFacts(assets, run_id), resolved=len(available) == len(bindings))
        elif not deferred and not any(ref in producers for ref in spec["inputs"]) and not bound_roles:
            try:
                bind_inputs(conn, run_id, capability, view, spec["inputs"], parameters, writable=False,
                            module_binding=local, visible_refs=material_scope,
                            input_role_order=spec.get("input_role_order"), input_edges=spec.get("input_edges"))
            except ScopeDenied as error:
                if error.details.get("reason") != "binding_needs_materialization":
                    raise
    if limits is not None:
        required = JobService._budget_amounts(manifest.effective_resources(method, {}))
        from . import budget_pool, harness_policy
        if budget_ref is not None and budget_pool.enabled(conn, run_id):
            row = conn.execute("SELECT * FROM budgets WHERE budget_ref=?", (budget_ref,)).fetchone()
            if row is not None:
                shortfalls = budget_pool.check_child_or_root_room(
                    conn, budget_row=row, amounts=required, subject_kind="job"
                )
                hard_blocks = [
                    s for s in shortfalls
                    if s.get("prohibited") or s.get("hard_cap") or s.get("limit") is None
                ]
                if hard_blocks:
                    budget_pool.raise_shortfalls(
                        conn, budget_ref=budget_ref, shortfalls=hard_blocks,
                        subject=["graph_node", spec["node"]],
                    )
        short = {key: value for key, value in required.items() if value > limits.get(key, 0)}
        # A matched completed or incoming result costs this branch no new Job. The ready-time
        # execution fingerprint and actual ledger decide whether it can take that path.
        has_other_producer = any(
            name != spec["node"] and cap == capability for name, cap in producers.items()
        )
        if short and not has_other_producer and not harness_policy.active(conn, run_id):
            raise BudgetExceeded(
                "Branch ceiling cannot fund the proposed capability's minimum Job reservation",
                details={
                    "capability": capability,
                    "branch": spec["branch"],
                    "required": required,
                    "branch_limits": limits,
                    "shortfall_lines": sorted(short),
                },
            )
        return required


def _node(conn, run_id, node_id):
    return conn.execute(
        "SELECT n.*, b.status AS branch_status, b.spec_json AS branch_spec, "
        "g.status AS goal_status FROM v6_nodes n JOIN v6_branches b ON b.branch_id=n.branch_id "
        "JOIN v6_goals g ON g.run_id=n.run_id WHERE n.run_id=? AND n.node_id=?",
        (run_id, node_id),
    ).fetchone()


def _live(node, expected):
    if (
        not node
        or node["status"] != expected
        or node["branch_status"] != "OPEN"
        or node["goal_status"] != "OPEN"
    ):
        raise SchemaInvalid("Graph delegation is no longer active", details={"reason": "superseded_attempt"})


def _runtime_identity(runtime):
    # A device availability observation is made after the execution plan is sealed.
    gpu = runtime.get("gpu")
    return {**runtime, "gpu": gpu["requested"] if gpu else None}


def _worker_slice_sha256(subscription):
    return subscription.get("worker_slice_sha256", subscription.get("slice_sha256"))


def confirmed_result_identity(conn, node_id, proof, *, verify_inputs=False):
    """Bind a published (or reused) result to its frozen inputs, environment and original Job."""
    attempt = conn.execute(
        "SELECT n.run_id,n.status,n.job_id,n.exec_key,a.exec_key AS attempt_key,a.identity_json,a.reused_from "
        "FROM v6_nodes n JOIN v6_job_attempts a USING(node_id) WHERE n.node_id=?", (node_id,)
    ).fetchone()
    admission, completion = proof["admission"], proof["completion"]
    owner = admission["owner"]
    if (not attempt or attempt["status"] not in {"SUCCEEDED", "REUSED"}
            or attempt["job_id"] != proof["job_id"] or attempt["run_id"] != admission["run_id"]
            or not completion or completion["status"] != "SUCCEEDED"
            or owner.get("kind") != "graph_node"
            or owner.get("node_id") != (attempt["reused_from"] or node_id)):
        raise SchemaInvalid("The successful Job is not bound to this graph result")
    identity = json.loads(attempt["identity_json"])
    method = admission["capability"]
    condition_slice = admission.get("research_condition_slice", {})
    roles = [[entry["role"], entry["sha256"]] for entry in admission["inputs"]]
    environment = _runtime_identity(admission["runtime"])
    if (ids.sha256_of_obj(identity) != attempt["attempt_key"] or attempt["attempt_key"] != attempt["exec_key"]
            or attempt["exec_key"] != owner.get("exec_key")
            or identity["capability"] != f"{method['id']}@{method['version']}"
            or ("science_contract" in identity and identity["science_contract"] != admission.get("science_contract"))
            or (identity["version"] == 1 and identity.get("module_provider")
                != admission.get("module_capability", {}).get("plugin"))
            or (identity["version"] == 2 and (identity["provider"] != admission.get("execution_provider")
                                               or identity["program_sha256"] != admission.get("program_sha256")))
            or ("external_data_sha256" in admission and identity.get("required_data_sha256") is not None
                and identity["required_data_sha256"] != admission["external_data_sha256"])
            or identity["manifest_sha256"] != method["sha256"] or identity["roles"] != roles
            or (identity.get("condition_slice_sha256") is not None
                and identity["condition_slice_sha256"] != _worker_slice_sha256(condition_slice))
            or identity["parameters"] != admission["parameters"]
            or _runtime_identity(identity["runtime"]) != environment):
        raise SchemaInvalid("Graph execution identity differs from the Job's admitted inputs or runtime")
    if attempt["reused_from"] and execution.runtime_dependency_conflict(admission, completion):
        raise SchemaInvalid("Reused Job observed conflicting runtime dependencies")
    if verify_inputs:
        if conn.in_transaction:
            raise RuntimeError("Verify original input files outside the graph writer")
        artifacts = storage.artifact_service(conn)
        for entry in (admission["input_manifest"], *admission["inputs"]):
            verified = artifacts.verify(entry["artifact_ref"])
            if not verified["ok"] or verified["observed_sha256"] != entry["sha256"]:
                raise SchemaInvalid("Original Job input differs from its admission receipt")
    return {"exec_key": attempt["exec_key"], "input_sha256": admission["input_manifest"]["sha256"],
            "environment_sha256": ids.sha256_of_obj(environment)}


def _ports(spec):
    ports = {}
    inputs = spec["inputs"]
    for entry in spec.get("input_ports", ()):
        index = entry["index"]
        if type(index) is not int or not 0 <= index < len(inputs) or index in ports:
            raise SchemaInvalid("Each input port needs one distinct in-range input index", details={
                "input_index": index, "input_count": len(inputs),
                "correction": "Number inputs from zero and bind at most one named output per position."})
        ports[index] = entry["output"]
    roles = spec.get("input_role_order")
    if isinstance(roles, list) and len(roles) == len(inputs) and len(set(roles)) == len(roles):
        return ports
    if len({(ref, ports.get(i)) for i, ref in enumerate(inputs)}) != len(inputs):
        raise SchemaInvalid("Repeated graph input: select different outputs or supply distinct inputs")
    return ports


def _dependencies(conn, node, spec, *, check_all=False, graph_inputs=None):
    resolved = {}
    waiting = False
    for ref in dict.fromkeys([*spec["depends_on"], *spec["inputs"]]):
        dep = conn.execute(
            "SELECT status,result_ref,job_id FROM v6_nodes WHERE run_id=? AND node_id=?", (node["run_id"], ref)
        ).fetchone()
        if dep:
            if dep["status"] == "SKIPPED_UPSTREAM_EMPTY":
                from . import consumption_gate
                raise consumption_gate.UpstreamEmptySkip(
                    f"Upstream dependency {ref} settled as SKIPPED_UPSTREAM_EMPTY (0 eligible passing candidates)",
                    details={"reason": "upstream_zero_eligible", "node": ref, "upstream_status": "SKIPPED_UPSTREAM_EMPTY"},
                )
            if dep["status"] in {"FAILED", "CANCELLED", "BLOCKED"}:
                details = {"node": ref}
                if check_all and dep["status"] == "BLOCKED":
                    excluded = conn.execute("""SELECT event_id FROM events WHERE run_id=? AND kind='v6.node.settled'
                        AND subject_id=? AND (json_extract(payload_json,'$.condition.reason')='evidence_condition_false'
                        OR json_extract(payload_json,'$.dependency.reason')='evidence_route_blocked') LIMIT 1""",
                        (node["run_id"], ref)).fetchone()
                    if excluded:
                        details.update(reason="evidence_route_blocked", settlement_event=excluded[0])
                raise DependencyUnmet("A declared dependency ended without a usable result", details=details)
            if dep["status"] not in {"REUSED", "SUCCEEDED"}:
                if not check_all:
                    return None
                waiting = True
                continue
            resolved[ref] = dep
    if waiting:
        return None
    ports = _ports(spec)
    outputs = {}
    refs = []
    for index, ref in enumerate(spec["inputs"]):
        dep = resolved.get(ref)
        if index not in ports:
            refs.append(dep["result_ref"] if dep else ref)
            continue
        if not dep or not dep["job_id"]:
            raise DependencyUnmet("Named input has no successful upstream Job", details={"node": ref})
        if ref not in outputs:
            from . import v62_outputs
            proof = execution.read_manifest(conn, dep["job_id"])
            confirmed_result_identity(conn, ref, proof)
            inventory, _ = v62_outputs.recorded_outputs(conn, node["run_id"], dep["job_id"],
                                                        record=proof, check_publications=True)
            outputs[ref] = inventory
        matching = [row for row in outputs[ref] if row["output_name"] == ports[index]]
        if len(matching) != 1 or matching[0].get("runner_sha256", matching[0]["sha256"]) != matching[0]["sha256"]:
            raise DependencyUnmet(f"Upstream Job has no unique verified output {ports[index]!r}",
                                  details={"node": ref, "consumer": node["node_id"], "input_index": index,
                                           "output": ports[index],
                                           "recorded_outputs": sorted(row["output_name"] for row in outputs[ref])})
        refs.append(matching[0]["artifact_ref"])
    if graph_inputs is not None:
        for i, (source, artifact) in enumerate(zip(spec["inputs"], refs)):
            edge = {"input_index": i, "source_artifact_ref": artifact, "consumption_path": "direct_artifact_ref"}
            if source in resolved:
                edge.update(upstream_node_id=source, consumption_path="default_result_ref")
                if i in ports:
                    edge.update(consumption_path="named_port", upstream_output_name=ports[i])
            graph_inputs.append(edge)
    return refs


def _site_declaration(path, mounts):
    root = manifest.harness_root() / "var/science-assets"
    if not path.is_relative_to(root):
        return None
    parts = path.relative_to(root).parts
    if len(parts) < 2:
        return None
    name, *member = parts
    if name not in mounts:
        index = root / (name + ".sha256.json")
        try:
            record = json.loads(index.read_bytes())
            if (not isinstance(record, dict) or type(record.get("read_only")) is not bool
                    or not isinstance(record.get("files"), dict)):
                raise ValueError("expected read_only and a mapping of files to SHA-256")
        except FileNotFoundError:
            record = {"read_only": False, "files": {}}
        except (OSError, ValueError) as exc:
            raise SchemaInvalid(f"Invalid site snapshot declaration {index}: {exc}") from exc
        mounts[name] = record
    record = mounts[name]
    relative = "/".join(member)
    if relative not in record["files"]:
        return None
    return record["read_only"], record["files"][relative]


def _file_revision(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@lru_cache(maxsize=128)
def _site_digest(path, revision):
    # Only a full byte verification may enter this process's warm cache.
    observed = ids.sha256_of_file(path)
    if _file_revision(path.stat()) != revision:
        raise SchemaInvalid(f"Site snapshot changed during verification: {path}")
    return observed


def required_data_pins(paths, *, site_snapshots):
    # Ordinary small asset hashing retains its cumulative bound. Site installations
    # may separately pin individual files from immutable, read-only collections.
    remaining = 1024 * 1024
    pins = {}
    mounts = {}
    complete = True
    for item in paths:
        try:
            path = manifest.resolve_path(item)
        except (GxError, OSError, KeyError):
            complete = False
            continue
        declaration = _site_declaration(path, mounts) if site_snapshots else None
        if declaration is not None:
            read_only, expected = declaration
            if not read_only:
                complete = False
                continue
            try:
                info = path.stat()
                if not stat.S_ISREG(info.st_mode) or not isinstance(expected, str) or not manifest.SHA256.fullmatch(expected):
                    raise SchemaInvalid(f"Expected a regular site snapshot and its SHA-256: {item}")
                observed = _site_digest(path, _file_revision(info))
            except OSError as exc:
                raise SchemaInvalid(f"Cannot verify site snapshot {item}: {exc}") from exc
            if observed != expected:
                raise SchemaInvalid(f"Site snapshot bytes differ from the installation pin: {item}",
                                    details={"expected_sha256": expected, "observed_sha256": observed})
            pins[item] = observed
            continue
        try:
            info = path.stat()
            if not complete or not stat.S_ISREG(info.st_mode) or info.st_size > remaining:
                complete = False
                continue
            remaining -= info.st_size
            pins[item] = ids.sha256_of_file(path)
        except OSError:
            complete = False
    return pins if complete else None


def program_pins(method, environment):
    """Only executables used by this method participate in its scientific identity."""
    view = manifest.EnvView(env_id=environment["env_id"], python=environment["python_executable"],
                            binaries=environment["binary_paths"], prefix=environment["prefix"])
    names = {name.removeprefix("env.bin.") for arg in method["entry"]["argv_template"]
             for name in manifest.placeholders(arg) if name.startswith("env.bin.")}
    pins = {}
    try:
        for name in sorted(names):
            pins[name] = ids.sha256_of_file(view.binaries[name])
        source = method["source"]
        if source.get("path") and source.get("sha256"):
            path = manifest.resolve_path(source["path"], env=view)
            if not path.is_file():
                return None
            pins["source_sha256"] = ids.sha256_of_file(path)
            if pins["source_sha256"] != source["sha256"]:
                return None
    except (GxError, OSError, KeyError):
        return None
    return pins


def execution_provider(conn, run_id, cap, module_binding):
    descriptor = module_binding["descriptor"] if module_binding else next(
        (d for d in goal_plugins.catalog(conn, run_id) if d["capability_version"] == cap), {})
    return goal_plugins.effective_provider(descriptor)


def method_identity(conn, run_id, cap, method, entries, params, *, science_contract=None, module_binding=None):
    runtime = environments.require_ready(conn, method["env_id"])
    resources = manifest.effective_resources(method["manifest"], {})
    env = execution._runtime(runtime, resources, {})
    current = harness_policy.current(conn, run_id)
    identity = {
        "version": 1,
        "capability": cap,
        "manifest_sha256": method["manifest_sha256"],
        "roles": [[entry["role"], entry["sha256"]] for entry in entries],
        "parameters": params,
        **({"module_provider": module_binding["descriptor"].get("plugin")} if module_binding else {}),
        "runtime": env,
        "method_dependencies": v6_method_context.dependencies(
            conn, run_id, cap, runtime["python_executable"],
            module_binding=module_binding, manifest=method["manifest"],
        ),
        **({"required_data_sha256": required_data_pins(method["manifest"]["required_data"], site_snapshots=current)}
           if method["manifest"].get("required_data") else {}),
    }
    # Earlier admissions lost explicit opt-outs. Isolate those jobs for both
    # graph reuse and recipe calibration, keeping all other keys stable.
    if science_contract == {}:
        identity["science_contract"] = {}
    if not current:
        return identity
    declared = method["manifest"]
    domain = input_domain.declarations(declared["method_card"].get("applicable_domain"),
                                       declared.get("applicable_domain"))
    randomness = []
    for rule in domain.values():
        if random := rule.get("randomness"):
            if random["mode"] == "deterministic":
                randomness.append({"mode": "deterministic"})
            else:
                seed = random.get("fixed_seed", params.get(random.get("seed_parameter")))
                randomness.append({"mode": "seeded" if type(seed) is int else "unknown", "seed": seed})
    if not randomness:
        card_ad = (declared.get("method_card") or {}).get("applicable_domain")
        if isinstance(card_ad, dict):
            raw_randoms = []
            if isinstance(card_ad.get("randomness"), dict):
                raw_randoms.append(card_ad["randomness"])
            for v in card_ad.values():
                if isinstance(v, dict) and isinstance(v.get("randomness"), dict):
                    raw_randoms.append(v["randomness"])
            for r in raw_randoms:
                mode = str(r.get("mode") or "").lower()
                if mode == "deterministic":
                    randomness.append({"mode": "deterministic"})
                elif mode in ("seeded", "stochastic"):
                    seed_key = r.get("seed_parameter") or ("seed" if "seed" in params else None)
                    seed = r.get("fixed_seed", params.get(seed_key) if seed_key else None)
                    randomness.append({"mode": "seeded" if type(seed) is int else "unknown", "seed": seed})
    portable = shipped.portable_digest(method["bundle"])
    if not randomness:
        pinned = cap in shipped.MANIFESTS and portable == shipped.pin(cap)
        randomness = [{"mode": "deterministic" if pinned else "unknown"}]
    identity.pop("module_provider", None)
    identity.update(version=2, provider=execution_provider(conn, run_id, cap, module_binding), executable=portable,
                    program_sha256=program_pins(declared, runtime),
                    weights=[{k: w[k] for k in ("sha256", "bytes", "load_mode")} for w in declared["weights"]],
                    licence=declared.get("licence"), randomness=randomness)
    return identity


def _completed_job_reusable(conn, job_id, *, record=None) -> bool:
    """Single shared completed-job eligibility gate for reuse adoption and exec_key occupancy.

    A completed physical Job may be adopted as REUSED (or hold exec_key occupancy) ONLY when it
    has NO runtime dependency conflict, satisfies the strict comparable-observation gate for every
    runtime dependency declared at admission, AND does not reference any retracted primary source.
    Unverified or retracted-source completed jobs neither get adopted nor block a fresh execution.
    """
    if not job_id:
        return False
    if execution.has_runtime_dependency_conflict(conn, job_id):
        return False
    if not execution.runtime_dependencies_verified_for_reuse(conn, job_id, record=record):
        return False
    try:
        proof = record if record is not None else execution.read_manifest(conn, job_id)
    except Exception:
        return False
    if isinstance(proof, dict) and isinstance(proof.get("admission"), dict):
        adm = proof["admission"]
        rid = adm.get("run_id")
        if rid:
            from . import v62_sources
            pinned_refs = {
                e.get("artifact_ref")
                for e in (*(adm.get("inputs") or ()), *((proof.get("completion") or {}).get("outputs") or ()))
                if isinstance(e, dict) and isinstance(e.get("artifact_ref"), str)
            }
            if pinned_refs:
                mcache: dict = {}
                lcache: dict = {}
                for pref in pinned_refs:
                    if v62_sources.instance_retracted(
                        conn, rid, pref, scope="run", _manifest_cache=mcache, _local_retracted_cache=lcache,
                    ):
                        return False
    return True


def _job_occupies_exec_key(conn, node_row) -> bool:
    """Unified physical-status occupancy & reuse eligibility check across fence_admission, _run_node, and _subscribe."""
    job_id = node_row["job_id"]
    if not job_id:
        return False
    if node_row["status"] in ("SUCCEEDED", "REUSED"):
        return _completed_job_reusable(conn, job_id)
    phys = conn.execute("SELECT status FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    if phys is not None and phys["status"] == "SUCCEEDED":
        # Physical job already finished SUCCEEDED while logical node is still settling:
        # enforce the EXACT same comparable-observation & retraction gate!
        return _completed_job_reusable(conn, job_id)
    return not execution.has_runtime_dependency_conflict(conn, job_id)


def reusable_public_job_outputs(
    conn,
    run_id,
    *,
    scope,
    authorized_refs,
    through_cursor=None,
    limit: int = 12,
):
    """Read-only single-predicate helper returning cross-seat reusable completed public job outputs.

    Enforces the EXACT reuse eligibility contract:
    1. Only settled `SUCCEEDED` or `REUSED` nodes (NEVER `RUNNING` / `PENDING` / `FAILED`).
    2. Caller scope is not an `isolated` module.
    3. Exact same `_reuse_scope(conn, node, input_refs, identity, method_manifest=...) == {"public_inputs": ...}`
       predicate (same-Run public originals, deterministic/seeded, pinned program/required_data,
       non-isolated producer, not `independent_repeat`, not `disable_cross_node_reuse`, excludes
       Lead-derived transforms even when explicitly granted to a module!).
    4. `_completed_job_reusable(conn, job_id)` is True (strict comparable-observation dep check).
    5. All inputs in `authorized_refs`, no retracted transforms, and verified artifact bytes.
    6. Excludes any job whose inputs or outputs overlap an active recipe evaluation holdout.
    7. Read-only advisory projection: NEVER mutates `v62_modules.verified_jobs` or `visible_refs`.
       Output `result_ref` is included ONLY when already present in `authorized_refs`.
    """
    from . import python_transform, recipe_holdout, v62_sources

    if isinstance(scope, str) and scope.startswith("module:"):
        mod = conn.execute(
            "SELECT grant_json FROM v62_modules WHERE run_id=? AND scope=?",
            (run_id, scope),
        ).fetchone()
        if mod and json.loads(mod["grant_json"]).get("communication") == "isolated":
            return []

    auth_set = {r for r in (authorized_refs or ()) if isinstance(r, str) and r}
    if not auth_set:
        return []

    assets = storage.artifact_service(conn)
    rows = conn.execute(
        "SELECT n.*, a.identity_json, a.request_json, a.reused_from "
        "FROM v6_nodes n JOIN v6_job_attempts a USING(node_id) "
        "WHERE n.run_id=? AND n.status IN ('SUCCEEDED','REUSED') "
        "AND n.job_id IS NOT NULL AND n.result_ref IS NOT NULL "
        "ORDER BY n.rowid ASC",
        (run_id,),
    ).fetchall()

    retracted = set(v62_sources.retracted_source_refs(conn, run_id))

    seen_exec_keys: set[str] = set()
    out: list[dict] = []
    for row in rows:
        ek = row["exec_key"]
        if not ek or ek in seen_exec_keys:
            continue
        if through_cursor is not None:
            settled_ev = conn.execute(
                "SELECT MIN(event_id) FROM events WHERE run_id=? AND kind='v6.node.settled' AND subject_id=?",
                (run_id, row["node_id"]),
            ).fetchone()
            if settled_ev and settled_ev[0] is not None and int(settled_ev[0]) > int(through_cursor):
                continue
        if not _completed_job_reusable(conn, row["job_id"]):
            continue
        try:
            identity = json.loads(row["identity_json"])
            spec = json.loads(row["spec_json"])
            request = json.loads(row["request_json"])
        except Exception:
            continue
        if identity.get("version") != 2 or "public_inputs" not in identity:
            continue
        cap = spec.get("capability")
        if not cap:
            continue
        try:
            method_manifest = registry.candidate(conn, cap)["manifest"]
        except Exception:
            continue
        # Extract true input artifact refs from the frozen input manifest (fall back to public_inputs)
        input_refs: list[str] = []
        im_ref = request.get("input_manifest_ref")
        if isinstance(im_ref, str) and im_ref:
            try:
                im_doc = assets.read_input_manifest(im_ref)
                input_refs = [e["artifact_ref"] for e in im_doc.get("entries", ()) if isinstance(e.get("artifact_ref"), str)]
            except Exception:
                continue
        if not input_refs:
            input_refs = [r for r in identity.get("public_inputs") or () if isinstance(r, str)]
        if not input_refs:
            continue
        # Single authoritative reuse predicate: MUST resolve to exact single-key {"public_inputs": ...}
        rscope = _reuse_scope(conn, row, input_refs, identity, method_manifest=method_manifest)
        if not isinstance(rscope, dict) or set(rscope.keys()) != {"public_inputs"}:
            continue
        if not set(input_refs).issubset(auth_set):
            continue
        res_ref = row["result_ref"]
        if (set(input_refs) | {res_ref}) & retracted:
            continue
        try:
            python_transform.require_no_retracted_transforms(conn, run_id, [*input_refs, res_ref], recipient="LEAD")
        except Exception:
            continue
        # Active recipe holdout fence: never surface holdout-overlapping jobs as reusable hints
        if recipe_holdout.overlaps_active_holdout(conn, run_id, [*input_refs, res_ref], through_cursor=through_cursor):
            continue
        verified = assets.verify(res_ref)
        if not verified.get("ok"):
            continue
        seen_exec_keys.add(ek)
        item = {
            "node_id": row["node_id"],
            "job_id": row["job_id"],
            "status": row["status"],
            "capability": cap,
            "input_refs": list(input_refs),
            "exec_key": ek,
            "reusable_across_seats": True,
        }
        if res_ref in auth_set:
            item["result_ref"] = res_ref
        out.append(item)
        if len(out) >= limit:
            break
    return out


def _reuse_scope(conn, node, refs, identity, *, method_manifest=None):
    """Public Run originals can move between seats. A derived or private input stays within its branch.

    Contract: always returns a single-key dict (`{"independent_node": ...}`, `{"private_branch": ...}`,
    or `{"public_inputs": ...}`) so exact single-key checks remain unambiguous.
    """
    spec = json.loads(node["spec_json"])
    disable_reuse = capability_contract.manifest_disable_cross_node_reuse(method_manifest)
    if (spec.get("independent_repeat") or disable_reuse or any(rule["mode"] == "unknown" for rule in identity["randomness"])
            or identity.get("required_data_sha256", {}) is None or identity["program_sha256"] is None):
        return {"independent_node": node["node_id"]}
    module = conn.execute("SELECT grant_json FROM v62_modules WHERE run_id=? AND branch_id=?",
                          (node["run_id"], node["branch_id"])).fetchone()
    if module and json.loads(module[0]).get("communication") == "isolated":
        return {"private_branch": node["branch_id"]}
    public = {r[0] for r in conn.execute("""SELECT json_extract(f.value,'$.artifact_ref') FROM runs r,
            json_each(r.inputs_json,'$.files') f WHERE r.run_id=?""", (node["run_id"],))}
    if set(refs) - public:
        return {"private_branch": node["branch_id"]}
    return {"public_inputs": list(refs)}


@dataclass(frozen=True)
class InputEdge:
    """One input of a job: the port it is bound to, where its artifact came from, and the use the port makes of it.

    The use is what consumption_gate.resolve_port_purpose answered when the input was bound. It is recorded with
    the edge, and every later check of the edge reads it from there.
    """
    role: str
    artifact_ref: str
    source_artifact_ref: str
    consumption_path: str
    port_purpose: str
    governed_port: bool
    manifest_entry_index: int | None = None
    input_index: int | None = None
    upstream_node_id: str | None = None
    upstream_output_name: str | None = None
    candidate_input_indices: list | None = None
    candidate_input_edges: list | None = None
    projections: list | None = None
    origin: str | None = None
    sibling_anchor_ref: str | None = None
    sibling_job_id: str | None = None

    def record(self):
        """The edge as a request records it: the fields it states."""
        return {field: value for field, value in vars(self).items() if value is not None}


def _selection_edges(
    bound,
    occurrences,
    projections,
    selected,
    sibling_lookups=None,
    *,
    sibling_lookups_by_role=None,
    edge_origins=None,
    explicit_index_by_role=None,
):
    """Where each bound input came from among the inputs of its node.

    Explicit inputs always retain their caller occurrence (`input_index`, `upstream_node_id`,
    `upstream_output_name`). Only roles whose bound origin is `sibling_job_output` attach
    sibling lookup provenance (`sibling_anchor_ref`, `sibling_job_id`, `upstream_output_name`),
    so supplying the same artifact both explicitly and via sibling lookup never clobbers the
    explicit role or confuses two distinct anchors resolving the same artifact.
    """
    by_index = {edge["input_index"]: edge for edge in occurrences or ()}
    sib_by_role = sibling_lookups_by_role if isinstance(sibling_lookups_by_role, dict) else {}
    sib_by_ref = sibling_lookups if isinstance(sibling_lookups, dict) else {}
    origins_map = edge_origins if isinstance(edge_origins, dict) else {}
    exp_idx_map = explicit_index_by_role if isinstance(explicit_index_by_role, dict) else {}
    explicit_occ = (
        [by_index[i] for i in exp_idx_map.values() if i in by_index]
        if exp_idx_map else list(by_index.values())
    )
    edges = {}
    for role, artifact in bound.items():
        source = projections.get(role, {}).get("source_ref", artifact)
        if origins_map.get(role) == "sibling_job_output":
            sib = sib_by_role.get(role)
            if not (isinstance(sib, dict) and sib.get("target_ref") == str(source)):
                sib = sib_by_ref.get(str(source)) if not sib_by_role else None
            if isinstance(sib, dict):
                anchor_edge = upcasters.edge_by_value(sib["anchor_ref"], explicit_occ or by_index.values())
                edge = {
                    "source_artifact_ref": str(source),
                    "consumption_path": "sibling_job_output",
                    "upstream_output_name": sib.get("output_name"),
                    "sibling_anchor_ref": sib.get("anchor_ref"),
                    "sibling_job_id": sib.get("job_id"),
                }
                if anchor_edge.get("upstream_node_id"):
                    edge["upstream_node_id"] = anchor_edge["upstream_node_id"]
                edges[role] = dict(edge, role=role)
                continue
        selection = selected.get(role, source)
        index = getattr(selection, "input_index", None)
        if index is None:
            cand_idx = exp_idx_map.get(role)
            if cand_idx is None:
                cur_role, seen_roles = role, {role}
                while cand_idx is None:
                    role_origin = origins_map.get(cur_role) or ""
                    if not role_origin.startswith("default_from:"):
                        break
                    cur_role = role_origin.split(":", 1)[1]
                    if cur_role in seen_roles:
                        break
                    seen_roles.add(cur_role)
                    cand_idx = exp_idx_map.get(cur_role)
            if cand_idx in by_index and by_index[cand_idx]["source_artifact_ref"] == str(source):
                index = cand_idx
        if index in by_index and by_index[index]["source_artifact_ref"] == source and selection == source:
            edge = by_index[index]
        else:
            edge = upcasters.edge_by_value(source, by_index.values())
        edges[role] = dict(edge, role=role)
    return edges


def _bound_edge(cap, declared, ref, origin):
    """The edge of one input as it is bound. The use its port makes of it is resolved here, once."""
    from . import consumption_gate
    purpose, governed = consumption_gate.resolve_port_purpose(cap, port_role=origin["role"], manifest_doc=declared)
    return InputEdge(artifact_ref=ref, port_purpose=purpose, governed_port=governed, **origin)


def _requested_edges(conn, request, graph_inputs):
    """The input edges of a compiled request, as requests record them today.

    What an older request did not record is read here and nowhere else (upcasters): its edges from its input
    manifest, and the use of each port from the declaration its method is registered with.
    """
    from . import consumption_gate
    binding, cap = request["binding"], request["capability_version"]
    if "input_edges" in binding:
        edges = upcasters.recorded_input_edges(binding)
    else:
        entries = storage.artifact_service(conn).read_input_manifest(request["input_manifest_ref"])["entries"]
        edges = upcasters.unrecorded_input_edges(entries, graph_inputs or ())

    @cache
    def declared():
        return consumption_gate.registered_manifest(conn, cap)

    return upcasters.unrecorded_port_uses(
        edges, lambda role: consumption_gate.resolve_port_purpose(cap, port_role=role, manifest_doc=declared()))


def _check_bound_edge(conn, run_id, cap, edge, *, member_id):
    """The consumption check of one bound input, under the use its port had when the input was bound."""
    from . import consumption_gate
    return consumption_gate.check_artifact_consumable(
        conn, run_id, edge.artifact_ref, consumer_capability=cap, consumption_path=edge.consumption_path,
        upstream_node_id=edge.upstream_node_id, member_id=member_id, output_name=edge.role,
        resolved_use=(edge.port_purpose, edge.governed_port))


def bind_inputs(conn, run_id, cap, method, refs, parameters, *, writable, module_binding=None, visible_refs=(),
                condition_inputs=None, science_contract=None, graph_inputs=None, bound_edges=None, input_role_order=None,
                input_edges=None, admission_binding=None):
    from types import SimpleNamespace
    from ..capabilities import contract as capability_contract

    declared = method["manifest"]
    params = manifest.effective_parameters(declared, parameters)
    provider = goal_plugins.method(conn, run_id, cap, module_binding=module_binding)
    portable_sha = shipped.portable_digest(method["bundle"]) if isinstance(method, dict) and method.get("bundle") else None
    mc = compiled_contract(
        conn,
        run_id,
        cap,
        declared,
        portable_sha256=portable_sha,
        module_binding=module_binding,
        provider=provider,
    )
    selected = {}
    edge_origins: dict[str, str] = {}
    caller_edges: tuple[capability_contract.NamedInputEdge, ...] | None = None
    frozen_sibling_by_role: dict[str, dict[str, str | None]] = {}
    explicit_index_by_role: dict[str, int] = {}
    if isinstance(input_edges, list) and len(input_edges) == len(refs):
        caller_edges = tuple(
            capability_contract.NamedInputEdge(
                role=str(e["role"]),
                ref=str(refs[idx]),
                output=e.get("output") if isinstance(e.get("output"), str) else None,
                seq=int(e.get("seq", idx)),
                origin=str(e.get("origin") or "explicit"),
                source_ref=e.get("source_ref") if isinstance(e.get("source_ref"), str) else None,
            )
            for idx, e in enumerate(input_edges)
            if isinstance(e, dict) and isinstance(e.get("role"), str)
        )
        if len(caller_edges) != len(refs):
            caller_edges = None
        else:
            for idx, e in enumerate(input_edges):
                r_name = str(e["role"])
                orig = str(e.get("origin") or "explicit")
                if orig == "sibling_job_output":
                    anchor_ref = e.get("sibling_anchor_ref") or e.get("source_ref")
                    job_id = e.get("sibling_job_id")
                    out_name = e.get("sibling_output_name") or e.get("upstream_output_name") or e.get("output")
                    if isinstance(anchor_ref, str) and isinstance(job_id, str):
                        frozen_sibling_by_role[r_name] = {
                            "anchor_ref": anchor_ref,
                            "job_id": job_id,
                            "output_name": out_name if isinstance(out_name, str) else None,
                            "target_ref": str(refs[idx]),
                        }
                elif orig == "explicit":
                    explicit_index_by_role[r_name] = idx
    elif input_role_order is not None and len(input_role_order) == len(refs):
        caller_edges = tuple(
            capability_contract.NamedInputEdge(role=str(role), ref=str(refs[idx]), seq=idx, origin="explicit")
            for idx, role in enumerate(input_role_order)
        )
        explicit_index_by_role = {str(role): idx for idx, role in enumerate(input_role_order)}

    if provider and provider.bind:
        ctx = v6_method_context.MethodContext(conn, run_id, refs, writable=writable, visible_refs=visible_refs,
                                              method_reference=cap)
        if caller_edges is not None:
            raw_bound = {}

            def _traced_bind(c, capability, r, p):
                nonlocal raw_bound
                b_map, b_params = v6_method_context.invoke(provider.bind, c, capability, r, p, _gx_stage="bind")
                raw_bound = dict(b_map) if isinstance(b_map, dict) else {}
                return b_map, b_params

            wrapped = capability_contract.wrap_legacy_hooks(mc, SimpleNamespace(validate=None, bind=_traced_bind))
            bound_named, params = wrapped(ctx, caller_edges, params, run_validate=False)
            bound = {role: raw_bound.get(role, bound_named[role].ref) for role in _ordered_roles(declared, bound_named)}
            edge_origins = {role: bound_named[role].origin for role in bound}
        else:
            bound, params = v6_method_context.invoke(provider.bind, ctx, cap, list(ctx.inputs), params, _gx_stage="bind")
            bound = {role: bound[role] for role in _ordered_roles(declared, bound)}
            orig_refs = {str(r) for r in refs}
            pos_role_list = (
                list(input_role_order)
                if isinstance(input_role_order, list) and len(input_role_order) == len(refs)
                else manifest.ordered_input_roles(declared)[:len(refs)]
            )
            pos_index_by_role = {r: idx for idx, r in enumerate(pos_role_list)}
            claimed_indices = {
                getattr(val, "input_index", None)
                for val in bound.values()
                if getattr(val, "input_index", None) is not None
            }
            for role, ref_val in bound.items():
                ref_str = str(ref_val)
                slot = mc.slot(role)
                actual_idx = getattr(ref_val, "input_index", None)
                has_real_index = (
                    actual_idx is not None
                    and 0 <= actual_idx < len(refs)
                    and str(refs[actual_idx]) == ref_str
                )
                is_inherited_default = False
                if (
                    len(bound) > len(refs)
                    and slot is not None
                    and slot.default_from
                    and slot.default_from in bound
                    and ref_str == str(bound[slot.default_from])
                ):
                    src_idx = getattr(bound[slot.default_from], "input_index", None)
                    if has_real_index and src_idx is not None:
                        is_inherited_default = actual_idx == src_idx
                    else:
                        is_inherited_default = slot.order >= len(refs)
                sib_rec = ctx.sibling_lookups_by_role.get(role)
                if is_inherited_default:
                    edge_origins[role] = f"default_from:{slot.default_from}"
                elif has_real_index:
                    edge_origins[role] = "explicit"
                elif isinstance(sib_rec, dict) and sib_rec.get("target_ref") == ref_str:
                    edge_origins[role] = "sibling_job_output"
                else:
                    pos_idx = pos_index_by_role.get(role)
                    is_positional_explicit = (
                        pos_idx is not None
                        and pos_idx not in claimed_indices
                        and pos_idx < len(refs)
                        and ref_str == str(refs[pos_idx])
                    )
                    if not is_positional_explicit and not ctx.sibling_lookups_by_role and ref_str in ctx.sibling_lookups and ref_str not in orig_refs:
                        edge_origins[role] = "sibling_job_output"
                    elif not is_positional_explicit and (ref_str in ctx.matched_refs or ref_str in ctx.published_refs) and ref_str not in orig_refs:
                        edge_origins[role] = "authorized_lookup"
                    else:
                        edge_origins[role] = "explicit"
        selected = ctx.selected_slots
        if condition_inputs is not None:
            condition_inputs.update({role: ctx.condition_inputs[ref] for role, ref in bound.items()
                                     if ref in ctx.condition_inputs})
        # Do NOT mutate caller's refs in place (which would desync input_role_order/input_edges).
        # validate_node atomically synchronizes (inputs, input_role_order, input_edges) via edge_origins.
    else:
        validate_fn = getattr(provider, "validate", None)
        if validate_fn is not None:
            ctx = v6_method_context.MethodContext(conn, run_id, refs, writable=writable, visible_refs=visible_refs,
                                                  method_reference=cap)
            v6_method_context.invoke(validate_fn, ctx, cap, list(ctx.inputs), params,
                                     producers={}, _gx_stage="validate")
        if caller_edges is not None:
            edge_roles = [edge.role for edge in caller_edges]
            if not mc.fixed_slots and mc.grouped_inputs is None:
                if edge_roles:
                    raise SchemaInvalid(
                        f"{cap} takes no input artifacts; supply inputs=[]",
                        details={
                            "reason": "unexpected_inputs",
                            "capability": cap,
                            "input_count": len(edge_roles),
                        },
                    )
            else:
                try:
                    _validate_contract_inputs(
                        mc, declared, {"inputs": list(refs), "input_role_order": edge_roles}, has_custom_bind=False,
                    )
                except SchemaInvalid as exc:
                    if (exc.details or {}).get("reason") == "unknown_input_role":
                        unknown = (exc.details or {}).get("unknown_roles") or [edge_roles[0]]
                        raise SchemaInvalid(
                            f"{cap} does not declare input role {unknown[0]!r}",
                            details={
                                "reason": "unauthorized_slot_binding",
                                "capability": cap,
                                "role": unknown[0],
                                "allowed_roles": sorted(s.role for s in mc.fixed_slots),
                            },
                        ) from exc
                    raise
            bound = {
                edge.role: v6_method_context.InputReference(refs[index], index)
                for index, edge in enumerate(caller_edges)
            }
            edge_origins = {edge.role: edge.origin for edge in caller_edges}
        else:
            bound = {role: v6_method_context.InputReference(refs[index], index)
                     for index, role in enumerate(_roles(declared, len(refs), input_role_order))}
            edge_origins = {role: "explicit" for role in bound}
    capability_contract.validate_declared_parameters(declared, manifest.effective_parameters(declared, params))
    eff_roles, eff_refs = _explicit_bound_ports(declared, bound, edge_origins)
    if eff_roles:
        _forbid_derived_on_prediction_ports(conn, run_id, cap, declared, eff_roles, eff_refs, {})
        _validate_input_object_types(conn, run_id, cap, declared, eff_roles, eff_refs, {})
        from . import prerequisites
        prerequisites.validate_port_contracts(conn, run_id, cap, declared, eff_roles, eff_refs, {})
    from . import consumption_gate
    sibling_lookups = ctx.sibling_lookups if (provider and provider.bind) else {}
    live_sibling_by_role = ctx.sibling_lookups_by_role if (provider and provider.bind) else {}
    sibling_lookups_by_role = {**frozen_sibling_by_role, **live_sibling_by_role}
    origins = _selection_edges(
        bound, graph_inputs, condition_inputs or {}, selected,
        sibling_lookups=sibling_lookups,
        sibling_lookups_by_role=sibling_lookups_by_role,
        edge_origins=edge_origins,
        explicit_index_by_role=explicit_index_by_role,
    )
    bound = {role: str(ref) for role, ref in bound.items()}
    _bound_gxa = list(dict.fromkeys(r for r in bound.values() if isinstance(r, str) and r.startswith("gxa_")))
    if (
        conn is not None
        and _bound_gxa
        and conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sources'").fetchone()
    ):
        from . import v62_sources
        _local_ret = set(v62_sources.retracted_source_refs(conn, run_id))
        _ret_mcache: dict = {}
        _ret_lcache: dict = {run_id: _local_ret}
        _ret_tcache: dict = {"sources": True}
        _derived_bound = set()
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='artifacts'").fetchone():
            _ret_tcache["artifacts"] = True
            _marks = ",".join("?" for _ in _bound_gxa)
            _derived_bound = {
                r[0]
                for r in conn.execute(
                    f"SELECT artifact_ref FROM artifacts WHERE run_id=? AND kind='derived_transform' AND artifact_ref IN ({_marks})",
                    (run_id, *_bound_gxa),
                ).fetchall()
            }
        for _bref in _bound_gxa:
            # Preserve canonical derived_origin_retracted (handled by require_no_retracted_transforms)
            # and same-run local primary withdrawal semantics (handled by claim_dependencies + reuse refusal),
            # while rejecting cross-Goal transferred / upstream-job-input retracted artifacts fail-closed.
            if _bref in _derived_bound or _bref in _local_ret:
                continue
            if v62_sources.instance_retracted(
                conn, run_id, _bref, scope="run",
                _manifest_cache=_ret_mcache, _local_retracted_cache=_ret_lcache, _table_cache=_ret_tcache,
            ):
                raise ScopeDenied(
                    f"Input artifact {_bref} is retracted or derived from a retracted source",
                    details={"reason": "source_retracted", "artifact_ref": _bref},
                )
    edges = {
        role: replace(
            _bound_edge(cap, declared, ref, origins[role]),
            origin=(edge_origins.get(role) if edge_origins.get(role) not in (None, "explicit") else None),
        )
        for role, ref in bound.items()
    }
    # condition_inputs carries subscription / execution identity and may be
    # overwritten by a later view. Preserve each actual transition separately.
    for role, pin in (condition_inputs or {}).items():
        if role in edges:
            edges[role] = replace(edges[role], projections=[dict(pin)])
    member_hint = params.get("parent_member_id") if isinstance(params, dict) else None
    for role, ref in list(bound.items()):
        if isinstance(ref, str) and ref.startswith("gxa_"):
            gate = _check_bound_edge(conn, run_id, cap, edges[role], member_id=member_hint)
            if gate.get("mixed_cohort_requires_slicing") and writable:
                purpose = gate["purpose"]
                delivered = consumption_gate.materialize_filtered_cohort_if_needed(
                    conn, run_id, ref, gate, purpose=purpose)
                # The approved view is resolved from the host decision, never
                # selected by walking backwards from the delivered artifact.
                approved = consumption_gate._published_slice(conn, run_id, ref, purpose, gate)
                if purpose != edges[role].port_purpose or not approved or delivered != approved:
                    raise SchemaInvalid("Filtered input differs from the authorized selection", details={
                        "reason": "platform_slot_binding_mismatch", "role": role, "capability": cap,
                        "input_index": edges[role].input_index, "source_ref": ref, "purpose": purpose,
                        "requested_artifact_ref": approved, "bound_artifact_ref": delivered})
                step = dict(source_ref=ref, artifact_ref=approved, purpose=purpose,
                            **consumption_gate.slice_identity(gate))
                edges[role] = replace(edges[role], projections=[*(edges[role].projections or ()), step])
                bound[role] = delivered
    domains = input_domain.declarations(declared["method_card"].get("applicable_domain"), declared.get("applicable_domain"))
    if domains:
        input_domain.require(domains, bound, input_domain.InputFacts(storage.artifact_service(conn), run_id), resolved=True)
    if writable:
        from .consensus_inputs import bind_cohorts, confirmed_view
        contribution = goal_plugins.declared_contract(provider, cap)
        has_hook = contribution is not None
        explicit_empty = has_hook and contribution == {}
        if has_hook:
            contract = contribution
        else:
            from adapters.scientific.method_contracts import bound_compatible_contract
            facts = None

            def read_input(role):
                nonlocal facts
                if facts is None:
                    facts = input_domain.InputFacts(storage.artifact_service(conn), run_id)
                return facts.fields(bound[role], facts.describe(bound[role]))

            contract = bound_compatible_contract(cap, declared, bound, read_input)
        view_pins = {}
        delivered = bind_cohorts(conn, run_id, cap, bound, projections=view_pins, contract=contract)
        for role in bound.keys() | delivered.keys() | view_pins.keys():
            source, target = bound.get(role), delivered.get(role)
            if (role in view_pins or source != target) and not confirmed_view(
                    conn, run_id, cap, source, target, view_pins.get(role)):
                raise SchemaInvalid("Consumer input view lacks a matching publication", details={
                    "reason": "platform_slot_binding_mismatch", "capability": cap, "role": role,
                    "stage": "consumer_view", "source_ref": source, "bound_artifact_ref": target})
        bound = delivered
        _validate_input_object_types(conn, run_id, cap, declared, list(bound.keys()), list(bound.values()), {})
        if condition_inputs is not None:
            condition_inputs.update(view_pins)
        for role, pin in view_pins.items():
            edges[role] = replace(edges[role], projections=[*(edges[role].projections or ()), dict(pin)])
        if admission_binding is not None and science_contract is None:
            science_contract = {}
        if science_contract is not None and not explicit_empty:
            science_contract.update(contract)
            criteria_ref = bound.get(contract.get("criteria_role", "evaluation_criteria"))
            target_ref = bound.get(contract.get("target_role"))
            chemistry = None
            criteria = {}
            if criteria_ref:
                assets = storage.artifact_service(conn)
                science_contract["criteria_sha256"] = assets.describe(criteria_ref)["sha256"]
                try:
                    document = assets.read_json(criteria_ref)
                    if isinstance(document, dict):
                        criteria = document
                except SchemaInvalid:
                    pass
            if criteria_ref and target_ref:
                science_contract["target_spec_sha256"] = assets.describe(target_ref)["sha256"]
                if science_contract.get("required_claims") or not has_hook:
                    from adapters.scientific.method_contracts import binding_context
                    try:
                        target = assets.read_json(target_ref)
                    except SchemaInvalid:
                        target = {}
                    chemistry, updates = binding_context(
                        criteria, target, legacy_contract=None if has_hook else contract)
                    science_contract.update(updates)
            from .v62_outputs import freeze_claim_bindings
            freeze_claim_bindings(conn, science_contract, bound, declared.get("outputs", ()), chemistry=chemistry, criteria=criteria)
        if admission_binding is not None and (explicit_empty or science_contract):
            admission_binding["science_contract"] = science_contract
    if bound_edges is not None:
        bound_edges.update(edges)
    return bound, params


def _paper_record(page, accession):
    """Match only a single open Europe PMC record, ignoring page order and search ranks."""
    if page.get("schema") != "gx.scholarly-candidates/1":
        return None
    hits = [row for row in page.get("candidates", ()) if accession in row.get("fetchable_pmcids", ())]
    if len(hits) != 1:
        return None
    records = [rec for rec in hits[0].get("records", ()) if rec.get("provider") == "europepmc"
               and rec.get("open_jats_candidate") is True and rec.get("identifiers", {}).get("pmcid") == accession]
    versions = {ids.canonical_json({k:v for k,v in rec.items() if k != "rank"}) for rec in records}
    return next(iter(versions)) if len(versions) == 1 else None


def _original_receipt(conn, node, page_ref, identity):
    """Select an already acquired, byte-pinned article within the commissioning seat's scope."""
    accession = identity["parameters"]["pmcid"].upper()
    assets = storage.artifact_service(conn)
    selected = _paper_record(assets.read_json(page_ref), accession)
    if selected is None:
        return None
    owner = conn.execute("""SELECT t.scope,t.visible_refs_json FROM v6_decisions d
        JOIN v6_decision_tasks t USING(task_id,run_id) WHERE d.run_id=? AND d.decision_ref=?""",
        (node["run_id"], node["decision_ref"])).fetchone()
    if not owner:
        return None
    visible = set(json.loads(owner["visible_refs_json"]))
    rows = conn.execute("""SELECT n.node_id,n.branch_id,n.job_id,n.result_ref,t.scope,a.request_json,
        a.identity_json,s.blob_sha256,s.version,s.provenance_json,s.status,s.retraction_status FROM v6_nodes n
        JOIN v6_job_attempts a USING(run_id,node_id) JOIN v6_decisions d USING(run_id,decision_ref)
        JOIN v6_decision_tasks t USING(run_id,task_id) JOIN sources s ON s.namespace=n.run_id
        AND s.blob_artifact_ref=n.result_ref AND json_extract(s.provenance_json,'$.job_id')=n.job_id
        WHERE n.run_id=? AND n.status='SUCCEEDED' AND a.reused_from IS NULL AND s.origin='JOB_OUTPUT'
        AND json_extract(n.spec_json,'$.capability')=?
        AND json_extract(s.provenance_json,'$.external_source.accession')=? ORDER BY n.rowid""",
        (node["run_id"], identity["capability"], accession))
    from .v62_sources import _parsed_source
    matches = {}
    for row in rows:
        if not _parsed_source(row):
            continue
        provenance = json.loads(row["provenance_json"])
        same_owner = (row["branch_id"], row["scope"]) == (node["branch_id"], owner["scope"])
        if not same_owner and not {row["result_ref"], provenance["descriptor_ref"]} <= visible:
            continue
        original = json.loads(row["identity_json"])
        original_params = original.get("parameters", {})
        if (set(original_params) != {"pmcid"} or set(identity["parameters"]) != {"pmcid"}
                or original_params["pmcid"].upper() != accession):
            continue
        scope_keys = {"roles", "parameters", "private_branch", "public_inputs", "independent_node"}
        if ({k:v for k,v in original.items() if k not in scope_keys}
                != {k:v for k,v in identity.items() if k not in scope_keys}):
            continue
        request = json.loads(row["request_json"])
        entries = assets.read_input_manifest(request["input_manifest_ref"])["entries"]
        if len(entries) != 1 or entries[0]["role"] != "candidates":
            continue
        prior_page = entries[0]["artifact_ref"]
        if not same_owner and prior_page not in visible:
            continue
        if _paper_record(assets.read_json(prior_page), accession) != selected:
            continue
        descriptor = assets.read_json(provenance["descriptor_ref"])
        external = provenance["external_source"]
        digest = row["blob_sha256"]
        url = f"https://www.ebi.ac.uk/europepmc/webservices/rest/{accession}/fullTextXML"
        if (provenance.get("source_identity_status") != "matched_accession"
                or external != descriptor.get("external_source")
                or (external.get("kind"), external.get("version"), external.get("url"))
                != ("article", "sha256:" + digest, url)
                or descriptor.get("source") != "EuropePMC:" + accession
                or descriptor.get("data") != url + "#sha256=" + digest
                or not (descriptor.get("sha256") == digest == row["version"])):
            continue
        verified = assets.verify(row["result_ref"])
        if not verified["ok"] or verified["observed_sha256"] != digest:
            continue
        matches.setdefault(digest, dict(node_id=row["node_id"], article_ref=row["result_ref"], sha256=digest,
                                        candidates_ref=prior_page, requested_candidates_ref=page_ref,
                                        requested_candidates_sha256=identity["roles"][0][1],
                                        input_manifest_ref=request["input_manifest_ref"], identity=original))
    if len(matches) > 1:
        raise SchemaInvalid("Multiple authorized versions of this publication exist; choose the exact article artifact",
                            details={"reason":"ambiguous_publication_version",
                                     "artifacts":[m["article_ref"] for m in matches.values()]})
    return next(iter(matches.values()), None)


def _binding_materials(conn, run_id, branch, dependencies, visible):
    """Only declared, authorized graph producers can supply later physical materials."""
    from . import v62_outputs
    materials = set(visible)
    for dep in dependencies:
        upstream = conn.execute("""SELECT n.job_id FROM v6_nodes n LEFT JOIN v62_modules m
            ON m.run_id=n.run_id AND m.branch_id=n.branch_id WHERE n.run_id=? AND n.node_id=?
            AND n.status IN ('SUCCEEDED','REUSED') AND (n.branch_id=? OR m.module_instance_id IS NULL)""",
            (run_id, dep, branch)).fetchone()
        if not upstream or not upstream["job_id"]:
            continue
        proof = execution.read_manifest(conn, upstream["job_id"])
        confirmed_result_identity(conn, dep, proof)
        outputs, _ = v62_outputs.recorded_outputs(conn, run_id, upstream["job_id"], record=proof,
                                                  check_publications=True)
        materials.update(o["artifact_ref"] for o in outputs if o.get("runner_sha256", o["sha256"]) == o["sha256"])
    return materials


def condition_parameters(conn, rid, branch, spec, local, params, entries, projections):
    """Preview and execution use the same unit conversions under frozen research versions."""
    from . import design_charter
    versions = spec.get("research_versions")
    units = {}
    if versions and "research_conditions" in versions:
        descriptors = [local["descriptor"]] if local else goal_plugins.catalog(conn, rid)
        units = next((d.get("parameter_units", {}) for d in descriptors
                      if d["capability_version"] == spec["capability"]), {})
    subscription = design_charter.condition_slice(conn, branch, versions, entries, params,
                                                   projections, parameter_units=units)
    subscribed = (subscription or {}).get("subscribed", {})
    params.update({k: v["bound_parameter"] for k, v in subscribed.items() if "bound_parameter" in v})
    return subscription


def _compile(conn, node, refs, *, graph_inputs=None):
    from . import consumption_gate, fault_triage

    spec = json.loads(node["spec_json"])
    cap = spec["capability"]
    method = registry.candidate(conn, cap)
    local = module_methods.for_spec(conn, node["run_id"], spec)
    def material_scope():
        owner = conn.execute("""SELECT t.visible_refs_json,json_extract(d.request_json,'$.binding_extra_refs') AS extra
            FROM v6_decisions d JOIN v6_decision_tasks t USING(run_id,task_id)
            WHERE d.run_id=? AND d.decision_ref=?""", (node["run_id"], node["decision_ref"])).fetchone()
        if owner:
            granted = set(json.loads(owner["visible_refs_json"])) | set(json.loads(owner["extra"] or "[]"))
            return _binding_materials(conn, node["run_id"], node["branch_id"], spec.get("depends_on", ()), granted)
        ws_art = conn.execute(
            "SELECT kind FROM artifacts WHERE run_id=? AND artifact_ref=?",
            (node["run_id"], node["decision_ref"]),
        ).fetchone()
        if ws_art and ws_art["kind"] == "workspace_step":
            try:
                step_doc = storage.artifact_service(conn).read_json(node["decision_ref"])
            except Exception:
                step_doc = {}
            granted = set(r for r in (step_doc.get("bound_refs") or ()) if isinstance(r, str))
            granted.update(r for r in refs if isinstance(r, str))
            return _binding_materials(conn, node["run_id"], node["branch_id"], spec.get("depends_on", ()), granted)
        return set()

    condition_inputs = {}
    binding = {}
    bound_edges = {}
    inputs, params = bind_inputs(conn, node["run_id"], cap, method, refs, spec["parameters"], writable=True,
                                 module_binding=local, visible_refs=material_scope, condition_inputs=condition_inputs,
                                 admission_binding=binding, graph_inputs=graph_inputs, bound_edges=bound_edges,
                                 input_role_order=spec.get("input_role_order"), input_edges=spec.get("input_edges"))

    raw_req = fault_triage.requested_slots_for_node(conn, node["node_id"])
    resolved_req, conflicts = fault_triage.requested_deliveries(
        spec, raw_req, refs, _ports(spec), graph_inputs, bound_edges) if raw_req else (None, [])
    ledger, mismatches = fault_triage.reconcile_and_record(
        conn,
        run_id=node["run_id"],
        node_id=node["node_id"],
        branch_id=node["branch_id"],
        capability=cap,
        bound_slots=inputs,
        resolved_requested=resolved_req,
        edge_conflicts=conflicts,
        edge_origins={r: e.origin for r, e in bound_edges.items()},
        persist=True,
    )
    if mismatches and any(m.get("kind") == "requested_role_slot_mismatch" for m in mismatches):
        first = next(m for m in mismatches if m.get("kind") == "requested_role_slot_mismatch")
        raise SchemaInvalid(
            f"Platform slot binding mismatch on {cap}: artifact {first['requested_artifact_ref']} "
            f"requested for role {first['role']!r} landed in {first['requested_landed_in_slots']} "
            f"(slot {first['role']!r} received {first['bound_artifact_ref']})",
            details={
                "reason": "platform_slot_binding_mismatch",
                "capability": cap,
                "node_id": node["node_id"],
                "slot_reconciliation": ledger,
                "mismatches": mismatches,
            },
        )

    artifacts = storage.artifact_service(conn)
    entries = [{"role": key, "artifact_ref": ref} for key, ref in inputs.items()]
    inputs_ref = artifacts.make_input_manifest(
        namespace=f"{node['run_id']}/v6/inputs", run_id=node["run_id"], entries=entries
    ).artifact_ref
    entries = artifacts.read_input_manifest(inputs_ref)["entries"]
    subscription = condition_parameters(conn, node["run_id"], node["branch_id"], spec, local, params, entries,
                                        condition_inputs)
    subscribed = (subscription or {}).get("subscribed", {})
    identity = method_identity(conn, node["run_id"], cap, method, entries, params, module_binding=local,
                               science_contract=binding.get("science_contract"))
    method_manifest = method["manifest"]
    goal_plugins.check_method_verifier_closure(
        conn, node["run_id"], cap, method_manifest, module_binding=local,
    )
    disable_reuse = capability_contract.manifest_disable_cross_node_reuse(method_manifest)
    if identity["version"] == 2:
        identity.update(_reuse_scope(conn, node, refs, identity, method_manifest=method_manifest))
        # A branch-local digest alone can alias two distinct observation objects.
        # Pin both previews and replacements, so the same publication still reuses.
        if "private_branch" in identity and (
                any("observable" in metric and "conditions" in metric
                    for out in method["manifest"]["outputs"] for metric in out.get("metric_specs", {}).values())
                or capability_contract.manifest_input_object_types(method_manifest)
                or capability_contract.manifest_output_object_types(method_manifest)
                or capability_contract.manifest_grouped_item_object_type(method_manifest)):
            identity["observation_inputs"] = inputs
    elif spec.get("independent_repeat") or disable_reuse:
        identity["independent_node"] = node["node_id"]
    if condition_inputs and "public_inputs" in identity:
        slices = {pin["source_ref"]: pin["slice_sha256"] for pin in condition_inputs.values()}
        identity["public_inputs"] = [slices.get(ref, ref) for ref in identity["public_inputs"]]
    if subscription and (subscription["subscribed"] or subscription["bound_ports"]):
        identity["condition_slice_sha256"] = _worker_slice_sha256(subscription)
        if any(item.get("unit_status", "RESOLVED") != "RESOLVED" for item in subscribed.values()):
            identity["independent_node"] = node["node_id"]
    requested_manifest_ref = inputs_ref
    original = None
    if (
        _is_publication_original(cap)
        and identity["version"] == 2
        and not spec.get("independent_repeat")
        and not disable_reuse
        and "candidates" in inputs
        and "pmcid" in identity.get("parameters", {})
    ):
        original = _original_receipt(conn, node, inputs["candidates"], identity)
        if original:
            # The physical execution used the prior search page. Preserve both selections
            # and keep its actual admission identity intact for downstream output verification.
            identity = original["identity"]
            params = identity["parameters"]
            inputs_ref = original["input_manifest_ref"]
    if "equivalent_to" in spec:
        from . import observation_equivalence
        observation_equivalence.check_dispatch(conn, node["run_id"], spec, method, inputs, params, local)
    exec_key = ids.sha256_of_obj(identity)
    plan_key = ids.sha256_of_obj(
        {"run": node["run_id"], "graph": node["version"], "node": node["node_id"], "spec": spec}
    )
    binding.update({
        "v6_node_id": node["node_id"],
        "node_id": node["node_id"],
        "decision_ref": node["decision_ref"],
        "branch_id": node["branch_id"],
        "plan_key": plan_key,
        "exec_key": exec_key,
    })
    input_edges = []
    for index, entry in enumerate(entries):
        role, ref = entry["role"], entry["artifact_ref"]
        edge = bound_edges.get(role) or _bound_edge(cap, consumption_gate.registered_manifest(conn, cap), ref, {
            "role": role, "source_artifact_ref": ref, "consumption_path": "direct_artifact_ref"})
        input_edges.append(replace(edge, manifest_entry_index=index, artifact_ref=ref).record())
    binding["input_edges"] = input_edges
    if subscription:
        binding["research_condition_slice"] = subscription
    if original:
        binding["requested_input_manifest_ref"] = requested_manifest_ref
        binding["publication_receipt"] = {k:v for k,v in original.items() if k not in ("identity","input_manifest_ref")}
    request = {
        "run_id": node["run_id"],
        "path_id": None,
        "task_id": None,
        "purpose": PURPOSE_WORKFLOW,
        "input_manifest_ref": inputs_ref,
        "binding": binding,
        "parameters": params,
        "tighten": {},
        "capability_version": cap,
    }
    with _tx(conn, node["run_id"], "prepare_node_job") as tx:
        _live(_node(tx, node["run_id"], node["node_id"]), "PENDING")
        tx.execute(
            "INSERT INTO v6_job_attempts(node_id,run_id,operation_key,plan_key,exec_key,identity_json,"
            "request_json,request_sha256) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(node_id) DO NOTHING",
            (
                node["node_id"],
                node["run_id"],
                node["operation_key"],
                plan_key,
                exec_key,
                ids.canonical_json(identity),
                ids.canonical_json(request),
                ids.sha256_of_obj(request),
            ),
        )
        tx.execute(
            "UPDATE v6_nodes SET exec_key=(SELECT exec_key FROM v6_job_attempts WHERE node_id=?) "
            "WHERE node_id=?",
            (node["node_id"], node["node_id"]),
        )


def _branch_usage(conn, branch_id):
    rows = conn.execute(
        "SELECT r.reservation_ref,r.subject_id,r.amounts_json,r.status,e.payload_json FROM v6_nodes n "
        "JOIN v6_job_attempts a ON a.node_id=n.node_id AND a.reused_from IS NULL "
        "JOIN jobs j ON j.job_id=n.job_id JOIN budget_reservations r ON r.reservation_ref=j.reservation_ref "
        "LEFT JOIN events e ON e.kind='budget.settled' AND e.subject_kind='budget' AND e.subject_id=r.budget_ref "
        "AND json_extract(e.payload_json,'$.reservation_ref')=r.reservation_ref "
        "WHERE n.branch_id=? ORDER BY r.reservation_ref", (branch_id,))
    spent, held, reservations = Counter(), Counter(), []
    for row in rows:
        if row["status"] == "HELD":
            amounts = json.loads(row["amounts_json"])
            held.update(amounts)
            reservations.append({"reservation_ref": row["reservation_ref"], "subject_kind": "job",
                                 "subject_id": row["subject_id"], "amounts": amounts})
        elif row["status"] == "SETTLED":
            spent.update(json.loads(row["payload_json"])["actual"] if row["payload_json"]
                         else json.loads(row["amounts_json"]))
    return spent, held, reservations


def branch_exposure(conn, branch_id):
    """Booked usage and held maximum from original JobService reservations in this branch."""
    spent, held, _ = _branch_usage(conn, branch_id)
    return spent + held


def branch_limits_auto_pooled(
    conn,
    run_id,
    branch_id,
    branch_spec,
    *,
    original_decision=None,
    aliases=None,
):
    """Single source of truth for whether a non-module branch's budget_limits were auto-filled by GX.

    Distinguishes user-declared explicit caps (including minimal explicit ``open_branch`` with
    only ``{op, branch, budget_limits}`` and explicit ``0``) from GX-synthesized implicit branches
    or ``open_branch`` ops where the caller omitted ``budget_limits``.
    """
    from . import budget_pool
    if not run_id or not budget_pool.enabled(conn, run_id):
        return False
    if not isinstance(branch_spec, dict) or "module_instance_id" in branch_spec:
        return False
    if branch_spec.get("op") not in (None, "open_branch"):
        return False
    orig = original_decision
    alias_map = aliases
    if orig is None:
        b_row = conn.execute(
            "SELECT decision_ref FROM v6_branches WHERE run_id=? AND branch_id=?",
            (run_id, branch_id),
        ).fetchone()
        if not b_row or not b_row["decision_ref"]:
            return False
        d_row = conn.execute(
            "SELECT request_json, receipt_json FROM v6_decisions WHERE decision_ref=?",
            (b_row["decision_ref"],),
        ).fetchone()
        if not d_row:
            ws_art = conn.execute(
                "SELECT kind FROM artifacts WHERE run_id=? AND artifact_ref=?",
                (run_id, b_row["decision_ref"]),
            ).fetchone()
            return bool(ws_art and ws_art["kind"] == "workspace_step")
        req = json.loads(d_row["request_json"] or "{}")
        orig = req.get("original_decision")
        receipt = json.loads(d_row["receipt_json"] or "{}")
        alias_map = receipt.get("aliases") or {}
    if not isinstance(orig, dict):
        return False
    from . import v624_operations
    try:
        orig = v624_operations.normalize_unambiguous_aliases(orig)
    except Exception:
        pass
    if not isinstance(orig.get("ops"), list):
        return False
    import re
    local_names = {local for local, target in (alias_map or {}).items() if target == branch_id}
    open_ops = [op for op in orig["ops"] if isinstance(op, dict) and op.get("op") == "open_branch"]
    if not open_ops:
        # Truly implicit GX-synthesized measurement branch (caller submitted no open_branch op).
        return True
    for op in open_ops:
        b_name = op.get("branch")
        resolved_name = (
            "local:" + re.sub(r"\s+", "_", b_name.strip())
            if isinstance(b_name, str) and b_name.strip() and not b_name.startswith("local:")
            else b_name
        )
        if resolved_name in local_names or b_name == branch_id:
            return "budget_limits" not in op
    unnamed = [op for op in open_ops if "branch" not in op]
    if len(unnamed) == 1:
        return "budget_limits" not in unnamed[0]
    return False


def _branch_omitted_explicit_limits(conn, node, branch_spec):
    return branch_limits_auto_pooled(conn, node["run_id"], node["branch_id"], branch_spec)


def _branch_room(conn, node, amounts):
    from . import budget_pool
    spent, held, reservations = _branch_usage(conn, node["branch_id"])
    branch_spec = json.loads(node["branch_spec"])
    limits = branch_spec["budget_limits"]
    pooled_run = budget_pool.enabled(conn, node["run_id"])
    is_pooled_module = "module_instance_id" in branch_spec and pooled_run
    is_auto_pooled_branch = pooled_run and _branch_omitted_explicit_limits(conn, node, branch_spec)
    shortfalls = []
    for key, amount in amounts.items():
        if is_pooled_module and key not in limits and key in budget_pool.SHARED_ROOT_LINES:
            # Omitted compute lines on a root_on_demand/1 research_module are funded atomically
            # from the Run root pool by budgets.reserve() in the same admission transaction.
            continue
        if is_auto_pooled_branch and key in budget_pool.SHARED_ROOT_LINES and limits.get(key) != 0:
            # Implicit measurement branches and open_branch ops without explicit Lead budget_limits
            # draw compute lines atomically from the Run root pool under root_on_demand/1.
            # Explicit 0 remains a hard prohibition and explicit Lead caps stay binding.
            continue
        available = limits.get(key, 0) - spent[key] - held[key]
        if amount > available:
            shortfalls.append({"key": key, "requested": amount, "limit": limits.get(key, 0),
                               "available": available, "spent": spent[key], "reserved": held[key],
                               "short_by": amount - available})
    if shortfalls:
        first = shortfalls[0]
        raise BudgetExceeded("Branch allowance cannot fund this Job", details={
            "branch_id": node["branch_id"], "line": first["key"], "needed": first["requested"],
            "limit": first["limit"], "held_or_spent": first["reserved"] + first["spent"],
            "shortfalls": shortfalls, "held_reservations": reservations})


def fence_admission(conn, request, request_sha, key, job_id, amounts, runtime, method_dependencies, required_data,
                    provider=None, program_sha256=None):
    """The Job writer calls this after inserting the row, inside its own admission transaction."""
    binding = request.get("binding") or {}
    node = _node(conn, request["run_id"], binding.get("v6_node_id"))
    _live(node, "PENDING")
    from . import research_dialogue
    if research_dialogue.blocked(conn, node["run_id"], branch_id=node["branch_id"]):
        raise HoldActive("This branch is waiting for a PI answer")
    from . import capability_views
    if not module_methods.for_request(conn, request):
        capability_views.require_for_node(conn, node["run_id"], request["capability_version"])
    _prospective(conn, request)
    _module_grant(conn, node, json.loads(node["spec_json"]))
    run_status = conn.execute("SELECT status FROM runs WHERE run_id=?", (request["run_id"],)).fetchone()[0]
    if run_status not in machines.machine("run")["executable"]:
        raise PhaseDenied("Run is no longer accepting Jobs", details={"status": run_status})
    attempt = conn.execute("SELECT * FROM v6_job_attempts WHERE node_id=?", (node["node_id"],)).fetchone()
    objective = conn.execute(
        "SELECT version,status FROM p0_intent_versions WHERE run_id=? AND item_id='objective' "
        "ORDER BY version DESC LIMIT 1",
        (node["run_id"],),
    ).fetchone()
    goal_version = conn.execute(
        "SELECT goal_version FROM v6_goals WHERE run_id=?", (node["run_id"],)
    ).fetchone()[0]
    if objective and (objective["status"] != "active" or objective["version"] != goal_version):
        raise SchemaInvalid("The graph's Goal has been revised", details={"reason": "superseded_attempt"})
    plan = ids.sha256_of_obj(
        {
            "run": node["run_id"],
            "graph": node["version"],
            "node": node["node_id"],
            "spec": json.loads(node["spec_json"]),
        }
    )
    if (
        not attempt
        or attempt["request_sha256"] != request_sha
        or attempt["plan_key"] != plan
        or key != f"job:{node['run_id']}:{node['operation_key']}"
    ):
        raise IdempotencyConflict("Job request differs from its admitted graph assignment")
    identity = json.loads(attempt["identity_json"])
    if identity["version"] == 2 and (identity["provider"] != provider or identity["program_sha256"] != program_sha256):
        raise SchemaInvalid("The executing provider changed after the node was prepared")
    # A previously compiled, unpinned node retains its independent execution
    # when the station later installs a verified snapshot for that path.
    if "required_data_sha256" in identity and identity["required_data_sha256"] != required_data:
        if not (identity["required_data_sha256"] is None and identity.get("independent_node") == node["node_id"]):
            raise SchemaInvalid("Required method data changed after the graph node was prepared")
    if identity.get("method_dependencies", {}) != method_dependencies:
        raise SchemaInvalid("Method dependencies changed after the graph node was prepared")
    compiled_env = identity["runtime"]
    # GPU availability is a launch observation. Runtime environment identity is frozen separately.
    if _runtime_identity(compiled_env) != _runtime_identity(runtime):
        raise SchemaInvalid("Execution environment changed after the node was compiled")
    # In-flight equivalents still serialize. A completed node owns no future
    # measurement when the effective scientific side data could not be pinned.
    may_reuse = required_data == {} or identity.get("required_data_sha256") is not None
    eq_candidates = conn.execute(
        "SELECT node_id, job_id, status FROM v6_nodes WHERE run_id=? AND exec_key=? AND node_id<>? "
        "AND (status='RUNNING' OR (? AND status IN ('SUCCEEDED','REUSED')) "
        "OR (status='CANCEL_REQUESTED' AND job_id IS NOT NULL)) ORDER BY rowid",
        (node["run_id"], attempt["exec_key"], node["node_id"], may_reuse),
    ).fetchall()
    equivalent = next((r for r in eq_candidates if _job_occupies_exec_key(conn, r)), None)
    if equivalent:
        raise ResourceDenied(
            "Equivalent workload already has an owner", details={"equivalent": equivalent[0]}
        )
    _branch_room(conn, node, amounts)
    conn.execute("UPDATE v6_nodes SET status='RUNNING',job_id=? WHERE node_id=?", (job_id, node["node_id"]))
    _consume(conn, node)


def _module_grant(conn, node, spec):
    """Submitted graph work has its own identity; honor the module and source grant at admission."""
    branch = json.loads(node["branch_spec"])
    if "module_instance_id" in branch:
        from . import v62_modules
        module = v62_modules.require_active(conn, node["run_id"], "module:" + branch["module_instance_id"])
        grant = json.loads(module["grant_json"])
        event = spec.get("module_method_event")
        if event is not None:
            if node["job_id"] is None:
                module_methods.require_available(conn, node["run_id"], spec["capability"])
                if grant.get("local_bindings", {}).get(spec["capability"]) != event:
                    raise DependencyUnmet("The module changed this selection before Job admission",
                                          details={"reason": "capability_disabled", "capability": spec["capability"]})
            allowed = True
        else:
            allowed = spec["capability"] in grant["capabilities"]
            if not allowed:
                from . import workspace_objects
                mod_pkt = {
                    "module_id": module["module_id"],
                    "module": {
                        "communication": grant.get("communication"),
                        "open_key": module["open_key"] if "open_key" in module.keys() else None,
                    },
                }
                if (
                    workspace_objects.workspace_api_version(conn, node["run_id"]) >= 1
                    and not workspace_objects.is_blind_seat(
                        conn=conn, run_id=node["run_id"], scope=module["scope"], packet=mod_pkt,
                    )
                ):
                    has_ws_step = (
                        conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='workspace_steps'"
                        ).fetchone()
                        is not None
                        and conn.execute(
                            "SELECT 1 FROM workspace_steps WHERE run_id=? AND node_id=? LIMIT 1",
                            (node["run_id"], node["node_id"]),
                        ).fetchone()
                        is not None
                    )
                    if has_ws_step:
                        goal_row = conn.execute(
                            "SELECT capabilities_json FROM v6_goals WHERE run_id=?",
                            (node["run_id"],),
                        ).fetchone()
                        run_caps = json.loads(goal_row["capabilities_json"] or "{}") if goal_row else {}
                        if spec["capability"] in run_caps:
                            from . import intent, pi_method_scope
                            disabled = set(pi_method_scope.pi_disabled_capabilities(conn, node["run_id"]))
                            run_row = conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (node["run_id"],)).fetchone()
                            inputs_doc = json.loads(run_row["inputs_json"]) if (run_row and run_row["inputs_json"]) else {}
                            p0_spec = (inputs_doc.get("inputs") or {}).get("p0_spec") if isinstance(inputs_doc, dict) else {}
                            if isinstance(p0_spec, dict):
                                for k in ("disabled_capabilities", "paused_capabilities"):
                                    vals = p0_spec.get(k)
                                    if isinstance(vals, list):
                                        disabled.update(str(v) for v in vals if isinstance(v, str))
                            bans = intent.active_items(conn, node["run_id"], intent.BAN_TYPES)
                            cap_name, _, cap_ver = spec["capability"].partition("@")
                            if (
                                spec["capability"] not in disabled
                                and cap_name not in disabled
                                and not intent.forbidden_capability(cap_name, cap_ver, bans)
                            ):
                                allowed = True
        if module["branch_id"] != node["branch_id"] or not allowed:
            from ..errors import ScopeDenied
            raise ScopeDenied("This module Job lost its capability grant")


def _prospective(conn, request):
    def input_refs():
        bound = storage.artifact_service(conn).read_input_manifest(request["input_manifest_ref"])
        return {item["role"]: item["artifact_ref"] for item in bound["entries"]}
    v6_prospective.require_registration(conn, request["run_id"], request["capability_version"],
                                        request["parameters"], input_refs)


def fence_launch(conn, request, job_id):
    node = _node(conn, request["run_id"], request["binding"]["v6_node_id"])
    _live(node, "RUNNING")
    _module_grant(conn, node, json.loads(node["spec_json"]))
    if node["job_id"] != job_id:
        raise SchemaInvalid("Node now belongs to another Job", details={"reason": "superseded_attempt"})


def _consume(conn, node):
    conn.execute(
        "UPDATE outbox SET consumed_at=?,consumer='V6Jobs' WHERE topic='v6.node' "
        "AND run_id=? AND consumed_at IS NULL AND json_extract(payload_json,'$.node_id')=?",
        (clock.now_iso(), node["run_id"], node["node_id"]),
    )
    conn.execute("DELETE FROM v6_node_waits WHERE node_id=?", (node["node_id"],))
    cpu_queue.admitted(conn, f"job:{node['run_id']}:{node['operation_key']}")


def _finish(conn, node, status, *, result=None, job_id=None, source=None, job_status=None, reason=None,
            evidence=None, condition=None, dependency=None, failure_detail=None, receipt_fence=None):
    from . import acquired_material, fault_triage
    acquisition = observation = None
    if status in ("SUCCEEDED", "REUSED") and job_id and node["status"] != "CANCEL_REQUESTED":
        try:
            acquisition = acquired_material.prepare(conn, node, job_id)
            if acquisition:
                result = acquisition["artifact_ref"]
        except (ArtifactHashMismatch, ArtifactNotFound, SchemaInvalid, ScopeDenied, ValueError, KeyError) as exc:
            status, result, reason = "FAILED", None, f"Archive acquisition could not be verified: {exc}"
        spec = json.loads(node["spec_json"])
        if "equivalent_to" in spec and status != "FAILED":
            from . import observation_equivalence
            reference = observation_equivalence.reference_state(conn, node["run_id"], spec)
            observation = observation_equivalence.settlement(conn, node["run_id"], spec, job_id, reference)
            if observation["status"] != "confirmed":
                status, result, reason = "FAILED", None, observation["reason"]
    failure = diagnostics.preserved(conn, node["run_id"], job_id) if job_status == "FAILED" and job_id else None
    incident_out = None
    with _tx(conn, node["run_id"], "settle_node") as tx:
        current = _node(tx, node["run_id"], node["node_id"])
        if current["status"] in NODE_TERMINAL:
            return False
        if current["job_id"] and current["job_id"] != job_id:
            return False
        if status == "REUSED" and current["status"] != "CANCEL_REQUESTED":
            if receipt_fence is None:
                raise SchemaInvalid("Reusing a Job requires a current receipt check")
            if not receipt_fence.matches(tx, node["run_id"], job_id):
                return False  # Re-evaluate late receipts and withdrawals outside the writer.
        if observation and observation_equivalence.reference_state(tx, node["run_id"], spec) != reference:
            return False  # A new baseline receipt arrived. Recompute outside the writer.
        if condition and current["status"] != "CANCEL_REQUESTED":
            _live(current, "PENDING")
            _module_grant(tx, current, json.loads(current["spec_json"]))
            v62_evidence.fence_negative(tx, current, condition)
        if source and current["status"] == "CANCEL_REQUESTED" and not current["job_id"]:
            return False
        if source and current["status"] == "PENDING":
            _live(current, "PENDING")
            attempt = tx.execute("SELECT request_json FROM v6_job_attempts WHERE node_id=?", (node["node_id"],)).fetchone()
            from . import capability_views
            if not module_methods.for_request(tx, json.loads(attempt[0])):
                capability_views.require_for_node(tx, node["run_id"], json.loads(attempt[0])["capability_version"])
            _prospective(tx, json.loads(attempt[0]))
            spec = json.loads(current["spec_json"])
            _module_grant(tx, current, spec)
            if spec.get("evidence_gate"):
                v62_evidence.fence(tx, current, evidence)
            execution.require_current(tx, job_id)
        if source and current["status"] == "RUNNING":
            subscribed = tx.execute("SELECT reused_from FROM v6_job_attempts WHERE node_id=?",
                                    (current["node_id"],)).fetchone()[0]
            if subscribed != source:
                raise SchemaInvalid("The result belongs to a different physical Job subscription")
        if current["status"] == "CANCEL_REQUESTED":
            status = "CANCELLED"  # Keep late result and actual Job status on their original identity.
        tx.execute(
            "UPDATE v6_nodes SET status=?,result_ref=?,job_id=COALESCE(job_id,?) WHERE node_id=?",
            (status, result, job_id, node["node_id"]),
        )
        tx.execute("UPDATE v6_job_attempts SET reused_from=COALESCE(reused_from,?) WHERE node_id=?", (source, node["node_id"]))
        _consume(tx, node)
        if acquisition and status in ("SUCCEEDED", "REUSED"):
            acquired_material.attach(tx, current, acquisition)
        slot_ledger = fault_triage.ledger_for_node(tx, node["node_id"])
        from . import upgrade_flags, version_routing
        routing_rec = (
            version_routing.routing_receipt_for_node(tx, node["node_id"])
            if upgrade_flags.formal_version_routing(tx, node["run_id"])
            else None
        )
        settled_reason = reason or (failure["summary"] if failure and status == "FAILED" else None)
        ev_id = store.append_event(
            tx,
            kind="v6.node.settled",
            actor="gx",
            run_id=node["run_id"],
            subject_kind="node",
            subject_id=node["node_id"],
            prev_state=current["status"],
            new_state=status,
            reason=settled_reason,
            payload={
                "node_id": node["node_id"],
                "branch_id": node["branch_id"],
                "status": status,
                "observed_job_status": job_status,
                **({"observation_equivalence": observation} if observation and status != "CANCELLED" else {}),
                "decision_ref": node["decision_ref"],
                "operation_key": node["operation_key"],
                "job_id": job_id,
                "result_ref": result,
                "exec_key": current["exec_key"],
                "reused_from": source,
                **({"slot_reconciliation": slot_ledger} if slot_ledger else {}),
                **({"routing_receipt": routing_rec} if routing_rec else {}),
                **({"failure": failure} if failure and status == "FAILED" else {}),
                **({"condition": condition} if condition and status == "BLOCKED" else {}),
                **({"dependency": dependency} if dependency and status == "BLOCKED" else {}),
            },
        )
        if status == "FAILED":
            spec_obj = json.loads(current["spec_json"] or "{}")
            incident_out = fault_triage.record_node_failure(
                tx,
                node["run_id"],
                current,
                capability=str(spec_obj.get("capability") or ""),
                reason=settled_reason,
                event_id=ev_id,
                slot_ledger=slot_ledger,
                failure_detail=failure_detail or failure,
            )
            damaged_refs = fault_triage.detect_damaged_shared_inputs(failure_detail or failure)
            fault_triage.isolate_blast_radius(
                tx,
                node["run_id"],
                failed_node_id=node["node_id"],
                damaged_artifact_refs=damaged_refs,
            )
        elif status in ("SUCCEEDED", "REUSED"):
            fault_triage.notify_triage_downstream_progress(
                tx, node["run_id"], current, job_id=job_id, observed_status=status
            )
            spec_obj = json.loads(current["spec_json"] or "{}")
            cap_str = str(spec_obj.get("capability") or "")
            if cap_str:
                fault_triage.resolve_incidents_on_success(
                    tx,
                    node["run_id"],
                    capability=cap_str,
                    action_keys=(cap_str, f"add_node:{cap_str}"),
                    node_id=node["node_id"],
                    branch_id=current["branch_id"],
                    job_id=job_id,
                    event_id=ev_id,
                )
    if incident_out and incident_out.get("diagnostic_eligible") and fault_triage.auto_spawn_enabled(conn, node["run_id"]):
        fault_triage.maybe_open_triage_module(conn, node["run_id"], incident_out["incident_id"])
    if status in ("SUCCEEDED", "REUSED", "FAILED"):
        try:
            from . import cross_run_rsi, upgrade_flags
            rsi_pol = upgrade_flags.rsi_rollout_policy(conn, node["run_id"])
            if rsi_pol.get("enabled") and rsi_pol.get("site_db_path"):
                cross_run_rsi.SiteRsiStore(rsi_pol["site_db_path"]).reconcile_outcomes_from_run_db(conn, node["run_id"])
        except Exception:
            pass
    return True


def _release_cpu_wait(conn, node):
    """Evict a node from the CPU FIFO queue when it is no longer waiting on cpu.threads_free."""
    if not cpu_queue.exists(conn):
        return
    job_key = f"job:{node['run_id']}:{node['operation_key']}"
    if conn.execute("SELECT 1 FROM job_cpu_waits WHERE job_key=? LIMIT 1", (job_key,)).fetchone():
        with _tx(conn, node["run_id"], "release_cpu_wait") as tx:
            cpu_queue.admitted(tx, job_key)


def _record_wait(conn, node, error):
    reason = {"code": error.code, "message": error.message, "details": error.details}
    # Keep volatile queue sampling out of the durable deduplication identity.
    wait = {k: reason[k] for k in ("code", "message")}
    details = reason["details"]
    is_cpu_wait = details.get("rule") == "cpu.threads_free"
    job_key = f"job:{node['run_id']}:{node['operation_key']}"
    from . import harness_policy
    funding_wait = isinstance(error, BudgetExceeded) and harness_policy.active(conn, node["run_id"])
    env_missing_wait = isinstance(error, EnvNotReady) and harness_policy.active(conn, node["run_id"])
    if funding_wait:
        # Preflight uses a provisional Job ID. Only durable reservations belong in
        # a Lead's brief and in the identity that suppresses duplicate wait events.
        wait = reason = {**reason, "details": {k: v for k, v in details.items() if k != "subject"}}
    if details.get("reason") in {"evidence_pending", "evidence_invalid"}:
        from . import v621_policy
        if v621_policy.enabled(conn, node["run_id"]):
            wait = reason
    if is_cpu_wait:
        wait = {"code": error.code, "rule": "cpu.threads_free", "needed": details["needed"]}
    else:
        # A node now parked on a non-CPU precondition (e.g., budget, hold, env) must not hold
        # the head of job_cpu_waits and head-of-line deadlock runnable CPU nodes behind it.
        _release_cpu_wait(conn, node)
        if details.get("rule") == "gpu_queue_wait":
            wait = reason
    encoded = ids.canonical_json(wait)
    prior = conn.execute("SELECT wait_json FROM v6_node_waits WHERE node_id=?", (node["node_id"],)).fetchone()
    if prior and prior[0] == encoded:
        return
    with _tx(conn, node["run_id"], "park_node") as tx:
        cur = _node(tx, node["run_id"], node["node_id"])
        if cur["status"] not in ("PENDING", "RUNNING"):
            return
        if details.get("rule") == "gpu_queue_wait":
            # Keep the latest estimate, but emit an event only when entering this wait.
            refreshed = tx.execute(
                "UPDATE v6_node_waits SET wait_json=? WHERE node_id=? "
                "AND json_extract(wait_json,'$.details.rule')='gpu_queue_wait'",
                (encoded, node["node_id"]),
            )
            if refreshed.rowcount:
                return
        changed = tx.execute(
            "INSERT INTO v6_node_waits VALUES(?,?) ON CONFLICT(node_id) DO UPDATE "
            "SET wait_json=excluded.wait_json WHERE wait_json<>excluded.wait_json",
            (node["node_id"], encoded),
        )
        if not changed.rowcount:
            return
        if not is_cpu_wait:
            cpu_queue.admitted(tx, job_key)
        if funding_wait:
            account = tx.execute(
                "SELECT scope FROM v62_modules WHERE run_id=? AND branch_id=?",
                (node["run_id"], cur["branch_id"])).fetchone()
            reason = {**reason, "funding_scope": account["scope"] if account else "run",
                      "decision_ref": cur["decision_ref"]}
        elif env_missing_wait:
            account = tx.execute(
                "SELECT scope FROM v62_modules WHERE run_id=? AND branch_id=?",
                (node["run_id"], cur["branch_id"])).fetchone()
            spec_obj = json.loads(cur["spec_json"])
            ready_envs = [
                r[0]
                for r in tx.execute("SELECT env_id FROM environments WHERE status='HEALTHY' ORDER BY env_id").fetchall()
            ]
            reason = {
                **reason,
                "env_missing_scope": account["scope"] if account else "run",
                "decision_ref": cur["decision_ref"],
                "env_missing_guidance": {
                    "node_id": node["node_id"],
                    "capability": spec_obj.get("capability"),
                    "missing": {
                        "env_id": details.get("env_id"),
                        "status": details.get("status") or "UNREGISTERED",
                        "reasons": details.get("probe_reasons") or details.get("reasons") or [error.message],
                    },
                    "available_now": {
                        "ready_envs": ready_envs,
                        "other_branches_unaffected": True,
                    },
                    "recovery_entry": (
                        "Only this dependent node is parked; other ready branches continue unaffected. "
                        "Use another ready method via add_node, or ask the operator to repair/register "
                        "this environment via `gx-p0 science-env register`."
                    ),
                },
            }
        event = store.append_event(
            tx,
            kind="v6.node.waiting",
            actor="gx",
            run_id=node["run_id"],
            subject_kind="node",
            subject_id=node["node_id"],
            payload=reason,
        )
        if details.get("reason") == "prospective_opening":
            version, = tx.execute("SELECT goal_version FROM v6_goals WHERE run_id=?", (node["run_id"],)).fetchone()
            prior = tx.execute("SELECT 1 FROM events WHERE run_id=? AND kind='v6.prospective.opening_wait' "
                               "AND json_extract(payload_json,'$.goal_version')=?", (node["run_id"], version)).fetchone()
            if not prior:
                store.append_event(tx, kind="v6.prospective.opening_wait", actor="gx", run_id=node["run_id"],
                                   subject_kind="run", subject_id=node["run_id"], payload={"goal_version": version})
        if is_cpu_wait and details.get("job_key"):
            cpu_queue.park(
                tx,
                node["run_id"],
                node["node_id"],
                details["job_key"],
                details["needed"],
                clock.now_iso(),
                event,
            )


def _subscribe(conn, node, source, spec, request, evidence):
    """Adopt a launched physical Job under the receiver's still-active delegation."""
    from . import capability_views, research_dialogue
    with _tx(conn, node["run_id"], "subscribe_node_to_job") as tx:
        receiver = _node(tx, node["run_id"], node["node_id"])
        if receiver["status"] != "PENDING":
            return "waiting"
        _live(receiver, "PENDING")
        sender = _node(tx, node["run_id"], source["node_id"])
        if sender["status"] != "RUNNING" or sender["job_id"] != source["job_id"]:
            return "waiting"
        physical = tx.execute("SELECT status FROM jobs WHERE job_id=?", (sender["job_id"],)).fetchone()
        if physical["status"] not in {"SUBMITTING", "SUBMITTED", "QUEUED", "RUNNING", "OUTCOME_UNKNOWN", "SUCCEEDED"}:
            return "waiting"
        if research_dialogue.blocked(tx, node["run_id"], branch_id=receiver["branch_id"]):
            return "waiting"
        if "module_method_event" not in spec:
            capability_views.require_for_node(tx, node["run_id"], spec["capability"])
        _module_grant(tx, receiver, spec)
        _prospective(tx, request)
        if spec.get("evidence_gate"):
            v62_evidence.fence(tx, receiver, evidence)
        execution.require_current(tx, sender["job_id"])
        if not _job_occupies_exec_key(tx, sender):
            # Physical Job already completed without comparable verified reuse eligibility
            # (or over retracted primary sources / runtime dependency conflict); refuse
            # subscription so this node can obtain a fresh physical Job.
            return "waiting"
        physical_owner = source["reused_from"] or sender["node_id"]
        tx.execute("UPDATE v6_nodes SET status='RUNNING',job_id=? WHERE node_id=?",
                   (sender["job_id"], receiver["node_id"]))
        tx.execute("UPDATE v6_job_attempts SET reused_from=? WHERE node_id=?",
                   (physical_owner, receiver["node_id"]))
        _consume(tx, receiver)
        store.append_event(tx, kind="v6.node.subscribed", actor="gx", run_id=receiver["run_id"],
            subject_kind="node", subject_id=receiver["node_id"], prev_state="PENDING", new_state="RUNNING",
            payload={"job_id": sender["job_id"], "physical_owner": physical_owner,
                     "branch_id": receiver["branch_id"], "exec_key": receiver["exec_key"],
                     "operation_key": receiver["operation_key"]})
    return "subscribed"


def _reuse_fence(conn, node, source, request, *, manifest_doc=None, graph_inputs=(), refs=()):
    """Use the receiver's frozen input bindings for both kinds of adoption."""
    from . import consumption_gate
    check = consumption_gate.check_cache_reuse_consumable(
        conn, node["run_id"], source_node=source, consumer_capability=request["capability_version"],
        input_refs=refs, bound_entries=_requested_edges(conn, request, graph_inputs),
        manifest_doc=manifest_doc, member_id=request["parameters"].get("parent_member_id"))
    return check["receipt_fence"]


def _active(conn, node, service, window=None):
    """Recover by accepted execution identity. OUTCOME_UNKNOWN keeps its hold and remains active."""
    view = service.status(node["job_id"])
    if node["status"] == "CANCEL_REQUESTED" and not view["terminal"]:
        other = conn.execute("SELECT 1 FROM v6_nodes WHERE job_id=? AND node_id<>? AND status='RUNNING' LIMIT 1",
                             (node["job_id"], node["node_id"])).fetchone()
        if other:
            return "settled" if _finish(conn, node, "CANCELLED", job_id=node["job_id"],
                    job_status=view["status"], reason="Only this scientific subscription was withdrawn") else "waiting"
        cancel_key = "cancel:" + node["job_id"] if harness_policy.current(conn, node["run_id"]) else node["operation_key"]
        service.cancel(node["job_id"], reason="GX decision withdrew the last active node", idempotency_key=cancel_key)
        view = service.status(node["job_id"])
    if view["terminal"]:
        result = None
        status = view["status"]
        failure = dependency = receipt_fence = None
        if status == "SUCCEEDED":
            # Use the actual immutable Job completion, even when the package is no longer installed.
            proof = execution.read_manifest(conn, view["job_id"])
            completion = proof["completion"]
            result = next((row["artifact_ref"] for row in completion["outputs"]), None)
            if not result:
                failure = "Job completed without a scientific output"
                status = "FAILED"
        accepted = conn.execute("SELECT reused_from, CASE WHEN reused_from IS NOT NULL THEN request_json END "
                                "FROM v6_job_attempts WHERE node_id=?",
                                (node["node_id"],)).fetchone()
        subscribed = accepted["reused_from"] if accepted else None
        if subscribed and status == "SUCCEEDED" and node["status"] != "CANCEL_REQUESTED":
            from . import consumption_gate
            output = completion["outputs"][0]
            verified = storage.artifact_service(conn).verify(result)
            if (proof["admission"]["owner"].get("node_id") != subscribed
                    or proof["admission"]["owner"].get("exec_key") != node["exec_key"]
                    or not verified["ok"] or verified["observed_sha256"] != output["sha256"]):
                raise SchemaInvalid("Subscribed Job result differs from its frozen execution")
            execution.require_current(conn, view["job_id"])
            rt_conflict = execution.runtime_dependency_conflict(proof["admission"], completion)
            rt_verified = _completed_job_reusable(conn, view["job_id"], record=proof)
            if rt_conflict:
                status = "BLOCKED"
                result, failure, dependency = (
                    None,
                    "runtime_dependency_conflict: subscribed physical Job observed conflicting runtime dependencies",
                    rt_conflict,
                )
            elif not rt_verified:
                # Per R03 §3.2: missing/incomparable observations (no conflict) MUST NOT fail/block
                # the subscriber. Detach cleanly from this shared source, preserve provenance of the
                # declined source, and fall through to ONE fresh independent execution within the
                # subscriber's existing authorization & budget (never re-subscribing to the same source).
                detached = False
                with _tx(conn, node["run_id"], "decline_unverified_subscription") as tx:
                    current = _node(tx, node["run_id"], node["node_id"])
                    cur_sub = tx.execute(
                        "SELECT reused_from FROM v6_job_attempts WHERE node_id=?", (node["node_id"],)
                    ).fetchone()
                    if (
                        current["status"] == "RUNNING"
                        and current["job_id"] == view["job_id"]
                        and cur_sub is not None
                        and cur_sub["reused_from"] == subscribed
                    ):
                        tx.execute(
                            "UPDATE v6_nodes SET status='PENDING', job_id=NULL WHERE node_id=?",
                            (node["node_id"],),
                        )
                        tx.execute(
                            "UPDATE v6_job_attempts SET reused_from=NULL WHERE node_id=?",
                            (node["node_id"],),
                        )
                        store.append_event(
                            tx,
                            kind="v6.node.reuse_declined",
                            actor="gx",
                            run_id=node["run_id"],
                            subject_kind="node",
                            subject_id=node["node_id"],
                            prev_state="RUNNING",
                            new_state="PENDING",
                            payload={
                                "declined_job_id": view["job_id"],
                                "physical_owner": subscribed,
                                "reason": "runtime_dependency_unverified",
                            },
                        )
                        detached = True
                if detached:
                    fresh_node = _node(conn, node["run_id"], node["node_id"])
                    eff_window = window if window is not None else research_window.for_run(conn, node["run_id"])
                    return _run_node(conn, fresh_node, service, eff_window)
                return "waiting"
            else:
                source = {"node_id": subscribed, "job_id": view["job_id"], "result_ref": result}
                try:
                    receipt_fence = _reuse_fence(conn, node, source, json.loads(accepted[1]))
                    status = "REUSED"
                except (consumption_gate.ConsumptionEligibilityBlocked, consumption_gate.UpstreamEmptySkip) as exc:
                    # This subscriber has a physical job. The outer exception handler would park it forever.
                    status = "SKIPPED_UPSTREAM_EMPTY" if isinstance(exc, consumption_gate.UpstreamEmptySkip) else "BLOCKED"
                    result, failure, dependency = None, f"{exc.code}: {exc.message}", exc.details
        finished = _finish(
            conn,
            node,
            status,
            job_id=view["job_id"],
            result=result,
            job_status=view["status"],
            source=subscribed,
            reason=failure,
            dependency=dependency,
            receipt_fence=receipt_fence,
        )
        return "settled" if finished else "waiting"
    if view["status"] == "CREATED" and node["status"] == "RUNNING":
        # The process may have died immediately after Job adoption, before _start.
        attempt = conn.execute(
            "SELECT request_json FROM v6_job_attempts WHERE node_id=?", (node["node_id"],)
        ).fetchone()
        service.submit(**json.loads(attempt[0]), idempotency_key=node["operation_key"])
    return "waiting"


def _run_node(conn, node, service, window):
    if node["job_id"]:
        return _active(conn, node, service, window=window)
    if node["status"] == "CANCEL_REQUESTED":
        return "cancelled" if _finish(conn, node, "CANCELLED") else "waiting"
    _live(node, "PENDING")
    from . import research_dialogue
    if research_dialogue.blocked(conn, node["run_id"], branch_id=node["branch_id"]):
        _release_cpu_wait(conn, node)
        return "waiting"
    research_window.require_open(window)
    spec = json.loads(node["spec_json"])
    from . import capability_views
    if "module_method_event" not in spec:
        capability_views.require_for_node(conn, node["run_id"], spec["capability"])
    _module_grant(conn, node, spec)
    from . import v621_policy
    fixed_conditions = v621_policy.enabled(conn, node["run_id"])
    graph_inputs = []
    if fixed_conditions:
        refs = _dependencies(conn, node, spec, check_all=True, graph_inputs=graph_inputs)
    evidence = None
    if spec.get("evidence_gate"):
        from . import python_transform
        python_transform.require_no_retracted_transforms(
            conn, node["run_id"], [spec["evidence_gate"]["source_ref"]], recipient="LEAD"
        )
        try:
            evidence = v62_evidence.require_ready(conn, node, spec)
        except v62_evidence.ConditionFalse as error:
            settled = _finish(conn, node, "BLOCKED", condition=error.details, reason=error.details["reason"])
            return "settled" if settled else "waiting"
    if not fixed_conditions:
        refs = _dependencies(conn, node, spec, graph_inputs=graph_inputs)
    if refs is None:
        _release_cpu_wait(conn, node)
        return "waiting"
    if "equivalent_to" in spec:
        from . import observation_equivalence
        reference = observation_equivalence.reference_state(conn, node["run_id"], spec)
        if conflict := observation_equivalence.reference_conflict(conn, node["run_id"], spec, reference):
            raise SchemaInvalid("The original observation is no longer confirmed", details={"reason": conflict})
    attempt = conn.execute("SELECT * FROM v6_job_attempts WHERE node_id=?", (node["node_id"],)).fetchone()
    bound_edges = None
    if attempt:
        # A parked request retains its real role assignments, and the use of each port, across restarts.
        # Recheck these uses on the pinned inputs just as fresh compilation does.
        stored = json.loads(attempt["request_json"])
        bound_edges = _requested_edges(conn, stored, graph_inputs)
        for edge in bound_edges:
            _check_bound_edge(conn, node["run_id"], spec["capability"], InputEdge(**edge),
                              member_id=(spec.get("parameters") or {}).get("parent_member_id"))
    else:
        _compile(conn, node, refs, graph_inputs=graph_inputs)
        attempt = conn.execute("SELECT * FROM v6_job_attempts WHERE node_id=?", (node["node_id"],)).fetchone()
    request = json.loads(attempt["request_json"])
    from . import python_transform
    edges = bound_edges if bound_edges is not None else _requested_edges(conn, request, graph_inputs)
    bound_refs = [
        ref
        for edge in edges
        for ref in (edge.get("source_artifact_ref"), edge.get("artifact_ref"))
        if isinstance(ref, str) and ref
    ]
    python_transform.require_no_retracted_transforms(conn, node["run_id"], bound_refs, recipient="LEAD")
    # A parked node should not restage a Job workspace while its Lead is still deciding.
    _prospective(conn, request)
    identity = json.loads(attempt["identity_json"])
    current_contract = identity["version"] == 2
    declined_job_ids = {
        json.loads(r[0]).get("declined_job_id")
        for r in conn.execute(
            "SELECT payload_json FROM events WHERE run_id=? AND kind='v6.node.reuse_declined' AND subject_id=?",
            (node["run_id"], node["node_id"]),
        )
        if r[0]
    }
    from . import v62_sources
    retracted_sources = set(v62_sources.retracted_source_refs(conn, node["run_id"]))
    _rn_mcache: dict = {}
    _rn_lcache: dict = {node["run_id"]: retracted_sources}
    all_node_refs = list(dict.fromkeys(r for r in (*refs, *bound_refs) if isinstance(r, str) and r))
    # Reject cross-Goal / upstream-job-input retractions fail-closed before launch or reuse;
    # same-run local primary retractions keep GX's existing reuse-refusal + claim_dependencies contract.
    non_local_retracted = next(
        (
            r for r in all_node_refs
            if r not in retracted_sources
            and v62_sources.instance_retracted(
                conn, node["run_id"], r, scope="run", _manifest_cache=_rn_mcache, _local_retracted_cache=_rn_lcache,
            )
        ),
        None,
    )
    if non_local_retracted is not None:
        raise ScopeDenied(
            f"Input artifact {non_local_retracted} is retracted or derived from a retracted source",
            details={"reason": "source_retracted", "artifact_ref": non_local_retracted},
        )
    inputs_retracted = bool(retracted_sources and (set(refs) | set(bound_refs)) & retracted_sources)
    if inputs_retracted:
        source = None
    else:
        source_candidates = conn.execute(
            "SELECT n.*,a.reused_from FROM v6_nodes n JOIN v6_job_attempts a USING(node_id) "
            "WHERE n.run_id=? AND n.node_id<>? AND n.exec_key=? AND n.job_id IS NOT NULL AND "
            "(((n.status='SUCCEEDED' OR (? AND n.status='REUSED')) AND n.result_ref IS NOT NULL) OR "
            "(? AND n.status='RUNNING' AND EXISTS (SELECT 1 FROM jobs j WHERE j.job_id=n.job_id "
            "AND j.status <> 'CREATED'))) ORDER BY (n.result_ref IS NULL),n.rowid",
            (node["run_id"], node["node_id"], attempt["exec_key"], current_contract, current_contract),
        ).fetchall()
        source = next(
            (
                cand for cand in source_candidates
                if cand["job_id"] not in declined_job_ids and _job_occupies_exec_key(conn, cand)
            ),
            None,
        )
    if paper := request["binding"].get("publication_receipt"):
        source = conn.execute("""SELECT n.*,a.reused_from FROM v6_nodes n JOIN v6_job_attempts a USING(node_id)
            WHERE n.run_id=? AND n.node_id=? AND n.status='SUCCEEDED' AND n.result_ref=? AND n.exec_key=?""",
            (node["run_id"], paper["node_id"], paper["article_ref"], attempt["exec_key"])).fetchone()
        if not source:
            raise SchemaInvalid("The selected publication is no longer available on its original receipt")
    elif current_contract and _is_publication_original(spec["capability"]):
        # A matching search page alone does not prove a current, authorized original.
        source = None
    # A large mutable repository or directory has no byte pin. A successful
    # earlier result cannot establish that this node would use the same data.
    if source:
        method = registry.candidate(conn, spec["capability"])
        paths = method["manifest"].get("required_data", ())
        if paths and identity.get("required_data_sha256") is None:
            source = None
    if source:
        # A previously parked attempt may resume with different data, interpreter or SVD.
        if paths and required_data_pins(paths, site_snapshots=current_contract) != identity["required_data_sha256"]:
            raise SchemaInvalid("Required method data changed before the previous result could be reused")
        active = environments.require_ready(conn, method["env_id"])
        local = module_methods.for_spec(conn, node["run_id"], spec)
        if current_contract:
            if (identity["provider"] != execution_provider(conn, node["run_id"], spec["capability"], local)
                    or identity["executable"] != shipped.portable_digest(method["bundle"])
                    or identity["program_sha256"] != program_pins(method["manifest"], active)):
                raise SchemaInvalid("Prior execution has a different provider or executable")
            for part in ("entry_script", "parser"):
                if script := method["bundle"].get(part):
                    manifest.script_path(script)
            if method["manifest"]["weights"]:
                env = manifest.EnvView(env_id=active["env_id"], python=active["python_executable"],
                                       binaries=dict(active["binary_paths"]), prefix=active["prefix"])
                for weight in method["manifest"]["weights"]:
                    path = manifest.resolve_path(weight["path"], env=env)
                    if not path.is_file() or ids.sha256_of_file(path) != weight["sha256"]:
                        raise SchemaInvalid("Prior execution has different or unavailable model weights")
        current = execution._runtime(active, manifest.effective_resources(method["manifest"], {}), {})
        if (
            identity["manifest_sha256"] != method["manifest_sha256"]
            or identity["runtime"] != current
            or identity.get("method_dependencies", {})
            != v6_method_context.dependencies(conn, node["run_id"], spec["capability"], active["python_executable"],
                                              module_binding=local, manifest=method["manifest"])
        ):
            raise SchemaInvalid("Compiled attempt is incompatible with the currently installed method")
        if source["status"] == "RUNNING":
            return _subscribe(conn, node, source, spec, request, evidence)
        receipt_fence = _reuse_fence(conn, node, dict(source), request, manifest_doc=method["manifest"],
                                     graph_inputs=graph_inputs, refs=refs)
        # Hash the original bytes outside a write transaction; adoption retains the original Job identity.
        proof = execution.read_manifest(conn, source["job_id"])
        confirmed_result_identity(conn, source["node_id"], proof, verify_inputs=True)
        completion = proof["completion"]
        output = next(
            (r for r in (completion or {}).get("outputs", []) if r["artifact_ref"] == source["result_ref"]),
            None,
        )
        verified = storage.artifact_service(conn).verify(source["result_ref"])
        if (
            not output
            or completion["status"] != "SUCCEEDED"
            or not verified["ok"]
            or verified["observed_sha256"] != output["sha256"]
        ):
            raise SchemaInvalid("Prior execution has no verifiable primary artifact")
        execution.require_current(conn, source["job_id"])
        return (
            "reused"
            if _finish(
                conn,
                node,
                "REUSED",
                source=source["reused_from"] or source["node_id"],
                receipt_fence=receipt_fence,
                evidence=evidence,
                job_id=source["job_id"],
                job_status="SUCCEEDED",
                result=source["result_ref"],
            )
            else "waiting"
        )
    result = service.submit(**request, idempotency_key=node["operation_key"])
    if not result["replayed"]:
        from . import fault_triage
        fault_triage.notify_triage_downstream_progress(
            conn, node["run_id"], node, job_id=result.get("job_id"), observed_status="RUNNING"
        )
    return "waiting" if result["replayed"] else "dispatched"


def _finalize(conn, run_id):
    scopes = conn.execute(
        "SELECT branch_id FROM v6_branches WHERE run_id=? AND status='STOPPING'", (run_id,)
    ).fetchall()
    close = conn.execute("SELECT 1 FROM v6_goals WHERE run_id=? AND status='CLOSING'", (run_id,)).fetchone()
    if not scopes and not close:
        return
    with _tx(conn, run_id, "finish_withdrawal") as tx:
        for scope in scopes:
            branch = scope["branch_id"]
            if tx.execute(
                "SELECT 1 FROM v6_nodes WHERE branch_id=? AND status IN "
                "('PENDING','RUNNING','CANCEL_REQUESTED') LIMIT 1",
                (branch,),
            ).fetchone():
                continue
            stop = tx.execute(
                "UPDATE v6_branches SET status='STOPPED' WHERE branch_id=? AND status='STOPPING' "
                "RETURNING stop_decision_ref,stop_op_digest",
                (branch,),
            ).fetchone()
            if stop:
                store.append_event(
                    tx,
                    kind="v6.branch.stopped",
                    actor="gx",
                    run_id=run_id,
                    subject_kind="branch",
                    subject_id=branch,
                    prev_state="STOPPING",
                    new_state="STOPPED",
                    payload={"decision_id": stop[0], "op_digest": stop[1]},
                )
        if (
            close
            and not tx.execute(
                "SELECT 1 FROM v6_nodes WHERE run_id=? AND status IN "
                "('PENDING','RUNNING','CANCEL_REQUESTED') LIMIT 1",
                (run_id,),
            ).fetchone()
        ):
            job_states = tuple(TERMINAL)
            if tx.execute(
                "SELECT 1 FROM jobs WHERE run_id=? AND status NOT IN ("
                + ",".join("?" for _ in job_states)
                + ") LIMIT 1",
                (run_id, *job_states),
            ).fetchone():
                return
            stop = tx.execute(
                "UPDATE v6_goals SET status='CLOSED' WHERE run_id=? AND status='CLOSING' "
                "RETURNING stop_decision_ref,stop_op_digest",
                (run_id,),
            ).fetchone()
            if stop:
                from .v62_sources import retracted_source_refs

                store.append_event(
                    tx,
                    kind="v6.run.closed",
                    actor="gx",
                    run_id=run_id,
                    subject_kind="run",
                    subject_id=run_id,
                    prev_state="CLOSING",
                    new_state="CLOSED",
                    payload={"decision_id": stop[0], "op_digest": stop[1],
                             "retracted_source_refs": retracted_source_refs(tx, run_id)},
                )
                run_status = tx.execute("SELECT status FROM runs WHERE run_id=?", (run_id,)).fetchone()[0]
                if run_status not in machines.terminal_states("run"):
                    store.transition(
                        tx,
                        machine="run",
                        subject_id=run_id,
                        to_state="STOPPED",
                        actor="gx",
                        reason="Accepted research decision closed the run",
                        payload={"decision_id": stop[0], "op_digest": stop[1]},
                    )


def advance(conn, run_id):
    """Advance committed nodes once without a surrounding SQLite writer; other branches can proceed."""
    if conn.in_transaction:
        raise RuntimeError("Dynamic Jobs must be dispatched after the graph transaction commits")
    if cpu_queue.exists(conn):
        stale_keys = [
            row[0]
            for row in conn.execute(
                "SELECT w.job_key FROM job_cpu_waits w "
                "JOIN v6_nodes n ON n.run_id=w.run_id AND n.node_id=w.node "
                "JOIN v6_branches b ON b.branch_id=n.branch_id "
                "WHERE w.run_id=? AND (n.status<>'PENDING' OR b.status<>'OPEN')",
                (run_id,),
            ).fetchall()
        ]
        if stale_keys:
            with _tx(conn, run_id, "retire_stale_cpu_waits") as tx:
                for stale_key in stale_keys:
                    cpu_queue.admitted(tx, stale_key)
    counts = dict.fromkeys(("dispatched", "settled", "reused", "cancelled", "waiting"), 0)
    work = conn.execute(
        "SELECT node_id FROM v6_nodes WHERE run_id=? AND status IN "
        "('CANCEL_REQUESTED','RUNNING','PENDING') ORDER BY CASE status WHEN "
        "'CANCEL_REQUESTED' THEN 0 WHEN 'RUNNING' THEN 1 ELSE 2 END,rowid",
        (run_id,),
    ).fetchall()
    service = JobService(conn)
    window = research_window.for_run(conn, run_id) if work else None
    for (node_id,) in work:
        node = _node(conn, run_id, node_id)
        if node["status"] in NODE_TERMINAL:
            continue
        try:
            outcome = _run_node(conn, node, service, window)
            counts[outcome] = counts.get(outcome, 0) + 1
        except (
            BudgetExceeded,
            ResourceDenied,
            EnvNotReady,
            HoldActive,
            ApprovalRequired,
            PhaseDenied,
        ) as error:
            _record_wait(conn, node, error)
            counts["waiting"] += 1
        except GxError as error:
            fresh = _node(conn, run_id, node_id)
            if error.details.get("reason") == "superseded_attempt" or fresh["status"] in NODE_TERMINAL:
                continue
            if fresh["job_id"]:
                _record_wait(conn, fresh, error)
                counts["waiting"] += 1
                continue
            from . import consumption_gate
            if isinstance(error, consumption_gate.UpstreamEmptySkip) or error.details.get("reason") == "upstream_zero_eligible":
                status = "SKIPPED_UPSTREAM_EMPTY"
            elif isinstance(error, DependencyUnmet):
                status = "BLOCKED"
            else:
                status = "FAILED"
            dependency = (
                error.details
                if error.details.get("reason") in {"evidence_route_blocked", "capability_disabled", "upstream_zero_eligible", "consumption_eligibility_blocked"}
                else None
            )
            if _finish(conn, node, status, reason=f"{error.code}: {error.message}", dependency=dependency, failure_detail=error.details):
                counts["settled"] += 1
    _finalize(conn, run_id)
    return counts
