"""Direct CLI entrypoint for GX v3 autonomous scientific research runs (zero p0)."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
from typing import Any, Sequence

from ..domain import ids
from ..v2.artifacts import ArtifactStore
from ..v2.budgets import BudgetLedger
from ..v2.compute import ComputeEngine
from ..v2.gpu_allocator import GpuAllocator
from ..v2.store import open_store, strict_json_loads
from .agent_loop import OpenAICompatibleLLM, ResearchAgentLoop, SYSTEM_PROMPT_LEAD
from .catalog import V3VerifierRegistry, v3_limits_provider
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
    engine = ComputeEngine(store, arts, budgets, root / "jobs", verifier_registry=vreg, gpu_allocator=gpu_alloc, limits_provider=v3_limits_provider)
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


_MEDIA_BY_SUFFIX: dict[str, str] = {
    ".json": "application/json",
    ".csv": "text/csv",
    ".tsv": "text/tab-separated-values",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


def _safe_data_filename(orig_name: str) -> str:
    """Clamp filename safely under Linux NAME_MAX (<=200 UTF-8 bytes) preserving extension."""
    p = Path(orig_name or "data.bin")
    name = p.name or "data.bin"
    if len(name.encode("utf-8")) <= 200:
        return name
    sfx_b = p.suffix.encode("utf-8")[:40]
    safe_stem = p.stem.encode("utf-8")[: max(1, 195 - len(sfx_b))].decode("utf-8", errors="ignore") or "data"
    return f"{safe_stem}{sfx_b.decode('utf-8', errors='ignore')}"


def _reserved_rel_owners(events: list[dict[str, Any]]) -> dict[str, set[str]]:
    owners: dict[str, set[str]] = {}
    for ev in events:
        if ev.get("kind") in ("source.acquired", "source.materialized"):
            p = ev.get("payload") or {}
            rp, rf = str(p.get("rel_path") or ""), str(p.get("ref") or "")
            if rp and rf:
                owners.setdefault(rp, set()).add(rf)
    return owners


def _materialize_acquisition(
    work_dir: Path,
    *,
    ref: str,
    orig_name: str,
    raw: bytes,
    sha: str,
    owners_map: dict[str, set[str]],
    claimed_rels: dict[str, str],
    preferred_rel: str | None = None,
) -> tuple[str | None, Path | None, str | None]:
    """O(1) collision-free materialization: prefers data/<name> if exclusive & unobstructed, else data/<ref>/<name>."""
    safe_name = _safe_data_filename(orig_name)
    candidates = list(dict.fromkeys(r for r in (preferred_rel, f"data/{safe_name}", f"data/{ref}/{safe_name}") if r))
    last_err: str | None = None
    for rel in candidates:
        if (owners_map.get(rel, set()) - {ref}) or claimed_rels.get(rel) not in (None, ref):
            continue
        dest = (work_dir / rel).resolve()
        disk_state = _safe_file_matches_sha(dest, sha)
        if disk_state is None:
            last_err = f"path occupied or obstructed: {rel}"
            continue
        try:
            if disk_state is False:
                _atomic_write_bytes(dest, raw)
            if _safe_file_matches_sha(dest, sha) is True:
                claimed_rels[rel] = ref
                owners_map.setdefault(rel, set()).add(ref)
                return rel, dest, None
            last_err = f"verification failed after write: {rel}"
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
    return None, None, last_err or "materialization path unavailable"


def _latest_mat_rel(all_evs: Sequence[Mapping[str, Any]], ref: str, fallback: str | None = None) -> str | None:
    return fallback or next(
        (str(e["payload"]["rel_path"]) for e in reversed(all_evs) if e["kind"] == "source.materialized" and e["payload"].get("ref") == ref and e["payload"].get("rel_path")),
        None,
    )


def _record_mat_binding_in_tx(sess: ResearchSession, all_evs: list[dict[str, Any]], *, ref: str, source_id: str, sha_v: str, dest_p: Path, rel_p: str) -> None:
    if not any(
        ev["kind"] in ("source.acquired", "source.materialized")
        and ev["payload"].get("ref") == ref and ev["payload"].get("rel_path") == rel_p and ev["payload"].get("sha256") == sha_v
        for ev in all_evs
    ):
        sess.store.append(
            sess.run_id, "source.materialized", "pi",
            {"origin_run": sess.run_id, "source_id": source_id, "ref": ref, "sha256": sha_v, "path": str(dest_p), "rel_path": rel_p},
            subject_id=ref,
        )


def _finalize_mat_records(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for it in items:
        es = str(it.pop("_sha", "") or "")
        if it.get("path") and es and _safe_file_matches_sha(Path(str(it["path"])), es) is not True:
            it.update({"path": None, "rel_path": None, "materialization_unavailable": True})
    return items


def _mat_entry(name: str, ref: str, sid: str, sha: str, rel: str | None, dest: Path | None, err: str | None, *, reused: bool | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"name": name, "path": str(dest) if dest else None, "rel_path": rel, "ref": ref, "source_id": sid, "_sha": sha}
    if reused is not None:
        out["reused_existing"] = reused
    if not (rel and dest):
        out["materialization_unavailable"] = True
        out["error"] = err or "read via gx_find(ref=...)"
    return out


def _ingest_data_files(sess: ResearchSession, data_files: Sequence[Path]) -> list[dict[str, Any]]:
    """Seal & materialize PI-supplied data files idempotently into sess.work_dir/data/ (O(1) collision-free)."""
    if not data_files:
        return []
    preloaded = [(src, raw, hashlib.sha256(raw).hexdigest()) for src in data_files for raw in (src.read_bytes(),)]
    claimed_rels: dict[str, str] = {}
    ingested: list[dict[str, Any]] = []
    for src, raw, sha in preloaded:
        mt = _MEDIA_BY_SUFFIX.get(src.suffix.lower(), "application/octet-stream")
        prep = sess.artifacts.prepare_bytes(raw)
        with sess.store.tx():
            all_evs = scan_all_events(sess.store, sess.run_id)
            owners_map = _reserved_rel_owners(all_evs)
            matched = next(
                (
                    ev["payload"] for ev in all_evs
                    if ev["kind"] == "source.acquired" and ev["payload"].get("sha256") == sha
                    and (ev["payload"].get("orig_name") or Path(str(ev["payload"].get("rel_path") or "")).name) == src.name
                ),
                None,
            )
            if matched is not None:
                m_ref, m_sid = str(matched["ref"]), str(matched["source_id"])
                rel, dest, err = _materialize_acquisition(
                    sess.work_dir, ref=m_ref, orig_name=src.name, raw=raw, sha=sha,
                    owners_map=owners_map, claimed_rels=claimed_rels, preferred_rel=_latest_mat_rel(all_evs, m_ref, matched.get("rel_path")),
                )
                if rel and dest:
                    _record_mat_binding_in_tx(sess, all_evs, ref=m_ref, source_id=m_sid, sha_v=sha, dest_p=dest, rel_p=rel)
                ingested.append(_mat_entry(src.name, m_ref, m_sid, sha, rel, dest, err, reused=True))
                continue
            art = sess.artifacts.register_prepared(sess.run_id, prep, media_type=mt, object_type="gx.continuation_data/1", origin_ref=f"continue_data:{src.name}")
            src_id = f"data:{art.ref}"
            rel, dest, err = _materialize_acquisition(sess.work_dir, ref=art.ref, orig_name=src.name, raw=raw, sha=sha, owners_map=owners_map, claimed_rels=claimed_rels)
            sess.store.append(
                sess.run_id, "source.acquired", "pi",
                {"origin_run": sess.run_id, "source_id": src_id, "ref": art.ref, "sha256": sha, "path": str(dest) if dest else None, "rel_path": rel, "orig_name": src.name, "origin_file": str(src)},
                subject_id=art.ref,
            )
            ingested.append(_mat_entry(src.name, art.ref, src_id, sha, rel, dest, err, reused=False))
    return _finalize_mat_records(ingested)


def _ensure_materialized_acquisitions(sess: ResearchSession) -> list[dict[str, Any]]:
    """Verify or cleanly re-materialize prior PI acquisitions on resume via the exact same unified helper."""
    all_evs = scan_all_events(sess.store, sess.run_id)
    owners_map = _reserved_rel_owners(all_evs)
    claimed_rels: dict[str, str] = {}
    shown: list[dict[str, Any]] = []
    for ev in all_evs:
        ep = ev["payload"]
        if ev["kind"] != "source.acquired" or ev.get("actor") != "pi" or not (ep.get("rel_path") or ep.get("orig_name")):
            continue
        ref, sha, sid = str(ep.get("ref") or ""), str(ep.get("sha256") or ""), str(ep.get("source_id") or "")
        orig_name = str(ep.get("orig_name") or Path(str(ep.get("rel_path") or "data.bin")).name)
        try:
            raw = sess.artifacts.blob_path(ref, run_id=sess.run_id).read_bytes() if ref else b""
        except Exception as exc:
            shown.append(_mat_entry(orig_name, ref, sid, sha, None, None, f"{type(exc).__name__}: {exc}"))
            continue
        rel, dest, err = _materialize_acquisition(
            sess.work_dir, ref=ref, orig_name=orig_name, raw=raw, sha=sha,
            owners_map=owners_map, claimed_rels=claimed_rels, preferred_rel=_latest_mat_rel(all_evs, ref, ep.get("rel_path")),
        )
        if rel and dest and rel != ep.get("rel_path") and ref and sha:
            with sess.store.tx():
                _record_mat_binding_in_tx(sess, all_evs, ref=ref, source_id=sid, sha_v=sha, dest_p=dest, rel_p=rel)
            all_evs.append({"kind": "source.materialized", "payload": {"ref": ref, "rel_path": rel, "sha256": sha}})
        shown.append(_mat_entry(orig_name, ref, sid, sha, rel, dest, err))
    return _finalize_mat_records(shown)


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

    if resolved_data:
        info["ingested_data"] = _ingest_data_files(sess, resolved_data)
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
    p_run.add_argument("--data", action="append", default=[], help="Initial data file to seal into the run (repeatable)")
    p_run.add_argument("--max-turns", type=int, default=None, help="Optional turn cap (default: unlimited)")

    p_crun = sub.add_parser("codex-run", help="Run GX v3 driven by native Codex OAuth / Kimi brain via 7-tool MCP server")
    p_crun.add_argument("--workspace", required=True, help="Workspace directory")
    p_crun.add_argument("--prompt", help="Direct prompt string")
    p_crun.add_argument("--prompt-file", help="Path to prompt file")
    p_crun.add_argument("--model", default="gpt-6.3-astra", help="Model name (e.g. gpt-6.3-astra or k3.1-pro)")
    p_crun.add_argument("--effort", default="max", help="Reasoning effort (low|medium|high|max)")
    p_crun.add_argument("--codex-home", help="CODEX_HOME path (e.g. gx/codex-homes/oauth or gx/codex-homes/kimi)")
    p_crun.add_argument("--run-id", help="Resume an existing run_id")
    p_crun.add_argument("--data", action="append", default=[], help="Initial data file to seal into the run (repeatable)")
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
            shown_data = list(cinfo.get("ingested_data") or ()) or _ensure_materialized_acquisitions(sess)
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

    # Validate upfront --data files for run / codex-run BEFORE opening or creating a workspace!
    init_data_paths: list[Path] = []
    if args.cmd in ("run", "codex-run") and getattr(args, "data", None):
        for df in args.data:
            dp = Path(df).resolve()
            if not dp.is_file():
                raise FileNotFoundError(f"{args.cmd} --data file not found: {dp}")
            init_data_paths.append(dp)
    if args.cmd == "codex-run":
        prompt_body = Path(args.prompt_file).read_text(encoding="utf-8") if args.prompt_file else (args.prompt or "")
        if not prompt_body.strip():
            raise SystemExit("codex-run requires --prompt or --prompt-file")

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
            ing = _ingest_data_files(sess, init_data_paths)
            extra_hdr = f"Sealed Initial Data: {json.dumps(ing, ensure_ascii=False)}\n" if ing else ""
            return _launch_codex_brain(
                sess, workspace=Path(args.workspace), rid=rid, prompt_body=prompt_body,
                model=args.model, effort=args.effort, codex_home=args.codex_home, out_file=args.out_file,
                extra_header=extra_hdr,
            )
        if args.cmd == "run":
            prompt = Path(args.prompt_file).read_text(encoding="utf-8") if args.prompt_file else (args.prompt or "")
            has_history = any(ev["kind"] == "agent.message" for ev in scan_all_events(sess.store, rid))
            if not prompt.strip() and not has_history:
                raise SystemExit("run requires --prompt or --prompt-file for a new run")
            ing = _ingest_data_files(sess, init_data_paths)
            extra_hdr = f"Sealed Initial Data: {json.dumps(ing, ensure_ascii=False)}\n" if ing else ""
            llm = OpenAICompatibleLLM(model=args.model, base_url=args.base_url)
            loop = ResearchAgentLoop(sess, llm)
            out = loop.run(f"{extra_hdr}\n{prompt}".strip(), max_turns=args.max_turns)
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
    finally:
        sess.close()
        sess.store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
