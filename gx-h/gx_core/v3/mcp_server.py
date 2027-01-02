"""Minimal pure-stdlib MCP stdio server exposing GX v3's 7 tools to Codex OAuth / Kimi / any MCP brain (zero p0, zero bio imports)."""
from __future__ import annotations

import argparse, json, os, re, select, shutil, signal, subprocess, sys, time, uuid
from pathlib import Path
from typing import Any, Mapping

from .evidence import compact_publish_receipt
from .session import (
    CLASH_HTTP_PROXY,
    CLASH_SOCKS_PROXY,
    ResearchSession,
    _READONLY_FIND_KINDS,
    persist_subagent_completion,
    sync_steer_inbox,
)


_PROVIDER_DEFAULT_BASE_URLS: dict[str, str] = {
    "deepseek": "https://api.deepseek.com/v1",
    "kimi": "https://api.moonshot.cn/v1",
    "moonshot": "https://api.moonshot.cn/v1",
}


def _infer_provider_defaults(model: str) -> tuple[str | None, str | None]:
    low_m = str(model or "").strip().lower()
    prov_url = next((u for pref, u in _PROVIDER_DEFAULT_BASE_URLS.items() if low_m.startswith(pref)), None)
    key_env = "DEEPSEEK_API_KEY" if low_m.startswith("deepseek") else ("KIMI_API_KEY" if low_m.startswith(("kimi", "moonshot")) else None)
    return prov_url, key_env


def resolve_model_route(
    req_model: str | None,
    req_effort: str | None = None,
    *,
    default_model: str | None = None,
    default_effort: str = "high",
    default_backend: str = "codex",
    force_backend: str | None = None,
) -> dict[str, Any]:
    """Unified model/backend route resolver shared by Lead (`cli.py`), Child (`mcp_server.py`/`agent_loop.py`), and Continuation."""
    raw_m = str(req_model or "").strip()
    forced_bk = str(force_backend or "").strip().lower() or None
    eff_default_model = str(default_model or os.environ.get("GX_DEFAULT_MODEL") or "gpt-6.3-astra").strip() or "gpt-6.3-astra"
    eff_effort = str(req_effort or os.environ.get("GX_DEFAULT_EFFORT") or default_effort or "high").strip() or "high"
    rmap: Mapping[str, Any] = {}
    if routes_env := os.environ.get("GX_MODEL_ROUTES"):
        try:
            parsed_r = json.loads(routes_env)
            if isinstance(parsed_r, Mapping):
                rmap = parsed_r
        except Exception:
            rmap = {}
    use_default_route = (not raw_m) and (default_model is None) and isinstance(rmap.get("default"), Mapping)
    lookup_key = raw_m if (raw_m and isinstance(rmap.get(raw_m), Mapping)) else ("default" if use_default_route else "")
    if lookup_key:
        cfg = dict(rmap[lookup_key])
        cfg_bk = str(cfg.get("backend") or "api").strip().lower()
        if forced_bk and lookup_key == "default" and cfg_bk != forced_bk:
            # Explicit --backend override supersedes configured default route of a different backend!
            lookup_key = ""
        else:
            bk = forced_bk or cfg_bk
            mdl = str(cfg.get("model") or raw_m or eff_default_model).strip()
            prov_url, prov_key = _infer_provider_defaults(mdl) if bk == "api" else (None, None)
            return {
                "backend": bk,
                "model": mdl,
                "effort": str(req_effort or cfg.get("effort") or eff_effort).strip(),
                "base_url": (cfg.get("base_url") or prov_url) if bk == "api" else None,
                "api_key_env": (cfg.get("api_key_env") or prov_key) if bk == "api" else None,
            }
    if raw_m.startswith(("api:", "codex:")):
        bk, rest = raw_m.split(":", 1)
        mdl = rest.strip() or eff_default_model
        prov_url, prov_key = _infer_provider_defaults(mdl) if bk == "api" else (None, None)
        return {
            "backend": bk,
            "model": mdl,
            "effort": eff_effort,
            "base_url": (os.environ.get("GX_LLM_BASE_URL") or prov_url) if bk == "api" else None,
            "api_key_env": prov_key,
        }
    eff_m = raw_m or eff_default_model
    eff_bk = forced_bk or str(default_backend or "codex").strip().lower()
    prov_url, prov_key = _infer_provider_defaults(eff_m)
    if eff_bk != "codex" or (not forced_bk and eff_m.lower().startswith(("deepseek", "kimi", "moonshot", "claude", "qwen", "gemini"))):
        if eff_bk == "api" or os.environ.get("GX_LLM_BASE_URL") or (prov_key and os.environ.get(prov_key)) or os.environ.get("GX_LLM_API_KEY"):
            return {
                "backend": "api",
                "model": eff_m,
                "effort": eff_effort,
                "base_url": os.environ.get("GX_LLM_BASE_URL") or prov_url,
                "api_key_env": prov_key,
            }
    return {"backend": eff_bk, "model": eff_m, "effort": eff_effort, "base_url": None, "api_key_env": None}


