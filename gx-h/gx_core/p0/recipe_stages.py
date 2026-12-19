"""Translate performed release-pinned stages to fresh evidence and independent decisions."""
import json

from ..domain import ids
from ..errors import SchemaInvalid, ScopeDenied
from . import harness_policy, recipe_archive, recipe_holdout, v6_macro_recipes

SCHEMA = "gx.research-recipe/4"
FIELDS = ("decision_points", "evaluation", "children")


def require_current(conn, run_id):
    if not harness_policy.current(conn, run_id):
        raise ScopeDenied("This archived Goal has no multi-stage recipe contract")


def capture_gate(gate, proofs, slots, external):
    producer = gate["producer_node"]
    if producer not in proofs or gate["source_ref"] not in external:
        raise SchemaInvalid("Include the filter producer and name its external measured input")
    spec, node, _, outputs = proofs[producer]
    selected = [o for o in outputs if (o["output_name"] == gate["output_name"] if
                "output_name" in gate else o["artifact_ref"] == node["result_ref"])]
    if len(selected) != 1 or node["version"] != gate["producer_version"]:
        raise SchemaInvalid("A portable filter needs one named verified output of its actual producer revision")
    roles = [i["role"] for i in selected[0]["source_inputs"] if i["artifact_ref"] == gate["source_ref"]
             and i["role"] == gate.get("source_role",i["role"])]
    if len(roles) != 1 or gate["source_ref"] not in spec["inputs"]:
        raise SchemaInvalid("The filter source must be an attributable measured input of that named output")
    return {"producer_step": slots[producer], "source_input": external[gate["source_ref"]],
            "source_role": roles[0], "output_name": selected[0]["output_name"],
            **{k:gate[k] for k in ("pointer", "equals", "require_lead_review")}}


def _registered(conn, ref, digest, ancestors, descendants=None):
    if ref in ancestors:
        raise SchemaInvalid("Nested recipe references must be acyclic")
    row = conn.execute(f"SELECT digest,definition_json FROM {recipe_archive.RECORDS} WHERE reference=?", (ref,)).fetchone()
    if not row or row["digest"] != digest:
        raise SchemaInvalid("Nested recipe reference or pinned digest is unavailable")
    doc = json.loads(row["definition_json"])
    if ids.sha256_of_obj(doc) != digest:
        raise SchemaInvalid("Nested recipe content differs from its registered digest")
    if descendants is not None:
        descendants.add(ref)
    for child in doc.get("children", []):
        _registered(conn, child["recipe"], child["digest"], ancestors | {ref}, descendants)
    return doc


def _gate_mapping(gate, steps, inputs):
    return dict(gate, producer_step=steps[gate["producer_step"]], source_input=inputs[gate["source_input"]])


