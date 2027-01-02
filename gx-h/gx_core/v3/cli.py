"""Direct CLI entrypoint for GX v3 autonomous scientific research runs (zero p0)."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Mapping, Sequence

from ..v2.artifacts import ArtifactStore
from ..v2.budgets import BudgetLedger
from ..v2.compute import ComputeEngine
from ..v2.gpu_allocator import GpuAllocator
from ..v2.store import open_store
from .agent_loop import OpenAICompatibleLLM, ResearchAgentLoop, SYSTEM_PROMPT_LEAD
from .catalog import V3VerifierRegistry, build_ambient_station_snapshot, v3_limits_provider
from .evidence import fold_with_provenance, scan_all_events
from .mcp_server import _find_codex_bin, _parse_codex_session_id, build_codex_env, build_codex_exec_cmd
from .session import ResearchSession, sync_steer_inbox

DEFAULT_UNLIMITED_BUDGET: dict[str, int] = {
    "job_submissions": 1_000_000, "cpu_seconds": 100_000_000, "gpu_jobs": 100_000,
    "gpu_minutes": 10_000_000, "gpu_seconds": 600_000_000, "wall_seconds": 100_000_000, "memory_mib": 100_000_000,
}


def open_v3_workspace(
    root_dir: Path, *, run_id: str | None = None, project: str = "gx-v3-research",
    create_new_if_completed: bool = False, gpu_slots_db: Path | None = None,
    work_dir_override: Path | None = None,
) -> tuple[ResearchSession, str]:
    root = Path(root_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    store = open_store(root / "project.db")
    arts = ArtifactStore(store, root / "objects")
    budgets = BudgetLedger(store)
    with store.tx():
        if store.conn.execute("SELECT 1 FROM budgets WHERE budget_ref='default'").fetchone() is None:
            budgets.init_budget("default", DEFAULT_UNLIMITED_BUDGET)
        else:
            cur = budgets.state("default")
            if missing := {k: v for k, v in DEFAULT_UNLIMITED_BUDGET.items() if k not in (cur.get("limits") or {})}:
                store.conn.execute("UPDATE budgets SET limits_json=?, spent_json=? WHERE budget_ref='default'", (json.dumps({**(cur.get("limits") or {}), **missing}, sort_keys=True), json.dumps({**(cur.get("spent") or {}), **{k: 0 for k in missing}}, sort_keys=True)))
    slot_db = Path(gpu_slots_db) if gpu_slots_db else Path(os.environ.get("GX_GPU_LOCK_DB") or "/tmp/gx_v3_gpu_slots.db")
    engine = ComputeEngine(store, arts, budgets, root / "jobs", verifier_registry=V3VerifierRegistry(), gpu_allocator=GpuAllocator(slot_db), limits_provider=v3_limits_provider)
    if run_id is None:
        row = store.conn.execute("SELECT run_id, status FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()
        rid = store.create_run(project)["run_id"] if (row is None or (create_new_if_completed and row["status"] != "ACTIVE")) else str(row["run_id"])
    else:
        rid = run_id
    wsub = (store.get_run(rid).get("pins") or {}).get("work_subdir")
    wdir = Path(work_dir_override).resolve() if work_dir_override is not None else ((root / str(wsub)).resolve() if wsub else (root / "work").resolve())
    return ResearchSession(store, arts, budgets, engine, run_id=rid, work_dir=wdir, budget_ref="default"), rid


def _ingest_data_files(sess: ResearchSession, data_files: Sequence[Path]) -> list[dict[str, Any]]:
    from gx_libs.services.continuation import ingest_data_files
    return ingest_data_files(sess.store, sess.artifacts, sess.run_id, sess.work_dir, data_files)


def _ensure_materialized_acquisitions(sess: ResearchSession) -> list[dict[str, Any]]:
    from gx_libs.services.continuation import ensure_materialized_acquisitions
    return ensure_materialized_acquisitions(sess.store, sess.artifacts, sess.run_id, sess.work_dir)


def _materialize_ancestor_valid_sources(sess: ResearchSession) -> str | None:
    from gx_libs.services.continuation import materialize_ancestor_valid_sources
    return materialize_ancestor_valid_sources(sess.store, sess.artifacts, sess.run_id, sess.work_dir, sess._ancestor_run_ids())


def continue_v3_run(
    root_dir: Path, *, from_run_id: str | None = None, data_files: Sequence[str | Path] = (),
    project: str = "gx-v3-research", gpu_slots_db: Path | None = None,
) -> tuple[ResearchSession, str, dict[str, Any]]:
    from gx_libs.services.continuation import continue_v3_run as _cont
    return _cont(root_dir, open_workspace_fn=open_v3_workspace, from_run_id=from_run_id, data_files=data_files, project=project, gpu_slots_db=gpu_slots_db)


def _format_continue_context(sess: ResearchSession, cinfo: Mapping[str, Any]) -> str:
    from gx_libs.services.continuation import format_continue_context
    return format_continue_context(sess.store, sess.artifacts, sess.run_id, sess.work_dir, sess._ancestor_run_ids(), cinfo)


def _read_only_watch_snapshot(workspace: Path, *, run_id: str | None = None) -> dict[str, Any]:
    from gx_libs.services.continuation import read_only_watch_snapshot
    return read_only_watch_snapshot(workspace, run_id=run_id)


def _capture_turn_deliverables(workspace: Path, run_id: str, work_dir: Path, out_file: Path | None) -> None:
    from gx_libs.services.continuation import capture_turn_deliverables
    capture_turn_deliverables(workspace, run_id, work_dir, out_file, open_workspace_fn=open_v3_workspace)


def _format_initial_data_header(ing: Sequence[Mapping[str, Any]]) -> str:
    if not ing:
        return ""
    parts = [f"{e.get('rel_path') or e.get('name')} ({e.get('ref')})" for e in ing]
    return "Sealed Initial Data: " + ", ".join(parts) + "\n"


def _pump_codex_stream(
    src: Any, dst: Any, io_lock: threading.Lock, thread_id_box: list[str | None], *, is_err: bool = False
) -> None:
    """Forward child stdout/stderr while keeping Codex's two-line `tokens used\\n<N>` pair atomic."""
    pending_tok_hdr: str | None = None
    for line in src:
        if is_err and pending_tok_hdr is None and line.strip().lower() == "tokens used":
            pending_tok_hdr = line
            continue
        chunk = (pending_tok_hdr + line) if pending_tok_hdr is not None else line
        pending_tok_hdr = None
        with io_lock:
            dst.write(chunk)
            dst.flush()
        if thread_id_box[0] is None and (tid := _parse_codex_session_id(line, "")):
            thread_id_box[0] = tid
    if pending_tok_hdr is not None:
        with io_lock:
            dst.write(pending_tok_hdr)
            dst.flush()


