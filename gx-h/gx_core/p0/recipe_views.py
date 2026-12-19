"""Read-only public recipe projection, structural graph view, and interface comparison."""
from __future__ import annotations

from typing import Any, Iterable, Mapping

from ..capabilities import contract as capability_contract
from ..domain import ids

_PUBLIC_INPUT_KEYS = ("kind", "media_type", "inferred_media_type", "consumers", "object_type")
_GOV_KEYS = frozenset({"calibration", "evaluation", "decision_point", "decision_points", "macro", "children"})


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


def sanitize_governance(
    doc: Mapping[str, Any], *, visible_recipe_keys: set[tuple[str, str]] | None = None,
) -> dict[str, Any]:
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
        raw_join = macro.get("join") if isinstance(macro.get("join"), Mapping) else {}
        ports = []
        for port in sorted((raw_join.get("ports") or ()), key=lambda x: str(x.get("slot") or "")):
            if not isinstance(port, Mapping) or not isinstance(port.get("slot"), str):
                continue
            alts = [
                {("module" if "module" in a else "step"): a["module" if "module" in a else "step"], "output_name": a["output_name"]}
                for a in (port.get("alternatives") or ())
                if isinstance(a, Mapping) and isinstance(a.get("output_name"), str) and ("module" in a or "step" in a)
            ]
            ports.append({"slot": port["slot"], "required": bool(port.get("required", False)), "alternatives": alts})
        join_pub = {**{k: raw_join[k] for k in ("mode", "k") if k in raw_join}, "ports": ports}
        macro_pub: dict[str, Any] = {"modules": mods, "join": join_pub}
        if isinstance(mdp := macro.get("decision_point"), Mapping):
            macro_pub["decision"] = {"event": mdp.get("event", "join_outcome"), "role": mdp.get("role", "run_lead"),
                                     "inspect": list(mdp.get("inspect") or ())}
        out["macro"] = macro_pub
    if isinstance(children := doc.get("children"), list) and children:
        vis_children, hidden = [], 0
        for ch in children:
            if not isinstance(ch, Mapping):
                continue
            key = (str(ch.get("recipe") or ""), str(ch.get("digest") or ""))
            if visible_recipe_keys is not None and key not in visible_recipe_keys:
                hidden += 1
                continue
            vis_children.append({"recipe": key[0], "digest": key[1],
                                 "steps": {k: ch["steps"][k] for k in sorted(ch.get("steps") or {})},
                                 "inputs": {k: ch["inputs"][k] for k in sorted(ch.get("inputs") or {})}})
        if vis_children:
            out["children"] = sorted(vis_children, key=lambda c: (c["recipe"], c["digest"]))
        if hidden:
            out["hidden_children_count"] = hidden
    return out


def public_recipe_card(row: Mapping[str, Any], *, visible_recipe_keys: set[tuple[str, str]] | None = None) -> dict[str, Any]:
    """Sanitize a recipe catalog row BEFORE search indexing, listing, or detail serialization."""
    out = {k: v for k, v in row.items() if k != "source_run_id" and k not in _GOV_KEYS}
    if "inputs" in row:
        out["inputs"] = sanitize_inputs(row["inputs"])
    out.update(sanitize_governance(row, visible_recipe_keys=visible_recipe_keys))
    return out


def _provider_binding(definition: Mapping[str, Any], cap: str) -> tuple[str | None, str | None]:
    pin = (definition.get("provider_pins") or {}).get(cap)
    if isinstance(pin, Mapping) and isinstance(plug := pin.get("plugin"), Mapping):
        pid, pver = plug.get("id"), plug.get("version")
        return (f"{pid}@{pver}" if pid and pver else None), (plug.get("sha256") if isinstance(plug.get("sha256"), str) else None)
    return None, None