def _linked(conn, definition, child, points, evaluations, *, provider_pins=None, ancestors=None, descendants=None):
    from . import v6_recipes
    ref = child["recipe"]
    seen = ({definition["reference"]} if "reference" in definition else set()) if ancestors is None else ancestors
    doc = _registered(conn, ref, child["digest"], seen, descendants)
    raw_pins = definition.get("provider_pins") if provider_pins is None else provider_pins
    pins = raw_pins if isinstance(raw_pins, dict) else {}
    mapping, inputs = child["steps"], child["inputs"]
    existing = {s["slot"]:s for s in definition["steps"]}
    if (set(mapping) != {s["slot"] for s in doc["steps"]} or inputs.keys() != doc["inputs"].keys()
            or len(set(mapping.values())) != len(mapping) or len(set(inputs.values())) != len(inputs)
            or set(mapping.values()) - existing.keys() or set(inputs.values()) - definition["inputs"].keys()):
        raise SchemaInvalid("Bind every nested recipe step and material to its distinct performed parent slot")
    if calibration := doc.get("calibration"):
        mapped = dict(calibration, step=mapping[calibration["step"]])
        if definition.get("calibration") != mapped:
            raise SchemaInvalid("Preserve the nested calibration scope and independent step")
    if macro := doc.get("macro"):
        from copy import deepcopy
        projected = deepcopy(macro)
        for module in projected["modules"]:
            module.pop("sub_budget", None)
            for port in module["inputs"]:
                if "input" in port:
                    port["input"] = inputs[port["input"]]
                if "step" in port:
                    port["step"] = mapping[port["step"]]
        for port in projected["join"]["ports"]:
            for option in port["alternatives"]:
                if "step" in option:
                    option["step"] = mapping[option["step"]]
        if definition.get("macro") != projected:
            raise SchemaInvalid("Preserve the nested module slots, questions and join when composing the parent")
    for s in doc["steps"]:
        action = existing[mapping[s["slot"]]]
        ports = [{"input": inputs[p["input"]]} if "input" in p else ({"authorized_lookup": p["authorized_lookup"]} if "authorized_lookup" in p else {"step": mapping[p["step"]], "output": p["output"]})
                 for p in s["inputs"]]
        outputs = {o["name"]:o for o in action["outputs"]}
        if (any(action[k] != s[k] for k in ("capability","method_digest","parameters"))
                or ports != action["inputs"] or {mapping[p] for p in s["depends_on"]} != set(action["depends_on"])
                or action.get("input_role_order") != s.get("input_role_order")
                or action.get("input_edge_origins") != s.get("input_edge_origins")
                or any(any(outputs.get(o["name"],{}).get(k) != v for k,v in o.items()) for o in s["outputs"])
                or not v6_recipes.provider_pin_matches(
                    pins.get(s["capability"]),
                    doc.get("provider_pins", {}).get(s["capability"]),
                    allow_selectable=False,
                )
                or action.get("evidence_gate") != (_gate_mapping(s["evidence_gate"],mapping,inputs) if "evidence_gate" in s else None)):
            raise SchemaInvalid("A nested step must reproduce its pinned procedure, named roles, ports and filter")
    if doc.get("decision_point"):
        points.append(dict(doc["decision_point"],step=mapping[doc["decision_point"]["step"]]))
    points.extend(dict(p,step=mapping[p["step"]]) for p in doc.get("decision_points",[]))
    if e := doc.get("evaluation"):
        evaluations.append({"step":mapping[e["step"]],"holdout_input":inputs[e["holdout_input"]]})


def check_holdout(conn, evaluation, bindings):
    held = evaluation["holdout_input"]
    material = recipe_holdout.Holdout(conn, bindings[held])
    material.require_development(ref for key, ref in bindings.items() if key != held)
    return material


def capture(conn, definition, args, bindings, sources, *, provider_pins=None, ancestors=None, descendants=None):
    definition["schema"] = SCHEMA
    for module in definition.get("macro", {}).get("modules", []):
        module.pop("sub_budget", None)
    steps = {s["slot"]:s for s in definition["steps"]}
    points = list(args.get("decision_points", []))
    if "decision_point" in definition:
        points.append(definition.pop("decision_point"))
    evaluations = [args["evaluation"]] if "evaluation" in args else []
    children = args.get("children", [])
    for child in children:
        _linked(conn, definition, child, points, evaluations,
                provider_pins=provider_pins, ancestors=ancestors, descendants=descendants)
    if children:
        definition["children"] = children
    if evaluations:
        e, *other = evaluations
        if any(item != e for item in other):
            raise SchemaInvalid("Register independent evaluations as separate versioned recipes")
        recipe_holdout.check_ports(definition, e)
        material = check_holdout(conn, e, bindings)
        if "macro" in definition:
            material.require_development(m["report_ref"] for m in sources["macro"]["modules"].values())
        definition["evaluation"] = e
    decisions = {}
    for p in points:
        key = p["step"]
        if key not in steps or p["output"] not in {o["name"] for o in steps[key]["outputs"]}:
            raise SchemaInvalid("A decision must identify a named scientific output of its performed stage")
        v6_macro_recipes._question(p["question"], "decision question")
        value = dict(p, role="run_lead", event="job_settled")
        if key in decisions and value != decisions[key]:
            raise SchemaInvalid("One stage cannot bind conflicting decision questions")
        decisions[key] = value
    if decisions:
        definition["decision_points"] = list(decisions.values())


