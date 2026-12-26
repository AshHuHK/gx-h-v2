"""Research effort, immutable module grants and progressive discovery of local methods."""

from collections import Counter
from functools import lru_cache
import json
from pathlib import Path

from .. import config
from ..capabilities import manifest, shipped
from ..domain import ids
from ..errors import GxError, SchemaInvalid, ScopeDenied, VersionImmutable
from ..persistence import store
from ..plugins import goal, loader, static_catalog_index
from ..plugins.author_api import _copy_schema
from ..plugins.selection import _references
from . import capability_views, harness_policy, intent, v621_policy

_COMMON = ("module_id", "version", "purpose", "output", "cost_class", "focuses")
METHOD_SPEC = "v62_public_method_spec"
SKILL_SPEC = "research_knowledge_skill_card"


def _policy(spec):
    effort = spec.get("research_effort", "quick")
    if not isinstance(effort, str) or effort not in harness_policy.EFFORT_PROFILES:
        raise SchemaInvalid("research_effort must be quick, medium or deep",
                            details={"reason": "invalid_parameter", "field": "research_effort"})
    from . import v62_rounds
    profile = harness_policy.EFFORT_PROFILES[effort]
    autonomous = harness_policy.enabled(spec)
    parallel, rounds = profile.limits(autonomous=autonomous)
    overrides = spec.get("module_policy", {})
    minimums = harness_policy.MODULE_POLICY_MINIMUMS
    if not isinstance(overrides, dict) or overrides.keys() - minimums.keys():
        raise SchemaInvalid("Unknown research module policy",
                            details={"reason": "invalid_parameter", "field": "module_policy"})
    for key, value in overrides.items():
        if type(value) is not int or value < minimums[key]:
            raise SchemaInvalid(f"module_policy.{key} needs an integer >= {minimums[key]}",
                                details={"reason": "invalid_parameter", "field": "module_policy"})
    if effort == "quick" and (overrides or spec.get("research_modules")) and not autonomous:
        raise SchemaInvalid("Select medium or deep effort to delegate research modules",
                            details={"reason": "invalid_parameter", "field": "research_effort"})
    formal = (spec.get("harness_policy") == harness_policy.VERSION and profile.formal_rounds
              and not spec.get("historical_replay"))
    return {"effort": effort, "max_parallel": parallel, "max_rounds": rounds,
            **harness_policy.MODULE_POLICY_DEFAULTS, **overrides,
            **({"round_policy": v62_rounds.FORMAL_ROUNDS} if formal else {}),
            **({"explicit_round_limit": True} if autonomous and "max_rounds" in overrides else {}),
            **({"explicit_module_calls": True} if spec.get("harness_policy") == harness_policy.VERSION else {})}


def profile_outputs_from_manifest(outputs):
    """Minimal internal output facts for `_fits_profile`, independent of `metric_specs`."""
    projected = []
    for item in outputs or ():
        if not isinstance(item, dict):
            continue
        entry = {k: item[k] for k in ("name", "kind", "nature") if isinstance(item.get(k), str)}
        sources = item.get("source_roles")
        if isinstance(sources, (list, tuple)):
            roles = [r for r in sources if isinstance(r, str)]
            if roles:
                entry["source_roles"] = roles
        if entry:
            projected.append(entry)
    return projected


def card_from_bundle(bundle, pin, *, capability_version=None, metric_contract=False):
    """Single canonical method-card projection from a verified bundle dict and portable digest."""
    from ..capabilities import contract as capability_contract
    method = bundle["manifest"]
    cap = capability_version or manifest.capability_version(method)
    return _public_card({
        "capability_version": cap,
        "portable_sha256": pin,
        "applicable_domain": method.get("applicable_domain"),
        "method": method["method_card"],
        "inputs": manifest.ordered_input_roles(method),
        "outputs": capability_contract.project_manifest_outputs(method),
        "limitations": method.get("limitations"),
        **({"parameter_specs": ps} if (ps := capability_contract.project_parameter_specs(method)) is not None else {}),
        **({"parameter_defaults": dict(method["parameter_defaults"])} if method.get("parameter_defaults") else {}),
        **manifest.cost_card(method["resources"]),
    }, metric_contract=metric_contract)


def _declaration(plugin, key):
    registered = plugin.contributions.research_modules[key]
    return _copy_schema(registered, freeze=False)


