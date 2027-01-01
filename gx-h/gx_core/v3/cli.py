"""Direct CLI entrypoint for GX v3 autonomous scientific research runs (zero p0)."""
from __future__ import annotations

import argparse, hashlib, json, os, shlex, signal, sqlite3, subprocess, sys, threading, time
from pathlib import Path
from typing import Any, Sequence

from ..domain import ids
from ..v2.artifacts import ArtifactStore
from ..v2.budgets import BudgetLedger
from ..v2.compute import ComputeEngine
from ..v2.gpu_allocator import GpuAllocator
from ..v2.store import open_store, strict_json_loads
from .agent_loop import OpenAICompatibleLLM, ResearchAgentLoop, SYSTEM_PROMPT_LEAD
from .catalog import V3VerifierRegistry, build_ambient_station_snapshot, v3_limits_provider
from .evidence import fold_with_provenance, resolve_validity, scan_all_events
from .mcp_server import _find_codex_bin, _parse_codex_session_id, build_codex_env, build_codex_exec_cmd
from .session import ResearchSession, _guess_media_type, sync_steer_inbox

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
    wdir = Path(work_dir_override).resolve() if work_dir_override is not None else ((root / str(wsub)).resolve() if wsub else (root / "work").resolve())
    sess = ResearchSession(store, arts, budgets, engine, run_id=rid, work_dir=wdir, budget_ref="default")
    return sess, rid


def _safe_file_matches_sha(path: Path, expected_sha: str) -> bool | None:
    try:
        if not path.exists():
            return False
        if not path.is_file():
            return None
        return True if (not expected_sha or hashlib.sha256(path.read_bytes()).hexdigest() == expected_sha) else None
    except OSError:
        return None


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".gx_tmp.{os.getpid()}.{hashlib.sha256(data).hexdigest()[:12]}.part"
    try:
        tmp.write_bytes(data)
        os.replace(tmp, dest)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _safe_data_filename(orig_name: str) -> str:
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
            if p.get("rel_path") and p.get("ref"):
                owners.setdefault(str(p["rel_path"]), set()).add(str(p["ref"]))
    return owners


def _materialize_acquisition(
    work_dir: Path, *, ref: str, orig_name: str, raw: bytes, sha: str,
    owners_map: dict[str, set[str]], claimed_rels: dict[str, str], preferred_rel: str | None = None,
) -> tuple[str | None, Path | None, str | None]:
    safe_name = _safe_data_filename(orig_name)
    last_err: str | None = None
    for rel in dict.fromkeys(r for r in (preferred_rel, f"data/{safe_name}", f"data/{ref}/{safe_name}") if r):
        if (owners_map.get(rel, set()) - {ref}) or claimed_rels.get(rel) not in (None, ref):
            continue
        dest = (work_dir / rel).resolve()
        state = _safe_file_matches_sha(dest, sha)
        if state is None:
            last_err = f"path occupied or obstructed: {rel}"
            continue
        try:
            if state is False:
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
    return fallback or next((str(e["payload"]["rel_path"]) for e in reversed(all_evs) if e["kind"] == "source.materialized" and e["payload"].get("ref") == ref and e["payload"].get("rel_path")), None)


def _record_mat_binding_in_tx(sess: ResearchSession, all_evs: list[dict[str, Any]], *, ref: str, source_id: str, sha_v: str, dest_p: Path, rel_p: str) -> None:
    if not any(ev["kind"] in ("source.acquired", "source.materialized") and ev["payload"].get("ref") == ref and ev["payload"].get("rel_path") == rel_p and ev["payload"].get("sha256") == sha_v for ev in all_evs):
        sess.store.append(sess.run_id, "source.materialized", "pi", {"origin_run": sess.run_id, "source_id": source_id, "ref": ref, "sha256": sha_v, "path": str(dest_p), "rel_path": rel_p}, subject_id=ref)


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
        out.update({"materialization_unavailable": True, "error": err or "read via gx_find(ref=...)"})
    return out