def validate_target(conn, run_id, doc, bindings):
    require_current(conn, run_id)
    for child in doc.get("children", []):
        _registered(conn, child["recipe"], child["digest"], {doc["reference"]})
    if "evaluation" in doc:
        recipe_holdout.check_ports(doc, doc["evaluation"])
        check_holdout(conn, doc["evaluation"], bindings)


def bound_ops(conn, run_id, doc, digest, args, answer):
    slots = {s["slot"]:s for s in doc["steps"]}
    bound = v6_macro_recipes._bound_nodes(conn, run_id, doc["reference"], digest, args["prefix"],
                                         args["branch"], slots, args["inputs"])
    if not bound:
        return
    aliases = {"local:"+args["prefix"]+"-"+s:n for s,n in bound.items()}
    real_branch = conn.execute("SELECT branch_id FROM v6_nodes WHERE node_id=?",(next(iter(bound.values())),)).fetchone()[0]
    remaining = []
    for op in answer["ops"]:
        if op["node"] in aliases:
            continue
        op["branch"] = real_branch
        for k in ("inputs","depends_on"):
            op[k] = [aliases.get(ref,ref) for ref in op[k]]
        if (gate := op.get("evidence_gate")) and gate["producer_node"] in aliases:
            gate["producer_node"] = aliases[gate["producer_node"]]
            gate["producer_version"] = conn.execute("SELECT version FROM v6_nodes WHERE node_id=?",(gate["producer_node"],)).fetchone()[0]
        remaining.append(op)
    answer.update(ops=remaining,bound_steps=bound)
    answer.pop("submission",None)


def _aligned_step_inputs(step, spec):
    """Align saved recipe step input declarations with resolved spec input edges."""
    from ..capabilities import contract as capability_contract

    edges = capability_contract.spec_input_edges(spec)
    saved_inputs = step["inputs"]
    actual_roles = [e.role for e in edges] if (spec.get("input_edges") or spec.get("input_role_order")) else None
    saved_roles = step.get("input_role_order")
    saved_origins = step.get("input_edge_origins")
    # Pre-bind named requests omit only saved authorized_lookup slots (re-resolved by validate_node).
    if len(edges) != len(saved_inputs) and saved_roles is not None and actual_roles is not None:
        keep = [
            i for i, p in enumerate(saved_inputs)
            if not ("authorized_lookup" in p and (saved_origins is None or (i < len(saved_origins) and saved_origins[i] in ("authorized_lookup", "sibling_job_output"))))
        ]
        if len(keep) == len(edges) and len(keep) < len(saved_inputs):
            saved_inputs = [saved_inputs[i] for i in keep]
            saved_roles = [saved_roles[i] for i in keep]
            if saved_origins is not None:
                saved_origins = [saved_origins[i] for i in keep]
    return saved_inputs, edges, actual_roles, saved_roles, saved_origins


def _collect_ancestor_bindings(step, spec, steps, parents, nodes):
    """Collect material slot bindings strictly along an evaluation step's connected predecessors."""
    bindings = {}
    slot_owner = {}

    def _record_step(cur_step, cur_spec, cur_slot):
        cur_saved, cur_edges, _, _, _ = _aligned_step_inputs(cur_step, cur_spec)
        for p, edge in zip(cur_saved, cur_edges):
            if "input" not in p:
                continue
            slot_name = p["input"]
            ref = edge.ref
            if slot_name in bindings and bindings[slot_name] != ref:
                raise SchemaInvalid(
                    "The adopted stages bind one material slot to different originals",
                    details={
                        "reason": "recipe_slot_binding_conflict",
                        "slot": slot_name,
                        "step": step["slot"],
                        "conflict_step": slot_owner[slot_name] if cur_slot == step["slot"] else cur_slot,
                        "expected_ref": ref if cur_slot != step["slot"] else bindings[slot_name],
                        "got_ref": bindings[slot_name] if cur_slot != step["slot"] else ref,
                        "correction": (
                            "Bind the same named material slot to the same artifact across connected steps "
                            "of this adopted recipe instance, or omit recipe_decision to adapt the workflow explicitly."
                        ),
                    },
                )
            bindings[slot_name] = ref
            slot_owner[slot_name] = cur_slot

    _record_step(step, spec, step["slot"])
    work = list(parents.values())
    seen = set()
    while work:
        parent = work.pop()
        if parent in seen:
            continue
        seen.add(parent)
        participant = nodes[parent]
        p_slot = participant["recipe_decision"]["step"]
        _record_step(steps[p_slot], participant, p_slot)
        work.extend(participant["depends_on"])
    return bindings


