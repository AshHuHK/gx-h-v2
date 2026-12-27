"""Cards for installed analytical databases, source readers, research skills and runnable recipes."""
from functools import lru_cache
import hashlib
import json

from .. import config, contracts
from ..domain import ids
from ..errors import ScopeDenied
from . import v62_sources


def _method_kinds(row):
    """Return legacy retrieval sub-kinds ('database'/'research') without keyword-appending declared cards."""
    explicit_kind = row.get("catalog_kind")
    if explicit_kind in {"database", "research"}:
        return {explicit_kind}
    if "_kinds" in row:
        return {k for k in (row.get("_kinds") or ()) if k in {"database", "research"}}
    explicit_cat = row.get("plugin_category")
    if isinstance(explicit_cat, str) and explicit_cat.strip():
        from . import catalog_taxonomy
        norm_cat = catalog_taxonomy.normalize_plugin_category(explicit_cat)
        if norm_cat is not None:
            return {"database"} if norm_cat == "database" else set()
    views = row.get("views")
    if row.get("taxonomy_source") and isinstance(views, (list, tuple)) and views and "data_retrieval" not in views:
        return set()
    card = row.get("method")
    family = row.get("family") or (card.get("family") if isinstance(card, dict) else "") or ""
    kind = set()
    if ("archive" in family or "database" in family or family == "yeast_enzyme_evidence" or any(isinstance(o, dict) and
            o.get("acquired_material") for o in row.get("outputs", []))):
        kind.add("database")
    if any(word in family for word in ("literature", "bibliographic", "source_reading", "community_source")):
        kind.add("research")
    return kind


REFERENCE_FILES = ("research_asset_cards.json", "science_asset_inventory.json")
_REFERENCE_KINDS = {"method", "research", "database", "skill", "recipe"}


@lru_cache(maxsize=8)
def _reference_index(path, revision):
    try:
        raw = path.read_bytes()
    except OSError:
        return "unreadable", (), (path.name,)
    digest = hashlib.sha256(raw).hexdigest()
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("cards"), list):
        return digest, (), (path.name,)
    cards = []
    problems = []
    for position, card in enumerate(data["cards"]):
        if not _usable_reference(card):
            problems.append(f"{path.name}#cards[{position}]")
            continue
        cards.append(card)
    return digest, tuple(cards), tuple(problems)


def _usable_reference(card):
    if not isinstance(card, dict):
        return False
    required = ("kind", "reference", "category", "purpose", "digest")
    if any(not isinstance(card.get(k), str) or not card[k].strip() for k in required):
        return False
    if card["kind"] not in _REFERENCE_KINDS:
        return False
    for key in ("inputs", "aliases", "focuses"):
        values = card.get(key, [])
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            return False
    outputs = card.get("outputs", [])
    if not isinstance(outputs, list):
        return False
    return all(isinstance(port, str) or (isinstance(port, dict) and isinstance(port.get("name"), str)
               and isinstance(port.get("kind", ""), str) and isinstance(port.get("metric_specs", {}), dict))
               for port in outputs)


def reference_index(name):
    path = config.CONFIG_DIR / name
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None, (), ()
    except OSError:
        return "unreadable", (), (name,)
    return _reference_index(path, (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))


def reference_rows(kind, occupied, *, files=REFERENCE_FILES):
    result = []
    problems = []
    for name in files:
        _, cards, unavailable = reference_index(name)
        problems.extend(unavailable)
        for card in cards:
            key = (card["kind"], card["reference"])
            if kind not in ("all", card["kind"]) or key in occupied:
                continue
            occupied.add(key)
            # An archived binding explains the historical operation. Only the installed catalog
            # and the Goal grant can name a current provider or create a Job.
            row = {k: v for k, v in card.items() if not k.startswith("_")}
            row.update(provider=None, status="reference_only", execution_granted=False)
            if row["kind"] == "method":
                row["installation_status"] = "unbound"
            result.append(row)
    return result, problems


