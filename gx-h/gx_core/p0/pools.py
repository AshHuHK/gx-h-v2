"""Dual CODEX_HOME pool management, Kimi catalog generation, and Mode A seat routing."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
import tempfile
import tomllib
from typing import Any, Iterable, Mapping

from .. import config


OAUTH_POOL = "oauth"
KIMI_POOL = "kimi"
DEFAULT_OAUTH_CODEX_HOME_DIRNAME = ".codex-gx"
BRAIN_MODES = ("oauth", "kimi", "mode-a")

COMPUTE_DESIGN_MODULES = frozenset({
    "molecular_design",
    "workflow_execution",
    "capability_onboarding",
})
SCIENCE_ANALYSIS_MODULES = frozenset({
    "offline_literature_mechanism",
    "literature_research",
    "publication_discovery",
    "arxiv_investigation",
    "scholarly_investigation",
    "scholarly_page_investigation",
    "data_inventory",
    "method_workflow_survey",
    "hypothesis_space",
    "evidence_audit",
    "structure_qc_review",
    "investigation",
})
COMPUTE_DESIGN_TAGS = frozenset({
    "de_novo_design",
    "binder_design",
    "macrocycle_design",
    "sequence_design",
    "topological_refold",
    "cyclic_peptide_design",
    "binder_interface_design",
    "inverse_folding_sequence_design",
    "interface_biophysics_filter",
    "macrocycle_closure_validation",
    "macrocycle_refold_evaluation",
    "backbone_generation",
    "structure_prediction",
    "co_folding",
})
COMPUTE_DESIGN_CAPABILITY_TOKENS = (
    "rfd4",
    "rfpeptide",
    "bindcraft",
    "colabdesign",
    "colabfold",
    "af2-macrocycle",
    "protenix",
    "boltz",
    "mpnn",
    "macrocycle-boltzgen",
    "macrocycle-stage1-filter",
    "macrocycle-cofold",
    "macrocycle-boltz2",
    "macrocycle-closure",
    "rosetta-macrocycle",
    "eval-macrocycle",
    "eval-protein-binder",
    "apnovo",
    "biophys",
    "rosetta-interface",
    "refold",
    "cofold",
)
_NON_COMPUTE_CAPABILITY_PREFIXES = (
    "deposited-",
    "literature-",
    "scholarly-",
    "macrocycle-target-prep",
)

_MODE_PROFILE_FILES = {
    "oauth": "oauth-default.json",
    "kimi": "kimi-full.json",
    "mode-a": "hybrid-mode-a.json",
}
_DEFAULT_KIMI_MODELS = frozenset({"kimi-k3.1-pro", "k3.1-pro", "kimi-k3", "k3"})
_MOONSHOT_SHORT_MODELS = frozenset({"k3.1-pro", "k3", "k3.1-pro-highspeed"})
_KIMI_EFFORT_MAP = {
    "ultra": "high",
    "xhigh": "high",
    "max": "max",
    "high": "high",
    "medium": "medium",
    "low": "low",
}
_KIMI_CATALOG_SPECS = (
    ("k3.1-pro", "Kimi K3.1 Pro"),
    ("kimi-k3.1-pro", "Kimi K3.1 Pro"),
    ("k3", "Kimi K3"),
    ("kimi-k3", "Kimi K3"),
    ("k3-256k", "Kimi K3 256K"),
    ("k3.1-pro-highspeed", "Kimi K3.1 Pro Highspeed"),
    ("kimi-k3.1-pro-highspeed", "Kimi K3.1 Pro Highspeed"),
)
_KIMI_REASONING_LEVELS = (
    {"effort": "low", "description": "Fast responses with lighter reasoning"},
    {"effort": "medium", "description": "Balances speed and reasoning depth"},
    {"effort": "high", "description": "Greater reasoning depth for complex problems"},
    {"effort": "max", "description": "Maximum reasoning depth for the hardest problems"},
)


def _env(environ: Mapping[str, str] | None = None) -> Mapping[str, str]:
    if environ is not None:
        return environ
    from . import profiles
    return profiles.os.environ


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    if row is None:
        return default
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def pool_for_provider(provider: str | None) -> str:
    if isinstance(provider, str) and (provider == "kimi" or provider.startswith("kimi")):
        return KIMI_POOL
    return OAUTH_POOL


def kimi_base_url(environ: Mapping[str, str] | None = None) -> str:
    env = _env(environ)
    for var in ("GX_KIMI_BASE_URL", "KIMI_API_BASE"):
        value = (env.get(var) or "").strip()
        if value:
            return value.rstrip("/")
    if (env.get("KIMI_API_KEY") or "").strip() and not (env.get("MOONSHOT_API_KEY") or "").strip():
        return "https://api.kimi.com/coding/v1"
    return "https://api.moonshot.cn/v1"


def kimi_env_key(environ: Mapping[str, str] | None = None) -> str:
    env = _env(environ)
    if (env.get("MOONSHOT_API_KEY") or "").strip():
        return "MOONSHOT_API_KEY"
    if (env.get("KIMI_API_KEY") or "").strip():
        return "KIMI_API_KEY"
    return "MOONSHOT_API_KEY"


def kimi_api_key_present(environ: Mapping[str, str] | None = None) -> bool:
    env = _env(environ)
    return bool((env.get("MOONSHOT_API_KEY") or "").strip() or (env.get("KIMI_API_KEY") or "").strip())


def normalize_kimi_model(
    model: str,
    *,
    base_url: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    env = _env(environ)
    override = (env.get("GX_KIMI_MODEL") or "").strip()
    if override and model in _DEFAULT_KIMI_MODELS:
        return override
    if env.get("GX_KIMI_MODEL_EXACT") == "1":
        return model
    url = (base_url or kimi_base_url(env)).lower()
    if "api.kimi.com/coding" in url and model.startswith("kimi-"):
        return model[len("kimi-"):]
    if ("api.moonshot.cn" in url or "api.moonshot.ai" in url) and model in _MOONSHOT_SHORT_MODELS:
        return "kimi-" + model
    return model


def map_effort_for_provider(provider: str | None, effort: str) -> str:
    if pool_for_provider(provider) == KIMI_POOL:
        return _KIMI_EFFORT_MAP.get(effort, "high")
    return effort


def pool_home(
    pool_id: str,
    *,
    state_dir: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    env = _env(environ)
    if pool_id == OAUTH_POOL:
        configured = (env.get("GX_P0_OAUTH_CODEX_HOME") or "").strip()
        if configured:
            return Path(configured).expanduser()
        inherited = (env.get("CODEX_HOME") or "").strip()
        if inherited:
            return Path(inherited).expanduser()
        return (Path.home() / DEFAULT_OAUTH_CODEX_HOME_DIRNAME).expanduser()
    if pool_id == KIMI_POOL:
        configured = (env.get("GX_P0_KIMI_CODEX_HOME") or "").strip()
        if configured:
            return Path(configured).expanduser()
        if state_dir is not None:
            return Path(state_dir).expanduser().resolve() / "codex_home_kimi"
        return config.HARNESS_ROOT / "var" / "codex_home_kimi"
    raise ValueError(f"Unknown Codex pool_id: {pool_id!r}")


def _test_inherited_home(provider: str, environ: Mapping[str, str] | None = None) -> Path | None:
    env = _env(environ)
    inherited = (env.get("CODEX_HOME") or "").strip()
    if not inherited:
        return None
    home = Path(inherited).expanduser()
    cfg_path = home / "config.toml"
    if not cfg_path.is_file():
        return None
    try:
        with cfg_path.open("rb") as stream:
            parsed = tomllib.load(stream)
    except (OSError, ValueError):
        return None
    providers = parsed.get("model_providers")
    if isinstance(providers, dict) and provider in providers:
        return home
    return None


def _kimi_model_entry(slug: str, display_name: str) -> dict[str, Any]:
    return {
        "slug": slug,
        "display_name": display_name,
        "description": f"{display_name} via Responses wire API.",
        "default_reasoning_level": "max",
        "supported_reasoning_levels": [dict(level) for level in _KIMI_REASONING_LEVELS],
        "shell_type": "unified_exec",
        "tool_mode": "direct",
        "use_responses_lite": False,
        "support_verbosity": False,
        "supports_reasoning_summary_parameter": False,
        "default_reasoning_summary": "none",
        "input_modalities": ["text", "image"],
        "context_window": 262144,
        "max_context_window": 1048576,
        "truncation_policy": {"mode": "bytes", "limit": 10000},
        "experimental_supported_tools": [],
        "include_apps_usage_instructions": False,
        "supports_parallel_tool_calls": True,
        # Kimi's /v1/responses endpoint rejects OpenAI-proprietary multi-agent v2
        # input item type "agent_message". Codex 0.169.0 multi-agent v1 uses standard
        # Responses items (CollabAgentToolCall) and runs native subagents cleanly on Kimi.
        "multi_agent_version": "v1",
        "multi_agent_reasoning_effort": "max",
        "supported_in_api": True,
        "visibility": "list",
        "priority": 0,
        "model_messages": {
            "instructions_template": (
                "You are a precise scientific and coding agent running in the Codex CLI harness. "
                "Follow developer instructions strictly and use only authorized GX dynamic tools."
            )
        },
    }


def _kimi_catalog_document(extra_model: str | None = None) -> dict[str, Any]:
    entries = [_kimi_model_entry(slug, name) for slug, name in _KIMI_CATALOG_SPECS]
    known = {slug for slug, _ in _KIMI_CATALOG_SPECS}
    if extra_model and extra_model not in known:
        entries.append(_kimi_model_entry(extra_model, extra_model))
    return {"models": entries}


def _kimi_config_toml(
    *,
    model: str,
    models_path: Path,
    base_url: str,
    env_key: str,
    request_max_retries: int = 5,
    stream_max_retries: int = 5,
) -> str:
    return (
        f"model = {json.dumps(model)}\n"
        'model_provider = "kimi"\n'
        'model_reasoning_effort = "max"\n'
        f"model_catalog_json = {json.dumps(str(models_path))}\n"
        "model_context_window = 262144\n"
        "check_for_update_on_startup = false\n"
        'web_search = "disabled"\n'
        "\n"
        "[features]\n"
        "respect_system_proxy = true\n"
        "system_proxy_fallback = false\n"
        "\n"
        "[analytics]\n"
        "enabled = false\n"
        "\n"
        "[model_providers.kimi]\n"
        'name = "Kimi"\n'
        f"base_url = {json.dumps(base_url)}\n"
        f"env_key = {json.dumps(env_key)}\n"
        'wire_api = "responses"\n'
        "requires_openai_auth = false\n"
        "supports_websockets = false\n"
        f"request_max_retries = {int(request_max_retries)}\n"
        f"stream_max_retries = {int(stream_max_retries)}\n"
        "\n"
        "[model_providers.kimi.capabilities]\n"
        'remote_compaction = "unsupported"\n'
    )


def _atomic_write_text(path: Path, text: str, *, mode: int = 0o600) -> None:
    try:
        if path.is_file() and path.read_text(encoding="utf-8") == text:
            os.chmod(path, mode)
            return
    except OSError:
        pass
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def ensure_pool_home(
    pool_id: str,
    *,
    state_dir: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
    model: str | None = None,
    test_mode: bool = False,
) -> Path:
    env = _env(environ)
    if pool_id == OAUTH_POOL:
        home = pool_home(OAUTH_POOL, environ=env)
        if not home.exists():
            home.mkdir(parents=True, exist_ok=True)
            os.chmod(home, 0o700)
        return home
    if pool_id != KIMI_POOL:
        raise ValueError(f"Unknown Codex pool_id: {pool_id!r}")
    if test_mode and not (env.get("GX_P0_KIMI_CODEX_HOME") or "").strip():
        inherited = _test_inherited_home("kimi", env)
        if inherited is not None:
            return inherited
    home = pool_home(KIMI_POOL, state_dir=state_dir, environ=env)
    home.mkdir(parents=True, exist_ok=True)
    os.chmod(home, 0o700)
    base_url = kimi_base_url(env)
    env_key = kimi_env_key(env)
    chosen_model = normalize_kimi_model(model or "kimi-k3.1-pro", base_url=base_url, environ=env)
    models_path = home / "models.json"
    config_path = home / "config.toml"
    catalog_text = json.dumps(_kimi_catalog_document(chosen_model), indent=2, ensure_ascii=False) + "\n"
    retries = 0 if test_mode else 5
    config_text = _kimi_config_toml(
        model=chosen_model,
        models_path=models_path,
        base_url=base_url,
        env_key=env_key,
        request_max_retries=retries,
        stream_max_retries=retries,
    )
    _atomic_write_text(models_path, catalog_text, mode=0o600)
    _atomic_write_text(config_path, config_text, mode=0o600)
    return home


def pool_env(
    pool_id: str,
    base_env: Mapping[str, str],
    *,
    state_dir: str | Path | None = None,
    test_mode: bool = False,
    model: str | None = None,
) -> dict[str, str]:
    env = dict(base_env)
    # A Codex child only needs the credentials of its own provider.
    if pool_id == OAUTH_POOL:
        for key in ("KIMI_API_KEY", "MOONSHOT_API_KEY", "GX_KIMI_KEY_FILE", "GX_P0_KIMI_CODEX_HOME"):
            env.pop(key, None)
        home = ensure_pool_home(OAUTH_POOL, state_dir=state_dir, environ=env, test_mode=test_mode)
        env["CODEX_HOME"] = str(home)
        return env
    if pool_id == KIMI_POOL:
        for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "GX_P0_OAUTH_CODEX_HOME"):
            env.pop(key, None)
        home = ensure_pool_home(
            KIMI_POOL,
            state_dir=state_dir,
            environ=env,
            model=model,
            test_mode=test_mode,
        )
        env["CODEX_HOME"] = str(home)
        return env
    raise ValueError(f"Unknown Codex pool_id: {pool_id!r}")


def pool_codex_config(
    pool_id: str,
    *,
    state_dir: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
    test_mode: bool = False,
    model: str | None = None,
) -> dict[str, Any]:
    from . import profiles
    env = _env(environ)
    home = ensure_pool_home(
        pool_id,
        state_dir=state_dir,
        environ=env,
        model=model,
        test_mode=test_mode,
    )
    return profiles.codex_config(home=home)


def _is_non_compute_capability_id(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    low = value.strip().lower()
    return bool(low and low.startswith(_NON_COMPUTE_CAPABILITY_PREFIXES))


def _is_compute_design(
    module_id: str | None,
    capabilities: Iterable[str],
    capability_cards: Iterable[Mapping[str, Any]],
    *,
    compute_modules: frozenset[str] = COMPUTE_DESIGN_MODULES,
    compute_tags: frozenset[str] = COMPUTE_DESIGN_TAGS,
) -> bool:
    if module_id and module_id in compute_modules:
        return True
    for card in capability_cards or ():
        if not isinstance(card, Mapping):
            continue
        card_ids = [
            card.get(id_key)
            for id_key in ("capability_version", "capability_id", "id", "name")
            if isinstance(card.get(id_key), str)
        ]
        if any(_is_non_compute_capability_id(cid) for cid in card_ids):
            continue
        resources = card.get("resources")
        if isinstance(resources, Mapping) and resources.get("gpu"):
            return True
        if isinstance(card.get("cost_class"), str) and card["cost_class"].strip().lower() == "gpu":
            return True
        family = card.get("family")
        if isinstance(family, str) and family.strip().lower() in compute_tags:
            return True
        method = card.get("method")
        if isinstance(method, Mapping):
            m_family = method.get("family")
            if isinstance(m_family, str) and m_family.strip().lower() in compute_tags:
                return True
        tags = card.get("tags")
        if isinstance(tags, (list, tuple, set, frozenset)):
            if any(isinstance(tag, str) and tag.strip().lower() in compute_tags for tag in tags):
                return True
        for cid in card_ids:
            low = cid.strip().lower()
            if any(tok in low for tok in COMPUTE_DESIGN_CAPABILITY_TOKENS):
                return True
    for cap in capabilities or ():
        if isinstance(cap, str):
            if _is_non_compute_capability_id(cap):
                continue
            low = cap.strip().lower()
            if any(tok in low for tok in COMPUTE_DESIGN_CAPABILITY_TOKENS):
                return True
    return False


_NON_COMPUTE_PURPOSE_MARKERS = (
    "无需计算",
    "不需要计算",
    "不跑计算",
    "不做计算",
    "不运行计算",
    "仅文献",
    "只做文献",
    "只读",
    "no compute",
    "no computation",
    "without compute",
    "without computation",
    "read-only",
    "read only",
    "literature only",
    "literature-only",
    "analysis only",
)
_COMPUTE_PURPOSE_STAGES = frozenset({
    "compute",
    "compute_design",
    "design",
    "backbone_generation",
    "sequence_design",
    "refold",
    "cofold",
    "structure_prediction",
    "docking",
    "simulation",
    "screening",
    "workflow_execution",
})
_ANALYSIS_PURPOSE_STAGES = frozenset({
    "literature",
    "literature_research",
    "analysis",
    "science_analysis",
    "evidence_audit",
    "audit",
    "review",
    "inventory",
    "synthesis",
})
_COMPUTE_PURPOSE_PHRASES = (
    "运行计算",
    "执行计算",
    "提交作业",
    "结构预测",
    "复折叠",
    "共折叠",
    "从头设计",
    "序列设计",
    "环肽设计",
    "分子对接",
    "分子动力学",
    "上位性计算",
    "自举",
    "重采样",
    "预测结构",
    "bootstrap",
    "resample",
    "run compute",
    "run computation",
    "run job",
    "submit job",
    "structure prediction",
    "de novo design",
    "sequence design",
    "macrocycle design",
    "cyclic peptide design",
    "molecular docking",
    "md simulation",
)


def _commission_category(
    *,
    focus: str | None,
    expected_delivery: str | None,
    deliverable_stage: str | None,
    route_intent: str | None,
    permitted_capabilities: Iterable[str] = (),
) -> str | None:
    """Inspect a delegation's actual work purpose separately from its inherited permission ceiling."""
    stage = (deliverable_stage or "").strip().lower()
    route = (route_intent or "").strip().lower()
    for purpose in (stage, route):
        if purpose in _ANALYSIS_PURPOSE_STAGES:
            return "science_analysis"
        if purpose in _COMPUTE_PURPOSE_STAGES:
            return "compute_design"

    fields = [(value or "").strip().lower().rstrip("。.?!？！") for value in (focus, expected_delivery)]
    text = " ".join(fields).strip()
    if not text:
        return None
    if any(marker in text for marker in _NON_COMPUTE_PURPOSE_MARKERS):
        return "science_analysis"
    # A named operation inside a paper title or review topic is not the requested action.
    review_action = re.compile(r"^(?:请|please\s+)?(?:综述|概述|总结|审阅|review\b|summari[sz]e\b|survey\b)")
    if review_action.match(fields[0]):
        return "science_analysis"
    for field in fields:
        if field.startswith(_COMPUTE_PURPOSE_PHRASES):
            return "compute_design"
        # Object-first instructions identify the requested operation after the object.
        if re.match(r"^(?:请)?(?:对|为|将|用|针对)", field) and any(
            operation in field for operation in _COMPUTE_PURPOSE_PHRASES
        ):
            return "compute_design"
        if re.search(r"\b(?:run|perform|carry out)\s+(?:a\s+)?", field) and any(
            operation in field for operation in _COMPUTE_PURPOSE_PHRASES
        ):
            return "compute_design"
    for cap in permitted_capabilities or ():
        if not isinstance(cap, str) or _is_non_compute_capability_id(cap):
            continue
        low_cap = cap.strip().lower()
        base_cap = low_cap.rsplit("@", 1)[0]
        if (low_cap and low_cap in text) or (len(base_cap) >= 5 and base_cap in text):
            return "compute_design"
    return None