def verify_instance_slot_consistency(touched_nodes, definitions_by_node, nodes):
    """Check named material slot consistency across the full undirected connected component of each touched instance.

    Partitions adopted instances solely by real declared recipe dependency edges sharing `(recipe, digest)`,
    so sibling branches in a forked DAG (`A -> B, A -> C`) and cross-decision appends (`{A, B}` then `{C}`)
    must bind shared named material slots consistently, while independent instances of the same recipe
    remain completely free to bind different materials.
    """
    checked = set()
    for start_nid in touched_nodes:
        if start_nid in checked or start_nid not in nodes:
            continue
        definition = definitions_by_node[start_nid]
        steps = {s["slot"]: s for s in definition["steps"]}
        step_order = {s["slot"]: idx for idx, s in enumerate(definition["steps"])}
        mark = nodes[start_nid].get("recipe_decision") or {}
        key = (mark.get("recipe"), mark.get("digest"))

        # Collect all nodes in `nodes` belonging to the same (recipe, digest) and link ONLY real recipe edges.
        same_recipe = {
            nid: spec
            for nid, spec in nodes.items()
            if isinstance(spec.get("recipe_decision"), dict)
            and (spec["recipe_decision"].get("recipe"), spec["recipe_decision"].get("digest")) == key
            and spec["recipe_decision"].get("step") in steps
        }
        adj = {nid: set() for nid in same_recipe}
        for nid, spec in same_recipe.items():
            cur_slot = spec["recipe_decision"]["step"]
            declared_deps = set(steps[cur_slot].get("depends_on") or ())
            for dep in spec.get("depends_on") or ():
                if dep in same_recipe and same_recipe[dep]["recipe_decision"]["step"] in declared_deps:
                    adj[nid].add(dep)
                    adj[dep].add(nid)

        comp = set()
        queue = [start_nid]
        while queue:
            cur = queue.pop()
            if cur in comp:
                continue
            comp.add(cur)
            queue.extend(adj.get(cur, ()) - comp)
        checked.update(comp)

        bindings = {}
        slot_owner = {}
        ordered_comp = sorted(
            comp,
            key=lambda nid: (
                step_order.get(same_recipe[nid]["recipe_decision"]["step"], 0),
                nid,
            ),
        )
        for nid in ordered_comp:
            cur_spec = same_recipe[nid]
            cur_slot = cur_spec["recipe_decision"]["step"]
            cur_saved, cur_edges, _, _, _ = _aligned_step_inputs(steps[cur_slot], cur_spec)
            for p, edge in zip(cur_saved, cur_edges):
                if "input" not in p:
                    continue
                slot_name = p["input"]
                ref = edge.ref
                if slot_name in bindings and bindings[slot_name] != ref:
                    raise SchemaInvalid(
                        "The adopted stages bind one material slot to different originals",
                        details={
                            "reason": "recipe_slot_binding_conflict",
                            "slot": slot_name,
                            "step": cur_slot,
                            "conflict_step": slot_owner[slot_name],
                            "expected_ref": bindings[slot_name],
                            "got_ref": ref,
                            "correction": (
                                "Bind the same named material slot to the same artifact across connected steps "
                                "of this adopted recipe instance, or omit recipe_decision to adapt the workflow explicitly."
                            ),
                        },
                    )
                bindings[slot_name] = ref
                slot_owner[slot_name] = cur_slot