def for_start(spec):
    """Freeze the discovered declaration and its exact installation closure before opening a Run."""
    autonomous = harness_policy.enabled(spec)
    settings = _policy(spec)
    branch_delegation = spec.get("branch_delegation", True)
    if type(branch_delegation) is not bool or (not autonomous and not branch_delegation and settings["effort"] == "quick"):
        raise SchemaInvalid("branch_delegation must be boolean; a restricted delegation grant needs medium or deep effort",
                            details={"reason": "invalid_parameter", "field": "branch_delegation"})
    requested = spec.get("research_modules")
    if requested is not None and (not isinstance(requested, list)
            or any(not isinstance(k, str) or k.count("@") != 1 for k in requested)
            or len(set(requested)) != len(requested)):
        raise SchemaInvalid("research_modules must list distinct module_id@version references",
                            details={"reason": "invalid_parameter", "field": "research_modules"})
    if settings["effort"] == "quick" and not settings["max_parallel"]:
        if autonomous:
            from .v62_sources import TOOL_NAMES
            return {"policy": settings, "modules": [], "source_tools": sorted(TOOL_NAMES),
                    **({"branch_delegation": False} if not branch_delegation else {})}
        return None
    if not spec.get("historical_replay"):
        settings["stagnation_policy"] = "advisory"
    from .v62_sources import TOOL_NAMES
    if not isinstance(spec.get("plugins", []), list):
        raise SchemaInvalid("plugins must be a list of exact provider id@version references",
                            details={"reason": "invalid_parameter", "field": "plugins"})
    preferred = set(_references(spec.get("plugins", [])))
    path = config.CONFIG_DIR / "workflow_packages.json"
    release = json.loads(path.read_text())
    version = v621_policy.for_start(spec)
    defaults = release.get("default_research_module_versions", {}).get(version, {})
    indexed = static_catalog_index.load_valid(config.HARNESS_ROOT, config.CONFIG_DIR, include_archived=False)
    loaded = None
    if indexed is not None:
        raw_modules = [
            ((e["module_id"], e["version"]), e["declaration"], e["plugin"], e["provider_closure"], e["declaration_sha256"])
            for e in indexed["research_modules"]
        ]
    else:
        roots = [tuple(row["path"].split("/")) for row in release["plugins"]]
        loaded = loader.bootstrap(selected=roots)
        raw_modules = [
            (key, definition, goal._document(plugin.pin), plugin.pin, None)
            for plugin in loaded.plugins.values()
            for key, definition in plugin.contributions.research_modules.items()
        ]
    candidates = {}
    for key, definition, plugin_doc, closure_or_pin, decl_sha in raw_modules:
        if definition.get("method_profiles") and version not in v621_policy.LIVE_SCIENCE:
            continue
        reference = "@".join(key)
        if requested is None and defaults.get(key[0], key[1]) != key[1]:
            continue
        if (requested is None or reference in requested) and settings["effort"] in definition["efforts"]:
            candidates.setdefault(key, []).append((definition, plugin_doc, closure_or_pin, decl_sha))
    ad_hoc = autonomous and settings["max_parallel"] > 0 and (requested is None or "ad_hoc@1" in requested)
    missing = set(requested or ()) - {"@".join(key) for key in candidates}
    if ad_hoc:
        missing.discard("ad_hoc@1")
    if missing:
        raise SchemaInvalid(f"Unavailable research module grants for {settings['effort']}: {sorted(missing)}",
                            details={"reason": "module_not_granted", "field": "research_modules"})
    modules = []
    deep = settings["effort"] == "deep"
    independent_science_access = deep and version in v621_policy.GOVERNED
    lead_source_tools = set(TOOL_NAMES) if independent_science_access or autonomous else set()
    survey = False
    for key, owners in sorted(candidates.items()):
        selected = [o for o in owners if (o[1]["id"], o[1]["version"]) in preferred] or owners
        if len(selected) != 1:
            raise SchemaInvalid(f"Select an exact provider in plugins for the research module {'@'.join(key)}",
                                details={"reason": "invalid_parameter", "field": "plugins"})
        definition, plugin_doc, closure_or_pin, decl_sha = selected[0]
        declaration = _copy_schema(definition, freeze=False)
        if deep and not independent_science_access:
            lead_source_tools.update(set(declaration["tools"]).intersection(TOOL_NAMES))
        survey |= declaration.get("catalog_access") == "public_methods"
        if isinstance(closure_or_pin, list):
            closure_docs = [dict(p) for p in closure_or_pin]
        else:
            pins = sorted(goal._load([closure_or_pin]).plugins, key=lambda p: (p.id, p.version, p.digest))
            closure_docs = [goal._document(p) for p in pins]
        modules.append({**{k: declaration[k] for k in _COMMON},
                        **({"research_roles": list(declaration["research_roles"])} if declaration.get("research_roles") else {}),
                        "plugin": dict(plugin_doc),
                        "provider_closure": closure_docs,
                        "declaration_sha256": decl_sha or ids.sha256_of_obj(declaration)})
    options = capability_views.options(spec)
    discovery = spec.get("discovery_policy") == capability_views.DISCOVERY_POLICY
    if options and not discovery:
        choices = (_choice_cards_from_index(indexed, options)
                   if indexed is not None else _choice_cards(loaded, options))
    else:
        choices = []
    public_methods = None
    if independent_science_access or survey:
        if indexed is not None and (discovery or not indexed.get("builtin_unavailable")):
            public_methods = [_copy_schema(card, freeze=False) for card in indexed["builtin_cards"]]
        else:
            public_methods = _release_method_cards(unavailable=[] if discovery else None)
    return {"policy": settings, "modules": modules,
            **({"ad_hoc_delegation": True, "ad_hoc_declaration": _ad_hoc_definition()} if ad_hoc else {}),
            **({"choices": choices} if choices else {}),
            **({"branch_delegation": False} if not branch_delegation else {}),
            **({"source_tools": sorted(lead_source_tools)} if lead_source_tools else {}),
            **({"lead_method_cards": True} if independent_science_access else {}),
            **({"public_methods": public_methods} if public_methods is not None else {})}


def _release_method_card(cap, declaration, *, harness_root=None, shipped_pins=None,
                         with_dependencies=False, with_manifest=False):
    root = harness_root or config.HARNESS_ROOT
    bundle = json.loads(declaration.read_bytes())
    if not isinstance(bundle, dict) or not isinstance(bundle.get("manifest"), dict):
        raise VersionImmutable("The public method has no declared manifest")
    for slot in ("entry_script", "parser"):
        relative = bundle.get(slot)
        if relative is not None:
            if Path(relative).is_absolute() or ".." in Path(relative).parts or not manifest.allowed_script_path(relative):
                raise VersionImmutable("The public method references a script outside the release")
            bundle[slot] = {"path": relative, "sha256": ids.sha256_of_file(root / relative)}
    pin = shipped.portable_digest(bundle)
    method = bundle["manifest"]
    if found := manifest.domain_problems(method):
        raise SchemaInvalid("; ".join(found), details={"reason": "invalid_parameter", "field": "applicable_domain"})
    expected_pin = shipped_pins.get(cap) if isinstance(shipped_pins, dict) else shipped.pin(cap)
    if expected_pin != pin or manifest.capability_version(method) != cap:
        raise VersionImmutable("The public method metadata differs from the registered release")
    card = card_from_bundle(bundle, pin, capability_version=cap, metric_contract=False)

    if with_dependencies:
        from . import catalog_facts
        card["_dependencies"] = catalog_facts.dependencies(method)
        card["_profile_outputs"] = profile_outputs_from_manifest(method["outputs"])
    if with_manifest:
        card["_manifest"] = method
    return card