def classify_seat_category(
    *,
    scope: str,
    role: str | None = None,
    module_id: str | None = None,
    capabilities: Iterable[str] = (),
    capability_cards: Iterable[Mapping[str, Any]] = (),
    tools: Iterable[str] = (),
    requested_seat_category: str | None = None,
    seat_rules: Mapping[str, Any] | None = None,
    compute_design_modules: Iterable[str] | None = None,
    compute_design_tags: Iterable[str] | None = None,
    science_analysis_modules: Iterable[str] | None = None,
    capabilities_inherited: bool = False,
    focus: str | None = None,
    expected_delivery: str | None = None,
    deliverable_stage: str | None = None,
    route_intent: str | None = None,
) -> str:
    del seat_rules  # Reserved for profile-aware classification hooks.
    scope_text = (scope or "").strip()
    mod = module_id.strip() if isinstance(module_id, str) and module_id.strip() else None
    comp_modules = (
        frozenset(compute_design_modules)
        if compute_design_modules is not None
        else COMPUTE_DESIGN_MODULES
    )
    comp_tags = (
        frozenset(t.strip().lower() for t in compute_design_tags if isinstance(t, str))
        if compute_design_tags is not None
        else COMPUTE_DESIGN_TAGS
    )
    caps = tuple(capabilities or ())
    cards = tuple(capability_cards or ())
    # Separate inherited permission ceiling from explicitly requested task capabilities.
    explicit_caps = () if capabilities_inherited else caps
    explicit_cards = () if capabilities_inherited else cards
    if isinstance(requested_seat_category, str) and requested_seat_category.strip():
        return requested_seat_category.strip()
    if scope_text == "run":
        return "run_lead"
    if scope_text.startswith("branch:"):
        return "branch_lead"
    if scope_text == "main" or role == "main":
        return "main"
    if scope_text.startswith("module:") or mod:
        sci_modules = (
            frozenset(science_analysis_modules)
            if science_analysis_modules is not None
            else SCIENCE_ANALYSIS_MODULES
        )
        tool_set = {t for t in (tools or ()) if isinstance(t, str)}
        if mod == "evidence_audit":
            return "evidence_audit"
        if "gx_review_evidence" in tool_set and "gx_decide_revision" not in tool_set:
            return "evidence_audit"
        purpose = _commission_category(focus=focus, expected_delivery=expected_delivery,
                                      deliverable_stage=deliverable_stage, route_intent=route_intent,
                                      permitted_capabilities=caps)
        if purpose:
            return purpose
        if _is_compute_design(
            mod,
            explicit_caps,
            explicit_cards,
            compute_modules=comp_modules,
            compute_tags=comp_tags,
        ):
            return "compute_design"
        if mod in sci_modules or capabilities_inherited:
            return "science_analysis"
        non_excluded_caps = any(not _is_non_compute_capability_id(c) for c in explicit_caps if isinstance(c, str))
        non_excluded_cards = any(
            isinstance(card, Mapping)
            and not any(
                _is_non_compute_capability_id(card.get(k))
                for k in ("capability_version", "capability_id", "id", "name")
            )
            for card in explicit_cards
        )
        if "gx_decide_revision" in tool_set and (non_excluded_caps or (not explicit_caps and non_excluded_cards)):
            return "compute_design"
        return "science_analysis"
    return "worker"