def step_input_match(step, spec, *, conn=None, parents=None, bindings=None, nodes=None):
    """Single canonical matcher for a saved recipe step's ordered inputs, roles, origins, and ports.

    Shared by verify_commission (adoption) and v6_macro_recipes._bound_nodes (resume/rebind).
    - Saved named step (`input_role_order` present): enforces exact role and edge-origin alignment.
    - Saved positional step (`input_role_order` absent): positional-to-positional keeps historical
      compatibility; a named candidate matches ONLY when its explicit role order equals the exact
      positional role sequence provable from the pinned capability manifest (zero silent role drift).
    """
    from ..capabilities import registry
    from . import v6_jobs

    saved_inputs, edges, actual_roles, saved_roles, saved_origins = _aligned_step_inputs(step, spec)
    if len(edges) != len(saved_inputs):
        return False, "The adopted stage must use the saved dependency and input slots", {}
    if saved_roles is not None:
        if actual_roles != list(saved_roles):
            return (
                False,
                f"Adopted stage input roles {actual_roles} differ from saved recipe roles {list(saved_roles)}",
                {
                    "reason": "recipe_step_role_mismatch",
                    "step": step.get("slot"),
                    "expected_roles": list(saved_roles),
                    "actual_roles": actual_roles,
                },
            )
        if saved_origins is not None:
            actual_origins = [e.origin for e in edges]
            if actual_origins != list(saved_origins):
                return (
                    False,
                    f"Adopted stage input origins {actual_origins} differ from saved recipe origins {list(saved_origins)}",
                    {
                        "reason": "recipe_step_origin_mismatch",
                        "step": step.get("slot"),
                        "expected_origins": list(saved_origins),
                        "actual_origins": actual_origins,
                    },
                )
    elif actual_roles is not None:
        # Cross-syntax: saved step was positional (no recorded roles), candidate is named.
        # Allow ONLY when the pinned capability manifest proves exact positional role equivalence
        # and every candidate edge is explicit.
        from ..errors import GxError

        expected_pos_roles = None
        if conn is not None:
            try:
                view = registry.candidate(conn, step["capability"])
                expected_pos_roles = v6_jobs._roles(view["manifest"], len(saved_inputs))
            except (GxError, KeyError, ValueError):
                expected_pos_roles = None
        derived_roles = {e.role: e.origin for e in edges if e.origin != "explicit"}
        if expected_pos_roles is None or actual_roles != expected_pos_roles or derived_roles:
            if actual_roles == expected_pos_roles and derived_roles:
                derived_desc = ", ".join(f"{r} ({orig})" for r, orig in derived_roles.items())
                msg = (
                    f"Named submission derived {derived_desc} instead of supplying explicit positional inputs "
                    f"{expected_pos_roles}; supply {sorted(derived_roles)} explicitly."
                )
            else:
                msg = f"Named input roles {actual_roles} do not match saved positional recipe roles {expected_pos_roles}"
            return (
                False,
                msg,
                {
                    "reason": "recipe_step_role_mismatch",
                    "step": step.get("slot"),
                    "expected_roles": expected_pos_roles,
                    "actual_roles": actual_roles,
                    **({"derived_roles": derived_roles} if derived_roles else {}),
                },
            )

    ports = {i: e.output for i, e in enumerate(edges) if e.output is not None}
    expected_ports = {i: p["output"] for i, p in enumerate(saved_inputs) if "step" in p}
    if ports != expected_ports:
        return False, "The adopted stage uses a different named data port", {}

    for i, p in enumerate(saved_inputs):
        ref = edges[i].ref
        if "step" in p:
            if parents is not None and ref != parents.get(p["step"]):
                return False, "Bind the stage's named materials and data ports to this Goal", {}
        elif "authorized_lookup" in p:
            if edges[i].origin not in ("authorized_lookup", "sibling_job_output") or edges[i].role != p["authorized_lookup"]:
                return False, "Bind the stage's authorized_lookup slot from this Goal's authorized evidence", {}
            if not ref or (nodes is not None and ref in nodes):
                return False, "Bind the stage's named materials and data ports to this Goal", {}
        elif "input" in p:
            if bindings is not None:
                if ref != bindings.get(p["input"]):
                    return False, "Bind the stage's named materials and data ports to this Goal", {}
            elif nodes is not None and ref in nodes:
                return False, "Bind the stage's named materials and data ports to this Goal", {}

    return True, None, {}