def rows_for_kind(conn, run_id, brief, kind, methods, choices, *, current_reading=False, include_references=True,
                  scope_info=None, recipe_limit: int | None = None, sanitize_public: bool = False,
                  recipe_definitions_out: dict | None = None):
    from . import atomic_select, harness_policy, recipe_archive, recipe_views, v62_catalog, v6_macro_recipes, v6_recipes
    from ..errors import ScopeDenied, VersionImmutable
    from ..plugins import development
    module = brief["scope"].startswith("module:")
    allowed_methods = set(brief.get("allowed_method_ids", [])) if module else None
    visible = [row for row in methods if allowed_methods is None or row["capability_version"] in allowed_methods]
    tools = set(brief.get("allowed_tools" if module else "source_tools", ()))
    rows = []
    if kind == "recipe":
        all_recipe_cards = []
        for ref, digest, doc in conn.execute(
            f"SELECT reference,digest,definition_json FROM {recipe_archive.RECORDS} ORDER BY reference"
        ):
            defn = json.loads(doc)
            all_recipe_cards.append(v6_recipes._card(ref, digest, defn))
            if recipe_definitions_out is not None:
                recipe_definitions_out[(ref, digest)] = defn
        if harness_policy.enabled(brief):
            snap_seq = brief.get("snapshot_head_seq")
            for cand in v6_recipes.visible_candidates(
                conn,
                run_id,
                as_of_seq=int(snap_seq) if type(snap_seq) is int else None,
                limit=recipe_limit,
            ):
                all_recipe_cards.append(cand["card"])
                if recipe_definitions_out is not None:
                    recipe_definitions_out[(cand["reference"], cand["digest"])] = cand["definition"]
        if all_recipe_cards:
            if not module:
                if scope_info is None:
                    scope_info = atomic_select.scope_for_run(conn, run_id, scope=brief["scope"])
                if scope_info is not None:
                    enabled_set = scope_info["enabled"]
                    visible_enabled = [r for r in visible if r["capability_version"] in enabled_set]
                    pins = {r["capability_version"]: r["portable_sha256"] for r in visible_enabled}
                    providers = {r["capability_version"]: v6_recipes.provider_pin(r) for r in visible_enabled}
                    selectable_opts = scope_info["selectable"] if harness_policy.enabled(brief) else {}
                    for ref, opt in selectable_opts.items():
                        pins.setdefault(ref, opt["digest"])
                else:
                    pins = {r["capability_version"]: r["portable_sha256"] for r in visible}
                    providers = {r["capability_version"]: v6_recipes.provider_pin(r) for r in visible}
                    selectable_opts = {}
                resolver_ctx = {}
                resolved_selectable = {}

                def _provider_for(ref):
                    if ref in providers:
                        return providers[ref]
                    if ref in resolved_selectable:
                        return resolved_selectable[ref]
                    if ref in selectable_opts:
                        resolved_selectable[ref] = v6_recipes.selectable_provider_pin(
                            conn, run_id, ref, selectable_opts[ref], resolver_ctx=resolver_ctx
                        )
                        return resolved_selectable[ref]
                    return None
            for card in all_recipe_cards:
                if card.get("schema") == "gx.research-recipe/4" and brief.get("harness_policy") != harness_policy.VERSION:
                    continue
                if "macro" in card and not harness_policy.enabled(brief):
                    continue
                row = dict(card, category="workflow", purpose=card["title"])
                if module:
                    # Sub-seats may discover shareable workspace recipes and suggest adoption to the Run Lead,
                    # without granting direct module-level recipe instantiation.
                    if not harness_policy.enabled(brief):
                        continue
                    row["status"] = "shareable_suggest_lead"
                    row["execution_granted"] = False
                    row["entry"] = "suggest_to_lead_for_gx_instantiate_recipe"
                    rows.append(row)
                    continue
                method_ok = all(pins.get(ref) == value for ref, value in card["method_pins"].items())
                if method_ok:
                    pin_states = [
                        v6_recipes.provider_pin_equivalence(
                            _provider_for(ref), value, allow_selectable=True, resolver_ctx=resolver_ctx
                        )
                        for ref, value in card.get("provider_pins", {}).items()
                    ]
                else:
                    pin_states = []
                if method_ok and all(state == "equivalent" for state in pin_states):
                    status = "available"
                    if "macro" in card:
                        try:
                            v6_macro_recipes.require_target(conn, run_id, card["macro"])
                        except (ScopeDenied, VersionImmutable):
                            status = "requires_method"
                elif method_ok and pin_states and all(
                    state in ("equivalent", "insufficient_evidence") for state in pin_states
                ):
                    status = "preview_only"
                else:
                    status = "requires_method"
                row["status"] = status
                rows.append(row)
        if sanitize_public and rows:
            vis_keys = {(r["reference"], r["digest"]) for r in rows if r.get("status") != "reference_only"}
            rows = [recipe_views.public_recipe_card(r, visible_keys=vis_keys) for r in rows]
    elif kind == "skill":
        if not module:
            for card in development.skills(conn, run_id):
                rows.append(dict(card, category="evidence", purpose=card["description"], status="available",
                                 digest=card["plugin"]["sha256"]))
        if set(v62_sources.TOOL_NAMES) <= tools:
            stages = list(v62_sources.TOOL_NAMES)
            detail = {"tools":stages, "purpose":"Read an original passage, extract its evidence and review its scope.",
                      "inputs":["visible source artifact"], "outputs":["locator-grounded evidence","review"],
                      "limitations":"Abstract-only readings do not substantiate method details or numerical results."}
            rows.append(dict(detail, kind=kind, category="evidence", reference="source-evidence-review@1",
                             digest=ids.sha256_of_obj([contracts.native_goal_tool_spec(n) for n in stages]),
                             status="available"))
            if current_reading:
                guide = {
                    "title": "GX2Understand — source-grounded scientific reading",
                    "aliases": ["gx2understand", "論文精讀", "论文精读", "interpret research evidence"],
                    "purpose": "Resolve a disputed interpretation of original methods, measurements or figures.",
                    "inputs": ["visible original or scientific source"],
                    "outputs": ["locator-grounded evidence", "reading coverage", "interpretation and limitations"],
                    "tools": stages,
                    "adapted_from": {"reference": "gx-understand@legacy",
                        "sha256": "cfa6161ac65eb8fa77b1a07c8069cefb55aac51d992c91afe0e598e81763f295"},
                    "reading_guide": [
                        "Triage relevance to the current decision. Record why a source can be set aside. "
                        "For a central claim read the original methods or figure, at the exact locator.",
                        "Extract the endpoint, sample, denominator, units, controls and conditions used. "
                        "Keep the authors' findings, your inference, unseen pages and contrary evidence distinct.",
                        "Multiple interfaces can point to one publication. Compare the underlying samples "
                        "before treating reports as independent. Unknown independence is a valid outcome.",
                        "Explain which comparison or action this evidence changes or supports keeping. "
                        "If the disputed interpretation matters to that action, request a fresh reading "
                        "of the original by an independent researcher."
                    ],
                    "limitations": "Record abstracts, partial originals and unavailable appendices as partial coverage.",
                }
                rows.append(dict(guide, kind=kind, category="evidence", reference="gx2understand@1",
                                 status="available", digest=ids.sha256_of_obj([guide, rows[-1]["digest"]])))
    else:
        available = {r["capability_version"] for r in visible}
        for method in [*visible, *(r for r in choices if r["capability_version"] not in available)]:
            if kind not in _method_kinds(method):
                continue
            card = v62_catalog._public_card(method, metric_contract=True)
            rows.append({**v62_catalog._method_summary(method), **card, "reference":method["capability_version"],
                         "digest":method["portable_sha256"], "kind":kind,
                         "status":"available" if method["capability_version"] in available else "selectable"})
        if kind == "research":
            for tool in sorted(tools.intersection(v62_sources.TOOL_NAMES)):
                spec = contracts.native_goal_tool_spec(tool)
                rows.append({"reference":tool+"@1", "kind":kind, "category":"source_reading", "status":"available",
                             "purpose":spec["description"], "handler":tool, "inputs":spec["inputSchema"],
                             "digest":ids.sha256_of_obj(spec), "outputs":["source or evidence receipt"]})
    if not module and include_references:
        occupied = {(kind, row["reference"]) for row in rows}
        references, _ = reference_rows(kind, occupied, files=REFERENCE_FILES[:1])
        rows.extend(references)
    return rows


