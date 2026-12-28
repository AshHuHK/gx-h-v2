"""Read-only public recipe projection, structural graph view, interface comparison, and slicing."""
from __future__ import annotations

from graphlib import CycleError, TopologicalSorter
import re
from typing import Any, Iterable, Mapping, Sequence

from ..capabilities import contract as capability_contract
from ..domain import ids
from ..errors import SchemaInvalid

_PUBLIC_INPUT_KEYS = ("kind", "media_type", "inferred_media_type", "consumers", "object_type")
_GOV_KEYS = frozenset({"calibration", "evaluation", "decision_point", "decision_points", "macro", "children"})


def visible_recipe_keys(base_rows: Iterable[Mapping[str, Any]], recipe_defs: Mapping[tuple[str, str], Any]) -> set[tuple[str, str]]:
    """Collect `(reference, digest)` keys of all definition-backed non-reference recipes visible in this scope."""
    return {
        (r["reference"], r["digest"]) for r in base_rows
        if r.get("kind") == "recipe" and r.get("status") != "reference_only" and (r.get("reference"), r.get("digest")) in recipe_defs
    }


def sanitize_inputs(raw_inputs: Any) -> dict[str, dict[str, Any]]:
    """Strip run-derived `source_schema` while preserving public slot metadata."""
    if not isinstance(raw_inputs, Mapping):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for slot in sorted(raw_inputs):
        meta = raw_inputs[slot]
        if isinstance(meta, Mapping):
            clean = {k: meta[k] for k in _PUBLIC_INPUT_KEYS if k in meta}
            if isinstance(clean.get("consumers"), list):
                clean["consumers"] = [dict(c) for c in clean["consumers"] if isinstance(c, Mapping)]
            out[slot] = clean
    return out


def sanitize_governance(doc: Mapping[str, Any], *, visible_keys: set[tuple[str, str]] | None = None) -> dict[str, Any]:
    """Project only structural governance fields; strip free-text questions, budgets, and comm."""
    out: dict[str, Any] = {}
    if isinstance(cal := doc.get("calibration"), Mapping) and isinstance(cal.get("step"), str):
        out["calibration"] = {"step": cal["step"], "scope_redacted": True}
    if isinstance(ev := doc.get("evaluation"), Mapping) and isinstance(ev.get("step"), str):
        out["evaluation"] = {"step": ev["step"], "holdout_input": ev.get("holdout_input")}
    raw_dps = [p for p in ([doc.get("decision_point")] + list(doc.get("decision_points") or ())) if isinstance(p, Mapping)]
    if raw_dps:
        out["decision_points"] = sorted(
            ({"step": p["step"], "output": p["output"], "role": p.get("role", "run_lead"), "event": p.get("event", "job_settled")}
             for p in raw_dps if isinstance(p.get("step"), str) and isinstance(p.get("output"), str)),
            key=lambda x: (x["step"], x["output"], x["event"]),
        )
    if isinstance(macro := doc.get("macro"), Mapping):
        mods = [
            {"slot": m["slot"], "module_id": m["module_id"], "module_version": m["module_version"],
             "declaration_sha256": m["declaration_sha256"],
             "inputs": [dict(p) for p in (m.get("inputs") or ()) if isinstance(p, Mapping)],
             "capabilities": sorted(m.get("capabilities") or ()), "wake_on": sorted(m.get("wake_on") or ())}
            for m in sorted((macro.get("modules") or ()), key=lambda x: str(x.get("slot") or ""))
            if isinstance(m, Mapping) and isinstance(m.get("slot"), str)
        ]
        rj = macro.get("join") if isinstance(macro.get("join"), Mapping) else {}
        ports = [
            {"slot": pt["slot"], "required": bool(pt.get("required", False)),
             "alternatives": [
                 {("module" if "module" in a else "step"): a["module" if "module" in a else "step"], "output_name": a["output_name"]}
                 for a in (pt.get("alternatives") or ())
                 if isinstance(a, Mapping) and isinstance(a.get("output_name"), str) and ("module" in a or "step" in a)
             ]}
            for pt in sorted((rj.get("ports") or ()), key=lambda x: str(x.get("slot") or ""))
            if isinstance(pt, Mapping) and isinstance(pt.get("slot"), str)
        ]
        macro_pub: dict[str, Any] = {"modules": mods, "join": {**{k: rj[k] for k in ("mode", "k") if k in rj}, "ports": ports}}
        if isinstance(mdp := macro.get("decision_point"), Mapping):
            macro_pub["decision"] = {"event": mdp.get("event", "join_outcome"), "role": mdp.get("role", "run_lead"),
                                     "inspect": list(mdp.get("inspect") or ())}
        out["macro"] = macro_pub
    if isinstance(children := doc.get("children"), list) and children:
        vis_ch, hidden = [], 0
        for ch in children:
            if not isinstance(ch, Mapping):
                continue
            key = (str(ch.get("recipe") or ""), str(ch.get("digest") or ""))
            if visible_keys is not None and key not in visible_keys:
                hidden += 1
                continue
            vis_ch.append({"recipe": key[0], "digest": key[1],
                           "steps": {k: ch["steps"][k] for k in sorted(ch.get("steps") or {})},
                           "inputs": {k: ch["inputs"][k] for k in sorted(ch.get("inputs") or {})}})
        if vis_ch:
            out["children"] = sorted(vis_ch, key=lambda c: (c["recipe"], c["digest"]))
        if hidden:
            out["hidden_children_count"] = hidden
    return out