def _release_method_cards_live(*, harness_root=None, config_dir=None, unavailable=None,
                               with_dependencies=False, with_manifest=False):
    """Keep each unverified method out of the public discovery index."""
    root = harness_root or config.HARNESS_ROOT
    cfg = config_dir or config.CONFIG_DIR
    shipped_path = cfg / "shipped.json"
    shipped_pins = (
        json.loads(shipped_path.read_text()).get("capabilities", {})
        if shipped_path.is_file()
        else {}
    )
    cards = []
    for cap, path in sorted(shipped.MANIFESTS.items()):
        declaration = root / path
        if not declaration.is_file():
            if unavailable is not None:
                unavailable.append(cap)
            continue
        try:
            cards.append(_release_method_card(
                cap, declaration, harness_root=root, shipped_pins=shipped_pins,
                with_dependencies=with_dependencies, with_manifest=with_manifest,
            ))
        except (GxError, ValueError, OSError, KeyError, TypeError):
            if unavailable is None:
                raise
            unavailable.append(cap)
    return cards


def _release_method_cards(*, unavailable=None, with_dependencies=False, with_manifest=False):
    return _release_method_cards_live(
        unavailable=unavailable, with_dependencies=with_dependencies, with_manifest=with_manifest
    )


def _choice_cards_from_index(indexed, options):
    """Describe PI-listed alternatives purely from the verified static catalog index (zero imports)."""
    cards = {
        row["capability_version"]: _copy_schema(row, freeze=False)
        for row in indexed["builtin_cards"]
        if row["capability_version"] in options
    }
    provider_refs = {
        f"{p['pin']['id']}@{p['pin']['version']}": p["capability_refs"]
        for p in indexed["providers"]
        if p.get("active")
    }
    for row in (*indexed["active_methods"], *indexed["archived_extra_methods"]):
        cap = row.get("capability_version")
        owner = row.get("provider")
        choice = options.get(cap)
        if not choice or not owner or owner not in provider_refs or choice.get("provider", owner) != owner:
            continue
        if provider_refs.get(owner, {}).get(cap) == cap:
            continue
        if row.get("portable_sha256") != choice["digest"]:
            continue
        cards[cap] = _public_card(row, metric_contract=False)
    return [dict(card, status="selectable") for cap, card in sorted(cards.items())
            if card["portable_sha256"] == options[cap]["digest"]]


def _choice_cards(loaded, options):
    """Describe PI-listed alternatives from verified package bytes without granting execution."""
    cards = {row["capability_version"]: row for row in _release_method_cards()
             if row["capability_version"] in options}
    for pkg in loaded.plugins.values():
        owner = pkg.pin.id + "@" + pkg.pin.version
        for cap, ref in goal._methods(pkg).items():
            choice = options.get(cap)
            if not choice or choice.get("provider", owner) != owner or ref == cap:
                continue
            bundle = shipped._package_bundle(pkg, ref)
            digest = shipped.portable_digest(bundle)
            if digest != choice["digest"]:
                continue
            cards[cap] = card_from_bundle(bundle, digest, capability_version=cap, metric_contract=False)
    return [dict(card, status="selectable") for cap, card in sorted(cards.items())
            if card["portable_sha256"] == options[cap]["digest"]]


def _public_card(row, *, metric_contract=False):
    """Project only scientific metadata. Provider paths, evaluation payloads, schemas and artifact links stay private."""
    from ..capabilities import input_domain
    method = row.get("method")
    domains = input_domain.declarations(method.get("applicable_domain") if isinstance(method, dict) else None,
                                        row.get("applicable_domain"))
    if isinstance(method, dict):
        method = {key: method[key] for key in ("family", "objective", "mechanism", "estimator", "training_data_lineage")
                  if isinstance(method.get(key), str)}
    card = {key: row[key] for key in ("capability_version", "portable_sha256", "family", "cost_class", "limitations")
            if isinstance(row.get(key), str)}
    if type(row.get("paid_api_calls")) is int and row["paid_api_calls"] > 0:
        card["paid_api_calls"] = row["paid_api_calls"]
    card["method"] = method if isinstance(method, (dict, str)) else {}
    # Public cards never expose internal gx.method_contract/1 declarations (verifier,
    # runtime_dependencies, raw slot definitions), even inside a mixed gx.science-domain/1 block.
    if "method" in domains:
        pub_m = {k: v for k, v in domains["method"].items() if k != input_domain.METHOD_CONTRACT}
        if pub_m:
            card["method"]["applicable_domain"] = pub_m
    if "provider" in domains:
        pub_p = {k: v for k, v in domains["provider"].items() if k != input_domain.METHOD_CONTRACT}
        if pub_p:
            card["applicable_domain"] = pub_p
    from ..capabilities import contract as capability_contract
    card["inputs"] = [item for item in row.get("inputs", ()) if isinstance(item, str)]
    in_types, grouped_ot = capability_contract.project_input_object_types(row)
    if in_types:
        card["input_object_types"] = in_types
    if grouped_ot is not None:
        card["grouped_item_object_type"] = grouped_ot
    param_sig = capability_contract.project_parameter_specs(row)
    if param_sig is not None:
        card["parameter_specs"] = param_sig
    out_types = capability_contract.manifest_output_object_types(row)
    raw_outputs = row.get("outputs") or ()
    # Compiled outputs take authoritative precedence over any legacy/custom output_summary.
    source_outputs = raw_outputs if raw_outputs else (row.get("output_summary") or ())
    card["outputs"] = capability_contract.project_output_summary(
        source_outputs, output_object_types=out_types,
    )
    if metric_contract:
        definitions = {item["name"]: item for item in raw_outputs if isinstance(item, dict)}
        for output in card["outputs"]:
            declared = definitions.get(output["name"], {})
            if declared.get("metric_specs"):
                output.update(metric_specs=declared["metric_specs"], source_roles=declared["source_roles"])
    return card


def card_publication(answer, card):
    """The acquisition is a released specification, with identity independent of its rendering."""
    kind = answer["kind"]
    ref = card.get("capability_version") if kind == "method" else card.get("reference")
    if ref != answer.get("reference") or not ref:
        return None
    pin = card.get("portable_sha256") if kind == "method" else card.get("digest")
    if not pin:
        return None
    role = "method_specification" if kind == "method" else "knowledge_specification"
    return {"kind": "PRIMARY_ACQUIRED", "history_complete": True, "source_role": role,
            "reference": ref, "release_sha256": pin, "card_sha256": ids.sha256_of_obj(card),
            "activity_id": "catalog:" + ids.sha256_of_obj([kind, ref, pin, answer.get("provider")]),
            "provider": answer.get("provider")}