def _launch_codex_brain(
    sess: ResearchSession, *, workspace: Path, rid: str, prompt_body: str, model: str, effort: str,
    codex_home: str | None = None, out_file: str | None = None, extra_header: str = "",
) -> int:
    codex_bin = _find_codex_bin()
    if not codex_bin:
        raise SystemExit("codex binary not found; set GX_CODEX_BIN or install codex")
    ws, wdir = Path(workspace).resolve(), sess.work_dir.resolve()
    chome = Path(codex_home).resolve() if codex_home else None
    if out_file:
        ofile = Path(out_file).resolve()
    else:
        meta_dir = (ws / "runs_meta").resolve()
        meta_dir.mkdir(parents=True, exist_ok=True)
        ofile = meta_dir / f"{rid}_final_response.md"
    station_snap = build_ambient_station_snapshot(
        sess.catalog,
        gpu_allocator=sess.engine.gpu_allocator,
        task=prompt_body,
        store=sess.store,
        run_id=rid,
    )
    sess.close()
    sess.store.close()
    full_prompt = f"{SYSTEM_PROMPT_LEAD}\n\nWorkspace: {wdir} | Run: {rid} | Effort: {effort}\n{station_snap}\n{extra_header}\n---\nResearch Task:\n{prompt_body}"
    env = build_codex_env(codex_home=chome, extra={"GX_STEER_INBOX": str(wdir / ".gx_steer.inbox")})
    grace_s, thread_id_box, next_prompt, pending_ack_msgs, session_mode, last_rc = float(os.environ.get("GX_STEER_GRACE_SECONDS") or "1.5"), [None], full_prompt, [], None, 0
    st_watch = open_store(ws / "project.db")
    try:
        while next_prompt is not None:
            cmd, _ = build_codex_exec_cmd(codex_bin=codex_bin, workspace=ws, run_id=rid, seat_id="lead", cwd=wdir, model=model, effort=effort, codex_home=chome, blind=False, out_file=ofile, session_mode=session_mode, target_session_id=thread_id_box[0])
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
            assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
            stdin_ok = True
            try:
                proc.stdin.write(next_prompt)
                proc.stdin.close()
            except OSError:
                stdin_ok = False
            next_prompt, cur_turn_acks, pending_ack_msgs = None, list(pending_ack_msgs), []
            io_lock = threading.Lock()
            t_out = threading.Thread(target=_pump_codex_stream, args=(proc.stdout, sys.stdout, io_lock, thread_id_box), kwargs={"is_err": False}, daemon=True)
            t_err = threading.Thread(target=_pump_codex_stream, args=(proc.stderr, sys.stderr, io_lock, thread_id_box), kwargs={"is_err": True}, daemon=True)
            t_out.start()
            t_err.start()
            first_seen, in_flight_eids, interrupted_for_steer = {}, {int(m["event_id"]) for m in cur_turn_acks}, False
            while proc.poll() is None:
                time.sleep(0.25)
                pi_msgs, now_m = sync_steer_inbox(wdir, st_watch, rid, target_seat="lead"), time.monotonic()
                new_msgs = [m for m in pi_msgs if int(m["event_id"]) not in in_flight_eids]
                for m in new_msgs:
                    first_seen.setdefault(m["event_id"], now_m)
                if any((now_m - first_seen.get(m["event_id"], now_m)) >= grace_s for m in new_msgs) and thread_id_box[0]:
                    for sig_act in (lambda: (proc.send_signal(signal.SIGTERM), proc.wait(timeout=3.0)), lambda: (proc.kill(), proc.wait(timeout=5.0)) if proc.poll() is None else None):
                        try:
                            sig_act()
                        except Exception:
                            pass
                    interrupted_for_steer = proc.poll() is not None
                    break
            t_out.join(timeout=2.0)
            t_err.join(timeout=2.0)
            for strm in (proc.stdout, proc.stderr):
                try:
                    strm.close()
                except Exception:
                    pass
            exited = proc.returncode is not None
            last_rc = int(proc.returncode) if exited else -1
            if cur_turn_acks and stdin_ok and exited and last_rc == 0 and not interrupted_for_steer:
                for m in cur_turn_acks:
                    st_watch.ack(m["idempotency_key"])
                sync_steer_inbox(wdir, st_watch, rid, target_seat="lead")
            if exited and thread_id_box[0]:
                if (rem_msgs := sync_steer_inbox(wdir, st_watch, rid, target_seat="lead")) and (interrupted_for_steer or last_rc == 0):
                    lines_st = [f"- [#{m['event_id']} to={m['to']}] {m['text']}" + (f" (refs={m['refs']})" if m.get("refs") else "") for m in rem_msgs]
                    next_prompt = "[PI Live Steering]:\n" + "\n".join(lines_st) + "\n\nAcknowledge and adapt your ongoing research accordingly (any detached GPU jobs remain intact)."
                    pending_ack_msgs, session_mode = rem_msgs, "resume"
    finally:
        st_watch.close()
    if last_rc == 0:
        _capture_turn_deliverables(ws, rid, wdir, ofile)
    return last_rc


