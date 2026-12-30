"""Direct CLI entrypoint for GX v3 autonomous scientific research runs (zero p0)."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

from ..v2.artifacts import ArtifactStore
from ..v2.budgets import BudgetLedger
from ..v2.compute import ComputeEngine
from ..v2.gpu_allocator import GpuAllocator
from ..v2.store import open_store
from .agent_loop import OpenAICompatibleLLM, ResearchAgentLoop, SYSTEM_PROMPT_LEAD
from .catalog import V3VerifierRegistry
from .evidence import fold, scan_all_events
from .mcp_server import _find_codex_bin
from .session import CLASH_HTTP_PROXY, CLASH_SOCKS_PROXY, ResearchSession

DEFAULT_UNLIMITED_BUDGET: dict[str, int] = {
    "job_submissions": 1_000_000,
    "cpu_seconds": 100_000_000,
    "gpu_jobs": 100_000,
    "gpu_minutes": 10_000_000,
    "gpu_seconds": 600_000_000,
    "wall_seconds": 100_000_000,
    "memory_mib": 100_000_000,
}


def open_v3_workspace(
    root_dir: Path,
    *,
    run_id: str | None = None,
    project: str = "gx-v3-research",
    create_new_if_completed: bool = False,
    gpu_slots_db: Path | None = None,
) -> tuple[ResearchSession, str]:
    root = Path(root_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    store = open_store(root / "project.db")
    arts = ArtifactStore(store, root / "objects")
    budgets = BudgetLedger(store)
    if store.conn.execute("SELECT 1 FROM budgets WHERE budget_ref='default'").fetchone() is None:
        budgets.init_budget("default", DEFAULT_UNLIMITED_BUDGET)
    else:
        # Ensure upgraded workspaces also permit GPU resources without blocking real bio folding!
        cur = budgets.state("default")
        missing = {k: v for k, v in DEFAULT_UNLIMITED_BUDGET.items() if k not in (cur.get("limits") or {})}
        if missing:
            merged_lim = {**(cur.get("limits") or {}), **missing}
            merged_sp = {**(cur.get("spent") or {}), **{k: 0 for k in missing}}
            with store.tx():
                store.conn.execute(
                    "UPDATE budgets SET limits_json=?, spent_json=? WHERE budget_ref='default'",
                    (json.dumps(merged_lim, sort_keys=True), json.dumps(merged_sp, sort_keys=True)),
                )
    vreg = V3VerifierRegistry()
    slot_db = Path(gpu_slots_db) if gpu_slots_db else Path(os.environ.get("GX_GPU_LOCK_DB") or "/tmp/gx_v3_gpu_slots.db")
    gpu_alloc = GpuAllocator(slot_db)
    engine = ComputeEngine(store, arts, budgets, root / "jobs", verifier_registry=vreg, gpu_allocator=gpu_alloc)
    if run_id is None:
        row = store.conn.execute("SELECT run_id, status FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()
        if row is None or (create_new_if_completed and row["status"] != "ACTIVE"):
            rid = store.create_run(project)["run_id"]
        else:
            rid = str(row["run_id"])
    else:
        rid = run_id
    sess = ResearchSession(store, arts, budgets, engine, run_id=rid, work_dir=root / "work", budget_ref="default")
    return sess, rid


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gx-v3", description="GX v3 Codex-Native Autonomous Scientific Research CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="Start or resume an autonomous research run via OpenAI-compatible Chat API")
    p_run.add_argument("--workspace", required=True, help="Workspace directory (holds project.db, work/, objects/, jobs/)")
    p_run.add_argument("--prompt", help="Direct prompt string (optional when resuming an active run)")
    p_run.add_argument("--prompt-file", help="Path to prompt file")
    p_run.add_argument("--model", required=True, help="LLM model name")
    p_run.add_argument("--base-url", help="OpenAI-compatible base URL (routed via Clash proxy)")
    p_run.add_argument("--run-id", help="Resume an existing run_id")
    p_run.add_argument("--max-turns", type=int, default=None, help="Optional turn cap (default: unlimited)")

    p_crun = sub.add_parser("codex-run", help="Run GX v3 driven by native Codex OAuth / Kimi brain via 7-tool MCP server")
    p_crun.add_argument("--workspace", required=True, help="Workspace directory")
    p_crun.add_argument("--prompt", help="Direct prompt string")
    p_crun.add_argument("--prompt-file", help="Path to prompt file")
    p_crun.add_argument("--model", default="gpt-6.3-astra", help="Model name (e.g. gpt-6.3-astra or k3.1-pro)")
    p_crun.add_argument("--effort", default="max", help="Reasoning effort (low|medium|high|max)")
    p_crun.add_argument("--codex-home", help="CODEX_HOME path (e.g. gx/codex-homes/oauth or gx/codex-homes/kimi)")
    p_crun.add_argument("--run-id", help="Resume an existing run_id")
    p_crun.add_argument("--out-file", help="Optional path to save final assistant output")

    p_st = sub.add_parser("status", help="Inspect current run status, jobs, and Hypothesis Board")
    p_st.add_argument("--workspace", required=True)
    p_st.add_argument("--run-id")

    p_steer = sub.add_parser("steer", help="Send a live steering message from PI into the run")
    p_steer.add_argument("--workspace", required=True)
    p_steer.add_argument("--text", required=True)
    p_steer.add_argument("--run-id")

    args = parser.parse_args(argv)
    sess, rid = open_v3_workspace(
        Path(args.workspace),
        run_id=args.run_id,
        create_new_if_completed=(args.cmd in ("run", "codex-run") and args.run_id is None),
    )
    try:
        if args.cmd == "status":
            sess.engine.reconcile(run_id=rid)
            board = fold(scan_all_events(sess.store, rid), primary_run_id=rid)
            run_row = sess.store.get_run(rid)
            print(json.dumps({"run": run_row, "in_flight_jobs": board["in_flight_jobs"], "terminal_jobs": list(board["terminal_jobs"].keys()), "issues": board["issues"], "milestones": board["sealed_milestones"]}, ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "steer":
            eid = ResearchAgentLoop(sess, llm=lambda *a, **kw: {}).send_pi_message(args.text)
            print(json.dumps({"delivered": True, "run_id": rid, "event_id": eid}))
            return 0
        if args.cmd == "codex-run":
            prompt_body = Path(args.prompt_file).read_text(encoding="utf-8") if args.prompt_file else (args.prompt or "")
            if not prompt_body.strip():
                raise SystemExit("codex-run requires --prompt or --prompt-file")
            codex_bin = _find_codex_bin()
            if not codex_bin:
                raise SystemExit("codex binary not found; set GX_CODEX_BIN or install codex")
            ws = Path(args.workspace).resolve()
            wdir = (ws / "work").resolve()
            hroot = Path(__file__).resolve().parents[2]
            py_path = f"{hroot.parent}:{hroot}"
            mcp_args = [
                "-B", "-m", "gx_core.v3.mcp_server",
                "--workspace", str(ws),
                "--run-id", rid,
                "--seat-id", "lead",
                "--model", args.model,
                "--effort", args.effort,
            ]
            if args.codex_home:
                mcp_args.extend(["--codex-home", str(Path(args.codex_home).resolve())])
            # Release our workspace handles BEFORE launching Codex MCP server on the same SQLite DB
            sess.close()
            sess.store.close()
            full_prompt = (
                f"{SYSTEM_PROMPT_LEAD}\n\n"
                f"Workspace: {wdir}\nRun ID: {rid}\n"
                f"Use the `gx_v3` MCP server tools (`gx_find`, `gx_run`, `gx_exec`, `gx_fetch`, `gx_delegate`, `gx_send`, `gx_publish`) "
                f"for all scientific tool execution, provenance, hypothesis tracking, blind reviews, and milestone publication.\n\n"
                f"---\nResearch Task:\n{prompt_body}"
            )
            env = {
                **os.environ,
                "PYTHONDONTWRITEBYTECODE": "1",
                "HTTP_PROXY": os.environ.get("HTTP_PROXY") or CLASH_HTTP_PROXY,
                "HTTPS_PROXY": os.environ.get("HTTPS_PROXY") or CLASH_HTTP_PROXY,
                "ALL_PROXY": os.environ.get("ALL_PROXY") or CLASH_SOCKS_PROXY,
                "NO_PROXY": "localhost,127.0.0.1,::1",
            }
            if args.codex_home:
                env["CODEX_HOME"] = str(Path(args.codex_home).resolve())
            cmd = [
                codex_bin, "exec", "--dangerously-bypass-approvals-and-sandbox", "--ephemeral", "--skip-git-repo-check",
                "-m", args.model,
                "-c", f'model_reasoning_effort="{args.effort}"',
                "-c", f"mcp_servers.gx_v3.command={json.dumps(sys.executable)}",
                "-c", f"mcp_servers.gx_v3.args={json.dumps(mcp_args)}",
                "-c", f"mcp_servers.gx_v3.env.PYTHONPATH={json.dumps(py_path)}",
                "-c", 'mcp_servers.gx_v3.env.PYTHONDONTWRITEBYTECODE="1"',
                "-c", 'mcp_servers.gx_v3.default_tools_approval_mode="approve"',
                "-C", str(wdir),
            ]
            if args.out_file:
                cmd.extend(["-o", str(Path(args.out_file).resolve())])
            cmd.append("-")
            proc = subprocess.run(cmd, input=full_prompt, text=True, env=env)
            return int(proc.returncode)
        if args.cmd == "run":
            prompt = Path(args.prompt_file).read_text(encoding="utf-8") if args.prompt_file else (args.prompt or "")
            has_history = any(ev["kind"] == "agent.message" for ev in scan_all_events(sess.store, rid))
            if not prompt.strip() and not has_history:
                raise SystemExit("run requires --prompt or --prompt-file for a new run")
            llm = OpenAICompatibleLLM(model=args.model, base_url=args.base_url)
            loop = ResearchAgentLoop(sess, llm)
            out = loop.run(prompt, max_turns=args.max_turns)
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
    finally:
        sess.close()
        sess.store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
