"""Direct CLI entrypoint for GX v3 autonomous scientific research runs (zero p0)."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any, Sequence

from ..domain import ids
from ..v2.artifacts import ArtifactStore
from ..v2.budgets import BudgetLedger
from ..v2.compute import ComputeEngine
from ..v2.gpu_allocator import GpuAllocator
from ..v2.store import open_store, strict_json_loads
from .agent_loop import OpenAICompatibleLLM, ResearchAgentLoop, SYSTEM_PROMPT_LEAD
from .catalog import V3VerifierRegistry
from .evidence import fold_with_provenance, scan_all_events
from .mcp_server import _find_codex_bin, build_codex_env, build_codex_exec_cmd
from .session import ResearchSession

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
    with store.tx():
        if store.conn.execute("SELECT 1 FROM budgets WHERE budget_ref='default'").fetchone() is None:
            budgets.init_budget("default", DEFAULT_UNLIMITED_BUDGET)
        else:
            # Ensure upgraded workspaces also permit GPU resources without blocking real bio folding!
            cur = budgets.state("default")
            missing = {k: v for k, v in DEFAULT_UNLIMITED_BUDGET.items() if k not in (cur.get("limits") or {})}
            if missing:
                merged_lim = {**(cur.get("limits") or {}), **missing}
                merged_sp = {**(cur.get("spent") or {}), **{k: 0 for k in missing}}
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
    run_row = store.get_run(rid)
    wsub = (run_row.get("pins") or {}).get("work_subdir")
    wdir = (root / str(wsub)).resolve() if wsub else (root / "work").resolve()
    sess = ResearchSession(store, arts, budgets, engine, run_id=rid, work_dir=wdir, budget_ref="default")
    return sess, rid


def _safe_file_matches_sha(path: Path, expected_sha: str) -> bool | None:
    """Return True if readable regular file matches expected_sha, False if path does not exist, None if obstructed/unreadable/mismatch."""
    try:
        if not path.exists():
            return False
        if not path.is_file():
            return None
        if not expected_sha:
            return True
        return True if hashlib.sha256(path.read_bytes()).hexdigest() == expected_sha else None
    except OSError:
        return None


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    """Atomically write bytes via sibling temp file + os.replace so concurrent readers NEVER see a truncated file."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".gx_tmp.{os.getpid()}.{hashlib.sha256(data).hexdigest()[:12]}.part"
    try:
        tmp.write_bytes(data)
        os.replace(tmp, dest)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _dir_traversable(path: Path) -> bool:
    """Check whether directory is traversable under effective UID without spinning on EACCES."""
    try:
        # Use raw string `<path>/.` so Path normalization does NOT strip `.`!
        os.stat(f"{os.fspath(path)}{os.sep}.")
        return True
    except OSError:
        return False


def _bounded_candidate_rel(stem: str, suffix: str, tag: str | None) -> str:
    """Build a data/<name> path clamped safely under Linux's 255-byte NAME_MAX."""
    if tag is None:
        raw_name = f"{stem}{suffix}"
        if len(raw_name.encode("utf-8")) <= 245:
            return f"data/{raw_name}"
        tag = "x"
    sfx_b = suffix.encode("utf-8")
    tail = f"_{tag}".encode("utf-8") + sfx_b
    max_stem_b = max(1, 240 - len(tail))
    stem_b = stem.encode("utf-8")[:max_stem_b]
    safe_stem = stem_b.decode("utf-8", errors="ignore") or "data"
    return f"data/{safe_stem}_{tag}{suffix}"


def _reserved_rel_owners(events: list[dict[str, Any]]) -> dict[str, set[str]]:
    """Map every recorded rel_path across source.acquired & source.materialized to the set of artifact refs owning it."""
    owners: dict[str, set[str]] = {}
    for ev in events:
        if ev.get("kind") in ("source.acquired", "source.materialized"):
            p = ev.get("payload") or {}
            rp = str(p.get("rel_path") or "")
            rf = str(p.get("ref") or "")
            if rp and rf:
                owners.setdefault(rp, set()).add(rf)
    return owners


