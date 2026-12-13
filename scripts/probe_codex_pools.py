"""Isolated Linux App Server compatibility check. No GX service or shared database.

Default: official process + localhost mock Responses. Real accounts require explicit
file arguments. --live-turn is separate because it can consume provider quota.
"""
import argparse
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
from contextlib import contextmanager

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "gx-h"), str(REPO / "acceptance")]
from gx_core.domain import ids
from gx_core.hostobs.app_server_client import AppServerClient
from gx_core.p0 import harness_policy, profiles, pools, v6_native, v621_policy
from native_probe_peer import Peer, DYNAMIC


@contextmanager
def transport(live):
    if live:
        yield None
        return
    peer = Peer()
    worker = threading.Thread(target=peer.serve_forever, daemon=True)
    worker.start()
    try:
        yield peer
    finally:
        peer.shutdown()
        peer.server_close()
        worker.join(5)


def check(condition, field):
    if not condition:
        raise ValueError(field)


def settings(pool, provider, model, cwd, tools):
    cfg = {**v6_native.access_config(), "features.shell_tool": False,
           "features.unified_exec": False, "agents.enabled": False,
           "features.multi_agent": False, "features.multi_agent_v2.enabled": False,
           "features.apps": False, "features.plugins": False, "features.hooks": False,
           "web_search": "disabled", "model_reasoning_effort": "max"}
    return {"modelProvider": provider, "model": model, "cwd": str(cwd),
            "approvalPolicy": "never", "sandbox": "read-only", "environments": [],
            "developerInstructions": "Call the identity tool exactly once and respond with its result only.",
            "experimentalRawEvents": True, "dynamicTools": pools.normalize_dynamic_tools_for_pool(tools, pool),
            "config": cfg}


def install_oauth_snapshot(source, home):
    # Split out access to the currently authorized session. This short-lived copy
    # has no refresh token, so the deployed client's token cannot be rotated.
    auth = json.loads(source.read_text())
    auth["tokens"]["refresh_token"] = ""
    auth.pop("OPENAI_API_KEY", None)
    (home / "auth.json").write_text(json.dumps(auth))


def dual(args, result, root):
    """Reach GX's actual Mode A connection path, without a model call or science job."""
    from contextlib import closing
    from unittest.mock import patch
    from gx_core.hostobs import host_policy
    from gx_core.p0 import schema
    from gx_core.p0.roots import Roots
    from gx_core.persistence import records, store

    env = {k: v for k, v in profiles.clash_env(native_http=True).items() if k.lower() in
           ("path", "http_proxy", "https_proxy", "all_proxy", "no_proxy", "lang")}
    oauth = root / "oauth"
    oauth.mkdir()
    install_oauth_snapshot(args.oauth_auth, oauth)
    (oauth / "config.toml").write_text("check_for_update_on_startup = false\n[analytics]\nenabled = false\n"
                                      "[features]\nrespect_system_proxy = true\nsystem_proxy_fallback = false\n")
    env.update(HOME=str(root), GX_P0_OAUTH_CODEX_HOME=str(oauth), GX_P0_KIMI_CODEX_HOME=str(root / "kimi"),
               XDG_CACHE_HOME=str(root / ".cache"), GX_KIMI_BASE_URL="https://api.kimi.com/coding/v1",
               KIMI_API_KEY="".join(args.kimi_key.read_text().split()))
    threads = root / "threads"
    threads.mkdir()
    with patch.dict(os.environ, env, clear=True), profiles.selection_scope(
            brain_mode="mode-a", state_dir=root, inherit=False), closing(store.open_store(root / "local.db")) as db:
        schema.install(db)
        result["stage"] = "policy"
        doc, digest, host = host_policy.p0_host()
        run_id = records.create_run(db, objective="Connection health check", actor="test", project_ref="isolated",
                                    agent_policy=doc, host=host, pins={"agent_policy_sha256": digest})
        result["stage"] = "roots"
        with Roots(db, run_id=run_id, cwd=threads, env=env) as roots:
            check(set(roots.clients) == {"oauth", "kimi"}, "missing pool")
            check(len(set(roots._pool_homes.values())) == 2, "overlapping homes")
            check(len({c.transport.process.pid for c in roots.clients.values()}) == 2, "shared process")
            result["pools"] = sorted(roots.clients)
            result["catalog_checked"] = doc["p0_check_catalog"]
            result["separate_homes"] = True
            result["separate_processes"] = True
            result["version"] = host["policy_selection"]["host_version"]
            result["jobs"] = db.execute("select count(*) from jobs").fetchone()[0]
            check(result["jobs"] == 0, "unexpected job")
        result["stage"] = "ok"