def recover_card_publication(conn, run_id, ref):
    """Append an attestation from the original authorized query, without changing its older cursor."""
    from ..artifacts import ArtifactService
    rows = conn.execute("""SELECT a.sha256,a.kind,c.result_json,c.call_id,c.turn_id,m.scope,e.event_id AS published,
            json_extract(n.request_json,'$.arguments.reference') AS selector
        FROM artifacts a JOIN events e ON e.run_id=a.run_id AND e.subject_id=a.artifact_ref
        JOIN p0_root_calls c ON json_extract(c.result_json,'$.source_ref')=a.artifact_ref
        JOIN p0_v6_native_calls n USING(thread_id,turn_id,call_id)
        JOIN p0_roots r ON r.thread_id=c.thread_id AND r.run_id=a.run_id
        JOIN v6_decision_tasks m ON m.task_id=r.task_id
        WHERE a.artifact_ref=? AND a.run_id=? AND a.kind IN (?,?) AND a.origin='BACKEND' AND a.published=1
          AND e.kind='artifact.published'
          AND json_extract(n.request_json,'$.tool')='gx_query_catalog'
        ORDER BY e.event_id,c.rowid""", (ref, run_id, METHOD_SPEC, SKILL_SPEC))
    assets = ArtifactService(conn)
    for row in rows:
        answer = json.loads(row["result_json"])
        receipts = (None if row["scope"] == "run" else
                    _module_catalog_receipts(conn, run_id, row["scope"], ids.canonical_json([ref])))
        card = _verified_query_card(assets, ref, row["kind"], row["sha256"], answer, row["selector"], receipts)
        if card is not None and (fact := card_publication(answer, card)):
            break
    else:
        return None
    with store.transaction(conn):
        previous = conn.execute("""SELECT event_id FROM events WHERE run_id=? AND subject_id=?
            AND kind='gx.catalog.publication_attested' ORDER BY event_id LIMIT 1""", (run_id, ref)).fetchone()
        if previous:
            return previous[0]
        return store.append_event(conn, run_id=run_id, subject_kind="artifact", subject_id=ref,
            kind="gx.catalog.publication_attested", actor="GX", evidence_level="EXECUTION_OBSERVED",
            payload={"published_seq": row["published"], "sha256": row["sha256"], "evidence_origin": fact,
                     "query_scope": row["scope"], "query_turn_id": row["turn_id"], "query_call_id": row["call_id"]})


def _module_catalog_receipts(conn, run_id, scope, refs):
    """The module owner pins delivered card bytes and the exact native response."""
    rows = conn.execute("""SELECT p.key,p.value,
            json_extract(e.payload_json,'$.arguments.reference'),json_extract(e.payload_json,'$.result_sha256')
        FROM v62_modules m JOIN events e ON e.run_id=m.run_id AND e.subject_id=m.module_instance_id
        JOIN json_each(e.payload_json,'$.artifact_sha256') p
        JOIN artifacts a ON a.run_id=m.run_id AND a.artifact_ref=p.key
        WHERE m.run_id=? AND m.scope=? AND (a.kind=? OR json_extract(m.grant_json,'$.catalog_access')='public_methods')
        AND 'gx_query_catalog' IN (SELECT value FROM json_each(m.grant_json,'$.tools'))
        AND e.subject_kind='module' AND e.kind='v62.module.tool_completed'
        AND e.actor=json_extract(e.payload_json,'$.thread_id') AND m.scope=json_extract(e.payload_json,'$.scope')
        AND m.module_instance_id=json_extract(e.payload_json,'$.module_instance_id')
        AND json_extract(e.payload_json,'$.tool')='gx_query_catalog'
        AND p.key IN (SELECT value FROM json_each(?))""", (run_id, scope, SKILL_SPEC, refs))
    return {tuple(row) for row in rows}


def method_citations(conn, task, lease, thread, turn, candidates):
    """Recognize this turn's exact method cards and cards on its confirmed resume chain."""
    from . import v62_sources
    turns = v62_sources.receipt_turns(conn, task["run_id"], thread, turn)
    return _returned_catalog_citations(conn, task, lease, thread, turns, candidates, kinds=(METHOD_SPEC,))


def _returned_catalog_citations(conn, task, lease, thread, acknowledged_turns, candidates, *, kinds=(METHOD_SPEC, SKILL_SPEC)):
    """Recognize verified catalog cards returned to this assignment on its acknowledged turns."""
    scope = task["scope"]
    if not candidates or (scope != "run" and not scope.startswith("module:")):
        return set()
    from ..artifacts import ArtifactService
    refs = ids.canonical_json(sorted(candidates))
    module_receipts = _module_catalog_receipts(conn, task["run_id"], scope, refs) if scope != "run" else None
    cards = conn.execute("""SELECT DISTINCT a.artifact_ref,a.kind,a.sha256,c.result_json,
            json_extract(n.request_json,'$.arguments.reference')
        FROM p0_root_calls c JOIN p0_v6_native_calls n USING(thread_id,call_id,turn_id)
        JOIN p0_roots r ON r.thread_id=c.thread_id
        JOIN v6_decision_tasks t ON t.task_id=r.task_id AND t.run_id=r.run_id AND t.scope=?
        JOIN artifacts a ON a.artifact_ref=json_extract(c.result_json,'$.source_ref')
        WHERE c.thread_id=? AND c.turn_id IN (SELECT value FROM json_each(?)) AND r.run_id=? AND r.task_id=? AND r.lease_id=?
        AND a.run_id=r.run_id AND a.kind IN (SELECT value FROM json_each(?)) AND a.published=1 AND a.origin='BACKEND'
        AND json_extract(n.request_json,'$.tool')='gx_query_catalog'
        AND a.artifact_ref IN (SELECT value FROM json_each(?))""",
        (scope, thread, ids.canonical_json(sorted(acknowledged_turns)), task["run_id"], task["task_id"], lease,
         ids.canonical_json(kinds), refs))
    assets = ArtifactService(conn)
    return {ref for ref, kind, sha, response, selector in cards
            if _verified_query_card(assets, ref, kind, sha, json.loads(response), selector, module_receipts) is not None}