def _ingest_data_files(sess: ResearchSession, data_files: Sequence[Path]) -> list[dict[str, Any]]:
    if not data_files:
        return []
    claimed_rels: dict[str, str] = {}
    ingested: list[dict[str, Any]] = []
    for src in data_files:
        raw = src.read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        mt = _guess_media_type(src)
        prep = sess.artifacts.prepare_bytes(raw)
        with sess.store.tx():
            all_evs = scan_all_events(sess.store, sess.run_id)
            owners_map = _reserved_rel_owners(all_evs)
            matched = next((
                ev["payload"] for ev in all_evs
                if ev["kind"] == "source.acquired" and ev["payload"].get("sha256") == sha
                and ((str(ev["payload"]["origin_file"]) == str(src)) if ev["payload"].get("origin_file") else (ev["payload"].get("orig_name") == src.name))
            ), None)
            if matched is not None:
                m_ref, m_sid = str(matched["ref"]), str(matched["source_id"])
                rel, dest, err = _materialize_acquisition(sess.work_dir, ref=m_ref, orig_name=src.name, raw=raw, sha=sha, owners_map=owners_map, claimed_rels=claimed_rels, preferred_rel=_latest_mat_rel(all_evs, m_ref, matched.get("rel_path")))
                if rel and dest:
                    _record_mat_binding_in_tx(sess, all_evs, ref=m_ref, source_id=m_sid, sha_v=sha, dest_p=dest, rel_p=rel)
                ingested.append(_mat_entry(src.name, m_ref, m_sid, sha, rel, dest, err, reused=True))
                continue
            art = sess.artifacts.register_prepared(sess.run_id, prep, media_type=mt, object_type="gx.continuation_data/1", origin_ref=f"continue_data:{src.name}")
            src_id = f"data:{art.ref}"
            rel, dest, err = _materialize_acquisition(sess.work_dir, ref=art.ref, orig_name=src.name, raw=raw, sha=sha, owners_map=owners_map, claimed_rels=claimed_rels)
            sess.store.append(sess.run_id, "source.acquired", "pi", {"origin_run": sess.run_id, "source_id": src_id, "ref": art.ref, "sha256": sha, "path": str(dest) if dest else None, "rel_path": rel, "orig_name": src.name, "origin_file": str(src)}, subject_id=art.ref)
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