def verify_commission(conn, run_id, definition, spec, nodes, *, target_version=1):
    """A citation to an immutable recipe carries its actual procedure on native submission."""
    if evaluation := definition.get("evaluation"):
        recipe_holdout.check_ports(definition, evaluation)
    mark = spec["recipe_decision"]
    steps = {s["slot"]:s for s in definition["steps"]}
    step = steps[mark["step"]]
    parents = {}
    for nid in spec["depends_on"]:
        parent = nodes[nid].get("recipe_decision", {})
        if parent.get("recipe") != mark["recipe"] or parent.get("digest") != mark["digest"] or parent.get("step") in parents:
            raise SchemaInvalid("The adopted dependency must identify its performed recipe slot")
        parents[parent["step"]] = nid
    if set(parents) != set(step["depends_on"]):
        raise SchemaInvalid("The adopted stage must use the saved dependency and input slots")
    ok, msg, details = step_input_match(step, spec, conn=conn, parents=parents, nodes=nodes)
    if not ok:
        raise SchemaInvalid(msg, details=details or None)
    gate = spec.get("evidence_gate")
    template = step.get("evidence_gate")
    if bool(gate) != bool(template):
        raise SchemaInvalid("An adopted stage must preserve its registered evidence filter")
    if template:
        producer = parents[template["producer_step"]]
        sources = [nodes[producer]["inputs"][i] for i,p in enumerate(steps[template["producer_step"]]["inputs"])
                   if p.get("input") == template["source_input"]]
        existing = conn.execute("SELECT version FROM v6_nodes WHERE run_id=? AND node_id=?", (run_id,producer)).fetchone()
        if not sources or len(set(sources)) != 1:
            raise SchemaInvalid("Bind the portable filter to one attributable source input")
        expected = {"producer_node":producer,"producer_version":existing[0] if existing else int(target_version),
                    "source_ref":sources[0],**{k:template[k] for k in ("pointer","equals","require_lead_review","output_name","source_role")}}
        if ids.canonical_json(gate) != ids.canonical_json(expected):
            raise SchemaInvalid("The adopted filter must preserve the typed value, named producer output and material role")
    evaluation = definition.get("evaluation")
    if not evaluation or evaluation["step"] != step["slot"]:
        return
    if not spec.get("independent_repeat"):
        raise SchemaInvalid("A held-out evaluation requires a fresh independent Job")
    bindings = _collect_ancestor_bindings(step, spec, steps, parents, nodes)
    check_holdout(conn, evaluation, bindings)


def source_evaluation_ref(conn, definition):
    """Resolve only the material pin from the performed source evaluation."""
    evaluation = definition["evaluation"]
    step = next(s for s in definition["steps"] if s["slot"] == evaluation["step"])
    index = step["inputs"].index({"input":evaluation["holdout_input"]})
    receipt = conn.execute(f"SELECT sources_json,imported FROM {recipe_archive.RECORDS} WHERE reference=?",
                           (definition["reference"],)).fetchone()
    if receipt and receipt[1]:
        return None
    sources = json.loads(receipt[0]) if receipt else {}
    if "macro" in definition:
        sources = sources.get("steps", {})
    node = sources.get(step["slot"], {}).get("node_id")
    if not node:
        return None
    previous = conn.execute("SELECT json_extract(spec_json,?) FROM v6_nodes WHERE node_id=?",
                            (f"$.inputs[{index}]", node)).fetchone()
    return previous[0] if previous else None


def evaluation_material(conn, definition, ref):
    """Describe reuse of the original evaluation bytes without granting access to its result."""
    previous = conn.execute("SELECT sha256 FROM artifacts WHERE artifact_ref=?",
                            (source_evaluation_ref(conn, definition),)).fetchone()
    current = conn.execute("SELECT sha256 FROM artifacts WHERE artifact_ref=?", (ref,)).fetchone()
    if not previous or not current:
        return "source_comparison_unknown"
    if previous[0] == current[0]:
        return "same_as_source_evaluation"
    return "differs_from_source_evaluation"