def _dispatch_brain(
    sess: ResearchSession,
    *,
    workspace: Path,
    rid: str,
    prompt_body: str,
    req_model: str | None,
    req_effort: str | None,
    default_backend: str,
    force_backend: str | None = None,
    base_url: str | None = None,
    codex_home: str | None = None,
    out_file: str | None = None,
    max_turns: int | None = None,
    extra_header: str = "",
) -> int:
    from .mcp_server import resolve_model_route
    rt = resolve_model_route(
        req_model, req_effort,
        default_effort=("max" if (force_backend or default_backend) == "codex" else "high"),
        default_backend=default_backend,
        force_backend=force_backend,
    )
    if rt["backend"] == "codex":
        return _launch_codex_brain(
            sess, workspace=workspace, rid=rid, prompt_body=prompt_body,
            model=str(rt["model"]), effort=str(rt["effort"]),
            codex_home=codex_home, out_file=out_file, extra_header=extra_header,
        )
    api_key = os.environ.get(str(rt.get("api_key_env") or "")) if rt.get("api_key_env") else None
    llm = OpenAICompatibleLLM(model=str(rt["model"]), api_key=api_key, base_url=base_url or rt.get("base_url"), effort=rt.get("effort"))
    full_prompt = f"{extra_header}\n{prompt_body}".strip() if extra_header else prompt_body
    print(json.dumps(ResearchAgentLoop(sess, llm).run(full_prompt, max_turns=max_turns), ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gx-v3", description="GX v3 Codex-Native Autonomous Scientific Research CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)
    ps = {nm: sub.add_parser(nm, help=hp) for nm, hp in (
        ("run", "Start or resume via OpenAI-compatible Chat API"),
        ("codex-run", "Run GX v3 driven by native Codex/Kimi brain via 7-tool MCP"),
        ("continue", "Continue an active Run or start a linked follow-up Run"),
        ("status", "Inspect current run status, jobs, and Hypothesis Board"),
        ("steer", "Send a live steering message from PI into the run"),
        ("run-cmd", "Run a native shell/Python command via detached engine"),
        ("watch", "Read-only live observer for Run, GPU slots, jobs, and events"),
    )}
    for p_sub in ps.values():
        p_sub.add_argument("--workspace", required=True)
    for nm in ("run", "codex-run", "continue"):
        for fl, kw in (("--prompt", {}), ("--prompt-file", {}), ("--data", {"action": "append", "default": []})):
            ps[nm].add_argument(fl, **kw)
    for nm in ("run", "codex-run", "status", "steer", "run-cmd", "watch"):
        ps[nm].add_argument("--run-id")
    for nm in ("codex-run", "continue"):
        for fl, kw in (("--model", {"default": None}), ("--effort", {"default": None}), ("--codex-home", {}), ("--out-file", {})):
            ps[nm].add_argument(fl, **kw)
    for nm, fl, kw in (
        ("run", "--model", {"default": None}), ("run", "--effort", {"default": None}), ("run", "--base-url", {}), ("run", "--codex-home", {}), ("run", "--out-file", {}), ("run", "--max-turns", {"type": int, "default": None}),
        ("codex-run", "--base-url", {}), ("codex-run", "--max-turns", {"type": int, "default": None}),
        ("continue", "--from-run", {}), ("continue", "--backend", {"choices": ["codex", "api"], "default": None}), ("continue", "--base-url", {}), ("continue", "--init-only", {"action": "store_true"}),
        ("steer", "--text", {"required": True}), ("steer", "--cancel-jobs", {"action": "store_true"}),
        ("run-cmd", "--gpus", {"type": int, "default": 0}), ("run-cmd", "--bg", {"action": "store_true"}), ("run-cmd", "--cwd", {}), ("run-cmd", "--timeout", {"type": float, "default": None}), ("run-cmd", "cmd_argv", {"nargs": argparse.REMAINDER}),
        ("watch", "--interval", {"type": float, "default": 1.0}), ("watch", "--once", {"action": "store_true"}),
    ):
        ps[nm].add_argument(fl, **kw)

    args = parser.parse_args(argv)
    if args.cmd in ("run", "codex-run", "continue") and (os.environ.get("GX_STATION_HOME") or os.environ.get("GX_GLOBAL_CACHE")) and "GX_AUTO_REUSE" not in os.environ:
        os.environ["GX_AUTO_REUSE"] = "1"
    if args.cmd == "watch":
        last_sig = None
        while True:
            snap = _read_only_watch_snapshot(Path(args.workspace), run_id=args.run_id)
            if (sig := json.dumps(snap, ensure_ascii=False, sort_keys=True)) != last_sig or args.once:
                print(json.dumps(snap, ensure_ascii=False), flush=True)
                last_sig = sig
            if args.once or snap.get("status") in ("COMPLETED", "FAILED", "CANCELLED") or "error" in snap:
                return 0
            time.sleep(max(0.2, float(args.interval)))
    prompt_body = Path(args.prompt_file).read_text(encoding="utf-8") if getattr(args, "prompt_file", None) else (getattr(args, "prompt", None) or "")
    if args.cmd == "continue":
        if not args.init_only and not prompt_body.strip():
            raise SystemExit("continue requires --prompt, --prompt-file, or --init-only")
        sess, rid, cinfo = continue_v3_run(Path(args.workspace), from_run_id=args.from_run, data_files=args.data)
        try:
            if args.init_only:
                print(json.dumps({"run_id": rid, "work_dir": str(sess.work_dir), **cinfo}, ensure_ascii=False, indent=2))
                return 0
            shown_data = list(cinfo.get("ingested_data") or ()) or _ensure_materialized_acquisitions(sess)
            extra_hdr = (f"Continued From Run: {cinfo['parent_run_id']}\n" if cinfo.get("parent_run_id") else "") + _format_continue_context(sess, cinfo) + (f"Newly Sealed Follow-Up Data: {json.dumps(shown_data, ensure_ascii=False)}\n" if shown_data else "")
            return _dispatch_brain(
                sess, workspace=Path(args.workspace), rid=rid, prompt_body=prompt_body,
                req_model=args.model, req_effort=args.effort, default_backend=(args.backend or "codex"),
                force_backend=args.backend, base_url=args.base_url, codex_home=args.codex_home,
                out_file=args.out_file, extra_header=extra_hdr,
            )
        finally:
            try:
                sess.close()
                sess.store.close()
            except Exception:
                pass

    init_data_paths = [Path(df).resolve() for df in (getattr(args, "data", None) or ()) if args.cmd in ("run", "codex-run")]
    for dp in init_data_paths:
        if not dp.is_file():
            raise FileNotFoundError(f"{args.cmd} --data file not found: {dp}")
    if args.cmd == "codex-run" and not prompt_body.strip():
        raise SystemExit("codex-run requires --prompt or --prompt-file")

    sess, rid = open_v3_workspace(Path(args.workspace), run_id=args.run_id, create_new_if_completed=(args.cmd in ("run", "codex-run") and args.run_id is None))
    try:
        if args.cmd == "status":
            sess.engine.reconcile(run_id=rid)
            board = fold_with_provenance(sess.store, sess.artifacts, rid)
            print(json.dumps({"run": sess.store.get_run(rid), "in_flight_jobs": board["in_flight_jobs"], "terminal_jobs": list(board["terminal_jobs"].keys()), "issues": board["issues"], "milestones": board["sealed_milestones"]}, ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "steer":
            loop_st = ResearchAgentLoop(sess, llm=lambda *a, **kw: {})
            eid = loop_st.send_pi_message(args.text, cancel_jobs=False)
            cancel_rep = loop_st.cancel_active_jobs(reason="pi_urgent_cancel") if args.cancel_jobs else None
            print(json.dumps({"queued": True, "delivered": True, "run_id": rid, "event_id": eid, "cancel_jobs": bool(args.cancel_jobs), **(cancel_rep or {})}))
            return 0 if not (cancel_rep and cancel_rep["failed_cancels"]) else 1
        if args.cmd == "run-cmd":
            raw_argv = list(args.cmd_argv or ())
            raw_argv = raw_argv[1:] if raw_argv and raw_argv[0] == "--" else raw_argv
            if not raw_argv:
                raise SystemExit("run-cmd requires a command after --")
            for m in sync_steer_inbox(sess.work_dir, sess.store, rid):
                print(f"[GX PI STEER #{m['event_id']}]: {m['text']}", file=sys.stderr)
            out_rc = sess.gx_exec(raw_argv[0] if len(raw_argv) == 1 else shlex.join(raw_argv), cwd=args.cwd, timeout_seconds=args.timeout, gpus=(int(args.gpus) if args.gpus > 0 else None), bg=bool(args.bg or args.gpus > 0))
            print(json.dumps(out_rc, ensure_ascii=False, indent=2))
            return 0 if out_rc.get("status") in ("SUCCEEDED", "RUNNING", "QUEUED") or out_rc.get("returncode") == 0 else 1
        extra_hdr = _format_initial_data_header(ing) if (ing := _ingest_data_files(sess, init_data_paths)) else ""
        if args.cmd == "codex-run":
            return _dispatch_brain(
                sess, workspace=Path(args.workspace), rid=rid, prompt_body=prompt_body,
                req_model=args.model, req_effort=args.effort, default_backend="codex",
                base_url=args.base_url, codex_home=args.codex_home, out_file=args.out_file,
                max_turns=args.max_turns, extra_header=extra_hdr,
            )
        if args.cmd == "run":
            if not prompt_body.strip() and not any(ev["kind"] == "agent.message" for ev in scan_all_events(sess.store, rid)):
                raise SystemExit("run requires --prompt or --prompt-file for a new run")
            return _dispatch_brain(
                sess, workspace=Path(args.workspace), rid=rid, prompt_body=prompt_body,
                req_model=args.model, req_effort=args.effort, default_backend="api",
                base_url=args.base_url, codex_home=args.codex_home, out_file=args.out_file,
                max_turns=args.max_turns, extra_header=extra_hdr,
            )
    finally:
        sess.close()
        sess.store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
