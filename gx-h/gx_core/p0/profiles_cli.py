"""Read the scientific role profiles selected for the deployment or saved Run."""
from contextlib import closing
import json
from pathlib import Path

from ..hostobs import host_policy
from . import pools, profiles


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
    oauth_cfg = configs_by_pool.get(pools.OAUTH_POOL) or profiles.codex_config()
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
            roots.append({
                "role": row["role"],
                "task_id": row["task_id"],
                "attempt": row["attempt"],
                "thread_id": row["thread_id"],
                "pool_id": row.get("pool_id"),
                "seat_category": row.get("seat_category"),
                "requested": {
                    "provider": row.get("provider") or host.get("model_provider"),
                    "model": row["model"],
                    "effort": row["effort"],
                },
                "gx_tools": json.loads(row.get("tool_names_json") or "null"),
                "codex_effective": json.loads(row.get("effective_profile_json") or "null"),
            })
        return {
            "mode": "saved_project",
            "run_id": run["run_id"],
            "brain_mode": host.get("brain_mode") or document.get("p0_brain_mode"),
            "default_provider": host.get("model_provider"),
            "roles": document.get("p0_role_profiles"),
            "roots": roots,
        }


def _show(args):
    with profiles.selection_scope(
        brain_mode=getattr(args, "brain_mode", None),
        model_profile=getattr(args, "model_profile", None),
        state_dir=getattr(args, "state", None),
    ):
        if args.state is not None:
            report = _saved_profiles(args.state, args.run_id)
        else:
            report = _local_profiles()
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
        return int(not report.get("configured", True))


def add_command(subparsers):
    parser = subparsers.add_parser("profiles", help="Show the model and tools selected for each GX role")
    parser.add_argument("--run-id", help="Select a saved Run")
    parser.add_argument("--state", type=Path, help="Read the profiles saved in this workspace")
    parser.add_argument("--brain-mode", choices=profiles.BRAIN_MODES, default=None,
                        help="Select brain pool mode (oauth, kimi, or mode-a)")
    parser.add_argument("--model-profile", type=Path, default=None,
                        help="Optional JSON model profile override")
    parser.set_defaults(deployment_handler=_show)