def continue_v3_run(
    root_dir: Path,
    *,
    from_run_id: str | None = None,
    data_files: Sequence[str | Path] = (),
    project: str = "gx-v3-research",
    gpu_slots_db: Path | None = None,
) -> tuple[ResearchSession, str, dict[str, Any]]:
    """Thin Linked-Run continuation: resumes ACTIVE run or creates an immutable-parent linked child Run + seals new data."""
    resolved_data: list[Path] = []
    for df in data_files:
        src = Path(df).resolve()
        if not src.is_file():
            raise FileNotFoundError(f"continue --data file not found: {src}")
        resolved_data.append(src)
    root = Path(root_dir).resolve()
    sess0, base_rid = open_v3_workspace(root, run_id=from_run_id, project=project, create_new_if_completed=False, gpu_slots_db=gpu_slots_db)
    store = sess0.store
    base_row = store.get_run(base_rid)
    info: dict[str, Any] = {"parent_run_id": None, "resumed": False, "ingested_data": []}
    target_rid = base_rid

    if base_row["status"] == "ACTIVE":
        pins_cur = dict(base_row.get("pins") or {})
        info["resumed"] = True
        info["parent_run_id"] = pins_cur.get("continued_from")
        # Repair incomplete child pin if an interrupted earlier version left a linked child without work_subdir
        if pins_cur.get("continued_from") and not pins_cur.get("work_subdir"):
            pins_cur["work_subdir"] = f"work_runs/{base_rid}"
            with store.tx():
                store.conn.execute("UPDATE runs SET pins_json=? WHERE run_id=?", (json.dumps(pins_cur, sort_keys=True), base_rid))
            sess0.close()
            sess0.store.close()
            sess, target_rid = open_v3_workspace(root, run_id=base_rid, project=project, gpu_slots_db=gpu_slots_db)
        else:
            sess = sess0
    else:
        # Atomic single-transaction active-child lookup OR linked child creation (prevents double-child & missing work_subdir races!)
        with store.tx():
            active_child: str | None = None
            active_pins: dict[str, Any] = {}
            for r in store.conn.execute("SELECT run_id, pins_json FROM runs WHERE status='ACTIVE' ORDER BY rowid DESC").fetchall():
                pins = strict_json_loads(r["pins_json"], require_object=True) if r["pins_json"] else {}
                if pins.get("continued_from") == base_rid:
                    active_child = str(r["run_id"])
                    active_pins = pins
                    break
            if active_child is not None:
                target_rid = active_child
                if not active_pins.get("work_subdir"):
                    active_pins["work_subdir"] = f"work_runs/{active_child}"
                    store.conn.execute("UPDATE runs SET pins_json=? WHERE run_id=?", (json.dumps(active_pins, sort_keys=True), active_child))
                info["parent_run_id"] = base_rid
                info["resumed"] = True
            else:
                # Prefer the actual Lead final=True milestone over any later non-final child report!
                lead_final_row = None
                fallback_ms_row = None
                for mr in store.conn.execute(
                    "SELECT event_id, actor, payload_json FROM events WHERE run_id=? AND kind='milestone.sealed' ORDER BY event_id DESC",
                    (base_rid,),
                ).fetchall():
                    mp_m = strict_json_loads(mr["payload_json"], require_object=True)
                    if fallback_ms_row is None:
                        fallback_ms_row = (int(mr["event_id"]), mp_m)
                    if str(mr["actor"]) == "lead" and bool(mp_m.get("final")):
                        lead_final_row = (int(mr["event_id"]), mp_m)
                        break
                chosen_ms = lead_final_row or fallback_ms_row
                child_id = ids.new_id("run")
                pins_new: dict[str, Any] = {"continued_from": base_rid, "work_subdir": f"work_runs/{child_id}"}
                if chosen_ms is not None:
                    pins_new["parent_final_event_id"] = chosen_ms[0]
                    if chosen_ms[1].get("report_ref"):
                        pins_new["parent_report_ref"] = chosen_ms[1]["report_ref"]
                store.create_run(str(base_row["project_ref"]), run_id=child_id, pins=pins_new)
                target_rid = child_id
                info["parent_run_id"] = base_rid
                info["resumed"] = False
        sess0.close()
        sess0.store.close()
        sess, target_rid = open_v3_workspace(root, run_id=target_rid, project=project, gpu_slots_db=gpu_slots_db)

    # Collision-free, SHA-verified, transactionally idempotent data ingestion into target Run's isolated work/data/
    if resolved_data:
        # Read ALL source bytes before any destination writes so earlier materializations can never alter later inputs!
        preloaded_data: list[tuple[Path, bytes, str]] = []
        for src in resolved_data:
            raw_b = src.read_bytes()
            preloaded_data.append((src, raw_b, hashlib.sha256(raw_b).hexdigest()))
        data_dir = sess.work_dir / "data"
        try:
            data_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        claimed_batch_rels: dict[str, tuple[str, str]] = {}

        def _record_mat_binding_in_tx(all_evs: list[dict[str, Any]], *, ref: str, source_id: str, sha_v: str, dest_p: Path, rel_p: str) -> None:
            already = any(
                ev["kind"] in ("source.acquired", "source.materialized")
                and ev["payload"].get("ref") == ref
                and ev["payload"].get("rel_path") == rel_p
                and ev["payload"].get("sha256") == sha_v
                for ev in all_evs
            )
            if not already:
                sess.store.append(
                    target_rid, "source.materialized", "pi",
                    {"origin_run": target_rid, "source_id": source_id, "ref": ref, "sha256": sha_v, "path": str(dest_p), "rel_path": rel_p},
                    subject_id=ref,
                )

        def _pick_exclusive_rel(
            stem: str,
            suffix: str,
            sha_v: str,
            owner_ref: str | None,
            owners_map: dict[str, set[str]],
            *,
            start_with_plain: bool = False,
            max_attempts: int = 256,
        ) -> str | None:
            if not _dir_traversable(data_dir):
                return None
            start_idx = 0 if start_with_plain else 1
            for attempt_idx in range(start_idx, start_idx + max_attempts):
                tag = None if attempt_idx == 0 else (f"{sha_v[:8]}" if attempt_idx == 1 else f"{sha_v[:8]}_{attempt_idx}")
                cand_r = _bounded_candidate_rel(stem, suffix, tag)
                other_owners = owners_map.get(cand_r, set()) - ({owner_ref} if owner_ref else set())
                batch_owner = claimed_batch_rels.get(cand_r)
                batch_conflict = batch_owner is not None and (owner_ref is None or batch_owner[0] != owner_ref)
                disk_state = _safe_file_matches_sha((sess.work_dir / cand_r).resolve(), sha_v)
                if not other_owners and not batch_conflict and disk_state is not None:
                    return cand_r
            return None

        for src, raw, sha in preloaded_data:
            sfx = src.suffix.lower()
            mt = "application/json" if sfx == ".json" else ("text/csv" if sfx == ".csv" else ("text/tab-separated-values" if sfx == ".tsv" else ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" if sfx == ".xlsx" else "application/octet-stream")))
            prep = sess.artifacts.prepare_bytes(raw)
            with sess.store.tx():
                all_run_evs = scan_all_events(sess.store, target_rid)
                owners_map = _reserved_rel_owners(all_run_evs)
                acq_events = [ev["payload"] for ev in all_run_evs if ev["kind"] == "source.acquired"]
                matched_prev = next(
                    (
                        p for p in acq_events
                        if p.get("sha256") == sha
                        and ((p.get("orig_name") == src.name) if p.get("orig_name") else (Path(str(p.get("rel_path") or "")).name == src.name))
                    ),
                    None,
                )
                if matched_prev is not None:
                    m_ref = str(matched_prev["ref"])
                    m_sid = str(matched_prev["source_id"])
                    # Look up verified rel_path from source.acquired OR a later verified source.materialized event!
                    prev_rel: str | None = matched_prev.get("rel_path") or None
                    if prev_rel is None:
                        for ev_m in reversed(all_run_evs):
                            if ev_m["kind"] == "source.materialized" and ev_m["payload"].get("ref") == m_ref and ev_m["payload"].get("rel_path"):
                                prev_rel = str(ev_m["payload"]["rel_path"])
                                break
                    if prev_rel is None:
                        # Acquisition was never verified on disk yet: allocate a genuinely unoccupied path (NEVER overwrite external files!)
                        prev_rel = _pick_exclusive_rel(src.stem, src.suffix, sha, m_ref, owners_map, start_with_plain=True)
                    else:
                        # Disambiguate if prev_rel is shared with ANY other ref, claimed by another ref in this batch, or obstructed by a dir!
                        other_owners = owners_map.get(prev_rel, set()) - {m_ref}
                        batch_owner = claimed_batch_rels.get(prev_rel)
                        batch_conflict = batch_owner is not None and batch_owner[0] != m_ref
                        prev_dest = (sess.work_dir / prev_rel).resolve()
                        prev_is_dir = False
                        try:
                            prev_is_dir = prev_dest.exists() and not prev_dest.is_file()
                        except OSError:
                            prev_is_dir = True
                        if other_owners or batch_conflict or prev_is_dir:
                            prev_rel = _pick_exclusive_rel(src.stem, src.suffix, sha, m_ref, owners_map, start_with_plain=False)
                    if prev_rel is None:
                        info["ingested_data"].append({"name": src.name, "path": None, "rel_path": None, "ref": m_ref, "source_id": m_sid, "sha256": sha, "reused_existing": True, "materialization_unavailable": True, "error": "materialization directory or candidate paths unavailable"})
                        continue
                    dest = (sess.work_dir / prev_rel).resolve()
                    repair_err: str | None = None
                    try:
                        if _safe_file_matches_sha(dest, sha) is not True:
                            _atomic_write_bytes(dest, raw)
                        verified_m = _safe_file_matches_sha(dest, sha) is True
                    except Exception as exc:
                        verified_m = False
                        repair_err = f"{type(exc).__name__}: {exc}"
                    if verified_m:
                        claimed_batch_rels[prev_rel] = (m_ref, sha)
                        _record_mat_binding_in_tx(all_run_evs, ref=m_ref, source_id=m_sid, sha_v=sha, dest_p=dest, rel_p=prev_rel)
                        info["ingested_data"].append({"name": src.name, "path": str(dest), "rel_path": prev_rel, "ref": m_ref, "source_id": m_sid, "sha256": sha, "reused_existing": True})
                    else:
                        info["ingested_data"].append({"name": src.name, "path": None, "rel_path": None, "ref": m_ref, "source_id": m_sid, "sha256": sha, "reused_existing": True, "materialization_unavailable": True, "error": repair_err or "materialization verification failed"})
                    continue

                cand_rel = _pick_exclusive_rel(src.stem, src.suffix, sha, None, owners_map, start_with_plain=True)
                art = sess.artifacts.register_prepared(target_rid, prep, media_type=mt, object_type="gx.continuation_data/1", origin_ref=f"continue_data:{src.name}")
                src_id = f"data:{art.ref}"
                if cand_rel is None:
                    # NEVER persist an unverified destination path in source.acquired (prevents later recovery from overwriting unrelated files!)
                    sess.store.append(
                        target_rid, "source.acquired", "pi",
                        {"origin_run": target_rid, "source_id": src_id, "ref": art.ref, "sha256": sha, "path": None, "rel_path": None, "orig_name": src.name, "origin_file": str(src)},
                        subject_id=art.ref,
                    )
                    info["ingested_data"].append({"name": src.name, "path": None, "rel_path": None, "ref": art.ref, "source_id": src_id, "sha256": sha, "reused_existing": False, "materialization_unavailable": True, "error": "materialization directory or candidate paths unavailable"})
                    continue
                cand_dest = (sess.work_dir / cand_rel).resolve()
                write_err: str | None = None
                try:
                    if _safe_file_matches_sha(cand_dest, sha) is not True:
                        _atomic_write_bytes(cand_dest, raw)
                    verified_new = _safe_file_matches_sha(cand_dest, sha) is True
                except Exception as exc:
                    verified_new = False
                    write_err = f"{type(exc).__name__}: {exc}"
                sess.store.append(
                    target_rid, "source.acquired", "pi",
                    {
                        "origin_run": target_rid, "source_id": src_id, "ref": art.ref, "sha256": sha,
                        "path": str(cand_dest) if verified_new else None,
                        "rel_path": cand_rel if verified_new else None,
                        "orig_name": src.name, "origin_file": str(src),
                    },
                    subject_id=art.ref,
                )
                if verified_new:
                    claimed_batch_rels[cand_rel] = (art.ref, sha)
                    info["ingested_data"].append({"name": src.name, "path": str(cand_dest), "rel_path": cand_rel, "ref": art.ref, "source_id": src_id, "sha256": sha, "reused_existing": False})
                else:
                    info["ingested_data"].append({"name": src.name, "path": None, "rel_path": None, "ref": art.ref, "source_id": src_id, "sha256": sha, "reused_existing": False, "materialization_unavailable": True, "error": write_err or "materialization write failed"})
        # Final post-write verification: confirm EVERY advertised file still matches its own sealed SHA-256!
        for item in info["ingested_data"]:
            exp_s = str(item.pop("sha256", "") or "")
            p_str = item.get("path")
            if p_str and exp_s and _safe_file_matches_sha(Path(str(p_str)), exp_s) is not True:
                item["path"] = None
                item["rel_path"] = None
                item["materialization_unavailable"] = True
    return sess, target_rid, info


def _launch_codex_brain(
    sess: ResearchSession,
    *,
    workspace: Path,
    rid: str,
    prompt_body: str,
    model: str,
    effort: str,
    codex_home: str | None,
    out_file: str | None,
    extra_header: str = "",
) -> int:
    codex_bin = _find_codex_bin()
    if not codex_bin:
        raise SystemExit("codex binary not found; set GX_CODEX_BIN or install codex")
    ws = Path(workspace).resolve()
    wdir = sess.work_dir.resolve()
    chome = Path(codex_home).resolve() if codex_home else None
    ofile = Path(out_file).resolve() if out_file else None
    # Release workspace DB handles BEFORE launching Codex MCP server on the same SQLite DB
    sess.close()
    sess.store.close()
    full_prompt = (
        f"{SYSTEM_PROMPT_LEAD}\n\n"
        f"Workspace: {wdir}\nRun ID: {rid}\n"
        f"{extra_header}"
        f"Use the `gx_v3` MCP server tools (`gx_find`, `gx_run`, `gx_exec`, `gx_fetch`, `gx_delegate`, `gx_send`, `gx_publish`) "
        f"for all scientific tool execution, provenance, hypothesis tracking, blind reviews, and milestone publication.\n\n"
        f"---\nResearch Task:\n{prompt_body}"
    )
    env = build_codex_env(codex_home=chome)
    cmd, _ = build_codex_exec_cmd(
        codex_bin=codex_bin, workspace=ws, run_id=rid, seat_id="lead",
        cwd=wdir, model=model, effort=effort, codex_home=chome, blind=False, out_file=ofile,
    )
    proc = subprocess.run(cmd, input=full_prompt, text=True, env=env)
    return int(proc.returncode)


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

    p_cont = sub.add_parser("continue", help="Continue an active Run or start a linked follow-up Run from a completed Run with new data")
    p_cont.add_argument("--workspace", required=True, help="Workspace directory")
    p_cont.add_argument("--from-run", help="Optional parent/target run_id (default: latest run)")
    p_cont.add_argument("--data", action="append", default=[], help="New wet-lab/follow-up data file to seal into the continuation run (repeatable)")
    p_cont.add_argument("--prompt", help="Direct continuation prompt")
    p_cont.add_argument("--prompt-file", help="Path to continuation prompt file")
    p_cont.add_argument("--backend", choices=["codex", "api"], default="codex", help="Execution backend (default: codex)")
    p_cont.add_argument("--model", default="gpt-6.3-astra", help="Model name")
    p_cont.add_argument("--effort", default="max", help="Reasoning effort (codex backend)")
    p_cont.add_argument("--codex-home", help="CODEX_HOME path (codex backend)")
    p_cont.add_argument("--base-url", help="OpenAI-compatible base URL (api backend)")
    p_cont.add_argument("--out-file", help="Optional path to save final assistant output")
    p_cont.add_argument("--init-only", action="store_true", help="Only create/resume linked Run & seal --data without invoking LLM")

    p_st = sub.add_parser("status", help="Inspect current run status, jobs, and Hypothesis Board")
    p_st.add_argument("--workspace", required=True)
    p_st.add_argument("--run-id")

    p_steer = sub.add_parser("steer", help="Send a live steering message from PI into the run")
    p_steer.add_argument("--workspace", required=True)
    p_steer.add_argument("--text", required=True)
    p_steer.add_argument("--run-id")

    args = parser.parse_args(argv)
    if args.cmd == "continue":
        prompt_body = ""
        if not args.init_only:
            prompt_body = Path(args.prompt_file).read_text(encoding="utf-8") if args.prompt_file else (args.prompt or "")
            if not prompt_body.strip():
                raise SystemExit("continue requires --prompt, --prompt-file, or --init-only")
        sess, rid, cinfo = continue_v3_run(Path(args.workspace), from_run_id=args.from_run, data_files=args.data)
        try:
            if args.init_only:
                print(json.dumps({"run_id": rid, "work_dir": str(sess.work_dir), **cinfo}, ensure_ascii=False, indent=2))
                return 0
            extra_hdr = ""
            if cinfo.get("parent_run_id"):
                extra_hdr += (
                    f"Continued From Run: {cinfo['parent_run_id']} "
                    f"(use `gx_find(kind='runs')`, `gx_find(kind='board', ref='{cinfo['parent_run_id']}')`, "
                    f"or `gx_find(ref=<prior_ref>)` to inspect prior sealed conclusions/materials on demand)\n"
                )
            shown_data = list(cinfo.get("ingested_data") or ())
            if not shown_data:
                all_resume_evs = scan_all_events(sess.store, rid)
                resume_owners_map = _reserved_rel_owners(all_resume_evs)
                claimed_resume_rels: dict[str, tuple[str, str]] = {}
                for ev in all_resume_evs:
                    if ev["kind"] == "source.acquired" and ev.get("actor") == "pi" and (ev["payload"].get("rel_path") or ev["payload"].get("orig_name")):
                        ep = ev["payload"]
                        exp_ref = str(ep.get("ref") or "")
                        exp_sha = str(ep.get("sha256") or "")
                        orig_name = str(ep.get("orig_name") or Path(str(ep.get("rel_path") or "data.bin")).name)
                        # Use verified rel_path from source.acquired or a prior verified source.materialized event; if none, pick an unoccupied path!
                        verified_rel: str | None = ep.get("rel_path") or None
                        if verified_rel is None and exp_ref:
                            for ev_m in reversed(all_resume_evs):
                                if ev_m["kind"] == "source.materialized" and ev_m["payload"].get("ref") == exp_ref and ev_m["payload"].get("rel_path"):
                                    verified_rel = str(ev_m["payload"]["rel_path"])
                                    break
                        eff_rel_opt: str | None = verified_rel
                        need_fresh_alloc = verified_rel is None
                        if not need_fresh_alloc and verified_rel is not None:
                            other_owners = resume_owners_map.get(verified_rel, set()) - ({exp_ref} if exp_ref else set())
                            batch_conflict = verified_rel in claimed_resume_rels and claimed_resume_rels[verified_rel][0] != exp_ref
                            need_fresh_alloc = bool(other_owners or batch_conflict)
                        if need_fresh_alloc:
                            resume_data_dir = sess.work_dir / "data"
                            try:
                                resume_data_dir.mkdir(parents=True, exist_ok=True)
                            except OSError:
                                pass
                            eff_rel_opt = None
                            if _dir_traversable(resume_data_dir):
                                stem_p = Path(orig_name)
                                base_tag = exp_sha[:8] or exp_ref[-8:] or "x"
                                start_idx_r = 0 if verified_rel is None else 1
                                for attempt_idx in range(start_idx_r, start_idx_r + 256):
                                    tag = None if attempt_idx == 0 else (base_tag if attempt_idx == 1 else f"{base_tag}_{attempt_idx}")
                                    cand_rel = _bounded_candidate_rel(stem_p.stem, stem_p.suffix, tag)
                                    cand_p = (sess.work_dir / cand_rel).resolve()
                                    cand_other = resume_owners_map.get(cand_rel, set()) - ({exp_ref} if exp_ref else set())
                                    if cand_other or (cand_rel in claimed_resume_rels and claimed_resume_rels[cand_rel][0] != exp_ref):
                                        continue
                                    if _safe_file_matches_sha(cand_p, exp_sha) is None:
                                        continue
                                    eff_rel_opt = cand_rel
                                    break
                        if eff_rel_opt is None:
                            shown_data.append({
                                "name": orig_name,
                                "path": None, "rel_path": None,
                                "ref": ep.get("ref"), "source_id": ep.get("source_id"),
                                "materialization_unavailable": True,
                                "error": "materialization directory or candidate paths unavailable; read via gx_find(ref=...)",
                            })
                            continue
                        eff_rel = eff_rel_opt
                        dpath = (sess.work_dir / eff_rel).resolve()
                        repair_err: str | None = None
                        need_restore = False
                        try:
                            if dpath.exists() and not dpath.is_file():
                                repair_err = f"materialization path is not a regular file: {dpath}"
                            elif not dpath.is_file():
                                need_restore = True
                            elif exp_sha and hashlib.sha256(dpath.read_bytes()).hexdigest() != exp_sha:
                                need_restore = True
                        except Exception as exc:
                            repair_err = f"{type(exc).__name__}: {exc}"
                        if need_restore and exp_ref and repair_err is None:
                            try:
                                src_blob = sess.artifacts.blob_path(exp_ref, run_id=rid)
                                _atomic_write_bytes(dpath, src_blob.read_bytes())
                            except Exception as exc:
                                repair_err = f"{type(exc).__name__}: {exc}"
                        verified_ok = (repair_err is None) and (_safe_file_matches_sha(dpath, exp_sha) is True)
                        if verified_ok:
                            claimed_resume_rels[eff_rel] = (exp_ref, exp_sha)
                            if exp_ref:
                                resume_owners_map.setdefault(eff_rel, set()).add(exp_ref)
                            if eff_rel != ep.get("rel_path") and exp_ref and exp_sha:
                                already_m = any(
                                    e["kind"] in ("source.acquired", "source.materialized")
                                    and e["payload"].get("ref") == exp_ref
                                    and e["payload"].get("rel_path") == eff_rel
                                    and e["payload"].get("sha256") == exp_sha
                                    for e in all_resume_evs
                                )
                                if not already_m:
                                    with sess.store.tx():
                                        sess.store.append(
                                            rid, "source.materialized", "pi",
                                            {"origin_run": rid, "source_id": ep.get("source_id"), "ref": exp_ref, "sha256": exp_sha, "path": str(dpath), "rel_path": eff_rel},
                                            subject_id=exp_ref,
                                        )
                                    all_resume_evs.append({"kind": "source.materialized", "payload": {"ref": exp_ref, "rel_path": eff_rel, "sha256": exp_sha}})
                            shown_data.append({
                                "name": orig_name,
                                "path": str(dpath), "rel_path": eff_rel,
                                "ref": ep.get("ref"), "source_id": ep.get("source_id"), "_sha": exp_sha,
                            })
                        else:
                            shown_data.append({
                                "name": orig_name,
                                "path": None, "rel_path": None,
                                "ref": ep.get("ref"), "source_id": ep.get("source_id"),
                                "materialization_unavailable": True,
                                "error": repair_err or "materialized file verification failed; read via gx_find(ref=...)",
                            })
                # Final post-write verification across all resumed items!
                for it in shown_data:
                    es = str(it.pop("_sha", "") or "")
                    if it.get("path") and es and _safe_file_matches_sha(Path(str(it["path"])), es) is not True:
                        it["path"] = None
                        it["rel_path"] = None
                        it["materialization_unavailable"] = True
            if shown_data:
                extra_hdr += f"Newly Sealed Follow-Up Data: {json.dumps(shown_data, ensure_ascii=False)}\n"
            if args.backend == "codex":
                return _launch_codex_brain(
                    sess, workspace=Path(args.workspace), rid=rid, prompt_body=prompt_body,
                    model=args.model, effort=args.effort, codex_home=args.codex_home,
                    out_file=args.out_file, extra_header=extra_hdr,
                )
            llm = OpenAICompatibleLLM(model=args.model, base_url=args.base_url)
            loop = ResearchAgentLoop(sess, llm)
            out = loop.run(f"{extra_hdr}\n{prompt_body}".strip())
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
        finally:
            try:
                sess.close()
                sess.store.close()
            except Exception:
                pass

    sess, rid = open_v3_workspace(
        Path(args.workspace),
        run_id=args.run_id,
        create_new_if_completed=(args.cmd in ("run", "codex-run") and args.run_id is None),
    )
    try:
        if args.cmd == "status":
            sess.engine.reconcile(run_id=rid)
            board = fold_with_provenance(sess.store, sess.artifacts, rid)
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
            return _launch_codex_brain(
                sess, workspace=Path(args.workspace), rid=rid, prompt_body=prompt_body,
                model=args.model, effort=args.effort, codex_home=args.codex_home, out_file=args.out_file,
            )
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