def _verified_query_card(assets, ref, kind, sha, answer, selector, module_receipts):
    """A returned card and the immutable original must identify the same granted publication."""
    card = answer.get("spec")
    if not isinstance(card, dict) or not selector:
        return None
    if kind == SKILL_SPEC:
        if (answer.get("kind") != "skill" or card.get("schema") != "gx.knowledge-skill/1"
                or card.get("reference") != answer.get("reference")
                or selector not in (answer.get("reference"), card.get("proposal_ref"))):
            return None
    else:
        if answer.get("kind") != "method" or selector != answer.get("reference") or selector != card.get("capability_version"):
            return None
        if module_receipts is None:
            card = _public_card(card, metric_contract=True)
    if module_receipts is not None and (ref, sha, selector, ids.sha256_of_obj(answer)) not in module_receipts:
        return None
    return card if ids.sha256_of_obj(card) == sha and assets.verify(ref)["ok"] else None


def _inputs(conn, run_id):
    run = conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if not run:
        raise ScopeDenied("Unknown research Run")
    # Runs created through the core job API may have no research input envelope.
    return json.loads(run[0]).get("inputs", {})


def policy(conn, run_id):
    catalog = _inputs(conn, run_id).get("research_catalog")
    pol = dict(catalog["policy"]) if catalog else harness_policy.default_module_policy("quick")
    # Honor active PI concurrency overrides (e.g. intent item_id='max_parallel' or resource_limit dict).
    active = intent.active_items(conn, run_id)
    for item_id, item in active.items():
        val = item.get("value")
        override = None
        if item_id in ("max_parallel", "max_parallel_modules") and type(val) is int and val >= 0:
            override = val
        elif isinstance(val, dict):
            for k in ("max_parallel", "max_parallel_modules"):
                if type(val.get(k)) is int and val[k] >= 0:
                    override = val[k]
                    break
        if override is not None:
            pol["max_parallel"] = override
    return pol


def _restore(root, conf, owner, closure):
    del root, conf
    return goal._load([owner], closure).get(owner.id, owner.version, owner.digest)


def _methods(conn, run_id, inputs):
    goals = conn.execute("SELECT capabilities_json FROM v6_goals WHERE run_id=?", (run_id,)).fetchone()
    granted = json.loads(goals[0]) if goals else {}
    bans = intent.active_items(conn, run_id, intent.BAN_TYPES)
    from . import pi_method_scope
    allowed = pi_method_scope.ceiling(conn, run_id)
    return [row for row in goal.catalog(conn, run_id)
            if (allowed is None or row["capability_version"] in allowed) and granted.get(row["capability_version"]) == row["portable_sha256"]
            and not intent.forbidden_capability(*row["capability_version"].rsplit("@", 1), bans)]


def _fits_profile(method, profiles):
    inputs = set(method.get("inputs", ()))
    card = method.get("method")
    family = method.get("family") or (card.get("family") if isinstance(card, dict) else None)
    raw_outputs = method["_profile_outputs"] if "_profile_outputs" in method else method.get("outputs", ())
    for output in profile_outputs_from_manifest(raw_outputs):
        for profile in profiles:
            if "output_nature" in profile:
                # A classified measurement is eligible only with a named scientific output
                # whose declared data dependencies belong to this exact method.
                sources = output.get("source_roles")
                if (output.get("nature") == profile["output_nature"] and output.get("name") and output.get("kind")
                        and sources and set(sources) <= inputs):
                    return True
            elif (family == profile["method_family"] and profile["input_role"] in inputs
                  and output.get("kind") == profile["output_kind"]):
                return True
    return False


def _ad_hoc_definition():
    from .v62_sources import TOOL_NAMES
    definition = {
        "module_id": "ad_hoc", "version": "1",
        "purpose": "A researcher commissioned for the Lead's specific question",
        "output": "A signed scientific report with sources, observations and unresolved questions",
        "cost_class": "delegated", "focuses": ["research"],
        "instructions": "Investigate the assigned question, read the original sources and decide what "
                        "measurements would distinguish the alternatives. Report the evidence and its limits.",
        "input_roles": ["*"], "catalog_access": "public_methods",
        "tools": ["gx_task_context", "gx_query_catalog", "gx_read_artifact", *TOOL_NAMES,
                  "gx_decide_revision", "gx_submit_module_report", "gx_select_capability"],
    }
    return {**definition, "plugin": None, "declaration_sha256": ids.sha256_of_obj(definition)}


def module_choices(catalog):
    modules = list(catalog.get("modules", ()))
    if catalog.get("ad_hoc_delegation"):
        modules.append(catalog["ad_hoc_declaration"])
    return modules


def _project_resolved_module(conn, run_id, inputs, row, declaration):
    """Single shared effective-method intersection for both static detail queries and live module opens."""
    methods = _methods(conn, run_id, inputs)
    if declaration.get("method_profiles"):
        allowed = [method["capability_version"] for method in methods
                   if _fits_profile(method, declaration["method_profiles"])]
    else:
        granted = {method["capability_version"] for method in methods}
        allowed = [c for c in declaration["capabilities"] if c in granted]
    return {**row, **declaration, "capabilities": allowed,
            **({"declared_capabilities": declaration["capabilities"]} if "harness_policy" in inputs else {})}


