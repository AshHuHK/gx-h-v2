"""Operator commands for the package's official Codex CLI."""

import json
import re
import subprocess
import tempfile
from contextlib import closing
from pathlib import Path

from ..hostobs.app_server_client import (
    AppServerClient, AppServerDisconnected, AppServerError, AppServerResponseError, AppServerTimeout,
)
from ..hostobs import host_policy
from . import pools, profiles
from .profiles import CODEX_VERSION, app_server_argv, clash_env, codex_argv


def _print(value):
    print(json.dumps(value, ensure_ascii=False, sort_keys=True))


def _version(env):
    cmd = subprocess.run([codex_argv(provider="openai")[0], "--version"], env=env, capture_output=True, text=True, timeout=15)
    match = re.fullmatch(r"codex-cli ([^\s]+)", cmd.stdout.strip())
    return match.group(1) if cmd.returncode == 0 and match else None


def _login_state(env):
    result = subprocess.run([*codex_argv(provider="openai"), "login", "status"], env=env, capture_output=True, text=True, timeout=30)
    lines = (result.stdout + result.stderr).splitlines()
    if result.returncode == 0:
        return "chatgpt" if "Logged in using ChatGPT" in lines else "other_auth"
    return "signed_out" if "Not logged in" in lines else "unavailable"


def _kimi_pool_status():
    state_dir = profiles.active_state_dir()
    test = profiles._testing(None)
    home = pools.ensure_pool_home(pools.KIMI_POOL, state_dir=state_dir, test_mode=test)
    cfg = profiles.codex_config(home=home)
    api_key_present = pools.kimi_api_key_present()
    info = (cfg.get("model_providers") or {}).get("kimi") or {}
    base_url = info.get("base_url") or pools.kimi_base_url()
    env_key = info.get("env_key") or pools.kimi_env_key()
    error = None
    try:
        validated = profiles.provider_endpoint("kimi", cfg, test_mode=test)
        if validated:
            base_url = validated
    except ValueError as exc:
        error = str(exc)
    ready = bool(api_key_present and error is None)
    status = {
        "pool": pools.KIMI_POOL,
        "provider": "kimi",
        "base_url": base_url,
        "env_key": env_key,
        "api_key_present": api_key_present,
        "ready": ready,
    }
    if error:
        status["error"] = error
    return status


def _login(args):
    with profiles.selection_scope(
        brain_mode=getattr(args, "brain_mode", None),
        model_profile=getattr(args, "model_profile", None),
        state_dir=getattr(args, "state", None),
    ):
        brain_mode = profiles.active_brain_mode()
        if brain_mode is None and args.command == "login-status" and profiles.active_model_profile():
            brain_mode = profiles.read_overrides().get("brain_mode")
        if args.command == "login-status" and brain_mode == "kimi":
            # Check this release without accessing the OAuth home.
            env = pools.pool_env(pools.KIMI_POOL, clash_env(native_http=True),
                                 state_dir=profiles.active_state_dir(), test_mode=profiles._testing(None))
            if _version(env) != CODEX_VERSION:
                _print({"ready": False, "error": f"Bundled codex-cli {CODEX_VERSION} required."})
                return 1
            kimi = _kimi_pool_status()
            _print({
                "brain_mode": "kimi",
                "pool": kimi["pool"],
                "provider": kimi["provider"],
                "base_url": kimi["base_url"],
                "env_key": kimi["env_key"],
                "api_key_present": kimi["api_key_present"],
                "oauth_required": False,
                "ready": kimi["ready"],
                **({"error": kimi["error"]} if "error" in kimi else {}),
            })
            return int(not kimi["ready"])
        env = pools.pool_env(pools.OAUTH_POOL, clash_env(native_http=True))
        if _version(env) != CODEX_VERSION:
            _print({"error": f"Install the bundled codex-cli {CODEX_VERSION} in this release."})
            return 1
        state = _login_state(env)
        if args.command == "login-status" and brain_mode == "mode-a":
            kimi = _kimi_pool_status()
            chatgpt_oauth = state == "chatgpt"
            ready = chatgpt_oauth and kimi["ready"]
            _print({
                "brain_mode": "mode-a",
                "login": state,
                "chatgpt_oauth": chatgpt_oauth,
                "kimi_ready": kimi["ready"],
                "kimi": kimi,
                "ready": ready,
            })
            return int(not ready)
        if args.command == "login-status" or state in {"chatgpt", "unavailable"}:
            _print({"login": state, "chatgpt_oauth": state == "chatgpt"})
            return int(state != "chatgpt")
        # The operator receives OpenAI's one-time device instructions on their terminal.
        # All subsequent credential exchanges and storage belong to the official CLI.
        return subprocess.run([*codex_argv(provider="openai"), "login", "--device-auth"], env=env).returncode


