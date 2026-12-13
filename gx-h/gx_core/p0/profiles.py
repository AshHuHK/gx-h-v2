"""Codex model selection and the Linux deployment's outbound proxy settings."""

from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import re
import socket
import tomllib
from urllib.parse import urlsplit

from .. import config
from ..hostobs.codex_pin import VERSION as CODEX_VERSION


DEFAULT_MODEL = "gpt-6.2-astra"
BRAIN_MODES = ("oauth", "kimi", "mode-a")
_LOOPBACK = ("localhost", "127.0.0.1", "::1")
_LEADS = {"main", "lead", "team_lead", "group_lead", "coordinator", "decision", "ultra"}
_ROUTINE = {"simple", "routine", "execution", "executor", "test", "tester", "testing", "smoke", "xhigh"}
_PROFILE_KEYS = frozenset({
    "default",
    "roles",
    "task_classes",
    "brain_mode",
    "seat_rules",
    "pools",
    "compute_design_modules",
    "compute_design_tags",
    "science_analysis_modules",
})
_RUNTIME_SELECTION: ContextVar[dict | None] = ContextVar("gx_p0_runtime_selection", default=None)


@contextmanager
def selection_scope(brain_mode=None, model_profile=None, state_dir=None, *, inherit: bool = True):
    """Bind operator CLI/runtime brain-mode and profile selections for this execution scope."""
    if brain_mode is not None:
        if not isinstance(brain_mode, str) or brain_mode not in BRAIN_MODES:
            raise ValueError(f"brain_mode must be one of {', '.join(BRAIN_MODES)}")
    prev = (_RUNTIME_SELECTION.get() or {}) if inherit else {}
    resolved_profile = (
        str(Path(model_profile).expanduser())
        if model_profile is not None
        else prev.get("model_profile")
    )
    resolved_state = (
        Path(state_dir).expanduser().resolve()
        if state_dir is not None
        else prev.get("state_dir")
    )
    state = {
        "brain_mode": brain_mode if brain_mode is not None else prev.get("brain_mode"),
        "model_profile": resolved_profile,
        "state_dir": resolved_state,
    }
    token = _RUNTIME_SELECTION.set(state)
    try:
        yield state
    finally:
        _RUNTIME_SELECTION.reset(token)


def active_brain_mode() -> str | None:
    current = _RUNTIME_SELECTION.get()
    if current and current.get("brain_mode") is not None:
        return current["brain_mode"]
    raw = (os.environ.get("GX_P0_BRAIN_MODE") or "").strip()
    if not raw:
        return None
    if raw not in BRAIN_MODES:
        raise ValueError(f"GX_P0_BRAIN_MODE must be one of {', '.join(BRAIN_MODES)}")
    return raw


def active_model_profile() -> str | None:
    current = _RUNTIME_SELECTION.get()
    if current and current.get("model_profile") is not None:
        return current["model_profile"]
    raw = (os.environ.get("GX_P0_PROFILE") or "").strip()
    return raw or None


def active_state_dir() -> Path | None:
    current = _RUNTIME_SELECTION.get()
    if current and current.get("state_dir") is not None:
        return current["state_dir"]
    return None


def _testing(test_mode: bool | None) -> bool:
    return os.environ.get("GX_P0_TEST") == "1" if test_mode is None else test_mode


def effort_for(role_or_class: str, *, test_mode: bool | None = None, provider: str | None = None) -> str:
    """Choose the GX effort for a role or task class; scientific work defaults to max."""
    role = role_or_class.strip().lower().removeprefix("role.").replace("-", "_")
    if _testing(test_mode) or role in _ROUTINE:
        effort = "xhigh"
    else:
        effort = "ultra" if role in _LEADS else "max"
    if provider is not None:
        from . import pools
        return pools.map_effort_for_provider(provider, effort)
    return effort


