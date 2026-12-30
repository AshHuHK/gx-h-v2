"""Minimal pure-stdlib MCP stdio server exposing GX v3's 7 tools to Codex OAuth / Kimi / any MCP brain (zero p0, zero bio imports)."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any, Mapping

from .evidence import scan_all_events
from .session import CLASH_HTTP_PROXY, CLASH_SOCKS_PROXY, ResearchSession


def _find_codex_bin() -> str | None:
    if os.environ.get("GX_CODEX_BIN") and os.access(os.environ["GX_CODEX_BIN"], os.X_OK):
        return os.environ["GX_CODEX_BIN"]
    cand = Path(__file__).resolve().parents[4] / "ash_proj" / ".npm-global" / "bin" / "codex"
    if cand.is_file() and os.access(str(cand), os.X_OK):
        return str(cand)
    return shutil.which("codex")


def make_codex_child_runner(
    *,
    workspace: Path,
    run_id: str,
    model: str = "gpt-6.3-astra",
    effort: str = "max",
    codex_home: Path | None = None,
) -> Any:
    """Spawn a real Codex child seat connected to GX v3's MCP server (with isolated CWD/tools for blind=True!)."""
    codex_bin = _find_codex_bin()
    py_exe = sys.executable
    hroot = Path(__file__).resolve().parents[2]
    py_path = f"{hroot.parent}:{hroot}"

    def _run_child(child_seat_id: str, question: str, info: dict[str, Any]) -> dict[str, Any]:
        if not codex_bin:
            return {"status": "codex_unavailable", "seat_id": child_seat_id}
        blind = bool(info.get("blind", False))
        refs = list(info.get("refs") or ())
        if blind and info.get("sandbox"):
            cwd = Path(info["sandbox"]["bundle_dir"])
            prompt = (
                f"You are an independent BLIND reviewer seat (`{child_seat_id}`). "
                f"Use ONLY the `gx_v3` MCP tools (`gx_exec`, `gx_find`, `gx_send`) to inspect the files in "
                f"$GX_BLIND_BUNDLE ({info['sandbox']['bundle_files']}), write any review artifacts into $GX_BLIND_OUT, "
                f"and send your honest evaluation back to 'lead' via `gx_send(to='lead', text=...)`.\n\n"
                f"Review question:\n{question}"
            )
            sandbox_flags = ["--sandbox", "read-only"]
        else:
            cwd = (workspace / "work").resolve()
            prompt = (
                f"You are delegated research subagent `{child_seat_id}` in GX v3. "
                f"Use the `gx_v3` MCP tools to complete the delegated scientific task and report findings back to 'lead' via `gx_send(to='lead', text=..., refs=...)`.\n"
                f"Attached refs: {refs}\n\nTask:\n{question}"
            )
            sandbox_flags = ["--dangerously-bypass-approvals-and-sandbox"]

        mcp_args = [
            "-B", "-m", "gx_core.v3.mcp_server",
            "--workspace", str(workspace.resolve()),
            "--run-id", run_id,
            "--seat-id", child_seat_id,
            "--model", model,
            "--effort", effort,
        ]
        if codex_home:
            mcp_args.extend(["--codex-home", str(codex_home)])
        env = {
            **os.environ,
            "PYTHONDONTWRITEBYTECODE": "1",
            "HTTP_PROXY": os.environ.get("HTTP_PROXY") or CLASH_HTTP_PROXY,
            "HTTPS_PROXY": os.environ.get("HTTPS_PROXY") or CLASH_HTTP_PROXY,
            "ALL_PROXY": os.environ.get("ALL_PROXY") or CLASH_SOCKS_PROXY,
            "NO_PROXY": "localhost,127.0.0.1,::1",
        }
        if codex_home:
            env["CODEX_HOME"] = str(codex_home)
        cmd = [
            codex_bin, "-a", "never", "exec", "--ephemeral", "--skip-git-repo-check", *sandbox_flags,
            "-m", model,
            "-c", f'model_reasoning_effort="{effort}"',
            "-c", f"mcp_servers.gx_v3.command={json.dumps(py_exe)}",
            "-c", f"mcp_servers.gx_v3.args={json.dumps(mcp_args)}",
            "-c", f"mcp_servers.gx_v3.env.PYTHONPATH={json.dumps(py_path)}",
            "-c", 'mcp_servers.gx_v3.env.PYTHONDONTWRITEBYTECODE="1"',
            "-c", 'mcp_servers.gx_v3.default_tools_approval_mode="approve"',
            "-C", str(cwd),
            "-",
        ]
        proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, env=env, timeout=1800)
        return {
            "seat_id": child_seat_id,
            "blind": blind,
            "returncode": proc.returncode,
            "output_tail": (proc.stdout or "")[-4000:],
            "stderr_tail": (proc.stderr or "")[-1000:] if proc.returncode != 0 else "",
        }

    return _run_child


