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

from ..v2.store import open_store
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
        if info.get("background"):
            # Launch detached reaper subprocess so child survives parent MCP server disconnect/restart!
            sub_dir = (workspace.resolve() / "jobs" / "_subagents")
            sub_dir.mkdir(parents=True, exist_ok=True)
            spec_path = sub_dir / f"{child_seat_id}.json"
            spec_doc = {
                "db_path": str((workspace.resolve() / "project.db")),
                "run_id": run_id,
                "seat_id": child_seat_id,
                "parent": str(info.get("parent") or "lead"),
                "issue": str(info.get("issue") or "default"),
                "blind": blind,
                "cmd": cmd,
                "prompt": prompt,
                "codex_home": str(codex_home) if codex_home else None,
                "cleanup_seat_dir": info["sandbox"]["seat_dir"] if (blind and isinstance(info.get("sandbox"), Mapping)) else None,
            }
            spec_path.write_text(json.dumps(spec_doc, ensure_ascii=False), encoding="utf-8")
            reaper_env = {**env, "PYTHONPATH": py_path}
            p_bg = subprocess.Popen(
                [py_exe, "-B", "-m", "gx_core.v3.mcp_server", "--run-child-detached", str(spec_path)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                cwd=str(cwd), env=reaper_env, start_new_session=True,
            )
            return {"seat_id": child_seat_id, "blind": blind, "detached": True, "pid": p_bg.pid}

        proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, env=env, timeout=None)
        return {
            "seat_id": child_seat_id,
            "blind": blind,
            "returncode": proc.returncode,
            "output_tail": (proc.stdout or "")[-4000:],
            "stderr_tail": (proc.stderr or "")[-1000:] if proc.returncode != 0 else "",
        }

    _run_child._supports_detached_bg = True  # type: ignore[attr-defined]
    return _run_child


def _run_detached_child_spec(spec_path: Path) -> int:
    """Detached child reaper: runs Codex child and durably writes subagent.completed + outbox even after MCP disconnect."""
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "HTTP_PROXY": os.environ.get("HTTP_PROXY") or CLASH_HTTP_PROXY,
        "HTTPS_PROXY": os.environ.get("HTTPS_PROXY") or CLASH_HTTP_PROXY,
        "ALL_PROXY": os.environ.get("ALL_PROXY") or CLASH_SOCKS_PROXY,
        "NO_PROXY": "localhost,127.0.0.1,::1",
    }
    if spec.get("codex_home"):
        env["CODEX_HOME"] = str(spec["codex_home"])
    rc: int | None = None
    out_tail = ""
    err_tail = ""
    err_msg: str | None = None
    try:
        proc = subprocess.run(list(spec["cmd"]), input=str(spec["prompt"]), capture_output=True, text=True, env=env, timeout=None)
        rc = int(proc.returncode)
        out_tail = (proc.stdout or "")[-2000:]
        err_tail = (proc.stderr or "")[-1000:] if rc != 0 else ""
    except Exception as exc:
        err_msg = f"{type(exc).__name__}: {exc}"
    ok = (err_msg is None) and (rc == 0)
    payload_c = {
        "issue": str(spec.get("issue") or "default"),
        "seat_id": str(spec["seat_id"]),
        "parent": str(spec.get("parent") or "lead"),
        "blind": bool(spec.get("blind", False)),
        "status": "OK" if ok else "FAILED",
        "returncode": rc,
        "output_tail": out_tail,
        "stderr_tail": err_tail,
        "error": err_msg,
    }
    with open_store(Path(spec["db_path"])) as bg_store:
        with bg_store.tx():
            ceid = bg_store.append(str(spec["run_id"]), "subagent.completed", str(spec["seat_id"]), payload_c, subject_id=str(spec["seat_id"]))
            bg_store.enqueue_outbox(f"subagent.completed:{spec['run_id']}:{spec['seat_id']}:{ceid}", ceid)
    if spec.get("cleanup_seat_dir"):
        shutil.rmtree(str(spec["cleanup_seat_dir"]), ignore_errors=True)
    return 0