def _static_module_declaration(row, module_id, version):
    """Return a verified static module declaration matching the frozen Run pin & closure (zero imports)."""
    closure = row.get("provider_closure") or ()
    scope_pkgs = [
        f"{p['id']}/{p['version']}"
        for p in closure
        if isinstance(p, dict) and p.get("id") and p.get("version")
    ]
    if not scope_pkgs:
        return None
    indexed = static_catalog_index.load_valid(
        config.HARNESS_ROOT, config.CONFIG_DIR, scope_packages=scope_pkgs,
    )
    if indexed is None:
        return None
    want_closure = sorted(
        (p["id"], p["version"], p["sha256"])
        for p in closure
        if isinstance(p, dict) and all(k in p for k in ("id", "version", "sha256"))
    )
    want_sha = row.get("declaration_sha256")
    for entry in indexed.get("research_modules") or ():
        if (entry.get("module_id"), entry.get("version")) != (module_id, version):
            continue
        if entry.get("plugin") != row.get("plugin"):
            continue
        entry_closure = sorted(
            (p["id"], p["version"], p["sha256"])
            for p in (entry.get("provider_closure") or ())
            if isinstance(p, dict) and all(k in p for k in ("id", "version", "sha256"))
        )
        if entry_closure != want_closure:
            continue
        if entry.get("declaration_sha256") != want_sha:
            continue
        declaration = _copy_schema(entry["declaration"], freeze=False)
        if ids.sha256_of_obj(declaration) != want_sha:
            continue
        return declaration
    return None


def resolve(conn, run_id, module_id, version, *, allow_static=False):
    """A module's effective methods are intersected again with the individual delegation by its owner."""
    inputs = _inputs(conn, run_id)
    catalog = inputs.get("research_catalog") or {}
    if (module_id, version) == ("ad_hoc", "1") and catalog.get("ad_hoc_delegation"):
        return {**catalog["ad_hoc_declaration"], "capabilities": [m["capability_version"] for m in _methods(conn, run_id, inputs)]}
    for row in catalog.get("modules", []):
        if (row["module_id"], row["version"]) != (module_id, version):
            continue
        if allow_static:
            declaration = _static_module_declaration(row, module_id, version)
            if declaration is not None:
                return _project_resolved_module(conn, run_id, inputs, row, declaration)
        owner = goal._pin(row["plugin"])
        plugin = _restore(config.HARNESS_ROOT, config.CONFIG_DIR, owner, tuple(map(goal._pin, row["provider_closure"])))
        if (module_id, version) not in plugin.contributions.research_modules:
            raise VersionImmutable("The granted research declaration is unavailable")
        declaration = _declaration(plugin, (module_id, version))
        if ids.sha256_of_obj(declaration) != row["declaration_sha256"]:
            raise VersionImmutable("The granted research declaration changed")
        return _project_resolved_module(conn, run_id, inputs, row, declaration)
    raise ScopeDenied(
        f"Research module {module_id}@{version} is outside this Run's effort or grant",
        details={"field": "module_id", "reason": "module_not_granted", "module_id": module_id, "module_version": version},
    )


def effective_methods(conn, run_id, grant, *, methods=None):
    """Intersect this delegation with the live Run pins, immutable module policy and active bans."""
    assigned = set(grant["capabilities"])
    profiles = grant.get("method_profiles")
    if not profiles:
        return assigned
    if methods is None:
        methods = _methods(conn, run_id, _inputs(conn, run_id))
    return {m["capability_version"] for m in methods
            if m["capability_version"] in assigned and _fits_profile(m, profiles)}


def _module_summary(row):
    return {**{k: row[k] for k in _COMMON},
            **({"research_roles": list(row["research_roles"])} if row.get("research_roles") else {})}


def catalog_module_row(
    mod,
    *,
    method_rows=None,
    active_choices=None,
    is_banned=None,
    installed_methods=None,
    autonomous: bool = False,
    harness_current: bool = False,
):
    """Single shared module catalog projection (replaces duplicate catalog_index/capability_summary assembly).

    Reads only the frozen Run grant + verified static declaration (zero plugin imports, zero extra SQL).
    """
    summary = _module_summary(mod)
    ref = f"{mod['module_id']}@{mod['version']}"
    row = {
        **summary,
        "reference": ref,
        "kind": "module",
        "category": "module",
        "outputs": [mod["output"]] if mod.get("output") else [],
        "status": "available",
        "digest": mod.get("declaration_sha256") or "",
    }
    if mod.get("module_id") == "ad_hoc":
        decl = mod
    else:
        decl = _static_module_declaration(mod, mod["module_id"], mod["version"])
        if decl is None and isinstance(mod.get("input_roles"), list):
            decl = mod
    if isinstance(decl, dict):
        if isinstance(decl.get("input_roles"), (list, tuple)):
            row["input_roles"] = list(decl["input_roles"])
        if "published_inputs_only" in decl:
            row["published_inputs_only"] = bool(decl["published_inputs_only"])
        if isinstance(decl.get("tools"), (list, tuple)):
            from . import v62_modules
            eff_tools, eff_choices = v62_modules.project_delegation_options(
                decl,
                active_choices=active_choices or {},
                is_banned=is_banned or (lambda _c: False),
                installed_methods=installed_methods or (),
                autonomous=autonomous,
                harness_current=harness_current,
                depth=1,
            )
            row["tools"] = eff_tools
            row["can_python_transform"] = "gx_python_transform" in eff_tools
            row["readonly"] = ("gx_decide_revision" not in eff_tools and "gx_python_transform" not in eff_tools)
            if method_rows is not None:
                if mod.get("module_id") == "ad_hoc":
                    auth_caps = [m["capability_version"] for m in method_rows if isinstance(m, dict) and m.get("capability_version")]
                elif decl.get("method_profiles"):
                    auth_caps = [
                        m["capability_version"]
                        for m in method_rows
                        if isinstance(m, dict) and m.get("capability_version") and _fits_profile(m, decl["method_profiles"])
                    ]
                else:
                    granted = {m["capability_version"] for m in method_rows if isinstance(m, dict) and m.get("capability_version")}
                    auth_caps = [c for c in (decl.get("capabilities") or ()) if c in granted]
                sel_caps = sorted(c for c in eff_choices if c not in set(auth_caps))
                row["authorized_capabilities"] = auth_caps
                row["selectable_capabilities"] = sel_caps
                row["effective_method_count"] = len(auth_caps) + len(sel_caps)
    return row


