"""Minimal pure-stdlib MCP stdio server exposing GX v3's 7 tools to Codex OAuth / Kimi / any MCP brain (zero p0, zero bio imports)."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any, Mapping
import uuid

from .evidence import compact_publish_receipt
from .session import CLASH_HTTP_PROXY, CLASH_SOCKS_PROXY, ResearchSession, persist_subagent_completion


def _parse_codex_tokens(stdout: str = "", stderr: str = "") -> int | None:
    pat = r"(?im)^tokens used\s*\r?\n\s*([0-9,]+)\s*$"
    for txt in (stderr, stdout):
        if not txt:
            continue
        vals = re.findall(pat, txt)
        if vals:
            return int(vals[-1].replace(",", ""))
    return None


def _parse_codex_session_id(stdout: str = "", stderr: str = "") -> str | None:
    for txt in (stderr, stdout):
        if not txt:
            continue
        m = re.search(r'(?im)^session id:\s*([0-9a-f-]{8,})\s*$', txt) or re.search(r'"thread_id"\s*:\s*"([^"]+)"', txt)
        if m:
            return m.group(1).strip()
    return None


def build_codex_env(*, codex_home: Path | str | None = None, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Build mandatory Clash-proxied subprocess environment for Codex Lead, child seats & detached reapers."""
    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "HTTP_PROXY": os.environ.get("HTTP_PROXY") or CLASH_HTTP_PROXY,
        "HTTPS_PROXY": os.environ.get("HTTPS_PROXY") or CLASH_HTTP_PROXY,
        "ALL_PROXY": os.environ.get("ALL_PROXY") or CLASH_SOCKS_PROXY,
        "NO_PROXY": "localhost,127.0.0.1,::1",
    }
    if codex_home:
        env["CODEX_HOME"] = str(Path(codex_home).resolve())
    if extra:
        env.update(extra)
    return env


def _prepare_blind_codex_home(seat_dir: Path, source_home: Path | None) -> Path:
    """Create a session-free CODEX_HOME for blind seats containing auth only (zero saved threads/history)."""
    src = Path(source_home).resolve() if source_home else Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")).resolve()
    dst = (seat_dir / ".codex_blind").resolve()
    dst.mkdir(parents=True, exist_ok=True)
    for fname in ("auth.json", "config.toml"):
        if (src / fname).is_file():
            shutil.copy2(src / fname, dst / fname)
    return dst


