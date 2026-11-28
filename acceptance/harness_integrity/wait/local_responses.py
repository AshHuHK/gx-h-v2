"""Credential-free localhost Responses transport for the instrument wait acceptance."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from threading import Lock, Thread

from gx_core.p0.profiles import clash_env
from gx_core.resource_profile import child_resource_environment


def environment(work, peer, binary):
    url = f"http://127.0.0.1:{peer.server_port}"
    home = work / "codex"
    home.mkdir()
    (home / "config.toml").write_text(f'''model_provider = "gx_loopback"
chatgpt_base_url = "{url}"
openai_base_url = "{url}/v1"
check_for_update_on_startup = false
[model_providers.gx_loopback]
name = "GX local gauge fixture"
base_url = "{url}/v1"
wire_api = "responses"
requires_openai_auth = false
request_max_retries = 0
stream_max_retries = 0
[features]
respect_system_proxy = true
system_proxy_fallback = false
[analytics]
enabled = false
[feedback]
enabled = false
''')
    env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "LD_LIBRARY_PATH") if k in os.environ}
    env.update(child_resource_environment())
    env.update({k: v for k, v in clash_env().items() if k.lower() in
                ("http_proxy", "https_proxy", "all_proxy", "no_proxy")})
    return dict(env, CODEX_HOME=str(home), HOME=str(work), GX_P0_CODEX=binary, GX_P0_TEST="1",
                GX_P0_TEST_PROVIDER="gx_loopback", PYTHONDONTWRITEBYTECODE="1", CODEX_APP_SERVER_CHATGPT_BASE_URL=url)


def tool_call(body, name, args, ident):
    # The official host can send dynamic tools directly or as a Responses Lite input.
    specs = list(body.get("tools", []))
    for item in body["input"]:
        if item.get("type") == "additional_tools":
            specs.extend(item["tools"])
    entry = {"type": "function_call", "name": name, "arguments": json.dumps(args), "call_id": ident}
    for spec in specs:
        if spec.get("type") == "namespace":
            if any(leaf.get("name") == name for leaf in spec["tools"]):
                return {**entry, "namespace": spec["name"]}
        elif spec.get("name") == name:
            return entry
    raise ValueError(f"The App Server did not offer {name}")


@contextmanager
def responses(action):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.path != "/v1/responses":
                self.send_error(404)
                return
            with self.server.lock:
                ident = f"gauge-{len(self.server.rows) + 1}"
                row = {"id": ident}
                self.server.rows.append(row)
            try:
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                item, details = action(request, ident)
            except Exception as error:
                row["error"] = str(error)
                self.send_error(400, "Unexpected gauge fixture input")
                return
            row.update(details)
            usage = {"input_tokens": 30, "output_tokens": 5, "total_tokens": 35}
            events = [{"type": "response.created", "response": {"id": ident}},
                      {"type": "response.output_item.done", "item": item},
                      {"type": "response.completed", "response": {"id": ident, "usage": usage}}]
            raw = "".join("data: " + json.dumps(event) + "\n\n" for event in events).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.rows = []
        server.lock = Lock()
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()