def _method_summary(row):
    from ..capabilities import contract as capability_contract
    method = row.get("method") or {}
    card = method if isinstance(method, dict) else {}
    out_types = capability_contract.manifest_output_object_types(row)
    in_types, grouped_ot = capability_contract.project_input_object_types(row)
    raw_outputs = row.get("outputs")
    source_outputs = raw_outputs if raw_outputs else (row.get("output_summary") or ())
    outputs = capability_contract.project_output_summary(
        source_outputs, output_object_types=out_types,
    )
    return {"capability_version": row["capability_version"],
            "category": row.get("family", card.get("family", "uncategorized")),
            "purpose": method if isinstance(method, str) else card.get("objective", ""),
            "cost_class": row.get("cost_class", "unspecified"), "outputs": outputs,
            **({"input_object_types": in_types} if in_types else {}),
            **({"grouped_item_object_type": grouped_ot} if grouped_ot is not None else {}),
            **({"paid_api_calls": row["paid_api_calls"]} if row.get("paid_api_calls") else {})}


def _catalog_view(rows, settings, categories_for):
    compact = len(rows) > settings["catalog_limit"] or len(ids.canonical_json(rows).encode()) > settings["catalog_bytes"]
    view = {"mode": "categories" if compact else "summaries", "total": len(rows), "query_tool": "gx_query_catalog"}
    if compact:
        counts = sorted(Counter(name for row in rows for name in categories_for(row)).items())
        categories = {}
        used_bytes = 2
        for name, count in counts:
            item_bytes = len(ids.canonical_json({name: count}).encode()) - 2 + bool(categories)
            if used_bytes + item_bytes > settings["catalog_bytes"]:
                break
            used_bytes += item_bytes
            categories[name] = count
        view["categories"] = categories
        if len(categories) < len(counts):
            view["category_count"] = len(counts)
            view["additional_categories"] = len(counts) - len(categories)
    return ([] if compact else rows), view


def project(conn, run_id, brief):
    """Project a bounded catalog of methods and modules, keeping all records available by query."""
    inputs = _inputs(conn, run_id)
    catalog = inputs.get("research_catalog")
    if not catalog:
        return brief
    settings = catalog["policy"]
    methods, view = _catalog_view([_method_summary(row) for row in _methods(conn, run_id, inputs)],
                                  settings, lambda row: [row["category"]])
    modules, module_view = _catalog_view([_module_summary(r) for r in module_choices(catalog)],
                                         settings, lambda row: row["focuses"])
    return {**brief, "capabilities": methods, "catalog_view": view, "research_effort": settings["effort"],
            "module_catalog": modules,
            **({"explicit_module_calls": True} if settings.get("explicit_module_calls") else {}),
            **({"ad_hoc_delegation": True} if catalog.get("ad_hoc_delegation") else {}),
            **({"branch_delegation": False} if catalog.get("branch_delegation") is False else {}),
            **({"module_catalog_available": True} if (modules or module_view["mode"] == "categories") else {}),
            **({"module_catalog_view": module_view} if module_view["mode"] == "categories" else {}),
            **({"source_tools": catalog["source_tools"]} if catalog.get("source_tools") else {})}