def _materialize_ancestor_valid_sources(sess: ResearchSession) -> str | None:
    """Materialize non-retracted ancestor sources into child work_dir/data/ (R15-safe, cleans newly retracted files on resume)."""
    anc_runs = sess._ancestor_run_ids()
    if not anc_runs:
        return None
    rep_dst = sess.work_dir / "prior_data" / "parent_report.md"
    try:
        board = fold_with_provenance(sess.store, sess.artifacts, sess.run_id)
    except Exception:
        rep_dst.unlink(missing_ok=True)
        return None
    retr_refs = set(board.get("retracted_refs") or ())
    retr_scoped_sids: set[tuple[str, str]] = set()
    for rsid in board.get("retracted_sources") or ():
        s_rsid = str(rsid)
        retr_scoped_sids.add(tuple(s_rsid.split("::", 1)) if "::" in s_rsid else ("", s_rsid))  # type: ignore[arg-type]
    for rid in [sess.run_id, *anc_runs]:
        for ev in scan_all_events(sess.store, rid):
            if ev["kind"] == "source.retracted":
                p = ev.get("payload") or {}
                orun = str(p.get("origin_run") or rid)
                if p.get("ref"):
                    retr_refs.add(str(p["ref"]))
                if p.get("source_id"):
                    retr_scoped_sids.add((orun, str(p["source_id"])))

    def _is_ret(orun_v: str, sid_v: str, ref_v: str) -> bool:
        return (ref_v in retr_refs) or (f"{orun_v}::{ref_v}" in retr_refs) or (bool(sid_v) and ((orun_v, sid_v) in retr_scoped_sids or ("", sid_v) in retr_scoped_sids))

    cur_evs = scan_all_events(sess.store, sess.run_id)
    owners_map = _reserved_rel_owners(cur_evs)
    claimed_rels: dict[str, str] = {}
    verified_refs: set[str] = set()
    # Reconcile prior child materializations: remove newly retracted managed files, verify surviving ones by SHA!
    for ev in cur_evs:
        if ev["kind"] not in ("source.acquired", "source.materialized"):
            continue
        ep = ev.get("payload") or {}
        ref, sha = str(ep.get("ref") or "").strip(), str(ep.get("sha256") or "").strip()
        orun, sid, rel = str(ep.get("origin_run") or sess.run_id), str(ep.get("source_id") or ""), str(ep.get("rel_path") or "")
        if not ref:
            continue
        dest = (sess.work_dir / rel).resolve() if rel else None
        is_inv = _is_ret(orun, sid, ref)
        if not is_inv and ev["kind"] == "source.materialized" and sid.startswith("prior_out:"):
            try:
                is_inv = resolve_validity(sess.store, sess.artifacts, [sess.run_id], [{"origin_run": orun, "ref": ref}])[0] != "VALID"
            except Exception:
                is_inv = True
        if ev["kind"] == "source.materialized" and is_inv:
            if dest is not None and dest.is_relative_to(sess.work_dir) and _safe_file_matches_sha(dest, sha) is True:
                dest.unlink(missing_ok=True)
            continue
        if dest is not None and _safe_file_matches_sha(dest, sha) is True:
            verified_refs.add(ref)
            if rel:
                claimed_rels[rel] = ref

    for anc_rid in reversed(anc_runs):
        for ev in scan_all_events(sess.store, anc_rid):
            if ev["kind"] != "source.acquired" or ev.get("actor") != "pi":
                continue
            ep = ev.get("payload") or {}
            ref, sha = str(ep.get("ref") or "").strip(), str(ep.get("sha256") or "").strip()
            orun, sid = str(ep.get("origin_run") or anc_rid), str(ep.get("source_id") or "")
            if not ref or ref in verified_refs or _is_ret(orun, sid, ref):
                continue
            orig_name = str(ep.get("orig_name") or Path(str(ep.get("rel_path") or "data.bin")).name)
            try:
                raw = sess.artifacts.blob_path(ref, run_id=anc_rid).read_bytes()
            except Exception:
                continue
            rel, dest, _err = _materialize_acquisition(
                sess.work_dir, ref=ref, orig_name=orig_name, raw=raw, sha=sha,
                owners_map=owners_map, claimed_rels=claimed_rels, preferred_rel=_latest_mat_rel(cur_evs, ref, ep.get("rel_path")),
            )
            if rel and dest:
                verified_refs.add(ref)
                with sess.store.tx():
                    if not any(e["kind"] == "source.materialized" and e["payload"].get("ref") == ref and e["payload"].get("rel_path") == rel and e["payload"].get("sha256") == sha for e in cur_evs):
                        sess.store.append(sess.run_id, "source.materialized", "pi", {"origin_run": orun, "source_id": sid or f"data:{ref}", "ref": ref, "sha256": sha, "path": str(dest), "rel_path": rel, "orig_name": orig_name}, subject_id=ref)
                cur_evs.append({"kind": "source.materialized", "payload": {"origin_run": orun, "source_id": sid, "ref": ref, "rel_path": rel, "sha256": sha}})

    # Materialize R15-VALID sealed parent `out/` artifacts into `prior_data/out/` (WAL-before-publish & crash-recoverable!)
    parent_rid = anc_runs[0]
    latest_parent_outs: dict[str, tuple[str, str, int]] = {}
    all_parent_out_shas: dict[str, set[str]] = {}
    for pev in scan_all_events(sess.store, parent_rid):
        if pev["kind"] != "exec.completed":
            continue
        for sout in (pev.get("payload") or {}).get("sealed_outputs") or ():
            if not isinstance(sout, dict):
                continue
            rpath = str(sout.get("path") or "").strip().replace("\\", "/")
            oref = str(sout.get("ref") or "").strip()
            osha = str(sout.get("sha256") or "").strip()
            obytes = int(sout.get("bytes") or 0)
            if not (rpath.startswith("out/") and oref) or ".." in Path(rpath).parts:
                continue
            latest_parent_outs[rpath] = (oref, osha, obytes)
            if osha:
                all_parent_out_shas.setdefault(rpath, set()).add(osha)
    prior_root = (sess.work_dir / "prior_data").resolve()
    for rpath, (oref, osha, obytes) in sorted(latest_parent_outs.items()):
        rel_dest = f"prior_data/{rpath}"
        dest_o = (sess.work_dir / rel_dest).resolve()
        if not dest_o.is_relative_to(prior_root) or dest_o.is_symlink():
            continue
        try:
            is_valid = (
                obytes <= 16 * 1024 * 1024
                and resolve_validity(sess.store, sess.artifacts, [sess.run_id], [{"origin_run": parent_rid, "ref": oref}])[0] == "VALID"
            )
        except Exception:
            is_valid = False
        if not is_valid:
            # Crash-safe R15 cleanup: unlink any managed prior_data/out/ file matching a known parent output SHA even if prior run crashed before logging!
            if dest_o.is_file():
                for known_sha in all_parent_out_shas.get(rpath, ()):
                    if _safe_file_matches_sha(dest_o, known_sha) is True:
                        dest_o.unlink(missing_ok=True)
                        break
            continue
        try:
            art = sess.artifacts.verify(oref, run_id=parent_rid)
            if art.bytes > 16 * 1024 * 1024:
                continue
            raw_o = sess.artifacts.blob_path(oref, run_id=parent_rid).read_bytes()
        except Exception:
            continue
        if dest_o.exists():
            if _safe_file_matches_sha(dest_o, art.sha256) is True:
                # File already present with exact SHA; ensure durable event exists too.
                if not any(e["kind"] == "source.materialized" and e["payload"].get("ref") == oref and e["payload"].get("rel_path") == rel_dest and e["payload"].get("sha256") == art.sha256 for e in cur_evs):
                    with sess.store.tx():
                        sess.store.append(sess.run_id, "source.materialized", "pi", {"origin_run": parent_rid, "source_id": f"prior_out:{oref}", "ref": oref, "sha256": art.sha256, "path": str(dest_o), "rel_path": rel_dest, "orig_name": Path(rpath).name}, subject_id=oref)
                    cur_evs.append({"kind": "source.materialized", "payload": {"origin_run": parent_rid, "source_id": f"prior_out:{oref}", "ref": oref, "rel_path": rel_dest, "sha256": art.sha256}})
                claimed_rels[rel_dest] = oref
                continue
            # Only overwrite if existing file matches an older superseded parent output SHA (never clobber user edits!)
            if not any(_safe_file_matches_sha(dest_o, old_sha) is True for old_sha in all_parent_out_shas.get(rpath, ())):
                continue
        # Record durable provenance BEFORE publishing file to disk (WAL-before-publish!)
        if not any(e["kind"] == "source.materialized" and e["payload"].get("ref") == oref and e["payload"].get("rel_path") == rel_dest and e["payload"].get("sha256") == art.sha256 for e in cur_evs):
            with sess.store.tx():
                sess.store.append(sess.run_id, "source.materialized", "pi", {"origin_run": parent_rid, "source_id": f"prior_out:{oref}", "ref": oref, "sha256": art.sha256, "path": str(dest_o), "rel_path": rel_dest, "orig_name": Path(rpath).name}, subject_id=oref)
            cur_evs.append({"kind": "source.materialized", "payload": {"origin_run": parent_rid, "source_id": f"prior_out:{oref}", "ref": oref, "rel_path": rel_dest, "sha256": art.sha256}})
        _atomic_write_bytes(dest_o, raw_o)
        claimed_rels[rel_dest] = oref

    # Validate parent_report_ref through full derived R15 lineage (fail closed & unlink stale report if retracted!)
    pins = dict((sess.store.get_run(sess.run_id) or {}).get("pins") or {})
    prep_ref = str(pins.get("parent_report_ref") or "").strip()
    if prep_ref:
        try:
            rstat, _, _ = resolve_validity(sess.store, sess.artifacts, [sess.run_id], [{"origin_run": anc_runs[0], "ref": prep_ref}])
        except Exception:
            rstat = "UNASSESSED"
        if rstat == "VALID":
            try:
                raw_rep = sess.artifacts.blob_path(prep_ref, run_id=anc_runs[0]).read_bytes()
                _atomic_write_bytes(rep_dst, raw_rep)
                return "prior_data/parent_report.md"
            except Exception:
                rep_dst.unlink(missing_ok=True)
                return None
    rep_dst.unlink(missing_ok=True)
    return None


