"""Read-only discovery over release-pinned cards, projected through the caller's current scope."""
from collections import Counter
from functools import lru_cache
import json
import re
import unicodedata
from typing import Any, NamedTuple

from .. import config
from ..artifacts import ArtifactService
from ..capabilities import input_domain, manifest, shipped
from ..errors import GxError, SchemaInvalid, ScopeDenied
from ..plugins import goal, loader, static_catalog_index
from ..plugins.author_api import _copy_schema
from ..plugins.catalog import Catalog
from . import capability_views, catalog_facts, catalog_resources, catalog_taxonomy, catalog_terms, harness_policy, intent, method_health, module_methods, v62_catalog


class _InstalledCatalog(NamedTuple):
    methods: tuple
    unavailable: tuple
    skills: tuple


def installed_methods(*, registered_only=False):
    """Physically installed cards include saved releases. New grants use the active registration."""
    return _snapshot(include_archived=not registered_only).methods


def _version_order(value):
    """Sort higher versions first within the same family (e.g. @2 before @1, 1.1.0 before 1.0.0)."""
    if not value:
        return ("", (), "")
    base, sep, version = value.rpartition("@")
    if not sep:
        return (value, (), value)
    parts = []
    for token in re.split(r"[.\-+]+", version):
        if token.isdigit():
            parts.append((0, -int(token), ""))
        elif token:
            parts.append((1, 0, token))
    return (base, tuple(parts), value)


_SCOPE_PRIORITY = {"available": 0, "selectable": 1, "needs_exact_provider": 2, "catalog_only": 3}


def _scope_priority(row) -> int:
    return _SCOPE_PRIORITY.get(row.get("status"), 4)


def _family_id(reference: str) -> str:
    ref = str(reference or "")
    base, sep, _ = ref.rpartition("@")
    return base if sep else ref


def _routing_families() -> dict:
    from . import version_routing
    return version_routing.routing_config().get("families") or {}


def _family_routing_policy(family_id: str, routing_families: dict | None = None) -> dict:
    from . import version_routing
    families = _routing_families() if routing_families is None else routing_families
    return version_routing.family_declaration(family_id, routing_families=families)


def _routing_tier(reference: str, policy: dict) -> int:
    if reference in policy["quarantined"]:
        return 1000
    if policy["verified_default"] and reference == policy["verified_default"]:
        return 0
    fallbacks = policy["ordered_fallbacks"]
    if reference in fallbacks:
        return 1 + fallbacks.index(reference)
    return 100


def _is_quarantined_reference(reference: str, routing_families: dict | None = None) -> bool:
    if not reference or "@" not in reference:
        return False
    policy = _family_routing_policy(_family_id(reference), routing_families)
    return reference in policy["quarantined"]


def _exact_alias_match(row, query_text, words, *, current=True) -> bool:
    q_norm = _fold(query_text).strip() if query_text else ""
    return bool(
        current
        and words
        and q_norm
        and any(_fold(alias) == q_norm for alias in row.get("aliases", ()))
    )


def _family_representative_key(
    row, *, routing_families=None, item=None, match_score=None, alias_match=None
):
    ref = str(row.get("reference") or row.get("capability_version") or "")
    policy = _family_routing_policy(_family_id(ref), routing_families)
    scope_pri = _scope_priority(row)
    usable_tier = 0 if scope_pri <= 1 else scope_pri
    quarantined = 1 if ref in policy["quarantined"] else 0
    exact = bool(item.get("exact")) if item is not None else False
    missing_outputs = len(item.get("missing") or ()) if item is not None else 0
    domain_unsupported = (item.get("domain_fit") == "unsupported") if item is not None else False
    unmatched = (match_score <= 0) if match_score is not None else False
    resolved_alias_match = (
        bool(alias_match)
        if alias_match is not None
        else (bool(item.get("alias_match")) if item is not None else False)
    )
    undeclared_alias_miss = (
        not resolved_alias_match
        if ((alias_match is not None or item is not None) and not policy["declared"])
        else False
    )
    score_rank = -int(match_score) if (match_score is not None and match_score > 0) else 0
    return (
        not exact,
        usable_tier,
        missing_outputs,
        domain_unsupported,
        quarantined,
        unmatched,
        _routing_tier(ref, policy),
        undeclared_alias_miss,
        score_rank,
        _version_order(ref),
        scope_pri,
        _version_order(row.get("provider") or ""),
    )


def select_family_representatives(
    rows,
    *,
    default_kind="method",
    routing_families=None,
    row_of=None,
    match_score_of=None,
    alias_match_of=None,
):
    """Select one canonical representative per (kind, family) reusing version_routing and scope priority.

    Preserves distinct proposed cards (proposal_ref) and multiple providers sharing the exact winning
    reference so provider-disambiguation contracts remain intact.
    """
    families = _routing_families() if routing_families is None else routing_families
    grouped = {}
    order = []
    for entry in rows:
        row = row_of(entry) if row_of is not None else entry
        item = entry if row_of is not None else None
        match_score = match_score_of(entry) if match_score_of is not None else None
        alias_match = alias_match_of(entry) if alias_match_of is not None else None
        ref = str(row.get("reference") or row.get("capability_version") or "")
        kind = row.get("kind") or default_kind
        prop = row.get("proposal_ref") or ""
        gkey = (kind, _family_id(ref) if "@" in ref else ref, prop)
        if gkey not in grouped:
            grouped[gkey] = []
            order.append(gkey)
        grouped[gkey].append(
            (
                entry,
                row,
                ref,
                _family_representative_key(
                    row,
                    routing_families=families,
                    item=item,
                    match_score=match_score,
                    alias_match=alias_match,
                ),
            )
        )
    selected = []
    for gkey in order:
        bucket = grouped[gkey]
        best = min(bucket, key=lambda t: t[3])
        best_ref = best[2]
        selected.extend(entry for entry, _, ref, _ in bucket if ref == best_ref)
    return selected


def _index_rows_by_family(rows) -> dict:
    by_family: dict = {}
    for row in rows:
        ref = str(row.get("reference") or row.get("capability_version") or "")
        if not ref or "@" not in ref:
            continue
        kind = row.get("kind") or "method"
        by_family.setdefault((kind, _family_id(ref)), []).append(row)
    return by_family


def _family_version_facts(row, scope_rows_by_family: dict, routing_families: dict) -> dict:
    ref = str(row.get("reference") or row.get("capability_version") or "")
    if not ref or "@" not in ref:
        return {}
    kind = row.get("kind") or "method"
    fam_id = _family_id(ref)
    policy = _family_routing_policy(fam_id, routing_families)
    if not policy["declared"]:
        return {}
    status_by_ref: dict[str, str] = {}
    for peer in scope_rows_by_family.get((kind, fam_id), ()):
        pref = str(peer.get("reference") or peer.get("capability_version") or "")
        if not pref:
            continue
        cur = status_by_ref.get(pref)
        if cur is None or _scope_priority(peer) < _SCOPE_PRIORITY.get(cur, 3):
            status_by_ref[pref] = peer.get("status")

    routed_default = policy["verified_default"]
    is_quarantined = ref in policy["quarantined"]
    facts: dict = {}
    if routed_default:
        if is_quarantined:
            facts["version_status"] = "quarantined"
        elif ref == routed_default:
            facts["version_status"] = "verified_default"
        elif ref in policy["ordered_fallbacks"] and not (row.get("_archived") and row.get("status") == "catalog_only"):
            facts["version_status"] = "verified_fallback"
        else:
            facts["version_status"] = "superseded"
        if ref != routed_default:
            facts["verified_default_version"] = routed_default
            facts["verified_default_status"] = status_by_ref.get(routed_default, "unavailable")
    elif is_quarantined:
        facts["version_status"] = "quarantined"
    return facts


def _compact_env_readiness(readiness: dict | None) -> dict | None:
    if not isinstance(readiness, dict):
        return None
    out = {"status": readiness.get("status"), "dependency_ready": readiness.get("dependency_ready")}
    if readiness.get("env_probe_policy"):
        out["env_probe_policy"] = readiness["env_probe_policy"]
    return out


def _snapshot(*, include_archived=False):
    inv_key = static_catalog_index.compute_invalidation_key(config.HARNESS_ROOT, config.CONFIG_DIR)
    indexed = static_catalog_index.load_valid(
        config.HARNESS_ROOT, config.CONFIG_DIR,
        expected_key=inv_key, include_archived=include_archived,
    )
    if indexed is not None:
        idx_stat = static_catalog_index.index_stat_key(config.CONFIG_DIR)
        return _installed(config.HARNESS_ROOT, config.CONFIG_DIR, ("static", inv_key, idx_stat), include_archived)
    tree_sig = static_catalog_index.package_tree_signature(
        config.HARNESS_ROOT, config.CONFIG_DIR, include_archived=include_archived,
    )
    return _installed(config.HARNESS_ROOT, config.CONFIG_DIR, ("live", inv_key, tree_sig), include_archived)


def _split_tags(value):
    if isinstance(value, str):
        parts = re.split(r"[,，;；]+", value)
    elif isinstance(value, (list, tuple)):
        parts = [item for item in value if isinstance(item, str)]
    else:
        return []
    return list(dict.fromkeys(item.strip() for item in parts if isinstance(item, str) and item.strip()))


def _method_tag_values(method, key):
    if not isinstance(method, dict):
        return []
    values = []
    values.extend(_split_tags(method.get(key)))
    labels = method.get("labels")
    if isinstance(labels, dict):
        values.extend(_split_tags(labels.get(key)))
    card = method.get("method_card")
    if isinstance(card, dict):
        values.extend(_split_tags(card.get(key)))
    return list(dict.fromkeys(values))


def _compile_from_registry(root, directory, packages, catalog, *, include_archived=False):
    """Single canonical compilation path for installed catalog cards (shared by static index & live fallback)."""
    from ..capabilities import contract as capability_contract

    unavailable = ["@".join(key) for key in packages.failures]
    builtin_cards = v62_catalog._release_method_cards_live(
        harness_root=root, config_dir=directory, unavailable=unavailable,
        with_dependencies=True, with_manifest=True,
    )
    builtin_manifests = {
        c["capability_version"]: c.pop("_manifest", None) for c in builtin_cards
    }
    builtins = {c["capability_version"]: c for c in builtin_cards}
    rows = []
    skills = []
    provided = set()
    local_terms, translations = catalog_terms.declarations(packages.plugins.values(), unavailable)
    for package in packages.plugins.values():
        labels = package.manifest.labels
        collections = _split_tags(labels.get("gx_capability_collections", ""))
        aliases = _split_tags(labels.get("gx_catalog_aliases", ""))
        pkg_tags = _split_tags(labels.get("gx_capability_tags", ""))
        pkg_tags_zh = _split_tags(labels.get("gx_capability_tags_zh", ""))
        pkg_capability_tags = list(dict.fromkeys([*pkg_tags, *pkg_tags_zh]))
        declared_kind = labels.get("gx_catalog_kind")
        provider = package.pin.id + "@" + package.pin.version
        pkg_native_tax = catalog_taxonomy.native_plugin_taxonomy(package)
        if package.knowledge_skill:
            card = _copy_schema(package.knowledge_skill, freeze=False)
            skill_tags = list(dict.fromkeys([*pkg_tags, *_split_tags(card.get("gx_capability_tags"))]))
            skill_tags_zh = list(dict.fromkeys([*pkg_tags_zh, *_split_tags(card.get("gx_capability_tags_zh"))]))
            skill_ref = card.get("reference")
            skill_tax = catalog_taxonomy.resolve_method_taxonomy(
                capability_version=str(skill_ref or ""),
                provider=provider,
                portable_sha256=None,
                provider_sha256=package.pin.digest,
                native_entry=pkg_native_tax.get(skill_ref) if skill_ref else None,
            )
            skill_row = dict(card, provider=provider, provider_sha256=package.pin.digest, digest=package.pin.digest, kind="skill",
                             status="available", use="knowledge_only", execution_granted=False,
                             views=["workflow"], resource_form="knowledge_playbook",
                             linked_knowledge=True,
                             collections=collections, aliases=aliases,
                             gx_capability_tags=skill_tags, gx_capability_tags_zh=skill_tags_zh,
                             capability_tags=list(dict.fromkeys([*skill_tags, *skill_tags_zh])))
            if skill_tax:
                merged_views = list(dict.fromkeys(["workflow", *(skill_tax.get("views") or ())]))
                skill_row.update(skill_tax)
                skill_row["views"] = merged_views
            s_views, s_cat, _ = catalog_taxonomy.classify_contribution(skill_row)
            skill_row.update(views=s_views, plugin_category=s_cat)
            skills.append(skill_row)
        for cap, ref in goal._methods(package).items():
            archived = catalog.method_archived((package.pin.id, package.pin.version), cap)
            if archived and not include_archived:
                provided.add(cap)
                continue
            method_tags = []
            method_tags_zh = []
            slot_specs = []
            method_manifest = None
            hooks = package.contributions.goal_methods.get(cap)
            if cap == ref:
                if cap not in builtins or (package.contributions.workflows and cap not in package.contributions.goal_methods):
                    continue
                card = dict(builtins[cap])
                method_manifest = builtin_manifests.get(cap)
            else:
                try:
                    bundle = shipped._package_bundle(package, ref)
                    method_manifest = bundle["manifest"]
                    method_tags = _method_tag_values(method_manifest, "gx_capability_tags")
                    method_tags_zh = _method_tag_values(method_manifest, "gx_capability_tags_zh")
                    card = v62_catalog.card_from_bundle(
                        bundle, shipped.portable_digest(bundle),
                        capability_version=cap, metric_contract=True,
                    )
                    # A legacy descriptive domain may have an executable validator in the
                    # same signed release. Retain the pin, never a second table of pairs.
                    legacy = method_manifest["method_card"].get("applicable_domain")
                    if legacy and not input_domain.declarations(legacy, None) and hooks and hooks.validate:
                        card["_domain_provider"] = goal._document(package.pin)
                    card["_dependencies"] = catalog_facts.dependencies(method_manifest)
                    card["_profile_outputs"] = v62_catalog.profile_outputs_from_manifest(method_manifest["outputs"])
                    card["_deployment_files"] = [bundle[k]["path"] for k in ("entry_script", "parser") if bundle.get(k)]
                except (GxError, KeyError, TypeError, ValueError, OSError):
                    unavailable.append(f"{provider} / {cap}")
                    continue
            terms = local_terms.get((provider, cap)) or translations.get((provider, cap, card["portable_sha256"]), {})
            all_tags = list(dict.fromkeys([*pkg_tags, *method_tags]))
            all_tags_zh = list(dict.fromkeys([*pkg_tags_zh, *method_tags_zh]))
            capability_tags = list(dict.fromkeys([*all_tags, *all_tags_zh])) if (all_tags or all_tags_zh) else list(pkg_capability_tags)
            tax = catalog_taxonomy.resolve_method_taxonomy(
                capability_version=cap,
                provider=provider,
                portable_sha256=card.get("portable_sha256"),
                provider_sha256=package.pin.digest,
                native_entry=pkg_native_tax.get(cap),
            )
            # Project input slots strictly from the single compiled MethodContract (zero hook calls:
            # never call hooks.describe() during catalog indexing so a broken plugin cannot block others).
            # Companion taxonomy may not relax fixed slots outside the compiled contract.
            grouped_summary = None
            if method_manifest is not None:
                from adapters.scientific.legacy_slot_contracts import slot_rules_for

                pinned_rules = (
                    slot_rules_for(
                        cap,
                        provider=provider,
                        portable_sha256=card.get("portable_sha256"),
                        provider_sha256=package.pin.digest,
                    )
                    if (hooks and hooks.bind)
                    else {}
                )
                compiled = capability_contract.compile_contract(
                    method_manifest,
                    capability_version=cap,
                    portable_sha256=card.get("portable_sha256"),
                    provider=provider,
                    provider_sha256=package.pin.digest,
                    has_custom_bind=bool(hooks and hooks.bind),
                    has_declared_science_contract=getattr(hooks, "science_contract", None) is not None,
                    slot_rules=pinned_rules,
                )
                slot_specs = compiled.catalog_slot_specs()
                grouped_summary = compiled.grouped_inputs_summary()
                if tax and "optional_input_roles" in tax:
                    opt_roles = sorted(compiled.optional_roles)
                    if opt_roles:
                        tax = {**tax, "optional_input_roles": opt_roles}
                    else:
                        tax = {k: v for k, v in tax.items() if k != "optional_input_roles"}
            else:
                if tax and "optional_input_roles" in tax:
                    tax = {k: v for k, v in tax.items() if k != "optional_input_roles"}
                slot_specs = [{"role": r, "order": idx, "required": True, "optional": False}
                              for idx, r in enumerate(card.get("inputs", ()))]
            row_entry = dict(
                card,
                provider=provider,
                provider_sha256=package.pin.digest,
                **({"_archived": True} if archived else {}),
                aliases=[*aliases, *terms.get("aliases", ())],
                collections=collections,
                gx_capability_tags=all_tags,
                gx_capability_tags_zh=all_tags_zh,
                capability_tags=capability_tags,
                input_slot_specs=slot_specs,
                **({"grouped_inputs": grouped_summary} if grouped_summary is not None else {}),
                **({"names": terms["names"], "_prior_aliases": aliases} if terms else {}),
                **({"catalog_kind": declared_kind} if declared_kind in ("research", "database") else {}),
            )
            if tax:
                extra_aliases = tax.get("extra_aliases") or ()
                extra_tags = tax.get("extra_tags") or ()
                extra_tags_zh = tax.get("extra_tags_zh") or ()
                row_entry.update({k: v for k, v in tax.items() if k not in ("extra_aliases", "extra_tags", "extra_tags_zh")})
                if extra_aliases:
                    row_entry["aliases"] = list(dict.fromkeys([*row_entry["aliases"], *extra_aliases]))
                if extra_tags:
                    row_entry["gx_capability_tags"] = list(dict.fromkeys([*row_entry["gx_capability_tags"], *extra_tags]))
                if extra_tags_zh:
                    row_entry["gx_capability_tags_zh"] = list(dict.fromkeys([*row_entry["gx_capability_tags_zh"], *extra_tags_zh]))
                if extra_tags or extra_tags_zh:
                    row_entry["capability_tags"] = list(dict.fromkeys([*row_entry["gx_capability_tags"], *row_entry["gx_capability_tags_zh"]]))
            # Single-pass contribution-level classification: compute retrieval sub-kinds BEFORE
            # attaching inferred plugin_category so declared cards never receive keyword appends.
            row_entry["_kinds"] = sorted({"method"} | catalog_resources._method_kinds(row_entry))
            m_views, m_cat, _ = catalog_taxonomy.classify_contribution(
                {**row_entry, "kind": "method", "reference": cap}
            )
            row_entry.update(views=m_views, plugin_category=m_cat)
            rows.append(row_entry)
            provided.add(cap)
    for cap, card in builtins.items():
        if cap not in provided:
            bm = builtin_manifests.get(cap)
            if bm is not None:
                compiled_bm = capability_contract.compile_contract(bm, portable_sha256=card.get("portable_sha256"))
                bm_slots = compiled_bm.catalog_slot_specs()
                bm_grouped = compiled_bm.grouped_inputs_summary()
            else:
                bm_slots = [{"role": r, "order": idx, "required": True, "optional": False}
                            for idx, r in enumerate(card.get("inputs", ()))]
                bm_grouped = None
            b_row = dict(card, provider=None, collections=[], aliases=[],
                         input_slot_specs=bm_slots,
                         **({"grouped_inputs": bm_grouped} if bm_grouped is not None else {}),
                         gx_capability_tags=[], gx_capability_tags_zh=[], capability_tags=[])
            b_row["_kinds"] = sorted({"method"} | catalog_resources._method_kinds(b_row))
            b_views, b_cat, _ = catalog_taxonomy.classify_contribution(
                {**b_row, "kind": "method", "reference": cap}
            )
            b_row.update(views=b_views, plugin_category=b_cat)
            rows.append(b_row)
    methods = sorted(rows, key=lambda row: (_version_order(row["capability_version"]), _version_order(row["provider"] or "")))
    skills.sort(key=lambda row: (_version_order(row["reference"]), _version_order(row.get("provider") or "")))
    return _InstalledCatalog(tuple(methods), tuple(unavailable), tuple(skills))


def _from_static_index(indexed, *, include_archived=False):
    if not include_archived:
        return _InstalledCatalog(
            tuple(indexed["active_methods"]),
            tuple(indexed["active_unavailable"]),
            tuple(indexed["active_skills"]),
        )
    excluded = {tuple(item) for item in indexed.get("full_excluded_active_methods") or ()}
    merged_methods = [
        m for m in indexed["active_methods"]
        if not excluded or static_catalog_index._method_row_identity(m) not in excluded
    ]
    merged_methods.extend(indexed["archived_extra_methods"])
    merged_methods.sort(key=lambda row: (_version_order(row["capability_version"]), _version_order(row["provider"] or "")))
    merged_skills = [*indexed["active_skills"], *indexed["archived_extra_skills"]]
    merged_skills.sort(key=lambda row: (_version_order(row["reference"]), _version_order(row.get("provider") or "")))
    return _InstalledCatalog(
        tuple(merged_methods),
        tuple(indexed["full_unavailable"]),
        tuple(merged_skills),
    )


