"""Structured method-card taxonomy, six quick views, companion digest-bound config, and readiness projection.

Design invariants:
- Companion classification config (`config/method_card_taxonomy.json`) binds strictly by
  `(capability_version, provider, portable_sha256 / provider_sha256)` so immutable historical
  plugins require zero bytes of edits and zero re-signing.
- New or upgraded plugins may declare the exact same fields natively in a package-local
  `catalog_taxonomy.json` file (hashed into the plugin package digest).
- Multi-path `domain -> activity -> task` taxonomy lists NEVER match across path boundaries
  (no Cartesian cross-product matching).
- Visibility in the unified catalog base set is strictly decoupled from runtime environment
  readiness, execution grant, and input readiness.
"""
from __future__ import annotations

from functools import lru_cache
import json
import os
from pathlib import Path
import sys
import unicodedata
from typing import Any

from .. import config
from ..capabilities import environments, manifest
from ..errors import GxError

QUICK_VIEWS = (
    "model",
    "workflow",
    "evaluation",
    "data_processing",
    "feature",
    "data_retrieval",
)

QUICK_VIEW_LABELS_ZH = {
    "model": "模型",
    "workflow": "工作流",
    "evaluation": "评测",
    "data_processing": "数据处理",
    "feature": "特征",
    "data_retrieval": "数据检索",
}

PLUGIN_CATEGORIES = (
    "large_module",
    "small_module",
    "method_model",
    "workflow",
    "database",
)

PLUGIN_CATEGORY_LABELS_ZH = {
    "large_module": "大模块",
    "small_module": "小模块",
    "method_model": "方法模型",
    "workflow": "工作流",
    "database": "数据库",
}

DISCOVERY_TEXT_FILTER_KEYS = (
    "provider",
    "view",
    "plugin_category",
    "taxonomy_domain",
    "taxonomy_activity",
    "taxonomy_task",
    "object_tag",
    "consumes",
    "produces",
)

DISCOVERY_NON_TEXT_FILTER_KEYS = (
    "required_outputs",
    "slice_steps",
)

_PLUGIN_CATEGORY_ALIASES = {
    "large_module": "large_module",
    "large-module": "large_module",
    "largemodule": "large_module",
    "module": "large_module",
    "modules": "large_module",
    "大模块": "large_module",
    "大模塊": "large_module",
    "研究模块": "large_module",
    "small_module": "small_module",
    "small-module": "small_module",
    "smallmodule": "small_module",
    "utility": "small_module",
    "tool": "small_module",
    "小模块": "small_module",
    "小模塊": "small_module",
    "method_model": "method_model",
    "method-model": "method_model",
    "methodmodel": "method_model",
    "model": "method_model",
    "models": "method_model",
    "方法模型": "method_model",
    "模型方法": "method_model",
    "模型": "method_model",
    "workflow": "workflow",
    "workflows": "workflow",
    "pipeline": "workflow",
    "recipe": "workflow",
    "工作流": "workflow",
    "流程": "workflow",
    "database": "database",
    "databases": "database",
    "db": "database",
    "retrieval": "database",
    "data_retrieval": "database",
    "数据库": "database",
    "數據庫": "database",
    "检索库": "database",
}

_VIEW_ALIASES = {
    "all": "all",
    "全部": "all",
    "model": "model",
    "models": "model",
    "模型": "model",
    "workflow": "workflow",
    "workflows": "workflow",
    "recipe": "workflow",
    "工作流": "workflow",
    "流程": "workflow",
    "evaluation": "evaluation",
    "eval": "evaluation",
    "benchmark": "evaluation",
    "scoring": "evaluation",
    "评测": "evaluation",
    "評測": "evaluation",
    "评估": "evaluation",
    "評估": "evaluation",
    "打分": "evaluation",
    "data_processing": "data_processing",
    "processing": "data_processing",
    "prep": "data_processing",
    "数据处理": "data_processing",
    "數據處理": "data_processing",
    "预处理": "data_processing",
    "預處理": "data_processing",
    "feature": "feature",
    "features": "feature",
    "msa": "feature",
    "特征": "feature",
    "特徵": "feature",
    "data_retrieval": "data_retrieval",
    "retrieval": "data_retrieval",
    "search": "data_retrieval",
    "database": "data_retrieval",
    "literature": "data_retrieval",
    "数据检索": "data_retrieval",
    "數據檢索": "data_retrieval",
    "检索": "data_retrieval",
    "檢索": "data_retrieval",
}