def resolve_child_route(req_model: str | None, req_effort: str | None, *, default_model: str, default_effort: str) -> dict[str, Any]:
    """Backward-compatible alias for `resolve_model_route`."""
    return resolve_model_route(req_model, req_effort, default_model=default_model, default_effort=default_effort)


def _gpu_lease_op(gpu_lease: Mapping[str, Any] | None, action: str, *, pid: int = 0, pgid: int = 0, never_started: bool = False) -> None:
    if not isinstance(gpu_lease, Mapping) or not gpu_lease.get("db_path") or not gpu_lease.get("job_id"):
        return
    from ..v2.gpu_allocator import GpuAllocator
    try:
        alloc = GpuAllocator(Path(str(gpu_lease["db_path"])))
        try:
            jid, slots = str(gpu_lease["job_id"]), list(gpu_lease.get("slots") or ())
            if action == "launching":
                alloc.bind_job_slots(jid, slots, {"launching": True}, state="RUNNING")
            elif action == "bind":
                from ..capabilities import procs
                ticks = procs.process_start_ticks(pid, raise_unreadable=False)
                alloc.bind_job_slots(jid, slots, {"runner_pid": int(pid), "runner_started": ticks, "tool_pid": int(pid), "tool_started": ticks, "pgid": int(pgid)}, state="RUNNING")
            elif action == "release":
                alloc.release_job_slots(jid, slots, never_started=never_started)
        finally:
            alloc.close()
    except Exception:
        if action != "release":
            raise


def _run_api_child_inproc(
    *, workspace: Path, run_id: str, child_seat_id: str, question: str, cwd: Path | None,
    blind: bool, route: Mapping[str, Any], opened_event_id: int | None = None,
) -> dict[str, Any]:
    """Execute a heterogeneous API child seat (DeepSeek/Kimi/OpenAI-compatible) directly on the same GX Run."""
    from .agent_loop import OpenAICompatibleLLM, ResearchAgentLoop
    from .cli import open_v3_workspace

    sess, _rid = open_v3_workspace(workspace, run_id=run_id, work_dir_override=(cwd if not blind else None))
    try:
        api_key = os.environ.get(str(route.get("api_key_env") or "")) if route.get("api_key_env") else None
        llm = OpenAICompatibleLLM(model=str(route["model"]), api_key=api_key, base_url=route.get("base_url"), effort=route.get("effort"))
        loop = ResearchAgentLoop(sess, llm)
        out = loop.run(question, seat_id=child_seat_id, max_turns=None, wait_for_jobs=False)
        return {
            "seat_id": child_seat_id, "blind": blind, "returncode": 0, "backend": "api", "model": str(route["model"]),
            "opened_event_id": opened_event_id, "output_tail": str(out.get("final_message") or "")[-4000:],
        }
    finally:
        sess.close()
        sess.store.close()


