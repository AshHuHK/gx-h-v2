"""Host-scoped model policy selected from backend-owned native evidence.

The default API remains the historical Claude policy. A declaration is correlation,
not authority to select the Codex policy. The scope marker is backend-pinned with
its policy snapshot; later callers cannot switch the run's policy family.
"""
from __future__ import annotations
import json
import os
import re
from pathlib import Path
from typing import Any, Mapping
from .. import config, contracts
from ..domain import ids
from ..errors import ContentHashMismatch, SchemaInvalid, ScopeDenied
from . import policy

CODEX_POLICY_PATH = contracts.CONFIG_DIR / "role_policy.codex.json"
DEFAULT_MODEL = "gpt-6.1-sol"
PROJECT_MODELS = (DEFAULT_MODEL, "gpt-6.2-astra")
PROJECT_WORKER_EFFORT_FLOORS = ("max",)
PROJECT_ROLE_PINS = contracts.CONFIG_DIR / "codex_project_role_pins.json"
SCOPE = "host-specific-v1"


def for_host(host: str | None = None) -> tuple[dict[str, Any], str]:
    """Internal or fixed-projection lookup; never authorize from a request host field."""
    if host is None or host == "claude_code" or host == "other_verified":
        return policy.agent_policy()
    if host != "codex":
        raise SchemaInvalid("no model policy is authorized for this Host")
    document, digest = policy.load_policy(CODEX_POLICY_PATH)
    if document.get("policy_host") != "codex" or document.get("policy_scope") != SCOPE:
        raise SchemaInvalid("the Codex policy has no valid Host scope")
    return document, digest


def _native_policy_for_model(model: str, worker_effort_floor: str | None = None) -> tuple[dict[str, Any], str]:
    if model not in PROJECT_MODELS:
        raise SchemaInvalid(f"unsupported native project model: {model!r}")
    document, digest = for_host("codex")
    if worker_effort_floor is not None and worker_effort_floor not in PROJECT_WORKER_EFFORT_FLOORS:
        raise SchemaInvalid(f"unsupported native worker effort floor: {worker_effort_floor!r}")
    if model == DEFAULT_MODEL and worker_effort_floor is None:
        return document, digest

    # Inherit the released role definitions, effort tiers and observation rules.
    # load_policy returns a fresh document; the default file and digest stay intact.
    basis = f"User selected {model} for this GX Harness project via gx-project --model."
    for key in ("updated_by", "updated_at", "authorization_source_question_item", "authorization_recorded_at"):
        document.pop(key, None)
    document["applies_to"] = "Official GX Harness Codex projects selecting this model via gx-project --model."
    document["base_policy_sha256"] = digest
    document["pinned_model"] = {"id": model, "aliases": [], "basis": [basis]}
    document["models"] = {model: {"aliases": []}}
    for task_class in document["task_classes"].values():
        task_class.update(model=model, model_basis=basis)
    if worker_effort_floor is not None:
        order = document["effort_order"]
        document["worker_effort_floor"] = worker_effort_floor
        for spec in document["task_classes"].values():
            for key in ("min_effort", "default_effort"):
                spec[key] = max(spec[key], worker_effort_floor, key=order.index)
            spec["basis"] = f"Project workers use at least {worker_effort_floor}; higher role requirements apply."
    problems = policy.problems_in(document)
    if problems:
        raise SchemaInvalid("invalid native project model policy", details={"problems": problems})
    return document, ids.sha256_of_obj(document)


