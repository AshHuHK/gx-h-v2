"""Turn a completed analytical subgraph into portable, pinned Goal operations."""
from collections import Counter
from copy import deepcopy
import json
import mimetypes
import re

from .. import contracts
from ..artifacts import ArtifactService
from ..capabilities import manifest as capabilities
from ..capabilities import registry, shipped
from ..domain import ids
from ..errors import SchemaInvalid, ScopeDenied, VersionImmutable
from ..jobs.service import JobService
from ..persistence import store
from ..plugins import goal as goal_plugins
from . import manifest, recipe_archive, recipe_holdout, recipe_stages, v6_jobs, v6_method_context, v62_outputs

SAVE = "gx_save_recipe"
INSTANTIATE = "gx_instantiate_recipe"
WATCH = "gx_watch_join"
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}")


def save_tool(modern):
    spec = contracts.native_goal_tool_spec(SAVE)
    if modern:
        spec = deepcopy(spec)
        spec["description"] += " A macro may select performed modules and computations, the named evidence join and an open decision question for a fresh Goal."
        return spec
    original = deepcopy(spec)
    for field in ("macro", *recipe_stages.FIELDS):
        original["inputSchema"]["properties"].pop(field, None)
    return original


def _name(value):
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise SchemaInvalid("Recipe names, slots and versions require a short identifier")
    return value


def _mapping(rows, key, value):
    result = {_name(row[key]): row[value] for row in rows}
    if len(result) != len(rows) or len(set(result.values())) != len(rows):
        raise SchemaInvalid("Recipe slot names and bindings must be distinct")
    return result


def provider_pin(entry):
    """Pin the Goal adapter and its dependency closure as well as the executable bundle."""
    if not entry.get("plugin"):
        return None
    return {"plugin": entry["plugin"], "closure": entry.get("provider_closure", [entry["plugin"]])}


def selectable_provider_pin(conn, run_id, cap, opt, *, resolver_ctx=None):
    """Resolve the effective provider pin for a selectable option matching atomic_select.py:323-342.

    1) Reuses any historical Goal binding for `cap`;
    2) Otherwise resolves the exact verified target closure via goal_plugins.resolve_selectable_provider_pin
       (obeying loader._Planner optional-dependency visibility, zero plugin code import);
    3) Falls back to unresolved root-only metadata so callers downgrade honestly to 'insufficient_evidence'
       instead of falsely promising exact environment equivalence.
    """
    from . import capability_views
    provider = opt.get("provider") if isinstance(opt, dict) else None
    provider_digest = opt.get("provider_digest") if isinstance(opt, dict) else None
    prior = capability_views.historical_method(conn, run_id, cap)
    if prior is not None:
        return provider_pin(prior)
    if not provider:
        try:
            cached_doc = goal_plugins._cached_static_index(True, resolver_ctx) if resolver_ctx is not None else None
            inferred = goal_plugins.select_providers_from_index([cap], [], indexed=cached_doc)
        except Exception:
            inferred = None
        if isinstance(inferred, dict) and cap in inferred:
            pin, _ = inferred[cap]
            provider = f"{pin.id}@{pin.version}"
            provider_digest = provider_digest or pin.digest
        else:
            return None
    resolved = goal_plugins.resolve_selectable_provider_pin(
        provider, expected_provider_digest=provider_digest, resolver_ctx=resolver_ctx
    )
    if resolved is not None:
        return resolved
    return {"provider": provider, "provider_digest": provider_digest}


def provider_pin_equivalence(actual, saved, *, allow_selectable=True, resolver_ctx=None):
    """Compare a live (or selectable) provider pin against a saved recipe provider_pin.

    Returns 'equivalent', 'insufficient_evidence', or 'mismatch'.
    Unresolved root-only selectable metadata (lacking a verified closure) NEVER returns
    'equivalent': matching roots downgrade honestly to 'insufficient_evidence' (preview_only).
    """
    if actual is None and saved is None:
        return "equivalent"
    if not isinstance(actual, dict) or not isinstance(saved, dict):
        return "mismatch"
    if "plugin" in actual and "plugin" in saved:
        return goal_plugins.provider_pin_equivalence(actual, saved, resolver_ctx=resolver_ctx)
    saved_plugin = saved.get("plugin")
    if allow_selectable and isinstance(saved_plugin, dict) and isinstance(actual.get("provider"), str):
        saved_id = f"{saved_plugin.get('id', '')}@{saved_plugin.get('version', '')}"
        if actual["provider"] != saved_id:
            return "mismatch"
        saved_sha = saved_plugin.get("sha256")
        actual_sha = actual.get("provider_digest")
        if saved_sha and actual_sha and saved_sha != actual_sha:
            return "mismatch"
        return "insufficient_evidence"
    return "mismatch"


def provider_pin_matches(actual, saved, *, allow_selectable=True, resolver_ctx=None):
    """Compare a live or selectable provider pin against a saved recipe provider_pin."""
    return provider_pin_equivalence(actual, saved, allow_selectable=allow_selectable, resolver_ctx=resolver_ctx) == "equivalent"


_JSON_DATA_KINDS = frozenset({"run_input", "derived_transform", "observation", "job_output"})
_GX_CONTROL_SCHEMA_PREFIXES = ("gx.pi_specification/", "gx.research_")


def _effective_media_type(meta):
    mt = meta.get("media_type") if isinstance(meta, dict) else None
    if isinstance(mt, str) and mt.strip():
        return mt.strip().lower()
    inferred = meta.get("inferred_media_type") if isinstance(meta, dict) else None
    if isinstance(inferred, str) and inferred.strip():
        return inferred.strip().lower()
    rp = meta.get("rel_path") if isinstance(meta, dict) else None
    if isinstance(rp, str) and rp:
        guessed, _ = mimetypes.guess_type(rp)
        if guessed:
            return guessed.lower()
    return None


def _read_json_schema_id(assets, ref, meta):
    if assets is None or not ref or _effective_media_type(meta) != "application/json":
        return None
    if isinstance(meta.get("bytes"), int) and meta["bytes"] > 1_048_576:
        return None
    try:
        doc = assets.read_json(ref)
    except Exception:
        return None
    if isinstance(doc, dict) and isinstance(doc.get("schema"), str) and doc["schema"].strip():
        return doc["schema"].strip()
    return None


def _target_causal_cursor(conn, run_id, as_of_seq=None):
    if as_of_seq is not None:
        return int(as_of_seq)
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone():
        return None
    row = conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (run_id,)).fetchone()
    return int(row[0]) if row and row[0] is not None else None


def _run_closed_event(conn, prev_rid):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone():
        return None
    row = conn.execute(
        "SELECT MAX(event_id) FROM events WHERE run_id=? AND kind='v6.run.closed'",
        (prev_rid,),
    ).fetchone()
    if row and row[0] is not None:
        return int(row[0])
    row2 = conn.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (prev_rid,)).fetchone()
    return int(row2[0]) if row2 and row2[0] is not None else None


def _slug(text: str, fallback: str = "recipe") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", str(text or "").strip().lower()).strip(".-_")
    if not cleaned or not re.match(r"[A-Za-z0-9]", cleaned):
        cleaned = fallback + ("-" + cleaned if cleaned else "")
    return cleaned[:48].rstrip(".-_") or fallback


def _card(reference, digest, definition):
    unknown_curation = [k for k in ("id_alignment", "missing_values", "units") if not definition.get(k)]
    return {**({"schema": recipe_stages.SCHEMA} if definition["schema"] == recipe_stages.SCHEMA else {}),
            "kind": "recipe", "reference": reference, "digest": digest, "title": definition["title"],
            "id_alignment": definition.get("id_alignment") or "unknown",
            "missing_values": definition.get("missing_values") or "unknown",
            "units": definition.get("units") or "unknown",
            **({"unknown_curation_fields": unknown_curation} if unknown_curation else {}),
            "inputs": definition["inputs"], "methods": {s["slot"]: s["capability"] for s in definition["steps"]},
            "method_pins": {s["capability"]: s["method_digest"] for s in definition["steps"]},
            "outputs": {s["slot"]: s["outputs"] for s in definition["steps"]},
            **{key: definition[key] for key in ("decision_point", "calibration", "provider_pins", "macro", *recipe_stages.FIELDS) if key in definition}}


def cards(conn):
    return [_card(ref, digest, json.loads(doc)) for ref, digest, doc in
            conn.execute(f"SELECT reference,digest,definition_json FROM {recipe_archive.RECORDS} ORDER BY reference")]


def _resolve_unique_producer(nid, ref, declared_deps, produced_map, *, allowed_nodes=None):
    """Select the single unambiguous producer of `ref` for consumer `nid` using explicit `depends_on`."""
    upstream = [
        item
        for item in produced_map.get(ref, ())
        if (item[0] if isinstance(item, tuple) else item) != nid
        and (allowed_nodes is None or (item[0] if isinstance(item, tuple) else item) in allowed_nodes)
    ]
    if not upstream:
        return None, False
    dep_set = set(declared_deps or ())
    candidates = [
        item
        for item in upstream
        if (item[0] if isinstance(item, tuple) else item) in dep_set
    ] or upstream
    if len(candidates) != 1:
        return None, True
    return candidates[0], False