def continue_v3_run(
    root_dir: Path, *, from_run_id: str | None = None, data_files: Sequence[str | Path] = (),
    project: str = "gx-v3-research", gpu_slots_db: Path | None = None,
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
    prior_rep_rel = _materialize_ancestor_valid_sources(sess)
    if prior_rep_rel:
        info["parent_report_path"] = prior_rep_rel
    return sess, target_rid, info


def _format_continue_context(sess: ResearchSession, cinfo: Mapping[str, Any]) -> str:
    """Single-pass compact continuation brief: sealed filename->ref map + priority-ordered <=500 B exploration summary."""
    lines: list[str] = []
    run_chain = [sess.run_id, *sess._ancestor_run_ids()]
    try:
        board = fold_with_provenance(sess.store, sess.artifacts, sess.run_id)
    except Exception:
        board = {}
    retr_refs = set(board.get("retracted_refs") or ())
    retr_scoped_sids: set[tuple[str, str]] = set()
    for rsid in board.get("retracted_sources") or ():
        s_rsid = str(rsid)
        retr_scoped_sids.add(tuple(s_rsid.split("::", 1)) if "::" in s_rsid else ("", s_rsid))  # type: ignore[arg-type]
    chain_evs = [(rid, ev) for rid in reversed(run_chain) for ev in scan_all_events(sess.store, rid)]
    hyp_order: dict[str, int] = {}
    for seq_i, (rid, ev) in enumerate(chain_evs):
        ek, p = ev["kind"], ev.get("payload") or {}
        if ek == "source.retracted":
            orun = str(p.get("origin_run") or rid)
            if p.get("ref"):
                retr_refs.add(str(p["ref"]))
            if p.get("source_id"):
                retr_scoped_sids.add((orun, str(p["source_id"])))
        elif ek == "hypothesis.noted" and p.get("id"):
            hyp_order[str(p["id"])] = seq_i
        elif ek == "milestone.sealed":
            for eh in p.get("endorsed_hypotheses") or ():
                if str(eh).strip():
                    hyp_order[str(eh).strip()] = seq_i
    seen_refs: set[str] = set()
    src_entries: list[str] = []
    # Only advertise a local cwd path when the current run's materialized file actually exists and matches SHA-256!
    local_rel_by_ref: dict[str, str] = {}
    for rid, ev in chain_evs:
        if rid == sess.run_id and ev["kind"] in ("source.acquired", "source.materialized"):
            p = ev.get("payload") or {}
            ref_l, rel_l, sha_l = str(p.get("ref") or ""), str(p.get("rel_path") or ""), str(p.get("sha256") or "")
            if ref_l and rel_l and _safe_file_matches_sha((sess.work_dir / rel_l).resolve(), sha_l) is True:
                local_rel_by_ref[ref_l] = rel_l
    for rid, ev in chain_evs:
        if ev["kind"] not in ("source.acquired", "source.materialized"):
            continue
        p = ev.get("payload") or {}
        ref = str(p.get("ref") or "").strip()
        if not ref or ref in seen_refs:
            continue
        seen_refs.add(ref)
        orun, sid = str(p.get("origin_run") or rid), str(p.get("source_id") or "")
        is_ret = (ref in retr_refs) or (f"{orun}::{ref}" in retr_refs) or (bool(sid) and ((orun, sid) in retr_scoped_sids or ("", sid) in retr_scoped_sids))
        if ref in local_rel_by_ref:
            label = local_rel_by_ref[ref]
            tag = "[RETRACTED]" if is_ret else ""
        else:
            label = str(p.get("rel_path") or p.get("orig_name") or (Path(str(p["path"])).name if p.get("path") else "") or sid or ref)
            tag = "[RETRACTED]" if is_ret else ("[not_local]" if sess._ancestor_run_ids() else "")
        src_entries.append(f"{label}->{ref}{tag}")
    if src_entries:
        lines.append(f"Local/Sealed Sources ({len(src_entries)}, valid files already in cwd): " + ", ".join(src_entries[-24:]))
    if cinfo.get("parent_report_path"):
        lines.append(f"Prior Report File: {cinfo['parent_report_path']}")
    pins = dict((sess.store.get_run(sess.run_id) or {}).get("pins") or {})
    parent_rep = pins.get("parent_report_ref") or (board["sealed_milestones"][-1].get("report_ref") if board.get("sealed_milestones") else None)
    recent_hyps = [h for h, _ in sorted(hyp_order.items(), key=lambda kv: (-kv[1], kv[0]))][:8]
    reopen = [
        hid for iss_d in (board.get("issues") or {}).values()
        for hid, hd in (iss_d.get("hypotheses") or {}).items()
        if hd.get("reopen_candidate")
    ][:4]
    # Pull lessons strictly from the R15-filtered board projection so retracted insights NEVER leak into continue!
    lessons = [
        f"{ins.get('hypothesis_id')}:{str(ins.get('text') or '')[:80]}"
        for iss_d in (board.get("issues") or {}).values()
        for ins in (iss_d.get("propagated_insights") or ())
    ] + [
        f"{hid}:{str((hd.get('lessons') or [{}])[-1].get('text') or '')[:80]}"
        for iss_d in (board.get("issues") or {}).values()
        for hid, hd in (iss_d.get("hypotheses") or {}).items()
        if hd.get("lessons") and hd.get("status") in ("DEAD_END", "FALSIFIED")
    ]
    meta_parts: list[str] = []
    if parent_rep:
        meta_parts.append(f"latest_report={parent_rep}")
    if recent_hyps:
        meta_parts.append("hypotheses=" + ",".join(recent_hyps))
    if reopen:
        meta_parts.append("reopen_candidates=" + ",".join(reopen))
    if lessons:
        meta_parts.append("lessons=" + "; ".join(list(dict.fromkeys(lessons))[-3:]))
    if board.get("in_flight_jobs"):
        meta_parts.append("live_jobs=" + ",".join(list(board["in_flight_jobs"])[:6]))
    if meta_parts:
        brief = "Prior Ledger Context: " + " | ".join(meta_parts)
        raw_b = brief.encode("utf-8")
        lines.append(raw_b[:499].decode("utf-8", errors="ignore") if len(raw_b) > 499 else brief)
    return ("\n".join(lines) + "\n") if lines else ""


def _read_only_watch_snapshot(workspace: Path, *, run_id: str | None = None) -> dict[str, Any]:
    """Strictly read-only SQLite observer (zero write locks) for live PI monitoring."""
    ws = Path(workspace).resolve()
    db_p = ws / "project.db"
    if not db_p.is_file():
        return {"error": f"project.db not found in {ws}"}
    con = sqlite3.connect(f"file:{db_p}?mode=ro", uri=True, timeout=5.0)
    con.row_factory = sqlite3.Row
    try:
        rrow = (
            con.execute("SELECT run_id, status FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if run_id else con.execute("SELECT run_id, status FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()
        )
        if rrow is None:
            return {"error": "no runs found"}
        rid = str(rrow["run_id"])
        jobs = [dict(r) for r in con.execute("SELECT job_id, op_id, status FROM jobs WHERE run_id=? ORDER BY rowid ASC", (rid,)).fetchall()]
        max_eid = int((con.execute("SELECT COALESCE(MAX(event_id), 0) AS mx FROM events WHERE run_id=?", (rid,)).fetchone() or {"mx": 0})["mx"])
        recent = [
            {"event_id": int(r["event_id"]), "kind": str(r["kind"]), "subject_id": r["subject_id"]}
            for r in con.execute("SELECT event_id, kind, subject_id FROM events WHERE run_id=? ORDER BY event_id DESC LIMIT 8", (rid,)).fetchall()
        ][::-1]
        gpu_slots: list[dict[str, Any]] = []
        gdb = ws / "gpu_slots.db"
        if not gdb.is_file():
            gdb = Path(os.environ.get("GX_GPU_LOCK_DB") or "/tmp/gx_v3_gpu_slots.db")
        if gdb.is_file():
            gcon = sqlite3.connect(f"file:{gdb}?mode=ro", uri=True, timeout=2.0)
            gcon.row_factory = sqlite3.Row
            try:
                gpu_slots = [dict(r) for r in gcon.execute("SELECT uuid, slot, job_id, mib, state FROM gpu_slots ORDER BY uuid, slot").fetchall()]
            finally:
                gcon.close()
        return {"run_id": rid, "status": str(rrow["status"]), "max_event_id": max_eid, "jobs": jobs, "gpu_slots": gpu_slots, **({"gpu_slots_db": str(gdb)} if gdb.is_file() else {}), "recent_events": recent}
    finally:
        con.close()


def _launch_codex_brain(
    sess: ResearchSession, *, workspace: Path, rid: str, prompt_body: str, model: str, effort: str,
    codex_home: str | None, out_file: str | None, extra_header: str = "",
) -> int:
    codex_bin = _find_codex_bin()
    if not codex_bin:
        raise SystemExit("codex binary not found; set GX_CODEX_BIN or install codex")
    ws = Path(workspace).resolve()
    wdir = sess.work_dir.resolve()
    chome = Path(codex_home).resolve() if codex_home else None
    ofile = Path(out_file).resolve() if out_file else None
    station_snap = build_ambient_station_snapshot(
        sess.catalog, gpu_allocator=sess.engine.gpu_allocator, task=prompt_body,
    )
    # Release workspace DB handles BEFORE launching Codex MCP server on the same SQLite DB
    sess.close()
    sess.store.close()
    full_prompt = (
        f"{SYSTEM_PROMPT_LEAD}\n\n"
        f"Workspace: {wdir}\nRun ID: {rid} | Effort: {effort}\n"
        f"{station_snap}\n"
        f"{extra_header}"
        f"Optional `gx_v3` MCP tools (`gx_find`, `gx_run`, `gx_exec`, `gx_fetch`, `gx_delegate`, `gx_send`, `gx_publish`) "
        f"are available alongside your native shell and file tools.\n\n"
        f"---\nResearch Task:\n{prompt_body}"
    )
    env = build_codex_env(codex_home=chome, extra={"GX_STEER_INBOX": str(wdir / ".gx_steer.inbox")})
    grace_s = float(os.environ.get("GX_STEER_GRACE_SECONDS") or "1.5")
    thread_id_box: list[str | None] = [None]
    next_prompt: str | None = full_prompt
    pending_ack_msgs: list[dict[str, Any]] = []
    session_mode: str | None = None
    last_rc = 0
    st_watch = open_store(ws / "project.db")
    try:
        while next_prompt is not None:
            cmd, _ = build_codex_exec_cmd(
                codex_bin=codex_bin, workspace=ws, run_id=rid, seat_id="lead", cwd=wdir,
                model=model, effort=effort, codex_home=chome, blind=False, out_file=ofile,
                session_mode=session_mode, target_session_id=thread_id_box[0],
            )
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
            assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
            stdin_ok = True
            try:
                proc.stdin.write(next_prompt)
                proc.stdin.close()
            except OSError:
                stdin_ok = False
            next_prompt = None
            cur_turn_acks = list(pending_ack_msgs)
            pending_ack_msgs = []

            def _pump_stream(src: Any, dst: Any) -> None:
                for line in src:
                    dst.write(line)
                    dst.flush()
                    if thread_id_box[0] is None:
                        tid = _parse_codex_session_id(line, "")
                        if tid:
                            thread_id_box[0] = tid

            t_out = threading.Thread(target=_pump_stream, args=(proc.stdout, sys.stdout), daemon=True)
            t_err = threading.Thread(target=_pump_stream, args=(proc.stderr, sys.stderr), daemon=True)
            t_out.start()
            t_err.start()
            first_seen: dict[int, float] = {}
            in_flight_eids = {int(m["event_id"]) for m in cur_turn_acks}
            interrupted_for_steer = False
            while proc.poll() is None:
                time.sleep(0.25)
                pi_msgs = sync_steer_inbox(wdir, st_watch, rid, target_seat="lead")
                now_m = time.monotonic()
                new_msgs = [m for m in pi_msgs if int(m["event_id"]) not in in_flight_eids]
                for m in new_msgs:
                    first_seen.setdefault(m["event_id"], now_m)
                stale_msgs = [m for m in new_msgs if (now_m - first_seen.get(m["event_id"], now_m)) >= grace_s]
                if stale_msgs and thread_id_box[0]:
                    # Stop ONLY Codex CLI (never detached GPU jobs!) and WAIT until exited so zero dual-Lead or MCP race!
                    try:
                        proc.send_signal(signal.SIGTERM)
                        proc.wait(timeout=3.0)
                    except Exception:
                        pass
                    if proc.poll() is None:
                        try:
                            proc.kill()
                            proc.wait(timeout=5.0)
                        except Exception:
                            pass
                    interrupted_for_steer = (proc.poll() is not None)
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
            # Commit acks for a resumed steer turn ONLY AFTER stdin write succeeded and resumed process exited cleanly!
            if cur_turn_acks and stdin_ok and exited and last_rc == 0 and not interrupted_for_steer:
                for m in cur_turn_acks:
                    st_watch.ack(m["idempotency_key"])
                sync_steer_inbox(wdir, st_watch, rid, target_seat="lead")
            # Re-read SQLite AFTER old Codex/MCP has completely exited (eliminates MCP/CLI double-delivery race!)
            if exited and thread_id_box[0]:
                rem_msgs = sync_steer_inbox(wdir, st_watch, rid, target_seat="lead")
                if rem_msgs and (interrupted_for_steer or last_rc == 0):
                    lines_st = [
                        f"- [#{m['event_id']} to={m['to']}] {m['text']}"
                        + (f" (refs={m['refs']})" if m.get("refs") else "")
                        for m in rem_msgs
                    ]
                    next_prompt = (
                        "[PI Live Steering]:\n" + "\n".join(lines_st)
                        + "\n\nAcknowledge and adapt your ongoing research accordingly (any detached GPU jobs remain intact)."
                    )
                    pending_ack_msgs = rem_msgs
                    session_mode = "resume"
    finally:
        st_watch.close()
    return last_rc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gx-v3", description="GX v3 Codex-Native Autonomous Scientific Research CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="Start or resume an autonomous research run via OpenAI-compatible Chat API")
    p_crun = sub.add_parser("codex-run", help="Run GX v3 driven by native Codex OAuth / Kimi brain via 7-tool MCP server")
    p_cont = sub.add_parser("continue", help="Continue an active Run or start a linked follow-up Run with new data")
    p_st = sub.add_parser("status", help="Inspect current run status, jobs, and Hypothesis Board")
    p_steer = sub.add_parser("steer", help="Send a live steering message from PI into the run")
    p_rcmd = sub.add_parser("run-cmd", help="Run a native shell/Python command via detached crash-survivable engine")
    p_watch = sub.add_parser("watch", help="Read-only live observer for Run, GPU slots, jobs, and events")
    for p_sub in (p_run, p_crun, p_cont, p_st, p_steer, p_rcmd, p_watch):
        p_sub.add_argument("--workspace", required=True)
    for p_sub in (p_run, p_crun, p_cont):
        p_sub.add_argument("--prompt")
        p_sub.add_argument("--prompt-file")
        p_sub.add_argument("--data", action="append", default=[])
    for p_sub in (p_run, p_crun, p_st, p_steer, p_rcmd, p_watch):
        p_sub.add_argument("--run-id")
    for p_sub in (p_crun, p_cont):
        p_sub.add_argument("--model", default="gpt-6.3-astra")
        p_sub.add_argument("--effort", default="max")
        p_sub.add_argument("--codex-home")
        p_sub.add_argument("--out-file")
    p_run.add_argument("--model", required=True)
    p_run.add_argument("--base-url")
    p_run.add_argument("--max-turns", type=int, default=None)
    p_cont.add_argument("--from-run")
    p_cont.add_argument("--backend", choices=["codex", "api"], default="codex")
    p_cont.add_argument("--base-url")
    p_cont.add_argument("--init-only", action="store_true")
    p_steer.add_argument("--text", required=True)
    p_steer.add_argument("--cancel-jobs", action="store_true", help="Explicitly cancel active GPU/CPU jobs on urgent abort")
    p_rcmd.add_argument("--gpus", type=int, default=0)
    p_rcmd.add_argument("--bg", action="store_true")
    p_rcmd.add_argument("--cwd")
    p_rcmd.add_argument("--timeout", type=float, default=None)
    p_rcmd.add_argument("cmd_argv", nargs=argparse.REMAINDER)
    p_watch.add_argument("--interval", type=float, default=1.0)
    p_watch.add_argument("--once", action="store_true")

    args = parser.parse_args(argv)
    if args.cmd in ("run", "codex-run", "continue") and (os.environ.get("GX_STATION_HOME") or os.environ.get("GX_GLOBAL_CACHE")) and "GX_AUTO_REUSE" not in os.environ:
        os.environ["GX_AUTO_REUSE"] = "1"
    if args.cmd == "watch":
        last_sig = None
        while True:
            snap = _read_only_watch_snapshot(Path(args.workspace), run_id=args.run_id)
            sig = json.dumps(snap, ensure_ascii=False, sort_keys=True)
            if sig != last_sig or args.once:
                print(json.dumps(snap, ensure_ascii=False), flush=True)
                last_sig = sig
            if args.once or snap.get("status") in ("COMPLETED", "FAILED", "CANCELLED") or "error" in snap:
                return 0
            time.sleep(max(0.2, float(args.interval)))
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
                extra_hdr += f"Continued From Run: {cinfo['parent_run_id']}\n"
            extra_hdr += _format_continue_context(sess, cinfo)
            shown_data = list(cinfo.get("ingested_data") or ()) or _ensure_materialized_acquisitions(sess)
            if shown_data:
                extra_hdr += f"Newly Sealed Follow-Up Data: {json.dumps(shown_data, ensure_ascii=False)}\n"
            if args.backend == "codex":
                return _launch_codex_brain(sess, workspace=Path(args.workspace), rid=rid, prompt_body=prompt_body, model=args.model, effort=args.effort, codex_home=args.codex_home, out_file=args.out_file, extra_header=extra_hdr)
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

    sess, rid = open_v3_workspace(Path(args.workspace), run_id=args.run_id, create_new_if_completed=(args.cmd in ("run", "codex-run") and args.run_id is None))
    try:
        if args.cmd == "status":
            sess.engine.reconcile(run_id=rid)
            board = fold_with_provenance(sess.store, sess.artifacts, rid)
            run_row = sess.store.get_run(rid)
            print(json.dumps({"run": run_row, "in_flight_jobs": board["in_flight_jobs"], "terminal_jobs": list(board["terminal_jobs"].keys()), "issues": board["issues"], "milestones": board["sealed_milestones"]}, ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "steer":
            loop_st = ResearchAgentLoop(sess, llm=lambda *a, **kw: {})
            eid = loop_st.send_pi_message(args.text, cancel_jobs=False)
            cancel_rep = loop_st.cancel_active_jobs(reason="pi_urgent_cancel") if args.cancel_jobs else None
            print(json.dumps({
                "queued": True, "delivered": True, "run_id": rid, "event_id": eid,
                "cancel_jobs": bool(args.cancel_jobs), **(cancel_rep or {}),
            }))
            return 0 if not (cancel_rep and cancel_rep["failed_cancels"]) else 1
        if args.cmd == "run-cmd":
            raw_argv = list(args.cmd_argv or ())
            if raw_argv and raw_argv[0] == "--":
                raw_argv = raw_argv[1:]
            if not raw_argv:
                raise SystemExit("run-cmd requires a command after --")
            cmd_str = raw_argv[0] if len(raw_argv) == 1 else shlex.join(raw_argv)
            pi_pending = sync_steer_inbox(sess.work_dir, sess.store, rid)
            if pi_pending:
                for m in pi_pending:
                    print(f"[GX PI STEER #{m['event_id']}]: {m['text']}", file=sys.stderr)
            out_rc = sess.gx_exec(cmd_str, cwd=args.cwd, timeout_seconds=args.timeout, gpus=(int(args.gpus) if args.gpus > 0 else None), bg=bool(args.bg or args.gpus > 0))
            print(json.dumps(out_rc, ensure_ascii=False, indent=2))
            return 0 if out_rc.get("status") in ("SUCCEEDED", "RUNNING", "QUEUED") or out_rc.get("returncode") == 0 else 1
        if args.cmd == "codex-run":
            ing = _ingest_data_files(sess, init_data_paths)
            extra_hdr = f"Sealed Initial Data: {json.dumps(ing, ensure_ascii=False)}\n" if ing else ""
            return _launch_codex_brain(sess, workspace=Path(args.workspace), rid=rid, prompt_body=prompt_body, model=args.model, effort=args.effort, codex_home=args.codex_home, out_file=args.out_file, extra_header=extra_hdr)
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