def _run_api_child_isolated(
    *, spec_doc: Mapping[str, Any], env: Mapping[str, str], py_path: str, cwd: Path,
) -> dict[str, Any]:
    """Run an API child in an isolated subprocess (prevents concurrent os.environ CUDA_VISIBLE_DEVICES races!)."""
    sub_dir = Path(str(spec_doc["workspace"])) / "jobs" / "_subagents"
    sub_dir.mkdir(parents=True, exist_ok=True)
    sp = sub_dir / f"api_{spec_doc['seat_id']}_{uuid.uuid4().hex[:8]}.json"
    sp.write_text(json.dumps(dict(spec_doc), ensure_ascii=False), encoding="utf-8")
    proc: subprocess.Popen[str] | None = None
    bound = False
    try:
        proc = subprocess.Popen(
            [sys.executable, "-B", "-m", "gx_core.v3.mcp_server", "--run-api-child", str(sp)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            cwd=str(cwd), env={**env, "PYTHONPATH": py_path}, start_new_session=True,
        )
        try:
            _gpu_lease_op(spec_doc.get("gpu_lease"), "bind", pid=proc.pid, pgid=proc.pid)
            bound = True
        except Exception:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.wait(timeout=5.0)
            except Exception:
                pass
            raise
        out_s, err_s = proc.communicate()
    finally:
        proc_dead = (proc is None) or (proc.poll() is not None)
        _gpu_lease_op(spec_doc.get("gpu_lease"), "release", never_started=(not bound and proc_dead))
        sp.unlink(missing_ok=True)
    try:
        return json.loads((out_s or "").strip().splitlines()[-1])
    except Exception:
        return {"seat_id": spec_doc["seat_id"], "blind": bool(spec_doc.get("blind")), "returncode": proc.returncode if proc else 1, "backend": "api", "output_tail": (out_s or "")[-2000:], "stderr_tail": (err_s or "")[-1000:]}


def _parse_codex_tokens(stdout: str = "", stderr: str = "") -> int | None:
    for txt in (stderr, stdout):
        if txt and (vals := re.findall(r"(?im)^tokens used\s*\r?\n\s*([0-9,]+)\s*$", txt)):
            return int(vals[-1].replace(",", ""))
    return None


def _parse_codex_session_id(stdout: str = "", stderr: str = "") -> str | None:
    for txt in (stderr, stdout):
        if txt and (m := (re.search(r'(?im)^session id:\s*([0-9a-f-]{8,})\s*$', txt) or re.search(r'"thread_id"\s*:\s*"([^"]+)"', txt))):
            return m.group(1).strip()
    return None


def build_codex_env(*, codex_home: Path | str | None = None, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "HTTP_PROXY": os.environ.get("HTTP_PROXY") or CLASH_HTTP_PROXY, "HTTPS_PROXY": os.environ.get("HTTPS_PROXY") or CLASH_HTTP_PROXY, "ALL_PROXY": os.environ.get("ALL_PROXY") or CLASH_SOCKS_PROXY, "NO_PROXY": "localhost,127.0.0.1,::1"}
    if codex_home:
        env["CODEX_HOME"] = str(Path(codex_home).resolve())
    if extra:
        env.update(extra)
    return env


def _prepare_blind_codex_home(seat_dir: Path, source_home: Path | None) -> Path:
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
    fwd_env = {
        k: os.environ[k]
        for k in (
            "GX_STATION_HOME", "GX_GLOBAL_CACHE", "GX_AUTO_REUSE", "GX_JOB_CACHE", "GX_ITEM_CACHE",
            "GX_STATION_MEMORY", "GX_HOT_WEIGHTS", "GX_STUDY_MEMORY",
            "GX_HELDOUT_RUN", "GX_GPU_LOCK_DB", "GX_PACK_PATHS", "GX_SITE_ENVIRONMENTS", "GX_MODEL_ROUTES",
            "GX_LLM_BASE_URL", "GX_DEFAULT_MODEL", "GX_DEFAULT_EFFORT", "GX_GPU_MAX_MIB", "GX_GPU_MAX_WALL_MINUTES",
            "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
        )
        if os.environ.get(k)
    }
    if (fwd_env.get("GX_STATION_HOME") or fwd_env.get("GX_GLOBAL_CACHE")) and "GX_AUTO_REUSE" not in os.environ:
        fwd_env["GX_AUTO_REUSE"] = "1"
    mcp_cfg = [
        "-c", f"mcp_servers.gx_v3.command={json.dumps(py_exe)}", "-c", f"mcp_servers.gx_v3.args={json.dumps(mcp_args)}",
        "-c", f"mcp_servers.gx_v3.env.PYTHONPATH={json.dumps(py_path)}",
        "-c", 'mcp_servers.gx_v3.env.PYTHONDONTWRITEBYTECODE="1"',
        *(a for k, v in fwd_env.items() for a in ("-c", f"mcp_servers.gx_v3.env.{k}={json.dumps(v)}")),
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
        "-m", model, "--effort", effort, *mcp_cfg,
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
        route = resolve_child_route(info.get("model"), info.get("effort"), default_model=model, default_effort=effort)
        gpu_uuids = str(info["gpu_uuids"]) if (info.get("gpu_uuids") and not blind) else None
        extra_env = {"CUDA_VISIBLE_DEVICES": gpu_uuids} if gpu_uuids else None
        eff_codex_home = _prepare_blind_codex_home(Path(info["sandbox"]["seat_dir"]), codex_home) if (blind and isinstance(info.get("sandbox"), Mapping) and info["sandbox"].get("seat_dir")) else codex_home
        env = build_codex_env(codex_home=eff_codex_home, extra=extra_env)
        hroot = Path(__file__).resolve().parents[2]
        py_path = f"{hroot.parent}:{hroot}"
        cmd: list[str] = []
        if route["backend"] == "codex":
            if not codex_bin:
                return {"status": "codex_unavailable", "seat_id": child_seat_id}
            cmd, py_path = build_codex_exec_cmd(
                codex_bin=codex_bin, workspace=workspace, run_id=run_id, seat_id=child_seat_id,
                cwd=cwd, model=str(route["model"]), effort=str(route["effort"]), codex_home=eff_codex_home, blind=blind,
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
                "db_path": str((workspace.resolve() / "project.db")), "workspace": str(workspace.resolve()),
                "run_id": run_id, "seat_id": child_seat_id,
                "parent": str(info.get("parent") or "lead"), "issue": str(info.get("issue") or "default"),
                "opened_event_id": oeid_val, "blind": blind, "backend": route["backend"], "route": route,
                "cmd": cmd, "prompt": prompt, "cwd": str(cwd),
                "codex_home": str(eff_codex_home) if eff_codex_home else None,
                "work_dir": str(cwd) if (info.get("work_dir") and not blind) else None,
                "base_checkpoint_path": info.get("base_checkpoint_path") if not blind else None,
                "workspaces_root": str(workspace.resolve() / "workspaces"),
                "cleanup_seat_dir": info["sandbox"]["seat_dir"] if (blind and isinstance(info.get("sandbox"), Mapping)) else None,
                "gpu_uuids": gpu_uuids, "gpu_lease": info.get("gpu_lease"),
            }
            spec_path.write_text(json.dumps(spec_doc, ensure_ascii=False), encoding="utf-8")
            _gpu_lease_op(info.get("gpu_lease"), "launching")
            p_bg = subprocess.Popen(
                [py_exe, "-B", "-m", "gx_core.v3.mcp_server", "--run-child-detached", str(spec_path)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                cwd=str(cwd), env={**env, "PYTHONPATH": py_path}, start_new_session=True,
            )
            _gpu_lease_op(info.get("gpu_lease"), "bind", pid=p_bg.pid, pgid=p_bg.pid)
            return {"seat_id": child_seat_id, "blind": blind, "detached": True, "pid": p_bg.pid, "backend": route["backend"], "model": route["model"]}

        if route["backend"] == "api":
            if gpu_uuids:
                return _run_api_child_isolated(
                    spec_doc={
                        "workspace": str(workspace.resolve()), "run_id": run_id, "seat_id": child_seat_id,
                        "prompt": prompt, "work_dir": str(cwd) if (info.get("work_dir") and not blind) else None,
                        "blind": blind, "route": route, "opened_event_id": oeid_val, "gpu_lease": info.get("gpu_lease"),
                    },
                    env=env, py_path=py_path, cwd=cwd,
                )
            return _run_api_child_inproc(
                workspace=workspace.resolve(), run_id=run_id, child_seat_id=child_seat_id, question=prompt,
                cwd=(cwd if info.get("work_dir") and not blind else None), blind=blind, route=route, opened_event_id=oeid_val,
            )
        _gpu_lease_op(info.get("gpu_lease"), "launching")
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=str(cwd), env=env, start_new_session=True)
        _gpu_lease_op(info.get("gpu_lease"), "bind", pid=proc.pid, pgid=proc.pid)
        out_s, err_s = proc.communicate(input=prompt)
        _gpu_lease_op(info.get("gpu_lease"), "release", never_started=False)
        toks = _parse_codex_tokens(out_s or "", err_s or "")
        tid = None if blind else _parse_codex_session_id(out_s or "", err_s or "")
        return {
            "seat_id": child_seat_id, "blind": blind, "returncode": proc.returncode,
            "backend": "codex", "model": str(route["model"]), "effort": str(route["effort"]),
            "output_tail": (out_s or "")[-4000:], "stderr_tail": (err_s or "")[-1000:] if proc.returncode != 0 else "",
            **({"tokens_used": toks} if toks is not None else {}),
            **({"codex_thread_id": tid} if tid else {}),
        }

    _run_child._supports_detached_bg = True  # type: ignore[attr-defined]
    _run_child._binds_gpu_lease = True  # type: ignore[attr-defined]
    return _run_child


def _run_detached_child_spec(spec_path: Path) -> int:
    """Detached child reaper: runs Codex or heterogeneous API child, persists completion, and releases GPU leases."""
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    extra_env = {"CUDA_VISIBLE_DEVICES": str(spec["gpu_uuids"])} if (spec.get("gpu_uuids") and not spec.get("blind")) else None
    env = build_codex_env(codex_home=spec.get("codex_home"), extra=extra_env)
    rc: int | None = None
    out_tail, err_tail, err_msg, toks, tid, ecp_id, ecp_path, ch_files, child_started = "", "", None, None, None, None, None, [], False
    try:
        if spec.get("backend") == "api" and isinstance(spec.get("route"), Mapping):
            child_started = True
            _gpu_lease_op(spec.get("gpu_lease"), "bind", pid=os.getpid(), pgid=os.getpgrp())
            res_api = _run_api_child_inproc(
                workspace=Path(str(spec.get("workspace") or Path(str(spec["db_path"])).parent)),
                run_id=str(spec["run_id"]), child_seat_id=str(spec["seat_id"]), question=str(spec["prompt"]),
                cwd=(Path(str(spec["work_dir"])) if spec.get("work_dir") else None),
                blind=bool(spec.get("blind", False)), route=spec["route"], opened_event_id=spec.get("opened_event_id"),
            )
            rc, out_tail = int(res_api.get("returncode") or 0), str(res_api.get("output_tail") or "")[-2000:]
        else:
            proc = subprocess.Popen(list(spec["cmd"]), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=spec.get("cwd") or None, env=env, start_new_session=True)
            child_started = True
            _gpu_lease_op(spec.get("gpu_lease"), "bind", pid=proc.pid, pgid=proc.pid)
            out_s, err_s = proc.communicate(input=str(spec["prompt"]))
            rc, out_tail, err_tail = int(proc.returncode), (out_s or "")[-2000:], ((err_s or "")[-1000:] if proc.returncode != 0 else "")
            toks = _parse_codex_tokens(out_s or "", err_s or "")
            tid = None if spec.get("blind") else _parse_codex_session_id(out_s or "", err_s or "")
    except Exception as exc:
        err_msg = f"{type(exc).__name__}: {exc}"
    finally:
        _gpu_lease_op(spec.get("gpu_lease"), "release", never_started=not child_started)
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
        self._pending_ack_eids: list[int] = []
        self._last_status_sig: tuple[Any, ...] | None = None

    def _active_work_snapshot(self) -> tuple[list[dict[str, str]], bool]:
        """Collect active jobs + background seats for Lead passive STATUS.tsv / _gx_active (blind=True always empty)."""
        if self.seat_id != "lead":
            return [], False
        try:
            if self.session._seat(self.seat_id).get("blind"):
                return [], False
        except Exception:
            return [], False
        rows: list[dict[str, str]] = []
        has_pending = False
        q_jobs = self.session.store.conn.execute(
            "SELECT job_id, status, resources_json, exec_json FROM jobs WHERE run_id=? "
            "AND (status IN ('CREATED','SUBMITTING','RUNNING') OR (status='OUTCOME_UNKNOWN' AND completion_ref IS NULL)) "
            "ORDER BY rowid ASC",
            (self.session.run_id,),
        ).fetchall()
        for r in q_jobs:
            has_pending = True
            jid, st = str(r["job_id"]), str(r["status"])
            lbl, started = "job", ""
            if r["resources_json"]:
                try:
                    lbl = str(json.loads(r["resources_json"]).get("capability_version") or lbl)
                except Exception:
                    pass
            if r["exec_json"]:
                try:
                    ex = json.loads(r["exec_json"])
                    if ex.get("work_exec"):
                        lbl = "exec.shell@1"
                    if st != "CREATED":
                        ts_v = ex.get("started_ts")
                        if isinstance(ts_v, (int, float)):
                            started = str(int(ts_v))
                        elif isinstance(ex.get("started_at"), str) and ex["started_at"]:
                            from datetime import datetime
                            started = str(int(datetime.fromisoformat(ex["started_at"].replace("Z", "+00:00")).timestamp()))
                except Exception:
                    pass
            rows.append({"id": jid, "kind": "job", "label": lbl[:40], "status": st, "started_ts": started, "out_path": f"results/{jid}"})
        if not has_pending:
            for r in self.session.store.conn.execute(
                "SELECT job_id FROM jobs WHERE run_id=? AND status='SUCCEEDED' AND completion_ref IS NOT NULL",
                (self.session.run_id,),
            ).fetchall():
                jid = str(r["job_id"])
                if jid not in self.session._materialized_jobs and self.session._materialize_attempts.get(jid, 0) < 3:
                    has_pending = True
                    break
        sh_dir = self.session.work_dir / ".gx_exec_jobs"
        if sh_dir.is_dir():
            for sf in sorted(sh_dir.glob("gxj_sh_*.json")):
                try:
                    sdoc = json.loads(sf.read_bytes().decode("utf-8"))
                except Exception:
                    continue
                if sdoc.get("run_id") == self.session.run_id and not sdoc.get("finalized"):
                    has_pending = True
                    rows.append(
                        {
                            "id": str(sdoc.get("job_id") or sf.stem),
                            "kind": "shell",
                            "label": "exec.shell@1",
                            "status": str(sdoc.get("status") or "RUNNING"),
                            "started_ts": str(int(sdoc["started_ts"])) if isinstance(sdoc.get("started_ts"), (int, float)) else "",
                            "out_path": "out",
                        }
                    )
        self.session._sync_seats()
        my_pid = os.getpid()
        for sid, sinfo in sorted(self.session._seats.items()):
            if sid != "lead" and sinfo.get("background") and sinfo.get("completed_event_id") is None:
                if sinfo.get("bg_mode") == "thread" and sinfo.get("owner_pid") and int(sinfo["owner_pid"]) != my_pid:
                    continue
                has_pending = True
                st_ts = sinfo.get("started_ts")
                rows.append(
                    {
                        "id": sid,
                        "kind": "seat",
                        "label": "blind" if sinfo.get("blind") else "subagent",
                        "status": "RUNNING",
                        "started_ts": str(int(st_ts)) if isinstance(st_ts, (int, float)) and st_ts > 0 else "",
                        "out_path": "inbox",
                    }
                )
        return rows, has_pending

    def _sync_status_tsv(self, rows: list[dict[str, str]]) -> None:
        """Atomically update work/results/STATUS.tsv ONLY when active row state changes (zero 0.5s disk churn)."""
        if self.seat_id != "lead":
            return
        sig = tuple((r["id"], r["kind"], r["label"], r["status"], r["started_ts"], r["out_path"]) for r in rows)
        status_p = self.session.work_dir / "results" / "STATUS.tsv"
        if sig == self._last_status_sig:
            return
        if not rows and self._last_status_sig is None and not status_p.exists():
            self._last_status_sig = sig
            return
        try:
            status_p.parent.mkdir(parents=True, exist_ok=True)
            lines = ["id\tkind\tlabel\tstatus\tstarted_ts\tout_path"]
            for r in rows:
                lines.append("\t".join(str(r.get(k) or "").replace("\t", " ").replace("\n", " ") for k in ("id", "kind", "label", "status", "started_ts", "out_path")))
            tmp = status_p.parent / f".STATUS.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
            tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            os.replace(tmp, status_p)
            self._last_status_sig = sig
        except OSError:
            pass

    def _format_active_banner(self, rows: list[dict[str, str]]) -> str | None:
        if not rows or self.seat_id != "lead":
            return None
        items = [f"{r['id']}({r['label']}:{r['status']})" for r in rows[:4]]
        more = f" +{len(rows) - 4}" if len(rows) > 4 else ""
        return f"{len(rows)} active: {' '.join(items)}{more} [results/STATUS.tsv]"[:220]

    def _collect_notifications(
        self,
        *,
        suppress_jobs: Mapping[str, str] | None = None,
        suppress_seats: set[tuple[str, int | None]] | frozenset[tuple[str, int | None]] = frozenset(),
        skip_reconcile: bool = False,
    ) -> tuple[list[str], list[str], list[int]]:
        seat = self.session._seat(self.seat_id)
        blind = bool(seat["blind"])
        if not blind and not skip_reconcile:
            try:
                self.session._reconcile_and_pump()
            except Exception:
                pass
        notes, ack_keys, eids = [], [], []
        self._pending_bind_opened_eid = None
        completed_opened_eids, legacy_completed_max_eid = set(), {}
        if self.seat_id == "lead":
            for r in self.session.store.conn.execute("SELECT event_id, subject_id, payload_json FROM events WHERE run_id=? AND kind='subagent.completed' AND subject_id IS NOT NULL", (self.session.run_id,)).fetchall():
                try:
                    cp = json.loads(r["payload_json"])
                except Exception:
                    cp = {}
                oeid = cp.get("opened_event_id") if isinstance(cp, Mapping) else None
                if isinstance(oeid, int):
                    completed_opened_eids.add(oeid)
                else:
                    legacy_completed_max_eid[str(r["subject_id"])] = max(legacy_completed_max_eid.get(str(r["subject_id"]), 0), int(r["event_id"]))
        sup_job_status = dict(suppress_jobs or {})
        sync_exec_set = set(self.session._sync_exec_jobs)
        for ob in self.session.store.pending_outbox(self.session.run_id):
            eid = int(ob["event_id"])
            if eid in self._delivered_eids:
                continue
            k, p, okey = ob["kind"], ob["payload"], str(ob["idempotency_key"])
            if k in ("subagent.spawned", "module.opened"):
                target_sid = str(p.get("seat_id") or "")
                reconciled_by_lead = (self.seat_id == "lead") and ((eid in completed_opened_eids) or (legacy_completed_max_eid.get(target_sid, 0) > eid))
                child_matches = False
                if self.seat_id != "lead" and target_sid == self.seat_id:
                    if self._bound_opened_event_id is not None:
                        child_matches = (eid == self._bound_opened_event_id)
                    elif self._pending_bind_opened_eid is None:
                        self._pending_bind_opened_eid = eid
                        child_matches = True
                if child_matches or reconciled_by_lead:
                    ack_keys.append(okey)
                    eids.append(eid)
            elif k == "message.sent" and p.get("from") != self.seat_id and (p.get("to") == self.seat_id or (not blind and p.get("to") == "all")):
                if self.session.is_stale_sender_message(p):
                    continue
                min_gen = self._bound_opened_event_id if self._bound_opened_event_id is not None else self._pending_bind_opened_eid
                if self.seat_id != "lead" and min_gen is not None:
                    nxt_row = self.session.store.conn.execute("SELECT MIN(event_id) AS mn FROM events WHERE run_id=? AND kind IN ('subagent.spawned','module.opened') AND subject_id=? AND event_id>?", (self.session.run_id, self.seat_id, int(min_gen))).fetchone()
                    nxt_gen = int(nxt_row["mn"]) if (nxt_row and nxt_row["mn"] is not None) else None
                    if eid < min_gen or (nxt_gen is not None and eid >= nxt_gen):
                        continue
                notes.append(f"[Inbox from {p.get('from')}]: {p.get('text')} (refs={p.get('refs') or []})")
                eids.append(eid)
                if p.get("to") == self.seat_id or (p.get("to") == "all" and self.seat_id == "lead"):
                    ack_keys.append(okey)
            elif not blind and k == "job.terminal" and self.seat_id == "lead":
                jid_t = str(p.get("job_id") or "")
                st_t = str(p.get("status") or "")
                is_sup = (jid_t in sync_exec_set) or (jid_t in sup_job_status and (not st_t or st_t == sup_job_status[jid_t]))
                if not is_sup:
                    notes.append(self.session.format_job_notification(p))
                eids.append(eid)
                ack_keys.append(okey)
            elif k == "subagent.completed" and p.get("parent") == self.seat_id:
                sid_c = str(p.get("seat_id") or "")
                oeid_c = int(p["opened_event_id"]) if isinstance(p.get("opened_event_id"), int) else None
                suppressed_seat = (sid_c, oeid_c) in suppress_seats or (sid_c, None) in suppress_seats
                if not suppressed_seat:
                    tail = str(p.get("output_tail") or p.get("error") or p.get("stderr_tail") or "")[-500:]
                    notes.append(f"[Subagent finished]: seat_id={sid_c} status={p.get('status')} rc={p.get('returncode')} tail={tail}")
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
        if ack_keys and self.seat_id == "lead":
            try:
                sync_steer_inbox(self.session.work_dir, self.session.store, self.session.run_id)
            except Exception:
                pass

    def handle_request(self, msg: Mapping[str, Any], *, auto_ack: bool = True) -> dict[str, Any] | None:
        self._pending_ack_keys, self._pending_ack_eids = [], []
        method, req_id = str(msg.get("method") or ""), msg.get("id")
        params = msg.get("params") if isinstance(msg.get("params"), Mapping) else {}
        if req_id is None and method.startswith("notifications/"):
            return None
        if method == "initialize":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": str(params.get("protocolVersion") or "2024-11-05"), "capabilities": {"tools": {"listChanged": False}}, "serverInfo": {"name": "gx-v3", "version": "3.0.0"}}}
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": [{"name": t["name"], "description": t.get("description", ""), "inputSchema": t["inputSchema"]} for t in self.session.tool_schemas(seat_id=self.seat_id)]}}
        if method == "tools/call":
            tname, targs = str(params.get("name") or ""), (params.get("arguments") if isinstance(params.get("arguments"), Mapping) else {})
            try:
                res = self.session.dispatch(tname, targs, seat_id=self.seat_id, issue=self.issue, opened_event_id=self._bound_opened_event_id)
                if tname == "gx_publish" and isinstance(res, Mapping):
                    res = compact_publish_receipt(res)
                suppress_jobs: dict[str, str] = {}
                suppress_seats: set[tuple[str, int | None]] = set()
                if isinstance(res, Mapping) and res.get("kind") == "wait":
                    for jid_w, jinfo in (res.get("jobs") or {}).items():
                        if isinstance(jinfo, Mapping):
                            st_w = str(jinfo.get("status") or "")
                            is_term = st_w in ("SUCCEEDED", "FAILED", "CANCELLED") or (
                                st_w == "OUTCOME_UNKNOWN" and bool(jinfo.get("completion_ref") or jinfo.get("unknown_reason"))
                            )
                            if is_term:
                                suppress_jobs[str(jid_w)] = st_w
                    for sid_w, sinfo in (res.get("seats") or {}).items():
                        if isinstance(sinfo, Mapping) and sinfo.get("completed"):
                            comp_w = sinfo.get("completion") if isinstance(sinfo.get("completion"), Mapping) else {}
                            oe_w = int(comp_w["opened_event_id"]) if isinstance(comp_w.get("opened_event_id"), int) else None
                            suppress_seats.add((str(sid_w), oe_w))
                kind_low = str(targs.get("kind") or "").strip().lower()
                is_ro_find = (tname == "gx_find") and (targs.get("ref") is None) and ((not kind_low) or (kind_low in _READONLY_FIND_KINDS))
                notes, ack_keys, eids = self._collect_notifications(
                    suppress_jobs=suppress_jobs, suppress_seats=suppress_seats, skip_reconcile=is_ro_find
                )
                if self.seat_id == "lead":
                    rows_now, _ = self._active_work_snapshot()
                    self._sync_status_tsv(rows_now)
                    active_banner = self._format_active_banner(rows_now)
                    if active_banner and isinstance(res, Mapping):
                        res = {**res, "_gx_active": active_banner}
                if notes:
                    res = {**res, "_gx_notifications": notes}
                if auto_ack:
                    self._commit_acks(ack_keys, eids)
                else:
                    self._pending_ack_keys, self._pending_ack_eids = ack_keys, eids
                mcp_img = res.pop("_mcp_image", None) if isinstance(res, dict) else None
                content: list[dict[str, Any]] = [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]
                if isinstance(mcp_img, Mapping) and mcp_img.get("data") and mcp_img.get("mimeType"):
                    content.append({"type": "image", "data": str(mcp_img["data"]), "mimeType": str(mcp_img["mimeType"])})
                return {"jsonrpc": "2.0", "id": req_id, "result": {"content": content, "isError": False}}
            except Exception as exc:
                return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)}], "isError": True}}
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}

    def _background_reconcile_tick(self) -> bool:
        """Advance completed workers, materialize results/<job_id>/, and refresh passive STATUS.tsv without polling."""
        if self.seat_id != "lead":
            return False
        try:
            rows, has_pending = self._active_work_snapshot()
            if has_pending:
                self.session._reconcile_and_pump()
                rows, has_pending = self._active_work_snapshot()
            self._sync_status_tsv(rows)
            return bool(has_pending)
        except Exception:
            return True

    @staticmethod
    def _pop_frame(buf: bytearray) -> tuple[bytes, bool] | None:
        """Extract one complete Content-Length or newline-delimited JSON-RPC frame from an incremental byte buffer."""
        while True:
            nl = buf.find(b"\n")
            if nl == -1:
                return None
            first = bytes(buf[: nl + 1])
            stripped = first.strip()
            if not stripped:
                del buf[: nl + 1]
                continue
            if stripped.lower().startswith(b"content-length:"):
                sep = buf.find(b"\r\n\r\n")
                sep_len = 4
                alt_sep = buf.find(b"\n\n")
                if alt_sep != -1 and (sep == -1 or alt_sep < sep):
                    sep = alt_sep
                    sep_len = 2
                if sep == -1:
                    return None
                length = int(stripped.split(b":", 1)[1].strip())
                end_pos = sep + sep_len + length
                if len(buf) < end_pos:
                    return None
                body = bytes(buf[sep + sep_len : end_pos])
                del buf[:end_pos]
                return body, True
            del buf[: nl + 1]
            return stripped, False

    def _dispatch_wire_frame(self, raw: bytes, framed: bool, out: Any) -> None:
        try:
            req = json.loads(raw.decode("utf-8"))
        except Exception:
            return
        resp = self.handle_request(req, auto_ack=False)
        if resp is None:
            return
        body = json.dumps(resp, ensure_ascii=False).encode("utf-8")
        out.write((f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body) if framed else (body + b"\n"))
        out.flush()
        if self._pending_ack_keys or self._pending_ack_eids:
            self._commit_acks(self._pending_ack_keys, self._pending_ack_eids)
            self._pending_ack_keys, self._pending_ack_eids = [], []

    def serve_stdio(self) -> None:
        inp, out = sys.stdin.buffer, sys.stdout.buffer
        fd: int | None = None
        try:
            cand_fd = inp.fileno()
            select.select([cand_fd], [], [], 0.0)
            fd = cand_fd
        except Exception:
            fd = None
        if fd is not None:
            buf = bytearray()
            eof = False
            idle_step = 0.5
            next_tick = time.monotonic() + idle_step
            while True:
                frame = self._pop_frame(buf)
                while frame is not None:
                    self._dispatch_wire_frame(frame[0], frame[1], out)
                    idle_step = 0.5
                    if time.monotonic() >= next_tick:
                        busy = self._background_reconcile_tick()
                        idle_step = 0.5 if busy else min(30.0, idle_step * 2.0)
                        next_tick = time.monotonic() + idle_step
                    frame = self._pop_frame(buf)
                if eof:
                    break
                rem_t = max(0.0, next_tick - time.monotonic())
                try:
                    ready, _, _ = select.select([fd], [], [], rem_t)
                except Exception:
                    ready = [fd]
                if not ready:
                    busy = self._background_reconcile_tick()
                    idle_step = 0.5 if busy else min(30.0, idle_step * 2.0)
                    next_tick = time.monotonic() + idle_step
                    continue
                chunk = os.read(fd, 65536)
                if not chunk:
                    eof = True
                    continue
                idle_step = 0.5
                next_tick = min(next_tick, time.monotonic() + idle_step)
                buf.extend(chunk)
            return
        while True:
            line = inp.readline()
            if not line:
                break
            stripped = line.strip()
            if not stripped:
                continue
            if framed := stripped.lower().startswith(b"content-length:"):
                length = int(stripped.split(b":", 1)[1].strip())
                while (hdr := inp.readline()) and hdr not in (b"\r\n", b"\n"):
                    pass
                raw = inp.read(length)
            else:
                raw = stripped
            self._dispatch_wire_frame(raw, framed, out)