def prepare(conn, run_id, arguments, *, _candidate_mode: bool = False):
    if not isinstance(arguments, dict):
        raise SchemaInvalid("Recipe arguments must be an object", details={"field": "recipe", "reason": "invalid_parameter"})
    title = arguments.get("title")
    if not isinstance(title, str) or not title.strip():
        raise SchemaInvalid("A reusable recipe needs title", details={"field": "title", "reason": "invalid_parameter"})
    explicit_id = _name(arguments["recipe_id"]) if arguments.get("recipe_id") is not None else None
    explicit_ver = _name(arguments["version"]) if arguments.get("version") is not None else None
    slots = _mapping(arguments["nodes"], "slot", "node_id")
    macro = "macro" in arguments
    if macro and ("calibration" in arguments or "decision_point" in arguments):
        raise SchemaInvalid("A macro decision uses its named join and fresh upstream evidence")
    if not slots and not macro:
        raise SchemaInvalid("Select at least one completed analytical node")
    bindings = _mapping(arguments["inputs"], "name", "artifact_ref")
    external = {ref: slot for slot, ref in bindings.items()}
    node_slots = {nid: slot for slot, nid in slots.items()}
    portable_natures = {"analysis", "observed", "model_prediction"}
    staged = any(field in arguments for field in recipe_stages.FIELDS)
    enriched = staged or macro or "decision_point" in arguments or "calibration" in arguments
    proofs = {}
    for slot, nid in slots.items():
        node = v6_jobs._node(conn, run_id, nid)
        if not node or node["status"] not in ("SUCCEEDED", "REUSED"):
            raise SchemaInvalid(f"Recipe step {slot} needs a completed Job on this Goal")
        spec = json.loads(node["spec_json"])
        if spec.get("evidence_gate"):
            staged = enriched = True
        if set(spec["depends_on"]) - node_slots.keys():
            raise SchemaInvalid("Include the whole dependency or save a subgraph without an external condition")
        proof = manifest.read_manifest(conn, node["job_id"])
        v6_jobs.confirmed_result_identity(conn, nid, proof)
        decls = proof["admission"].get("output_declarations") or []
        scientific = {d["name"] for d in decls if d.get("nature") in portable_natures}
        if not scientific or any(d.get("nature") and d["nature"] not in portable_natures for d in decls):
            raise SchemaInvalid("Recipes require outputs declared as analysis, observed or model_prediction")
        enriched |= any(d.get("nature") == "model_prediction" for d in decls)
        inventory = v62_outputs.recorded_outputs(conn, run_id, node["job_id"], record=proof, check_publications=True)[0]
        # License/notice files stay in every Job's manifest. They are not
        # scientific evidence and cannot be a recipe's decision or data port.
        outputs = [out for out in inventory if out["declaration_name"] in scientific]
        if not outputs:
            raise SchemaInvalid("The selected Job produced no declared scientific output")
        proofs[nid] = (spec, node, proof, outputs)

    # A Lead may have inspected the producer before opening the consumer. This
    # ordinary path names the published artifact directly in the consumer Job.
    # Restore that data edge when both Jobs form part of a portable recipe.
    produced = {}
    for producer_id, (_, _, _, inventory) in proofs.items():
        for output in inventory:
            produced.setdefault(output["artifact_ref"], []).append((producer_id, output["output_name"]))
    steps, sources, required, provider_pins = [], {}, {}, {}
    # Jobs without a scope revision used the immutable opening catalogue. Later
    # revisions carry the exact provider in the Job admission itself.
    initial = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()[0])
    opening = {m["capability_version"]: m for m in initial["inputs"]["capability_catalog"]}
    assets = ArtifactService(conn)
    for slot, nid in sorted(slots.items()):
        spec, node, proof, outputs = proofs[nid]
        pinned = proof["admission"]["capability"]
        view = registry.candidate(conn, spec["capability"])
        if view["manifest_sha256"] != pinned["sha256"]:
            raise SchemaInvalid("The installed method differs from the one used in the source Job")
        portable = shipped.portable_digest(view["bundle"])
        source_grant = (
            proof["admission"].get("goal_capability")
            or proof["admission"].get("module_capability")
            or opening.get(spec["capability"])
        )
        if source_grant is None:
            raise SchemaInvalid("The source Job has no frozen method grant")
        provider_pins[spec["capability"]] = provider_pin(source_grant)
        from ..capabilities import contract as capability_contract
        mc = capability_contract.compile_contract(view["manifest"], capability_version=spec["capability"])
        out_ots = {o.name: o.object_type for o in mc.outputs if o.object_type}
        spec_edges = capability_contract.spec_input_edges(spec, contract=mc)
        selected = []
        dependencies = {node_slots[dep] for dep in spec["depends_on"]}
        for edge in spec_edges:
            ref = edge.ref
            if ref in node_slots:
                _, producer, _, inventory = proofs[ref]
                name = edge.output
                if name is None:
                    matches = [row for row in inventory if row["artifact_ref"] == producer["result_ref"]]
                    if len(matches) != 1:
                        raise SchemaInvalid("Cannot resolve the historical primary result to one named output")
                    name = matches[0]["output_name"]
                if not any(row["output_name"] == name for row in inventory):
                    raise SchemaInvalid("Source graph used an unavailable named output")
                selected.append({"step": node_slots[ref], "output": name})
            elif ref in external:
                # Explicit external bindings ALWAYS take precedence over inferred internal producers
                # (preserving independent external control comparisons on identical artifacts).
                meta = assets.describe(ref)
                if meta["run_id"] != run_id:
                    raise ScopeDenied("Source input belongs to a different Goal")
                key = external[ref]
                entry = required.setdefault(key, {"kind": meta["kind"], "media_type": meta["media_type"]})
                inferred_mt = _effective_media_type(meta)
                if meta["media_type"] is None and inferred_mt:
                    entry["inferred_media_type"] = inferred_mt
                src_schema = _read_json_schema_id(assets, ref, meta)
                if src_schema:
                    entry["source_schema"] = src_schema
                if edge.role and not edge.role.startswith("arg_"):
                    consumers = entry.setdefault("consumers", [])
                    cons_item = {"step": slot, "capability": spec["capability"], "role": edge.role}
                    if cons_item not in consumers:
                        consumers.append(cons_item)
                slot_obj = mc.slot(edge.role)
                exp_ot = slot_obj.object_type if slot_obj is not None else (mc.grouped_inputs.item_object_type if mc.grouped_inputs else None)
                if exp_ot:
                    if "object_type" in entry and capability_contract.object_types_compatible(entry["object_type"], exp_ot) is False:
                        raise SchemaInvalid("Conflicting consumer object_type requirements on external recipe input",
                                            details={"field": f"inputs.{key}", "reason": "object_type_conflict",
                                                     "existing_object_type": entry["object_type"], "conflicting_object_type": exp_ot})
                    if meta.get("object_type") and capability_contract.object_types_compatible(exp_ot, meta["object_type"]) is False:
                        raise SchemaInvalid("Source input object_type conflicts with consuming method contract",
                                            details={"field": f"inputs.{key}", "reason": "object_type_conflict",
                                                     "expected_object_type": exp_ot, "actual_object_type": meta["object_type"]})
                    entry["object_type"] = exp_ot
                selected.append({"input": key})
            elif edge.origin in ("authorized_lookup", "sibling_job_output"):
                selected.append({"authorized_lookup": edge.role})
            else:
                producer, ambiguous = _resolve_unique_producer(nid, ref, spec["depends_on"], produced)
                if ambiguous:
                    raise SchemaInvalid(
                        "A shared historical output needs an unambiguous producing dependency",
                        details={"field": "nodes", "reason": "ambiguous_recipe_producer"},
                    )
                if producer is not None:
                    producer_id, name = producer
                    dependencies.add(node_slots[producer_id])
                    selected.append({"step": node_slots[producer_id], "output": name})
                else:
                    raise SchemaInvalid(
                        "Name each external input of the selected subgraph",
                        details={"field": "inputs", "reason": "unnamed_external_input"},
                    )
        if any(row["nature"] not in portable_natures for row in outputs):
            raise SchemaInvalid("Cannot register a recipe with unverified scientific output provenance")
        steps.append({"slot": slot, "capability": spec["capability"], "method_digest": portable,
                      "inputs": selected, "outputs": sorted(
                          ({"name": row["output_name"], "kind": row["kind"],
                            **({"object_type": out_ots[row["output_name"]]} if row["output_name"] in out_ots else {}),
                            **({"nature": row["nature"], "source_roles": [i["role"] for i in row["source_inputs"]]}
                               if enriched else {})} for row in outputs),
                          key=lambda o: o["name"]),
                      "depends_on": sorted(dependencies),
                      "parameters": spec["parameters"], "question": (
                          f"Apply {spec['capability']} to the named inputs of this Goal."
                          if (enriched or _candidate_mode) else spec["question"])})
        # Preserve the compact role order and non-explicit edge origins of a named call
        # (including grouped {inputs.json} roles and default_from provenance).
        roles = (
            [e.role for e in spec_edges]
            if (spec.get("input_edges") or spec.get("input_role_order"))
            else None
        )
        if roles and len(roles) == len(selected):
            steps[-1]["input_role_order"] = roles
            if any(e.origin != "explicit" for e in spec_edges):
                steps[-1]["input_edge_origins"] = [e.origin for e in spec_edges]
        if gate := spec.get("evidence_gate"):
            steps[-1]["evidence_gate"] = recipe_stages.capture_gate(gate, proofs, node_slots, external)
        sources[slot] = {
            "node_id": nid, "job_id": node["job_id"], "completion_sha256": proof["manifest_hash"],
            "source_question": spec["question"],
        }
    if macro:
        from . import v6_macro_recipes
        strategy, macro_proof = v6_macro_recipes.capture(conn, run_id, arguments, node_slots, external, produced, required)
    if required.keys() != bindings.keys():
        raise SchemaInvalid("The named inputs must match exactly the external inputs of the subgraph",
                            details={"field": "inputs", "reason": "input_contract_mismatch"})
    definition = {"schema": "gx.research-recipe/1", "inputs": required, "steps": steps}
    if enriched:
        definition["schema"] = "gx.research-recipe/2"
    if macro:
        definition.update(schema="gx.research-recipe/3", macro=strategy)
        sources = {"steps": sources, "macro": macro_proof}
    by_slot = {step["slot"]: step for step in steps}
    if point := arguments.get("decision_point"):
        step = by_slot.get(point["step"])
        if not step or point["output"] not in {out["name"] for out in step["outputs"]}:
            raise SchemaInvalid("A recipe decision needs a named scientific output of one selected step")
        definition["decision_point"] = {**point, "role": "run_lead", "event": "job_settled"}
    if calibration := arguments.get("calibration"):
        slot = calibration["step"]
        step = by_slot.get(slot)
        if (not step or len(steps) < 2 or step["depends_on"] or (point and point["step"] == slot)
                or any(src.get("step") == slot for other in steps for src in other["inputs"])):
            raise SchemaInvalid("Select an independent calibration step whose output is not a science input or decision trigger")
        definition["calibration"] = calibration
    definition["title"] = title
    for key in ("units", "id_alignment", "missing_values"):
        if key in arguments and arguments[key] is not None:
            if not isinstance(arguments[key], str) or not arguments[key].strip():
                raise SchemaInvalid(f"Recipe {key} must be nonempty text when supplied",
                                    details={"field": key, "reason": "invalid_parameter"})
            definition[key] = arguments[key]
    explicit_ref = f"{explicit_id}@{explicit_ver}" if (explicit_id is not None and explicit_ver is not None) else None
    previous = (
        conn.execute(f"SELECT definition_json FROM {recipe_archive.RECORDS} WHERE reference=?", (explicit_ref,)).fetchone()
        if explicit_ref is not None else None
    )
    descendants: set[str] = set()
    if staged:
        recipe_stages.require_current(conn, run_id)
        effective_pins = provider_pins if (not previous or "provider_pins" in json.loads(previous[0])) else {}
        recipe_stages.capture(
            conn, definition, arguments, bindings, sources,
            provider_pins=effective_pins,
            ancestors={explicit_ref} if explicit_ref is not None else set(),
            descendants=descendants,
        )
    # Deterministically derive reference/version when omitted (content-addressed, retry-stable, no run/time leakage).
    if explicit_ref is None:
        content_hash = ids.sha256_of_obj({**definition, "provider_pins": provider_pins})
        rid_part = explicit_id or f"{_slug(title)}-{content_hash[:8]}"
        ver_part = explicit_ver or f"v-{content_hash[:8]}"
        reference = f"{rid_part}@{ver_part}"
        previous = conn.execute(f"SELECT definition_json FROM {recipe_archive.RECORDS} WHERE reference=?", (reference,)).fetchone()
    else:
        reference = explicit_ref
    if reference in descendants:
        raise SchemaInvalid("Nested recipe references must be acyclic")
    definition["reference"] = reference
    if not previous or "provider_pins" in json.loads(previous[0]):
        definition["provider_pins"] = provider_pins
    return definition, sources