def _local_profiles():
    document = host_policy.p0_policy()[0]
    routes = document["p0_role_profiles"]
    seat_rules = document.get("p0_seat_rules") or {}
    state_dir = profiles.active_state_dir()
    test = profiles._testing(None)
    all_providers = sorted(
        {route["provider"] for route in routes.values()}
        | {rule["provider"] for rule in seat_rules.values()}
    )
    configs_by_pool = {}
    providers = {}
    for name in all_providers:
        pool_id = pools.pool_for_provider(name)
        if pool_id not in configs_by_pool:
            configs_by_pool[pool_id] = pools.pool_codex_config(
                pool_id, state_dir=state_dir, test_mode=test
            )
        try:
            profiles.provider_endpoint(name, configs_by_pool[pool_id], test_mode=test)
            providers[name] = {"configured": True, "wire_api": "responses", "pool_id": pool_id}
        except ValueError as exc:
            providers[name] = {"configured": False, "error": str(exc), "pool_id": pool_id}
    oauth_cfg = configs_by_pool.get(pools.OAUTH_POOL)
    if oauth_cfg is None:
        oauth_cfg = profiles.codex_config()
    custom_ids = sorted(
        (set().union(*(set(cfg.get("model_providers", {})) for cfg in configs_by_pool.values()))
         | set(oauth_cfg.get("model_providers", {})))
        - {"openai"}
    )
    result = {
        "roles": routes,
        "providers": providers,
        "configured": all(p["configured"] for p in providers.values()),
        "custom_provider_ids": custom_ids,
        "inference": "not_run",
        "mode": "local_configuration",
    }
    brain_mode = profiles.active_brain_mode() or document.get("p0_brain_mode")
    if brain_mode is not None:
        result["brain_mode"] = brain_mode
    if seat_rules:
        result["seat_rules"] = seat_rules
    if document.get("p0_provider_pools"):
        result["pools"] = document["p0_provider_pools"]
    return result


def _saved_profiles(directory, run_id=None):
    from .cli import existing_db
    from .driver import project
    with closing(existing_db(directory.expanduser().resolve(), readonly=True)) as conn:
        run = project(conn, run_id)
        if run is None:
            raise ValueError("There is no GX project in this state directory")
        document, _ = host_policy.current_for_run(run)
        host = json.loads(run["host_json"] or "{}").get("policy_selection", {})
        roots = []
        for record in conn.execute("SELECT * FROM p0_roots WHERE run_id=? ORDER BY rowid", (run["run_id"],)):
            row = dict(record)
            entry = {
                "role": row["role"],
                "task_id": row["task_id"],
                "attempt": row["attempt"],
                "thread_id": row["thread_id"],
                "requested": {
                    "provider": row.get("provider") or host.get("model_provider"),
                    "model": row["model"],
                    "effort": row["effort"],
                },
                "gx_tools": json.loads(row.get("tool_names_json") or "null"),
                "codex_effective": json.loads(row.get("effective_profile_json") or "null"),
            }
            if row.get("pool_id") is not None:
                entry["pool_id"] = row["pool_id"]
            if row.get("seat_category") is not None:
                entry["seat_category"] = row["seat_category"]
            roots.append(entry)
        result = {
            "mode": "saved_project",
            "run_id": run["run_id"],
            "default_provider": host.get("model_provider"),
            "roles": document.get("p0_role_profiles"),
            "roots": roots,
        }
        brain_mode = document.get("p0_brain_mode") or host.get("brain_mode")
        if brain_mode is not None:
            result["brain_mode"] = brain_mode
        if document.get("p0_seat_rules"):
            result["seat_rules"] = document["p0_seat_rules"]
        return result