_T2S_MINI = str.maketrans({
    "評": "评", "測": "测", "數": "数", "據": "据", "處": "处", "預": "预",
    "徵": "征", "檢": "检", "環": "环", "設": "设", "計": "计", "構": "构",
    "結": "结", "疊": "叠", "復": "复", "複": "复", "篩": "筛", "選": "选",
    "濾": "滤", "過": "过", "驗": "验", "證": "证", "閉": "闭", "鍵": "键",
    "鏈": "链", "點": "点", "標": "标", "體": "体", "劑": "剂", "獻": "献",
    "論": "论", "庫": "库", "穩": "稳", "熱": "热", "從": "从", "頭": "头",
    "對": "对", "齊": "齐", "學": "学", "術": "术", "優": "优", "異": "异",
})


def fold_term(value: str) -> str:
    return unicodedata.normalize("NFKC", str(value or "")).strip().casefold().translate(_T2S_MINI)


def normalize_view(raw: str | None) -> str | None:
    if raw is None:
        return None
    norm = fold_term(raw)
    if not norm:
        return None
    return _VIEW_ALIASES.get(norm)


def normalize_plugin_category(raw: str | None) -> str | None:
    if raw is None:
        return None
    norm = fold_term(raw)
    if not norm:
        return None
    return _PLUGIN_CATEGORY_ALIASES.get(norm)


def _config_path() -> Path:
    return config.CONFIG_DIR / "method_card_taxonomy.json"


@lru_cache(maxsize=4)
def _load_companion_cached(path_str: str, stat_key: tuple[int, int, int]) -> dict[str, list[dict[str, Any]]]:
    del stat_key
    raw = json.loads(Path(path_str).read_text(encoding="utf-8"))
    by_cap: dict[str, list[dict[str, Any]]] = {}
    for entry in raw.get("entries", ()):
        if not isinstance(entry, dict):
            continue
        cap = entry.get("capability_version")
        if isinstance(cap, str) and cap:
            by_cap.setdefault(cap, []).append(entry)
    return by_cap


def companion_entries() -> dict[str, list[dict[str, Any]]]:
    path = _config_path()
    if not path.is_file():
        return {}
    st = path.stat()
    return _load_companion_cached(str(path), (st.st_ino, st.st_size, st.st_mtime_ns))