def publish(conn, run_id, definition, sources):
    reference = definition["reference"]
    digest = ids.sha256_of_obj(definition)
    with store.transaction(conn, transaction_owner="ScientificLead", operation="save_recipe", run_id=run_id):
        present = recipe_archive.record(conn, reference)
        if present and present["digest"] != digest:
            raise VersionImmutable(f"Recipe {reference} already identifies another definition")
        if not present:
            conn.execute("INSERT INTO v6_saved_recipes VALUES(?,?,?,?,?)",
                         (reference, digest, ids.canonical_json(definition), run_id, ids.canonical_json(sources)))
    return _card(reference, digest, definition)


def save(conn, run_id, arguments):
    return publish(conn, run_id, *prepare(conn, run_id, arguments))


ADOPTED_RECIPE_ARTIFACT_KIND = "adopted_recipe_definition"


def _read_adopted_definition(conn, marker, *, historical_run_id=None):
    """Read and integrity-check a run-pinned immutable adopted recipe definition artifact.

    Never checks live catalog authorization and NEVER falls back to `recipe_archive.RECORDS`
    when a pinned `definition_artifact_ref` is missing, corrupt, or mismatched.
    """
    art_ref = marker.get("definition_artifact_ref")
    if not isinstance(art_ref, str) or not art_ref:
        raise SchemaInvalid(
            "Pinned adopted recipe definition_artifact_ref must be a nonempty artifact reference",
            details={"reason": "adopted_recipe_artifact_invalid_ref", "artifact_ref": art_ref},
        )
    row = conn.execute(
        "SELECT artifact_ref, run_id, kind, origin, sha256 FROM artifacts WHERE artifact_ref=?",
        (art_ref,),
    ).fetchone()
    if row is None:
        raise SchemaInvalid(
            f"Pinned adopted recipe definition artifact is missing: {art_ref}",
            details={"reason": "adopted_recipe_artifact_missing", "artifact_ref": art_ref},
        )
    if historical_run_id is not None and row["run_id"] != historical_run_id:
        raise SchemaInvalid(
            "Pinned adopted recipe definition artifact belongs to a different Run",
            details={"reason": "adopted_recipe_artifact_wrong_run", "artifact_ref": art_ref},
        )
    if row["origin"] != "BACKEND" or row["kind"] != ADOPTED_RECIPE_ARTIFACT_KIND:
        raise SchemaInvalid(
            "Pinned adopted recipe definition artifact has invalid provenance or kind",
            details={
                "reason": "adopted_recipe_artifact_invalid_origin",
                "artifact_ref": art_ref,
                "origin": row["origin"],
                "kind": row["kind"],
            },
        )
    expected_digest = str(marker.get("digest") or "")
    try:
        raw = ArtifactService(conn).read_bytes(art_ref, expected_sha256=expected_digest or None)
        definition = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise SchemaInvalid(
            f"Pinned adopted recipe definition artifact could not be read or failed integrity check: {exc}",
            details={"reason": "adopted_recipe_artifact_corrupt", "artifact_ref": art_ref},
        ) from exc
    if not isinstance(definition, dict):
        raise SchemaInvalid(
            "Pinned adopted recipe definition artifact is not a JSON object",
            details={"reason": "adopted_recipe_artifact_corrupt", "artifact_ref": art_ref},
        )
    actual_digest = ids.sha256_of_obj(definition)
    if actual_digest != expected_digest or definition.get("reference") != marker.get("recipe"):
        raise SchemaInvalid(
            "Pinned adopted recipe definition artifact does not match marker identity or digest",
            details={
                "reason": "adopted_recipe_artifact_mismatch",
                "artifact_ref": art_ref,
                "expected_digest": expected_digest,
                "actual_digest": actual_digest,
            },
        )
    return definition


def decision_for(conn, spec, *, run_id=None, with_material_history=False, with_definition=False,
                 pending_bindings=None, candidate_definitions=None, historical_run_id=None):
    marker = spec["recipe_decision"]
    if "definition_artifact_ref" in marker and run_id is None:
        # Pinned historical binding: presence of key fails closed (empty/non-str NEVER falls back).
        definition = _read_adopted_definition(conn, marker, historical_run_id=historical_run_id)
    else:
        row = conn.execute(f"SELECT definition_json FROM {recipe_archive.RECORDS} WHERE reference=? AND digest=?",
                           (marker["recipe"], marker["digest"])).fetchone()
        if row is not None:
            definition = json.loads(row[0])
        elif isinstance(candidate_definitions, dict) and (marker["recipe"], marker["digest"]) in candidate_definitions:
            definition = candidate_definitions[(marker["recipe"], marker["digest"])]
        else:
            definition = {}
    point = definition.get("decision_point")
    step = next((s for s in definition.get("steps", ()) if s["slot"] == marker["step"]), None)
    staged = definition.get("schema") == recipe_stages.SCHEMA
    if staged:
        point = next((p for p in definition.get("decision_points", ()) if p["step"] == marker["step"]), None)
    macro = definition.get("macro")
    if (not step or step["capability"] != spec["capability"]
            or (not macro and not staged and (not point or point["step"] != marker["step"]))):
        raise SchemaInvalid("The recipe decision must reference its saved method and evidence step")
    if run_id is not None:
        from . import harness_policy
        if staged:
            recipe_stages.require_current(conn, run_id)
        if macro and not harness_policy.active(conn, run_id):
            raise ScopeDenied("This archived Goal has no macro research policy")
        cap = spec["capability"]
        grant = next((g for g in goal_plugins.catalog(conn, run_id) if g["capability_version"] == cap), None)
        if grant is None and isinstance(pending_bindings, dict) and isinstance(pending_bindings.get(cap), dict):
            desc = pending_bindings[cap].get("descriptor")
            if isinstance(desc, dict) and desc.get("capability_version") == cap:
                grant = desc
        grant = grant or {}
        if grant.get("portable_sha256") != step["method_digest"] or (
                cap in definition.get("provider_pins", {})
                and not provider_pin_matches(
                    provider_pin(grant), definition["provider_pins"][cap], allow_selectable=False
                )):
            raise ScopeDenied("The recipe decision's method or provider differs from the saved procedure")
        if step["parameters"] != spec.get("parameters", {}):
            raise SchemaInvalid("The recipe decision's method parameters differ from the saved procedure")
    if (with_material_history and point and (evaluation := definition.get("evaluation"))
            and evaluation["step"] == step["slot"]):
        index = step["inputs"].index({"input":evaluation["holdout_input"]})
        point = dict(point, evaluation_material=recipe_stages.evaluation_material(conn, definition, spec["inputs"][index]))
    return (point, definition) if with_definition else point