def _smoke(client, cwd, provider, model, effort="xhigh"):
    opened = client.request("thread/start", {
        "cwd": cwd, "model": model, "modelProvider": provider, "ephemeral": True,
        "approvalPolicy": "never", "sandbox": "read-only",
        "baseInstructions": "Follow the user request concisely.", "developerInstructions": "Use no tools.",
        "config": {"model_reasoning_effort": effort, "features.goals": False},
    })
    thread_id = opened["thread"]["id"]
    result = {"thread_id": thread_id, "model": opened["model"], "provider": opened["modelProvider"],
              "effort": opened["reasoningEffort"], "requested": {"model":model, "provider":provider, "effort":effort},
              "matched": False}
    if (result["model"], result["provider"], result["effort"]) != (model, provider, effort):
        result["error"] = "Thread configuration differs from the requested model/provider/effort."
        return result
    started = client.request("turn/start", {"threadId": thread_id, "effort": effort, "input": [
        {"type": "text", "text": "Reply with exactly GX_P0_OAUTH_OK. Use no tools."}]})
    turn_id = result["turn_id"] = started["turn"]["id"]
    final_text = []

    def completed(event):
        message = event.message
        method, params = message.get("method"), message.get("params", {})
        if params.get("threadId") != thread_id:
            return False
        if method == "thread/tokenUsage/updated" and params.get("turnId") == turn_id:
            result["tokens"] = params["tokenUsage"]["last"]
        if method == "item/completed" and params.get("turnId") == turn_id:
            item = params["item"]
            if item.get("type") == "agentMessage":
                final_text.append(item["text"].strip())
        if method == "turn/completed" and params["turn"]["id"] == turn_id:
            result["status"] = params["turn"]["status"]
            return True
        return False

    try:
        client.run_until(completed, timeout=120)
    except (AppServerDisconnected, AppServerTimeout) as exc:
        result.update(status="unknown", error=type(exc).__name__)
        return result
    result["matched"] = result.get("status") == "completed" and final_text[-1:] == ["GX_P0_OAUTH_OK"]
    return result


def _doctor(args):
    with profiles.selection_scope(
        brain_mode=getattr(args, "brain_mode", None),
        model_profile=getattr(args, "model_profile", None),
        state_dir=getattr(args, "state", None),
    ):
        local = _local_profiles()
        routes = local["roles"]
        seat_rules = local.get("seat_rules") or {}
        role = getattr(args, "role", None)
        if role and role not in routes:
            raise ValueError("Unknown GX model-profile role")
        selected = (
            routes[role]
            if role
            else {**routes["main"], "effort": profiles.effort_for("smoke", provider=routes["main"]["provider"])}
        )
        provider, model = selected["provider"], selected["model"]
        check = [selected] if role else [*routes.values(), *seat_rules.values()]
        if args.smoke:
            check.append(selected)
        providers = sorted({r["provider"] for r in check})
        if any(not local["providers"][name]["configured"] for name in providers):
            _print({**local, "ready": False})
            return 1
        env = clash_env(native_http=True)
        version = _version(env)
        brain_mode = local.get("brain_mode")
        report = {
            "codex_version": version,
            "expected_version": CODEX_VERSION,
            "provider": provider,
            "model": model,
            "http_proxy": env.get("HTTP_PROXY"),
            "socks_proxy": env.get("ALL_PROXY"),
            "no_proxy": env["NO_PROXY"],
        }
        if brain_mode is not None:
            report["brain_mode"] = brain_mode
        if version != CODEX_VERSION:
            _print({**report, "ready": False, "error": f"Install the bundled codex-cli {CODEX_VERSION} in this release."})
            return 1
        state_dir = profiles.active_state_dir()
        test = profiles._testing(None)
        providers_by_pool = {}
        for name in providers:
            providers_by_pool.setdefault(pools.pool_for_provider(name), []).append(name)
        primary_pool = pools.pool_for_provider(provider)
        catalogs = {}
        pool_reports = {}
        pool_inferences = {}
        missing = []
        with tempfile.TemporaryDirectory(prefix="gx-p0-doctor-") as cwd:
            for pool_id in sorted(providers_by_pool):
                pool_providers = providers_by_pool[pool_id]
                pool_primary = provider if provider in pool_providers else pool_providers[0]
                pool_check = [r for r in check if r["provider"] in pool_providers]
                pool_model = model if provider in pool_providers else pool_check[0]["model"]
                pool_env_vars = pools.pool_env(
                    pool_id, env, state_dir=state_dir, test_mode=test, model=pool_model
                )
                pool_entry = {
                    "pool_id": pool_id,
                    "provider": pool_primary,
                    "providers": pool_providers,
                    "codex_home": str(pool_env_vars.get("CODEX_HOME") or ""),
                }
                with AppServerClient(
                    app_server_argv(provider=pool_primary), cwd=cwd, env=pool_env_vars, default_timeout=45
                ) as client:
                    client.request("initialize", {"clientInfo": {"name": "gx_p0_doctor", "version": "1"},
                                                  "capabilities": {"experimentalApi": True}})
                    client.notify("initialized")
                    if pool_id == pools.OAUTH_POOL and "openai" in pool_providers:
                        account = client.request("account/read", {"refreshToken": False}).get("account")
                        account_type = (account or {}).get("type")
                        report["account_type"] = account_type
                        pool_entry["account_type"] = account_type
                        if account_type != "chatgpt":
                            pool_entry["ready"] = False
                            pool_reports[pool_id] = pool_entry
                            _print({**report, "pools": pool_reports, "ready": False,
                                    "error": "Run gx-p0 login to sign in with ChatGPT."})
                            return 1
                    if any(name != "openai" for name in pool_providers):
                        effective = client.request("config/read", {"cwd": cwd, "includeLayers": False})["config"]
                        for name in pool_providers:
                            profiles.provider_endpoint(name, effective, test_mode=test, environ=pool_env_vars)
                    for name in pool_providers:
                        catalogs[name] = profiles.model_catalog(client, name)
                    pool_entry["models"] = catalogs[pool_primary]
                    pool_missing = [
                        dict(provider=p, model=m, effort=e)
                        for p, m, e in sorted({
                            (r["provider"], r["model"], r["effort"])
                            for r in pool_check
                            if r["effort"] not in catalogs[r["provider"]].get(r["model"], ())
                        })
                    ]
                    if pool_missing:
                        pool_entry["ready"] = False
                        pool_entry["missing_efforts"] = pool_missing
                        missing.extend(pool_missing)
                    elif args.smoke:
                        if pool_id == primary_pool:
                            smoke_provider, smoke_model, smoke_effort = provider, model, selected["effort"]
                        else:
                            smoke_provider = pool_primary
                            smoke_model = pool_check[0]["model"]
                            smoke_effort = profiles.effort_for("smoke", provider=smoke_provider)
                            if smoke_effort not in catalogs[smoke_provider].get(smoke_model, ()):
                                smoke_effort = pool_check[0]["effort"]
                        inference = _smoke(client, cwd, smoke_provider, smoke_model, smoke_effort)
                        pool_inferences[pool_id] = inference
                        pool_entry["inference"] = inference
                        pool_entry["ready"] = bool(inference.get("matched"))
                    else:
                        pool_entry["ready"] = True
                pool_reports[pool_id] = pool_entry
        report.update(
            models=catalogs.get(provider, {}),
            required_efforts=sorted({r["effort"] for r in check}),
            roles={role: routes[role]} if role else routes,
            pools=pool_reports,
        )
        if seat_rules and not role:
            report["seat_rules"] = seat_rules
        if missing:
            _print({**report, "ready": False, "missing_efforts": missing})
            return 1
        if args.smoke:
            report["inference"] = pool_inferences[primary_pool]
            if len(pool_inferences) > 1:
                report["pool_inferences"] = pool_inferences
            report["ready"] = all(inf.get("matched", False) for inf in pool_inferences.values())
        else:
            report["ready"] = all(entry.get("ready", False) for entry in pool_reports.values())
        report["validation"] = "inference" if args.smoke else "account_and_model_catalog"
        _print(report)
        return int(not report["ready"])