def native_plugin_taxonomy(package: Any) -> dict[str, dict[str, Any]]:
    """Read optional package-local `catalog_taxonomy.json` from a verified plugin snapshot."""
    if package is None:
        return {}
    files = getattr(package, "_files", None)
    if not isinstance(files, dict) and not hasattr(package, "read_file"):
        return {}
    try:
        raw_bytes = package.read_file("catalog_taxonomy.json")
    except (KeyError, AttributeError, OSError):
        return {}
    try:
        doc = json.loads(raw_bytes.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {}
    methods = doc.get("methods")
    if isinstance(methods, dict):
        return {str(k): dict(v) for k, v in methods.items() if isinstance(v, dict)}
    return {}


def resolve_method_taxonomy(
    *,
    capability_version: str,
    provider: str | None,
    portable_sha256: str | None,
    provider_sha256: str | None,
    native_entry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve verified taxonomy metadata for one installed method card.

    Native package-local declarations take precedence; otherwise companion entries match ONLY
    when `(capability_version, provider)` and any pinned `portable_sha256`/`provider_sha256`
    match the live card digests identically.
    """
    companion_match: dict[str, Any] | None = None
    candidates = companion_entries().get(capability_version, ())
    for entry in candidates:
        if entry.get("provider") is not None and entry.get("provider") != provider:
            continue
        pinned_portable = entry.get("portable_sha256")
        if pinned_portable and portable_sha256 and pinned_portable != portable_sha256:
            continue
        if pinned_portable and not portable_sha256:
            continue
        pinned_provider = entry.get("provider_sha256")
        if pinned_provider and provider_sha256 and pinned_provider != provider_sha256:
            continue
        if pinned_provider and not provider_sha256:
            continue
        companion_match = entry
        break

    if isinstance(native_entry, dict) and native_entry:
        merged = dict(native_entry)
        source = "plugin_native"
        if companion_match is not None:
            if companion_match.get("errata_version"):
                # Versioned digest-pinned catalog errata overlay (zero bytes changed in signed plugin)
                for key in (
                    "selection_weight", "selection_tier", "optional_input_roles",
                    "default_route", "eval_card", "workflow_card", "acts_on", "produces",
                    "errata_version", "independent_dimension", "cannot_override_pose_rmsd_failure",
                    "compatibility_status", "extra_aliases", "extra_tags", "extra_tags_zh",
                ):
                    if key in companion_match and companion_match[key] is not None:
                        if isinstance(merged.get(key), dict) and isinstance(companion_match[key], dict):
                            merged[key] = {**merged[key], **companion_match[key]}
                        else:
                            merged[key] = companion_match[key]
                source = "plugin_native+catalog_errata"
            else:
                for key in (
                    "selection_weight", "selection_tier", "optional_input_roles",
                    "default_route", "eval_card", "workflow_card",
                ):
                    if key not in merged and key in companion_match and companion_match[key] is not None:
                        merged[key] = companion_match[key]
        return _clean_taxonomy_record(merged, source=source)
    if companion_match is not None:
        return _clean_taxonomy_record(companion_match, source="companion_config")
    return {}


def _clean_taxonomy_record(entry: dict[str, Any], *, source: str) -> dict[str, Any]:
    views = []
    for v in entry.get("views", ()):
        nv = normalize_view(v)
        if nv and nv in QUICK_VIEWS and nv not in views:
            views.append(nv)
    paths = []
    for p in entry.get("taxonomy_paths", ()):
        if not isinstance(p, dict):
            continue
        if p.get("domain") and p.get("activity") and p.get("task"):
            paths.append({
                "domain": str(p["domain"]),
                "domain_zh": str(p.get("domain_zh") or ""),
                "activity": str(p["activity"]),
                "activity_zh": str(p.get("activity_zh") or ""),
                "task": str(p["task"]),
                "task_zh": str(p.get("task_zh") or ""),
            })
    out: dict[str, Any] = {
        "taxonomy_source": source,
        "views": views,
        "taxonomy_paths": paths,
        "object_tags": list(dict.fromkeys(str(t) for t in entry.get("object_tags", ()) if isinstance(t, str) and t.strip())),
    }
    for key in (
        "plugin_category", "resource_form", "implementation_mode", "step_purposes", "produces", "acts_on",
        "default_route", "selection_tier", "eval_card", "workflow_card",
        "errata_version", "independent_dimension", "cannot_override_pose_rmsd_failure",
        "compatibility_status",
    ):
        if key in entry and entry[key] is not None:
            if key == "plugin_category":
                cat = normalize_plugin_category(str(entry[key]))
                if cat in PLUGIN_CATEGORIES:
                    out["plugin_category"] = cat
            else:
                out[key] = entry[key]
    if "selection_weight" in entry and entry["selection_weight"] is not None:
        raw_w = entry["selection_weight"]
        if not isinstance(raw_w, bool) and isinstance(raw_w, (int, float)):
            out["selection_weight"] = max(0, min(1000, int(raw_w)))
    if isinstance(entry.get("optional_input_roles"), (list, tuple)):
        out["optional_input_roles"] = list(dict.fromkeys(
            str(r).strip() for r in entry["optional_input_roles"] if isinstance(r, str) and r.strip()
        ))
    for list_key in ("extra_aliases", "extra_tags", "extra_tags_zh"):
        if isinstance(entry.get(list_key), (list, tuple)):
            vals = list(dict.fromkeys(str(v).strip() for v in entry[list_key] if isinstance(v, str) and v.strip()))
            if vals:
                out[list_key] = vals
    return out


def infer_fallback_views(row: dict[str, Any]) -> list[str]:
    """Fallback quick-view derivation for cards without explicit taxonomy declarations.

    Never mutates or blocks cards; keeps all installed cards discoverable under at least one view.
    """
    kind = row.get("kind", "method")
    if kind == "recipe":
        return ["workflow"]
    if kind == "skill":
        return ["workflow"]
    if kind == "module":
        return ["workflow"]
    if kind == "database":
        return ["data_retrieval"]
    if kind == "research":
        return ["data_retrieval"]

    declared = row.get("views")
    if isinstance(declared, list) and declared:
        return [v for v in declared if v in QUICK_VIEWS]

    views: list[str] = []
    cap = fold_term(row.get("reference") or row.get("capability_version") or "")
    card = row.get("method") if isinstance(row.get("method"), dict) else {}
    family = fold_term(row.get("family") or card.get("family") or "")
    cost = fold_term(row.get("cost_class") or "")
    kinds = set(row.get("_kinds") or ())

    if "database" in kinds or "research" in kinds or any(
        k in cap or k in family
        for k in ("search", "fetch", "lookup", "archive", "literature", "scholarly", "arxiv", "github", "zenodo", "social", "uniprot", "reaction-index", "blueprint")
    ):
        if "msa" not in cap:
            views.append("data_retrieval")
    if any(k in cap or k in family for k in ("msa", "feature", "template-search")):
        views.append("feature")
    if any(k in cap or k in family for k in ("eval", "filter", "qc", "score", "compare", "review", "check", "calibration", "agreement", "geometry", "interface", "coverage", "retrospective", "stability", "activity")):
        views.append("evaluation")
    if cost == "gpu" or any(
        k in cap or k in family
        for k in ("fold", "cofold", "boltz", "rfd4", "rfpeptides", "mpnn", "apnovo", "bindcraft", "protenix", "af3", "catapro", "catpred", "dltkcat", "ezhit", "horizyn")
    ):
        views.append("model")
    if any(k in cap or k in family for k in ("prep", "bridge", "prepare", "proposal", "materials", "shortlist", "analysis", "transform", "block-")):
        views.append("data_processing")
    if not views:
        views.append("data_processing")
    return list(dict.fromkeys(views))


def infer_plugin_category(row: dict[str, Any]) -> str:
    """Derive one of the five canonical per-contribution plugin categories.

    Classification is strictly per contribution so a single plugin package can export
    multiple categories (e.g. a method_model, a small_module, a workflow, and a database)
    simultaneously. Explicit valid `plugin_category` declarations always take precedence.
    """
    declared = normalize_plugin_category(row.get("plugin_category"))
    if declared in PLUGIN_CATEGORIES:
        return declared
    kind = row.get("kind", "method")
    if kind == "module":
        return "large_module"
    if kind in ("recipe", "skill"):
        return "workflow"
    if kind in ("database", "research"):
        return "database"
    views = row.get("views")
    if not isinstance(views, list) or not views:
        views = infer_fallback_views(row)
    if "model" in views:
        return "method_model"
    if "workflow" in views:
        return "workflow"
    if "data_retrieval" in views:
        return "database"
    return "small_module"


def classify_contribution(row: dict[str, Any]) -> tuple[list[str], str, str]:
    """Resolve `(views, plugin_category, plugin_category_zh)` once per contribution."""
    raw_views = row.get("views")
    if isinstance(raw_views, list) and raw_views:
        views = [v for v in raw_views if v in QUICK_VIEWS] or infer_fallback_views(row)
    else:
        views = infer_fallback_views(row)
    probe = row if row.get("views") == views else {**row, "views": views}
    plugin_cat = infer_plugin_category(probe)
    return views, plugin_cat, PLUGIN_CATEGORY_LABELS_ZH[plugin_cat]


def matches_taxonomy_paths(
    paths: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    *,
    domain: str | None = None,
    activity: str | None = None,
    task: str | None = None,
) -> bool:
    """Strictly match a single declared `domain -> activity -> task` path (NO cross-product)."""
    d_q = fold_term(domain) if domain else ""
    a_q = fold_term(activity) if activity else ""
    t_q = fold_term(task) if task else ""
    if not (d_q or a_q or t_q):
        return True
    for path in paths or ():
        if not isinstance(path, dict):
            continue
        if d_q:
            d_vals = {fold_term(path.get("domain", "")), fold_term(path.get("domain_zh", ""))}
            if d_q not in d_vals:
                continue
        if a_q:
            a_vals = {fold_term(path.get("activity", "")), fold_term(path.get("activity_zh", ""))}
            if a_q not in a_vals:
                continue
        if t_q:
            t_vals = {fold_term(path.get("task", "")), fold_term(path.get("task_zh", ""))}
            if t_q not in t_vals:
                continue
        return True
    return False


def matches_object_tag(row: dict[str, Any], object_tag: str | None) -> bool:
    if not object_tag or not str(object_tag).strip():
        return True
    q = fold_term(object_tag)
    tags = {fold_term(t) for t in row.get("object_tags", ()) if isinstance(t, str)}
    tags.update(fold_term(t) for t in row.get("capability_tags", ()) if isinstance(t, str))
    return q in tags


def environment_readiness(
    conn: Any,
    deps: dict[str, Any] | None,
    env_cache: dict[str, Any],
    *,
    installed: bool,
    reference_only: bool,
    status: str | None = None,
) -> dict[str, Any]:
    """Compute explicit runtime readiness separately from catalog visibility and grant status.

    Never hides an installed card when its environment is temporarily offline or unprobed.
    """
    if reference_only or not installed:
        return {
            "status": "unbound" if reference_only else "unavailable",
            "env_id": deps.get("env_id") if isinstance(deps, dict) else None,
            "dependency_ready": None,
        }
    if not isinstance(deps, dict):
        return {"status": "ready", "env_id": None, "dependency_ready": True}
    env_id = deps.get("env_id")
    if env_id not in env_cache:
        view = environments.readiness_view(conn, env_id)
        env_obj = None
        if view["registered"]:
            env_obj = environments.view(conn, env_id)
        elif env_id == "control-plane-python":
            env_obj = manifest.EnvView(env_id=env_id, python=sys.executable, prefix=sys.prefix, binaries={})
        ready = view["ready"] if view["fresh"] else (True if env_obj and not view["registered"] else None)
        env_cache[env_id] = (env_obj, ready, view)
    env_obj, ready, view = env_cache[env_id]

    assets_ok = True
    try:
        for template in deps.get("data", ()):
            path = manifest.resolve_path(template, env=env_obj)
            if not os.access(path, os.R_OK | (os.X_OK if path.is_dir() else 0)):
                assets_ok = False
                break
        if assets_ok:
            for template in deps.get("weights", ()):
                path = manifest.resolve_path(template, env=env_obj)
                if not path.is_file() or not os.access(path, os.R_OK):
                    assets_ok = False
                    break
    except (GxError, OSError):
        assets_ok = None

    binary_ok = True
    if env_obj is not None:
        prog = deps.get("program", "env.python")
        program = env_obj.python if prog == "env.python" else env_obj.binaries.get(prog[8:])
        if not program or not Path(program).is_file() or not os.access(program, os.X_OK):
            binary_ok = False

    if view.get("registered") and ready is False:
        readiness_state = "offline"
        dep_ready: bool | None = False
    elif binary_ok is False:
        readiness_state = "offline"
        dep_ready = False
    elif assets_ok is False:
        readiness_state = "missing_assets"
        dep_ready = False
    elif ready is True and assets_ok is True:
        readiness_state = "ready"
        dep_ready = True
    else:
        readiness_state = "unprobed"
        dep_ready = None

    result: dict[str, Any] = {
        "status": readiness_state,
        "env_id": env_id,
        "dependency_ready": dep_ready,
    }
    if readiness_state == "unprobed" and status in ("available", "selectable"):
        result["env_probe_policy"] = "auto_probe_on_use"
    return result