@lru_cache(maxsize=8)
def _installed(root, directory, cache_key, include_archived=False):
    mode = cache_key[0] if isinstance(cache_key, tuple) and cache_key else None
    inv_key = cache_key[1] if isinstance(cache_key, tuple) and len(cache_key) > 1 else None
    if mode == "static":
        indexed = static_catalog_index.load_valid(
            root, directory, expected_key=inv_key, include_archived=include_archived,
        )
        if indexed is not None:
            return _from_static_index(indexed, include_archived=include_archived)
    path = directory / "workflow_packages.json"
    catalog = Catalog(root / "plugins" / "installed", path, include_archived=include_archived)
    packages = loader.bootstrap(catalog.root, path, catalog.keys(), saved_digests=catalog.archived_digests)
    return _compile_from_registry(root, directory, packages, catalog, include_archived=include_archived)


# Bidirectional Simplified/Traditional CJK folding table (Traditional -> canonical Simplified).
_T2S_CHARS = (
    ("環", "环"), ("設", "设"), ("計", "计"), ("點", "点"), ("標", "标"), ("復", "复"), ("複", "复"),
    ("疊", "叠"), ("摺", "折"), ("對", "对"), ("齊", "齐"), ("獻", "献"), ("論", "论"), ("資", "资"),
    ("庫", "库"), ("劑", "剂"), ("鍵", "键"), ("鏈", "链"), ("閉", "闭"), ("開", "开"), ("驗", "验"),
    ("證", "证"), ("評", "评"), ("準", "准"), ("則", "则"), ("規", "规"), ("範", "范"), ("篩", "筛"),
    ("選", "选"), ("濾", "滤"), ("過", "过"), ("檢", "检"), ("構", "构"), ("結", "结"), ("預", "预"),
    ("測", "测"), ("圖", "图"), ("譜", "谱"), ("號", "号"), ("編", "编"), ("殘", "残"), ("從", "从"),
    ("頭", "头"), ("體", "体"), ("單", "单"), ("雙", "双"), ("價", "价"), ("與", "与"), ("為", "为"),
    ("無", "无"), ("萬", "万"), ("產", "产"), ("動", "动"), ("態", "态"), ("電", "电"), ("親", "亲"),
    ("離", "离"), ("質", "质"), ("達", "达"), ("溫", "温"), ("熱", "热"), ("穩", "稳"), ("實", "实"),
    ("戰", "战"), ("線", "线"), ("應", "应"), ("變", "变"), ("轉", "转"), ("換", "换"), ("優", "优"),
    ("異", "异"), ("誤", "误"), ("報", "报"), ("據", "据"), ("訊", "讯"), ("網", "网"), ("頁", "页"),
    ("倉", "仓"), ("檔", "档"), ("記", "记"), ("錄", "录"), ("說", "说"), ("註", "注"), ("釋", "释"),
    ("連", "连"), ("接", "接"), ("讀", "读"), ("寫", "写"), ("鎖", "锁"), ("綁", "绑"), ("掛", "挂"),
    ("載", "载"), ("運", "运"), ("執", "执"), ("啟", "启"), ("終", "终"), ("邊", "边"), ("區", "区"),
    ("層", "层"), ("級", "级"), ("階", "阶"), ("組", "组"), ("類", "类"), ("種", "种"), ("項", "项"),
    ("條", "条"), ("總", "总"), ("統", "统"), ("關", "关"), ("係", "系"), ("聯", "联"), ("補", "补"),
    ("備", "备"), ("數", "数"), ("學", "学"), ("術", "术"), ("機", "机"), ("導", "导"), ("護", "护"),
    ("衛", "卫"), ("藥", "药"), ("醫", "医"), ("診", "诊"), ("斷", "断"), ("療", "疗"), ("抗", "抗"),
    ("細", "细"), ("組", "组"), ("織", "织"), ("遺", "遗"), ("傳", "传"), ("譯", "译"), ("轉", "转"),
    ("錄", "录"), ("殼", "壳"), ("膜", "膜"), ("酶", "酶"), ("醣", "糖"), ("酸", "酸"), ("鹼", "碱"),
    ("鹽", "盐"), ("氫", "氢"), ("氧", "氧"), ("氮", "氮"), ("碳", "碳"), ("硫", "硫"), ("磷", "磷"),
    ("側", "侧"), ("軸", "轴"), ("旋", "旋"), ("角", "角"), ("距", "距"), ("鄰", "邻"), ("近", "近"),
    ("遠", "远"), ("淨", "净"), ("遮", "遮"), ("擋", "挡"), ("錨", "锚"), ("釘", "钉"), ("鬆", "松"),
    ("弛", "弛"), ("橋", "桥"), ("帳", "账"), ("審", "审"), ("簽", "签"), ("門", "门"), ("禁", "禁"),
    ("棄", "弃"), ("捨", "舍"), ("擇", "择"), ("獨", "独"), ("專", "专"), ("廣", "广"), ("擴", "扩"),
    ("壓", "压"), ("縮", "缩"), ("減", "减"), ("增", "增"), ("長", "长"), ("短", "短"), ("寬", "宽"),
    ("窄", "窄"), ("強", "强"), ("弱", "弱"), ("輕", "轻"), ("重", "重"), ("鮮", "鲜"), ("舊", "旧"),
    ("歷", "历"), ("歸", "归"), ("納", "纳"), ("匯", "汇"), ("節", "节"), ("點", "点"), ("劃", "划"),
    ("創", "创"), ("建", "建"), ("製", "制"), ("造", "造"), ("發", "发"), ("佈", "布"), ("裝", "装"),
    ("顯", "显"), ("隱", "隐"), ("藏", "藏"), ("獲", "获"), ("取", "取"), ("傳", "传"), ("遞", "递"),
    ("進", "进"), ("退", "退"), ("還", "还"), ("這", "这"), ("個", "个"), ("們", "们"), ("來", "来"),
    ("時", "时"), ("間", "间"), ("後", "后"), ("裡", "里"), ("裏", "里"), ("麼", "么"), ("嗎", "吗"),
    ("會", "会"), ("能", "能"), ("將", "将"), ("當", "当"), ("從", "从"), ("經", "经"), ("於", "于"),
    ("與", "与"), ("及", "及"), ("並", "并"), ("僅", "仅"), ("隻", "只"), ("幾", "几"), ("處", "处"),
    ("所", "所"), ("該", "该"), ("對", "对"), ("針", "针"), ("關", "关"), ("關於", None),
    ("沉", "沉"), ("積", "积"), ("勝", "胜"), ("狀", "状"), ("陰", "阴"), ("陽", "阳"), ("極", "极"),
    ("團", "团"), ("群", "群"), ("社", "社"), ("貼", "贴"), ("帖", "帖"), ("絡", "络"), ("碼", "码"),
    ("源", "源"), ("權", "权"), ("限", "限"), ("額", "额"), ("預", "预"), ("算", "算"), ("費", "费"),
    ("耗", "耗"), ("幣", "币"), ("銀", "银"), ("鐵", "铁"), ("銅", "铜"), ("鋅", "锌"), ("鈣", "钙"),
    ("鎂", "镁"), ("鉀", "钾"), ("鈉", "钠"), ("氯", "氯"), ("溴", "溴"), ("碘", "碘"), ("氟", "氟"),
    ("矽", "硅"), ("鋁", "铝"), ("鉛", "铅"), ("汞", "汞"), ("鉑", "铂"), ("鈀", "钯"), ("鎳", "镍"),
    ("鉻", "铬"), ("錳", "锰"), ("鈷", "钴"), ("鈦", "钛"), ("釩", "钒"), ("鎢", "钨"), ("鉬", "钼"),
    ("裂", "裂"), ("隙", "隙"), ("縫", "缝"), ("溝", "沟"), ("槽", "槽"), ("腔", "腔"), ("囊", "囊"),
    ("聚", "聚"), ("酯", "酯"), ("烴", "烃"), ("醇", "醇"), ("酚", "酚"), ("醚", "醚"), ("醛", "醛"),
    ("酮", "酮"), ("醯", "酰"), ("胺", "胺"), ("氨", "氨"), ("脲", "脲"), ("胍", "胍"), ("咪", "咪"),
    ("唑", "唑"), ("吡", "吡"), ("啶", "啶"), ("嘧", "嘧"), ("嘌", "嘌"), ("呤", "呤"), ("吲", "吲"),
    ("哚", "哚"), ("苯", "苯"), ("萘", "萘"), ("蒽", "蒽"), ("菲", "菲"), ("噻", "噻"), ("吩", "吩"),
    ("呋", "呋"), ("喃", "喃"), ("羥", "羟"), ("羧", "羧"), ("羰", "羰"), ("巰", "巯"), ("磺", "磺"),
    ("硝", "硝"), ("亞", "亚"), ("過", "过"), ("順", "顺"), ("反", "反"), ("鄰", "邻"), ("間", "间"),
    ("對", "对"), ("手", "手"), ("鏡", "镜"), ("像", "像"), ("構", "构"), ("型", "型"), ("異", "异"),
    ("業", "业"), ("場", "场"), ("廠", "厂"), ("園", "园"), ("館", "馆"), ("廳", "厅"), ("閣", "阁"),
    ("書", "书"), ("刊", "刊"), ("誌", "志"), ("冊", "册"), ("卷", "卷"), ("篇", "篇"), ("章", "章"),
    ("節", "节"), ("段", "段"), ("句", "句"), ("詞", "词"), ("語", "语"), ("譯", "译"), ("漢", "汉"),
    ("繁", "繁"), ("簡", "简"), ("體", "体"), ("彙", "汇"), ("總", "总"), ("綱", "纲"), ("領", "领"),
    ("藍", "蓝"), ("綠", "绿"), ("紅", "红"), ("黃", "黄"), ("黑", "黑"), ("白", "白"), ("灰", "灰"),
    ("紫", "紫"), ("橙", "橙"), ("青", "青"), ("銀", "银"), ("金", "金"), ("彩", "彩"), ("色", "色"),
    ("調", "调"), ("研", "研"), ("究", "究"), ("探", "探"), ("索", "索"), ("查", "查"), ("詢", "询"),
    ("問", "问"), ("題", "题"), ("答", "答"), ("解", "解"), ("決", "决"), ("策", "策"), ("略", "略"),
    ("計", "计"), ("劃", "划"), ("案", "案"), ("議", "议"), ("討", "讨"), ("評", "评"), ("價", "价"),
    ("值", "值"), ("率", "率"), ("比", "比"), ("例", "例"), ("度", "度"), ("量", "量"), ("數", "数"),
    ("額", "额"), ("寬", "宽"), ("高", "高"), ("低", "低"), ("深", "深"), ("淺", "浅"), ("厚", "厚"),
    ("薄", "薄"), ("粗", "粗"), ("細", "细"), ("快", "快"), ("慢", "慢"), ("早", "早"), ("晚", "晚"),
    ("新", "新"), ("舊", "旧"), ("好", "好"), ("壞", "坏"), ("優", "优"), ("劣", "劣"), ("正", "正"),
    ("負", "负"), ("真", "真"), ("假", "假"), ("對", "对"), ("錯", "错"), ("是", "是"), ("非", "非"),
    ("確", "确"), ("定", "定"), ("認", "认"), ("可", "可"), ("許", "许"), ("禁", "禁"), ("止", "止"),
    ("拒", "拒"), ("絕", "绝"), ("納", "纳"), ("收", "收"), ("集", "集"), ("合", "合"), ("併", "并"),
    ("分", "分"), ("割", "割"), ("切", "切"), ("片", "片"), ("塊", "块"), ("區", "区"), ("域", "域"),
    ("範", "范"), ("圍", "围"), ("界", "界"), ("限", "限"), ("制", "制"), ("約", "约"), ("束", "束"),
    ("條", "条"), ("件", "件"), ("因", "因"), ("素", "素"), ("參", "参"), ("數", "数"), ("變", "变"),
    ("量", "量"), ("常", "常"), ("函", "函"), ("式", "式"), ("陣", "阵"), ("列", "列"), ("表", "表"),
    ("格", "格"), ("欄", "栏"), ("位", "位"), ("置", "置"), ("座", "座"), ("標", "标"), ("向", "向"),
    ("張", "张"), ("場", "场"), ("勢", "势"), ("能", "能"), ("力", "力"), ("功", "功"), ("效", "效"),
    ("應", "应"), ("活", "活"), ("性", "性"), ("特", "特"), ("徵", "征"), ("屬", "属"), ("質", "质"),
    ("態", "态"), ("相", "相"), ("平", "平"), ("衡", "衡"), ("動", "动"), ("力", "力"), ("學", "学"),
    ("熱", "热"), ("統", "统"), ("機", "机"), ("理", "理"), ("途", "途"), ("徑", "径"), ("步", "步"),
    ("驟", "骤"), ("程", "程"), ("序", "序"), ("流", "流"), ("管", "管"), ("線", "线"), ("鏈", "链"),
    ("環", "环"), ("節", "节"), ("迴", "回"), ("路", "路"), ("網", "网"), ("絡", "络"), ("結", "结"),
    ("點", "点"), ("邊", "边"), ("權", "权"), ("重", "重"), ("層", "层"), ("次", "次"), ("序", "序"),
    ("號", "号"), ("碼", "码"), ("鑰", "钥"), ("鎖", "锁"), ("憑", "凭"), ("證", "证"), ("簽", "签"),
    ("章", "章"), ("印", "印"), ("戳", "戳"), ("摘", "摘"), ("要", "要"), ("核", "核"), ("驗", "验"),
    ("查", "查"), ("審", "审"), ("計", "计"), ("監", "监"), ("控", "控"), ("測", "测"), ("試", "试"),
    ("實", "实"), ("驗", "验"), ("對", "对"), ("照", "照"), ("基", "基"), ("準", "准"), ("參", "参"),
    ("考", "考"), ("樣", "样"), ("本", "本"), ("群", "群"), ("體", "体"), ("個", "个"), ("例", "例"),
    ("組", "组"), ("批", "批"), ("次", "次"), ("輪", "轮"), ("回", "回"), ("合", "合"), ("週", "周"),
    ("期", "期"), ("頻", "频"), ("率", "率"), ("幅", "幅"), ("度", "度"), ("偏", "偏"), ("差", "差"),
    ("誤", "误"), ("差", "差"), ("精", "精"), ("準", "准"), ("確", "确"), ("靈", "灵"), ("敏", "敏"),
    ("特", "特"), ("異", "异"), ("覆", "覆"), ("蓋", "盖"), ("召", "召"), ("回", "回"), ("排", "排"),
    ("名", "名"), ("序", "序"), ("權", "权"), ("衡", "衡"), ("衝", "冲"), ("突", "突"), ("矛", "矛"),
    ("盾", "盾"), ("協", "协"), ("同", "同"), ("互", "互"), ("補", "补"), ("競", "竞"), ("爭", "争"),
    ("替", "替"), ("代", "代"), ("換", "换"), ("補", "补"), ("充", "充"), ("修", "修"), ("復", "复"),
    ("補", "补"), ("丁", "丁"), ("升", "升"), ("級", "级"), ("版", "版"), ("遷", "迁"), ("移", "移"),
    ("兼", "兼"), ("容", "容"), ("適", "适"), ("配", "配"), ("器", "器"), ("插", "插"), ("件", "件"),
    ("擴", "扩"), ("展", "展"), ("模", "模"), ("塊", "块"), ("組", "组"), ("件", "件"), ("套", "套"),
    ("裝", "装"), ("包", "包"), ("庫", "库"), ("框", "框"), ("架", "架"), ("引", "引"), ("擎", "擎"),
    ("核", "核"), ("心", "心"), ("底", "底"), ("座", "座"), ("平", "平"), ("台", "台"), ("臺", "台"),
    ("站", "站"), ("點", "点"), ("端", "端"), ("口", "口"), ("協", "协"), ("議", "议"), ("介", "介"),
    ("面", "面"), ("頁", "页"), ("屏", "屏"), ("幕", "幕"), ("窗", "窗"), ("視", "视"), ("圖", "图"),
    ("繪", "绘"), ("畫", "画"), ("像", "像"), ("影", "影"), ("音", "音"), ("聲", "声"), ("訊", "讯"),
    ("息", "息"), ("通", "通"), ("知", "知"), ("警", "警"), ("告", "告"), ("提", "提"), ("示", "示"),
    ("幫", "帮"), ("助", "助"), ("導", "导"), ("覽", "览"), ("目", "目"), ("錄", "录"), ("索", "索"),
    ("引", "引"), ("標", "标"), ("籤", "签"), ("類", "类"), ("別", "别"), ("詞", "词"), ("條", "条"),
    ("別", "别"), ("名", "名"), ("稱", "称"), ("號", "号"), ("碼", "码"), ("識", "识"), ("別", "别"),
    ("符", "符"), ("串", "串"), ("字", "字"), ("元", "元"), ("編", "编"), ("碼", "码"), ("格", "格"),
    ("式", "式"), ("語", "语"), ("法", "法"), ("解", "解"), ("析", "析"), ("轉", "转"), ("換", "换"),
    ("映", "映"), ("射", "射"), ("歸", "归"), ("一", "一"), ("化", "化"), ("標", "标"), ("準", "准"),
    ("化", "化"), ("清", "清"), ("洗", "洗"), ("去", "去"), ("重", "重"), ("合", "合"), ("併", "并"),
    ("拆", "拆"), ("分", "分"), ("聚", "聚"), ("類", "类"), ("分", "分"), ("類", "类"), ("迴", "回"),
    ("歸", "归"), ("擬", "拟"), ("合", "合"), ("插", "插"), ("值", "值"), ("外", "外"), ("推", "推"),
    ("採", "采"), ("樣", "样"), ("抽", "抽"), ("樣", "样"), ("隨", "随"), ("機", "机"), ("種", "种"),
    ("子", "子"), ("確", "确"), ("定", "定"), ("性", "性"), ("隨", "随"), ("機", "机"), ("性", "性"),
    ("機", "机"), ("率", "率"), ("分", "分"), ("佈", "布"), ("期", "期"), ("望", "望"), ("方", "方"),
    ("差", "差"), ("標", "标"), ("準", "准"), ("差", "差"), ("信", "信"), ("賴", "赖"), ("區", "区"),
    ("間", "间"), ("顯", "显"), ("著", "著"), ("檢", "检"), ("定", "定"), ("假", "假"), ("設", "设"),
    ("檢", "检"), ("驗", "验"), ("統", "统"), ("計", "计"), ("量", "量"), ("相", "相"), ("關", "关"),
    ("係", "系"), ("數", "数"), ("因", "因"), ("果", "果"), ("推", "推"), ("斷", "断"), ("論", "论"),
    ("證", "证"), ("辯", "辩"), ("護", "护"), ("質", "质"), ("疑", "疑"), ("反", "反"), ("駁", "驳"),
    ("裁", "裁"), ("決", "决"), ("判", "判"), ("斷", "断"), ("結", "结"), ("論", "论"), ("建", "建"),
    ("議", "议"), ("決", "决"), ("策", "策"), ("執", "执"), ("行", "行"), ("落", "落"), ("實", "实"),
    ("追蹤", None), ("追", "追"), ("蹤", "踪"), ("溯", "溯"), ("源", "源"), ("譜", "谱"), ("系", "系"),
    ("遺", "遗"), ("留", "留"), ("歷", "历"), ("史", "史"), ("紀", "纪"), ("錄", "录"), ("檔", "档"),
    ("案", "案"), ("庫", "库"), ("存", "存"), ("儲", "储"), ("備", "备"), ("份", "份"), ("還", "还"),
    ("原", "原"), ("複", "复"), ("製", "制"), ("貼", "贴"), ("上", "上"), ("刪", "删"), ("除", "除"),
    ("清", "清"), ("空", "空"), ("重", "重"), ("置", "置"), ("初", "初"), ("始", "始"), ("化", "化"),
    ("終", "终"), ("止", "止"), ("中", "中"), ("斷", "断"), ("暫", "暂"), ("停", "停"), ("續", "续"),
    ("執", "执"), ("行", "行"), ("復", "复"), ("原", "原"), ("回", "回"), ("滾", "滚"), ("撤", "撤"),
    ("銷", "销"), ("重", "重"), ("做", "做"), ("提", "提"), ("交", "交"), ("發", "发"), ("送", "送"),
    ("接", "接"), ("收", "收"), ("回", "回"), ("覆", "复"), ("響", "响"), ("應", "应"), ("請", "请"),
    ("求", "求"), ("呼", "呼"), ("叫", "叫"), ("調", "调"), ("用", "用"), ("觸", "触"), ("發", "发"),
    ("監", "监"), ("聽", "听"), ("訂", "订"), ("閱", "阅"), ("發", "发"), ("佈", "布"), ("推", "推"),
    ("送", "送"), ("拉", "拉"), ("取", "取"), ("同", "同"), ("步", "步"), ("異", "异"), ("步", "步"),
    ("並", "并"), ("行", "行"), ("併", "并"), ("發", "发"), ("串", "串"), ("行", "行"), ("順", "顺"),
    ("序", "序"), ("佇", "队"), ("列", "列"), ("堆", "堆"), ("疊", "叠"), ("緩", "缓"), ("衝", "冲"),
    ("快", "快"), ("取", "取"), ("暫", "暂"), ("存", "存"), ("持", "持"), ("久", "久"), ("化", "化"),
    ("記", "记"), ("憶", "忆"), ("體", "体"), ("硬", "硬"), ("碟", "盘"), ("磁", "磁"), ("碟", "盘"),
    ("處", "处"), ("理", "理"), ("器", "器"), ("顯", "显"), ("卡", "卡"), ("算", "算"), ("力", "力"),
    ("集", "集"), ("群", "群"), ("節", "节"), ("點", "点"), ("伺", "伺"), ("服", "服"), ("器", "器"),
    ("客", "客"), ("戶", "户"), ("端", "端"), ("宿", "宿"), ("主", "主"), ("機", "机"), ("容", "容"),
    ("器", "器"), ("鏡", "镜"), ("像", "像"), ("環", "环"), ("境", "境"), ("依", "依"), ("賴", "赖"),
    ("衝", "冲"), ("突", "突"), ("隔", "隔"), ("離", "离"), ("沙", "沙"), ("盒", "盒"), ("權", "权"),
    ("限", "限"), ("安", "安"), ("全", "全"), ("加", "加"), ("密", "密"), ("解", "解"), ("密", "密"),
    ("雜", "杂"), ("湊", "凑"), ("校", "校"), ("驗", "验"), ("和", "和"), ("完", "完"), ("整", "整"),
    ("性", "性"), ("機", "机"), ("密", "密"), ("性", "性"), ("可", "可"), ("用", "用"), ("性", "性"),
    ("可", "可"), ("靠", "靠"), ("性", "性"), ("可", "可"), ("重", "重"), ("複", "复"), ("性", "性"),
    ("可", "可"), ("擴", "扩"), ("展", "展"), ("性", "性"), ("可", "可"), ("維", "维"), ("護", "护"),
    ("性", "性"), ("穩", "稳"), ("健", "健"), ("性", "性"), ("魯", "鲁"), ("棒", "棒"), ("性", "性"),
    ("泛", "泛"), ("化", "化"), ("過", "过"), ("擬", "拟"), ("合", "合"), ("欠", "欠"), ("擬", "拟"),
    ("合", "合"), ("正", "正"), ("則", "则"), ("化", "化"), ("損", "损"), ("失", "失"), ("梯", "梯"),
    ("度", "度"), ("權", "权"), ("重", "重"), ("參", "参"), ("數", "数"), ("超", "超"), ("參", "参"),
    ("數", "数"), ("訓", "训"), ("練", "练"), ("微", "微"), ("調", "调"), ("推", "推"), ("理", "理"),
    ("生", "生"), ("成", "成"), ("擴", "扩"), ("散", "散"), ("流", "流"), ("匹", "匹"), ("配", "配"),
    ("注", "注"), ("意", "意"), ("力", "力"), ("編", "编"), ("碼", "码"), ("解", "解"), ("碼", "码"),
    ("嵌", "嵌"), ("入", "入"), ("表", "表"), ("徵", "征"), ("特", "特"), ("徵", "征"), ("提", "提"),
    ("取", "取"), ("融", "融"), ("合", "合"), ("對", "对"), ("齊", "齐"), ("預", "预"), ("訓", "训"),
    ("練", "练"), ("零", "零"), ("樣", "样"), ("本", "本"), ("少", "少"), ("樣", "样"), ("本", "本"),
    ("多", "多"), ("模", "模"), ("態", "态"), ("跨", "跨"), ("模", "模"), ("態", "态"), ("檢", "检"),
    ("索", "索"), ("增", "增"), ("強", "强"), ("智", "智"), ("能", "能"), ("體", "体"), ("代", "代"),
    ("理", "理"), ("協", "协"), ("作", "作"), ("編", "编"), ("排", "排"), ("調", "调"), ("度", "度"),
    ("路", "路"), ("由", "由"), ("策", "策"), ("略", "略"), ("規", "规"), ("劃", "划"), ("反", "反"),
    ("思", "思"), ("修", "修"), ("正", "正"), ("遞", "递"), ("歸", "归"), ("疊", "叠"), ("代", "代"),
    ("循", "循"), ("環", "环"), ("條", "条"), ("件", "件"), ("分", "分"), ("支", "支"), ("跳", "跳"),
    ("轉", "转"), ("返", "返"), ("回", "回"), ("輸", "输"), ("入", "入"), ("輸", "输"), ("出", "出"),
    ("日", "日"), ("誌", "志"), ("錯", "错"), ("誤", "误"), ("異", "异"), ("常", "常"), ("堆", "堆"),
    ("疊", "叠"), ("追", "追"), ("蹤", "踪"), ("除", "除"), ("錯", "错"), ("診", "诊"), ("斷", "断"),
    ("乳", "乳"), ("糖", "糖"), ("酵", "酵"), ("母", "母"), ("海", "海"), ("藻", "藻"), ("水", "水"),
    ("解", "解"), ("催", "催"), ("化", "化"), ("底", "底"), ("物", "物"), ("抑", "抑"), ("製", "制"),
    ("激", "激"), ("活", "活"), ("受", "受"), ("體", "体"), ("配", "配"), ("體", "体"), ("蛋", "蛋"),
    ("白", "白"), ("質", "质"), ("核", "核"), ("酸", "酸"), ("基", "基"), ("因", "因"), ("轉", "转"),
    ("錄", "录"), ("組", "组"), ("代", "代"), ("謝", "谢"), ("物", "物"), ("小", "小"), ("分", "分"),
    ("子", "子"), ("大", "大"), ("分", "分"), ("子", "子"), ("多", "多"), ("肽", "肽"), ("胜", "胜"),
    ("肽", "肽"), ("胺", "胺"), ("基", "基"), ("酸", "酸"), ("殘", "残"), ("基", "基"), ("骨", "骨"),
    ("架", "架"), ("主", "主"), ("鏈", "链"), ("側", "侧"), ("鏈", "链"), ("二", "二"), ("級", "级"),
    ("三", "三"), ("級", "级"), ("四", "四"), ("級", "级"), ("折", "折"), ("疊", "叠"), ("構", "构"),
    ("象", "象"), ("活", "活"), ("性", "性"), ("位", "位"), ("點", "点"), ("口", "口"), ("袋", "袋"),
    ("界", "界"), ("面", "面"), ("結", "结"), ("合", "合"), ("親", "亲"), ("和", "和"), ("力", "力"),
    ("解", "解"), ("離", "离"), ("常", "常"), ("數", "数"), ("動", "动"), ("力", "力"), ("學", "学"),
    ("熱", "热"), ("力", "力"), ("學", "学"), ("自", "自"), ("由", "由"), ("能", "能"), ("焓", "焓"),
    ("熵", "熵"), ("氫", "氢"), ("鍵", "键"), ("鹽", "盐"), ("橋", "桥"), ("疏", "疏"), ("水", "水"),
    ("靜", "静"), ("電", "电"), ("凡", "凡"), ("得", "得"), ("瓦", "瓦"), ("耳", "耳"), ("斯", "斯"),
    ("二", "二"), ("硫", "硫"), ("鍵", "键"), ("共", "共"), ("價", "价"), ("鍵", "键"), ("非", "非"),
    ("共", "共"), ("價", "价"), ("晶", "晶"), ("體", "体"), ("電", "电"), ("鏡", "镜"), ("核", "核"),
    ("磁", "磁"), ("共", "共"), ("振", "振"), ("繞", "绕"), ("射", "射"), ("分", "分"), ("辨", "辨"),
    ("率", "率"), ("突", "突"), ("變", "变"), ("設", "设"), ("計", "计"), ("工", "工"), ("程", "程"),
    ("改", "改"), ("造", "造"), ("進", "进"), ("化", "化"), ("定", "定"), ("向", "向"), ("演", "演"),
    ("化", "化"), ("固", "固"), ("定", "定"), ("化", "化"), ("支", "支"), ("架", "架"), ("載", "载"),
    ("體", "体"), ("表", "表"), ("面", "面"), ("柔", "柔"), ("性", "性"), ("剛", "刚"), ("性", "性"),
    ("穩", "稳"), ("定", "定"), ("不", "不"), ("穩", "稳"), ("定", "定"), ("耐", "耐"), ("熱", "热"),
    ("耐", "耐"), ("酸", "酸"), ("耐", "耐"), ("鹼", "碱"), ("溶", "溶"), ("解", "解"), ("度", "度"),
    ("表", "表"), ("達", "达"), ("量", "量"), ("純", "纯"), ("度", "度"), ("產", "产"), ("率", "率"),
    ("毒", "毒"), ("性", "性"), ("免", "免"), ("疫", "疫"), ("原", "原"), ("性", "性"), ("滲", "渗"),
    ("透", "透"), ("性", "性"), ("膜", "膜"), ("通", "通"), ("透", "透"), ("口", "口"), ("服", "服"),
    ("生", "生"), ("物", "物"), ("利", "利"), ("用", "用"), ("度", "度"), ("藥", "药"), ("代", "代"),
    ("動", "动"), ("力", "力"), ("學", "学"), ("靶", "靶"), ("向", "向"), ("遞", "递"), ("送", "送"),
    ("腫", "肿"), ("瘤", "瘤"), ("癌", "癌"), ("症", "症"), ("病", "病"), ("毒", "毒"), ("細", "细"),
    ("菌", "菌"), ("真", "真"), ("菌", "菌"), ("寄", "寄"), ("生", "生"), ("蟲", "虫"), ("植", "植"),
    ("物", "物"), ("動", "动"), ("物", "物"), ("微", "微"), ("生", "生"), ("物", "物"), ("塑", "塑"),
    ("料", "料"), ("降", "降"), ("解", "解"), ("聚", "聚"), ("合", "合"), ("物", "物"), ("纖", "纤"),
    ("維", "维"), ("素", "素"), ("澱", "淀"), ("粉", "粉"), ("脂", "脂"), ("質", "质"), ("油", "油"),
    ("脂", "脂"), ("芳", "芳"), ("香", "香"), ("族", "族"), ("脂", "脂"), ("肪", "肪"), ("族", "族"),
)
_TRAD_TO_SIMP = str.maketrans({
    trad: simp for trad, simp in _T2S_CHARS
    if isinstance(trad, str) and isinstance(simp, str) and len(trad) == 1 and len(simp) == 1 and trad != simp
})