def build_codex_exec_cmd(
    *, codex_bin: str, workspace: Path, run_id: str, seat_id: str, cwd: Path, model: str, effort: str,
    codex_home: Path | None = None, blind: bool = False, out_file: Path | None = None, opened_event_id: int | None = None,
    work_dir_override: Path | None = None, session_mode: str | None = None, target_session_id: str | None = None,
) -> tuple[list[str], str]:
    """Single shared Codex CLI + gx_v3 MCP server command builder used by Lead (`cli.py`) & child seats."""
    py_exe = sys.executable
    hroot = Path(__file__).resolve().parents[2]
    py_path = f"{hroot.parent}:{hroot}"
    mcp_args = ["-B", "-m", "gx_core.v3.mcp_server", "--workspace", str(workspace.resolve()), "--run-id", run_id, "--seat-id", seat_id, "--model", model, "--effort", effort]
    if opened_event_id is not None:
        mcp_args.extend(["--opened-event-id", str(int(opened_event_id))])
    if work_dir_override is not None and not blind:
        mcp_args.extend(["--work-dir", str(Path(work_dir_override).resolve())])
    if codex_home:
        mcp_args.extend(["--codex-home", str(Path(codex_home).resolve())])
    mcp_cfg = [
        "-c", f"mcp_servers.gx_v3.command={json.dumps(py_exe)}", "-c", f"mcp_servers.gx_v3.args={json.dumps(mcp_args)}",
        "-c", f"mcp_servers.gx_v3.env.PYTHONPATH={json.dumps(py_path)}",
        "-c", 'mcp_servers.gx_v3.env.PYTHONDONTWRITEBYTECODE="1"',
        *(a for k in ("GX_STATION_HOME", "GX_GLOBAL_CACHE", "GX_AUTO_REUSE", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY") if os.environ.get(k) for a in ("-c", f"mcp_servers.gx_v3.env.{k}={json.dumps(os.environ[k])}")),
        "-c", 'mcp_servers.gx_v3.default_tools_approval_mode="approve"',
    ]
    out_flags = ["-o", str(Path(out_file).resolve())] if out_file else []
    if not blind and session_mode in ("resume", "fork") and target_session_id:
        cmd = [
            codex_bin, "-a", "never", "exec", "-C", str(cwd.resolve()), session_mode, "--skip-git-repo-check",
            "--dangerously-bypass-approvals-and-sandbox", "-m", model, "--effort", effort,
            *mcp_cfg, *out_flags, str(target_session_id), "-",
        ]
        return cmd, py_path
    sandbox_flags = ["--sandbox", "read-only"] if blind else ["--dangerously-bypass-approvals-and-sandbox"]
    ephem_flags = ["--ephemeral"] if blind else []
    cmd = [
        codex_bin, "-a", "never", "exec", *ephem_flags, "--skip-git-repo-check", *sandbox_flags,
        "-m", model, "-c", f'model_reasoning_effort="{effort}"', *mcp_cfg,
        "-C", str(cwd.resolve()), *out_flags, "-",
    ]
    return cmd, py_path


def _find_codex_bin() -> str | None:
    if os.environ.get("GX_CODEX_BIN") and os.access(os.environ["GX_CODEX_BIN"], os.X_OK):
        return os.environ["GX_CODEX_BIN"]
    cand = Path(__file__).resolve().parents[4] / "ash_proj" / ".npm-global" / "bin" / "codex"
    if cand.is_file() and os.access(str(cand), os.X_OK):
        return str(cand)
    return shutil.which("codex")


def make_codex_child_runner(
    *, workspace: Path, run_id: str, model: str = "gpt-6.3-astra", effort: str = "max",
    codex_home: Path | None = None, work_dir: Path | None = None,
) -> Any:
    """Spawn a real Codex child seat connected to GX v3's MCP server (with isolated CWD/tools for blind=True!)."""
    codex_bin = _find_codex_bin()
    py_exe = sys.executable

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
        else:
            branch_wd = Path(str(info["work_dir"])).resolve() if info.get("work_dir") else None
            cwd = branch_wd or (work_dir or (workspace / "work")).resolve()
            iso_note = f"Isolated branch workspace: {cwd} (base={info.get('base_checkpoint')}).\n" if branch_wd else ""
            prompt = (
                f"You are delegated research subagent `{child_seat_id}` in GX v3.\n{iso_note}"
                f"Use native shell/editing and `gx_v3` MCP tools freely to complete the delegated scientific task, "
                f"and report findings back to 'lead' via `gx_send(to='lead', text=..., refs=...)`.\n"
                f"Attached refs: {refs}\n\nTask:\n{question}"
            )

        oeid_val = int(info["event_id"]) if info.get("event_id") is not None else None
        eff_codex_home = _prepare_blind_codex_home(Path(info["sandbox"]["seat_dir"]), codex_home) if (blind and isinstance(info.get("sandbox"), Mapping) and info["sandbox"].get("seat_dir")) else codex_home
        env = build_codex_env(codex_home=eff_codex_home)
        cmd, py_path = build_codex_exec_cmd(
            codex_bin=codex_bin, workspace=workspace, run_id=run_id, seat_id=child_seat_id,
            cwd=cwd, model=model, effort=effort, codex_home=eff_codex_home, blind=blind,
            opened_event_id=oeid_val, work_dir_override=(cwd if info.get("work_dir") and not blind else None),
            session_mode=(None if blind else info.get("session_mode")),
            target_session_id=(None if blind else info.get("target_thread_id")),
        )
        if info.get("background"):
            # Launch detached reaper subprocess with generation-unique spec filename so overlapping modules NEVER collide!
            sub_dir = (workspace.resolve() / "jobs" / "_subagents")
            sub_dir.mkdir(parents=True, exist_ok=True)
            spec_name = f"{child_seat_id}_e{oeid_val}.json" if oeid_val is not None else f"{child_seat_id}_{uuid.uuid4().hex[:8]}.json"
            spec_path = sub_dir / spec_name
            spec_doc = {
                "db_path": str((workspace.resolve() / "project.db")), "run_id": run_id, "seat_id": child_seat_id,
                "parent": str(info.get("parent") or "lead"), "issue": str(info.get("issue") or "default"),
                "opened_event_id": oeid_val, "blind": blind, "cmd": cmd, "prompt": prompt, "cwd": str(cwd),
                "codex_home": str(eff_codex_home) if eff_codex_home else None,
                "work_dir": str(cwd) if (info.get("work_dir") and not blind) else None,
                "base_checkpoint_path": info.get("base_checkpoint_path") if not blind else None,
                "workspaces_root": str(workspace.resolve() / "workspaces"),
                "cleanup_seat_dir": info["sandbox"]["seat_dir"] if (blind and isinstance(info.get("sandbox"), Mapping)) else None,
            }
            spec_path.write_text(json.dumps(spec_doc, ensure_ascii=False), encoding="utf-8")
            p_bg = subprocess.Popen(
                [py_exe, "-B", "-m", "gx_core.v3.mcp_server", "--run-child-detached", str(spec_path)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                cwd=str(cwd), env={**env, "PYTHONPATH": py_path}, start_new_session=True,
            )
            return {"seat_id": child_seat_id, "blind": blind, "detached": True, "pid": p_bg.pid}

        proc = subprocess.run(cmd, input=prompt, cwd=str(cwd), capture_output=True, text=True, env=env, timeout=None)
        toks = _parse_codex_tokens(proc.stdout or "", proc.stderr or "")
        tid = None if blind else _parse_codex_session_id(proc.stdout or "", proc.stderr or "")
        return {
            "seat_id": child_seat_id, "blind": blind, "returncode": proc.returncode,
            "output_tail": (proc.stdout or "")[-4000:], "stderr_tail": (proc.stderr or "")[-1000:] if proc.returncode != 0 else "",
            **({"tokens_used": toks} if toks is not None else {}),
            **({"codex_thread_id": tid} if tid else {}),
        }

    _run_child._supports_detached_bg = True  # type: ignore[attr-defined]
    return _run_child


def _run_detached_child_spec(spec_path: Path) -> int:
    """Detached child reaper: runs Codex child and durably writes subagent.completed + outbox even after MCP disconnect."""
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    env = build_codex_env(codex_home=spec.get("codex_home"))
    rc: int | None = None
    out_tail = ""
    err_tail = ""
    err_msg: str | None = None
    toks: int | None = None
    tid: str | None = None
    ecp_id: str | None = None
    ecp_path: str | None = None
    ch_files: list[str] = []
    try:
        proc = subprocess.run(list(spec["cmd"]), input=str(spec["prompt"]), cwd=spec.get("cwd") or None, capture_output=True, text=True, env=env, timeout=None)
        rc = int(proc.returncode)
        out_tail = (proc.stdout or "")[-2000:]
        err_tail = (proc.stderr or "")[-1000:] if rc != 0 else ""
        toks = _parse_codex_tokens(proc.stdout or "", proc.stderr or "")
        if not spec.get("blind"):
            tid = _parse_codex_session_id(proc.stdout or "", proc.stderr or "")
    except Exception as exc:
        err_msg = f"{type(exc).__name__}: {exc}"
    if not spec.get("blind") and spec.get("work_dir") and spec.get("base_checkpoint_path") and spec.get("workspaces_root"):
        try:
            from .workspaces import diff_workspace_files, snapshot_workspace
            ch_files = diff_workspace_files(Path(str(spec["base_checkpoint_path"])), Path(str(spec["work_dir"])))
            if ch_files:
                esnap = snapshot_workspace(Path(str(spec["work_dir"])), Path(str(spec["workspaces_root"])))
                ecp_id, ecp_path = str(esnap["checkpoint_id"]), str(esnap["path"])
        except Exception as exc:
            err_tail = (err_tail + f"\ncheckpoint_error: {type(exc).__name__}: {exc}").strip()[-1000:]
    persist_subagent_completion(
        spec["db_path"], str(spec["run_id"]),
        seat_id=str(spec["seat_id"]), parent=str(spec.get("parent") or "lead"),
        issue=str(spec.get("issue") or "default"), blind=bool(spec.get("blind", False)),
        rc=rc, out_tail=out_tail, err_tail=err_tail, err_msg=err_msg,
        opened_event_id=spec.get("opened_event_id"), tokens_used=toks,
        codex_thread_id=tid, exit_checkpoint=ecp_id, exit_checkpoint_path=ecp_path, changed_files=ch_files,
    )
    if spec.get("cleanup_seat_dir"):
        shutil.rmtree(str(spec["cleanup_seat_dir"]), ignore_errors=True)
    return 0


class GXv3MCPServer:
    """JSON-RPC 2.0 MCP stdio server over a GX v3 ResearchSession."""

    def __init__(self, session: ResearchSession, *, seat_id: str = "lead", issue: str = "default", opened_event_id: int | None = None) -> None:
        self.session, self.seat_id, self.issue = session, seat_id, issue
        self._bound_opened_event_id: int | None = int(opened_event_id) if opened_event_id is not None else None
        if self._bound_opened_event_id is None and seat_id != "lead":
            r_oe = session.store.conn.execute(
                "SELECT MAX(event_id) AS mx FROM events WHERE run_id=? AND kind IN ('subagent.spawned','module.opened') AND subject_id=?",
                (session.run_id, seat_id),
            ).fetchone()
            if r_oe and r_oe["mx"] is not None:
                self._bound_opened_event_id = int(r_oe["mx"])
        self._pending_bind_opened_eid: int | None = None
        self._delivered_eids: set[int] = set()
        self._pending_ack_keys: list[str] = []

    def _collect_notifications(self) -> tuple[list[str], list[str], list[int]]:
        seat = self.session._seat(self.seat_id)
        blind = bool(seat["blind"])
        if not blind:
            try:
                self.session._reconcile_and_pump()
            except Exception:
                pass
        notes: list[str] = []
        ack_keys: list[str] = []
        eids: list[int] = []
        self._pending_bind_opened_eid = None
        completed_opened_eids: set[int] = set()
        legacy_completed_max_eid: dict[str, int] = {}
        if self.seat_id == "lead":
            for r in self.session.store.conn.execute(
                "SELECT event_id, subject_id, payload_json FROM events WHERE run_id=? AND kind='subagent.completed' AND subject_id IS NOT NULL",
                (self.session.run_id,),
            ).fetchall():
                try:
                    cp = json.loads(r["payload_json"])
                except Exception:
                    cp = {}
                oeid = cp.get("opened_event_id") if isinstance(cp, Mapping) else None
                if isinstance(oeid, int):
                    completed_opened_eids.add(oeid)
                else:
                    sid_r = str(r["subject_id"])
                    legacy_completed_max_eid[sid_r] = max(legacy_completed_max_eid.get(sid_r, 0), int(r["event_id"]))
        # Read durable unacknowledged outbox rows so MCP server restarts NEVER redeliver acknowledged notifications!
        for ob in self.session.store.pending_outbox(self.session.run_id):
            eid = int(ob["event_id"])
            if eid in self._delivered_eids:
                continue
            k, p, okey = ob["kind"], ob["payload"], str(ob["idempotency_key"])
            if k in ("subagent.spawned", "module.opened"):
                target_sid = str(p.get("seat_id") or "")
                # Exact generation match when opened_event_id is recorded (safe under overlapping module reopens!); legacy fallback for older DBs.
                reconciled_by_lead = (self.seat_id == "lead") and (
                    (eid in completed_opened_eids) or (legacy_completed_max_eid.get(target_sid, 0) > eid)
                )
                child_matches = False
                if self.seat_id != "lead" and target_sid == self.seat_id:
                    if self._bound_opened_event_id is not None:
                        child_matches = (eid == self._bound_opened_event_id)
                    elif self._pending_bind_opened_eid is None:
                        # Latch onto the first/oldest opening for this child process so it NEVER consumes future module generations!
                        self._pending_bind_opened_eid = eid
                        child_matches = True
                if child_matches or reconciled_by_lead:
                    ack_keys.append(okey)
                    eids.append(eid)
            elif k == "message.sent" and p.get("from") != self.seat_id and (p.get("to") == self.seat_id or (not blind and p.get("to") == "all")):
                if self.session.is_stale_sender_message(p): continue
                min_gen = self._bound_opened_event_id if self._bound_opened_event_id is not None else self._pending_bind_opened_eid
                if self.seat_id != "lead" and min_gen is not None:
                    nxt_row = self.session.store.conn.execute(
                        "SELECT MIN(event_id) AS mn FROM events WHERE run_id=? AND kind IN ('subagent.spawned','module.opened') AND subject_id=? AND event_id>?",
                        (self.session.run_id, self.seat_id, int(min_gen)),
                    ).fetchone()
                    nxt_gen = int(nxt_row["mn"]) if (nxt_row and nxt_row["mn"] is not None) else None
                    if eid < min_gen or (nxt_gen is not None and eid >= nxt_gen): continue
                notes.append(f"[Inbox from {p.get('from')}]: {p.get('text')} (refs={p.get('refs') or []})")
                eids.append(eid)
                if p.get("to") == self.seat_id or (p.get("to") == "all" and self.seat_id == "lead"):
                    ack_keys.append(okey)
            elif not blind and k == "job.terminal" and self.seat_id == "lead":
                notes.append(self.session.format_job_notification(p))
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
        if self._bound_opened_event_id is None and self._pending_bind_opened_eid is not None:
            self._bound_opened_event_id = self._pending_bind_opened_eid
        self._pending_bind_opened_eid = None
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
                res = self.session.dispatch(tname, targs, seat_id=self.seat_id, issue=self.issue, opened_event_id=self._bound_opened_event_id)
                if tname == "gx_publish" and isinstance(res, Mapping):
                    res = compact_publish_receipt(res)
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
                return {"jsonrpc": "2.0", "id": req_id, "result": {"content": content, "isError": False}}
            except Exception as exc:
                return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)}], "isError": True}}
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
    ap.add_argument("--opened-event-id", type=int, default=None)
    ap.add_argument("--work-dir")
    ap.add_argument("--model", default="gpt-6.3-astra")
    ap.add_argument("--effort", default="max")
    ap.add_argument("--codex-home")
    ap.add_argument("--run-child-detached", help="Internal detached background subagent reaper spec JSON")
    args = ap.parse_args(argv)

    if args.run_child_detached:
        return _run_detached_child_spec(Path(args.run_child_detached))
    if not args.workspace:
        ap.error("--workspace is required")

    sess, rid = open_v3_workspace(
        Path(args.workspace), run_id=args.run_id,
        work_dir_override=(Path(args.work_dir) if args.work_dir else None),
    )
    try:
        sess.set_child_runner(
            make_codex_child_runner(
                workspace=Path(args.workspace).resolve(),
                run_id=rid,
                model=args.model,
                effort=args.effort,
                codex_home=Path(args.codex_home) if args.codex_home else None,
                work_dir=sess.work_dir,
            )
        )
        GXv3MCPServer(sess, seat_id=args.seat_id, issue=args.issue, opened_event_id=args.opened_event_id).serve_stdio()
    finally:
        sess.close()
        sess.store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