class GXv3MCPServer:
    """JSON-RPC 2.0 MCP stdio server over a GX v3 ResearchSession."""

    def __init__(self, session: ResearchSession, *, seat_id: str = "lead", issue: str = "default") -> None:
        self.session = session
        self.seat_id = seat_id
        self.issue = issue
        self._delivered_eids: set[int] = set()

    def _drain_notifications(self) -> list[str]:
        seat = self.session._seat(self.seat_id)
        blind = bool(seat["blind"])
        if not blind:
            try:
                self.session.engine.reconcile(run_id=self.session.run_id)
            except Exception:
                pass
        notes: list[str] = []
        new_eids: list[int] = []
        for ev in scan_all_events(self.session.store, self.session.run_id):
            eid = int(ev["event_id"])
            if eid in self._delivered_eids:
                continue
            k, p = ev["kind"], ev["payload"]
            if k == "message.sent" and p.get("to") in (self.seat_id, "all") and p.get("from") != self.seat_id:
                notes.append(f"[Inbox from {p.get('from')}]: {p.get('text')} (refs={p.get('refs') or []})")
                new_eids.append(eid)
            elif not blind and k == "job.terminal" and self.seat_id == "lead":
                notes.append(f"[Job finished]: job_id={p.get('job_id')} status={p.get('status')} verdict={p.get('scientific_verdict')}")
                new_eids.append(eid)
        self._delivered_eids.update(new_eids)
        if new_eids:
            new_set = set(new_eids)
            for ob in self.session.store.pending_outbox(self.session.run_id):
                if int(ob["event_id"]) in new_set:
                    self.session.store.ack(str(ob["idempotency_key"]))
        return notes

    def handle_request(self, msg: Mapping[str, Any]) -> dict[str, Any] | None:
        method = str(msg.get("method") or "")
        req_id = msg.get("id")
        params = msg.get("params") if isinstance(msg.get("params"), Mapping) else {}

        if req_id is None and method.startswith("notifications/"):
            return None
        if method == "initialize":
            proto = str(params.get("protocolVersion") or "2024-11-05")
            return {
                "jsonrpc": "2.0", "id": req_id,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "gx-v3", "version": "3.0.0"},
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            tools = [
                {"name": t["name"], "description": t.get("description", ""), "inputSchema": t["inputSchema"]}
                for t in self.session.tool_schemas(seat_id=self.seat_id)
            ]
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}
        if method == "tools/call":
            tname = str(params.get("name") or "")
            targs = params.get("arguments") if isinstance(params.get("arguments"), Mapping) else {}
            try:
                res = self.session.dispatch(tname, targs, seat_id=self.seat_id, issue=self.issue)
                notes = self._drain_notifications()
                if notes:
                    res = {**res, "_gx_notifications": notes}
                return {
                    "jsonrpc": "2.0", "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
                        "isError": False,
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0", "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)}],
                        "isError": True,
                    },
                }
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}

    def serve_stdio(self) -> None:
        """Serve MCP JSON-RPC 2.0 on stdin/stdout (supports both newline-delimited JSON and Content-Length framing)."""
        inp = sys.stdin.buffer
        out = sys.stdout.buffer
        while True:
            line = inp.readline()
            if not line:
                break
            stripped = line.strip()
            if not stripped:
                continue
            framed = False
            if stripped.lower().startswith(b"content-length:"):
                framed = True
                length = int(stripped.split(b":", 1)[1].strip())
                while True:
                    hdr = inp.readline()
                    if not hdr or hdr in (b"\r\n", b"\n"):
                        break
                raw = inp.read(length)
            else:
                raw = stripped
            try:
                req = json.loads(raw.decode("utf-8"))
            except Exception:
                continue
            resp = self.handle_request(req)
            if resp is None:
                continue
            body = json.dumps(resp, ensure_ascii=False).encode("utf-8")
            if framed:
                out.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
            else:
                out.write(body + b"\n")
            out.flush()


def main(argv: list[str] | None = None) -> int:
    from .cli import open_v3_workspace

    ap = argparse.ArgumentParser(prog="gx-v3-mcp", description="GX v3 7-tool MCP stdio server")
    ap.add_argument("--workspace", required=True)
    ap.add_argument("--run-id")
    ap.add_argument("--seat-id", default="lead")
    ap.add_argument("--issue", default="default")
    ap.add_argument("--model", default="gpt-6.3-astra")
    ap.add_argument("--effort", default="max")
    ap.add_argument("--codex-home")
    args = ap.parse_args(argv)

    sess, rid = open_v3_workspace(Path(args.workspace), run_id=args.run_id)
    try:
        sess.set_child_runner(
            make_codex_child_runner(
                workspace=Path(args.workspace).resolve(),
                run_id=rid,
                model=args.model,
                effort=args.effort,
                codex_home=Path(args.codex_home) if args.codex_home else None,
            )
        )
        GXv3MCPServer(sess, seat_id=args.seat_id, issue=args.issue).serve_stdio()
    finally:
        sess.close()
        sess.store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