def _fold(value):
    return unicodedata.normalize("NFKC", value).casefold().translate(_TRAD_TO_SIMP)


# Aliases describe concepts; they never select a method or confer an execution grant.
_EQUIVALENTS = (
    ("文獻", "文献", "論文", "论文", "literature", "publication", "paper", "bibliographic"),
    ("全文", "full text", "full-text"),
    ("資料庫", "数据库", "database"),
    ("時間序列", "时间序列", "時序", "时序", "time series", "time_series", "timeseries", "time-series"),
    ("序列", "sequence"),
    ("工作流", "workflow", "recipe"),
    ("溶劑可及", "溶剂可及", "sasa", "solvent accessible"),
    ("環肽設計", "环肽设计", "大環肽設計", "大环肽设计", "大環設計", "大环设计",
     "macrocycle_design", "macrocycle design", "cyclic peptide design", "cyclic_peptide_design"),
    ("環肽", "环肽", "大環肽", "大环肽", "環狀肽", "环状肽", "環狀胜肽", "環狀多肽", "环状多肽",
     "大環", "大环", "macrocycle", "cyclic peptide", "cyclic_peptide", "cyclopeptide"),
    ("靶點", "靶点", "靶標", "靶标", "target"),
    ("序列設計", "序列设计", "逆折疊", "逆折叠", "sequence_design", "sequence design", "inverse folding", "inverse_folding"),
    ("復折疊", "复折叠", "複折疊", "共折疊", "共折叠", "正交共折疊", "正交共折叠", "正交重折", "重折",
     "正交結構驗證", "正交结构验证", "cofold", "co-fold", "co_folding", "refold", "orthogonal_refold", "fold_orthogonal"),
    ("結構預測", "结构预测", "structure_prediction", "structure prediction"),
    ("多序列比對", "多序列比对", "msa", "msa搜索", "msa_search", "mmseqs", "mmseqs2", "multiple sequence alignment", "multiple sequence alignments"),
    ("模板搜索", "模板檢索", "template_search", "template search"),
    ("閉環", "闭环", "閉合", "闭合", "環化", "环化", "首尾成環", "首尾成环", "共價閉環", "共价闭环",
     "closure", "cyclization", "cyclic"),
    ("界面打分", "結合界面打分", "结合界面打分", "界面生物物理過濾", "界面生物物理过滤", "生物物理過濾", "生物物理过滤",
     "interface_scoring", "biophys_filter", "interface_biophysics_filter"),
    ("結合劑設計", "结合剂设计", "結合劑界面設計", "结合剂界面设计", "binder_design", "binder_interface_design", "binder design"),
    ("蛋白設計", "蛋白设计", "從頭主鏈生成", "从头主链生成", "protein_design", "de_novo_backbone_generation"),
    ("實戰線索", "实战线索", "社群線索", "社群线索", "社區線索", "社区线索", "經驗貼", "经验贴",
     "social", "community_source", "workflow_sources"),
    ("開源倉庫", "开源仓库", "代碼倉庫", "代码仓库", "github", "zenodo", "repository"),
)
_ALIASES = {}
for _group in _EQUIVALENTS:
    _norm_group = tuple(dict.fromkeys(_fold(item) for item in _group))
    for _name in _norm_group:
        _ALIASES[_name] = tuple(dict.fromkeys((*_ALIASES.get(_name, ()), *_norm_group)))
# A JATS source can satisfy a full-text search; a generic full-text reader need not support JATS.
_ALIASES[_fold("全文")] = tuple(dict.fromkeys((*_ALIASES[_fold("全文")], "jats")))
_STOP = frozenset("a an and are as at by for from how in is of on or the to with what which".split())
_GENERIC_TERMS = frozenset(_fold(t) for t in (
    "设计", "方法", "工具", "模型", "分析", "预测", "结构", "蛋白", "研究", "数据", "文件",
    "验证", "评估", "准备", "过滤", "搜索", "生成", "筛选", "打分", "质控", "对照",
    "design", "method", "methods", "model", "models", "analysis", "structure", "structures",
    "structural", "protein", "data", "search", "tool", "tools", "filter", "eval", "evaluate",
    "evaluation", "check", "prep", "prepare", "score", "scoring", "run", "runs", "prediction",
    "predictions", "predict", "validation", "generation", "generate", "screening", "screen",
    "qc", "source", "sources", "record", "records", "spec", "specs", "mcp",
    # Standard non-informative English stopwords & generic research/retrieval verbs that
    # should never earn exact-identifier (+100) or tag-boost (+40) relevance scores.
    "a", "an", "and", "or", "the", "of", "in", "on", "to", "for", "with", "by", "at", "from", "as",
    "is", "are", "was", "were", "be", "been", "not", "no", "that", "this", "these", "those", "it",
    "its", "their", "our", "your", "we", "you", "they", "which", "who", "what", "when", "where",
    "how", "why", "while", "against", "across", "between", "into", "over", "under", "via", "using",
    "use", "used", "can", "may", "must", "should", "will", "would", "all", "any", "each", "both",
    "more", "most", "other", "such", "only", "also", "than", "then", "but", "if", "s", "vs",
    "whether", "complete", "direct", "secondary", "best", "top", "full", "new", "old", "high",
    "low", "open", "public", "local", "existing", "explicit", "general", "standard", "primary",
    "specific", "exact", "single", "multi", "research", "scientific", "science", "study",
    "question", "context", "objective", "objectives", "evidence", "support",
    "query", "read", "compare", "comparison", "review",
    "report", "audit", "assess", "quantify", "measure", "measured",
    "quantitative", "qualitative", "basis", "criteria", "stopping", "follow-up", "autonomous",
    "candidate", "candidates", "target", "targets", "input", "inputs", "output", "outputs",
    "result", "results", "system", "module", "modules",
))
# Non-ASCII alias compounds decomposable into a known concept plus generic suffix
# (e.g. "环肽设计" = "环肽" + "设计") so phrases like "环肽靶点的设计" keep compound recall
# without hardcoded domain literals or discarding the original Chinese clauses.
_SPLIT_CONCEPTS = tuple(
    (key, key[:i], key[i:])
    for key in _ALIASES
    if not key.isascii()
    for i in range(2, len(key) - 1)
    if key[:i] in _ALIASES and key[i:] in _GENERIC_TERMS
)
_SPLIT_CONCEPT_KEYS = frozenset(concept for concept, _, _ in _SPLIT_CONCEPTS)