def resolve_seat_spec(
    run_row: Mapping[str, Any] | Any,
    *,
    scope: str,
    role: str | None = None,
    module_id: str | None = None,
    capabilities: Iterable[str] = (),
    capability_cards: Iterable[Mapping[str, Any]] = (),
    tools: Iterable[str] = (),
    requested_seat_category: str | None = None,
    capabilities_inherited: bool = False,
    focus: str | None = None,
    expected_delivery: str | None = None,
    deliverable_stage: str | None = None,
    route_intent: str | None = None,
) -> dict[str, Any]:
    from ..hostobs import host_policy
    from . import profiles

    raw_policy = _row_get(run_row, "agent_policy_json")
    if isinstance(raw_policy, str) and raw_policy.strip():
        try:
            policy_doc = json.loads(raw_policy)
        except ValueError:
            policy_doc = {}
    elif isinstance(raw_policy, Mapping):
        policy_doc = dict(raw_policy)
    else:
        policy_doc = {}

    seat_rules = policy_doc.get("p0_seat_rules")
    if not isinstance(seat_rules, Mapping):
        seat_rules = {}
    classification = policy_doc.get("p0_seat_classification")
    if not isinstance(classification, Mapping):
        classification = {}

    seat_category = classify_seat_category(
        scope=scope,
        role=role,
        module_id=module_id,
        capabilities=capabilities,
        capability_cards=capability_cards,
        tools=tools,
        requested_seat_category=requested_seat_category,
        seat_rules=seat_rules,
        compute_design_modules=classification.get("compute_design_modules"),
        compute_design_tags=classification.get("compute_design_tags"),
        science_analysis_modules=classification.get("science_analysis_modules"),
        capabilities_inherited=capabilities_inherited,
        focus=focus,
        expected_delivery=expected_delivery,
        deliverable_stage=deliverable_stage,
        route_intent=route_intent,
    )

    rule = seat_rules.get(seat_category)
    if rule is None and seat_category == "evidence_audit":
        rule = seat_rules.get("science_analysis")

    if isinstance(rule, Mapping):
        provider = (
            rule.get("provider")
            or rule.get("model_provider")
            or host_policy.p0_provider_for_run(run_row)
        )
        pool_id = rule.get("pool_id") or pool_for_provider(provider)
        resolved_role = (
            (role or rule.get("role") or "executor")
            if seat_category == "worker"
            else (rule.get("role") or role or ("main" if seat_category == "main" else "planner"))
        )
        model = (
            rule.get("model")
            or (policy_doc.get("pinned_model") or {}).get("id")
            or profiles.DEFAULT_MODEL
        )
        effort = (
            rule.get("effort")
            or rule.get("reasoning_effort")
            or profiles.effort_for(resolved_role, provider=provider)
        )
        if pool_id == KIMI_POOL:
            model = normalize_kimi_model(model)
            effort = map_effort_for_provider(provider, effort)
        multi_agent = rule.get("multi_agent")
        if multi_agent is None:
            role_profiles = policy_doc.get("p0_role_profiles")
            if isinstance(role_profiles, Mapping) and isinstance(role_profiles.get(resolved_role), Mapping):
                multi_agent = role_profiles[resolved_role].get("multi_agent")
        return {
            "pool_id": pool_id,
            "model_provider": provider,
            "model": model,
            "reasoning_effort": effort,
            "seat_category": seat_category,
            "role": resolved_role,
            "multi_agent": multi_agent,
        }

    resolved_role = role or ("main" if seat_category == "main" else "planner")
    route = host_policy.p0_role_for_run(run_row, resolved_role)
    provider = route.get("provider") or host_policy.p0_provider_for_run(run_row)
    pool_id = route.get("pool_id") or pool_for_provider(provider)
    model = route["model"]
    effort = route["effort"]
    if pool_id == KIMI_POOL:
        model = normalize_kimi_model(model)
        effort = map_effort_for_provider(provider, effort)
    return {
        "pool_id": pool_id,
        "model_provider": provider,
        "model": model,
        "reasoning_effort": effort,
        "seat_category": seat_category,
        "role": resolved_role,
        "multi_agent": route.get("multi_agent"),
    }


