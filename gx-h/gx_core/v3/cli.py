"""Direct CLI entrypoint for GX v3 autonomous scientific research runs (zero p0)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from ..v2.artifacts import ArtifactStore
from ..v2.budgets import BudgetLedger
from ..v2.compute import ComputeEngine
from ..v2.store import open_store
from ..v2.verifier import VerifierRegistry
from .agent_loop import OpenAICompatibleLLM, ResearchAgentLoop
from .evidence import fold, scan_all_events
from .session import ResearchSession


def open_v3_workspace(root_dir: Path, *, run_id: str | None = None, project: str = "gx-v3-research") -> tuple[ResearchSession, str]:
    root = Path(root_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    store = open_store(root / "project.db")
    arts = ArtifactStore(store, root / "objects")
    budgets = BudgetLedger(store)
    if store.conn.execute("SELECT 1 FROM budgets WHERE budget_ref='default'").fetchone() is None:
        budgets.init_budget("default", {"job_submissions": 100_000, "cpu_seconds": 10_000_000})
    vreg = VerifierRegistry()
    engine = ComputeEngine(store, arts, budgets, root / "jobs", verifier_registry=vreg)
    if run_id is None:
        row = store.conn.execute("SELECT run_id FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()
        rid = str(row["run_id"]) if row else store.create_run(project)["run_id"]
    else:
        rid = run_id
    sess = ResearchSession(store, arts, budgets, engine, run_id=rid, work_dir=root / "work", budget_ref="default")
    return sess, rid


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gx-v3", description="GX v3 Codex-Native Autonomous Scientific Research CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="Start or resume an autonomous research run")
    p_run.add_argument("--workspace", required=True, help="Workspace directory (holds project.db, work/, objects/, jobs/)")
    p_run.add_argument("--prompt", help="Direct prompt string")
    p_run.add_argument("--prompt-file", help="Path to prompt file")
    p_run.add_argument("--model", required=True, help="LLM model name")
    p_run.add_argument("--base-url", help="OpenAI-compatible base URL (routed via Clash proxy)")
    p_run.add_argument("--run-id", help="Resume an existing run_id")
    p_run.add_argument("--max-turns", type=int, default=None, help="Optional turn cap (default: unlimited)")

    p_st = sub.add_parser("status", help="Inspect current run status, jobs, and Hypothesis Board")
    p_st.add_argument("--workspace", required=True)
    p_st.add_argument("--run-id")

    p_steer = sub.add_parser("steer", help="Send a live steering message from PI into the run")
    p_steer.add_argument("--workspace", required=True)
    p_steer.add_argument("--text", required=True)
    p_steer.add_argument("--run-id")

    args = parser.parse_args(argv)
    sess, rid = open_v3_workspace(Path(args.workspace), run_id=args.run_id)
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
        if args.cmd == "run":
            prompt = Path(args.prompt_file).read_text(encoding="utf-8") if args.prompt_file else (args.prompt or "")
            if not prompt.strip():
                raise SystemExit("run requires --prompt or --prompt-file")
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