def query(conn, run_id, brief, args, *, can_instantiate_recipe=False, available_tools=None):
    """Read exact or paginated catalogue records within a GX-authenticated, frozen task scope."""
    if brief.get("run_id") != run_id or not isinstance(args, dict):
        raise ScopeDenied("Catalog request is outside the current Run or tool contract")
    inputs = _inputs(conn, run_id)
    from . import catalog_taxonomy, harness_policy

    discovery = inputs.get("discovery_policy") == capability_views.DISCOVERY_POLICY
    keys = {"kind", "reference", "category", "query", "offset", "limit"}
    if discovery:
        keys.update(("required_outputs", *catalog_taxonomy.DISCOVERY_TEXT_FILTER_KEYS))
        if harness_policy.enabled(inputs):
            keys.add("slice_steps")
    if unknown := sorted(args.keys() - keys):
        raise SchemaInvalid(
            f"Unknown gx_query_catalog parameter(s): {', '.join(unknown)}. Allowed keys: {', '.join(sorted(keys))}",
            details={"field": unknown[0], "reason": "invalid_parameter",
                     "unknown_keys": unknown, "allowed_keys": sorted(keys)},
        )
    kind = args.get("kind")
    if not discovery and kind not in ("module", "method", "database", "research", "skill", "recipe"):
        raise SchemaInvalid("Unknown research catalogue kind",
                            details={"reason": "invalid_catalog_kind", "field": "kind"})
    for key in ("reference", "query", "category", *catalog_taxonomy.DISCOVERY_TEXT_FILTER_KEYS):
        if key in args and not isinstance(args[key], str):
            raise SchemaInvalid(f"Catalog {key} must be text",
                                details={"reason": "invalid_parameter", "field": key})
    from ..capabilities import contract as capability_contract
    for ot_key in ("consumes", "produces"):
        if ot_key in args:
            capability_contract.validate_object_type(args[ot_key], where=ot_key)
    if "slice_steps" in args:
        raw_slice = args["slice_steps"]
        if (not isinstance(raw_slice, list) or not raw_slice
                or any(not isinstance(s, str) or not s.strip() or s != s.strip() for s in raw_slice)
                or len(set(raw_slice)) != len(raw_slice)):
            raise SchemaInvalid("slice_steps must be a non-empty list of distinct non-blank step slots",
                                details={"reason": "invalid_slice_steps", "field": "slice_steps"})
        if not isinstance(args.get("reference"), str) or not args["reference"].strip():
            raise SchemaInvalid("slice_steps requires an exact non-empty recipe reference",
                                details={"reason": "invalid_slice_steps", "field": "reference"})
        if "kind" in args and args["kind"] not in ("recipe", "all"):
            raise SchemaInvalid("slice_steps is only valid with kind='recipe', kind='all', or omitted kind",
                                details={"reason": "invalid_slice_steps", "field": "kind"})
    offset, raw_limit = args.get("offset", 0), args.get("limit", 15)
    if type(offset) is not int or offset < 0:
        raise SchemaInvalid("Catalog offset must be a nonnegative integer",
                            details={"reason": "invalid_pagination", "field": "offset"})
    if type(raw_limit) is not int or raw_limit < 1:
        raise SchemaInvalid("Catalog limit must be a positive integer between 1 and 40 (values > 40 clamp to 40)",
                            details={"reason": "invalid_pagination", "field": "limit"})
    clamped_from = raw_limit if raw_limit > 40 else None
    limit = min(raw_limit, 40)
    effective_args = {**args, "limit": limit} if clamped_from is not None else args
    if discovery:
        from . import catalog_index
        res = catalog_index.query(conn, run_id, brief, effective_args, inputs,
                                  can_instantiate_recipe=can_instantiate_recipe,
                                  available_tools=available_tools)
        if clamped_from is not None and isinstance(res, dict):
            res = {**res, "limit": limit, "limit_clamped_from": clamped_from}
        return res
    catalog = inputs.get("research_catalog")
    if not catalog:
        from . import recipe_archive
        if kind == "recipe" and brief.get("scope") == "run" and conn.execute(
                f"SELECT 1 FROM {recipe_archive.RECORDS} LIMIT 1").fetchone():
            from . import catalog_resources
            return catalog_resources.query(conn, run_id, brief, kind, args, _methods(conn, run_id, inputs), ())
        raise ScopeDenied(
            "Research catalog query requires a module-enabled Run or a saved recipe",
            details={"reason": "catalog_grant_required"},
        )
    scope = brief.get("scope")
    module_scope = isinstance(scope, str) and scope.startswith("module:")
    if scope != "run" and not module_scope:
        raise ScopeDenied(
            "This task has no module catalog grant",
            details={"reason": "catalog_grant_required"},
        )
    reference = args.get("reference")
    choices = []
    if scope == "run" and catalog.get("choices"):
        bans = intent.active_items(conn, run_id, intent.BAN_TYPES)
        choices = [r for r in catalog["choices"] if not intent.forbidden_capability(
            *r["capability_version"].rsplit("@", 1), bans)]
    if kind in ("database", "research", "skill", "recipe"):
        from . import catalog_resources
        return catalog_resources.query(conn, run_id, brief, kind, args, _methods(conn, run_id, inputs), choices)
    if kind == "method":
        rows = _methods(conn, run_id, inputs)
        survey = module_scope and brief.get("catalog_access") == "public_methods"
        public_lead = scope == "run" and bool(catalog.get("lead_method_cards") or choices)
        if survey:
            from .v62_modules import require_active
            grant = json.loads(require_active(conn, run_id, scope)["grant_json"])
            if grant.get("catalog_access") != "public_methods" or "gx_query_catalog" not in grant["tools"]:
                raise ScopeDenied(
                    "Public method discovery is outside the module grant",
                    details={"reason": "catalog_grant_required"},
                )
        if survey or public_lead:
            bans = intent.active_items(conn, run_id, intent.BAN_TYPES)
            cards = {r["capability_version"]: r for r in catalog.get("public_methods", ())
                     if not intent.forbidden_capability(*r["capability_version"].rsplit("@", 1), bans)}
            cards.update({r["capability_version"]:r for r in choices})
            granted = {r["capability_version"] for r in rows}
            cards.update({r["capability_version"]: r if public_lead else _public_card(r) for r in rows})
            rows = [cards[k] for k in sorted(cards)]
        elif module_scope:
            allowed = brief.get("allowed_method_ids", [])
            if v621_policy.live_science(conn, run_id):
                from .v62_modules import _module
                module = _module(conn, run_id, scope)
                allowed = effective_methods(conn, run_id, json.loads(module["grant_json"]), methods=rows)
            rows = [row for row in rows if row["capability_version"] in allowed]
        if reference is not None:
            for row in rows:
                if row["capability_version"] == reference:
                    spec_doc = {k: v for k, v in row.items() if k not in ("content_artifact_ref", "provider_closure")}
                    raw_inputs = spec_doc.get("inputs")
                    if isinstance(raw_inputs, list) and len(raw_inputs) > 1:
                        try:
                            from ..capabilities import registry as _cap_registry
                            ordered = manifest.ordered_input_roles(_cap_registry.candidate(conn, reference)["manifest"])
                            if len(ordered) == len(raw_inputs) and set(ordered) == set(raw_inputs):
                                spec_doc["inputs"] = ordered
                        except Exception:
                            pass
                    return {"kind": kind, "reference": reference, "spec": spec_doc,
                            **({"execution_granted": reference in granted} if public_lead else {})}
        entries = [_method_summary(row) for row in rows]
        if public_lead:
            for item in entries:
                cap = item["capability_version"]
                item["execution_granted"] = cap in granted
                item["status"] = "available" if cap in granted else cards[cap].get("status", "catalog_only")
    else:
        rows = module_choices(catalog)
        if module_scope:
            rows = [r for r in rows if (r["module_id"], r["version"]) ==
                    (brief.get("module_id"), brief.get("module_version"))]
        if reference is not None:
            for row in rows:
                if row["module_id"] + "@" + row["version"] == reference:
                    spec = resolve(conn, run_id, row["module_id"], row["version"], allow_static=True)
                    if module_scope:
                        spec["capabilities"] = [c for c in spec["capabilities"] if c in brief.get("allowed_method_ids", [])]
                        spec["tools"] = [t for t in spec["tools"] if t in brief.get("allowed_tools", [])]
                    return {"kind": kind, "reference": reference, "spec": spec}
        entries = [_module_summary(row) for row in rows]
    if reference is not None:
        raise ScopeDenied(
            "Catalog reference is unavailable in this task's grant",
            details={"field": "reference", "reason": "catalog_reference_unavailable"},
        )
    category = args.get("category")
    search = args.get("query", "").casefold()
    matches = [entry for entry in entries
               if (not category or category in entry.get("focuses", [entry.get("category")]))
               and search in ids.canonical_json(entry).casefold()]
    end = offset + limit
    out = {"kind": kind, "items": matches[offset:end], "total": len(matches),
           "next_offset": end if end < len(matches) else None}
    if clamped_from is not None:
        out["limit"] = limit
        out["limit_clamped_from"] = clamped_from
    return out