def native_codex_policy(state_directory: Path | None = None) -> tuple[dict[str, Any], str]:
    """Load the official native project's selection from its owned state."""
    directory = state_directory if state_directory is not None else config.RUNTIME_VAR_DIR
    if directory is None:
        return for_host("codex")
    try:
        driver = json.loads((Path(directory) / "project-driver.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return for_host("codex")
    except (OSError, ValueError) as exc:
        raise SchemaInvalid("the native project model setting is unreadable") from exc
    if not isinstance(driver, dict):
        raise SchemaInvalid("the native project settings must be a JSON object")
    return _native_policy_for_model(driver.get("model", DEFAULT_MODEL), driver.get("worker_effort_floor"))


def native_role_pins(document: Mapping[str, Any]) -> dict[str, str]:
    """Return the installed role pins after checking the matching model's projections."""
    from . import codex_roles
    model = policy.pinned_model(document)
    floor = document.get("worker_effort_floor")
    if model == DEFAULT_MODEL and floor is None:
        admitted = codex_roles.pins()
    else:
        try:
            pins = json.loads(PROJECT_ROLE_PINS.read_text(encoding="utf-8"))
            admitted = codex_roles.pins() if model == DEFAULT_MODEL else pins[model]
            if floor is not None:
                admitted = {**admitted, **pins["worker_effort_floors"][floor][model]}
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise ContentHashMismatch("no installed Codex role pins for this project model") from exc
    projected = {role: entry["sha256"] for role, entry in codex_roles.shipped(document).items()}
    if projected != admitted:
        raise ContentHashMismatch("the shipped Codex roles differ from the project's installed model policy")
    return admitted


def scope_of_run(run: Mapping[str, Any]) -> str | None:
    """Only a backend-pinned policy marker opts a run into the Codex policy family.

    Legacy runs remain legacy even when their caller declared host=codex. Never infer
    a new policy from host_json alone, the current caller, or the current process.
    """
    raw = run["agent_policy_json"]
    try:
        snapshot = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError) as exc:
        raise ContentHashMismatch("the run's pinned agent policy snapshot is unreadable") from exc
    if not isinstance(snapshot, Mapping):
        if raw:
            raise ContentHashMismatch("the run's pinned agent policy snapshot is not an object")
        return None
    # Empty legacy snapshots retain no-policy semantics; a real invalid stored
    # document must never be masked by a valid current installation.
    if snapshot:
        problems = policy.problems_in(dict(snapshot))
        if problems:
            raise ContentHashMismatch("the run's pinned agent policy snapshot is invalid",
                                      details={"problems":problems})
    host, scope = snapshot.get("policy_host"), snapshot.get("policy_scope")
    if host is None and scope is None:
        return None
    if host != "codex" or scope != SCOPE:
        raise ContentHashMismatch("the run's pinned policy Host scope is unknown")
    try:
        host_record = json.loads(run["host_json"] or "{}")
    except (ValueError, TypeError) as exc:
        raise ContentHashMismatch("the run's pinned Host record is unreadable") from exc
    if not isinstance(host_record, Mapping):
        raise ContentHashMismatch("the run's pinned Host record is not an object")
    selected = host_record.get("policy_selection", {})
    from .native_context import SOURCE as NATIVE_SOURCE, MODEL_AUTHORITY
    if (host_record.get("kind") != "codex" or not isinstance(selected, Mapping)
            or selected.get("source") not in ("codex_native_invocation", NATIVE_SOURCE, P0_SOURCE)
            or selected.get("session_ref") != host_record.get("session_ref")
            or not selected.get("identity_sha256")):
        raise ContentHashMismatch("the Codex policy has no backend-verified run Host binding")
    if selected.get("source") == NATIVE_SOURCE and (
            selected.get("model_authority") != MODEL_AUTHORITY
            or selected.get("upstream_tier_independently_verified") is not False
            or not selected.get("native_agent_ref") or not selected.get("host_version")):
        raise ContentHashMismatch("the official native policy binding has incomplete provenance")
    try:
        pinned = run["agent_policy_sha256"]
    except (KeyError,IndexError):
        pinned = None
    # Raw file bytes and stored JSON have different serializations. Both digests
    # originate from the same backend selection and are bound in its Host proof.
    if (not isinstance(pinned,str) or re.fullmatch(r"[0-9a-f]{64}",pinned) is None
            or selected.get("policy_sha256") != pinned
            or selected.get("policy_snapshot_sha256") != ids.sha256_of_obj(snapshot)):
        raise ContentHashMismatch("the scoped policy snapshot does not match its backend-bound pins")
    return "codex"


def current_for_run(run: Mapping[str, Any]) -> tuple[dict[str, Any], str]:
    host = scope_of_run(run)
    if host != "codex":
        return for_host(host)
    from .native_context import SOURCE
    selection = json.loads(run["host_json"])["policy_selection"]
    if selection["source"] == P0_SOURCE:
        # scope_of_run already validated both digests. The saved project selection
        # governs recovery, including when an operator uses a fresh shell.
        return json.loads(run["agent_policy_json"]), run["agent_policy_sha256"]
    if selection["source"] == SOURCE:
        raw = run["agent_policy_json"]
        snapshot = json.loads(raw) if isinstance(raw, str) else raw
        current = _native_policy_for_model(policy.pinned_model(snapshot), snapshot.get("worker_effort_floor"))
    else:
        current = for_host(host)
    saved_pins = selection.get("role_intent_pins")
    installed_pins = native_role_pins(current[0])
    if saved_pins == installed_pins:
        return current
    # A guidance-only update preserves the saved claim's role hash and frozen brief.
    # Only the official native callbacks can continue on the exact released successor.
    if selection["source"] == SOURCE and snapshot == current[0] and selection["policy_sha256"] == current[1]:
        try:
            successors = json.loads(PROJECT_ROLE_PINS.read_text(encoding="utf-8"))["native_guidance_successors"]
            successor = successors[ids.sha256_of_obj(saved_pins)]
        except (OSError, ValueError, TypeError, KeyError):
            successor = None
        if successor == ids.sha256_of_obj(installed_pins):
            return current
    raise ContentHashMismatch("the Codex role intent pins changed after this run started")


P0_SOURCE = "gx_p0_app_server"


def p0_policy():
    from ..p0 import pools, profiles
    from ..domain import clock
    document, _ = for_host("codex")
    overrides = profiles.read_overrides()
    routes = profiles.project_routes(document, overrides)
    seat_rules = profiles.project_seat_rules(document, overrides, routes)
    main = routes["main"]
    model = main["model"]
    models = {r["model"] for r in routes.values()}
    for rule in seat_rules.values():
        models.add(rule["model"])
    document["pinned_model"] = {"id": model, "aliases": []}
    document["p0_class_efforts"] = {}
    for name, settings in document["task_classes"].items():
        defaults = {**overrides.get("default", {}), **overrides.get("task_classes", {}).get(name, {})}
        class_provider = defaults.get("provider", profiles.provider_name())
        raw_level = defaults.get("effort", profiles.effort_for(name, provider=class_provider))
        level = pools.map_effort_for_provider(class_provider, raw_level)
        class_model = defaults.get("model", profiles.role_profile(name, provider=class_provider)["model"])
        if pools.pool_for_provider(class_provider) == pools.KIMI_POOL:
            class_model = pools.normalize_kimi_model(class_model)
        models.add(class_model)
        document["p0_class_efforts"][name] = level
        settings["model"] = class_model
        if level in document["effort_order"]:
            settings.update(min_effort=level, default_effort=level)
    document["models"] = {name: {"aliases": []} for name in sorted(models)}
    if models - {model}:
        document["pinned_model"]["history"] = [{
            "from": clock.now_iso(), "model": model, "aliases": [],
            "also_allowed": [{"model": name, "aliases": [], "for": "Operator-selected GX worker profile"}
                             for name in sorted(models - {model})],
        }]
    document["native_coordinator_observation"].update(default_effort=main["effort"],
                                                       accepted_efforts=[main["effort"]])
    document["p0_role_profiles"] = routes
    brain_mode = profiles.active_brain_mode() or overrides.get("brain_mode")
    if brain_mode is not None or seat_rules or overrides.get("pools"):
        if brain_mode is not None:
            document["p0_brain_mode"] = brain_mode
        if seat_rules:
            document["p0_seat_rules"] = seat_rules
        pool_map: dict[str, set[str]] = {}
        for route in (*routes.values(), *seat_rules.values()):
            prov = route["provider"]
            pid = route.get("pool_id") or pools.pool_for_provider(prov)
            pool_map.setdefault(pid, set()).add(prov)
        extra_pools = overrides.get("pools") if isinstance(overrides.get("pools"), Mapping) else {}
        document["p0_provider_pools"] = {
            pid: {"pool_id": pid, "providers": sorted(provs),
                  **(extra_pools[pid] if isinstance(extra_pools.get(pid), Mapping) else {})}
            for pid, provs in sorted(pool_map.items())
        }
        classification = {
            key: list(overrides[key])
            for key in ("compute_design_modules", "compute_design_tags", "science_analysis_modules")
            if key in overrides
        }
        if classification:
            document["p0_seat_classification"] = classification
    document["p0_unknown_provider_parallel_turns"] = config.limits().get("native_provider", {}).get(
        "unknown_parallel_turns", 1)
    # The pinned host must advertise the selected effort for each real route.
    # Older saved runs retain the catalog setting under which their threads were created.
    local_fixture = profiles._testing(None) and main["provider"] != "openai"
    document["p0_check_catalog"] = bool(not local_fixture or overrides or profiles.os.environ.get("GX_P0_PROVIDER"))
    problems = policy.problems_in(document)
    if problems:
        raise SchemaInvalid("invalid P0 project model policy", details={"problems": problems})
    return document, ids.sha256_of_obj(document)


def p0_role_for_run(run, role):
    from ..p0 import profiles
    selection = json.loads(run["host_json"] or "{}").get("policy_selection", {})
    if selection.get("source") != P0_SOURCE:
        return profiles.role_profile(role)
    document, _ = current_for_run(run)
    routes = document.get("p0_role_profiles", {})
    key = {"decision": "planner", "lead": "coordinator"}.get(role, role)
    if key in routes:
        return routes[key]
    role_class = document["roles"].get(role, {}).get("task_class", "AUTHORING")
    effort = (document["native_coordinator_observation"]["default_effort"] if role in
              {"main", "coordinator", "lead", "decision", "planner"} else document["task_classes"][role_class]["default_effort"])
    return {"model": document["pinned_model"]["id"], "effort": effort}


def p0_provider_for_run(run):
    from ..p0 import profiles
    selection = json.loads(run["host_json"] or "{}").get("policy_selection", {})
    expected = selection.get("model_provider")
    return expected or profiles.provider_name()


def p0_runtime_identity():
    from . import codex_pin
    return ids.sha256_of_obj({"client": P0_SOURCE, "protocol": codex_pin.TAG,
                              "binary": codex_pin.BINARY_SHA256, "schema": codex_pin.SCHEMA_SHA256})


def require_p0_runtime(run):
    """Reject a mismatched release before resuming a pinned Run or opening its host."""
    from ..p0 import profiles
    selection = json.loads(run["host_json"] or "{}").get("policy_selection", {})
    if selection.get("source") == P0_SOURCE and (
        selection.get("host_version") != profiles.CODEX_VERSION
        or selection.get("identity_sha256") != p0_runtime_identity()
    ):
        raise ScopeDenied("Resume this Run in its original GX and Codex release")
    return selection


def p0_host():
    from ..p0 import pools, profiles
    document, digest = p0_policy()
    main = document["p0_role_profiles"]["main"]["provider"]
    test = profiles._testing(None)
    state_dir = profiles.active_state_dir()
    all_providers = {r["provider"] for r in document["p0_role_profiles"].values()}
    all_providers.update(r["provider"] for r in document.get("p0_seat_rules", {}).values())
    configs_by_pool = {}
    endpoints = {}
    for provider in sorted(all_providers):
        pool_id = pools.pool_for_provider(provider)
        if pool_id not in configs_by_pool:
            configs_by_pool[pool_id] = pools.pool_codex_config(
                pool_id, state_dir=state_dir, test_mode=test
            )
        url = profiles.provider_endpoint(provider, configs_by_pool[pool_id], test_mode=test)
        if test and url:
            endpoints[provider] = url
    selection = {
        "source": P0_SOURCE, "policy_sha256": digest,
        "test_mode": test, "model_provider": main, "test_base_url": endpoints.get(main),
        "test_endpoints": endpoints,
        "policy_snapshot_sha256": digest, "identity_sha256": p0_runtime_identity(),
        "host_version": profiles.CODEX_VERSION,
    }
    brain_mode = profiles.active_brain_mode() or document.get("p0_brain_mode")
    if brain_mode is not None:
        selection["brain_mode"] = brain_mode
    return document, digest, {"kind": "codex", "policy_selection": selection}


def for_new_run(ctx: Any, record: Mapping[str, Any]) -> tuple[dict[str, Any], str, dict[str, Any]]:
    """Select the native policy only from the App Server's bound callback thread."""
    if getattr(ctx, "native_call", None) is not None:
        from .native_context import policy_for_new_run
        return policy_for_new_run(ctx, record)
    declared = record.get("declared") or {}
    for host in (declared.get("kind"), record.get("kind")):
        if host is not None and not contracts.is_label("host_kind", host):
            raise SchemaInvalid("unknown Host kind")
    document, digest = policy.agent_policy()
    return document, digest, dict(record)