def settled_decision(conn, run_id, node, spec):
    point = decision_for(conn, spec, historical_run_id=run_id, with_material_history=True)
    if point is None:
        return None  # A macro watches its joined evidence at the registered decision point.
    if "evaluation_material" in point and (grade := recipe_holdout.admitted(conn, node["node_id"])):
        point = dict(point, evaluation_classification=grade["classification"], evaluation_reasons=grade["reasons"])
    outputs = v62_outputs.published_outputs(conn, run_id, node["job_id"]) if node["result_ref"] else []
    evidence = next((out for out in outputs if out["output_name"] == point["output"]), None)
    if evidence:
        state = "read_and_decide"
        # A later accepted Lead decision handles this point when its own frozen
        # brief contained this node and it cited this particular new artifact.
        handled = conn.execute("""SELECT 1 FROM v6_decisions d JOIN research_contexts c USING(context_ref)
            JOIN json_each(c.snapshot_json,'$.recipe_decisions') p
            JOIN json_each(d.request_json,'$.decision.evidence_refs') e
            WHERE d.run_id=? AND json_extract(p.value,'$.node_id')=? AND e.value=? LIMIT 1""",
            (run_id, node["node_id"], evidence["artifact_ref"])).fetchone()
        if handled:
            return None
    else:
        state = "missing_named_output" if node["result_ref"] else "job_" + node["status"].lower()
    return {**spec["recipe_decision"], **point, "job_id": node["job_id"], "node_id": node["node_id"],
            "state": state, "evidence": evidence}


def _calibration_match(conn, run_id, step, bindings, source):
    cap = step["capability"]
    method = registry.candidate(conn, cap)
    proof = manifest.read_manifest(conn, source["job_id"])
    if proof["manifest_hash"] != source["completion_sha256"]:
        return False
    v6_jobs.confirmed_result_identity(conn, source["node_id"], proof)
    if (manifest.runtime_dependency_conflict(proof["admission"], proof["completion"]) is not None
            or not manifest.runtime_dependencies_verified_for_reuse(conn, source["job_id"], record=proof)):
        return False
    if method["manifest"].get("weights"):
        return False  # A model Job is a new measurement unless its full calibration environment can be compared.
    if any("authorized_lookup" in port or "input" not in port for port in step["inputs"]):
        return False  # Symbolic authorized_lookup slots must re-resolve on target (run_on_target).
    original = json.loads(conn.execute("SELECT identity_json FROM v6_job_attempts WHERE node_id=?",
                                       (source["node_id"],)).fetchone()[0])
    original.pop("independent_node", None)
    if original.get("version") == 2:
        allowed = {r[0] for r in conn.execute("""SELECT json_extract(f.value,'$.artifact_ref') FROM runs r,
                   json_each(r.inputs_json,'$.files') f WHERE r.run_id=?""", (run_id,))}
        if {bindings[port["input"]] for port in step["inputs"]} - allowed:
            return False
        if ("private_branch" in original or original["program_sha256"] is None
                or any(rule["mode"] == "unknown" for rule in original["randomness"])):
            return False
        # Public inter-Run calibration explicitly rebinds target ports and verifies the original bytes below.
        if "public_inputs" not in original:
            return False
        original.pop("public_inputs")
    if shipped.portable_digest(method["bundle"]) != step["method_digest"]:
        return False
    for part in ("entry_script", "parser"):
        if script := method["bundle"].get(part):
            capabilities.script_path(script)
    assets = ArtifactService(conn)
    entries = []
    refs = [bindings[port["input"]] for port in step["inputs"]]
    cal_edges = None
    if step.get("input_role_order") and step.get("input_edge_origins"):
        cal_edges = [
            {"role": r, "ref": ref, "seq": i, "origin": orig}
            for i, (r, ref, orig) in enumerate(zip(step["input_role_order"], refs, step["input_edge_origins"], strict=True))
        ]
    try:
        inputs, params = v6_jobs.bind_inputs(conn, run_id, cap, method, refs, step["parameters"], writable=False,
                                             input_role_order=step.get("input_role_order"),
                                             input_edges=cal_edges)
    except ScopeDenied:
        # A binder that must publish a derived input can materialize it in a fresh Job.
        return False
    for role, ref in inputs.items():
        verified = assets.verify(ref)
        if not verified["ok"]:
            raise SchemaInvalid("Target calibration input differs from its published bytes")
        entries.append({"role": role, "sha256": verified["observed_sha256"]})
    # Contract errors must propagate, including ScopeDenied from the hook.
    contract = goal_plugins.declared_contract(goal_plugins.method(conn, run_id, cap), cap)
    identity = v6_jobs.method_identity(conn, run_id, cap, method, entries, params, science_contract=contract)
    if identity != original or identity.get("required_data_sha256", {}) is None:
        return False
    return all(assets.verify(output["artifact_ref"])["ok"] for output in proof["completion"]["outputs"])


def _compatible_slot_meta(item, expected, *, assets=None, ref=None, is_derived=False):
    """Verify target artifact format/media, GX envelope & three-state object_type compatibility."""
    item_mt = _effective_media_type(item)
    expected_mt = _effective_media_type(expected)
    if expected_mt is not None:
        if item_mt != expected_mt:
            return False, None
    elif item.get("media_type") != expected.get("media_type"):
        # Legacy saved recipe had media_type=None and no inferred_media_type; require raw media_type match.
        return False, None
    ot_note = None
    if isinstance(expected, dict) and expected.get("object_type"):
        from ..capabilities import contract as capability_contract
        compat = capability_contract.object_types_compatible(expected["object_type"], item.get("object_type"))
        if compat is False:
            return False, "object_type_mismatch"
        if compat is True and is_derived:
            ot_note = "object_type_self_declared_unverified"
        elif compat is None:
            ot_note = "object_type_unverified"
    target_schema = _read_json_schema_id(assets, ref, item) if item_mt == "application/json" else None
    source_schema = expected.get("source_schema") if isinstance(expected, dict) else None
    if target_schema and target_schema.startswith(_GX_CONTROL_SCHEMA_PREFIXES) and source_schema != target_schema:
        return False, "gx_control_document_mismatch"
    if source_schema and target_schema and source_schema != target_schema:
        return False, "schema_mismatch"
    if item["kind"] == expected["kind"]:
        return True, ot_note
    if (
        item_mt == "application/json"
        and expected_mt == "application/json"
        and item["kind"] in _JSON_DATA_KINDS
        and expected["kind"] in _JSON_DATA_KINDS
    ):
        kind_note = f"compatible_json_kind:{expected['kind']}->{item['kind']}"
        return True, f"{kind_note};{ot_note}" if ot_note else kind_note
    return False, None


CANDIDATE_PROJECTION_VERSION = "gx.recipe_candidates/2"