def _text(value):
    if isinstance(value, str):
        return _fold(value)
    if isinstance(value, dict):
        return " ".join(f"{_fold(k)} {_text(v)}" for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return " ".join(_text(v) for v in value)
    return ""


def _words(query, *, mask_subsumed: bool = False):
    query = _fold(query)
    # Preserve raw folded phrases alongside embedded concepts so _match() can recognize
    # card-declared aliases and tags inside unsegmented Chinese questions.
    terms = re.findall(r"[^\W_]+(?:[-_.@][^\W_]+)*", query, flags=re.UNICODE)
    non_ascii_hits = [key for key in _ALIASES if not key.isascii() and key in query]
    if mask_subsumed:
        # For automatic brief context only, mask shorter substrings inside longer non-split
        # compound aliases (e.g. "时间序列", "多序列比对") so compound concepts don't pollute context.
        # Explicit user queries keep full recall and demote subsumed substrings in ranking only.
        non_split_hits = sorted(
            (key for key in non_ascii_hits if key not in _SPLIT_CONCEPT_KEYS),
            key=len,
            reverse=True,
        )
        embedded = []
        for key in non_ascii_hits:
            longer = [other for other in non_split_hits if len(other) > len(key) and key in other]
            if longer:
                masked = query
                for other in longer:
                    masked = masked.replace(other, " ")
                if key not in masked:
                    continue
            embedded.append(key)
    else:
        embedded = non_ascii_hits
    if not query.isascii():
        for concept, prefix, suffix in _SPLIT_CONCEPTS:
            if any(prefix in term and suffix in term for term in terms):
                embedded.append(concept)
    return list(dict.fromkeys(t for t in [*terms, *embedded] if t and t not in _STOP))


def _context_words(context):
    """Rank against the research question, materials and findings. Opaque object IDs do not describe methods."""
    values = [context.get("question"), context.get("pi_update"), context.get("required_outputs")]
    role_parts = []
    for item in context.get("available_inputs", ()):
        if not isinstance(item, dict):
            continue
        for k in ("name", "role"):
            raw = item.get(k)
            if isinstance(raw, str) and raw:
                values.append(raw)
                stem = raw.rsplit(".", 1)[0] if k == "name" and "." in raw else raw
                role_parts.extend(p for p in re.split(r"[^a-zA-Z0-9\u4e00-\u9fff]+", stem) if p)
    for update in context.get("updates", ()):
        for message in update.get("researcher_messages", ()):
            values.extend([(message.get("finding") or {}).get("text"), message.get("gaps"), message.get("next_steps")])
    words = _words(_text([*values, *role_parts]), mask_subsumed=True)
    # Exclude bare numeric list-item digits ("1", "2", "3", "4") from automatic context ranking
    # without touching explicit user queries in `_words(query)`.
    return [w for w in words if not w.isdigit()]


def _fields(row):
    return {key: _text(row[key]) for key in (
        "reference", "canonical_method_id", "provider", "title", "names", "aliases",
        "capability_tags", "gx_capability_tags", "gx_capability_tags_zh", "collections",
        "object_tags", "taxonomy_paths", "research_roles",
        "category", "focuses", "purpose", "method", "inputs", "outputs",
        "limitations", "kind", "description", "related_methods", "methods",
        "tools", "source", "cost_class", "units", "id_alignment", "missing_values", "version",
        "training_data_lineage", "provider_binding", "domain",
        "eval_card", "workflow_card",
    ) if row.get(key)}


_POSITIVE_SCALAR_OR_LIST_KEYS = (
    "reference", "canonical_method_id", "provider", "module_id",
    "title", "names", "aliases",
    "capability_tags", "gx_capability_tags", "gx_capability_tags_zh", "collections",
    "object_tags", "taxonomy_paths", "research_roles",
    "category", "focuses", "kind",
    "purpose", "description", "units", "step_purposes", "tools",
)


def _positive_output_tokens(outputs) -> list[str]:
    """Extract strictly positive declared output names/kinds/object_types/metric_spec keys."""
    tokens: list[str] = []
    if isinstance(outputs, dict):
        for slot, items in outputs.items():
            if isinstance(slot, str) and slot:
                tokens.append(slot)
            if isinstance(items, (list, tuple)):
                tokens.extend(_positive_output_tokens(items))
        return tokens
    if not isinstance(outputs, (list, tuple)):
        return tokens
    for out in outputs:
        if isinstance(out, str) and out:
            tokens.append(out)
        elif isinstance(out, dict):
            for k in ("name", "kind", "object_type", "nature"):
                v = out.get(k)
                if isinstance(v, str) and v:
                    tokens.append(v)
            ms = out.get("metric_specs")
            if isinstance(ms, dict):
                tokens.extend(k for k in ms if isinstance(k, str) and k)
    return tokens


def _positive_fields(row) -> dict[str, str]:
    """Strict positive field-path whitelist for automatic ranking.

    Explicitly assigns weight 0 to `limitations`, `missing_values`, `unknown_curation_fields`,
    warnings, historical failures, `execution_health`, and whole-dict `method`/`eval_card`/`workflow_card`.
    """
    out: dict[str, str] = {}
    for key in _POSITIVE_SCALAR_OR_LIST_KEYS:
        val = row.get(key)
        if val:
            txt = _text(val)
            if txt:
                out[key] = txt
    # Strictly whitelisted positive sub-keys of `method` (NEVER method.limitations / caveats / warnings).
    method_val = row.get("method")
    if isinstance(method_val, str) and method_val.strip():
        out.setdefault("purpose", _text(method_val))
    elif isinstance(method_val, dict):
        method_parts = [
            method_val[k]
            for k in ("objective", "family", "summary")
            if isinstance(method_val.get(k), str) and method_val[k].strip()
        ]
        if method_parts:
            txt = _text(method_parts)
            if txt:
                out["method_positive"] = txt
    # Declared input roles + declared input object_types only.
    in_parts: list[str] = []
    roles = _input_roles(row)
    if roles:
        in_parts.extend(r for r in roles if isinstance(r, str) and r)
    if isinstance(row.get("input_roles"), (list, tuple)):
        in_parts.extend(r for r in row["input_roles"] if isinstance(r, str) and r)
    if isinstance(row.get("input_object_types"), dict):
        in_parts.extend(v for v in row["input_object_types"].values() if isinstance(v, str) and v)
    if isinstance(row.get("grouped_item_object_type"), str) and row["grouped_item_object_type"]:
        in_parts.append(row["grouped_item_object_type"])
    if in_parts:
        txt = _text(in_parts)
        if txt:
            out["inputs"] = txt
    # Declared outputs, produces, acts_on (positive keys/values only), and recipe step refs.
    out_parts = _positive_output_tokens(row.get("outputs"))
    if isinstance(row.get("produces"), (list, tuple)):
        out_parts.extend(p for p in row["produces"] if isinstance(p, str) and p)
    elif isinstance(row.get("produces"), str) and row["produces"]:
        out_parts.append(row["produces"])
    if isinstance(row.get("acts_on"), dict):
        for k, v in row["acts_on"].items():
            if v is True and isinstance(k, str) and k:
                out_parts.append(k)
            elif isinstance(v, str) and v:
                out_parts.append(v)
            elif isinstance(v, (list, tuple)):
                out_parts.extend(x for x in v if isinstance(x, str) and x)
    elif isinstance(row.get("acts_on"), (list, tuple)):
        out_parts.extend(x for x in row["acts_on"] if isinstance(x, str) and x)
    if out_parts:
        txt = _text(out_parts)
        if txt:
            out["outputs"] = txt
    # Recipe step capability names (positive workflow structure only).
    if row.get("kind") == "recipe" and isinstance(row.get("methods"), dict):
        step_refs = [v for v in row["methods"].values() if isinstance(v, str) and v]
        if step_refs:
            out["methods"] = _text(step_refs)
    return out


def _positive_match_score(row, words, query_text="", *, weak_terms=()):
    """Compute positive-whitelist (score, hit_count, hits) for automatic ranking."""
    if not words:
        return 0, 0, {}
    pfields = _positive_fields(row)
    hits = _match(pfields, words, whole_token_ascii=True)
    if not hits:
        return 0, 0, {}
    score = _match_score(row, pfields, words, query_text, hits, weak_terms=weak_terms)
    return score, len(hits), hits


_EXACT_NAME_FIELDS = frozenset({"reference", "canonical_method_id", "provider"})
_TAG_ALIAS_FIELDS = frozenset({
    "aliases", "names", "title", "capability_tags", "gx_capability_tags",
    "gx_capability_tags_zh", "collections", "object_tags", "taxonomy_paths", "focuses", "category",
    "research_roles",
})


def _identifier_tokens(row):
    tokens = set()
    for key in ("reference", "canonical_method_id"):
        raw = row.get(key)
        if isinstance(raw, str) and raw:
            folded = _fold(raw)
            base = folded.rsplit("@", 1)[0]
            tokens.add(folded)
            tokens.add(base)
            for part in re.split(r"[^a-z0-9\u4e00-\u9fff]+", base):
                if part:
                    tokens.add(part)
    return tokens


def _requested_collections(rows, words, query_text, name_terms):
    """Recognize collection discovery separately from a query naming a product in it."""
    names = {collection for row in rows for collection in row.get("collections", ())}
    requested = set()
    product_terms = name_terms.copy()
    for term in [*words, _fold(query_text).strip()]:
        found = names.intersection(_ALIASES.get(term, (term,)))
        if found:
            requested.update(found)
            product_terms.difference_update(_words(term))
    if requested and product_terms and any(_identifier_tokens(row) & product_terms for row in rows):
        return set()
    return requested


def _declared_phrases(row, keys):
    out = []
    for key in keys:
        val = row.get(key)
        if isinstance(val, str) and val.strip():
            out.append(_fold(val.strip()))
        elif isinstance(val, dict):
            for v in val.values():
                if isinstance(v, str) and v.strip():
                    out.append(_fold(v.strip()))
        elif isinstance(val, (list, tuple)):
            for v in val:
                if isinstance(v, str) and v.strip():
                    out.append(_fold(v.strip()))
    return out


def _match(fields, words, *, whole_token_ascii: bool = False):
    hits = {}
    for word in words:
        candidates = _ALIASES.get(word, (word,))
        for key, value in fields.items():
            matched = (
                any(_whole_token_in(candidate, value) for candidate in candidates)
                if whole_token_ascii
                else any(candidate in value for candidate in candidates)
            )
            if matched:
                hits[word] = key
                break
    # Chinese questions often contain the declared alias or zh tag inside an unsegmented phrase.
    for tag_field in ("aliases", "gx_capability_tags_zh", "capability_tags", "object_tags", "taxonomy_paths"):
        for alias in re.findall(r"[㐀-鿿]{2,}", fields.get(tag_field, "")):
            if any(alias in word for word in words):
                hits.setdefault(alias, tag_field)
    return hits


def _whole_token_in(candidate: str, value: str) -> bool:
    if not candidate or not value:
        return False
    if candidate.isascii():
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(candidate)}(?![a-z0-9])", value))
    return candidate in value


def _match_score(row, fields, words, query_text, hits, *, weak_terms=()):
    """Tiered term score: exact model/method name > method aliases & capability tags > input roles > whole-token > loose substring."""
    if not words or not hits:
        return 0
    weak_set = set(weak_terms) if weak_terms else set()
    q_norm = _fold(query_text).strip()
    id_tokens = _identifier_tokens(row)
    alias_phrases = set(_declared_phrases(row, ("aliases", "names")))
    tag_phrases = set(_declared_phrases(row, ("capability_tags", "gx_capability_tags", "gx_capability_tags_zh", "collections", "object_tags")))
    input_tokens = set()
    for inp in row.get("inputs") or ():
        if isinstance(inp, str) and inp:
            folded = _fold(inp)
            input_tokens.add(folded)
            input_tokens.update(p for p in re.split(r"[^a-z0-9\u4e00-\u9fff]+", folded) if p)
    score = 0
    # Direct exact query match on identifier token, alias, or capability tag.
    if q_norm:
        q_candidates = _ALIASES.get(q_norm, (q_norm,))
        if any(c in id_tokens for c in q_candidates if c not in _GENERIC_TERMS):
            score += 120
        elif q_norm in alias_phrases:
            score += 85
        elif any(c in alias_phrases for c in q_candidates):
            score += 75
        elif any(c in tag_phrases for c in q_candidates):
            score += 65
    for word, field in hits.items():
        if word in weak_set:
            score += 1
            continue
        candidates = _ALIASES.get(word, (word,))
        generic = word in _GENERIC_TERMS
        field_val = fields.get(field, "")
        whole = any(_whole_token_in(c, field_val) for c in candidates)
        if not generic and any(c in id_tokens for c in candidates if c not in _GENERIC_TERMS):
            score += 100
        elif field in _EXACT_NAME_FIELDS and not generic:
            score += 70 if whole else 2
        elif field in _TAG_ALIAS_FIELDS:
            if not generic and any(c in alias_phrases for c in candidates):
                score += 45
            elif not generic and any(c in tag_phrases for c in candidates):
                score += 40
            elif whole:
                score += 4 if generic else 25
            else:
                score += 2
        elif not generic and (field == "inputs" or any(c in input_tokens for c in candidates)):
            score += 20 if whole else 2
        else:
            if not whole:
                score += 1 if generic else 2
            else:
                score += 1 if generic else 10
    return score


def _active_cards_cover_option(cards, cap, opt):
    if "digest" not in opt:
        return True
    # Providerless pins require the full installed set for multi-provider disambiguation.
    if not opt.get("provider"):
        return False
    digest = opt["digest"]
    prov = opt["provider"]
    return (cap, digest, prov) in cards


def _exact_ref_needs_archived(cards, reference, *, provider=None) -> bool:
    """Return True when an exact `cap@ver` lookup may need archived provider cards.

    Broad queries (no `@` in reference/query) stay strictly on the active snapshot. Exact
    `cap@ver` queries consult archived cards when the specified provider is absent from the
    active snapshot, or when no provider is pinned so active+archived multi-provider
    disambiguation stays lossless.
    """
    if not (isinstance(reference, str) and "@" in reference):
        return False
    if isinstance(provider, str) and provider:
        return not any(k[0] == reference and k[2] == provider for k in cards)
    return True


def prewarm_for_query(conn, run_id, args=None):
    """Warm the active snapshot outside SQLite transactions; load archived cards only on demand."""
    active_rows = installed_methods(registered_only=True)
    cards = {(row["capability_version"], row["portable_sha256"], row["provider"]): row for row in active_rows}
    req_ref = (args or {}).get("reference") or (args or {}).get("query")
    req_provider = (args or {}).get("provider")
    if _exact_ref_needs_archived(cards, req_ref, provider=req_provider):
        installed_methods(registered_only=False)
        return
    row = conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if not row:
        return
    inputs = (json.loads(row[0]) or {}).get("inputs") or {}
    for entry in inputs.get("capability_catalog") or ():
        owner = entry.get("plugin") or {}
        prov = f"{owner['id']}@{owner['version']}" if owner.get("id") and owner.get("version") else None
        key = (entry.get("capability_version"), entry.get("portable_sha256"), prov)
        if key not in cards:
            installed_methods(registered_only=False)
            return
    for cap, opt in capability_views.bound_options(conn, run_id, inputs).items():
        if not _active_cards_cover_option(cards, cap, opt):
            installed_methods(registered_only=False)
            return


def _seat_visible_node_ids(
    conn,
    run_id: str,
    scope: str,
    brief: dict[str, Any],
    vis_refs: set[str],
    nodes_by_id: dict[str, dict[str, Any]],
    node_edges_by_node: dict[str, list[dict[str, Any]]],
) -> set[str]:
    """Return ONLY node_ids legitimately visible to this caller's seat (zero private consumer leaks)."""
    from . import object_envelope

    module_branches: dict[str, str] = {}
    own_mid = scope.split(":", 1)[1] if isinstance(scope, str) and scope.startswith("module:") else None
    own_branch_id: str | None = None
    if object_envelope._has_table(conn, "v62_modules"):
        for mrow in conn.execute(
            "SELECT module_instance_id, branch_id FROM v62_modules WHERE run_id=? AND branch_id IS NOT NULL",
            (run_id,),
        ):
            bid = mrow["branch_id"]
            mid = mrow["module_instance_id"]
            if isinstance(bid, str) and bid:
                module_branches[bid] = str(mid or "")
                if own_mid is not None and mid == own_mid:
                    own_branch_id = bid

    node_pub_vis_outputs: dict[str, set[str]] = {}
    if vis_refs and object_envelope._has_table(conn, "artifacts"):
        job_to_nodes: dict[str, list[str]] = {}
        for nid, ninfo in nodes_by_id.items():
            jid = ninfo.get("job_id")
            if isinstance(jid, str) and jid:
                job_to_nodes.setdefault(jid, []).append(nid)
        marks = ",".join("?" for _ in vis_refs)
        for arow in conn.execute(
            f"SELECT artifact_ref, job_id FROM artifacts WHERE run_id=? AND published=1 AND artifact_ref IN ({marks})",
            (run_id, *sorted(vis_refs)),
        ):
            for nid in job_to_nodes.get(arow["job_id"], ()):
                node_pub_vis_outputs.setdefault(nid, set()).add(arow["artifact_ref"])

    brief_nodes = brief.get("nodes") if isinstance(brief, dict) and isinstance(brief.get("nodes"), list) else None
    brief_node_ids: set[str] | None = None
    if brief_nodes is not None:
        brief_node_ids = {
            n["node_id"]
            for n in brief_nodes
            if isinstance(n, dict)
            and isinstance(n.get("node_id"), str)
            and (scope != "run" or "commission" in n or n.get("branch_id") not in module_branches)
        }

    visible: set[str] = set()
    for nid, ninfo in nodes_by_id.items():
        has_vis_pub_out = bool(node_pub_vis_outputs.get(nid))
        bid = ninfo.get("branch_id")
        if scope == "run":
            if isinstance(bid, str) and bid in module_branches and not has_vis_pub_out:
                continue
            if brief_node_ids is not None and nid not in brief_node_ids and not has_vis_pub_out:
                continue
            if not has_vis_pub_out:
                edge_refs = [e["ref"] for e in (node_edges_by_node.get(nid) or ()) if isinstance(e.get("ref"), str)]
                if edge_refs and not all(r in vis_refs for r in edge_refs):
                    continue
            visible.add(nid)
        else:
            if own_branch_id is not None and bid == own_branch_id:
                visible.add(nid)
            elif has_vis_pub_out:
                visible.add(nid)
            elif own_branch_id is None and brief_node_ids is not None and nid in brief_node_ids:
                if not (isinstance(bid, str) and bid in module_branches and module_branches[bid] != own_mid):
                    visible.add(nid)
    return visible