def query(conn, run_id, brief, kind, args, methods, choices):
    rows = rows_for_kind(conn, run_id, brief, kind, methods, choices, sanitize_public=(kind == "recipe"))
    reference = args.get("reference")
    if reference:
        for card in rows:
            if card["reference"] == reference:
                return {"reference":reference, "kind":kind, "spec":card}
        raise ScopeDenied(
            "Catalogue reference is unavailable within this scope",
            details={
                "reason": "catalog_reference_unavailable",
                "field": "reference",
                "suggested_tool": "gx_query_catalog",
                "recovery_hint": "Call gx_query_catalog without reference (e.g. kind or query) to list entries available in this scope.",
            },
        )
    search = args.get("query", "").casefold()
    matches = []
    for row in sorted(rows, key=lambda card: (card.get("status") == "reference_only", card["reference"])):
        if args.get("category") and args["category"] != row["category"]:
            continue
        if search and search not in ids.canonical_json(row).casefold():
            continue
        summary = {key:row[key] for key in ("reference","kind","category","status","purpose","digest")}
        if row["status"] == "reference_only":
            summary["execution_granted"] = False
        if isinstance(row.get("inputs"), list):
            summary["input_roles"] = row["inputs"]
        if isinstance(row.get("outputs"), list):
            summary["output_names"] = [o if isinstance(o,str) else o["name"] for o in row["outputs"]
                                       if isinstance(o,str) or isinstance(o,dict) and "name" in o]
        summary["version"] = row["reference"].rsplit("@",1)[-1]
        matches.append(summary)
    start = args.get("offset", 0)
    end = start + args.get("limit", 15)
    return {"kind":kind, "items":matches[start:end], "total":len(matches),
            "next_offset":end if end < len(matches) else None}