def _align_method_contracts(definition: Mapping[str, Any], base_rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Align each distinct step method binding to visible public method cards by exact 4-tuple."""
    method_rows = [r for r in base_rows if isinstance(r, Mapping) and r.get("kind") == "method"]
    seen: set[tuple[str, str, str | None, str | None]] = set()
    contracts_out: list[dict[str, Any]] = []
    for s in sorted((definition.get("steps") or ()), key=lambda x: str(x.get("slot") or "")):
        cap, digest = str(s["capability"]), str(s["method_digest"])
        prov, prov_sha = _provider_binding(definition, cap)
        binding = (cap, digest, prov, prov_sha)
        if binding in seen:
            continue
        seen.add(binding)
        matches = [
            r for r in method_rows
            if r.get("reference") == cap and r.get("digest") == digest
            and (prov is None or r.get("provider") == prov)
            and (prov_sha is None or r.get("provider_sha256") == prov_sha or r.get("_bound_provider_digest") == prov_sha)
        ]
        if len(matches) == 1:
            spec_src = matches[0].get("_spec") if isinstance(matches[0].get("_spec"), Mapping) else matches[0]
            pspecs = capability_contract.project_parameter_specs(spec_src)
            status = "declared" if pspecs else "no_declared_parameters"
        else:
            pspecs, status = None, ("ambiguous_provider" if len(matches) > 1 else "unavailable_or_invisible")
        contracts_out.append({"capability": cap, "method_digest": digest, "provider": prov,
                              "provider_sha256": prov_sha, "status": status, "parameter_specs": pspecs})
    contracts_out.sort(key=lambda e: (e["capability"], e["method_digest"], e["provider"] or "", e["provider_sha256"] or ""))
    return contracts_out


def project_recipe_graph(
    definition: Mapping[str, Any], digest: str, *,
    base_rows: Iterable[Mapping[str, Any]] = (), visible_recipe_keys: set[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Project a recipe definition into its sanitized public structural graph (no private params/prose)."""
    steps_out: list[dict[str, Any]] = []
    for s in sorted((definition.get("steps") or ()), key=lambda x: str(x.get("slot") or "")):
        step_pub: dict[str, Any] = {
            "slot": s["slot"], "capability": s["capability"], "method_digest": s["method_digest"],
            "inputs": [dict(p) for p in (s.get("inputs") or ()) if isinstance(p, Mapping)],
            "outputs": [dict(o) for o in (s.get("outputs") or ()) if isinstance(o, Mapping)],
            "depends_on": sorted(s.get("depends_on") or ()),
        }
        for key in ("input_role_order", "input_edge_origins"):
            if key in s:
                step_pub[key] = list(s[key])
        if isinstance(g := s.get("evidence_gate"), Mapping):
            step_pub["evidence_gate"] = {
                "producer_step": g["producer_step"], "source_input": g["source_input"],
                "source_role": g["source_role"], "output_name": g["output_name"],
                "require_lead_review": bool(g.get("require_lead_review", False)), "criteria_redacted": True,
            }
        steps_out.append(step_pub)
    return {
        "schema": definition.get("schema"), "reference": definition.get("reference"), "digest": digest,
        "inputs": sanitize_inputs(definition.get("inputs") or {}), "steps": steps_out,
        "method_parameter_contracts": _align_method_contracts(definition, base_rows),
        "governance_obligations": sanitize_governance(definition, visible_recipe_keys=visible_recipe_keys),
    }


def _public_interface_key(graph: Mapping[str, Any]) -> str:
    """In-request canonical grouping key over public structural graph only (never persisted/emitted)."""
    return ids.sha256_of_obj({k: v for k, v in graph.items() if k not in ("reference", "digest", "public_interface_identical_definitions_differ")})


def attach_interface_differ_flag(
    target_graph: dict[str, Any], all_definitions: Mapping[tuple[str, str], Mapping[str, Any]], *,
    base_rows: Iterable[Mapping[str, Any]], visible_recipe_keys: set[tuple[str, str]],
) -> dict[str, Any]:
    """Set `public_interface_identical_definitions_differ` across all visible definition-backed recipes."""
    target_key, digests = _public_interface_key(target_graph), {str(target_graph["digest"])}
    for (ref, dig), defn in all_definitions.items():
        if (ref, dig) in visible_recipe_keys and dig not in digests:
            other = project_recipe_graph(defn, dig, base_rows=base_rows, visible_recipe_keys=visible_recipe_keys)
            if _public_interface_key(other) == target_key:
                digests.add(dig)
                break
    target_graph["public_interface_identical_definitions_differ"] = len(digests) > 1
    return target_graph
