"""Run the installed MacromNex read-only get_protein_info MCP server over stdio using pure stdlib."""
from hashlib import sha256
import json
import os
from pathlib import Path
import socket
import subprocess
import sys


def rpc_read(proc, expected_id):
    while True:
        line = proc.stdout.readline()
        if not line:
            err = proc.stderr.read() if proc.stderr else ""
            raise RuntimeError("UniProt MCP closed stdout unexpectedly: " + err[-600:])
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if msg.get("id") == expected_id:
            return msg


def main():
    mount = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
    accession = sys.argv[2]
    runtime_dir = Path(mount["mcp_runtime"]).resolve(strict=True)
    root_dir = runtime_dir.parent.parent
    reg = json.loads((runtime_dir / "registry.json").read_text(encoding="utf-8"))["servers"]
    service = reg.get("uniprot") or next(s for s in reg.values() if "uniprot" in [a.lower() for a in s.get("aliases") or []])
    repo = root_dir / service["path"]
    script = repo / service["entrypoint"]
    digest = sha256(script.read_bytes()).hexdigest()
    if digest != mount["mcp_script_sha256"]:
        raise ValueError("Deployed UniProt MCP entrypoint differs from the integrated build")
    with socket.create_connection(("127.0.0.1", 7890), timeout=3):
        pass
    env = dict(os.environ)
    proxy = "http://127.0.0.1:7890"
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        env[key] = proxy
    env["NO_PROXY"] = env["no_proxy"] = "localhost,127.0.0.1,::1"
    env["GX_ENFORCE_CLASH"] = "1"
    cmd = [mount["mcp_node"], "--require", str(runtime_dir / "node-runtime" / "proxy.cjs"), str(script)]
    proc = subprocess.Popen(
        cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, cwd=str(repo), env=env,
    )
    try:
        init_req = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                               "clientInfo": {"name": "gx-yeast-evidence", "version": "1.1.0"}}}
        proc.stdin.write(json.dumps(init_req) + "\n")
        proc.stdin.flush()
        init_resp = rpc_read(proc, 1)
        if "error" in init_resp:
            raise RuntimeError(f"MCP initialize failed: {init_resp['error']}")
        server_info = (init_resp.get("result") or {}).get("serverInfo") or {}
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        call_req = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "get_protein_info", "arguments": {"accession": accession, "format": "json"}}}
        proc.stdin.write(json.dumps(call_req) + "\n")
        proc.stdin.flush()
        call_resp = rpc_read(proc, 2)
        if "error" in call_resp:
            raise RuntimeError(f"MCP call failed: {call_resp['error']}")
        result = call_resp.get("result") or {}
        content = result.get("content") or []
        if result.get("isError") or len(content) != 1 or content[0].get("type") != "text":
            raise ValueError("get_protein_info failed: " + str(content)[:450])
        print(json.dumps({"server": server_info, "tool": "get_protein_info",
                          "commit": service["commit"], "deployed_build_sha256": digest, "transport": "stdio",
                          "provider_route": "MacromNex Clash proxy preload via http://127.0.0.1:7890",
                          "arguments": {"accession": accession, "format": "json"},
                          "record": json.loads(content[0]["text"])}))
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    main()