def _same_run_reusable_outputs_readonly(
    conn,
    run_id: str,
    brief: dict[str, Any] | None,
    *,
    materials: list[dict[str, Any]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Strictly read-only, seat-scoped same-run completed output lookup for advisory workflow previews.

    - Own-seat nodes ONLY:
      - `scope == "run"`: Lead's own non-module settled nodes (from `brief["nodes"]` and same-turn
        non-module `workspace_steps` on `workspace_api >= 1`).
      - `scope.startswith("module:")`: strictly settled nodes on THIS module's own `branch_id`.
    - Cross-seat / foreign outputs: delegated EXCLUSIVELY to `v6_jobs.reusable_public_job_outputs`,
      which enforces isolated-module blocking, public-inputs reuse, retraction/holdout gates, and
      discloses `result_ref` ONLY when independently present in `authorized_refs` (never leaks a
      primary `result_ref` when a seat only holds a secondary output!).
    - NEVER calls `v6_jobs._compile()` and NEVER writes to SQLite.
    """
    from . import v6_jobs, workspace_objects

    if conn is None or not run_id:
        return {}
    scope = str((brief or {}).get("scope") or "run")
    vis_refs: set[str] = set()
    if materials:
        for m in materials:
            if isinstance(m, dict) and isinstance(m.get("artifact_ref"), str) and m["artifact_ref"]:
                vis_refs.add(m["artifact_ref"])
    for key in ("visible_refs", "evidence_refs"):
        for ref in ((brief or {}).get(key) or ()):
            if isinstance(ref, str) and ref:
                vis_refs.add(ref)

    has_mods = workspace_objects._table_exists(conn, "v62_modules")
    own_node_ids: set[str] = set()
    if scope == "run":
        mod_branches = (
            {
                r[0]
                for r in conn.execute(
                    "SELECT branch_id FROM v62_modules WHERE run_id=? AND branch_id IS NOT NULL",
                    (run_id,),
                )
            }
            if has_mods
            else set()
        )
        for bn in ((brief or {}).get("nodes") or ()):
            if isinstance(bn, dict) and isinstance(bn.get("node_id"), str):
                if bn.get("branch_id") not in mod_branches:
                    own_node_ids.add(bn["node_id"])
        if (
            workspace_objects.workspace_api_version(conn, run_id) >= 1
            and workspace_objects._table_exists(conn, "workspace_steps")
        ):
            for wr in conn.execute(
                """SELECT n.node_id, n.branch_id FROM v6_nodes n
                   JOIN workspace_steps w ON w.run_id=n.run_id AND w.node_id=n.node_id
                   WHERE n.run_id=? AND n.status IN ('SUCCEEDED','REUSED') AND n.result_ref IS NOT NULL""",
                (run_id,),
            ):
                if wr["branch_id"] not in mod_branches:
                    own_node_ids.add(wr["node_id"])
    elif scope.startswith("module:") and has_mods:
        mrow = conn.execute(
            "SELECT branch_id FROM v62_modules WHERE run_id=? AND scope=?",
            (run_id, scope),
        ).fetchone()
        if mrow is not None and mrow["branch_id"]:
            for nr in conn.execute(
                """SELECT node_id FROM v6_nodes
                   WHERE run_id=? AND branch_id=? AND status IN ('SUCCEEDED','REUSED') AND result_ref IS NOT NULL""",
                (run_id, mrow["branch_id"]),
            ):
                own_node_ids.add(nr["node_id"])

    by_cap: dict[str, list[dict[str, Any]]] = {}
    seen_pairs: set[tuple[str, str | None]] = set()
    if own_node_ids:
        for row in conn.execute(
            """SELECT n.node_id, n.job_id, n.result_ref, n.spec_json
               FROM v6_nodes n
               WHERE n.run_id=? AND n.status IN ('SUCCEEDED','REUSED') AND n.result_ref IS NOT NULL
               ORDER BY n.rowid DESC""",
            (run_id,),
        ):
            if row["node_id"] not in own_node_ids:
                continue
            try:
                sp = json.loads(row["spec_json"] or "{}")
                cap = str(sp.get("capability") or "")
            except Exception:
                cap = ""
            if not cap:
                continue
            dedup_key = (cap, row["job_id"] or row["node_id"])
            if dedup_key in seen_pairs:
                continue
            seen_pairs.add(dedup_key)
            bucket = by_cap.setdefault(cap, [])
            if len(bucket) < 4:
                bucket.append({
                    "node_id": row["node_id"],
                    "job_id": row["job_id"],
                    "result_ref": row["result_ref"],
                    "advisory_only": True,
                })

    # Cross-seat reusable public job outputs strictly via GX's single-predicate helper.
    if vis_refs:
        for pub in v6_jobs.reusable_public_job_outputs(
            conn, run_id, scope=scope, authorized_refs=vis_refs, limit=12,
        ):
            cap = str(pub.get("capability") or "")
            if not cap:
                continue
            dedup_key = (cap, pub.get("job_id") or pub.get("node_id"))
            if dedup_key in seen_pairs:
                continue
            seen_pairs.add(dedup_key)
            bucket = by_cap.setdefault(cap, [])
            if len(bucket) < 4:
                entry = {
                    "capability": cap,
                    "advisory_only": True,
                    "reusable_public_job": True,
                }
                for fld in ("node_id", "job_id", "result_ref"):
                    if pub.get(fld):
                        entry[fld] = pub[fld]
                bucket.append(entry)
    return by_cap


def _project_hybrid_workflow_view(
    conn,
    run_id: str,
    scope: str,
    brief: dict[str, Any],
    row: dict[str, Any],
    recipe_def: dict[str, Any],
    recipe_graph: dict[str, Any] | None,
    materials: list[dict[str, Any]],
    available_tools: set[str] | frozenset[str] | None,
    *,
    slice_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Single-call read-only hybrid workflow detail projection (Phase 20B).

    Strictly scoped to visible objects in this seat: never modifies v6_recipes step format,
    never exposes module-private nodes or another seat's private consumers, and never leaks
    revoked or unauthorized project_drafts.
    """
    from . import object_envelope, project_drafts, v62_reports

    vis_refs = {m["artifact_ref"] for m in materials if isinstance(m, dict) and isinstance(m.get("artifact_ref"), str)}
    tools_set = set(available_tools) if available_tools is not None else (
        {"gx_decide_revision", "gx_instantiate_recipe", "gx_python_transform", "gx_open_module"}
        if scope == "run" else set(brief.get("allowed_tools") or ())
    )

    # Align slot scope with slice_payload when slicing (selected_external_inputs + promoted_external_inputs)
    # rather than evaluating unrelated whole-recipe inputs.
    if isinstance(slice_payload, dict):
        pub_inputs: dict[str, Any] = {}
        sel_ext = slice_payload.get("selected_external_inputs")
        if isinstance(sel_ext, dict):
            pub_inputs.update({k: v for k, v in sel_ext.items() if isinstance(v, dict)})
        promo_ext = slice_payload.get("promoted_external_inputs")
        if isinstance(promo_ext, dict):
            pub_inputs.update({k: v for k, v in promo_ext.items() if isinstance(v, dict)})
    else:
        raw_inputs = (recipe_graph or {}).get("inputs") if isinstance(recipe_graph, dict) else {}
        pub_inputs = raw_inputs if isinstance(raw_inputs, dict) else {}

    # 1) Match visible artifacts & visible derived_transforms against active recipe/slice input slots
    mat_by_ref = {m["artifact_ref"]: m for m in materials if isinstance(m, dict) and isinstance(m.get("artifact_ref"), str)}
    art_meta: dict[str, dict[str, Any]] = {}
    if vis_refs:
        marks = ",".join("?" for _ in vis_refs)
        for arow in conn.execute(
            f"SELECT artifact_ref, kind, media_type, provenance_json FROM artifacts WHERE run_id=? AND artifact_ref IN ({marks})",
            (run_id, *sorted(vis_refs)),
        ):
            try:
                prov = json.loads(arow["provenance_json"]) if arow["provenance_json"] else {}
            except Exception:
                prov = {}
            art_meta[arow["artifact_ref"]] = {
                "kind": arow["kind"],
                "media_type": str(arow["media_type"] or "").lower(),
                "object_type": prov.get("object_type") if isinstance(prov, dict) else None,
            }

    def _slot_fits(slot_meta: dict[str, Any], cand_ot: str | None, cand_mt: str | None) -> bool:
        s_ot = slot_meta.get("object_type")
        if s_ot:
            return cand_ot == s_ot
        s_mt = str(slot_meta.get("media_type") or slot_meta.get("inferred_media_type") or "").lower()
        if s_mt and cand_mt:
            return cand_mt == s_mt
        return True

    slot_candidates: dict[str, list[str]] = {}
    unsatisfied_slots: list[dict[str, Any]] = []
    for slot_name, smeta in sorted(pub_inputs.items()):
        if not isinstance(smeta, dict):
            continue
        matched = [
            ref for ref in sorted(vis_refs)
            if _slot_fits(smeta, (art_meta.get(ref) or {}).get("object_type") or (mat_by_ref.get(ref) or {}).get("object_type"),
                          (art_meta.get(ref) or {}).get("media_type"))
        ]
        slot_candidates[slot_name] = matched[:8]
        if not matched:
            unsatisfied_slots.append({
                "slot": slot_name,
                **{k: smeta[k] for k in ("kind", "media_type", "inferred_media_type", "object_type", "upstream_step", "upstream_output") if smeta.get(k) is not None},
            })

    # 2) Seat-filtered visible derived_transform bridges + pure-wait depends_on edges
    _, _, node_edges_by_node, consumers_by_ref, _, transforms_by_ref = object_envelope._run_lineage_index(conn, run_id)
    _, _, nodes_by_id = object_envelope.run_jobs_and_receipts_at(conn, run_id)
    visible_node_ids = _seat_visible_node_ids(
        conn, run_id, scope, brief, vis_refs, nodes_by_id, node_edges_by_node
    )
    visible_bridges: list[dict[str, Any]] = []
    for tref, (prod, _) in sorted(transforms_by_ref.items()):
        if tref not in vis_refs:
            continue
        am = art_meta.get(tref) or {}
        fits = [s for s, refs in slot_candidates.items() if tref in refs]
        downstream_jobs = [
            {"node_id": c.get("node_id"), "capability": c.get("capability"), "role": c.get("role")}
            for c in consumers_by_ref.get(tref, ())
            if c.get("kind") != "derived_transform"
            and isinstance(c.get("node_id"), str)
            and c["node_id"] in visible_node_ids
        ]
        visible_bridges.append({
            "artifact_ref": tref,
            "transform_id": prod.get("transform_id"),
            **({"media_type": am["media_type"]} if am.get("media_type") else {}),
            **({"object_type": am["object_type"]} if am.get("object_type") else {}),
            "fits_recipe_slots": fits,
            **({"downstream_jobs": downstream_jobs[:4]} if downstream_jobs else {}),
        })

    pure_wait_edges: list[dict[str, str]] = []
    if isinstance(slice_payload, dict):
        for st in slice_payload.get("selected_steps") or ():
            if not isinstance(st, dict):
                continue
            data_ups = {w["step"] for w in (st.get("wiring") or ()) if isinstance(w, dict) and w.get("kind") == "in_slice_step" and isinstance(w.get("step"), str)}
            for dep in st.get("depends_on_in_slice") or ():
                if isinstance(dep, str) and dep not in data_ups:
                    pure_wait_edges.append({"step": str(st["slot"]), "waits_on": dep})
        for ob in slice_payload.get("unresolved_obligations") or ():
            if isinstance(ob, dict) and ob.get("kind") == "depends_on" and ob.get("pure_wait"):
                pure_wait_edges.append({"step": str(ob["step"]), "waits_on": str(ob["upstream_step"])})
    else:
        for st in (recipe_graph or {}).get("steps") or ():
            if not isinstance(st, dict):
                continue
            data_ups = {p["step"] for p in (st.get("inputs") or ()) if isinstance(p, dict) and isinstance(p.get("step"), str)}
            for dep in st.get("depends_on") or ():
                if isinstance(dep, str) and dep not in data_ups:
                    pure_wait_edges.append({"step": str(st["slot"]), "waits_on": dep})

    # 3) Matching authorized project_drafts (Run Lead ONLY — Module Leads never receive draft_ref!)
    matching_drafts: list[dict[str, Any]] = []
    if scope == "run":
        for ds in project_drafts.live_summaries(conn, run_id, visible_refs=vis_refs):
            d_ot = ds.get("output_object_type")
            d_mt = str(ds.get("media_type") or "").lower() or None
            fills = [
                slot_name for slot_name, smeta in sorted(pub_inputs.items())
                if isinstance(smeta, dict) and _slot_fits(smeta, d_ot, d_mt)
            ]
            matching_drafts.append({
                **ds,
                "fills_recipe_slots": fills,
                "bridge_fit": "fills_unsatisfied_slot" if any(u["slot"] in fills for u in unsatisfied_slots) else ("fills_slot" if fills else "post_or_side_analysis"),
            })

    # 4) Public macro module handoffs (public contract + released visible reports ONLY; zero private module nodes!)
    public_handoffs: list[dict[str, Any]] = []
    gov = (recipe_graph or {}).get("governance_obligations") if isinstance(recipe_graph, dict) else {}
    macro_pub = gov.get("macro") if isinstance(gov, dict) else None
    if isinstance(macro_pub, dict) and isinstance(macro_pub.get("modules"), list):
        released = set(v62_reports.released_report_refs(conn, run_id)) & vis_refs
        reports_by_mod: dict[str, list[str]] = {}
        for rrow in conn.execute(
            "SELECT m.module_id, m.module_version, r.report_ref FROM v62_module_reports r "
            "JOIN v62_modules m ON m.run_id=r.run_id AND m.module_instance_id=r.module_instance_id WHERE r.run_id=?",
            (run_id,),
        ):
            if rrow["report_ref"] in released:
                key = f"{rrow['module_id']}@{rrow['module_version']}"
                reports_by_mod.setdefault(key, []).append(rrow["report_ref"])
        for m in macro_pub["modules"]:
            mref = f"{m['module_id']}@{m['module_version']}"
            public_handoffs.append({
                "slot": m["slot"],
                "module": mref,
                "capabilities": list(m.get("capabilities") or ()),
                "wake_on": list(m.get("wake_on") or ()),
                "released_report_refs": sorted(reports_by_mod.get(mref, ())),
            })

    # 5) Menu-matched concrete next actions (no guessing across multiple catalog calls)
    next_actions: list[dict[str, Any]] = []
    ref_str = str(row["reference"])
    if not unsatisfied_slots and "gx_instantiate_recipe" in tools_set and slice_payload is None:
        next_actions.append({"action": "instantiate_full_recipe", "tool": "gx_instantiate_recipe", "reference": ref_str})
    if "gx_decide_revision" in tools_set:
        if slice_payload is None:
            next_actions.append({"action": "slice_and_compose", "tool": "gx_query_catalog", "reference": ref_str, "hint": "Pass slice_steps=[...] to extract add_node_templates for a subset of compute steps."})
        else:
            next_actions.append({"action": "submit_sliced_nodes", "tool": "gx_decide_revision", "submittable_slots": [t["slot"] for t in (slice_payload.get("add_node_templates") or ()) if t.get("submittable")]})
    if "gx_python_transform" in tools_set and (unsatisfied_slots or matching_drafts):
        next_actions.append({
            "action": "bridge_with_python_transform",
            "tool": "gx_python_transform",
            **({"draft_refs": [d["draft_id"] for d in matching_drafts[:4]]} if matching_drafts else {}),
            **({"target_slots": [u["slot"] for u in unsatisfied_slots]} if unsatisfied_slots else {}),
        })
    if "gx_run_step" in tools_set:
        next_actions.append({
            "action": "run_steps_via_gx_run_step",
            "tool": "gx_run_step",
            "reference": ref_str,
            "hint": "Inspect workflow_steps_plan to execute all steps, a prefix/slice, or substitute capabilities/inputs via gx_run_step.",
        })
    if public_handoffs and "gx_open_module" in tools_set:
        next_actions.append({"action": "delegate_public_module", "tool": "gx_open_module", "modules": [h["module"] for h in public_handoffs]})

    return {
        "slot_candidates": slot_candidates,
        "unsatisfied_input_slots": unsatisfied_slots,
        **({"selected_external_inputs": slice_payload["selected_external_inputs"]} if isinstance(slice_payload, dict) and slice_payload.get("selected_external_inputs") else {}),
        **({"promoted_external_inputs": slice_payload["promoted_external_inputs"]} if isinstance(slice_payload, dict) and slice_payload.get("promoted_external_inputs") else {}),
        "visible_transform_bridges": visible_bridges,
        **({"pure_wait_edges": pure_wait_edges} if pure_wait_edges else {}),
        **({"matching_project_drafts": matching_drafts} if matching_drafts else {}),
        **({"public_module_handoffs": public_handoffs} if public_handoffs else {}),
        "next_actions": next_actions,
    }


def _detail_dispatch_preview(conn, run_id, scope, row, version_facts, *, scope_info=None):
    """Read-only advisory preview of how bare-name vs explicit-pin dispatch resolves in this caller's scope.

    Reuses `atomic_select.authorized_scope` and `version_routing.resolve_with_receipt` directly;
    never writes routing receipts, mutates state, or promises admission.
    """
    if row.get("kind") != "method":
        return None
    if scope_info is None:
        goal_row = conn.execute("SELECT * FROM v6_goals WHERE run_id=?", (run_id,)).fetchone()
        if goal_row is None:
            return None
        module_row = None
        if scope != "run":
            from . import v62_modules
            try:
                module_row = v62_modules.require_active(conn, run_id, scope)
            except GxError:
                return None
        from . import atomic_select
        scope_info = atomic_select.authorized_scope(conn, run_id, goal_row, scope=scope, module=module_row)
    from . import version_routing
    ref = str(row["reference"])
    family_id = _family_id(ref)
    bare_res, bare_choices, bare_err, bare_rec = version_routing.resolve_with_receipt(
        family_id, scope_info, conn=conn, run_id=run_id,
    )
    pin_res, _, pin_err, pin_rec = version_routing.resolve_with_receipt(
        ref, scope_info, conn=conn, run_id=run_id,
    )
    fam_decl = version_routing.family_declaration(family_id)
    cat_default = (fam_decl or {}).get("verified_default")
    if not cat_default:
        cat_default = (
            ref if version_facts.get("version_status") == "verified_default"
            else version_facts.get("verified_default_version")
        )
    return {
        "scope": scope,
        "bare_name": family_id,
        "bare_resolved_capability": bare_res,
        "bare_resolution_source": (bare_rec or {}).get("resolution_source"),
        "bare_refusal_reason": bare_err,
        **({"bare_choices": bare_choices} if bare_choices else {}),
        "explicit_pin": ref,
        "explicit_resolved_capability": pin_res,
        "explicit_resolution_source": (pin_rec or {}).get("resolution_source"),
        "explicit_refusal_reason": pin_err,
        "differs_from_catalog_default": bool(cat_default and bare_res != cat_default),
        "advisory_only": True,
    }


_UNSET = object()


def _deployment_present(
    card,
    *,
    provider=None,
    expected_provider_sha256=_UNSET,
    check_files=False,
    file_cache=None,
) -> bool:
    """Verify pinned provider card presence, provider_sha256 match, and on-disk deployment files."""
    if card is None:
        return False
    if provider and expected_provider_sha256 is not _UNSET and expected_provider_sha256 != card.get("provider_sha256"):
        return False
    if check_files:
        paths = list(card.get("_deployment_files", ()))
        if provider and "@" in provider:
            name, version = provider.rsplit("@", 1)
            paths.append(f"plugins/installed/{name}/{version}/gx_plugin.json")
        cache = file_cache if file_cache is not None else {}
        for path in paths:
            if path not in cache:
                cache[path] = (config.HARNESS_ROOT / path).is_file()
        return all(cache[p] for p in paths)
    return True


def _method_rows(conn, run_id, brief, inputs, active_rows, *, reference=None, provider=None,
                 bans_override=None, options_override=None):
    scope = brief["scope"]
    survey = False
    allowed = None
    if scope == "run":
        options = options_override if options_override is not None else capability_views.active_options(conn, run_id, inputs)
    else:
        options = {}
    if scope != "run":
        from . import v62_modules
        record = v62_modules.require_active(conn, run_id, scope)
        grant = json.loads(record["grant_json"])
        if "gx_query_catalog" not in grant["tools"]:
            raise ScopeDenied("This module has no catalogue grant")
        survey = grant.get("catalog_access") == "public_methods"
        allowed = set(v62_catalog.effective_methods(conn, run_id, grant, methods=active_rows))
        if harness_policy.enabled(inputs):
            options = module_methods.options(conn, run_id, scope)
            active_rows = [r for r in active_rows if r["capability_version"] in allowed]
            local = module_methods.catalog(conn, run_id, scope)
            active_rows.extend(local)
            allowed.update(r["capability_version"] for r in local)
    def owner(row):
        provider = row.get("plugin", {})
        return provider["id"] + "@" + provider["version"] if provider else None

    active = {(row["capability_version"], row["portable_sha256"], owner(row)): row for row in active_rows}
    opening = {(row["capability_version"], row["portable_sha256"], owner(row)): row
               for row in inputs.get("capability_catalog", ())}
    cards = {(row["capability_version"], row["portable_sha256"], row["provider"]): row
             for row in installed_methods(registered_only=True)}
    needs_archived = (
        any(key not in cards for key in active)
        or any(not _active_cards_cover_option(cards, cap, opt) for cap, opt in options.items())
        or _exact_ref_needs_archived(cards, reference, provider=provider)
    )
    if needs_archived:
        cards = {(row["capability_version"], row["portable_sha256"], row["provider"]): row
                 for row in installed_methods(registered_only=False)}
    installed = set(cards)
    for key, row in active.items():
        if key not in cards:
            cards[key] = v62_catalog._public_card(row, metric_contract=True)
    variants = Counter((cap, digest) for cap, digest, _ in cards)
    bans = bans_override if bans_override is not None else intent.active_items(conn, run_id, intent.BAN_TYPES)
    files = {}
    for (cap, digest, provider), card in cards.items():
        # Runs opened before bilingual discovery retain their original text and ranking.
        if "_prior_aliases" in card and inputs.get("harness_policy") != harness_policy.VERSION:
            card = {k:v for k,v in card.items() if k != "names"}
            card["aliases"] = card["_prior_aliases"]
        if intent.forbidden_capability(*cap.rsplit("@", 1), bans):
            continue
        key = (cap, digest, provider)
        granted = key in active and (allowed is None or cap in allowed)
        present = (
            key in installed
            and _deployment_present(
                card,
                provider=provider,
                expected_provider_sha256=(active[key]["plugin"]["sha256"] if (granted and provider) else _UNSET),
                check_files=harness_policy.enabled(inputs),
                file_cache=files,
            )
        )
        opt = options.get(cap, {})
        selectable = (opt.get("digest") == digest and opt.get("provider", provider) == provider
                      and opt.get("provider_digest", card.get("provider_sha256")) == card.get("provider_sha256"))
        if card.get("_archived") and not (granted or selectable or reference == cap):
            continue
        if allowed is not None and not (granted or survey or selectable):
            continue
        if granted:
            status = "available" if present else "pinned_deployment_missing"
        elif selectable and not present:
            status = "pinned_deployment_missing"
        elif selectable and not opt.get("provider") and variants[(cap, digest)] > 1:
            status = "needs_exact_provider"
        else:
            status = "selectable" if selectable else "catalog_only"
        # The public preview and exact card never expose paths, schemas, or evaluation payloads to survey modules.
        detail = {k: v for k, v in card.items() if not k.startswith("_")}
        if granted and scope == "run":
            detail = {k: v for k, v in active[key].items() if k not in ("content_artifact_ref", "provider_closure")}
            same_prov_sha = not provider or ((active[key].get("plugin") or {}).get("sha256") == card.get("provider_sha256"))
            for tax_key in (
                "views", "plugin_category", "taxonomy_paths", "object_tags", "resource_form",
                "implementation_mode", "step_purposes", "produces", "acts_on",
                "taxonomy_source", "input_slot_specs", "input_object_types", "grouped_item_object_type",
                "grouped_inputs", "parameter_specs", "default_route",
                "selection_weight", "selection_tier", "optional_input_roles",
                "eval_card", "workflow_card",
            ):
                if tax_key in card and tax_key not in detail and (tax_key != "parameter_specs" or same_prov_sha):
                    detail[tax_key] = card[tax_key]
        if card.get("names"):
            detail = dict(detail, names=card["names"], aliases=card["aliases"])
        summary = v62_catalog._method_summary(card)
        row = {**card, "reference": cap, "kind": "method", "category": summary["category"], "purpose": summary["purpose"],
               "provider": provider, "digest": digest, "execution_granted": granted, "status": status,
               "installation_status": "installed" if present else "unavailable"}
        row["_bound_manifest_digest"] = (active.get(key) or opening.get(key) or {}).get("manifest_sha256")
        row["_bound_provider_digest"] = ((active[key].get("plugin") or {}).get("sha256") if granted
                                         else card.get("provider_sha256"))
        row["_spec_provider_digest"] = ((active[key].get("plugin") or {}).get("sha256") if (granted and scope == "run")
                                        else card.get("provider_sha256"))
        row["_kinds"] = (
            set(card["_kinds"])
            if "_kinds" in card
            else ({"method"} | catalog_resources._method_kinds(card))
        )
        if not row.get("views"):
            row["views"] = catalog_taxonomy.infer_fallback_views(row)
        row["_spec"] = detail
        yield row


def _matching_object_type_slots(
    row: dict[str, Any],
    *,
    consumes_ot: str | None = None,
    produces_ot: str | None = None,
) -> tuple[bool, list[str], list[str], dict[str, str]]:
    """Exact major-version object_type match across declared fixed input slots and output slots."""
    from ..capabilities import contract as capability_contract

    in_types = row.get("input_object_types") or {}
    out_types: dict[str, str] = {}
    spec = row.get("_spec")
    if isinstance(spec, dict):
        out_types.update(capability_contract.manifest_output_object_types(spec))
    for out_item in row.get("outputs") or ():
        if isinstance(out_item, dict):
            oname, oot = out_item.get("name"), out_item.get("object_type")
            if isinstance(oname, str) and isinstance(oot, str) and capability_contract.OBJECT_TYPE_RE.fullmatch(oot):
                out_types.setdefault(oname, oot)

    matched_in: list[str] = []
    if consumes_ot is not None:
        if isinstance(in_types, dict):
            for role, ot in in_types.items():
                if isinstance(ot, str) and capability_contract.object_types_compatible(ot, consumes_ot):
                    matched_in.append(str(role))
        if not matched_in:
            return False, [], [], out_types

    matched_out: list[str] = []
    if produces_ot is not None:
        for out_name, ot in out_types.items():
            if capability_contract.object_types_compatible(ot, produces_ot):
                matched_out.append(str(out_name))
        if not matched_out:
            return False, [], [], out_types

    return True, matched_in, matched_out, out_types


def _outputs(row):
    result = {}
    outputs = row.get("outputs", ())
    slots = outputs.items() if isinstance(outputs, dict) else (("", outputs),)
    for slot, declarations in slots:
        for output in declarations:
            if isinstance(output, str):
                name, aliases = output, {output}
            elif isinstance(output, dict) and isinstance(output.get("name"), str):
                name = output["name"]
                aliases = {name, output.get("kind", ""), *output.get("metric_specs", {})}
            else:
                continue
            qualified = f"{slot}.{name}" if slot else name
            declaration = output if isinstance(output, dict) else {}
            result[qualified] = (aliases | {qualified}, {key: declaration[key]
                for key in ("nature", "source_roles") if key in declaration})
    return result


def _input_roles(row):
    roles = row.get("inputs", ())
    if isinstance(roles, dict):
        result = list(roles.get("required", ())) if "properties" in roles else list(roles)
    else:
        result = list(roles)
    # Use only the selected card. Another provider may export the same capability.
    slots = [s["role"] for s in row.get("input_slot_specs") or ()]
    if slots and len(slots) == len(result) and set(slots) == set(result):
        return slots
    return result


def _input_status(row, materials, facts, *, allow_dynamic_validator=False):
    roles = _input_roles(row)
    slot_specs = row.get("input_slot_specs") or []
    optional_set = {s["role"] for s in slot_specs if isinstance(s, dict) and s.get("optional")}
    required_roles = [r for r in roles if r not in optional_set]
    optional_roles = [r for r in roles if r in optional_set]
    available = {m["role"] for m in materials if isinstance(m, dict) and m.get("role")}
    missing = [role for role in roles if role not in available]
    missing_required = [role for role in required_roles if role not in available]
    missing_optional = [role for role in optional_roles if role not in available]
    grouped = row.get("grouped_inputs") if isinstance(row.get("grouped_inputs"), dict) else None
    grouped_min = int(grouped.get("min_count", 1)) if grouped else 0
    fixed_set = set(roles)
    grouped_matched = [
        m for m in materials
        if isinstance(m, dict)
        and isinstance(m.get("role"), str)
        and m["role"] not in fixed_set
        and manifest.GROUPED_ROLE.fullmatch(m["role"])
    ]
    missing_grouped = max(0, grouped_min - len(grouped_matched))
    if not materials and (roles or grouped_min):
        status = "no_visible_materials"
    elif missing_required or missing_grouped:
        status = "needs_mapping"
    elif missing_optional and not missing_required:
        status = "required_roles_match"
    elif roles or grouped_min:
        status = "role_names_match"
    else:
        status = "no_fixed_roles"
    result = {
        "status": status,
        "unmatched_roles": missing,
        "missing_required_roles": missing_required,
        "missing_optional_roles": missing_optional,
        **({"missing_grouped_inputs": missing_grouped, "grouped_inputs": grouped} if grouped else {}),
    }
    if row.get("installation_status") == "unbound":
        return {**result, "domain": {"status": "unknown", "reason": "no_installed_provider"}}
    method = row.get("method")
    domain = input_domain.declarations(method.get("applicable_domain") if isinstance(method, dict) else None,
                                       row.get("applicable_domain"))
    pin = row.get("_domain_provider")
    if not domain and not pin:
        return {**result, "domain": input_domain.assess(domain, {}, facts)}
    # Multiple originals under one role require the Lead to choose the actual input.
    candidates = {}
    for item in materials:
        if isinstance(item, dict) and item.get("artifact_ref") and item.get("role"):
            candidates.setdefault(item["role"], set()).add(item["artifact_ref"])
    assigned = {role: next(iter(refs)) for role, refs in candidates.items() if len(refs) == 1}
    if not domain:
        absent = [role for role in roles if role not in assigned]
        if absent:
            return {**result, "domain": {"status": "unknown", "missing": absent, "basis": "signed_provider_validator"}}
        if not allow_dynamic_validator:
            # Static index listing/detail never imports plugin validators; report unverified
            # rather than assuming support. Dynamic validation runs explicitly or on legacy detail.
            return {**result, "domain": {
                "status": "unknown",
                "reason": "unverified_dynamic_validator",
                "basis": "static_declaration_only",
            }}
        matched = {"status": "unknown", "missing": absent, "basis": "signed_provider_validator"}
        from . import v6_method_context
        cap = row["reference"]
        refs = [assigned[role] for role in roles]
        ctx = v6_method_context.MethodContext(facts.artifacts.conn, facts.run_id, refs)
        try:
            validator = goal._provider({"plugin": pin}).contributions.goal_methods[cap].validate
            v6_method_context.invoke(validator, ctx, cap, refs, row.get("parameter_defaults") or {}, producers={})
        except SchemaInvalid as exc:
            matched.update(status="unsupported", reason=str(exc))
        except (GxError, OSError, KeyError) as exc:
            matched.update(reason=str(exc))
        else:
            matched.update(status="supported")
        return {**result, "domain": matched}
    matched = input_domain.assess(domain, assigned, facts)
    return {**result, "domain": {**matched, "basis": "unambiguous_role_candidates"}}


def _dedup_rows(rows):
    """Deduplicate catalog rows by card identity so multi-view memberships never emit duplicate cards."""
    seen = {}
    deduped = []
    for row in rows:
        ident = (row.get("kind"), row.get("reference"), row.get("provider"), row.get("digest"), row.get("proposal_ref"))
        if ident in seen:
            existing = seen[ident]
            # Merge quick views if another entry carries additional views
            merged_views = list(dict.fromkeys([*(existing.get("views") or ()), *(row.get("views") or ())]))
            if merged_views:
                existing["views"] = merged_views
            continue
        seen[ident] = row
        deduped.append(row)
    return deduped


def _module_instances_index(conn, run_id, goal_version, *, scope="run", through_cursor=None):
    """Index caller-visible module instances by (module_id, version) using hierarchy & report-release rules."""
    out = {}
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v62_modules'").fetchone():
        return out
    from . import module_hierarchy, v62_reports

    if scope.startswith("module:"):
        parent_mid = module_hierarchy.module_instance_from_scope(scope)
        if not parent_mid:
            return out
        for child in module_hierarchy.children_of(conn, run_id, parent_mid):
            if goal_version is not None and child.get("goal_version") != goal_version:
                continue
            bucket = out.setdefault((child["module_id"], child["module_version"]), {"open": [], "finalized": []})
            if child["status"] == "OPEN":
                bucket["open"].append(child["module_instance_id"])
            else:
                bucket["finalized"].append(child["module_instance_id"])
        return out

    if scope != "run":
        return out

    # Run Lead visibility: direct top-level delegations only (depth < 2, no parent_module_instance_id),
    # and finalized reported modules must already be released to Run Lead via v62_reports.released_rows().
    hier_filter = (
        " AND NOT EXISTS (SELECT 1 FROM p0_module_hierarchy h "
        "WHERE h.module_instance_id=m.module_instance_id AND h.depth>=2)"
        if module_hierarchy.has_tables(conn)
        else ""
    )
    rows = conn.execute(
        "SELECT m.module_instance_id, m.module_id, m.module_version, m.status, m.grant_json, "
        "r.report_ref "
        "FROM v62_modules m LEFT JOIN v62_module_reports r "
        "ON r.run_id=m.run_id AND r.module_instance_id=m.module_instance_id "
        "WHERE m.run_id=? AND (? IS NULL OR m.goal_version=?)"
        + hier_filter
        + " ORDER BY m.rowid ASC",
        (run_id, goal_version, goal_version),
    ).fetchall()
    released_mids = {
        r["module_instance_id"]
        for r in v62_reports.released_rows(conn, run_id, through_cursor)
    }
    for r in rows:
        grant = json.loads(r["grant_json"] or "{}")
        if grant.get("parent_module_instance_id"):
            continue
        mid = r["module_instance_id"]
        if r["status"] == "OPEN":
            bucket = out.setdefault((r["module_id"], r["module_version"]), {"open": [], "finalized": []})
            bucket["open"].append(mid)
            continue
        if r["report_ref"] and mid not in released_mids:
            continue
        bucket = out.setdefault((r["module_id"], r["module_version"]), {"open": [], "finalized": []})
        bucket["finalized"].append(mid)
    return out


def _project_entry_action(
    row,
    scope,
    *,
    can_instantiate_recipe=False,
    available_tools=None,
    modern=False,
    module_instances=None,
    scope_info=None,
):
    """Single canonical invocation projection shared across list and detail views for all 5 blueprint classes."""
    kind = row.get("kind")
    status = row.get("status")
    plugin_cat = row.get("plugin_category")
    tools = frozenset(available_tools) if available_tools is not None else None
    tools_unknown = tools is None

    def _has_tool(name):
        return False if tools is None else (name in tools)

    def _unbound_reason():
        return "tool_binding_unknown" if tools_unknown else "tool_not_bound"

    if kind == "skill" or row.get("resource_form") == "knowledge_guide":
        return {
            "plugin_category": plugin_cat,
            "callable": False,
            "action": "read_only",
            "reason": "knowledge_guide" if row.get("resource_form") == "knowledge_guide" else "knowledge_skill",
        }

    if kind == "recipe":
        from . import v6_recipes
        if scope == "run" and can_instantiate_recipe and status == "available" and _has_tool(v6_recipes.INSTANTIATE):
            return {
                "plugin_category": plugin_cat,
                "callable": True,
                "action": "preview_then_adopt",
                "entry_tool": v6_recipes.INSTANTIATE,
                "preview_only": True,
                "note": "Preview returns ops/module_calls; submit via gx_decide_revision/gx_open_module (or adopt=true for macro join) to execute.",
            }
        if scope == "run" and can_instantiate_recipe and status == "preview_only" and _has_tool(v6_recipes.INSTANTIATE):
            return {
                "plugin_category": plugin_cat,
                "callable": True,
                "action": "preview_only",
                "entry_tool": v6_recipes.INSTANTIATE,
                "preview_only": True,
                "reason": "unverified_provider_closure",
                "note": "Closure evidence is insufficient for exact-environment equivalence; preview to adapt as regular add_node operations.",
            }
        if status == "shareable_suggest_lead":
            return {
                "plugin_category": plugin_cat,
                "callable": False,
                "action": "suggest_to_lead",
                "entry": "suggest_to_lead_for_gx_instantiate_recipe",
                "reason": "module_cannot_instantiate_recipe",
            }
        reason = _unbound_reason() if (scope == "run" and status in ("available", "preview_only")) else str(status or "unavailable")
        return {
            "plugin_category": plugin_cat,
            "callable": False,
            "action": "read_only" if (status == "reference_only" or reason == "tool_binding_unknown") else "unavailable",
            "reason": reason,
        }

    if kind == "module":
        mid = row.get("module_id")
        mver = row.get("version")
        can_open = _has_tool("gx_open_module")
        callable_now = bool(can_open and status == "available")
        action_doc = {
            "plugin_category": plugin_cat,
            "callable": callable_now,
            "action": "open_module" if callable_now else "read_only",
            "exact_target": {"module_id": mid, "module_version": mver},
        }
        if callable_now:
            action_doc["entry_tool"] = "gx_open_module"
            if isinstance(module_instances, dict) and (mid, mver) in module_instances:
                inst = module_instances[(mid, mver)]
                if inst.get("open"):
                    action_doc["continuation"] = "open_instance_exists"
                    action_doc["open_instance_ids"] = list(inst["open"])
                elif inst.get("finalized"):
                    if scope == "run":
                        action_doc["continuation"] = "open_successor_with_predecessor"
                        action_doc["predecessor_instance_ids"] = list(inst["finalized"])
                    else:
                        # L1->L2 opens skip automatic predecessor_handoff; expose completed child consultations
                        # without promising automated cross-authorization context inheritance.
                        action_doc["continuation"] = "prior_completed_instances"
                        action_doc["completed_instance_ids"] = list(inst["finalized"])
        else:
            action_doc["reason"] = _unbound_reason() if status == "available" else str(status or "unavailable")
        return action_doc

    if kind == "research" and isinstance(row.get("handler"), str):
        handler = row["handler"]
        callable_now = status == "available" and _has_tool(handler)
        reason = _unbound_reason() if status == "available" else str(status or "unavailable")
        return {
            "plugin_category": plugin_cat,
            "callable": callable_now,
            "action": "invoke_tool" if callable_now else ("read_only" if reason == "tool_binding_unknown" else "unavailable"),
            **({"entry_tool": handler} if callable_now else {"reason": reason}),
        }

    if status == "pinned_deployment_missing":
        return {
            "plugin_category": plugin_cat,
            "callable": False,
            "action": "unavailable",
            "reason": "pinned_deployment_missing",
        }
    if status == "needs_exact_provider":
        return {
            "plugin_category": plugin_cat,
            "callable": False,
            "action": "select_exact_provider",
            "reason": "needs_exact_provider",
            **({"selection_tool": "gx_select_capability"} if _has_tool("gx_select_capability") else {}),
        }
    if status in ("catalog_only", "reference_only"):
        return {
            "plugin_category": plugin_cat,
            "callable": False,
            "action": "read_only",
            "reason": status,
        }

    cap = row["reference"]
    can_decide = _has_tool("gx_decide_revision")
    can_select = _has_tool("gx_select_capability")
    can_run_step = _has_tool("gx_run_step")
    installed = row.get("installation_status", "installed") == "installed"

    def _method_action(callable_now: bool, action: str, **extra):
        return {"plugin_category": plugin_cat, "callable": callable_now, "action": action, **extra}

    if scope_info is not None:
        if scope_info["is_banned"](cap):
            return _method_action(False, "unavailable", reason="banned")
        if cap in scope_info["disabled"]:
            return _method_action(False, "unavailable", reason="explicitly_disabled")

    if can_run_step and installed and status in ("available", "selectable"):
        return _method_action(
            True,
            "execute",
            entry_tool="gx_run_step",
            exact_target={"capability": cap},
            **({"alternate_entry_tool": "gx_decide_revision"} if can_decide else {}),
        )

    if (
        status == "available"
        and row.get("execution_granted")
        and installed
        and (scope_info is None or cap in scope_info["enabled"])
    ):
        if can_decide:
            return _method_action(
                True,
                "execute",
                entry_tool="gx_decide_revision",
                exact_target={"op": "add_node", "capability": cap},
            )
        return _method_action(False, "read_only", reason=_unbound_reason())

    if status == "selectable" and (scope_info is None or installed):
        allow_atomic = scope_info is None or cap in scope_info["selectable"]
        if allow_atomic and modern and can_decide:
            return _method_action(
                True,
                "select_then_execute",
                requires_selection=True,
                atomic_select_via="gx_decide_revision",
                **({"selection_tool": "gx_select_capability"} if can_select else {}),
                entry_tool="gx_decide_revision",
                exact_target={"op": "add_node", "capability": cap},
            )
        if can_select:
            target = {"action": "enable", "method": cap}
            if scope_info is not None:
                target["revision"] = scope_info["revision"]
            return _method_action(
                True,
                "select_capability_first",
                requires_selection=True,
                entry_tool="gx_select_capability",
                selection_tool="gx_select_capability",
                exact_target=target,
            )
        return _method_action(False, "read_only", reason=_unbound_reason())

    return _method_action(
        False,
        "unavailable",
        reason="outside_scope" if scope_info is not None else str(status or "not_granted"),
    )


def _annotate_row_views_and_workflow(
    row,
    scope,
    *,
    can_instantiate_recipe=False,
    available_tools=None,
    modern=False,
    module_instances=None,
    scope_info=None,
):
    """Attach canonical classification once, compute entry_action, and derive workflow flags strictly from it."""
    kind = row.get("kind")
    if not (row.get("views") and row.get("plugin_category")):
        views, plugin_cat, plugin_cat_zh = catalog_taxonomy.classify_contribution(row)
        row["views"] = views
        row["plugin_category"] = plugin_cat
        row["plugin_category_zh"] = plugin_cat_zh
    else:
        row["plugin_category_zh"] = catalog_taxonomy.PLUGIN_CATEGORY_LABELS_ZH[row["plugin_category"]]
    action = _project_entry_action(
        row,
        scope,
        can_instantiate_recipe=can_instantiate_recipe,
        available_tools=available_tools,
        modern=modern,
        module_instances=module_instances,
        scope_info=scope_info,
    )
    row["entry_action"] = action
    if kind == "method":
        callable_now = bool(action.get("callable"))
        granted_now = bool(row.get("execution_granted", row.get("status") == "available"))
        entry_tool = action.get("entry_tool")
        act_name = action.get("action")
        if granted_now and callable_now:
            bstate = "bound"
        elif callable_now and entry_tool == "gx_run_step":
            bstate = "auto_bind_on_run"
        elif act_name in ("select_then_execute", "select_capability_first", "select_exact_provider"):
            bstate = "select_required"
        else:
            bstate = "unavailable"
        row["callable_now"] = callable_now
        row["binding_state"] = bstate
        if callable_now and entry_tool == "gx_run_step":
            hint = "Run directly via gx_run_step"
            if not granted_now:
                hint += " (auto-binds on first run)"
            row["action_hint"] = hint
        elif callable_now and entry_tool:
            row["action_hint"] = f"Callable via {entry_tool}"
        elif action.get("reason"):
            row["action_hint"] = f"Not directly runnable: {action['reason']}"
    if kind == "recipe":
        allowed = bool(action.get("callable")) and action.get("action") == "preview_then_adopt"
        row.update(executable_workflow=allowed, execution_granted=allowed, linked_knowledge=False)
        if allowed and action.get("entry_tool"):
            row["runnable_entry"] = action["entry_tool"]
        else:
            row.pop("runnable_entry", None)
        if action.get("action") != "suggest_to_lead":
            row.pop("entry", None)
    elif kind == "skill" or row.get("resource_form") == "knowledge_guide":
        row["executable_workflow"] = bool(action.get("callable"))
        row["linked_knowledge"] = True
        if row.get("resource_form") == "knowledge_guide":
            row["execution_granted"] = False
    return row


_LIST_DROPPED_KEYS = frozenset({
    "category",
    "views",
    "installation_status",
    "selection_tier",
    "selection_weight",
    "default_route",
    "canonical_method_id",
    "domain",
    "research_roles",
})


def _compact_catalog_list_item(item: dict, row: dict) -> dict:
    """Compact list-page projection applied strictly after permission, filtering, sorting, and pagination.

    Full details (including complete digest, full purpose/match_reason, full capability_facts,
    environment_readiness, views, and input_slot_specs) remain available on exact reference lookup.
    """
    is_recipe = row.get("kind") == "recipe"
    out = {}
    for k, v in item.items():
        if k in _LIST_DROPPED_KEYS:
            continue
        if not is_recipe and k in ("executable_workflow", "runnable_entry", "linked_knowledge"):
            continue
        if k == "environment_readiness":
            # Omit when cleanly ready; keep full diagnostic dict when unavailable/degraded.
            if isinstance(v, dict) and v.get("status") == "ready" and v.get("dependency_ready") is True:
                continue
            out[k] = v
            continue
        if k == "capability_facts" and isinstance(v, dict):
            cf = {"installed": bool(v.get("installed", False))}
            if v.get("reference_only"):
                cf["reference_only"] = True
            if v.get("executed_in_run"):
                cf["executed_in_run"] = True
            if v.get("dependency_ready") is not True:
                cf["dependency_ready"] = v.get("dependency_ready")
            if v.get("env_probe_policy"):
                cf["env_probe_policy"] = v["env_probe_policy"]
            out[k] = cf
            continue
        if not is_recipe and k == "digest" and isinstance(v, str) and len(v) > 16:
            out[k] = v[:16]
            continue
        if k == "purpose" and isinstance(v, str) and len(v) > 160:
            out[k] = v[:157].rstrip() + "..."
            continue
        if k == "match_reason" and isinstance(v, str) and len(v) > 72:
            out[k] = v[:69].rstrip() + "..."
            continue
        out[k] = v
    return out


def query(conn, run_id, brief, args, inputs, *, can_instantiate_recipe=False, available_tools=None,
          validate_domain=None):
    scope = brief.get("scope", "")
    if scope != "run" and not scope.startswith("module:"):
        raise ScopeDenied("This task has no discovery grant")
    raw_kind = args.get("kind", "all")
    raw_view = args.get("view")
    raw_plugin_cat = args.get("plugin_category")
    kinds = {"all", "module", "method", "research", "database", "skill", "recipe"}
    view_filter = None
    if raw_view is not None:
        view_filter = catalog_taxonomy.normalize_view(raw_view)
        if view_filter is None:
            raise SchemaInvalid(
                "Unknown catalogue view; choose from all, " + ", ".join(catalog_taxonomy.QUICK_VIEWS)
            )
    plugin_cat_filter = None
    if raw_plugin_cat is not None:
        if catalog_taxonomy.fold_term(raw_plugin_cat) in ("all", "全部"):
            plugin_cat_filter = "all"
        else:
            plugin_cat_filter = catalog_taxonomy.normalize_plugin_category(raw_plugin_cat)
            if plugin_cat_filter is None:
                raise SchemaInvalid(
                    "Unknown plugin_category; choose from " + ", ".join(catalog_taxonomy.PLUGIN_CATEGORIES)
                )
    if raw_kind in kinds:
        kind = raw_kind
    else:
        # Allow passing a quick view name (English or Chinese) directly in `kind` as well.
        as_view = catalog_taxonomy.normalize_view(raw_kind)
        if as_view is None:
            raise SchemaInvalid("Unknown catalogue kind")
        kind = "all"
        view_filter = view_filter or as_view
    required = args.get("required_outputs", [])
    if not isinstance(required, list) or any(not isinstance(x, str) or not x.strip() for x in required):
        raise SchemaInvalid("required_outputs must contain named outputs or output types")
    tax_domain = args.get("taxonomy_domain")
    tax_activity = args.get("taxonomy_activity")
    tax_task = args.get("taxonomy_task")
    obj_tag = args.get("object_tag")
    from ..capabilities import contract as _cap_contract_q
    consumes_ot = _cap_contract_q.validate_object_type(args["consumes"], where="consumes") if "consumes" in args else None
    produces_ot = _cap_contract_q.validate_object_type(args["produces"], where="produces") if "produces" in args else None
    active = v62_catalog._methods(conn, run_id, inputs)
    # Build ONE unified visible base set for this (scope, inputs), then narrow by kind/view/taxonomy.
    base_rows = []
    base_rows.extend(_method_rows(conn, run_id, brief, inputs, active,
                                  reference=args.get("reference") or args.get("query"),
                                  provider=args.get("provider")))
    if inputs.get("harness_policy") == harness_policy.VERSION:
        from . import knowledge_skills
        installed = _snapshot().skills
        base_rows.extend(dict(s) for s in installed)
        base_rows.extend(
            dict(s) for s in knowledge_skills.scoped_cards(conn, run_id, brief, installed, reference=args.get("reference"))
        )
    from . import atomic_select
    scope_info = atomic_select.scope_for_run(conn, run_id, scope=scope)
    # Narrow resource scanning to the requested kind so non-recipe queries never scan closed runs.
    if kind == "all":
        resource_kinds = ("skill", "recipe", "research", "database")
    elif kind == "recipe":
        resource_kinds = ("recipe",)
    elif kind == "skill":
        resource_kinds = ("skill",)
    elif kind == "module":
        resource_kinds = ()
    else:
        resource_kinds = ("skill", "research", "database")
    recipe_defs = {}
    need_recipe_defs = True
    for resource_kind in resource_kinds:
        records = catalog_resources.rows_for_kind(
            conn, run_id, brief, resource_kind,
            active if resource_kind == "recipe" else (), (), current_reading=True,
            include_references=False,
            scope_info=scope_info if resource_kind == "recipe" else None,
            sanitize_public=(resource_kind == "recipe"),
            recipe_definitions_out=(recipe_defs if (resource_kind == "recipe" and need_recipe_defs) else None),
        )
        base_rows.extend(dict(r, kind=resource_kind) for r in records)
    modules = v62_catalog.module_choices(inputs.get("research_catalog") or {})
    snap_methods = _snapshot(include_archived=False).methods if modules else ()
    modern_policy = harness_policy.enabled(inputs)
    current_policy = inputs.get("harness_policy") == harness_policy.VERSION
    for mod in modules:
        if scope == "run" or (mod["module_id"], mod["version"]) == (brief.get("module_id"), brief.get("module_version")):
            base_rows.append(
                v62_catalog.catalog_module_row(
                    mod,
                    method_rows=active,
                    active_choices=(scope_info.get("selectable") if isinstance(scope_info, dict) else {}),
                    is_banned=(scope_info.get("is_banned") if isinstance(scope_info, dict) else None),
                    installed_methods=snap_methods,
                    autonomous=modern_policy,
                    harness_current=current_policy,
                )
            )
    unavailable_assets = []
    public_method_survey = brief.get("catalog_access") == "public_methods"
    if scope == "run" or public_method_survey:
        occupied = {(row["kind"], row["reference"]) for row in base_rows}
        references, unavailable_assets = catalog_resources.reference_rows("all" if scope == "run" else "method", occupied)
        base_rows.extend(references)

    can_open_modules = bool(available_tools is not None and "gx_open_module" in available_tools)
    through_cursor = (brief.get("trigger") or {}).get("through_cursor")
    module_instances = (
        _module_instances_index(conn, run_id, brief.get("goal_version"), scope=scope, through_cursor=through_cursor)
        if can_open_modules
        else {}
    )
    base_rows = [
        _annotate_row_views_and_workflow(
            r,
            scope,
            can_instantiate_recipe=can_instantiate_recipe,
            available_tools=available_tools,
            modern=modern_policy,
            module_instances=module_instances,
            scope_info=scope_info,
        )
        for r in _dedup_rows(base_rows)
    ]

    # Narrow from unified base set by `kind`
    if kind == "all":
        rows = list(base_rows)
    elif kind in ("method", "research", "database"):
        rows = [
            r for r in base_rows
            if r["kind"] == kind or (r["kind"] == "method" and kind in r.get("_kinds", ()))
        ]
    else:
        rows = [r for r in base_rows if r["kind"] == kind]

    if args.get("provider"):
        rows = [r for r in rows if r.get("provider") == args["provider"]]
    context = brief.get("catalog_discovery") or {}
    materials = context.get("available_inputs", brief.get("materials", ()))
    facts = input_domain.InputFacts(ArtifactService(conn), run_id, preview=True)
    visible_active = {r["reference"] for r in rows if r["kind"] == "method" and r["execution_granted"]}
    observations = (method_health.recent(conn, run_id, [m for m in active if m["capability_version"] in visible_active])
                    if scope == "run" else {})
    current = harness_policy.enabled(inputs)
    if current and observations:
        # Redacted module nodes identify a Job, but its choice of method belongs to the
        # researcher until evidence is shared. Avoid disclosing it via a health lookup.
        redacted = {n["job_id"] for n in brief.get("nodes", ()) if n.get("job_id") and "commission" not in n}
        observations = {cap: item for cap, item in observations.items() if item.get("job_id") not in redacted}
    revision = {}
    envs = {}
    env_readiness_cache = {}
    routing_families = _routing_families()
    scope_rows_by_family = _index_rows_by_family(base_rows)
    if current:
        number = (capability_views.current(conn, run_id)["revision"] if scope == "run" else
                  module_methods.revision(conn, run_id, scope))
        revision = {"capability_revision": number}
    if reference := args.get("reference"):
        matches = [r for r in rows if r["reference"] == reference or r.get("proposal_ref") == reference]
        if not matches:
            raise ScopeDenied(
                "Catalogue reference is unavailable within this scope",
                details={
                    "reason": "catalog_reference_unavailable",
                    "field": "reference",
                    "suggested_tool": "gx_query_catalog",
                    "recovery_hint": "Call gx_query_catalog without reference (e.g. kind or query) to list entries available in this scope.",
                },
            )
        if len(matches) > 1:
            message = "Multiple catalogue entries match; specify the kind and exact provider"
            if any(r.get("proposal_ref") for r in matches):
                message += ", or use a proposed card's proposal_ref as reference"
            raise SchemaInvalid(message, details={"candidates": [{"kind": r["kind"], "provider": r.get("provider"),
                "digest": r["digest"], **({"proposal_ref": r["proposal_ref"]} if r.get("proposal_ref") else {})}
                for r in matches]})
        row = matches[0]
        ref_matched_in: list[str] = []
        ref_matched_out: list[str] = []
        ref_out_types: dict[str, str] = {}
        if consumes_ot is not None or produces_ot is not None:
            ot_ok, ref_matched_in, ref_matched_out, ref_out_types = _matching_object_type_slots(
                row, consumes_ot=consumes_ot, produces_ot=produces_ot,
            )
            if not ot_ok:
                raise SchemaInvalid(
                    f"Catalogue reference {reference!r} does not satisfy the requested object_type filter",
                    details={
                        "reason": "filter_mismatch",
                        "reference": reference,
                        **({"consumes": consumes_ot} if consumes_ot is not None else {}),
                        **({"produces": produces_ot} if produces_ot is not None else {}),
                    },
                )
        if "slice_steps" in args:
            if row["kind"] != "recipe" or row.get("status") == "reference_only":
                raise SchemaInvalid("slice_steps requires an exact authorized recipe with a saved or recovered definition")
            rkey = (row["reference"], row.get("digest"))
            if rkey not in recipe_defs:
                raise ScopeDenied("Recipe definition is unavailable for slicing within this scope")
            from . import recipe_views
            vis_keys = recipe_views.visible_recipe_keys(base_rows, recipe_defs)
            can_decide = ("gx_decide_revision" in available_tools if available_tools is not None
                          else (scope == "run" or "gx_decide_revision" in (brief.get("allowed_tools") or ())))
            sliced = recipe_views.slice_recipe(
                recipe_defs[rkey], row["digest"], args["slice_steps"], reference=row["reference"], base_rows=base_rows,
                visible_keys=vis_keys, named_inputs=harness_policy.named_method_inputs(inputs), can_decide=can_decide)
            slice_graph = recipe_views.project_recipe_graph(
                recipe_defs[rkey], row["digest"], reference=row["reference"], base_rows=base_rows, visible_keys=vis_keys
            )
            hybrid = _project_hybrid_workflow_view(
                conn, run_id, scope, brief, row, recipe_defs[rkey], slice_graph, materials, available_tools,
                slice_payload=sliced,
            ) if current else None
            ws_plan = None
            if available_tools is not None and "gx_run_step" in available_tools:
                from . import pi_method_scope as _pms_sl, workspace_objects as _ws_obj_sl, workspace_steps as _ws_st_sl
                p0_spec_sl = inputs.get("p0_spec") if isinstance(inputs.get("p0_spec"), dict) else {}
                disabled_sl = set((scope_info or {}).get("disabled") or ()) | set(_pms_sl.pi_disabled_capabilities(conn, run_id))
                for _dk in ("disabled_capabilities", "paused_capabilities"):
                    if isinstance(p0_spec_sl.get(_dk), list):
                        disabled_sl.update(str(v) for v in p0_spec_sl[_dk] if isinstance(v, str))
                pi_ceil_sl = _pms_sl.ceiling(conn, run_id)
                allowed_sl = (set(pi_ceil_sl) | set((scope_info or {}).get("enabled") or ())) if pi_ceil_sl is not None else None
                ws_plan = recipe_views.project_workspace_steps_plan(
                    recipe_defs[rkey],
                    row["digest"],
                    reference=row["reference"],
                    base_rows=base_rows,
                    visible_keys=vis_keys,
                    slice_payload=sliced,
                    same_run_outputs=_same_run_reusable_outputs_readonly(conn, run_id, brief, materials=materials),
                    include_saved_parameters=False,
                    workspace_open_catalog=(scope == "run" and _ws_obj_sl.workspace_api_version(conn, run_id) >= 1),
                    disabled_capabilities=disabled_sl,
                    is_banned=(scope_info or {}).get("is_banned"),
                    allowed_capabilities=allowed_sl,
                    bound_providers=_ws_st_sl.run_bound_providers(conn, run_id, inputs),
                )
            return {
                **revision,
                **sliced,
                **({"hybrid_workflow_view": hybrid} if hybrid is not None else {}),
                **({"workflow_steps_plan": ws_plan} if ws_plan is not None else {}),
            }
        if row["kind"] == "module":
            spec = v62_catalog.resolve(conn, run_id, row["module_id"], row["version"], allow_static=True)
            if scope != "run":
                spec["capabilities"] = [c for c in spec["capabilities"] if c in brief.get("allowed_method_ids", [])]
                spec["tools"] = [t for t in spec["tools"] if t in brief.get("allowed_tools", [])]
        else:
            spec = row.get("_spec", row)
            if row["kind"] == "recipe":
                spec = {k: v for k, v in spec.items() if not k.startswith("_")}
        recipe_graph = None
        if row["kind"] == "recipe" and row.get("status") != "reference_only" and (row["reference"], row.get("digest")) in recipe_defs:
            from . import recipe_views
            vis_keys = recipe_views.visible_recipe_keys(base_rows, recipe_defs)
            recipe_graph = recipe_views.attach_interface_differ_flag(
                recipe_views.project_recipe_graph(recipe_defs[(row["reference"], row["digest"])], row["digest"], reference=row["reference"], base_rows=base_rows, visible_keys=vis_keys),
                recipe_defs, base_rows=base_rows, visible_keys=vis_keys,
            )
        facts_view = {}
        env_readiness = None
        if current and (row["kind"] == "method" or row["status"] == "reference_only"):
            seen = catalog_facts.executions(conn, run_id, brief, [reference])
            facts_view["capability_facts"] = catalog_facts.project(conn, row, seen, envs)
        if row["kind"] == "method" or row["status"] == "reference_only":
            env_readiness = catalog_taxonomy.environment_readiness(
                conn,
                row.get("_dependencies"),
                env_readiness_cache,
                installed=row.get("installation_status") == "installed",
                reference_only=row.get("status") == "reference_only",
                status=row.get("status"),
            )
        dispatch_example = None
        autofilled_inputs: dict[str, str] = {}
        produced_by_methods: dict[str, list[dict[str, str]]] = {}
        slot_accepts: dict[str, str] = {}
        if row["kind"] == "method":
            from ..capabilities import contract as _cap_contract_meta
            # 1) Exact major-version typed producers for each declared input_object_types slot (never guess across major versions!)
            in_ots = row.get("input_object_types") or {}
            if isinstance(in_ots, dict):
                for srole, slot_ot in in_ots.items():
                    if not (isinstance(srole, str) and isinstance(slot_ot, str) and _cap_contract_meta.OBJECT_TYPE_RE.fullmatch(slot_ot)):
                        continue
                    prods: list[dict[str, str]] = []
                    seen_prod: set[tuple[str, str]] = set()
                    for other_row in rows:
                        if other_row.get("kind") != "method" or other_row.get("reference") == row["reference"]:
                            continue
                        ok_p, _, matched_outs, other_ots = _matching_object_type_slots(other_row, produces_ot=slot_ot)
                        if not ok_p:
                            continue
                        for oname in matched_outs:
                            pkey = (str(other_row["reference"]), oname)
                            if pkey in seen_prod:
                                continue
                            seen_prod.add(pkey)
                            prods.append({
                                "reference": str(other_row["reference"]),
                                "output": oname,
                                "object_type": str(other_ots.get(oname) or slot_ot),
                            })
                            if len(prods) >= 5:
                                break
                        if len(prods) >= 5:
                            break
                    if prods:
                        produced_by_methods[srole] = prods
            # 1b) Structural output-stem/kind producer discovery for typed roles lacking explicit input_object_types
            #     (e.g., `panel` -> `panel.json` / `file:enzyme_variant_panel`; `msa_a3m` -> `*.a3m`).
            _GENERIC_ROLES = frozenset({"input", "inputs", "source", "sources", "request", "query", "file", "data", "scope", "archive"})
            declared_in_ots = in_ots if isinstance(in_ots, dict) else {}
            for srole in _input_roles(row):
                if srole in produced_by_methods or srole in declared_in_ots or not isinstance(srole, str):
                    continue
                r_norm = srole.strip().lower().replace("-", "_")
                if len(r_norm) < 3 or r_norm in _GENERIC_ROLES:
                    continue
                prods_s: list[dict[str, str]] = []
                seen_s: set[tuple[str, str]] = set()
                for other_row in rows:
                    if other_row.get("kind") != "method" or other_row.get("reference") == row["reference"]:
                        continue
                    for o in (other_row.get("outputs") or ()):
                        if not isinstance(o, dict) or not o.get("name"):
                            continue
                        oname = str(o["name"])
                        okind = str(o.get("kind") or "")
                        if okind.startswith("dir:"):
                            continue
                        base_name = oname.rsplit("/", 1)[-1]
                        if "." in base_name:
                            raw_stem, raw_ext = base_name.rsplit(".", 1)
                        else:
                            raw_stem, raw_ext = base_name, ""
                        ostem = raw_stem.lower().replace("-", "_")
                        oext = raw_ext.lower()
                        k_suf = okind.split(":", 1)[-1].lower().replace("-", "_")
                        matched_role = (
                            ostem == r_norm
                            or k_suf == r_norm
                            or k_suf.endswith("_" + r_norm)
                            or (
                                oext in ("a3m", "cif", "pdb", "fasta", "sdf", "mol2")
                                and r_norm.endswith("_" + oext)
                                and r_norm.split("_", 1)[0] in ostem
                            )
                        )
                        if not matched_role:
                            continue
                        pkey = (str(other_row["reference"]), oname)
                        if pkey in seen_s:
                            continue
                        seen_s.add(pkey)
                        prods_s.append({
                            "reference": str(other_row["reference"]),
                            "output": oname,
                            "output_kind": okind or "file",
                        })
                        if len(prods_s) >= 5:
                            break
                    if len(prods_s) >= 5:
                        break
                if prods_s:
                    produced_by_methods[srole] = prods_s
            # 2) Project declared per-slot `accepts` from method_card.applicable_domain (zero invented accepts)
            mc_doc = (spec.get("method_card") if isinstance(spec, dict) else None) or (row.get("method") if isinstance(row.get("method"), dict) else None)
            app_dom = (
                (mc_doc.get("applicable_domain") if isinstance(mc_doc, dict) else None)
                or (spec.get("applicable_domain") if isinstance(spec, dict) else None)
            )
            if isinstance(app_dom, dict):
                for srole in _input_roles(row):
                    sdom = app_dom.get(srole)
                    if isinstance(sdom, dict) and isinstance(sdom.get("accepts"), str) and sdom["accepts"].strip():
                        slot_accepts[srole] = sdom["accepts"].strip()
        entry_action = row.get("entry_action") if isinstance(row.get("entry_action"), dict) else {}
        if (
            current
            and row["kind"] == "method"
            and row.get("status") in ("available", "selectable")
            and entry_action.get("callable") is True
            and entry_action.get("action") in ("execute", "select_then_execute", "select_capability_first")
        ):
            roles = _input_roles(row)
            slot_specs = row.get("input_slot_specs") or []
            opt_set = {s["role"] for s in slot_specs if isinstance(s, dict) and s.get("optional")}
            from ..capabilities import contract as _cap_contract
            ptpl = _cap_contract.extract_parameter_template(spec if isinstance(spec, dict) else row)
            p_defaults = ptpl["defaults"]
            refs = {role: f"<{'optional_' if role in opt_set else ''}artifact_ref:{role}>" for role in roles}
            grouped = row.get("grouped_inputs") if isinstance(row.get("grouped_inputs"), dict) else None
            if grouped:
                gmin = max(1, int(grouped.get("min_count", 1)))
                used_roles = set(refs)
                added = 0
                idx = 0
                while added < gmin:
                    grole = f"input_{chr(ord('A') + idx)}" if idx < 26 else f"input_{idx + 1}"
                    idx += 1
                    if grole not in used_roles:
                        used_roles.add(grole)
                        refs[grole] = f"<grouped_artifact_ref:{grole}>"
                        added += 1
            add_node_example = {
                "op": "add_node",
                "capability": row["reference"],
                "inputs": ([{"role": role, "ref": ref} for role, ref in refs.items()]
                           if harness_policy.named_method_inputs(inputs) else refs or []),
                "parameters": p_defaults,
                "question": "<scientific question>",
            }
            if entry_action.get("entry_tool") == "gx_run_step" or (
                entry_action.get("action") == "select_exact_provider"
                and available_tools is not None
                and "gx_run_step" in available_tools
                and row.get("installation_status", "installed") == "installed"
                and row.get("provider")
            ):
                from . import workspace_objects
                multi_roles = {
                    s["role"]
                    for s in slot_specs
                    if isinstance(s, dict)
                    and isinstance(s.get("role"), str)
                    and (s.get("multiple") is True or (isinstance(s.get("max_items"), int) and s["max_items"] > 1))
                }
                # Conservative editable autofill: ONLY when a fixed typed slot matches EXACTLY ONE visible,
                # unretracted run-local object by declared compatible object_type (never guess when ambiguous!).
                slot_spec_by_role = {
                    s["role"]: s for s in slot_specs if isinstance(s, dict) and isinstance(s.get("role"), str)
                }
                in_ots_map = row.get("input_object_types") or {}
                run_objs = None
                if isinstance(in_ots_map, dict) and in_ots_map and workspace_objects.workspace_api_version(conn, run_id) >= 1:
                    vis_allow = None
                    if scope != "run":
                        vis_allow = list(brief.get("visible_refs") or brief.get("evidence_refs") or ())
                    run_objs = workspace_objects.shared_run_objects(
                        conn, run_id, include_retracted=False, allowed_refs=vis_allow,
                    )
                ws_inputs = {}
                for role, ref_val in refs.items():
                    filled = ref_val
                    slot_ot = in_ots_map.get(role) if isinstance(in_ots_map, dict) else None
                    sspec = slot_spec_by_role.get(role) or {}
                    if (
                        run_objs is not None
                        and isinstance(slot_ot, str)
                        and slot_ot
                        and not sspec.get("default_from")
                        and not sspec.get("authorized_lookup")
                    ):
                        ot_matches = [
                            o["artifact_ref"]
                            for o in run_objs
                            if isinstance(o.get("object_type"), str)
                            and _cap_contract.object_types_compatible(slot_ot, o["object_type"])
                        ]
                        if len(ot_matches) == 1:
                            filled = ot_matches[0]
                            autofilled_inputs[role] = filled
                    ws_inputs[role] = [filled] if role in multi_roles else filled
                card_provs = {
                    r.get("provider")
                    for r in base_rows
                    if r.get("kind") == "method" and r.get("reference") == row["reference"] and r.get("provider")
                }
                ws_step_args: dict[str, Any] = {
                    "capability": row["reference"],
                    **({"provider": row["provider"]} if row.get("provider") and (len(card_provs) > 1 or row.get("status") == "needs_exact_provider") else {}),
                    "inputs": ws_inputs,
                    "parameters": p_defaults,
                    "question": "<scientific question>",
                    "wait": True,
                }
                dispatch_example = {
                    "tool": "gx_run_step",
                    "arguments": ws_step_args,
                }
            elif entry_action.get("action") == "select_capability_first":
                step1_args = dict(entry_action.get("exact_target") or {"action": "enable", "method": row["reference"]})
                dispatch_example = {
                    "tool": "gx_select_capability",
                    "arguments": step1_args,
                }
                if available_tools is not None and "gx_decide_revision" in available_tools:
                    dispatch_example["after_selection"] = add_node_example
            else:
                dispatch_example = add_node_example
        extra_meta = {"entry": row["entry"]} if row["kind"] == "recipe" and "entry" in row else {}
        for k in (
            "views", "plugin_category", "plugin_category_zh", "taxonomy_paths", "object_tags", "produces", "acts_on",
            "input_slot_specs", "input_object_types", "grouped_item_object_type", "grouped_inputs",
            "resource_form", "implementation_mode", "step_purposes",
            "executable_workflow", "linked_knowledge", "runnable_entry", "entry_action",
            "callable_now", "binding_state", "action_hint",
            "can_python_transform", "readonly", "authorized_capabilities", "selectable_capabilities", "effective_method_count",
            "selection_weight", "selection_tier", "default_route", "eval_card", "workflow_card",
        ):
            if k in row and row[k] is not None:
                extra_meta[k] = row[k]
        if row["kind"] == "method":
            from ..capabilities import contract as _cap_contract
            _ps_src = spec if isinstance(spec, dict) else row
            ptpl_meta = _cap_contract.extract_parameter_template(_ps_src)
            extra_meta["parameter_contract_state"] = ptpl_meta["state"]
            if (ps := _ps_src.get("parameter_specs")) is not None:
                extra_meta["parameter_specs"] = ps
                extra_meta["required_parameters"] = ptpl_meta["required_parameters"]
                has_exec_example = isinstance(dispatch_example, dict) and (
                    dispatch_example.get("op") == "add_node"
                    or "after_selection" in dispatch_example
                    or dispatch_example.get("tool") == "gx_run_step"
                )
                if ptpl_meta["required_parameters"] and has_exec_example:
                    extra_meta["dispatch_example_is_template"] = True
        version_facts = _family_version_facts(row, scope_rows_by_family, routing_families)
        dispatch_preview = _detail_dispatch_preview(
            conn, run_id, scope, row, version_facts, scope_info=scope_info
        )
        rsi_hints = []
        if row["kind"] == "method" and not conn.in_transaction:
            try:
                from . import cross_run_rsi, upgrade_flags
                rsi_pol = upgrade_flags.rsi_rollout_policy(conn, run_id)
                if rsi_pol.get("enabled") and rsi_pol.get("site_db_path"):
                    conds = cross_run_rsi.infer_input_conditions_from_materials(conn, run_id, materials)
                    cur_ev_row = conn.execute(
                        "SELECT COALESCE(MAX(event_id), 0) FROM events WHERE run_id=?", (run_id,)
                    ).fetchone()
                    cur_ev_seq = int(cur_ev_row[0]) if cur_ev_row else 0
                    res = cross_run_rsi.SiteRsiStore(rsi_pol["site_db_path"]).match_hints_for_seat(
                        run_id=run_id,
                        task_ref=str(brief.get("task_id") or "catalog_query"),
                        seat_scope=str(scope or "run"),
                        capability_version=row["reference"],
                        resolved_capability=row["reference"],
                        exposure_event_seq=cur_ev_seq,
                        input_conditions=conds,
                        rollout_policy=rsi_pol,
                    )
                    rsi_hints = list(res.get("hints") or ())
            except Exception:
                rsi_hints = []
        allow_dyn_detail = (not current) if validate_domain is None else bool(validate_domain)
        cov = (_input_status(row, materials, facts, allow_dynamic_validator=allow_dyn_detail)
               if row["kind"] == "method" else
               _input_status(row, materials, facts, allow_dynamic_validator=False)
               if row["kind"] == "recipe" else None)
        if cov and cov.get("status") == "role_names_match":
            from . import capability_summary
            fit = capability_summary.evaluate_material_fit(row, capability_summary.normalize_visible_materials(brief))
            if fit.get("state") != "matched":
                cov = {**cov, "material_fit": fit}
        pack_sigs: dict[str, list[dict[str, Any]]] = {}
        if row["kind"] == "method":
            from . import python_transform as _pt
            slot_ots = [*(row.get("input_object_types") or {}).values(), row.get("grouped_item_object_type"),
                        *((spec.get("output_object_types") or {}).values() if isinstance(spec, dict) else ())]
            pack_sigs = _pt.pack_signatures_for_namespaces({ot.split(".", 1)[0] for ot in slot_ots if isinstance(ot, str) and "." in ot})
        hybrid_view = (
            _project_hybrid_workflow_view(
                conn, run_id, scope, brief, row, recipe_defs[(row["reference"], row["digest"])],
                recipe_graph, materials, available_tools,
            )
            if current and row["kind"] == "recipe" and recipe_graph is not None and (row["reference"], row["digest"]) in recipe_defs
            else None
        )
        ws_plan_detail = None
        if (
            row["kind"] == "recipe"
            and recipe_graph is not None
            and (row["reference"], row["digest"]) in recipe_defs
            and available_tools is not None
            and "gx_run_step" in available_tools
        ):
            from . import pi_method_scope as _pms_dt, recipe_views as _rv_plan, workspace_objects as _ws_obj_dt, workspace_steps as _ws_st_dt
            vis_keys_p = _rv_plan.visible_recipe_keys(base_rows, recipe_defs)
            p0_spec_dt = inputs.get("p0_spec") if isinstance(inputs.get("p0_spec"), dict) else {}
            disabled_dt = set((scope_info or {}).get("disabled") or ()) | set(_pms_dt.pi_disabled_capabilities(conn, run_id))
            for _dk in ("disabled_capabilities", "paused_capabilities"):
                if isinstance(p0_spec_dt.get(_dk), list):
                    disabled_dt.update(str(v) for v in p0_spec_dt[_dk] if isinstance(v, str))
            pi_ceil_dt = _pms_dt.ceiling(conn, run_id)
            allowed_dt = (set(pi_ceil_dt) | set((scope_info or {}).get("enabled") or ())) if pi_ceil_dt is not None else None
            ws_plan_detail = _rv_plan.project_workspace_steps_plan(
                recipe_defs[(row["reference"], row["digest"])],
                row["digest"],
                reference=row["reference"],
                base_rows=base_rows,
                visible_keys=vis_keys_p,
                same_run_outputs=_same_run_reusable_outputs_readonly(conn, run_id, brief, materials=materials),
                include_saved_parameters=False,
                workspace_open_catalog=(scope == "run" and _ws_obj_dt.workspace_api_version(conn, run_id) >= 1),
                disabled_capabilities=disabled_dt,
                is_banned=(scope_info or {}).get("is_banned"),
                allowed_capabilities=allowed_dt,
                bound_providers=_ws_st_dt.run_bound_providers(conn, run_id, inputs),
            )
        return {**revision, **facts_view, **extra_meta, **version_facts,
                "kind": row["kind"], "reference": row["reference"], "spec": spec, "status": row["status"],
                "execution_granted": row.get("execution_granted", row["status"] == "available"), "provider": row.get("provider"),
                **({"installation_status": row["installation_status"],
                    "environment_readiness": env_readiness, "input_coverage": cov}
                   if row["kind"] == "method" else {"input_coverage": cov} if row["kind"] == "recipe" else {}),
                **({"dispatch_example": dispatch_example} if dispatch_example is not None else {}),
                **({"autofilled_inputs": autofilled_inputs} if autofilled_inputs else {}),
                **({"produced_by_methods": produced_by_methods} if produced_by_methods else {}),
                **({"slot_accepts": slot_accepts} if slot_accepts else {}),
                **({"dispatch_preview": dispatch_preview} if dispatch_preview is not None else {}),
                **({"recipe_graph": recipe_graph} if recipe_graph is not None else {}),
                **({"hybrid_workflow_view": hybrid_view} if hybrid_view is not None else {}),
                **({"workflow_steps_plan": ws_plan_detail} if ws_plan_detail is not None else {}),
                **({"rsi_hints": rsi_hints} if rsi_hints else {}),
                **({"domain_pack_signatures": pack_sigs} if pack_sigs else {}),
                **({"matching_input_slots": ref_matched_in} if consumes_ot is not None else {}),
                **({"matching_output_slots": ref_matched_out} if produces_ot is not None else {}),
                **({"output_object_types": ref_out_types} if ref_out_types and (consumes_ot is not None or produces_ot is not None) else {}),
                **({"execution_health": observations.get(row["reference"], {"status": "unobserved"})}
                   if row["kind"] == "method" and scope == "run" and row["execution_granted"] else {})}

    query_text = args.get("query", "")
    words = _words(query_text)
    name_terms = set(words) - _GENERIC_TERMS
    requested_collections = _requested_collections(rows, words, query_text, name_terms)
    # Embedded terms aid recall, but scoring a recognized alias compound and its
    # substrings separately rewards incidental words in method identifiers.
    alias_words = {term for term in words if term in _ALIASES}
    subsumed_terms = {
        term for term in words
        if any(term != other and term in other for other in alias_words)
    }
    non_split_subsumed = set()
    q_folded = _fold(query_text)
    non_split_aliases = sorted(
        (term for term in alias_words if not term.isascii() and term not in _SPLIT_CONCEPT_KEYS),
        key=len,
        reverse=True,
    )
    for term in alias_words:
        if term.isascii():
            continue
        longer = [other for other in non_split_aliases if len(other) > len(term) and term in other]
        if longer:
            masked = q_folded
            for other in longer:
                masked = masked.replace(other, " ")
            if term not in masked:
                non_split_subsumed.add(term)
    context_words = _context_words(context)
    candidates = []
    matched_before_view = []
    for row in rows:
        if args.get("category") and args["category"] not in [row.get("category"), *row.get("focuses", ())]:
            continue
        if (tax_domain or tax_activity or tax_task) and not catalog_taxonomy.matches_taxonomy_paths(
            row.get("taxonomy_paths", ()), domain=tax_domain, activity=tax_activity, task=tax_task
        ):
            continue
        if obj_tag and not catalog_taxonomy.matches_object_tag(row, obj_tag):
            continue
        matched_in_slots: list[str] = []
        matched_out_slots: list[str] = []
        row_out_types: dict[str, str] = {}
        if consumes_ot is not None or produces_ot is not None:
            ot_ok, matched_in_slots, matched_out_slots, row_out_types = _matching_object_type_slots(
                row, consumes_ot=consumes_ot, produces_ot=produces_ot,
            )
            if not ot_ok:
                continue
        fields = _fields(row)
        matches = _match(fields, words)
        pos_fields = _positive_fields(row)
        context_matches = _match(fields if words else pos_fields, context_words, whole_token_ascii=True)
        exact = bool(query_text) and _fold(query_text) == fields["reference"]
        if words and not matches and not exact:
            continue
        matched_before_view.append(row)
        if view_filter and view_filter != "all" and view_filter not in row.get("views", ()):
            continue
        if plugin_cat_filter and plugin_cat_filter != "all" and row.get("plugin_category") != plugin_cat_filter:
            continue
        outputs = _outputs(row)
        matched_outputs = {}
        for name, (aliases, evidence) in outputs.items():
            supplied = {_fold(alias) for alias in aliases if isinstance(alias, str)}
            for requested in required:
                if _fold(requested) in supplied:
                    matched_outputs.setdefault(requested, []).append({"output": name, **evidence})
        missing = [v for v in required if v not in matched_outputs]
        input_cov = (
            _input_status(row, materials, facts, allow_dynamic_validator=False)
            if row["kind"] == "method"
            else {}
        )
        domain_fit = input_cov.get("domain", {}).get("status")
        summary = {key: row[key] for key in (
            "reference", "kind", "category", "plugin_category", "plugin_category_zh", "status", "digest", "provider",
            "cost_class", "module_id", "version", "canonical_method_id",
            "domain", "use", "proposal_ref", "views", "research_roles",
            "executable_workflow", "linked_knowledge", "runnable_entry", "entry_action",
            "callable_now", "binding_state", "action_hint",
            "selection_weight", "selection_tier", "default_route",
        ) if key in row}
        if row["kind"] == "recipe" and "entry" in row:
            summary["entry"] = row["entry"]
        if row["kind"] == "module":
            for mkey in ("focuses", "input_roles", "published_inputs_only", "can_python_transform", "readonly", "effective_method_count"):
                if mkey in row:
                    summary[mkey] = row[mkey]
        summary.update(
            purpose=str(row.get("purpose", ""))[:160],
            execution_granted=row.get("execution_granted", row["status"] == "available"),
            match_reason=(
                "exact reference"
                if exact
                else ", ".join(f"{term}: {field}" for term, field in matches.items())[:130]
                or ("context: " + ", ".join(context_matches)[:100] if context_matches else "catalogue listing")
            ),
        )
        roles = _input_roles(row)
        if roles:
            summary["input_roles"] = roles
        if row.get("input_object_types"):
            summary["input_object_types"] = row["input_object_types"]
        if row.get("grouped_item_object_type"):
            summary["grouped_item_object_type"] = row["grouped_item_object_type"]
        if matched_in_slots:
            summary["matching_input_slots"] = matched_in_slots
        if matched_out_slots:
            summary["matching_output_slots"] = matched_out_slots
        if row_out_types and (consumes_ot is not None or produces_ot is not None):
            summary["output_object_types"] = row_out_types
        if required:
            summary.update(required_outputs_missing=missing, output_fit="partial_or_missing" if missing else "declared",
                           matching_output_evidence=matched_outputs)
        if row["kind"] == "method":
            env_ready = catalog_taxonomy.environment_readiness(
                conn,
                row.get("_dependencies"),
                env_readiness_cache,
                installed=row.get("installation_status") == "installed",
                reference_only=row.get("status") == "reference_only",
                status=row.get("status"),
            )
            summary.update(
                installation_status=row["installation_status"],
                environment_readiness=_compact_env_readiness(env_ready),
            )
            if domain_fit == "unsupported":
                summary["domain_status"] = "unsupported"
            if scope == "run" and row["execution_granted"]:
                health = observations.get(row["reference"])
                if health:
                    summary["execution_health"] = health
        summary.update(_family_version_facts(row, scope_rows_by_family, routing_families))
        scope_priority = _scope_priority(row)
        usable_tier = 0 if scope_priority <= 1 else scope_priority
        # Prefer an exact authored name/alias to incidental occurrences in background prose.
        alias_match = _exact_alias_match(
            row, query_text, words, current=(inputs.get("harness_policy") == harness_policy.VERSION)
        )
        collection_match = not requested_collections.isdisjoint(row.get("collections", ()))
        score_hits = matches
        if collection_match and subsumed_terms:
            score_hits = {term: field for term, field in matches.items() if term not in subsumed_terms}
        match_score = _match_score(row, fields, words, query_text, score_hits, weak_terms=non_split_subsumed)
        weak_only = bool(words and matches and non_split_subsumed and set(matches).issubset(non_split_subsumed))
        context_score = (
            _match_score(row, pos_fields, context_words, "", context_matches)
            if (not words and context_words and context_matches)
            else 0
        )
        ver_order = _version_order(row["reference"])
        family_key = (row["kind"], ver_order[0])
        candidates.append({
            "row": row, "summary": summary, "exact": exact, "missing": missing,
            "domain_fit": domain_fit, "scope_priority": scope_priority, "usable_tier": usable_tier,
            "alias_match": alias_match, "match_score": match_score, "weak_only": weak_only, "matches": matches,
            "collection_match": collection_match, "context_score": context_score,
            "context_matches": context_matches, "ver_order": ver_order, "family_key": family_key,
        })
    # Collapse to one canonical representative per family before ranking & pagination, reusing
    # version_routing defaults/fallbacks/quarantine and current-scope usability.
    candidates = select_family_representatives(
        candidates,
        routing_families=routing_families,
        row_of=lambda c: c["row"],
        match_score_of=lambda c: c["match_score"] if words else c["context_score"],
    )
    # Collapse parameter-only auto-extracted prior workflow candidates in presentation ONLY
    # (never touches manually saved recipes; exact reference lookup above remains ungrouped).
    if recipe_defs and any(c["row"].get("kind") == "recipe" and c["row"].get("candidate_only") for c in candidates):
        from . import recipe_views as _rv_grp
        vis_keys_g = _rv_grp.visible_recipe_keys(base_rows, recipe_defs)
        non_cand_items = [c for c in candidates if not (c["row"].get("kind") == "recipe" and c["row"].get("candidate_only"))]
        cand_items = [c for c in candidates if c["row"].get("kind") == "recipe" and c["row"].get("candidate_only")]
        grouped_rows = _rv_grp.group_auto_candidate_recipe_rows(
            [c["row"] for c in cand_items],
            recipe_defs,
            base_rows=base_rows,
            visible_keys=vis_keys_g,
        )
        by_rd = {(c["row"]["reference"], c["row"].get("digest")): c for c in cand_items}
        merged_cand_items = []
        for gr in grouped_rows:
            orig = by_rd.get((gr["reference"], gr.get("digest")))
            if orig is None:
                continue
            item_copy = dict(orig)
            item_copy["row"] = gr
            sum_copy = dict(orig["summary"])
            for k in ("step_count", "steps_summary", "variant_count", "variant_references"):
                if k in gr:
                    sum_copy[k] = gr[k]
            item_copy["summary"] = sum_copy
            merged_cand_items.append(item_copy)
        candidates = non_cand_items + merged_cand_items
    matched_before_view = select_family_representatives(
        matched_before_view, routing_families=routing_families
    )
    if recipe_defs and any(r.get("kind") == "recipe" and r.get("candidate_only") for r in matched_before_view):
        from . import recipe_views as _rv_mbv
        vis_keys_mbv = _rv_mbv.visible_recipe_keys(base_rows, recipe_defs)
        non_cand_mbv = [r for r in matched_before_view if not (r.get("kind") == "recipe" and r.get("candidate_only"))]
        cand_mbv = [r for r in matched_before_view if r.get("kind") == "recipe" and r.get("candidate_only")]
        matched_before_view = non_cand_mbv + _rv_mbv.group_auto_candidate_recipe_rows(
            cand_mbv,
            recipe_defs,
            base_rows=base_rows,
            visible_keys=vis_keys_mbv,
        )
    best_by_provider = {}
    for item in candidates:
        row = item["row"]
        quarantined = _is_quarantined_reference(row["reference"], routing_families)
        raw_weight = row.get("selection_weight")
        sel_weight = int(raw_weight) if raw_weight is not None else 50
        priority_bonus = (
            (sel_weight - 50) * 0.6
            if (not item["missing"] and item["domain_fit"] != "unsupported")
            else 0.0
        )
        effective_score = item["match_score"] + priority_bonus
        priority = (
            not item["exact"],
            row.get("status") == "reference_only",
            len(item["missing"]),
            item["domain_fit"] == "unsupported",
            item["weak_only"],
            not item["alias_match"],
            quarantined and not item["exact"],
            bool(row.get("kind") == "recipe" and row.get("candidate_only") and int(row.get("step_count") or len(row.get("methods") or ())) < 2),
        )
        provider = _version_order(row.get("provider"))
        rank = (
            priority,
            -(0 if words else item["context_score"]),
            -effective_score,
            -sel_weight,
            -item["match_score"],
            -len(item["matches"]),
            item["usable_tier"] if words else 0,
            item["scope_priority"] if words else 0,
            -len(item["context_matches"]),
            item["scope_priority"],
            item["ver_order"],
            provider,
        )
        item["rank"] = rank
        item["provider_family"] = provider[0]
        if item["collection_match"] and row.get("provider"):
            best_by_provider[provider[0]] = min(rank, best_by_provider.get(provider[0], rank))

    def discovery_rank(item):
        rank = item["rank"]
        # For a named collection, show its contributing packages before other
        # cards from the same package. Keep exact names and applicability first.
        return rank[0], rank != best_by_provider.get(item["provider_family"]), rank[1:]

    results = [(item["rank"], item["summary"], item["row"]) for item in sorted(candidates, key=discovery_rank)]
    start = args.get("offset", 0)
    end = start + args.get("limit", 15)
    page = results[start:end]
    if current:
        seen = catalog_facts.executions(conn, run_id, brief, [item["reference"] for _, item, _ in page])
        for _, item, row in page:
            if row["kind"] == "method" or row["status"] == "reference_only":
                item["capability_facts"] = catalog_facts.project(conn, row, seen, envs)
    compact_items = [_compact_catalog_list_item(item, row) for _, item, row in page]
    response = {**revision, "kind": kind, "items": compact_items, "total": len(results),
                "next_offset": end if end < len(results) else None}
    if view_filter:
        response["view"] = view_filter
    if plugin_cat_filter:
        response["plugin_category"] = plugin_cat_filter
    if kind == "all" and inputs.get("harness_policy") == harness_policy.VERSION:
        counts = Counter(name for _, _, row in results for name in row.get("_kinds", (row["kind"],)))
        response["matched_by_kind"] = {name: counts[name] for name in sorted(kinds - {"all"})}
        view_counts = Counter(v for row in matched_before_view for v in row.get("views", ()))
        response["matched_by_view"] = {v: view_counts[v] for v in catalog_taxonomy.QUICK_VIEWS}
        cat_counts = Counter(row.get("plugin_category") for row in matched_before_view if row.get("plugin_category"))
        response["matched_by_plugin_category"] = {c: cat_counts[c] for c in catalog_taxonomy.PLUGIN_CATEGORIES}
    if unavailable_assets:
        response["unavailable_asset_metadata"] = unavailable_assets
    if scope == "run" and kind in ("all", "method", "research", "database", "skill"):
        unavailable = _snapshot().unavailable
        if unavailable:
            response["unavailable_installed_metadata"] = list(unavailable)
    return response