class GXv3MCPServer:
    """JSON-RPC 2.0 MCP stdio server over a GX v3 ResearchSession."""

    def __init__(self, session: ResearchSession, *, seat_id: str = "lead", issue: str = "default") -> None:
        self.session = session
        self.seat_id = seat_id
        self.issue = issue
        self._delivered_eids: set[int] = set()
        self._pending_ack_keys: list[str] = []

    def _collect_notifications(self) -> tuple[list[str], list[str], list[int]]:
        seat = self.session._seat(self.seat_id)
        blind = bool(seat["blind"])
        if not blind:
            try:
                self.session.engine.reconcile(run_id=self.session.run_id)
            except Exception:
                pass
        notes: list[str] = []
        ack_keys: list[str] = []
        eids: list[int] = []
        # Read durable unacknowledged outbox rows so MCP server restarts NEVER redeliver acknowledged notifications!
        for ob in self.session.store.pending_outbox(self.session.run_id):
            eid = int(ob["event_id"])
            if eid in self._delivered_eids:
                continue
            k, p, okey = ob["kind"], ob["payload"], str(ob["idempotency_key"])
            if k == "message.sent" and p.get("to") in (self.seat_id, "all") and p.get("from") != self.seat_id:
                notes.append(f"[Inbox from {p.get('from')}]: {p.get('text')} (refs={p.get('refs') or []})")
                eids.append(eid)
                if p.get("to") == self.seat_id or (p.get("to") == "all" and self.seat_id == "lead"):
                    ack_keys.append(okey)
            elif not blind and k == "job.terminal" and self.seat_id == "lead":
                notes.append(f"[Job finished]: job_id={p.get('job_id')} status={p.get('status')} verdict={p.get('scientific_verdict')}")
                eids.append(eid)
                ack_keys.append(okey)
            elif k == "subagent.completed" and p.get("parent") == self.seat_id:
                raw_tail = str(p.get("output_tail") or p.get("error") or p.get("stderr_tail") or "")
                tail = raw_tail[-500:]
                notes.append(f"[Subagent finished]: seat_id={p.get('seat_id')} status={p.get('status')} rc={p.get('returncode')} tail={tail}")
                eids.append(eid)
                ack_keys.append(okey)
        return notes, ack_keys, eids

    def _commit_acks(self, ack_keys: list[str], eids: list[int]) -> None:
        self._delivered_eids.update(eids)
        for okey in ack_keys:
            self.session.store.ack(okey)

    def handle_request(self, msg: Mapping[str, Any], *, auto_ack: bool = True) -> dict[str, Any] | None:
        self._pending_ack_keys = []
        self._pending_ack_eids: list[int] = []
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
                notes, ack_keys, eids = self._collect_notifications()
                if notes:
                    res = {**res, "_gx_notifications": notes}
                if auto_ack:
                    self._commit_acks(ack_keys, eids)
                else:
                    self._pending_ack_keys = ack_keys
                    self._pending_ack_eids = eids
                mcp_img = res.pop("_mcp_image", None) if isinstance(res, dict) else None
                content: list[dict[str, Any]] = [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]
                if isinstance(mcp_img, Mapping) and mcp_img.get("data") and mcp_img.get("mimeType"):
                    content.append({"type": "image", "data": str(mcp_img["data"]), "mimeType": str(mcp_img["mimeType"])})
                return {
                    "jsonrpc": "2.0", "id": req_id,
                    "result": {
                        "content": content,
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
            resp = self.handle_request(req, auto_ack=False)
            if resp is None:
                continue
            body = json.dumps(resp, ensure_ascii=False).encode("utf-8")
            if framed:
                out.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
            else:
                out.write(body + b"\n")
            out.flush()
            # Commit outbox acknowledgments ONLY AFTER stdout write + flush succeeded (prevents BrokenPipe loss!)
            if self._pending_ack_keys or self._pending_ack_eids:
                self._commit_acks(self._pending_ack_keys, self._pending_ack_eids)
                self._pending_ack_keys = []
                self._pending_ack_eids = []


def main(argv: list[str] | None = None) -> int:
    from .cli import open_v3_workspace

    ap = argparse.ArgumentParser(prog="gx-v3-mcp", description="GX v3 7-tool MCP stdio server")
    ap.add_argument("--workspace")
    ap.add_argument("--run-id")
    ap.add_argument("--seat-id", default="lead")
    ap.add_argument("--issue", default="default")
    ap.add_argument("--model", default="gpt-6.3-astra")
    ap.add_argument("--effort", default="max")
    ap.add_argument("--codex-home")
    ap.add_argument("--run-child-detached", help="Internal detached background subagent reaper spec JSON")
    args = ap.parse_args(argv)

    if args.run_child_detached:
        return _run_detached_child_spec(Path(args.run_child_detached))
    if not args.workspace:
        ap.error("--workspace is required")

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