def run(pool, args, result, tmp, peer):
    live = peer is None
    proxy = profiles.clash_env(native_http=True)
    env = {k: v for k, v in proxy.items() if k.lower() in
           ("path", "http_proxy", "https_proxy", "all_proxy", "no_proxy", "lang")}
    for key in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
        check(env[key] == "http://127.0.0.1:7890", "proxy")
    check(set(env["NO_PROXY"].split(",")) <= {"localhost", "127.0.0.1", "::1"}, "proxy")
    env.update(HOME=str(tmp), GX_P0_OAUTH_CODEX_HOME=str(tmp / "oauth"),
               GX_P0_KIMI_CODEX_HOME=str(tmp / "kimi"), XDG_CACHE_HOME=str(tmp / ".cache"))
    cwd = tmp / "work"
    cwd.mkdir()
    if not live:
        endpoint = f"http://127.0.0.1:{peer.server_port}"
        env.update(CODEX_APP_SERVER_CHATGPT_BASE_URL=endpoint)
    provider = "kimi" if pool == "kimi" else ("openai" if live else "gx_local")
    if pool == "kimi":
        key = "".join(args.kimi_key.read_text().split()) if live else "local-fixture"
        check(bool(key), "missing API key")
        env.update(GX_KIMI_BASE_URL="https://api.kimi.com/coding/v1" if live else endpoint + "/v1",
                   KIMI_API_KEY=key)
        model = pools.normalize_kimi_model("kimi-k3.1-pro", base_url="https://api.kimi.com/coding/v1")
    else:
        model = profiles.DEFAULT_MODEL
    env = pools.pool_env(pool, env, model=model, test_mode=not live)
    home = Path(env["CODEX_HOME"])
    if pool == "oauth":
        config = ("check_for_update_on_startup = false\n[analytics]\nenabled = false\n"
                  "[features]\nrespect_system_proxy = true\nsystem_proxy_fallback = false\n")
        if live:
            install_oauth_snapshot(args.oauth_auth, home)
        else:
            config += (f'[model_providers.gx_local]\nname = "GX local"\nbase_url = "{endpoint}/v1"\n'
                       'wire_api = "responses"\nrequires_openai_auth = false\nsupports_websockets = false\n'
                       'request_max_retries = 0\nstream_max_retries = 0\n')
        (home / "config.toml").write_text(config)
    tools = [{"name": DYNAMIC, "description": "Return a fixed identity for a connectivity check.",
              "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}}]
    arguments = {}
    if args.named:
        # Local transport conformance only. Does not advertise a new GX tool.
        fields = ("role", "ref", "output")
        arguments = {"inputs": [
            {"role": "baseline", "ref": "local:split", "output": "control.json"},
            {"role": "signal", "ref": "local:split", "output": "readings.json"}]}
        item = {"type": "object", "additionalProperties": False, "required": list(fields),
                "properties": {name: {"type": "string"} for name in fields}}
        tools[0]["inputSchema"].update(required=["inputs"], properties={"inputs": {"type": "array", "items": item}})
        peer.dynamic_arguments = arguments
        result["payload"] = "two_named_outputs"
    if args.revision:
        brief = dict(scope="run" if args.revision == "lead" else "module:probe",
                     harness_policy=harness_policy.VERSION, evidence_policy=v621_policy.VERSION,
                     research_evidence_version="gx.research.v6.2b.1", allowed_tools=[v6_native.DECIDE])
        tools = [s for s in v6_native.tool_specs([], brief) if s["name"] == v6_native.DECIDE]
        check(len(tools) == 1, "revision grant")
        arguments = {"decision": {"rationale": "Check both readings.", "ops": [
            dict(op="add_node", node="local:split", capability="instrument-series@1",
                 inputs=[{"role": "readings", "ref": "fixture-series"}], question="Read both channels?"),
            dict(op="add_node", capability="compare-series@1", question="Compare channels?",
                 equivalent_to="fixture-existing-series",
                 inputs=[dict(role="baseline", ref="local:split", output="next.json"),
                         dict(role="signal", ref="local:split", output="mean.json")])]}}
        from gx_core.orchestration.run_mode import ResearchGoal
        tools = v6_native.group_decision_tools(tools, ResearchGoal.decision_tools)
        peer.dynamic_name, peer.dynamic_arguments = v6_native.DECIDE, arguments
        peer.dynamic_namespace = tools[0]["name"]
        result["payload"] = "gx_decide_revision/" + args.revision
    params = settings(pool, provider, model, cwd, tools)
    if args.revision:
        params["developerInstructions"] = "Use gx_decide_revision once for this local transport test."
    result.update(provider=provider, model=model, tool_digest=ids.sha256_of_obj(params["dynamicTools"]))
    callbacks = []
    def callback(frame):
        msg = frame.message
        data = msg.get("params", {})
        if args.revision:
            check(data.get("namespace") == "gx", "decision namespace")
        check(msg["method"] == "item/tool/call" and data.get("tool") == (v6_native.DECIDE if args.revision else DYNAMIC)
              and data.get("threadId") == tid and data.get("arguments") == arguments, "unexpected callback")
        if args.revision:
            first, second = data["arguments"]["decision"]["ops"]
            check("equivalent_to" not in first and second.get("equivalent_to") == "fixture-existing-series",
                  "optional equivalence reference lost or changed")
            result.setdefault("equivalent_to", []).append(second["equivalent_to"])
        callbacks.append(data.get("callId"))
        return {"success": True, "contentItems": [{"type": "inputText", "text": "GX_NATIVE_OK"}]}

    for attempt in range(2):
        result["stage"] = "initialize" if not attempt else "restart"
        client = AppServerClient(profiles.app_server_argv(test_mode=False, provider=provider), cwd=str(cwd),
                                 env=env, on_server_request=callback, default_timeout=35).start()
        try:
            rpc = client.request
            init = rpc("initialize", {"clientInfo": {"name": "gx_p0", "version": "1"},
                                       "capabilities": {"experimentalApi": True}})
            version = init["userAgent"].partition(" (")[0].rsplit("/", 1)[-1]
            check(version == profiles.CODEX_VERSION, "version")
            client.notify("initialized", {})
            result["version"] = version
            if pool == "oauth" and live:
                result["stage"] = "account"
                account = rpc("account/read", {"refreshToken": False}).get("account") or {}
                check(account.get("type") == "chatgpt", "OAuth not recognized")
                result["account_type"] = "chatgpt"
            result["stage"] = "provider"
            cfg = rpc("config/read", {"cwd": str(cwd), "includeLayers": False})["config"]
            url = profiles.provider_endpoint(provider, cfg, test_mode=not live, environ=env)
            if provider == "kimi":
                check(url == env["GX_KIMI_BASE_URL"], "Kimi endpoint")
            if not attempt:
                catalog = profiles.model_catalog(client, provider)
                result["advertised_max"] = "max" in catalog.get(model, ())
                if live:
                    profiles.require_catalog_entry(catalog, provider, model, "max")
                result["stage"] = "start"
                started = rpc("thread/start", params)
                tid = started["thread"]["id"]
            else:
                result["stage"] = "resume"
                resumed = {k: v for k, v in params.items()
                           if k not in {"dynamicTools", "experimentalRawEvents", "environments"}}
                started = rpc("thread/resume", {**resumed, "threadId": tid, "excludeTurns": True})
                check(started["thread"]["id"] == tid, "wrong resumed thread")
                # Follow Roots._resume on a cold, settled thread: no override
                # during work, reset idle environments and read back before any turn.
                if started["thread"]["environments"] != []:
                    result["stage"] = "page"
                    turns = rpc("thread/turns/list", {"threadId": tid, "sortDirection": "desc",
                                "itemsView": "notLoaded", "limit": 1})["data"]
                    check(turns and turns[0]["status"] == "completed", "unsettled turn")
                    result["stage"] = "settings"
                    rpc("thread/settings/update", {"threadId": tid, "environments": []})
                    result["stage"] = "verify"
                    verified = rpc("thread/read", {"threadId": tid, "includeTurns": False})["thread"]
                    check(verified["id"] == tid and verified["environments"] == [], "environment reset failed")
                    started["thread"] = verified
                    result["idle_environment_reset"] = True
            check(started["thread"]["cliVersion"] == version and started["thread"]["environments"] == []
                  and started["modelProvider"] == provider and started["model"] == model
                  and started["approvalPolicy"] == "never" and started["sandbox"]["type"] == "readOnly"
                  and started["sandbox"]["networkAccess"] is False
                  and started["reasoningEffort"] == "max", "effective settings")
            result["resumed" if attempt else "started"] = True
            if live and (not args.live_turn or attempt):
                break
            if peer:
                peer.scenario("dynamic")
                peer.dynamic_specs = []
            result["stage"] = "turn"
            turn = rpc("turn/start", {"threadId": tid, "input": [
                {"type": "text", "text": ("Verify the two channels." if args.revision else
                 "Call gx_probe_identity once with {} and return its value.")}]})["turn"]["id"]
            def completed(frame):
                p = frame.message.get("params", {})
                return (frame.message.get("method") == "turn/completed" and p.get("threadId") == tid
                        and p.get("turn", {}).get("id") == turn)
            end = client.run_until(completed, timeout=90).message["params"]["turn"]
            if end["status"] != "completed":
                err = end.get("error") or {}
                status = re.search(r"\b(401|403|404|429|5\d\d)\b", str(err))
                if status:
                    result["http_status"] = status.group()
                raise ValueError("turn failed")
            check(len(callbacks) == attempt + 1 and callbacks[-1], "tool call missing or repeated")
            if args.revision:
                check(len(peer.dynamic_specs) == 1, "revision not visible at Responses endpoint")
                dimensions = check_revision_wire(peer.dynamic_specs[0], args.revision)
                result.setdefault("wire", []).append(dimensions)
                result["wire_checks"] = attempt + 1
            result["callbacks"] = len(callbacks)
        finally:
            client.close()
    result["stage"] = "ok"


def check_revision_wire(spec, seat):
    """Assert what the model can see, independently of the fixture's scripted reply."""
    check("add_node.equivalent_to" in spec["description"], "missing equivalence guidance on Responses wire")
    if seat == "lead":
        for signature in ("reopen_intent(", "reinterpretation{segment_id,original_claim,revised_claim,"
                          "original_method,revised_method", "wake_condition{event,subject_ref",
                          "comparison_plan{branch,material_role,method", "convergence{", "pi_questions[]{",
                          "pi_dispositions[]{", "request_diagnostic_help{"):
            check(signature in spec["description"], "missing operation or record fields on Responses wire")
    if spec["name"] == "exec":
        declaration = spec["description"].split(v6_native.DECIDE + "(args:", 1)[1].split("```", 1)[0]
        match = re.search(r"inputs\??: Array<\{([^{}]*)\}>", declaration)
        check(match and all(field in match[1] for field in ("role: string", "ref: string", "output?: string"))
              and '"add_node"' in declaration and "input_ports" not in declaration, "code-mode method declaration")
        check(seat != "lead" or '"open_intent"' in declaration, "code-mode intent declaration")
        check("equivalent_to?: string" in declaration, "code-mode optional equivalence reference")
        return {"format": "code", "declaration_bytes": len(declaration.encode())}
    size = len(json.dumps(spec["parameters"], ensure_ascii=False, separators=(",", ":")).encode())
    check(size < 5000, "revision schema exceeds native compaction budget")
    body = spec["parameters"]["properties"]["decision"]
    variants = body["properties"]["ops"]["items"].get("oneOf", [])
    operations = {name: v for v in variants for op in [v["properties"]["op"]]
                  for name in op.get("enum", [op.get("const")])}
    check("add_node" in operations and (seat != "lead" or "open_intent" in operations), "operation declaration")
    method = operations["add_node"]
    fields = method["properties"]
    check(fields.get("equivalent_to") == {"type": "string"} and "equivalent_to" not in method["required"],
          "missing or required equivalence reference on Responses wire")
    # A small wire payload alone would also pass after stripping descriptions.
    check("Use declared method roles" in fields["inputs"].get("description", ""),
          "missing named input description after native compaction")
    item = fields["inputs"]["items"]
    check(item["type"] == "object" and set(item["properties"]) == {"role", "ref", "output"}
          and set(item["required"]) == {"role", "ref"} and "input_ports" not in fields,
          "incorrect declared inputs on Responses wire")
    return {"format": "function", "parameter_bytes": size, "description_bytes": len(spec["description"].encode())}


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--oauth-auth", type=Path)
    parser.add_argument("--kimi-key", type=Path)
    parser.add_argument("--live-turn", action="store_true")
    parser.add_argument("--dual-preflight", action="store_true")
    parser.add_argument("--named", action="store_true", help="Check nested arguments with the local fixture")
    parser.add_argument("--revision", choices=("lead", "module"), help="Exercise actual GX revision tool on loopback")
    args = parser.parse_args()
    if args.named and args.revision:
        parser.error("Choose one local payload")
    if (args.named or args.revision) and (args.dual_preflight or args.oauth_auth or args.kimi_key or args.live_turn):
        parser.error("--named and --revision are local only")
    if args.dual_preflight:
        if not args.oauth_auth or not args.kimi_key or args.live_turn:
            parser.error("Dual preflight requires both credential paths and no --live-turn")
        result = {"mode": "gx-mode-a", "stage": "setup"}
        try:
            with tempfile.TemporaryDirectory(dir="/dev/shm") as directory:
                dual(args, result, Path(directory))
        except Exception as exc:
            result["error"] = type(exc).__name__
            print(json.dumps(result))
            raise SystemExit(1)
        print(json.dumps(result))
        raise SystemExit(0)
    live = bool(args.oauth_auth or args.kimi_key)
    if not live and args.live_turn:
        parser.error("Provide an explicit provider credential file")
    failed = False
    for pool, path in [("oauth", args.oauth_auth), ("kimi", args.kimi_key)]:
        if live and not path:
            continue
        result = {"pool": pool, "mode": "loopback" if not live else ("live" if args.live_turn else "preflight"),
                  "stage": "setup"}
        try:
            with tempfile.TemporaryDirectory(dir="/dev/shm" if live else None) as directory, transport(live) as peer:
                run(pool, args, result, Path(directory), peer)
        except Exception as exc:
            # Never print server responses, environment, account identifiers or credentials.
            result["error"] = type(exc).__name__
            if hasattr(exc, "code"):
                result["rpc_code"] = exc.code
                body = str(exc).lower()
                result["category"] = [k for k in ("not found", "unknown", "history", "persist", "provider",
                   "not loaded", "rollout", "in progress", "config", "empty", "permission", "invalid",
                   "not supported", "model", "sandbox", "file", "missing", "no such", "policy", "timeout")
                   if k in body]
            if not live:
                import traceback
                traceback.print_exc()
            failed = True
        print(json.dumps(result), flush=True)
    raise SystemExit(int(failed))