def role_profile(
    kind: str,
    *,
    model: str | None = None,
    test_mode: bool | None = None,
    provider: str | None = None,
) -> dict[str, str]:
    return {"model": model or os.environ.get("GX_P0_MODEL") or DEFAULT_MODEL,
            "effort": effort_for(kind, test_mode=test_mode, provider=provider)}


def provider_name(*, test_mode: bool | None = None, provider: str | None = None) -> str:
    if provider is None:
        fixture = os.environ.get("GX_P0_TEST_PROVIDER")
        if fixture and fixture != "openai" and not _testing(test_mode):
            raise ValueError("GX_P0_TEST_PROVIDER requires GX_P0_TEST=1")
        provider = fixture or os.environ.get("GX_P0_PROVIDER") or "openai"
    if not isinstance(provider, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", provider):
        raise ValueError("Use an official Codex provider ID in the model profile")
    return provider


def _load_profile_file(filename, *, label: str) -> dict:
    try:
        raw = json.loads(Path(filename).expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"{label} must name a readable JSON file") from exc
    if not isinstance(raw, dict) or set(raw) - _PROFILE_KEYS:
        raise ValueError("The model profile accepts default, roles, task_classes, brain_mode, seat_rules and pools")
    if "brain_mode" in raw and raw["brain_mode"] not in BRAIN_MODES:
        raise ValueError(f"Profile brain_mode must be one of {', '.join(BRAIN_MODES)}")
    if "seat_rules" in raw and not isinstance(raw["seat_rules"], dict):
        raise ValueError("Profile seat_rules must be a JSON object")
    if "pools" in raw and not isinstance(raw["pools"], dict):
        raise ValueError("Profile pools must be a JSON object")
    for list_key in ("compute_design_modules", "compute_design_tags", "science_analysis_modules"):
        if list_key in raw:
            values = raw[list_key]
            if not isinstance(values, list) or not all(isinstance(v, str) and v.strip() for v in values):
                raise ValueError(f"Profile {list_key} must list nonempty strings")
    return raw


def _merge_profiles(base: dict, overlay: dict) -> dict:
    merged = dict(base)
    if "default" in overlay:
        if isinstance(base.get("default"), dict) and isinstance(overlay["default"], dict):
            merged["default"] = {**base["default"], **overlay["default"]}
        else:
            merged["default"] = overlay["default"]
    for table in ("roles", "task_classes", "seat_rules", "pools"):
        if table not in overlay:
            continue
        if isinstance(base.get(table), dict) and isinstance(overlay[table], dict):
            combined = dict(base[table])
            for key, entry in overlay[table].items():
                if isinstance(combined.get(key), dict) and isinstance(entry, dict):
                    combined[key] = {**combined[key], **entry}
                else:
                    combined[key] = entry
            merged[table] = combined
        else:
            merged[table] = overlay[table]
    for key in ("brain_mode", "compute_design_modules", "compute_design_tags", "science_analysis_modules"):
        if key in overlay:
            merged[key] = overlay[key]
    return merged


def read_overrides():
    brain_mode = active_brain_mode()
    filename = active_model_profile()
    if brain_mode is None:
        if not filename:
            return {}
        return _load_profile_file(filename, label="GX_P0_PROFILE")
    from . import pools
    base = _load_profile_file(pools.profile_path_for_mode(brain_mode), label="brain_mode profile")
    if not filename:
        return base
    overlay = _load_profile_file(filename, label="GX_P0_PROFILE")
    return _merge_profiles(base, overlay)


def _route_fields(value):
    if not isinstance(value, dict) or set(value) - {"provider", "model", "effort", "tools", "multi_agent", "pool_id"}:
        raise ValueError("Profile entries accept provider, model, effort, tools, multi_agent and pool_id")
    if "multi_agent" in value and type(value["multi_agent"]) is not bool:
        raise ValueError("multi_agent must be a boolean")
    if "pool_id" in value and (not isinstance(value["pool_id"], str) or
                               not re.fullmatch(r"[A-Za-z0-9_.-]+", value["pool_id"])):
        raise ValueError("Supply a valid pool_id in the model profile")
    if "provider" in value:
        if value["provider"] is None:
            raise ValueError("Supply a Codex provider ID")
        provider_name(provider=value["provider"])
    if "model" in value and (not isinstance(value["model"], str) or
                             not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./:@+-]*", value["model"])):
        raise ValueError("Supply a provider model ID")
    if "effort" in value and (not isinstance(value["effort"], str) or not value["effort"].strip()
                              or value["effort"] != value["effort"].strip()):
        raise ValueError("Supply a nonempty reasoning effort from the provider's official model catalog")
    names = value.get("tools", [])
    if (not isinstance(names, list) or
            not all(isinstance(name, str) and name and name.strip() == name for name in names)
            or len(names) != len(set(names))):
        raise ValueError("tools must list distinct GX dynamic tool names")
    return value


def _seat_rule_fields(value):
    if not isinstance(value, dict) or set(value) - {"pool_id", "provider", "model", "effort", "role", "tools", "multi_agent"}:
        raise ValueError("Seat rules accept pool_id, provider, model, effort, role, tools and multi_agent")
    _route_fields({key: val for key, val in value.items() if key != "role"})
    if "role" in value and (not isinstance(value["role"], str) or not value["role"].strip()
                            or value["role"] != value["role"].strip()):
        raise ValueError("Seat rule role must be a nonempty GX role name")
    return value


def project_routes(document, overrides):
    """Resolve the operator selection once; store the result with the run's policy."""
    from . import pools
    default = {**_route_fields({"model": role_profile("main")["model"], "provider": provider_name()}),
               **_route_fields(overrides.get("default", {}))}
    classes = overrides.get("task_classes", {})
    roles = overrides.get("roles", {})
    known = {"main": document["roles"]["coordinator"], **document["roles"]}
    if not isinstance(classes, dict) or set(classes) - set(document["task_classes"]):
        raise ValueError("Model profile contains an unknown GX task class")
    if not isinstance(roles, dict) or set(roles) - set(known):
        raise ValueError("Model profile contains an unknown GX role")
    for value in (*roles.values(), *classes.values()):
        _route_fields(value)
    result = {}
    # The main and planner coordinate decisions. Task classes supply the complexity
    # baseline for each other role, including simple execution and code authoring.
    for role, role_spec in known.items():
        task_class = role_spec["task_class"]
        route = {**default, **classes.get(task_class, {}), **roles.get(role, {})}
        route_provider = route["provider"]
        route_model = route["model"]
        if pools.pool_for_provider(route_provider) == pools.KIMI_POOL:
            route_model = pools.normalize_kimi_model(route_model)
        level = effort_for("lead" if role in {"main", "coordinator", "planner"} else task_class,
                           provider=route_provider)
        selected = pools.map_effort_for_provider(route_provider, route.get("effort", level))
        if role != "main" and "tools" in route and "gx_submit_product" not in route["tools"]:
            raise ValueError(f"The {role} task requires gx_submit_product to deliver its result")
        result[role] = {**route, "model": route_model, "effort": selected}
    return result


def project_seat_rules(document, overrides, routes):
    """Normalize seat-category routing rules from the selected profile, if any."""
    raw_rules = overrides.get("seat_rules")
    if not raw_rules:
        return {}
    if not isinstance(raw_rules, dict):
        raise ValueError("Profile seat_rules must be a JSON object")
    from . import pools
    known_roles = {"main": document["roles"]["coordinator"], **document["roles"]}
    default = {**_route_fields({"model": role_profile("main")["model"], "provider": provider_name()}),
               **_route_fields(overrides.get("default", {}))}
    projected = {}
    for category, rule in raw_rules.items():
        if not isinstance(category, str) or not category.strip() or category != category.strip():
            raise ValueError("Seat rule keys must be nonempty identifiers")
        _seat_rule_fields(rule)
        role = rule.get("role") or ("main" if category == "main" else "planner")
        if role not in known_roles:
            raise ValueError(f"Seat rule {category!r} names an unknown GX role {role!r}")
        base_route = routes.get(role) or default
        provider = rule.get("provider") or base_route["provider"]
        pool_id = rule.get("pool_id") or pools.pool_for_provider(provider)
        model = rule.get("model") or base_route["model"]
        if pool_id == pools.KIMI_POOL or pools.pool_for_provider(provider) == pools.KIMI_POOL:
            model = pools.normalize_kimi_model(model)
        raw_effort = rule.get("effort") or base_route["effort"]
        effort = pools.map_effort_for_provider(provider, raw_effort)
        entry = {
            "pool_id": pool_id,
            "provider": provider,
            "model": model,
            "effort": effort,
            "role": role,
        }
        if "multi_agent" in rule:
            entry["multi_agent"] = rule["multi_agent"]
        if "tools" in rule:
            entry["tools"] = list(rule["tools"])
        projected[category] = entry
    return projected


def codex_config(home: str | Path | None = None):
    if home is not None:
        target = Path(home).expanduser()
    else:
        from . import pools
        target = pools.pool_home(pools.OAUTH_POOL, environ=os.environ)
    try:
        with (target / "config.toml").open("rb") as stream:
            cfg = tomllib.load(stream)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ValueError("Codex config.toml is unreadable") from exc
    if not isinstance(cfg.get("model_providers", {}), dict):
        raise ValueError("Codex model_providers must be a TOML table")
    return cfg


def provider_endpoint(provider, config, *, test_mode, environ=None):
    """Validate the Codex-owned transport; never copy credentials into project state."""
    if provider == "openai":
        return None
    info = (config.get("model_providers") or {}).get(provider)
    if not isinstance(info, dict):
        raise ValueError(f"Configure model_providers.{provider} in the official Codex config.toml")
    if info.get("wire_api", "responses") != "responses":
        raise ValueError(f"{provider} requires wire_api=responses for Codex {CODEX_VERSION}")
    url = info.get("base_url")
    target = urlsplit(url) if isinstance(url, str) else None
    if (not target or not target.hostname or target.scheme not in {"http", "https"} or
            target.username is not None or target.password is not None or target.query or target.fragment):
        raise ValueError(f"Configure a service base_url without credentials for {provider}")
    if test_mode and target.hostname not in _LOOPBACK:
        raise ValueError(f"Configure a loopback base_url for the selected P0 test provider {provider}")
    if not test_mode and info.get("requires_openai_auth"):
        raise ValueError(f"Configure {provider}'s own credentials in Codex")
    key = info.get("env_key")
    if key is not None and (not isinstance(key, str) or not key.strip()):
        raise ValueError(f"Set env_key to the credential environment variable name for {provider}")
    if key and not (os.environ if environ is None else environ).get(key):
        raise ValueError(f"The credential environment variable configured for {provider} is missing")
    return url.rstrip("/")


def selected_tools(available, names):
    if names is None:
        return available
    by_name = {tool["name"]: tool for tool in available}
    missing = set(names) - set(by_name)
    if missing:
        raise ValueError("GX tools unavailable for this root: " + ", ".join(sorted(missing)))
    return [by_name[name] for name in names]


_DELIVER = {"gx_task_context", "gx_read_artifact", "gx_submit_product"}
_GRID_REVIEW = _DELIVER | {"gx_grid_measurement"}
_COMPUTE = _DELIVER | {"gx_capability_inspect", "gx_job_submit", "gx_job_status", "gx_wait_job"}
_ROLE_TOOLS = {
    "evidence_reviewer": _GRID_REVIEW,
    "planner": _GRID_REVIEW,
    "researcher": _COMPUTE | {"gx_job_cancel"},
    "executor": _COMPUTE,
}


def available_for_role(available, role, profile, *, scoped):
    """A frozen role override can assign a run plugin or independent computation."""
    if "tools" in profile or not scoped or role == "main":
        return selected_tools(available, profile.get("tools"))
    allowed = _ROLE_TOOLS.get(role, _DELIVER)
    return [tool for tool in available if tool["name"] in allowed]


def thread_config(*, main, effort, delegate, pool_id, disabled_mcp, access, product):
    """Project one seat's permissions. An omitted delegation setting preserves the native default."""
    from . import pools
    config = {"features.goals": not main, "features.shell_tool": False, "features.unified_exec": False,
              "features.multi_agent": True, "features.apps": False, "features.plugins": False,
              "features.hooks": False, "mcp_servers": disabled_mcp, "web_search": "disabled",
              "model_reasoning_effort": effort}
    config.update(access)
    if delegate is not None:
        config.update({"agents.enabled": delegate, "features.multi_agent": delegate})
    use_v2 = False
    if delegate is not None or not main:
        use_v2 = (delegate is None or delegate) and pool_id != pools.KIMI_POOL
        config.update({"features.multi_agent_v2.enabled": use_v2,
                       "features.multi_agent_v2_dynamic_tools": use_v2 and not main})
    config.update(product)
    return config, use_v2


def main_instructions(brief, *, goal):
    if goal:
        brief += (
            " When GX routes a PI request to a researcher, reply now with the handoff and any answer "
            "supported by currently published evidence, then end this Main turn. GX handles waiting for "
            "new research results. If the PI asks for a final result that is pending, say what remains "
            "open and use the project's completion report or a later conversation turn for the finding. "
            "Do not sleep or poll for future evidence in this conversation turn.")
    return brief


def task_instructions(instructions, worker_context, *, pool_id):
    from . import pools
    if pool_id == pools.KIMI_POOL:
        worker_context += (
            "\nWhen calling gx_submit_product for a workflow task, set top-level evidence_refs to the exact "
            "task evidence_refs list verbatim (do not append extra artifact refs to top-level evidence_refs; "
            "place per-route evaluation_ref inside each finding object)."
        )
    return instructions + "\n" + worker_context


def worker_instructions(names, *, delegate):
    guidance = ["Base your product on the cited evidence, including observations and evaluations."]
    if "gx_read_artifact" in names:
        guidance.append("Read missing cited originals with gx_read_artifact.")
    if "gx_task_context" in names:
        guidance.append("Refresh gx_task_context after a change.")
    if "gx_wait_job" in names:
        guidance.append("End the turn when gx_wait_job parks the attempt.")
    if delegate and "gx_read_artifact" in names:
        guidance.append("Give direct native children the exact references for their analysis. "
                        "Children may read cited artifacts and retry a read during verification.")
    guidance.append("Submit your own product with gx_submit_product.")
    return " ".join(guidance)


def model_catalog(client, provider):
    from ..hostobs.app_server_client import AppServerError
    params = {"modelProvider": provider, "includeHidden": False, "limit": 100}
    result, seen = {}, set()
    while True:
        page = client.request("model/list", params)
        for row in page["data"]:
            if not row.get("hidden"):
                result[row["model"]] = [v["reasoningEffort"] for v in row["supportedReasoningEfforts"]]
        cursor = page.get("nextCursor")
        if not cursor:
            return result
        if cursor in seen:
            raise AppServerError("Codex model/list repeated a pagination cursor")
        seen.add(cursor)
        params = {**params, "cursor": cursor}


def require_catalog_entry(catalog, provider, model, effort):
    if effort not in catalog.get(model, ()):
        raise ValueError(f"Codex model/list for {provider} does not advertise {model} with {effort} effort")


def proxy_settings() -> dict[str, str]:
    """Set both casings and preserve a caller's more restrictive bypass list."""
    allowed = set(_LOOPBACK)
    for key in ("NO_PROXY", "no_proxy"):
        if key in os.environ:
            allowed.intersection_update(value.strip() for value in os.environ[key].split(","))
    bypass = ",".join(address for address in _LOOPBACK if address in allowed)
    network = json.loads((config.CONFIG_DIR / "p0_network.json").read_text())
    values = {"NO_PROXY": bypass}
    if network["mode"] == "proxy":
        for key in ("http", "https", "all"):
            url = network.get(key, "")
            endpoint = urlsplit(url)
            if endpoint.scheme not in ("http", "https", "socks5h") or not endpoint.hostname or not endpoint.port:
                raise ValueError(f"Set a complete {key} proxy endpoint in p0_network.json")
            values[key.upper() + "_PROXY"] = url
    elif network["mode"] == "environment":
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            inherited = os.environ.get(key.lower()) or os.environ.get(key)
            if inherited:
                values[key] = inherited
    else:
        raise ValueError("p0_network.json mode must be proxy or environment")
    return {**values, **{key.lower(): value for key, value in values.items()}}


def clash_env(*, check: bool = True, native_http: bool = False) -> dict[str, str]:
    """Return the child environment and fail before network use if Clash is unavailable."""
    selected = proxy_settings()
    if check:
        if native_http:
            # On Linux the pinned Codex host selects HTTP_PROXY for HTTP/WS and
            # HTTPS_PROXY for HTTPS/WSS. Require both explicit routes; if one is
            # missing, never let a provider client silently choose a direct route.
            if not all(selected.get(k) for k in ("HTTP_PROXY", "HTTPS_PROXY")):
                raise ConnectionError("Codex requires explicit HTTP_PROXY and HTTPS_PROXY for native transport")
            endpoints = dict.fromkeys((selected["HTTP_PROXY"], selected["HTTPS_PROXY"]))
        else:
            endpoints = dict.fromkeys(selected[k] for k in ("HTTP_PROXY","HTTPS_PROXY","ALL_PROXY") if k in selected)
        for endpoint in endpoints:
            parsed = urlsplit(endpoint)
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            try:
                with socket.create_connection((parsed.hostname, port), timeout=2):
                    pass
            except OSError as exc:
                raise ConnectionError(f"Configured proxy is unavailable at {parsed.hostname}:{port}") from exc
    return {**os.environ, **selected}


def codex_executable() -> str:
    from . import codex_runtime
    return codex_runtime.resolve_text()


def codex_argv(*, test_mode: bool | None = None, provider: str | None = None) -> list[str]:
    chosen_provider = provider_name(test_mode=test_mode, provider=provider)
    return [
        codex_executable(),
        "--enable", "respect_system_proxy",
        "--disable", "system_proxy_fallback",
        "-c", f"model_provider={json.dumps(chosen_provider)}",
    ]


def app_server_argv(*, test_mode: bool | None = None, provider: str | None = None) -> list[str]:
    chosen_provider = provider_name(test_mode=test_mode, provider=provider)
    args = [*codex_argv(test_mode=test_mode, provider=chosen_provider), "--enable", "goals"]
    if _testing(test_mode):
        from . import pools
        test_effort = pools.map_effort_for_provider(chosen_provider, "xhigh")
        args.extend([
            "-c", f"model_reasoning_effort={json.dumps(test_effort)}",
            "-c", f"agents.default_subagent_reasoning_effort={json.dumps(test_effort)}",
            "-c", ("features.multi_agent_v2={enabled=false}" if pools.pool_for_provider(chosen_provider) == pools.KIMI_POOL
                   else "features.multi_agent_v2={enabled=true,expose_spawn_agent_model_overrides=false}"),
        ])
    return [*args, "-c", 'experimental_thread_store={type="local"}', "app-server", "--listen", "stdio://"]