def profile_path_for_mode(brain_mode: str) -> Path:
    if brain_mode not in _MODE_PROFILE_FILES:
        raise ValueError(f"Unknown brain mode {brain_mode!r}; expected one of {', '.join(BRAIN_MODES)}")
    return config.CONFIG_DIR / "profiles" / _MODE_PROFILE_FILES[brain_mode]


def _normalize_kimi_schema_node(node: Any) -> Any:
    if isinstance(node, list):
        return [_normalize_kimi_schema_node(item) for item in node]
    if not isinstance(node, Mapping):
        return node
    out = {k: _normalize_kimi_schema_node(v) for k, v in node.items()}
    typ = out.get("type")
    is_object = typ == "object" or (isinstance(typ, list) and "object" in typ)
    if is_object and "properties" not in out and "additionalProperties" not in out:
        # Codex 0.169 normalizes bare {"type":"object"} to strict empty-object schemas;
        # Kimi's constrained decoder then only emits {}. Explicit additionalProperties:true
        # preserves open-object payloads (gx_submit_product.product, parameters, filters, etc.).
        out["additionalProperties"] = True
    return out


def normalize_dynamic_tools_for_pool(tools: Any, pool_id: str | None) -> Any:
    """Adjust dynamicTools JSON schemas for Kimi without altering OAuth schemas."""
    if pool_id != KIMI_POOL or not isinstance(tools, list):
        return tools
    normalized = []
    for entry in tools:
        if not isinstance(entry, Mapping):
            normalized.append(entry)
            continue
        item = dict(entry)
        if "inputSchema" in item:
            item["inputSchema"] = _normalize_kimi_schema_node(item["inputSchema"])
        if isinstance(item.get("tools"), list):
            item["tools"] = normalize_dynamic_tools_for_pool(item["tools"], pool_id)
        normalized.append(item)
    return normalized