def public_recipe_card(row: Mapping[str, Any], *, visible_keys: set[tuple[str, str]] | None = None) -> dict[str, Any]:
    """Sanitize a recipe catalog row BEFORE search indexing, listing, or detail serialization."""
    out = {k: v for k, v in row.items() if k != "source_run_id" and k not in _GOV_KEYS}
    if "inputs" in row:
        out["inputs"] = sanitize_inputs(row["inputs"])
    out.update(sanitize_governance(row, visible_keys=visible_keys))
    return out


def _spec_prov_sha(row: Mapping[str, Any]) -> Any:
    return row["_spec_provider_digest"] if "_spec_provider_digest" in row else row.get("provider_sha256")


def _align_method_contracts(definition: Mapping[str, Any], base_rows: Iterable[Mapping[str, Any]], *, matched_cards: dict[tuple[str, str], Mapping[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Align each distinct step method binding to visible public method cards by exact 4-tuple."""
    method_rows = [r for r in base_rows if isinstance(r, Mapping) and r.get("kind") == "method"]
    pins = definition.get("provider_pins") if isinstance(definition.get("provider_pins"), Mapping) else {}
    seen: set[tuple[str, str, str, str | None, str | None]] = set()
    out: list[dict[str, Any]] = []
    for s in sorted((definition.get("steps") or ()), key=lambda x: str(x.get("slot") or "")):
        cap, digest = str(s["capability"]), str(s["method_digest"])
        if cap not in pins:
            mode, prov, prov_sha = "unrecorded", None, None
        elif pins[cap] is None:
            mode, prov, prov_sha = "builtin", None, None
        else:
            plug = pins[cap].get("plugin") if isinstance(pins[cap], Mapping) else None
            pid, pver, psha = (plug.get("id"), plug.get("version"), plug.get("sha256")) if isinstance(plug, Mapping) else (None, None, None)
            prov = f"{pid}@{pver}" if isinstance(pid, str) and pid and isinstance(pver, str) and pver else None
            prov_sha = psha if isinstance(psha, str) and psha else None
            mode = "plugin" if (prov and prov_sha) else "incomplete"
        binding = (cap, digest, mode, prov, prov_sha)
        if binding in seen:
            continue
        seen.add(binding)
        same_cd = [r for r in method_rows if r.get("reference") == cap and r.get("digest") == digest]
        if mode == "builtin":
            matches = [r for r in same_cd if r.get("provider") is None and _spec_prov_sha(r) is None]
        elif mode == "plugin":
            matches = [r for r in same_cd if r.get("provider") == prov and _spec_prov_sha(r) == prov_sha]
        else:
            matches = []
        if len(matches) == 1:
            if matched_cards is not None:
                matched_cards[(cap, digest)] = matches[0]
            pspecs = capability_contract.project_parameter_specs(matches[0].get("_spec") if isinstance(matches[0].get("_spec"), Mapping) else matches[0])
            status = "declared" if pspecs is not None else "no_declared_parameters"
        else:
            pspecs = None
            status = "ambiguous_provider" if (len(matches) > 1 or (mode in ("unrecorded", "incomplete") and len(same_cd) > 1)) else "unavailable_or_invisible"
        out.append({"capability": cap, "method_digest": digest, "provider": prov,
                    "provider_sha256": prov_sha, "status": status, "parameter_specs": pspecs})
    return sorted(out, key=lambda e: (e["capability"], e["method_digest"], e["provider"] or "", e["provider_sha256"] or ""))


def _sanitized_gate(g: Mapping[str, Any]) -> dict[str, Any]:
    return {"producer_step": g["producer_step"], "source_input": g["source_input"], "source_role": g["source_role"],
            "output_name": g["output_name"], "require_lead_review": bool(g.get("require_lead_review", False)), "criteria_redacted": True}


def project_recipe_graph(
    definition: Mapping[str, Any], digest: str, *, reference: str | None = None,
    base_rows: Iterable[Mapping[str, Any]] = (), visible_keys: set[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Project a recipe definition into its sanitized public structural graph (no private params/prose)."""
    steps_out = [
        {"slot": s["slot"], "capability": s["capability"], "method_digest": s["method_digest"],
         "inputs": [dict(p) for p in (s.get("inputs") or ()) if isinstance(p, Mapping)],
         "outputs": [dict(o) for o in (s.get("outputs") or ()) if isinstance(o, Mapping)],
         "depends_on": sorted(s.get("depends_on") or ()),
         **{k: list(s[k]) for k in ("input_role_order", "input_edge_origins") if k in s},
         **({"evidence_gate": _sanitized_gate(s["evidence_gate"])} if isinstance(s.get("evidence_gate"), Mapping) else {})}
        for s in sorted((definition.get("steps") or ()), key=lambda x: str(x.get("slot") or ""))
    ]
    return {"schema": definition.get("schema"), "reference": reference or definition.get("reference"), "digest": digest,
            "inputs": sanitize_inputs(definition.get("inputs") or {}), "steps": steps_out,
            "method_parameter_contracts": _align_method_contracts(definition, base_rows),
            "governance_obligations": sanitize_governance(definition, visible_keys=visible_keys)}


def _public_interface_key(graph: Mapping[str, Any]) -> str:
    return ids.sha256_of_obj({k: v for k, v in graph.items() if k not in ("reference", "digest", "public_interface_identical_definitions_differ")})


def attach_interface_differ_flag(
    target_graph: dict[str, Any], all_definitions: Mapping[tuple[str, str], Mapping[str, Any]], *,
    base_rows: Iterable[Mapping[str, Any]], visible_keys: set[tuple[str, str]],
) -> dict[str, Any]:
    """Set `public_interface_identical_definitions_differ` across all visible definition-backed recipes."""
    tkey, digests = _public_interface_key(target_graph), {str(target_graph["digest"])}
    for (ref, dig), defn in all_definitions.items():
        if (ref, dig) in visible_keys and dig not in digests:
            if _public_interface_key(project_recipe_graph(defn, dig, base_rows=base_rows, visible_keys=visible_keys)) == tkey:
                digests.add(dig)
                break
    target_graph["public_interface_identical_definitions_differ"] = len(digests) > 1
    return target_graph


def _promo_slot(up: str, out_name: str, used: set[str]) -> str:
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", f"from-{up}-{out_name}".lower()).strip(".-_")[:48] or "upstream-input"
    name, idx = base, 2
    while name in used:
        name, idx = f"{base[:42]}-{idx}", idx + 1
    used.add(name)
    return name


def _step_ups(st: Mapping[str, Any]) -> set[str]:
    ups = {p["step"] for p in (st.get("inputs") or ()) if isinstance(p, Mapping) and isinstance(p.get("step"), str)}
    ups.update(d for d in (st.get("depends_on") or ()) if isinstance(d, str))
    if isinstance(g := st.get("evidence_gate"), Mapping) and isinstance(g.get("producer_step"), str):
        ups.add(g["producer_step"])
    return ups


def slice_recipe(
    definition: Mapping[str, Any], digest: str, slice_steps: list[str], *, reference: str | None = None,
    base_rows: Iterable[Mapping[str, Any]] = (), visible_keys: set[tuple[str, str]] | None = None,
    named_inputs: bool = True, can_decide: bool = True,
) -> dict[str, Any]:
    """Build a pure read-only subgraph slice with promoted inputs, closure hint, obligations, and menu-matched wiring."""
    by_slot = {str(s["slot"]): s for s in (definition.get("steps") or ()) if isinstance(s, Mapping) and s.get("slot")}
    if unknown := [s for s in slice_steps if s not in by_slot]:
        raise SchemaInvalid(f"Unknown recipe compute step slot(s): {', '.join(unknown)}",
                            details={"field": "slice_steps", "unknown_slots": unknown, "available_compute_slots": sorted(by_slot)})
    closed, stack = set(), list(slice_steps)
    while stack:
        cur = stack.pop()
        if cur not in closed and cur in by_slot:
            closed.add(cur)
            stack.extend(u for u in _step_ups(by_slot[cur]) if u in by_slot and u not in closed)
    selected = set(slice_steps)
    try:
        ordered = list(TopologicalSorter({s: sorted(u for u in _step_ups(by_slot[s]) if u in selected) for s in sorted(selected)}).static_order())
    except CycleError:
        ordered = sorted(selected)

    pub_in = sanitize_inputs(definition.get("inputs") or {})
    ext_keys = {p["input"] for s in ordered for p in (by_slot[s].get("inputs") or ()) if isinstance(p, Mapping) and isinstance(p.get("input"), str)}
    ext_keys.update(g["source_input"] for s in ordered if isinstance(g := by_slot[s].get("evidence_gate"), Mapping) and isinstance(g.get("source_input"), str))
    sel_ext = {k: ({**pub_in[k], "consumers": [c for c in pub_in[k]["consumers"] if c.get("step") in selected]}
                   if isinstance((pub_in.get(k) or {}).get("consumers"), list) else dict(pub_in.get(k) or {}))
               for k in sorted(ext_keys)}

    used, promo_edge, promo_in, missing_up, obligations, sel_steps, pure_waits = set(sel_ext), {}, {}, set(), [], [], {}
    for slot in ordered:
        st = by_slot[slot]
        roles = list(st["input_role_order"]) if isinstance(st.get("input_role_order"), list) else None
        origins = list(st["input_edge_origins"]) if isinstance(st.get("input_edge_origins"), list) else None
        data_up: dict[str, list[str]] = {}
        wired: list[dict[str, Any]] = []
        for i, port in enumerate(st.get("inputs") or ()):
            role = roles[i] if (roles and i < len(roles)) else None
            origin = origins[i] if (origins and i < len(origins)) else "explicit"
            if "input" in port:
                wired.append({"kind": "external_input", "slot": port["input"], "role": role, "origin": origin})
            elif "authorized_lookup" in port:
                wired.append({"kind": "authorized_lookup", "role": port["authorized_lookup"], "origin": origin})
            elif "step" in port:
                up, out_n = str(port["step"]), str(port["output"])
                if up in selected:
                    wired.append({"kind": "in_slice_step", "step": up, "output": out_n, "role": role, "origin": origin})
                else:
                    missing_up.add(up)
                    data_up.setdefault(up, []).append(out_n)
                    if (up, out_n) not in promo_edge:
                        ps = _promo_slot(up, out_n, used)
                        promo_edge[(up, out_n)] = ps
                        uo = next((o for o in (by_slot.get(up, {}).get("outputs") or ()) if o.get("name") == out_n), None)
                        promo_in[ps] = {"upstream_step": up, "upstream_output": out_n, "consumers": [],
                                        **({k: uo[k] for k in ("kind", "nature", "object_type") if k in uo} if isinstance(uo, Mapping) else {})}
                    ps = promo_edge[(up, out_n)]
                    promo_in[ps]["consumers"].append({"step": slot, "input_index": i, **({"role": role} if role else {})})
                    wired.append({"kind": "promoted_external_input", "slot": ps, "upstream_step": up,
                                  "upstream_output": out_n, "role": role, "origin": origin})
        for dep in sorted(st.get("depends_on") or ()):
            if dep not in selected:
                missing_up.add(dep)
                ov = sorted(set(data_up.get(dep, ())))
                if not ov:
                    pure_waits.setdefault(slot, []).append(dep)
                obligations.append({"kind": "depends_on", "step": slot, "upstream_step": dep, "overlaps_data_edges": ov, "pure_wait": not ov})
        if isinstance(g := st.get("evidence_gate"), Mapping):
            prod = str(g["producer_step"])
            if prod not in selected:
                missing_up.add(prod)
            obligations.append({"kind": "evidence_gate", "step": slot, "producer_in_slice": prod in selected, **_sanitized_gate(g)})
        sel_steps.append({"slot": slot, "capability": st["capability"], "method_digest": st["method_digest"],
                          "outputs": [dict(o) for o in (st.get("outputs") or ()) if isinstance(o, Mapping)],
                          "depends_on_in_slice": sorted(d for d in (st.get("depends_on") or ()) if d in selected), "wiring": wired,
                          **({"input_role_order": roles} if roles is not None else {}),
                          **({"input_edge_origins": origins} if origins is not None else {})})

    gov = sanitize_governance(definition, visible_keys=visible_keys)
    if cal := gov.get("calibration"):
        obligations.append({"kind": "calibration", "step": cal["step"], "in_slice": cal["step"] in selected, "scope_redacted": True})
    if ev := gov.get("evaluation"):
        obligations.append({"kind": "evaluation_holdout", "step": ev["step"], "holdout_input": ev["holdout_input"],
                            "in_slice": ev["step"] in selected, "holdout_protected": True})
    obligations.extend({"kind": "decision_point", "step": dp["step"], "output": dp["output"], "in_slice": dp["step"] in selected}
                       for dp in (gov.get("decision_points") or ()))
    if macro := gov.get("macro"):
        obligations.append({"kind": "macro_topology", "modules": [m["slot"] for m in macro.get("modules") or ()],
                            "join_ports": [p["slot"] for p in (macro.get("join") or {}).get("ports") or ()], "modules_not_add_node": True})
    obligations.extend({"kind": "nested_recipe", "recipe": c["recipe"], "digest": c["digest"],
                        "mapped_steps_in_slice": sorted(v for v in (c.get("steps") or {}).values() if v in selected)}
                       for c in (gov.get("children") or ()))
    if gov.get("hidden_children_count"):
        obligations.append({"kind": "nested_recipe_hidden", "hidden_children_count": gov["hidden_children_count"]})

    matched_cards: dict[tuple[str, str], Mapping[str, Any]] = {}
    contracts_list = _align_method_contracts({"steps": [by_slot[s] for s in ordered], "provider_pins": definition.get("provider_pins") or {}}, base_rows, matched_cards=matched_cards)
    mc_map = {(c["capability"], c["method_digest"]): c for c in contracts_list}
    cal_step, ev_step = (gov.get("calibration") or {}).get("step"), (gov.get("evaluation") or {}).get("step")
    alias = {s: f"local:{s}" for s in ordered}
    templates: list[dict[str, Any]] = []
    for sp in sel_steps:
        slot, cap, mdig = sp["slot"], sp["capability"], sp["method_digest"]
        mc = mc_map.get((cap, mdig), {"status": "unavailable_or_invisible", "parameter_specs": None})
        card = matched_cards.get((cap, mdig)) or {}
        ea = card.get("entry_action") if isinstance(card.get("entry_action"), Mapping) else None
        entry_blocked = (card.get("status") in ("catalog_only", "pinned_deployment_missing", "unavailable", "read_only")) or (
            ea is not None and not (ea.get("callable") is True and ea.get("action") in ("execute", "select_then_execute"))
        )
        has_gate = isinstance(by_slot[slot].get("evidence_gate"), Mapping)
        from ..capabilities import contract as _cap_contract
        ptpl = _cap_contract.extract_parameter_template(mc)
        req_params = ptpl["required_parameters"]
        explicit_w = [w for w in sp["wiring"] if w["kind"] != "authorized_lookup" and not str(w.get("origin") or "").startswith("default_from:") and w.get("origin") not in ("authorized_lookup", "sibling_job_output")]
        pos_lossy = (not named_inputs) and any(str(w.get("origin") or "").startswith("default_from:") or w.get("origin") == "sibling_job_output" for w in sp["wiring"])
        waits = pure_waits.get(slot) or []
        req_fill = ["branch", "question", *dict.fromkeys(f"input:{w['slot']}" for w in explicit_w if w["kind"] in ("external_input", "promoted_external_input")), *(f"depends_on:{d}" for d in waits), *(f"parameter:{p}" for p in req_params)]
        for cond, label in ((has_gate, "evidence_gate"), (slot == cal_step, "calibration"), (slot == ev_step, "evaluation_holdout"), (pos_lossy, "derived_input_origins"), (mc["status"] != "declared" or bool(req_params), "parameters"), (entry_blocked, f"entry_action:{ea.get('action') if ea else card.get('status')}")):
            if cond:
                req_fill.append(label)
        missing_roles = named_inputs and any(not w.get("role") for w in explicit_w)
        tpl: dict[str, Any] = {"slot": slot, "capability": cap, "wiring": sp["wiring"], "required_to_fill": req_fill,
                               **({"unresolved_depends_on": waits} if waits else {}), **({"missing_required_parameters": req_params} if req_params else {}),
                               **({"entry_action": dict(ea)} if ea is not None else {})}
        if not can_decide:
            tpl.update(submittable=False, suggestion="suggest_to_lead_for_gx_decide_revision")
        elif has_gate or slot in (cal_step, ev_step) or mc["status"] != "declared" or req_params or missing_roles or pos_lossy or entry_blocked:
            tpl["submittable"] = False
        else:
            refs, ports, named_in = [], [], []
            for w in explicit_w:
                ref = alias[w["step"]] if w["kind"] == "in_slice_step" else f"<{w['slot']}>"
                if named_inputs:
                    named_in.append({"role": w["role"], "ref": ref, **({"output": w["output"]} if w["kind"] == "in_slice_step" else {})})
                else:
                    if w["kind"] == "in_slice_step":
                        ports.append({"index": len(refs), "output": w["output"]})
                    refs.append(ref)
            op: dict[str, Any] = {
                "op": "add_node", "branch": "<branch>", "node": alias[slot], "capability": cap,
                "inputs": named_in if named_inputs else refs,
                **({"input_ports": ports} if ports else {}),
                "depends_on": [alias[d] for d in sp["depends_on_in_slice"]],
                "parameters": dict(ptpl["defaults"]),
                "question": "<scientific question>",
            }
            tpl.update(submittable=True, menu_format="named" if named_inputs else "positional", add_node_draft=op)
        templates.append(tpl)

    ref_str = str(reference or definition.get("reference") or "recipe")
    return {
        "kind": "recipe_slice", "reference": ref_str, "slice_basis_digest": digest, "slice_steps": list(slice_steps),
        "minimal_closed_steps": sorted(closed), "endorsement_stripped": True,
        "suggested_derived_title": f"Adapted from {ref_str} ({len(ordered)} steps)",
        "provenance": {"derived_from_recipe": ref_str, "slice_basis_digest": digest},
        "selected_steps": sel_steps, "selected_external_inputs": sel_ext, "promoted_external_inputs": promo_in,
        "missing_upstream_steps": sorted(missing_up), "unresolved_obligations": obligations,
        "method_parameter_contracts": contracts_list, "add_node_templates": templates,
    }


def group_auto_candidate_recipe_rows(
    rows: Sequence[Mapping[str, Any]],
    recipe_defs: Mapping[tuple[str, str], Mapping[str, Any]],
    *,
    base_rows: Iterable[Mapping[str, Any]] = (),
    visible_keys: set[tuple[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Collapse parameter-only auto-extracted `candidate_only` prior workflow variants in presentation.

    - Leaves manually saved recipes (`not candidate_only`) completely untouched.
    - Groups `candidate_only` rows by `recipe_views._public_interface_key(project_recipe_graph(...))`,
      preserving distinct capability/edge/input/governance interfaces as separate entries.
    - Attaches `step_count`, `steps_summary`, `variant_count`, and bounded `variant_references`
      so exact `reference`+`digest` lookup remains directly addressable.
    - Pure presentation helper: zero SQL, zero file reads, zero state mutation.
    """
    out: list[dict[str, Any]] = []
    groups: dict[str, list[dict[str, Any]]] = {}
    group_order: list[str] = []

    def _steps_list(row: Mapping[str, Any], defn: Mapping[str, Any] | None) -> list[str]:
        if isinstance(defn, Mapping) and isinstance(defn.get("steps"), list):
            return [str(s["capability"]) for s in defn["steps"] if isinstance(s, Mapping) and s.get("capability")]
        if isinstance(row.get("methods"), Mapping):
            return [str(v) for v in row["methods"].values() if isinstance(v, str) and v]
        return []

    for raw in rows:
        row = dict(raw)
        ref = str(row.get("reference") or "")
        dig = str(row.get("digest") or "")
        defn = recipe_defs.get((ref, dig))
        steps_caps = _steps_list(row, defn)
        if steps_caps:
            row.setdefault("step_count", len(steps_caps))
            row.setdefault("steps_summary", steps_caps)
        if not row.get("candidate_only") or defn is None:
            out.append(row)
            continue
        graph = project_recipe_graph(defn, dig, reference=ref, base_rows=base_rows, visible_keys=visible_keys)
        ikey = _public_interface_key(graph)
        if ikey not in groups:
            groups[ikey] = []
            group_order.append(ikey)
        groups[ikey].append(row)

    grouped_cands: list[dict[str, Any]] = []
    for ikey in group_order:
        members = groups[ikey]
        rep = dict(members[0])
        if len(members) > 1:
            rep["variant_count"] = len(members)
            rep["variant_references"] = [str(m.get("reference") or "") for m in members[1:6] if m.get("reference")]
        grouped_cands.append(rep)

    # Multi-step auto-candidates precede single-step auto-candidates on equal presentation order.
    grouped_cands.sort(key=lambda r: (0 if int(r.get("step_count") or 0) >= 2 else 1))
    return out + grouped_cands


def project_workspace_steps_plan(
    definition: Mapping[str, Any],
    digest: str,
    *,
    reference: str | None = None,
    base_rows: Iterable[Mapping[str, Any]] = (),
    visible_keys: set[tuple[str, str]] | None = None,
    slice_payload: Mapping[str, Any] | None = None,
    same_run_outputs: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    input_bindings: Mapping[str, str] | None = None,
    include_saved_parameters: bool = False,
    workspace_open_catalog: bool = True,
    instantiated_ops_by_slot: Mapping[str, Mapping[str, Any]] | None = None,
    bound_steps: Mapping[str, Any] | None = None,
    unavailable_capabilities: Iterable[str] = (),
    disabled_capabilities: Iterable[str] = (),
    is_banned: Any = None,
    allowed_capabilities: Iterable[str] | None = None,
    bound_providers: Mapping[str, str] | None = None,
    multi_provider_caps: Iterable[str] = (),
) -> dict[str, Any]:
    """Build a strictly read-only, editable `gx_run_step`-compatible step plan from a recipe definition or slice.

    NEVER writes to SQLite, NEVER invokes `v6_jobs._compile()`, and NEVER auto-authorizes methods.
    - Public catalog previews MUST leave `include_saved_parameters=False`, deriving parameter templates
      strictly from aligned declared parameter contracts (`extract_parameter_template`) so private saved
      parameters are never disclosed.
    - Respects Run-level explicit disables/bans, matched catalog deployment/provider facts
      (`pinned_deployment_missing`, `needs_exact_provider`, `provider_mismatch`, `reference_only`,
      `unavailable`), and instantiated op semantics (`independent_repeat`, `recipe_decision`,
      `evidence_gate`, `bound_steps`) so non-representable steps report `can_run_via_gx_run_step=False`
      with explicit `non_run_step_reasons` while remaining editable.
    """
    by_slot = {
        str(s["slot"]): s
        for s in (definition.get("steps") or ())
        if isinstance(s, Mapping) and s.get("slot")
    }
    if isinstance(slice_payload, Mapping) and isinstance(slice_payload.get("selected_steps"), list):
        selected_slots = [str(st["slot"]) for st in slice_payload["selected_steps"] if isinstance(st, Mapping) and st.get("slot") in by_slot]
    else:
        try:
            selected_slots = list(
                TopologicalSorter({s: sorted(u for u in _step_ups(by_slot[s]) if u in by_slot) for s in sorted(by_slot)}).static_order()
            )
        except CycleError:
            selected_slots = sorted(by_slot)

    # When projecting an authorized instantiation, plan ONLY the pending emitted ops (never re-advertise
    # steps already satisfied in `bound_steps` or skipped calibration steps!).
    if instantiated_ops_by_slot is not None:
        selected_slots = [s for s in selected_slots if s in instantiated_ops_by_slot]

    selected_set = set(selected_slots)
    gov = sanitize_governance(definition, visible_keys=visible_keys)
    cal_step = (gov.get("calibration") or {}).get("step")
    ev_step = (gov.get("evaluation") or {}).get("step")
    has_macro = isinstance(gov.get("macro"), Mapping)
    base_rows_list = list(base_rows)
    matched_cards: dict[tuple[str, str], Mapping[str, Any]] = {}
    contracts_list = _align_method_contracts(
        {"steps": [by_slot[s] for s in selected_slots], "provider_pins": definition.get("provider_pins") or {}},
        base_rows_list,
        matched_cards=matched_cards,
    )
    mc_map = {(c["capability"], c["method_digest"]): c for c in contracts_list}
    provs_by_cap: dict[str, set[str]] = {}
    for brow in base_rows_list:
        if isinstance(brow, Mapping) and brow.get("kind") == "method" and brow.get("reference") and brow.get("provider"):
            provs_by_cap.setdefault(str(brow["reference"]), set()).add(str(brow["provider"]))
    pins_doc = definition.get("provider_pins") if isinstance(definition.get("provider_pins"), Mapping) else {}
    bindings = dict(input_bindings or {})
    reusable_map = same_run_outputs or {}
    unavail_caps = set(unavailable_capabilities or ())
    disabled_caps = {str(c) for c in (disabled_capabilities or ()) if isinstance(c, str) and c}
    allowed_caps = {str(c) for c in allowed_capabilities if isinstance(c, str) and c} if allowed_capabilities is not None else None
    bound_prov_map = {str(k): str(v) for k, v in (bound_providers or {}).items() if isinstance(k, str) and isinstance(v, str) and v}
    extra_multi_caps = {str(c) for c in (multi_provider_caps or ()) if isinstance(c, str) and c}
    bound_map = dict(bound_steps) if isinstance(bound_steps, Mapping) and bound_steps else {}

    plan_steps: list[dict[str, Any]] = []
    for slot in selected_slots:
        st = by_slot[slot]
        cap = str(st["capability"])
        mdig = str(st["method_digest"])
        mc = mc_map.get((cap, mdig), {"status": "unavailable_or_invisible", "parameter_specs": None})
        card = matched_cards.get((cap, mdig))
        inst_op = instantiated_ops_by_slot.get(slot) if instantiated_ops_by_slot is not None else None
        roles = list(st["input_role_order"]) if isinstance(st.get("input_role_order"), list) else None
        origins = list(st["input_edge_origins"]) if isinstance(st.get("input_edge_origins"), list) else None

        pin_entry = pins_doc.get(cap) if isinstance(pins_doc, Mapping) else None
        pin_plug = pin_entry.get("plugin") if isinstance(pin_entry, Mapping) and isinstance(pin_entry.get("plugin"), Mapping) else None
        pin_prov = (
            f"{pin_plug['id']}@{pin_plug['version']}"
            if pin_plug and pin_plug.get("id") and pin_plug.get("version")
            else (str(mc.get("provider")) if isinstance(mc.get("provider"), str) and mc.get("provider") else None)
        )
        bound_prov = bound_prov_map.get(cap)
        provider_mismatch_info: dict[str, str] | None = None

        non_run_reasons: list[str] = []
        if callable(is_banned) and is_banned(cap):
            non_run_reasons.append("capability_banned")
        if cap in disabled_caps or cap.split("@", 1)[0] in disabled_caps:
            non_run_reasons.append("explicitly_disabled")
        if allowed_caps is not None and cap not in allowed_caps:
            non_run_reasons.append("outside_run_scope")
        if isinstance(st.get("evidence_gate"), Mapping) or (isinstance(inst_op, Mapping) and inst_op.get("evidence_gate")):
            non_run_reasons.append("evidence_gate")
        if slot == cal_step:
            non_run_reasons.append("calibration")
        if slot == ev_step:
            non_run_reasons.append("evaluation_holdout")
        if has_macro:
            non_run_reasons.append("macro_topology")
        if isinstance(inst_op, Mapping) and inst_op.get("independent_repeat"):
            non_run_reasons.append("independent_repeat")
        elif isinstance(card, Mapping):
            card_spec = card.get("_spec") if isinstance(card.get("_spec"), Mapping) else card
            if capability_contract.manifest_disable_cross_node_reuse(card_spec):
                non_run_reasons.append("independent_repeat")
        if isinstance(inst_op, Mapping) and inst_op.get("recipe_decision"):
            non_run_reasons.append("recipe_decision")
        if cap in unavail_caps:
            non_run_reasons.append("deployment_unavailable")
        if pin_prov and bound_prov and pin_prov != bound_prov:
            non_run_reasons.append("provider_mismatch")
            provider_mismatch_info = {"pinned": pin_prov, "bound": bound_prov}
        multi_prov = (len(provs_by_cap.get(cap) or ()) > 1) or (cap in extra_multi_caps)
        if base_rows_list:
            if mc.get("status") not in ("declared", "no_declared_parameters"):
                non_run_reasons.append(f"contract:{mc.get('status')}")
            elif isinstance(card, Mapping):
                c_status = card.get("status")
                i_status = card.get("installation_status")
                if c_status in ("pinned_deployment_missing", "reference_only", "unavailable"):
                    non_run_reasons.append(str(c_status))
                elif i_status == "unavailable":
                    non_run_reasons.append("deployment_unavailable")
                elif c_status == "needs_exact_provider":
                    if not (workspace_open_catalog and i_status == "installed" and (pin_prov or bound_prov)):
                        non_run_reasons.append("needs_exact_provider")
                elif c_status == "catalog_only" and not (workspace_open_catalog and i_status == "installed"):
                    non_run_reasons.append("catalog_only")

        ws_inputs: dict[str, Any] = {}
        input_list_fallback: list[str] = []
        positional_only = False
        for i, port in enumerate(st.get("inputs") or ()):
            origin = origins[i] if (origins and i < len(origins)) else "explicit"
            if "authorized_lookup" in port or origin in ("authorized_lookup", "sibling_job_output") or str(origin).startswith("default_from:"):
                continue
            role = roles[i] if (roles and i < len(roles)) else None
            if "input" in port:
                sname = str(port["input"])
                val = bindings.get(sname, f"<input:{sname}>")
            elif "step" in port:
                up, out_n = str(port["step"]), str(port["output"])
                if up in bound_map:
                    val = f"<bound_node:{bound_map[up]}.{out_n}>"
                else:
                    val = f"<step:{up}.{out_n}>" if up in selected_set else f"<upstream:{up}.{out_n}>"
            else:
                continue
            if role:
                if role in ws_inputs:
                    prev = ws_inputs[role]
                    ws_inputs[role] = [*prev, val] if isinstance(prev, list) else [prev, val]
                else:
                    ws_inputs[role] = val
            else:
                positional_only = True
                input_list_fallback.append(val)

        if positional_only and not ws_inputs:
            non_run_reasons.append("unnamed_positional_inputs")
        non_run_reasons = list(dict.fromkeys(non_run_reasons))
        can_run_ws = not non_run_reasons

        missing_req_params: list[str] = []
        if include_saved_parameters:
            raw_p = inst_op.get("parameters") if isinstance(inst_op, Mapping) and isinstance(inst_op.get("parameters"), Mapping) else st.get("parameters")
            params = dict(raw_p or {}) if isinstance(raw_p, Mapping) else {}
        else:
            ptpl = capability_contract.extract_parameter_template(mc)
            params = dict(ptpl["defaults"])
            missing_req_params = list(ptpl["required_parameters"])

        step_args: dict[str, Any] = {
            "capability": cap,
            **({"provider": pin_prov} if pin_prov and (multi_prov or (isinstance(card, Mapping) and card.get("status") == "needs_exact_provider")) else {}),
            "inputs": ws_inputs if not (positional_only and not ws_inputs) else input_list_fallback,
            "parameters": params,
            "question": f"<scientific question for {slot}>",
            "wait": True,
        }
        step_entry: dict[str, Any] = {
            "slot": slot,
            "capability": cap,
            "depends_on": sorted(d for d in (st.get("depends_on") or ()) if d in selected_set),
            "outputs": [dict(o) for o in (st.get("outputs") or ()) if isinstance(o, Mapping)],
            "can_run_via_gx_run_step": can_run_ws,
            **({"non_run_step_reasons": non_run_reasons} if non_run_reasons else {}),
            **({"provider_mismatch": provider_mismatch_info} if provider_mismatch_info else {}),
            **({"recommended_path": "ops"} if (not can_run_ws and instantiated_ops_by_slot is not None) else {}),
            **({"missing_required_parameters": missing_req_params} if missing_req_params else {}),
            "gx_run_step": {
                "tool": "gx_run_step",
                "arguments": step_args,
            },
        }
        if cap in reusable_map and reusable_map[cap]:
            step_entry["same_run_existing_outputs"] = [dict(x) for x in list(reusable_map[cap])[:4]]
        plan_steps.append(step_entry)

    all_runnable = bool(plan_steps) and all(s["can_run_via_gx_run_step"] for s in plan_steps)
    plan_doc: dict[str, Any] = {
        "reference": str(reference or definition.get("reference") or "recipe"),
        "digest": digest,
        "read_only_preview": True,
        "editable": True,
        "all_steps_runnable_via_gx_run_step": all_runnable,
        "steps": plan_steps,
    }
    if bound_map:
        plan_doc["already_bound_steps"] = bound_map
    if instantiated_ops_by_slot is not None and not all_runnable and plan_steps:
        plan_doc["recommended_path"] = "ops"
    return plan_doc