def main(argv: list[str] | None = None) -> int:
    from .cli import open_v3_workspace

    ap = argparse.ArgumentParser(prog="gx-v3-mcp", description="GX v3 7-tool MCP stdio server")
    for flag, kw in (
        ("--workspace", {}), ("--run-id", {}), ("--seat-id", {"default": "lead"}), ("--issue", {"default": "default"}),
        ("--opened-event-id", {"type": int, "default": None}), ("--work-dir", {}),
        ("--model", {"default": "gpt-6.3-astra"}), ("--effort", {"default": "max"}), ("--codex-home", {}),
        ("--run-child-detached", {}), ("--run-api-child", {}),
    ):
        ap.add_argument(flag, **kw)
    args = ap.parse_args(argv)
    if args.run_child_detached:
        return _run_detached_child_spec(Path(args.run_child_detached))
    if args.run_api_child:
        sp_doc = json.loads(Path(args.run_api_child).read_text(encoding="utf-8"))
        out_api = _run_api_child_inproc(
            workspace=Path(str(sp_doc["workspace"])), run_id=str(sp_doc["run_id"]), child_seat_id=str(sp_doc["seat_id"]),
            question=str(sp_doc["prompt"]), cwd=(Path(str(sp_doc["work_dir"])) if sp_doc.get("work_dir") else None),
            blind=bool(sp_doc.get("blind", False)), route=sp_doc["route"], opened_event_id=sp_doc.get("opened_event_id"),
        )
        print(json.dumps(out_api, ensure_ascii=False))
        return int(out_api.get("returncode") or 0)
    if not args.workspace:
        ap.error("--workspace is required")
    sess, rid = open_v3_workspace(Path(args.workspace), run_id=args.run_id, work_dir_override=(Path(args.work_dir) if args.work_dir else None))
    try:
        sess.set_child_runner(make_codex_child_runner(workspace=Path(args.workspace).resolve(), run_id=rid, model=args.model, effort=args.effort, codex_home=(Path(args.codex_home) if args.codex_home else None), work_dir=sess.work_dir))
        GXv3MCPServer(sess, seat_id=args.seat_id, issue=args.issue, opened_event_id=args.opened_event_id).serve_stdio()
    finally:
        sess.close()
        sess.store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