def _run(args):
    try:
        with profiles.selection_scope(
            brain_mode=getattr(args, "brain_mode", None),
            model_profile=getattr(args, "model_profile", None),
            state_dir=getattr(args, "state", None),
        ):
            if args.command == "profiles":
                if getattr(args, "state", None) is not None:
                    _print(_saved_profiles(args.state, getattr(args, "run_id", None)))
                    return 0
                report = _local_profiles()
                _print(report)
                return int(not report["configured"])
            return _doctor(args) if args.command == "doctor" else _login(args)
    except (ConnectionError, ValueError) as exc:
        _print({"ready": False, "error": str(exc)})
    except FileNotFoundError:
        _print({"ready": False, "error": f"Bundled codex-cli {CODEX_VERSION} is missing from this release."})
    except AppServerResponseError as exc:
        _print({"ready": False, "error": "Codex RPC failed", "rpc_code": exc.code})
    except (AppServerError, OSError, subprocess.TimeoutExpired) as exc:
        _print({"ready": False, "error": type(exc).__name__})
    return 1


def add_commands(subparsers):
    commands = {
        "login": "Use the existing ChatGPT login or start official device authorization",
        "login-status": "Show the local Codex login mode",
        "doctor": "Check Clash, Codex version, account type and the current model catalog",
        "profiles": "Show local provider configuration and role selections without starting Codex",
    }
    for name, help_text in commands.items():
        parser = subparsers.add_parser(name, help=help_text)
        parser.set_defaults(command=name, deployment_handler=_run)
        if name in ("login-status", "doctor", "profiles"):
            parser.add_argument("--brain-mode", choices=profiles.BRAIN_MODES, default=None,
                                help="Select brain pool mode (oauth, kimi, or mode-a)")
            parser.add_argument("--model-profile", type=Path, default=None,
                                help="Optional JSON model profile override")
        if name == "profiles":
            parser.add_argument("--run-id", help="Select a saved workflow run")
            parser.add_argument("--state", type=Path, help="Read pinned and observed profiles from a saved project")
        if name == "doctor":
            parser.add_argument("--role", help="Check one GX role's selected provider, model and effort")
            parser.add_argument("--smoke", action="store_true", help="Send one short inference request")