def visible_candidates(
    conn,
    run_id,
    *,
    as_of_seq: int | None = None,
    limit: int | None = None,
    target_reference: str | None = None,
    target_digest: str | None = None,
):
    """On-demand projection of portable completed subgraphs from authorized CLOSED prior runs of the same project.

    Never auto-publishes, never leaks prior-run conclusions or raw materials, never exposes runs outside
    the current project's authorization scope, and strictly enforces causal ordering (source run closed
    at or before the target task's snapshot cursor). Scans eligible closed runs until `limit` candidates
    are collected (or the exact `target_reference` is resolved) instead of truncating by run count upfront.
    """
    from . import harness_policy
    if conn is None or not run_id or not harness_policy.active(conn, run_id):
        return []
    cur_run = conn.execute("SELECT project_ref, created_at FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if not cur_run or not cur_run["project_ref"]:
        return []
    proj_ref = cur_run["project_ref"]
    target_cursor = _target_causal_cursor(conn, run_id, as_of_seq=as_of_seq)
    saved_digests = {
        r[0] for r in conn.execute(f"SELECT digest FROM {recipe_archive.RECORDS}").fetchall()
    }
    prior_runs = conn.execute(
        """SELECT r.run_id, r.inputs_json, r.updated_at
           FROM runs r JOIN v6_goals g ON g.run_id=r.run_id
           WHERE r.project_ref=? AND r.run_id!=? AND g.status='CLOSED'
           ORDER BY r.rowid DESC""",
        (proj_ref, run_id),
    ).fetchall()
    if not prior_runs:
        return []
    from ..capabilities import contract as capability_contract
    seen_digests = set(saved_digests)
    candidates = []
    for prow in prior_runs:
        prev_rid = prow["run_id"]
        if target_cursor is not None:
            close_ev = _run_closed_event(conn, prev_rid)
            if close_ev is not None:
                if close_ev > target_cursor:
                    continue
            elif prow["updated_at"] and cur_run["created_at"] and prow["updated_at"] > cur_run["created_at"]:
                continue
        try:
            p_inputs = json.loads(prow["inputs_json"] or "{}").get("inputs") or {}
        except Exception:
            continue
        if p_inputs.get("historical_replay"):
            continue
        mod_branches = {
            r[0] for r in conn.execute(
                "SELECT branch_id FROM v62_modules WHERE run_id=? AND branch_id IS NOT NULL", (prev_rid,)
            ).fetchall()
        } if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v62_modules'").fetchone() else set()
        node_rows = conn.execute(
            "SELECT node_id, branch_id, status, job_id, result_ref, spec_json FROM v6_nodes "
            "WHERE run_id=? AND status IN ('SUCCEEDED','REUSED') AND job_id IS NOT NULL ORDER BY rowid",
            (prev_rid,),
        ).fetchall()
        eligible_nodes = [r for r in node_rows if r["branch_id"] not in mod_branches]
        if not eligible_nodes:
            continue
        # Map produced artifacts -> producer node_id to identify connected subgraphs cleanly.
        produced_by = {}
        node_specs = {}
        for nr in eligible_nodes:
            try:
                sp = json.loads(nr["spec_json"] or "{}")
                proof = manifest.read_manifest(conn, nr["job_id"])
                inv = v62_outputs.recorded_outputs(conn, prev_rid, nr["job_id"], record=proof, check_publications=True)[0]
            except Exception:
                continue
            node_specs[nr["node_id"]] = (nr, sp, inv)
            for out in inv:
                produced_by.setdefault(out["artifact_ref"], []).append(nr["node_id"])
        if not node_specs:
            continue
        # Resolve directed data/dependency edges once using the shared unique-producer rule so
        # connected grouping, topological ordering, and prepare() agree on shared/REUSED artifacts.
        resolved_deps = {nid: set() for nid in node_specs}
        adj = {nid: set() for nid in node_specs}
        for nid, (_, sp, _) in node_specs.items():
            declared_deps = sp.get("depends_on") or ()
            for dep in declared_deps:
                if dep in node_specs and dep != nid:
                    resolved_deps[nid].add(dep)
                    adj[nid].add(dep)
                    adj[dep].add(nid)
            for edge in capability_contract.spec_input_edges(sp):
                if edge.ref in node_specs and edge.ref != nid:
                    resolved_deps[nid].add(edge.ref)
                    adj[nid].add(edge.ref)
                    adj[edge.ref].add(nid)
                else:
                    prod, ambiguous = _resolve_unique_producer(
                        nid, edge.ref, declared_deps, produced_by, allowed_nodes=node_specs
                    )
                    if prod is not None:
                        resolved_deps[nid].add(prod)
                        adj[nid].add(prod)
                        adj[prod].add(nid)
                    elif ambiguous:
                        for cand_prod in produced_by.get(edge.ref, ()):
                            if cand_prod != nid and cand_prod in node_specs:
                                adj[nid].add(cand_prod)
                                adj[cand_prod].add(nid)
        visited = set()
        for start_nid in list(node_specs):
            if start_nid in visited:
                continue
            comp, stack = [], [start_nid]
            while stack:
                cur = stack.pop()
                if cur in visited:
                    continue
                visited.add(cur)
                comp.append(cur)
                stack.extend(adj[cur] - visited)
            comp_set = set(comp)
            # Only consider components whose declared dependencies are self-contained.
            if any(set(node_specs[nid][1].get("depends_on") or ()) - comp_set for nid in comp):
                continue
            comp_produced = {
                out["artifact_ref"]
                for nid in comp
                for out in node_specs[nid][2]
            }
            # Order component steps topologically using the already-resolved unique producer edges
            # (re-checked within comp_set) so shared/REUSED outputs never form false cycles.
            deps_map = {nid: set() for nid in comp}
            children_map = {nid: set() for nid in comp}
            for nid in comp:
                for dep in resolved_deps[nid]:
                    if dep in comp_set and dep != nid:
                        deps_map[nid].add(dep)
                        children_map[dep].add(nid)
            indeg = {nid: len(deps_map[nid]) for nid in comp}
            tie_key = lambda nid: (str(node_specs[nid][1].get("capability") or ""), nid)
            ready = sorted((nid for nid in comp if indeg[nid] == 0), key=tie_key)
            ordered_comp = []
            while ready:
                cur = ready.pop(0)
                ordered_comp.append(cur)
                for ch in children_map[cur]:
                    indeg[ch] -= 1
                    if indeg[ch] == 0:
                        ready.append(ch)
                        ready.sort(key=tie_key)
            if len(ordered_comp) < len(comp):
                ordered_comp.extend(sorted((nid for nid in comp if nid not in set(ordered_comp)), key=tie_key))
            comp = ordered_comp
            nodes_arg = []
            used_slots = set()
            ext_bindings = {}
            used_names = set()
            for idx_c, nid in enumerate(comp):
                sp = node_specs[nid][1]
                base_slot = _slug(sp["capability"].split("@")[0], f"step{idx_c + 1}")
                slot = base_slot
                n_s = 2
                while slot in used_slots:
                    slot = f"{base_slot}-{n_s}"
                    n_s += 1
                used_slots.add(slot)
                nodes_arg.append({"slot": slot, "node_id": nid})
                try:
                    cview = registry.candidate(conn, sp["capability"])
                    cmc = capability_contract.compile_contract(cview["manifest"], capability_version=sp["capability"])
                except Exception:
                    cmc = None
                for edge in capability_contract.spec_input_edges(sp, contract=cmc):
                    if edge.origin in ("authorized_lookup", "sibling_job_output"):
                        continue
                    if edge.ref in comp_set or edge.ref in comp_produced:
                        continue
                    if edge.ref not in ext_bindings:
                        base_in = _slug(edge.role or "input", "input")
                        iname = base_in
                        n_i = 2
                        while iname in used_names:
                            iname = f"{base_in}-{n_i}"
                            n_i += 1
                        used_names.add(iname)
                        ext_bindings[edge.ref] = iname
            if not ext_bindings:
                continue
            caps_chain = " -> ".join(node_specs[nid][1]["capability"] for nid in comp)
            try:
                definition, sources = prepare(
                    conn,
                    prev_rid,
                    {
                        "title": f"Prior workflow candidate: {caps_chain}",
                        "nodes": nodes_arg,
                        "inputs": [{"name": iname, "artifact_ref": aref} for aref, iname in ext_bindings.items()],
                    },
                    _candidate_mode=True,
                )
            except Exception:
                continue
            digest = ids.sha256_of_obj(definition)
            if digest in seen_digests:
                continue
            seen_digests.add(digest)
            card = _card(definition["reference"], digest, definition)
            card["candidate_only"] = True
            card["source_run_id"] = prev_rid
            entry = {
                "card": card,
                "reference": definition["reference"],
                "digest": digest,
                "definition": definition,
                "sources": sources,
                "source_run": prev_rid,
                "imported": 0,
            }
            if target_reference is not None:
                if definition["reference"] == target_reference and (target_digest is None or digest == target_digest):
                    return [entry]
                continue
            candidates.append(entry)
            if limit is not None and len(candidates) >= limit:
                return candidates
    return candidates


def find_visible_candidate(
    conn,
    run_id,
    *,
    reference: str,
    digest: str | None = None,
    as_of_seq: int | None = None,
):
    """Resolve one exact unarchived dynamic candidate across the full authorized closed-run pool."""
    hits = visible_candidates(
        conn,
        run_id,
        as_of_seq=as_of_seq,
        limit=None,
        target_reference=reference,
        target_digest=digest,
    )
    return hits[0] if hits else None


def _preview_method_resolution(conn, run_id, cap, *, selectable_scope=None):
    """Resolve (manifest, provider, resolved_ok) for a live or authorized selectable method strictly read-only.

    Reuses `goal_plugins.method(conn, run_id, cap, module_binding=...)` without mutating DB or emitting
    selection events so both already-activated and first-use selectable methods run the exact same
    authorized `provider.validate` hook.
    """
    from ..plugins import loader
    from ..plugins.catalog import Pin

    live_rows = {row["capability_version"]: row for row in goal_plugins.catalog(conn, run_id)}
    if cap in live_rows:
        try:
            step_manifest = registry.candidate(conn, cap)["manifest"]
        except Exception:
            step_manifest = None
        try:
            return step_manifest, goal_plugins.method(conn, run_id, cap), True
        except Exception:
            return step_manifest, None, False

    choice = (selectable_scope or {}).get("selectable", {}).get(cap)
    if isinstance(choice, dict):
        provider_id = choice.get("provider")
        saved_digest = choice.get("provider_digest")
        expected_digest = choice.get("digest")
        if isinstance(provider_id, str) and "@" in provider_id:
            pid, pver = provider_id.rsplit("@", 1)
            owner = Pin(pid, pver, saved_digest) if saved_digest else (pid, pver)
            try:
                loaded = loader.bootstrap(selected=[owner])
                pkg = (
                    loaded.get(pid, pver, saved_digest)
                    if saved_digest
                    else next(
                        (p for p in loaded.plugins.values() if p.pin.id == pid and p.pin.version == pver),
                        None,
                    )
                )
            except Exception:
                pkg = None
            if pkg is not None:
                ref = goal_plugins._methods(pkg).get(cap)
                if ref is not None:
                    bundle = shipped._package_bundle(pkg, ref)
                    if not expected_digest or shipped.portable_digest(bundle) == expected_digest:
                        closure = goal_plugins.dependency_closure(loaded.plugins.values(), pkg)
                        descriptor = {
                            "capability_version": cap,
                            "plugin": goal_plugins._document(pkg.pin),
                            "provider_closure": [goal_plugins._document(p.pin) for p in closure],
                        }
                        preview_binding = {"descriptor": descriptor, "atomic_preview": True}
                        return (
                            bundle["manifest"],
                            goal_plugins.method(conn, run_id, cap, module_binding=preview_binding),
                            True,
                        )
            # Declared provider failed to load or verify: keep manifest if available for display,
            # but report resolved_ok=False so callers see method_validator_unresolved (not no_method_input_validator).
            try:
                from . import v624_operations
                step_manifest = v624_operations._manifest_for_cap(conn, cap, scope_info=selectable_scope)
            except Exception:
                step_manifest = None
            return step_manifest, None, False
        try:
            from . import v624_operations
            step_manifest = v624_operations._manifest_for_cap(conn, cap, scope_info=selectable_scope)
            return step_manifest, None, True
        except Exception:
            return None, None, False

    try:
        step_manifest = registry.candidate(conn, cap)["manifest"]
        return step_manifest, goal_plugins.method(conn, run_id, cap), True
    except Exception:
        return None, None, False


def instantiate(conn, run_id, arguments, *, visible_refs=None, as_of_seq: int | None = None):
    reference = arguments["recipe"]
    row = recipe_archive.record(conn, reference)
    candidate_entry = None
    if row is None:
        cand = find_visible_candidate(
            conn,
            run_id,
            reference=reference,
            digest=arguments.get("digest"),
            as_of_seq=as_of_seq,
        )
        if cand is not None:
            candidate_entry = cand
            row = {
                "reference": cand["reference"],
                "digest": cand["digest"],
                "definition_json": ids.canonical_json(cand["definition"]),
                "source_run": cand["source_run"],
                "sources_json": ids.canonical_json(cand["sources"]),
                "imported": 0,
            }
    if not row or arguments["digest"] != row["digest"]:
        raise SchemaInvalid("Recipe reference or digest does not match the saved workflow",
                            details={"field": "recipe", "reason": "recipe_not_found"})
    definition = json.loads(row["definition_json"])
    bindings = arguments["inputs"]
    if not isinstance(bindings, dict) or bindings.keys() != definition["inputs"].keys():
        raise SchemaInvalid("Bind every named recipe input to an artifact of this Goal",
                            details={"field": "inputs", "reason": "input_contract_mismatch"})
    assets = ArtifactService(conn)
    slot_notes = []
    described = {}
    for name, ref in bindings.items():
        if not isinstance(ref, str):
            raise SchemaInvalid(f"Recipe input {name} must be an artifact reference",
                                details={"field": f"inputs.{name}", "reason": "invalid_parameter"})
        item = assets.describe(ref)
        if item["run_id"] != run_id:
            raise ScopeDenied("A recipe must read inputs from its target Goal")
        described[name] = item
    from . import atomic_select, harness_policy, python_transform, v624_operations
    scope_info = atomic_select.scope_for_run(conn, run_id, scope="run")
    raw_grants = json.loads(conn.execute("SELECT capabilities_json FROM v6_goals WHERE run_id=?", (run_id,)).fetchone()[0])
    if scope_info is not None:
        enabled_set = scope_info["enabled"]
        grants = {ref: digest for ref, digest in raw_grants.items() if ref in enabled_set}
        target_providers = {
            g["capability_version"]: provider_pin(g)
            for g in goal_plugins.catalog(conn, run_id)
            if g["capability_version"] in enabled_set
        }
        active_opts = scope_info["selectable"] if harness_policy.active(conn, run_id) else {}
        for ref, opt in active_opts.items():
            grants.setdefault(ref, opt["digest"])
    else:
        grants = raw_grants
        target_providers = {g["capability_version"]: provider_pin(g) for g in goal_plugins.catalog(conn, run_id)}
        active_opts = {}
    selectable_scope = {"selectable": active_opts} if active_opts else None
    derived_flags = {name: python_transform.is_derived_transform(conn, run_id, ref) for name, ref in bindings.items()}
    if any(derived_flags.values()):
        for step in definition["steps"]:
            sm, _, _ = _preview_method_resolution(conn, run_id, step["capability"], selectable_scope=selectable_scope)
            if sm is None:
                continue
            sroles = (list(step["input_role_order"]) if isinstance(step.get("input_role_order"), list) and len(step["input_role_order"]) == len(step["inputs"])
                      else capabilities.ordered_input_roles(sm))
            pairs = [(sroles[i], bindings[src["input"]]) for i, src in enumerate(step["inputs"])
                     if "input" in src and i < len(sroles) and derived_flags.get(src["input"])]
            if pairs:
                v6_jobs._forbid_derived_on_prediction_ports(conn, run_id, step["capability"], sm, [r for r, _ in pairs], [x for _, x in pairs], {})
    for name, ref in bindings.items():
        item = described[name]
        ok_slot, note = _compatible_slot_meta(item, definition["inputs"][name], assets=assets, ref=ref, is_derived=derived_flags[name])
        if not ok_slot:
            exp_ot = definition["inputs"][name].get("object_type") if isinstance(definition["inputs"][name], dict) else None
            raise SchemaInvalid(
                f"Input {name} does not match the saved artifact kind, media type, or envelope schema",
                details={"field": f"inputs.{name}", "public_field": "inputs", "reason": "input_contract_mismatch",
                         **({"expected_object_type": exp_ot, "actual_object_type": item.get("object_type")} if note == "object_type_mismatch" else {})},
            )
        if note:
            slot_notes.append({"slot": name, "layer": "format", "status": "compatible", "note": note})
    staged = definition["schema"] == recipe_stages.SCHEMA
    if staged:
        recipe_stages.validate_target(conn, run_id, definition, bindings)
    resolver_ctx = {}
    unverified_provider_caps = []
    for cap, pin in definition.get("provider_pins", {}).items():
        if cap not in target_providers and cap in active_opts:
            target_providers[cap] = selectable_provider_pin(
                conn, run_id, cap, active_opts[cap], resolver_ctx=resolver_ctx
            )
        if cap not in target_providers:
            raise ScopeDenied(f"The target Goal needs the saved provider and dependencies for {cap}")
        equiv = provider_pin_equivalence(
            target_providers[cap], pin, allow_selectable=True, resolver_ctx=resolver_ctx
        )
        if equiv == "mismatch":
            raise ScopeDenied(f"The target Goal needs the saved provider and dependencies for {cap}")
        if equiv == "insufficient_evidence":
            unverified_provider_caps.append(cap)
    preview_only_closure = bool(unverified_provider_caps)
    prefix = _name(arguments["prefix"])
    branch = arguments["branch"]
    if definition["schema"] in ("gx.research-recipe/2","gx.research-recipe/3",recipe_stages.SCHEMA) and definition["steps"] and not branch.startswith("local:"):
        existing = conn.execute("SELECT 1 FROM v6_branches WHERE run_id=? AND branch_id=?",
                                (run_id, branch)).fetchone()
        if not existing:
            suggested = "local:" + (branch if _NAME.fullmatch(branch) else prefix)
            raise SchemaInvalid(
                f"No branch {branch!r} exists in this Goal. For a new branch, call gx_instantiate_recipe "
                f"again with branch {suggested!r} to receive the open_branch fields and budget. "
                "To extend an existing branch, pass its open branch_id from gx_task_context.",
                details={"field": "branch", "suggested_new_branch": suggested})
    alias = {s["slot"]: f"local:{prefix}-{s['slot']}" for s in definition["steps"]}
    calibration = definition.get("calibration")
    point = definition.get("decision_point")
    repeat = arguments.get("independent_repeat", False)
    skipped = None
    receipt = None
    steps = definition["steps"]
    if not calibration and ("calibration_scope" in arguments or "calibration_parameters" in arguments):
        raise SchemaInvalid("This recipe has no registered calibration step")
    if calibration:
        slot = calibration["step"]
        steps = [dict(step, parameters=arguments.get("calibration_parameters", step["parameters"]))
                 if step["slot"] == slot else step for step in steps]
        step = next(item for item in steps if item["slot"] == slot)
        if grants.get(step["capability"]) != step["method_digest"]:
            raise ScopeDenied("The target Goal must have the pinned calibration method")
        from ..capabilities import contract as capability_contract
        cal_manifest, _, _ = _preview_method_resolution(conn, run_id, step["capability"], selectable_scope=selectable_scope)
        if cal_manifest is not None and capability_contract.manifest_parameter_specs(cal_manifest) is not None:
            capability_contract.validate_declared_parameters(
                cal_manifest, capabilities.effective_parameters(cal_manifest, step["parameters"]),
            )
        source = json.loads(row["sources_json"])[slot]
        if (not row["imported"] and not repeat and arguments.get("calibration_scope") == calibration["scope"]
                and _calibration_match(conn, run_id, step, bindings, source)):
            skipped = slot
            receipt = {"step": slot, "status": "referenced", "source_run": row["source_run"], **source,
                       "scope": calibration["scope"]}
        else:
            receipt = {"step": slot, "status": "run_on_target", "scope": arguments.get("calibration_scope")}
    ops = []
    step_manifests = {}
    unresolved_step_caps: set[str] = set()
    producers_by_alias = {alias[s["slot"]]: s["capability"] for s in steps}
    validated_edges: set[tuple[str, str, str, str | None]] = set()
    all_consumer_edges: list[tuple[str, str, str, str | None]] = []
    edge_resolved: dict[tuple[str, str, str, str | None], bool] = {}
    slot_consumers: dict[str, list[dict]] = {}
    for s_name, s_meta in definition["inputs"].items():
        if isinstance(s_meta, dict) and isinstance(s_meta.get("consumers"), list):
            slot_consumers[s_name] = list(s_meta["consumers"])
    for step in steps:
        if step["slot"] == skipped:
            continue
        cap = step["capability"]
        if grants.get(cap) != step["method_digest"]:
            raise ScopeDenied(f"The target Goal needs the saved method {cap} at its exact release digest")
        inputs, ports = [], []
        ext_slot_by_orig_idx: dict[int, str] = {}
        for index, src in enumerate(step["inputs"]):
            if "authorized_lookup" in src:
                inputs.append(None)
            elif "input" in src:
                inputs.append(bindings[src["input"]])
                ext_slot_by_orig_idx[index] = src["input"]
            else:
                inputs.append(alias[src["step"]])
                ports.append({"index": index, "output": src["output"]})
        if any(x is None for x in inputs) and not step.get("input_role_order"):
            keep = {old: new for new, old in enumerate(i for i, v in enumerate(inputs) if v is not None)}
            inputs = [inputs[i] for i in keep]
            ports = [{"index": keep[p["index"]], "output": p["output"]} for p in ports if p["index"] in keep]
            ext_slot_by_idx = {keep[old]: sname for old, sname in ext_slot_by_orig_idx.items() if old in keep}
        else:
            ext_slot_by_idx = dict(ext_slot_by_orig_idx)
        from ..capabilities import contract as capability_contract
        step_manifest, provider, resolved_ok = _preview_method_resolution(
            conn, run_id, cap, selectable_scope=selectable_scope
        )
        if not resolved_ok or step_manifest is None:
            unresolved_step_caps.add(cap)
        step_manifests[alias[step["slot"]]] = step_manifest
        step_roles = (
            list(step["input_role_order"])
            if isinstance(step.get("input_role_order"), list) and len(step["input_role_order"]) == len(inputs)
            else (capabilities.ordered_input_roles(step_manifest) if step_manifest else [])
        )
        step_edges: list[tuple[str, str, str, str | None]] = []
        for idx_r, sname in ext_slot_by_idx.items():
            role_r = step_roles[idx_r] if idx_r < len(step_roles) else None
            edge_key = (sname, step["slot"], cap, role_r)
            step_edges.append(edge_key)
            if edge_key not in edge_resolved:
                all_consumer_edges.append(edge_key)
                edge_resolved[edge_key] = resolved_ok
            else:
                edge_resolved[edge_key] = edge_resolved[edge_key] and resolved_ok
            if role_r:
                cons_list = slot_consumers.setdefault(sname, [])
                cons_rec = {"step": step["slot"], "capability": cap, "role": role_r}
                if cons_rec not in cons_list:
                    cons_list.append(cons_rec)
        if step_manifest is not None and capability_contract.manifest_parameter_specs(step_manifest) is not None:
            capability_contract.validate_declared_parameters(
                step_manifest,
                capabilities.effective_parameters(step_manifest, step["parameters"]),
            )
        # Reuse the consuming method's existing provider.validate hook on bound external inputs
        # (both already-activated AND authorized selectable methods via read-only preview binding;
        # tracks coverage per consumer edge so one validated step never masks another unvalidated step).
        if ext_slot_by_idx and provider and provider.validate:
            val_inputs = []
            val_slot_by_idx: dict[int, str] = {}
            for orig_i, val_ref in enumerate(inputs):
                if val_ref is None:
                    continue
                if orig_i in ext_slot_by_idx:
                    val_slot_by_idx[len(val_inputs)] = ext_slot_by_idx[orig_i]
                val_inputs.append(val_ref)
            eff_params = (
                capabilities.effective_parameters(step_manifest, step["parameters"])
                if step_manifest is not None
                else step["parameters"]
            )
            ctx = v6_method_context.MethodContext(conn, run_id, val_inputs)
            try:
                v6_method_context.invoke(
                    provider.validate,
                    ctx,
                    cap,
                    val_inputs,
                    eff_params,
                    producers=producers_by_alias,
                    _gx_stage="validate",
                )
            except SchemaInvalid as exc:
                ed = dict(exc.details or {})
                mapped_slot = None
                if type(ed.get("input_index")) is int and ed["input_index"] in val_slot_by_idx:
                    mapped_slot = val_slot_by_idx[ed["input_index"]]
                elif isinstance(ed.get("role"), str):
                    for idx_r, sname in ext_slot_by_idx.items():
                        if idx_r < len(step_roles) and step_roles[idx_r] == ed["role"]:
                            mapped_slot = sname
                            break
                elif len(set(ext_slot_by_idx.values())) == 1:
                    mapped_slot = next(iter(ext_slot_by_idx.values()))
                ed["field"] = f"inputs.{mapped_slot}" if mapped_slot else "inputs"
                ed["public_field"] = "inputs"
                ed["reason"] = "input_contract_mismatch"
                ed["capability"] = cap
                ed["step"] = step["slot"]
                raise SchemaInvalid(exc.message, details=ed) from exc
            validated_edges.update(step_edges)
        step_disable_reuse = capability_contract.manifest_disable_cross_node_reuse(step_manifest)
        step_question = (
            f"Apply {cap} to the bound inputs for branch {branch} (slot {step['slot']})."
            if (definition["schema"] == "gx.research-recipe/1" and row["source_run"] != run_id)
            else step["question"]
        )
        ops.append({"op": "add_node", "node": alias[step["slot"]], "branch": branch,
                    "capability": cap, "parameters": step["parameters"], "inputs": inputs,
                    "depends_on": [alias[d] for d in step["depends_on"] if d != skipped], "question": step_question,
                    **({"independent_repeat": True} if repeat or step_disable_reuse or definition.get("evaluation",{}).get("step") == step["slot"] or (calibration and step["slot"] == calibration["step"]) else {}),
                    **({"recipe_decision": {"recipe": reference, "digest": row["digest"], "step": step["slot"]}}
                       if not preview_only_closure and (staged or definition.get("macro") or (point and point["step"] == step["slot"])) else {}),
                    **({"input_ports": ports} if ports else {})})
        if gate := step.get("evidence_gate"):
            next_graph_ver = int(
                conn.execute(
                    "SELECT COALESCE(MAX(version), 0) + 1 FROM v6_graph_versions WHERE run_id=?",
                    (run_id,),
                ).fetchone()[0]
            )
            ops[-1]["evidence_gate"] = {"producer_node": alias[gate["producer_step"]], "producer_version": next_graph_ver,
                "source_ref": bindings[gate["source_input"]], **{k:gate[k] for k in ("output_name","pointer","equals","require_lead_review","source_role")}}
    for name in bindings:
        slot_edges = [e for e in all_consumer_edges if e[0] == name]
        unvalidated = [e for e in slot_edges if e not in validated_edges]
        if not slot_edges:
            slot_notes.append({
                "slot": name,
                "layer": "method_validator",
                "status": "unknown",
                "reason": "no_method_input_validator",
                **({"consumers": slot_consumers[name]} if slot_consumers.get(name) else {}),
            })
        elif unvalidated:
            all_resolved = all(edge_resolved.get(e, False) for e in unvalidated)
            slot_notes.append({
                "slot": name,
                "layer": "method_validator",
                "status": "unknown",
                "reason": "no_method_input_validator" if all_resolved else "method_validator_unresolved",
                "consumers": [
                    {"step": e[1], "capability": e[2], **({"role": e[3]} if e[3] else {})}
                    for e in unvalidated
                ],
            })
    unknown_curation = [k for k in ("id_alignment", "missing_values", "units") if not definition.get(k)]
    answer = {"recipe": reference, "digest": row["digest"], "ops": ops,
              **({"preview_only": True, "provider_equivalence": "unverified_closure",
                  "unverified_provider_capabilities": sorted(unverified_provider_caps),
                  "note": "Closure evidence is insufficient to prove exact-environment equivalence; "
                          "preview ops omit recipe_decision pinning so you may adapt them as ordinary add_node steps."}
                 if preview_only_closure else {}),
              **({"candidate_only": True, "source_run_id": row["source_run"]} if candidate_entry is not None else {}),
              **({"unknown_curation_fields": unknown_curation} if unknown_curation else {}),
              **({"slot_compatibility_notes": slot_notes} if slot_notes else {}),
              **({"decision_point": point} if point else {}), **({"calibration": receipt} if receipt else {})}
    if definition["schema"] in ("gx.research-recipe/2","gx.research-recipe/3",recipe_stages.SCHEMA) and definition["steps"] and branch.startswith("local:"):
        from . import v6_graph
        contracts = v6_graph.decision_schema()["properties"]["ops"]["items"]["oneOf"]
        opening = next(kind for kind in contracts if kind["properties"]["op"]["const"] == "open_branch")
        minimum = Counter()
        missing_budget_caps = []
        for op in ops:
            method = step_manifests.get(op["node"])
            if method is None:
                try:
                    method = v624_operations._manifest_for_cap(conn, op["capability"], scope_info=selectable_scope)
                except Exception:
                    if not preview_only_closure:
                        raise
                    missing_budget_caps.append(op["capability"])
                    continue
            try:
                minimum.update(JobService._budget_amounts(capabilities.effective_resources(method, {})))
            except Exception:
                if not preview_only_closure:
                    raise
                missing_budget_caps.append(op["capability"])
        if missing_budget_caps:
            answer["budget_estimate_unavailable"] = True
            answer["missing_manifest_capabilities"] = sorted(set(missing_budget_caps))
        else:
            answer["submission"] = {
                "tool": "gx_decide_revision", "branch": branch,
                "instructions": "Prepend one open_branch operation to these add_node operations and fund the expanded Jobs "
                                "(narrative fields hypothesis/alternative/discriminating_observation are optional when not yet formulated).",
                "required_open_branch_fields": opening["required"], "minimum_budget_limits": dict(minimum)}
    if staged:
        answer.update({k:definition[k] for k in recipe_stages.FIELDS if k in definition})
        recipe_stages.bound_ops(conn, run_id, definition, row["digest"], arguments, answer)
        if evaluation := definition.get("evaluation"):
            evaluation_node = answer.get("bound_steps", {}).get(evaluation["step"])
            grade = recipe_holdout.admitted(conn, evaluation_node) if evaluation_node else None
            if grade is None:
                grade = recipe_holdout.assessment(conn, run_id, definition, bindings[evaluation["holdout_input"]])
            elif "material_history" not in grade:
                grade["material_history"] = recipe_stages.evaluation_material(conn, definition, bindings[evaluation["holdout_input"]])
            answer["evaluation"] = {**evaluation, **grade}
    if "macro" in definition and not preview_only_closure:
        from . import harness_policy, v6_macro_recipes
        if not harness_policy.active(conn, run_id):
            raise ScopeDenied("This archived Goal has no macro research policy")
        answer = v6_macro_recipes.expand(conn, run_id, definition, row["digest"], arguments, answer, visible_refs=visible_refs)
    # Stage and macro expansion still operate on positional edges. At the callback
    # boundary, emit ordered [{role, ref, output?}] arrays for named steps so native
    # canonical_json(sort_keys=True) NEVER reorders grouped roles and default_from edges
    # stay derived rather than turning into explicit caller inputs.
    named_meta = {
        alias[step["slot"]]: (step["input_role_order"], step.get("input_edge_origins"))
        for step in steps
        if step.get("input_role_order")
    }
    for op in answer["ops"]:
        meta = named_meta.get(op["node"])
        if meta is not None:
            roles, origins = meta
            if (not isinstance(roles, list) or len(roles) != len(op["inputs"])
                    or not all(isinstance(role, str) for role in roles) or len(set(roles)) != len(roles)):
                raise SchemaInvalid("Recipe input roles must identify each occurrence exactly once")
            port_map = {
                p["index"]: p["output"]
                for p in (op.get("input_ports") or ())
                if isinstance(p, dict) and type(p.get("index")) is int and isinstance(p.get("output"), str)
            }
            ordered_items = []
            for idx, (role, ref) in enumerate(zip(roles, op["inputs"], strict=True)):
                if isinstance(origins, list) and idx < len(origins) and (
                    str(origins[idx]).startswith("default_from:") or origins[idx] in ("authorized_lookup", "sibling_job_output")
                ):
                    continue
                if ref is None:
                    continue
                item = {"role": role, "ref": ref}
                if idx in port_map:
                    item["output"] = port_map[idx]
                ordered_items.append(item)
            op["inputs"] = ordered_items
            op.pop("input_ports", None)
    from . import workspace_objects as _ws_obj_rec
    if _ws_obj_rec.workspace_api_version(conn, run_id) >= 1:
        from . import atomic_select as _as_inst, pi_method_scope as _pms_inst, recipe_views as _rv_inst, workspace_steps as _ws_st_inst
        slot_by_alias = {node_alias: slot_name for slot_name, node_alias in alias.items()}
        op_by_slot = {
            slot_by_alias[op["node"]]: op
            for op in (answer.get("ops") or ())
            if isinstance(op, dict) and op.get("op") == "add_node" and op.get("node") in slot_by_alias
        }
        inst_scope = _as_inst.scope_for_run(conn, run_id, scope="run") or {}
        inst_disabled = set(inst_scope.get("disabled") or ()) | set(_pms_inst.pi_disabled_capabilities(conn, run_id))
        inst_pi_ceil = _pms_inst.ceiling(conn, run_id)
        inst_allowed = (set(inst_pi_ceil) | set(inst_scope.get("enabled") or ())) if inst_pi_ceil is not None else None
        inst_unavail = set(answer.get("missing_manifest_capabilities") or ()) | unresolved_step_caps
        from ..plugins import static_catalog_index as _sci_inst
        _provs_by_cv: dict[str, set[str]] = {}
        for _ar in (_sci_inst.build_index().get("active_methods") or ()):
            _acv = _ar.get("capability_version")
            _ap = _ar.get("provider")
            if isinstance(_acv, str) and isinstance(_ap, str) and _ap:
                _provs_by_cv.setdefault(_acv, set()).add(_ap)
        answer["workflow_steps_plan"] = _rv_inst.project_workspace_steps_plan(
            definition,
            row["digest"],
            reference=row["reference"],
            input_bindings=bindings,
            include_saved_parameters=True,
            instantiated_ops_by_slot=op_by_slot,
            bound_steps=answer.get("bound_steps"),
            unavailable_capabilities=inst_unavail,
            disabled_capabilities=inst_disabled,
            is_banned=inst_scope.get("is_banned"),
            allowed_capabilities=inst_allowed,
            bound_providers=_ws_st_inst.run_bound_providers(conn, run_id),
            multi_provider_caps={cv for cv, ps in _provs_by_cv.items() if len(ps) > 1},
        )
    return answer


def authorize(conn, identity, tool, args):
    from . import python_transform, v6_decisions, workspace_objects
    _, task, _, _ = v6_decisions.authority(conn, **{k: v for k, v in identity.items() if k != "call_id"})
    if task["scope"] != "run":
        raise ScopeDenied("Only the Goal Lead can publish or instantiate a workspace recipe")
    if tool == WATCH:
        return task
    ws_enabled = workspace_objects.workspace_api_version(conn, identity["run_id"]) >= 1
    ws_visible = (
        {o["artifact_ref"] for o in workspace_objects.shared_run_objects(conn, identity["run_id"], include_retracted=False)}
        if ws_enabled
        else set()
    )
    if tool == SAVE:
        visible = (python_transform.task_input_refs(conn, task) | ws_visible) if ws_enabled else set(json.loads(task["visible_refs_json"]))
        if "macro" in args:
            from . import harness_policy, v6_macro_recipes
            if not harness_policy.active(conn, identity["run_id"]):
                raise ScopeDenied("This archived Goal has no macro research policy")
            v6_macro_recipes.visible_source(conn, identity["run_id"], args, task)
        nodes = json.loads(task["snapshot_json"]).get("nodes", [])
        released = {node["node_id"] for node in nodes
                    if node.get("result_ref") and node.get("status") in ("SUCCEEDED", "REUSED")}
        if ws_enabled and workspace_objects._table_exists(conn, "workspace_steps"):
            mod_branches = (
                {
                    r[0]
                    for r in conn.execute(
                        "SELECT branch_id FROM v62_modules WHERE run_id=? AND branch_id IS NOT NULL",
                        (identity["run_id"],),
                    )
                }
                if workspace_objects._table_exists(conn, "v62_modules")
                else set()
            )
            for nr in conn.execute(
                """SELECT n.node_id, n.branch_id FROM v6_nodes n
                   JOIN workspace_steps w ON w.run_id=n.run_id AND w.node_id=n.node_id
                   WHERE n.run_id=? AND n.status IN ('SUCCEEDED','REUSED') AND n.result_ref IS NOT NULL""",
                (identity["run_id"],),
            ):
                if nr["branch_id"] not in mod_branches:
                    released.add(nr["node_id"])
        if any(row["node_id"] not in released for row in args["nodes"]):
            raise ScopeDenied("Recipe steps must be completed and visible in this Lead brief")
        refs = [row["artifact_ref"] for row in args["inputs"]]
    else:
        visible = python_transform.task_input_refs(conn, task) | ws_visible
        refs = list(args["inputs"].values())
    if any(not isinstance(ref, str) or ref not in visible for ref in refs):
        raise ScopeDenied("Recipe inputs must be visible in this Lead brief")
    if tool != SAVE:
        python_transform.require_no_retracted_transforms(conn, task["run_id"], refs, recipient=identity["thread_id"])
    return task
