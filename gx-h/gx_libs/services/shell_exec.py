"""Peripheral Tier-1 shell execution, work/out auto-sealing & detached shell reconciliation (0 session imports)."""
from __future__ import annotations

from dataclasses import dataclass
import fcntl
import fnmatch
import hashlib
import os
from pathlib import Path
import shutil
import signal
import subprocess
import time
from typing import Any, Callable, Mapping, Sequence
import uuid

from gx_core.capabilities import procs as _gx_procs
from gx_core.errors import SchemaInvalid
from gx_core.v2.artifacts import ArtifactStore
from gx_core.v2.budgets import BudgetLedger
from gx_core.v2.compute import BoundCall, NamedInputEdge
from gx_core.v2.ops_policy import compute_science_key, resolve_policy
from gx_core.v2.store import Store, strict_json_dumps, strict_json_loads
from gx_core.v3.blind import _ensure_py_shim_dir
from gx_core.v3.catalog import _seal_or_reuse_internal, v3_limits_provider
from gx_core.v3.evidence import resolve_validity, scan_all_events
from gx_libs.services.station_discovery import (
    domain_library_paths,
    domain_media_types,
    resolve_default_science_python,
)

EXEC_AUTO_SEAL_MAX_BYTES = 64 * 1024 * 1024
_LOCAL_EXEC_PROCS: dict[str, subprocess.Popen[Any]] = {}
_ACTIVE_INLINE_EXECS: set[tuple[str, str]] = set()
_MEDIA_BY_EXT: dict[str, str] = {
    ".json": "application/json",
    ".csv": "text/csv",
    ".tsv": "text/plain",
    ".txt": "text/plain",
    ".md": "text/plain",
    ".py": "text/plain",
    ".yaml": "text/plain",
    ".yml": "text/plain",
}


def guess_media_type(path: Path) -> str:
    ext = path.suffix.lower()
    return _MEDIA_BY_EXT.get(ext) or domain_media_types().get(ext) or "application/octet-stream"


def stat_out_dir(out_dir: Path) -> dict[str, list[int]]:
    """Fast stat-only snapshot of work/out/ (zero hashing, zero workspace scan, zero file copies)."""
    snap: dict[str, list[int]] = {}
    if not out_dir.is_dir():
        return snap
    for p in out_dir.rglob("*"):
        if p.is_file() and not p.is_symlink() and not p.name.startswith(".gxtmp."):
            try:
                st = p.stat()
                snap[p.relative_to(out_dir).as_posix()] = [
                    int(st.st_ino),
                    int(st.st_mtime_ns),
                    int(st.st_ctime_ns),
                    int(st.st_size),
                ]
            except OSError:
                continue
    return snap


@dataclass(frozen=True)
class ShellExecContext:
    store: Store
    artifacts: ArtifactStore
    budgets: BudgetLedger
    run_id: str
    work_dir: Path
    budget_ref: str
    finalized_work_execs: set[str]
    sync_exec_jobs: set[str]
    ancestor_run_ids_fn: Callable[[], list[str]]
    run_work_dir_fn: Callable[[str], Path]
    find_artifact_run_fn: Callable[[str], str | None]
    root_artifact_key_fn: Callable[[str, str, str | None], tuple[str, str]]
    link_if_ancestor_fn: Callable[[str], str]
    reconcile_and_pump_fn: Callable[..., list[str]]
    submit_and_launch_fn: Callable[..., tuple[dict[str, Any], str | None]]
    wait_job_slice_fn: Callable[..., dict[str, Any]]
    format_job_summary_fn: Callable[..., dict[str, Any]]
    fit_implicit_wall_fn: Callable[[int, int], int]
    mcp_wait_slice_fn: Callable[[], float]
    sync_steer_inbox_fn: Callable[..., list[dict[str, Any]]]
    clash_http_proxy: str
    clash_socks_proxy: str


def build_exec_env(
    ctx: ShellExecContext, *, out_dir: Path | None = None, extra: Mapping[str, str] | None = None
) -> dict[str, str]:
    sci_py = resolve_default_science_python()
    shim_dir = _ensure_py_shim_dir(ctx.work_dir, sci_py)
    sci_bins = ([shim_dir] if shim_dir else []) + [str(Path(sci_py).parent)]
    py_parts = [
        str(ctx.work_dir),
        *domain_library_paths(),
        *([os.environ["PYTHONPATH"]] if os.environ.get("PYTHONPATH") else ()),
    ]
    env = {
        "PATH": os.pathsep.join(
            dict.fromkeys([*sci_bins, *(p for p in os.environ.get("PATH", "").split(os.pathsep) if p)])
        ),
        "GX_WORK_DIR": str(ctx.work_dir),
        "PYTHONPATH": os.pathsep.join(dict.fromkeys(py_parts)),
        "PYTHONDONTWRITEBYTECODE": "1",
        "HTTP_PROXY": os.environ.get("HTTP_PROXY") or ctx.clash_http_proxy,
        "HTTPS_PROXY": os.environ.get("HTTPS_PROXY") or ctx.clash_http_proxy,
        "ALL_PROXY": os.environ.get("ALL_PROXY") or ctx.clash_socks_proxy,
        "NO_PROXY": "localhost,127.0.0.1,::1",
    }
    if out_dir is not None:
        env["GX_OUT_DIR"] = str(out_dir)
    if extra:
        env.update(extra)
    return env


def has_active_shell_exec(ctx: ShellExecContext, *, exclude_job_id: str | None = None) -> bool:
    """True if another inline or detached gx_exec is currently active in this workspace."""
    wd_key = str(ctx.work_dir)
    if any(w == wd_key and j != exclude_job_id for w, j in list(_ACTIVE_INLINE_EXECS)):
        return True
    sh_dir = ctx.work_dir / ".gx_exec_jobs"
    if sh_dir.is_dir():
        for sf in sh_dir.glob("gxj_sh_*.json"):
            if exclude_job_id and sf.stem == exclude_job_id:
                continue
            try:
                d = strict_json_loads(sf.read_bytes(), require_object=True)
                if d.get("run_id") == ctx.run_id and not d.get("finalized"):
                    return True
            except Exception:
                continue
    if exclude_job_id:
        row = ctx.store.conn.execute(
            "SELECT 1 FROM jobs WHERE run_id=? AND job_id!=? AND status IN ('CREATED','SUBMITTING','RUNNING') "
            "AND exec_json LIKE '%\"work_exec\":true%' LIMIT 1",
            (ctx.run_id, exclude_job_id),
        ).fetchone()
    else:
        row = ctx.store.conn.execute(
            "SELECT 1 FROM jobs WHERE run_id=? AND status IN ('CREATED','SUBMITTING','RUNNING') "
            "AND exec_json LIKE '%\"work_exec\":true%' LIMIT 1",
            (ctx.run_id,),
        ).fetchone()
    return row is not None


def resolve_exec_input_edge(
    ctx: ShellExecContext,
    spec_item: str,
    *,
    base_dir: Path | None = None,
    auto_seal_local: bool = False,
    seat_id: str = "lead",
) -> tuple[dict[str, Any] | None, str | None]:
    s = str(spec_item or "").strip()
    if not s:
        return None, "empty input reference"
    art_run = ctx.find_artifact_run_fn(s)
    if art_run is not None:
        return {"origin_run": art_run, "ref": s}, None
    p_raw = Path(s)
    if p_raw.is_absolute():
        cand = p_raw.resolve()
    else:
        bdir = (base_dir or ctx.work_dir).resolve()
        cand = (bdir / p_raw).resolve()
        if not cand.is_file() and bdir != ctx.work_dir:
            alt = (ctx.work_dir / p_raw).resolve()
            if alt.is_file():
                cand = alt
    if not cand.is_file():
        return None, f"unresolved input {s!r}: file not found"
    raw_bytes = cand.read_bytes()
    cur_sha, cand_str = hashlib.sha256(raw_bytes).hexdigest(), str(cand)
    allowed_runs = [ctx.run_id, *ctx.ancestor_run_ids_fn()]
    path_was_tracked = False

    for rid in allowed_runs:
        rdir = (ctx.run_work_dir_fn(rid) / "results").resolve()
        if cand.is_relative_to(rdir):
            rel_res = cand.relative_to(rdir).parts
            if len(rel_res) >= 2:
                jid, oname_c = rel_res[0], "/".join(rel_res[1:])
                if jid.startswith("reused_"):
                    sk_pref = jid[7:]
                    reused_evs = [
                        ev["payload"]
                        for ev in reversed(scan_all_events(ctx.store, rid))
                        if ev["kind"] == "job.reused"
                        and str((ev.get("payload") or {}).get("science_key") or "").startswith(sk_pref)
                    ]
                    if reused_evs:
                        path_was_tracked = True
                        for rp in reused_evs:
                            if str(rp.get("output_name") or "") == oname_c and rp.get("ref"):
                                try:
                                    rart = ctx.artifacts.describe(str(rp["ref"]), run_id=rid)
                                    if rart.sha256 == cur_sha:
                                        return {"origin_run": rid, "ref": rart.ref, "output_name": oname_c}, None
                                except Exception:
                                    pass
                                break
                else:
                    jrow = ctx.store.conn.execute(
                        "SELECT run_id, completion_ref FROM jobs WHERE job_id=? AND run_id=?",
                        (jid, rid),
                    ).fetchone()
                    if jrow is not None:
                        path_was_tracked = True
                        if jrow["completion_ref"]:
                            try:
                                omap = ctx.artifacts.read_json(str(jrow["completion_ref"]), run_id=rid).get("outputs") or {}
                                ent = omap.get(oname_c)
                                if isinstance(ent, Mapping) and ent.get("artifact_ref") and ent.get("sha256") == cur_sha:
                                    return {"origin_run": rid, "ref": str(ent["artifact_ref"]), "output_name": oname_c}, None
                            except Exception:
                                pass

    blobs_root = ctx.artifacts.blobs_dir.resolve()
    if cand.is_relative_to(blobs_root):
        rel_b = cand.relative_to(blobs_root).parts
        if (
            len(rel_b) != 2
            or len(rel_b[1]) != 64
            or rel_b[0] != rel_b[1][:2]
            or not all(c in "0123456789abcdef" for c in rel_b[1].lower())
        ):
            return None, f"invalid CAS blob path {s!r}; pass explicit artifact ref"
        expected_sha = rel_b[1].lower()
        if cur_sha != expected_sha:
            return None, f"corrupted CAS blob {s!r}: expected sha256 {expected_sha}, got {cur_sha}"
        arows = ctx.store.conn.execute(
            f"SELECT run_id, ref, origin_ref FROM artifacts WHERE sha256=? "
            f"AND run_id IN ({','.join('?' for _ in allowed_runs)})",
            (expected_sha, *allowed_runs),
        ).fetchall()
        root_groups: dict[tuple[str, str], list[tuple[str, str]]] = {}
        for ar in arows:
            rr, rf = str(ar["run_id"]), str(ar["ref"])
            root_groups.setdefault(ctx.root_artifact_key_fn(rr, rf, str(ar["origin_ref"] or "")), []).append((rr, rf))
        if len(root_groups) == 1:
            cands_g = next(iter(root_groups.values()))
            chosen = next(((rr, rf) for rr, rf in cands_g if rr == ctx.run_id), cands_g[0])
            try:
                ctx.artifacts.verify(chosen[1], run_id=chosen[0])
            except Exception as exc:
                return None, f"corrupted CAS blob {s!r}: {exc}"
            return {"origin_run": chosen[0], "ref": chosen[1]}, None
        if len(root_groups) > 1:
            return None, f"ambiguous CAS blob path {s!r} matches {len(root_groups)} distinct artifacts; pass explicit ref instead"
        return None, f"untracked CAS blob path {s!r}; pass explicit artifact ref"

    matched_src_owners: dict[tuple[str, str], dict[str, Any]] = {}
    matched_exec_edge: dict[str, Any] | None = None
    for rid in allowed_runs:
        rwdir = ctx.run_work_dir_fn(rid)
        for ev in reversed(scan_all_events(ctx.store, rid)):
            k, p = ev["kind"], ev["payload"]
            if k in ("source.acquired", "source.materialized") and p.get("ref"):
                rec_abs = ({str(Path(str(p["path"])).resolve())} if p.get("path") else set()) | (
                    {str((rwdir / str(p["rel_path"])).resolve())} if p.get("rel_path") else set()
                )
                if cand_str in rec_abs:
                    path_was_tracked = True
                    if p.get("sha256") == cur_sha:
                        orun, rf = str(p.get("origin_run") or rid), str(p["ref"])
                        matched_src_owners.setdefault(
                            ctx.root_artifact_key_fn(orun, rf, None),
                            {"origin_run": orun, "source_id": p.get("source_id"), "ref": rf},
                        )
            elif k == "exec.completed" and matched_exec_edge is None:
                for so in p.get("sealed_outputs") or ():
                    if (
                        isinstance(so, Mapping)
                        and so.get("ref")
                        and so.get("path")
                        and str((rwdir / str(so["path"])).resolve()) == cand_str
                    ):
                        path_was_tracked = True
                        if so.get("sha256") == cur_sha:
                            matched_exec_edge = {"origin_run": rid, "ref": str(so["ref"])}
                            break
    if len(matched_src_owners) == 1:
        return next(iter(matched_src_owners.values())), None
    if len(matched_src_owners) > 1:
        return None, f"ambiguous materialized path {s!r} matches {len(matched_src_owners)} distinct acquisitions; pass explicit artifact ref"
    if matched_exec_edge is not None:
        return matched_exec_edge, None
    if path_was_tracked:
        return None, f"tampered tracked path {s!r}: content sha256 differs from sealed record"
    if cand.is_relative_to((ctx.work_dir / "out").resolve()) and has_active_shell_exec(ctx):
        return None, f"unfinalized out/ file {s!r} while another gx_exec is active"
    if auto_seal_local:
        loc_t = cand.resolve().relative_to(ctx.work_dir).as_posix() if cand.resolve().is_relative_to(ctx.work_dir) else str(cand.resolve())
        want_orig = f"path:{seat_id}:{loc_t}"
        ar_dup = ctx.store.conn.execute(
            "SELECT ref FROM artifacts WHERE run_id=? AND sha256=? AND object_type='gx.local_input/1' "
            "AND origin_ref=? ORDER BY rowid DESC LIMIT 1",
            (ctx.run_id, cur_sha, want_orig),
        ).fetchone()
        if ar_dup is not None:
            dup_ref = str(ar_dup["ref"])
            try:
                dup_ok = ctx.artifacts.verify(dup_ref, run_id=ctx.run_id).sha256 == cur_sha
            except Exception:
                dup_ok = False
            if not dup_ok:
                return None, f"corrupted local artifact {dup_ref} for {s!r}"
            dup_val = resolve_validity(
                ctx.store, ctx.artifacts, [ctx.run_id], [{"origin_run": ctx.run_id, "ref": dup_ref}]
            )[0]
            if dup_val != "VALID":
                return None, f"retracted or invalid local artifact {dup_ref} for {s!r} ({dup_val})"
            return {"origin_run": ctx.run_id, "ref": dup_ref}, None
        art = _seal_or_reuse_internal(
            ctx.store,
            ctx.artifacts,
            ctx.run_id,
            raw_bytes,
            media_type=guess_media_type(cand),
            object_type="gx.local_input/1",
            origin_ref=want_orig,
        )
        return {"origin_run": ctx.run_id, "ref": art.ref}, None
    return None, f"untracked local path {s!r} (acquire via gx_fetch or pass sealed ref for lineage)"


def _match_exec_rules(rel: str, name: str, rules: Sequence[Any], matched_pats: set[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for pat, edges, unres in rules:
        if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(f"out/{rel}", pat):
            matched_pats.add(pat)
            for ed in [*edges, *({"corrupt": True, "ref": f"unresolved:{u}"} for u in unres)]:
                if ed not in out:
                    out.append(ed)
    return out


def _prior_exec_out_refs(ctx: ShellExecContext) -> dict[tuple[str, str], dict[str, Any]]:
    return {
        (str(so["path"]), str(so["sha256"])): dict(so)
        for prev_ev in scan_all_events(ctx.store, ctx.run_id)
        if prev_ev["kind"] == "exec.completed"
        for so in (prev_ev["payload"].get("sealed_outputs") or ())
        if isinstance(so, Mapping) and so.get("path") and so.get("sha256") and so.get("ref")
    }


def _prior_exec_out_sigs(ctx: ShellExecContext) -> set[tuple[str, int, int, int, int]]:
    return {
        (str(so["path"]), int(so["ino"]), int(so["mtime_ns"]), int(so["ctime_ns"]), int(so["bytes"]))
        for prev_ev in scan_all_events(ctx.store, ctx.run_id)
        if prev_ev["kind"] == "exec.completed"
        for so in (prev_ev["payload"].get("sealed_outputs") or ())
        if isinstance(so, Mapping) and so.get("path") and so.get("ino") is not None and so.get("mtime_ns") is not None
    }


def _seal_changed_out_files(
    ctx: ShellExecContext,
    *,
    out_dir: Path,
    before: Mapping[str, Sequence[int]],
    input_rules: Sequence[Any],
    lineage_warnings: list[str],
    seat_id: str,
    rc: int,
    interrupted: bool,
    job_tag: str,
    skip_rels: set[str] | None = None,
    matched_patterns: set[str] | None = None,
) -> tuple[list[dict[str, Any]], list[tuple[str, list[dict[str, Any]]]]]:
    sealed: list[dict[str, Any]] = []
    derived_to_log: list[tuple[str, list[dict[str, Any]]]] = []
    matched = matched_patterns if matched_patterns is not None else set()
    prior_out_refs = _prior_exec_out_refs(ctx) if not interrupted else {}
    prior_sigs = _prior_exec_out_sigs(ctx)
    other_active = has_active_shell_exec(ctx, exclude_job_id=job_tag)
    if not out_dir.is_dir():
        return sealed, derived_to_log
    for p in sorted(out_dir.rglob("*")):
        if not p.is_file() or p.is_symlink() or p.name.startswith(".gxtmp."):
            continue
        rel = p.relative_to(out_dir).as_posix()
        if skip_rels and rel in skip_rels:
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        sig = [int(st.st_ino), int(st.st_mtime_ns), int(st.st_ctime_ns), int(st.st_size)]
        if list(before.get(rel) or ()) == sig:
            continue
        if not interrupted and rc != 0 and st.st_size == 0:
            continue
        if (f"out/{rel}", sig[0], sig[1], sig[2], sig[3]) in prior_sigs:
            continue
        explicit_match = any(
            pat != "*" and (fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(p.name, pat) or fnmatch.fnmatch(f"out/{rel}", pat))
            for pat, _, _ in input_rules
        )
        if other_active and not interrupted and not explicit_match:
            cand_edges = _match_exec_rules(rel, p.name, input_rules, matched)
            if not cand_edges:
                lineage_warnings.append(
                    f"skipped auto-seal of out/{rel} while another gx_exec is active; declare explicit output path or use gx_run"
                )
                continue
            if st.st_size > EXEC_AUTO_SEAL_MAX_BYTES:
                lineage_warnings.append(
                    f"skipped auto-seal of oversized out/{rel} ({st.st_size} bytes > {EXEC_AUTO_SEAL_MAX_BYTES}; emit gx.dataset_manifest/1 instead)"
                )
                continue
            data = p.read_bytes()
            amb_edges = [{"corrupt": True, "ref": f"concurrent_ambiguous_out:{job_tag}:{rel}"}, *cand_edges]
            art = ctx.artifacts.seal(
                ctx.run_id,
                data,
                media_type=guess_media_type(p),
                object_type="gx.work_output/1",
                origin_ref=f"exec:{seat_id}:{job_tag}",
            )
            sealed.append(
                {
                    "path": f"out/{rel}",
                    "ref": art.ref,
                    "sha256": art.sha256,
                    "bytes": art.bytes,
                    "ino": sig[0],
                    "mtime_ns": sig[1],
                    "ctime_ns": sig[2],
                    "parent_edges": amb_edges,
                }
            )
            derived_to_log.append((art.ref, amb_edges))
            continue
        if st.st_size > EXEC_AUTO_SEAL_MAX_BYTES:
            lineage_warnings.append(
                f"skipped auto-seal of oversized out/{rel} ({st.st_size} bytes > {EXEC_AUTO_SEAL_MAX_BYTES}; emit gx.dataset_manifest/1 instead)"
            )
            continue
        data = p.read_bytes()
        dsha = hashlib.sha256(data).hexdigest()
        medges = _match_exec_rules(rel, p.name, input_rules, matched)
        if interrupted:
            medges = [{"corrupt": True, "ref": f"interrupted_exec:{job_tag}:{rel}"}, *medges]
        else:
            prev_same = prior_out_refs.get((f"out/{rel}", dsha))
            if prev_same is not None and not medges:
                sealed.append(
                    {
                        "path": f"out/{rel}",
                        "ref": str(prev_same["ref"]),
                        "sha256": dsha,
                        "bytes": st.st_size,
                        "ino": sig[0],
                        "mtime_ns": sig[1],
                        "ctime_ns": sig[2],
                        "reused_existing": True,
                    }
                )
                continue
        art = ctx.artifacts.seal(
            ctx.run_id,
            data,
            media_type=guess_media_type(p),
            object_type="gx.work_output/1",
            origin_ref=f"exec:{seat_id}:{job_tag}",
        )
        sealed.append(
            {
                "path": f"out/{rel}",
                "ref": art.ref,
                "sha256": art.sha256,
                "bytes": art.bytes,
                "ino": sig[0],
                "mtime_ns": sig[1],
                "ctime_ns": sig[2],
                **({"parent_edges": medges} if medges else {}),
            }
        )
        if medges:
            derived_to_log.append((art.ref, medges))
    return sealed, derived_to_log


def _format_exec_reply(
    ctx: ShellExecContext,
    *,
    command: str,
    run_cwd: Path,
    seat_id: str,
    rc: int,
    timed_out: bool,
    stdout: str,
    stderr: str,
    sealed: list[dict[str, Any]],
    derived_to_log: Sequence[tuple[str, list[dict[str, Any]]]],
    lineage_warnings: list[str],
    job_id: str | None = None,
) -> dict[str, Any]:
    exec_payload: dict[str, Any] = {
        "command": command[:500],
        "cwd": str(run_cwd),
        "returncode": rc,
        "timed_out": timed_out,
        "sealed_outputs": sealed,
        **({"job_id": job_id} if job_id else {}),
        **({"lineage_warnings": lineage_warnings} if lineage_warnings else {}),
    }
    with ctx.store.tx():
        for oref, pedges in derived_to_log:
            ctx.store.append(
                ctx.run_id,
                "source.derived",
                seat_id,
                {"origin_run": ctx.run_id, "ref": oref, "parent_edges": pedges},
                subject_id=oref,
            )
        ctx.store.append(ctx.run_id, "exec.completed", seat_id, exec_payload, subject_id=job_id)
    out_log_p = None
    err_log_p = None
    if len(stdout or "") > 8000 or len(stderr or "") > 4000:
        ldir = ctx.work_dir / ".gx_exec_logs"
        ldir.mkdir(exist_ok=True)
        tag = uuid.uuid4().hex[:8]
        if len(stdout or "") > 8000:
            p_o = ldir / f"{tag}.stdout.log"
            p_o.write_text(stdout or "", encoding="utf-8")
            out_log_p = str(p_o)
        if len(stderr or "") > 4000:
            p_e = ldir / f"{tag}.stderr.log"
            p_e.write_text(stderr or "", encoding="utf-8")
            err_log_p = str(p_e)
    out_res: dict[str, Any] = {
        "returncode": rc,
        "timed_out": timed_out,
        "stdout": (stdout or "")[-8000:],
        "stderr": (stderr or "")[-4000:],
        "sealed_outputs": sealed,
        **({"job_id": job_id, "exec_id": job_id} if job_id else {}),
        **(
            {
                "stdout_truncated": True,
                "stdout_total_chars": len(stdout),
                **({"stdout_log_path": out_log_p} if out_log_p else {}),
            }
            if len(stdout or "") > 8000
            else {}
        ),
        **(
            {"stderr_truncated": True, **({"stderr_log_path": err_log_p} if err_log_p else {})}
            if len(stderr or "") > 4000
            else {}
        ),
        **({"lineage_warnings": lineage_warnings} if lineage_warnings else {}),
    }
    if seat_id == "lead":
        pi_pending = ctx.sync_steer_inbox_fn(ctx.work_dir, ctx.store, ctx.run_id, target_seat="lead")
        if pi_pending:
            out_res["pi_steer"] = [
                {"event_id": m["event_id"], "text": m["text"], "refs": m["refs"]} for m in pi_pending
            ]
    return out_res


def finalize_exec_result(
    ctx: ShellExecContext,
    *,
    command: str,
    run_cwd: Path,
    seat_id: str,
    rc: int,
    timed_out: bool,
    stdout: str,
    stderr: str,
    out_dir: Path,
    before: Mapping[str, Sequence[int]],
    input_rules: Sequence[Any],
    lineage_warnings: list[str],
    job_id: str | None = None,
    cancelled: bool = False,
    exec_tag: str | None = None,
) -> dict[str, Any]:
    warnings = list(lineage_warnings)
    matched_patterns: set[str] = set()
    interrupted = bool(timed_out or cancelled)
    with open(ctx.work_dir / ".gx_out_seal.lock", "a+") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        try:
            sealed, derived_to_log = _seal_changed_out_files(
                ctx,
                out_dir=out_dir,
                before=before,
                input_rules=input_rules,
                lineage_warnings=warnings,
                seat_id=seat_id,
                rc=rc,
                interrupted=interrupted,
                job_tag=exec_tag or job_id or "inline",
                matched_patterns=matched_patterns,
            )
            warnings.extend(
                f"input lineage pattern {pat!r} matched no newly sealed outputs"
                for pat, _, _ in input_rules
                if pat not in matched_patterns
            )
            return _format_exec_reply(
                ctx,
                command=command,
                run_cwd=run_cwd,
                seat_id=seat_id,
                rc=rc,
                timed_out=timed_out,
                stdout=stdout,
                stderr=stderr,
                sealed=sealed,
                derived_to_log=derived_to_log,
                lineage_warnings=warnings,
                job_id=job_id,
            )
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)


def detached_shell_state_path(work_dir: Path, job_id: str) -> Path:
    return work_dir / ".gx_exec_jobs" / f"{job_id}.json"


def poll_detached_shell(ctx: ShellExecContext, job_id: str) -> dict[str, Any] | None:
    """Reconcile a foreground-sliced native shell job (zero-kill MCP slice promotion, durable across reopen)."""
    st_path = detached_shell_state_path(ctx.work_dir, job_id)
    if not st_path.is_file():
        return None
    lock_path = st_path.with_suffix(".lock")
    with open(lock_path, "a+") as jlfh:
        fcntl.flock(jlfh.fileno(), fcntl.LOCK_EX)
        try:
            try:
                doc = strict_json_loads(st_path.read_bytes(), require_object=True)
            except Exception:
                return None
            if doc.get("run_id") != ctx.run_id:
                return None
            if doc.get("finalized"):
                return dict(doc.get("summary") or {"job_id": job_id, "status": str(doc.get("status") or "SUCCEEDED")})
            pid = int(doc.get("pid") or 0)
            start_ticks = doc.get("start_ticks")
            rc_path = Path(str(doc.get("rc_path") or ""))
            proc = _LOCAL_EXEC_PROCS.get(job_id)
            rc_val: int | None = None
            if proc is not None:
                polled = proc.poll()
                if polled is not None:
                    rc_val = int(polled)
                    _LOCAL_EXEC_PROCS.pop(job_id, None)
            if rc_val is None and rc_path.is_file():
                try:
                    rc_val = int(rc_path.read_text(encoding="utf-8").strip())
                except Exception:
                    rc_val = None
                if rc_val is not None and proc is not None:
                    try:
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
                    _LOCAL_EXEC_PROCS.pop(job_id, None)
            if rc_val is None and pid > 0 and _gx_procs.is_alive(pid, start_ticks):
                return {
                    "job_id": job_id,
                    "run_id": ctx.run_id,
                    "method": "exec.shell@1",
                    "status": "RUNNING",
                    "detached": True,
                }
            is_canc = bool(doc.get("cancelled"))
            missing_rc = (not rc_path.is_file()) or (rc_val is None)
            interrupted = is_canc or missing_rc
            eff_rc = -9 if interrupted else int(rc_val)
            out_p, err_p = Path(str(doc.get("stdout_path") or "")), Path(str(doc.get("stderr_path") or ""))
            s_out = out_p.read_text(encoding="utf-8", errors="replace") if out_p.is_file() else ""
            s_err = err_p.read_text(encoding="utf-8", errors="replace") if err_p.is_file() else ""
            already_logged = ctx.store.conn.execute(
                "SELECT 1 FROM events WHERE run_id=? AND kind='exec.completed' AND subject_id=? LIMIT 1",
                (ctx.run_id, job_id),
            ).fetchone()
            if not already_logged:
                rep = finalize_exec_result(
                    ctx,
                    command=str(doc.get("command") or ""),
                    run_cwd=Path(str(doc.get("cwd") or ctx.work_dir)),
                    seat_id=str(doc.get("seat_id") or "lead"),
                    rc=eff_rc,
                    timed_out=False,
                    stdout=s_out,
                    stderr=s_err,
                    out_dir=ctx.work_dir / "out",
                    before=doc.get("pre_out") or {},
                    input_rules=doc.get("input_rules") or (),
                    lineage_warnings=list(doc.get("lineage_warnings") or ()),
                    job_id=job_id,
                    cancelled=interrupted,
                )
                sealed_list = list(rep.get("sealed_outputs") or ())
            else:
                ev_row = ctx.store.conn.execute(
                    "SELECT payload_json FROM events WHERE run_id=? AND kind='exec.completed' AND subject_id=? LIMIT 1",
                    (ctx.run_id, job_id),
                ).fetchone()
                sealed_list = list(
                    (strict_json_loads(ev_row["payload_json"], require_object=True).get("sealed_outputs") or ())
                    if ev_row
                    else ()
                )
            status_s = (
                "CANCELLED"
                if is_canc
                else ("OUTCOME_UNKNOWN" if missing_rc else ("SUCCEEDED" if eff_rc == 0 else "FAILED"))
            )
            outs_map = {
                str(s["path"]).removeprefix("out/"): str(s["ref"])
                for s in sealed_list
                if isinstance(s, Mapping) and s.get("path") and s.get("ref")
            }
            summary = {
                "job_id": job_id,
                "run_id": ctx.run_id,
                "method": "exec.shell@1",
                "status": status_s,
                "exit_code": eff_rc,
                "outputs": outs_map,
                "sealed_outputs": sealed_list,
                **({"cancelled": True} if is_canc else {}),
                **({"unknown_reason": "process_exited_without_rc"} if (missing_rc and not is_canc) else {}),
                **({"stdout_tail": s_out[-1200:].strip()} if s_out.strip() else {}),
                **({"stderr_tail": s_err[-1200:].strip()} if s_err.strip() else {}),
            }
            doc.update({"finalized": True, "status": status_s, "returncode": eff_rc, "summary": summary})
            tmp_st = st_path.with_suffix(".json.tmp")
            tmp_st.write_text(strict_json_dumps(doc), encoding="utf-8")
            os.replace(tmp_st, st_path)
            for fp in (out_p, err_p, rc_path):
                fp.unlink(missing_ok=True)
            return summary
        finally:
            fcntl.flock(jlfh.fileno(), fcntl.LOCK_UN)


def cancel_detached_shell(
    ctx: ShellExecContext, job_id: str, *, reason: str = "cancelled_by_lead"
) -> dict[str, Any] | None:
    st_path = detached_shell_state_path(ctx.work_dir, job_id)
    if not st_path.is_file():
        return None
    lock_path = st_path.with_suffix(".lock")
    with open(lock_path, "a+") as jlfh:
        fcntl.flock(jlfh.fileno(), fcntl.LOCK_EX)
        try:
            doc = strict_json_loads(st_path.read_bytes(), require_object=True)
            if doc.get("run_id") != ctx.run_id:
                return None
            if not doc.get("finalized"):
                pid = int(doc.get("pid") or 0)
                start_ticks = doc.get("start_ticks")
                rc_path = Path(str(doc.get("rc_path") or ""))
                proc = _LOCAL_EXEC_PROCS.get(job_id)
                already_done = (
                    rc_path.is_file()
                    or (proc is not None and proc.poll() is not None)
                    or (pid > 0 and not _gx_procs.is_alive(pid, start_ticks))
                )
                if not already_done:
                    if pid > 0:
                        try:
                            os.killpg(pid, signal.SIGKILL)
                        except OSError:
                            try:
                                os.kill(pid, signal.SIGKILL)
                            except OSError:
                                pass
                    if proc is not None:
                        _LOCAL_EXEC_PROCS.pop(job_id, None)
                        try:
                            proc.wait(timeout=3.0)
                        except Exception:
                            pass
                    if not rc_path.is_file():
                        doc["cancelled"] = True
                        tmp_st = st_path.with_suffix(".json.tmp")
                        tmp_st.write_text(strict_json_dumps(doc), encoding="utf-8")
                        os.replace(tmp_st, st_path)
        finally:
            fcntl.flock(jlfh.fileno(), fcntl.LOCK_UN)
    summ = poll_detached_shell(ctx, job_id) or {"status": "CANCELLED"}
    return {"kind": "cancel", "job_id": job_id, "status": summ["status"], "reason": reason}


def finalize_compute_exec(
    ctx: ShellExecContext, job_id: str, *, hold_lock: bool = True
) -> dict[str, Any] | None:
    """Idempotently materialize detached exec.shell@1 outputs to work/out/ and log per-output lineage."""
    if job_id in ctx.finalized_work_execs:
        return None
    if ctx.store.conn.execute(
        "SELECT 1 FROM events WHERE run_id=? AND kind='exec.completed' AND subject_id=? LIMIT 1",
        (ctx.run_id, job_id),
    ).fetchone():
        ctx.finalized_work_execs.add(job_id)
        return None
    row = ctx.store.conn.execute(
        "SELECT status, completion_ref, exec_json FROM jobs WHERE job_id=? AND run_id=?",
        (job_id, ctx.run_id),
    ).fetchone()
    if not row or str(row["status"]) not in ("SUCCEEDED", "FAILED", "CANCELLED", "OUTCOME_UNKNOWN"):
        return None
    ex = strict_json_loads(row["exec_json"], require_object=True) if row["exec_json"] else {}
    if not ex.get("work_exec"):
        return None

    def _do() -> dict[str, Any] | None:
        if ctx.store.conn.execute(
            "SELECT 1 FROM events WHERE run_id=? AND kind='exec.completed' AND subject_id=? LIMIT 1",
            (ctx.run_id, job_id),
        ).fetchone():
            ctx.finalized_work_execs.add(job_id)
            return None
        comp = ctx.artifacts.read_json(str(row["completion_ref"]), run_id=ctx.run_id) if row["completion_ref"] else {}
        t_out = bool(comp.get("timed_out"))
        is_canc = bool(comp.get("cancelled")) or str(row["status"]) == "CANCELLED"
        is_interrupted = t_out or is_canc or str(row["status"]) == "OUTCOME_UNKNOWN"
        rc_v = (
            -9
            if (t_out or is_canc)
            else int(comp.get("exit_code") if comp.get("exit_code") is not None else (0 if row["status"] == "SUCCEEDED" else 1))
        )
        rules = ex.get("work_exec_rules") or ()
        warnings = list(ex.get("work_exec_warnings") or ())
        out_dir = ctx.work_dir / "out"
        jdir = Path(ex.get("job_dir") or "")
        out_dir.mkdir(exist_ok=True)
        out_root = out_dir.resolve()
        sealed: list[dict[str, Any]] = []
        derived_to_log: list[tuple[str, list[dict[str, Any]]]] = []
        matched_pats: set[str] = set()
        installed_rels: set[str] = set()
        comp_items = [
            (rel, ent)
            for rel, ent in sorted((comp.get("outputs") or {}).items())
            if isinstance(ent, Mapping) and ent.get("artifact_ref")
        ]
        if not is_interrupted and comp_items:
            for rel, _ent in comp_items:
                dst = (out_dir / rel).resolve()
                if not dst.is_relative_to(out_root):
                    continue
                if dst.is_dir():
                    raise IsADirectoryError(f"cannot replace directory with output: {dst}")
                cur_a = dst.parent
                while cur_a != out_root and cur_a.is_relative_to(out_root):
                    if (cur_a.exists() or cur_a.is_symlink()) and not cur_a.is_dir():
                        raise FileExistsError(f"ancestor is not a directory: {cur_a}")
                    cur_a = cur_a.parent
            staged: list[tuple[Path, Path, str, Mapping[str, Any]]] = []
            try:
                for rel, ent in comp_items:
                    dst = (out_dir / rel).resolve()
                    if not dst.is_relative_to(out_root):
                        continue
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    tmp_p = dst.parent / f".gxtmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
                    shutil.copy2(ctx.artifacts.blob_path(str(ent["artifact_ref"]), run_id=ctx.run_id), tmp_p)
                    staged.append((tmp_p, dst, rel, ent))
            except Exception:
                for tmp_p, _, _, _ in staged:
                    tmp_p.unlink(missing_ok=True)
                raise
            prior_out_refs = _prior_exec_out_refs(ctx)
            for tmp_p, dst, rel, ent in staged:
                os.replace(tmp_p, dst)
                installed_rels.add(rel)
                st_i = dst.stat()
                oref = str(ent["artifact_ref"])
                asha = str(ent.get("sha256") or "")
                abytes = int(ent.get("bytes") or 0)
                medges = _match_exec_rules(rel, dst.name, rules, matched_pats)
                im = {"ino": int(st_i.st_ino), "mtime_ns": int(st_i.st_mtime_ns), "ctime_ns": int(st_i.st_ctime_ns)}
                prev_same = prior_out_refs.get((f"out/{rel}", asha))
                if prev_same is not None and not medges:
                    sealed.append(
                        {
                            "path": f"out/{rel}",
                            "ref": str(prev_same["ref"]),
                            "sha256": asha,
                            "bytes": abytes,
                            "reused_existing": True,
                            **im,
                        }
                    )
                    if oref != str(prev_same["ref"]):
                        derived_to_log.append(
                            (oref, [{"origin_run": ctx.run_id, "role": "identical_rewrite", "ref": str(prev_same["ref"])}])
                        )
                    continue
                sealed.append(
                    {
                        "path": f"out/{rel}",
                        "ref": oref,
                        "sha256": asha,
                        "bytes": abytes,
                        **im,
                        **({"parent_edges": medges} if medges else {}),
                    }
                )
                if medges:
                    derived_to_log.append((oref, medges))
        extra_sealed, extra_derived = _seal_changed_out_files(
            ctx,
            out_dir=out_dir,
            before=ex.get("work_exec_pre_out") or {},
            input_rules=rules,
            lineage_warnings=warnings,
            seat_id=str(ex.get("work_exec_seat") or "lead"),
            rc=rc_v,
            interrupted=is_interrupted,
            job_tag=job_id,
            skip_rels=installed_rels,
            matched_patterns=matched_pats,
        )
        sealed.extend(extra_sealed)
        derived_to_log.extend(extra_derived)
        warnings.extend(
            f"input lineage pattern {pat!r} matched no newly sealed outputs"
            for pat, _, _ in rules
            if pat not in matched_pats
        )
        s_out = (
            (jdir / "stdout.log").read_text(encoding="utf-8", errors="replace")
            if (jdir.is_dir() and (jdir / "stdout.log").is_file())
            else ""
        )
        s_err = (
            (jdir / "stderr.log").read_text(encoding="utf-8", errors="replace")
            if (jdir.is_dir() and (jdir / "stderr.log").is_file())
            else ""
        )
        rep = _format_exec_reply(
            ctx,
            command=str(ex.get("work_exec_cmd") or ""),
            run_cwd=Path(str(ex.get("work_exec_cwd") or ctx.work_dir)),
            seat_id=str(ex.get("work_exec_seat") or "lead"),
            rc=rc_v,
            timed_out=t_out,
            stdout=s_out,
            stderr=s_err,
            sealed=sealed,
            derived_to_log=derived_to_log,
            lineage_warnings=warnings,
            job_id=job_id,
        )
        ctx.finalized_work_execs.add(job_id)
        return rep

    if not hold_lock:
        return _do()
    with open(ctx.work_dir / ".gx_out_seal.lock", "a+") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        try:
            return _do()
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)


def finalize_pending_work_execs(
    ctx: ShellExecContext, *, hold_lock: bool = True, target_job_id: str | None = None
) -> dict[str, Any] | None:
    target_res: dict[str, Any] | None = None
    rows = ctx.store.conn.execute(
        "SELECT j.job_id FROM jobs j WHERE j.run_id=? "
        "AND j.status IN ('SUCCEEDED','FAILED','CANCELLED','OUTCOME_UNKNOWN') "
        "AND j.exec_json LIKE '%\"work_exec\":true%' "
        "AND NOT EXISTS (SELECT 1 FROM events e WHERE e.run_id=j.run_id AND e.kind='exec.completed' AND e.subject_id=j.job_id) "
        "ORDER BY j.rowid ASC",
        (ctx.run_id,),
    ).fetchall()
    for wr in rows:
        jid_w = str(wr["job_id"])
        if jid_w in ctx.finalized_work_execs:
            continue
        try:
            rep_w = finalize_compute_exec(ctx, jid_w, hold_lock=hold_lock)
            if jid_w == target_job_id:
                target_res = rep_w
        except Exception:
            if jid_w == target_job_id:
                raise
    return target_res


def exec_via_compute(
    ctx: ShellExecContext,
    command: str,
    *,
    run_cwd: Path,
    timeout_seconds: float | None,
    gpus: int,
    bg: bool,
    seat_id: str,
    input_rules: Sequence[tuple[str, list[dict[str, Any]], list[str]]] = (),
    lineage_warnings: Sequence[str] = (),
) -> dict[str, Any]:
    """Run a background, GPU, or long-timeout shell command via detached v2 ComputeEngine directly in run_cwd."""
    edges: list[Any] = []
    seen_r: set[str] = set()
    for _, es_r, _ in input_rules:
        for ed_r in es_r:
            rf = str(ed_r.get("ref") or "")
            if rf and rf not in seen_r:
                seen_r.add(rf)
                edges.append(NamedInputEdge(role=f"in_{len(edges)}", ref=ctx.link_if_ancestor_fn(rf), seq=len(edges)))
    wall_s = max(1, int(round(timeout_seconds))) if timeout_seconds is not None else ctx.fit_implicit_wall_fn(300, 1)
    base_res: dict[str, Any] = {"cpu_threads": 1, "wall_seconds": wall_s, "memory_mib": None}
    if gpus >= 1:
        base_res["gpu"] = {"memory_mib": 8192, "scope": "script_gpu", **({"count": int(gpus)} if gpus > 1 else {})}
    resolved = resolve_policy(
        "exec.shell@1",
        base_resources=base_res,
        limits=v3_limits_provider(),
        enforce_time_limits=(timeout_seconds is not None),
    )
    skey = compute_science_key(
        "exec.shell@1",
        code_closure=hashlib.sha256(command.encode("utf-8")).hexdigest(),
        inputs=[
            {"role": e.role, "seq": e.seq, "sha256": ctx.artifacts.describe(e.ref, run_id=ctx.run_id).sha256}
            for e in edges
        ],
        params={"cwd": str(run_cwd)},
    )
    extra_ex = {
        "work_exec": True,
        "work_exec_cmd": command[:500],
        "work_exec_cwd": str(run_cwd),
        "work_exec_seat": seat_id,
        "work_exec_rules": [[p, es, us] for p, es, us in input_rules],
        "work_exec_warnings": list(lineage_warnings),
        "work_exec_pre_out": stat_out_dir(ctx.work_dir / "out"),
    }
    call = BoundCall(
        run_id=ctx.run_id,
        op_id=f"exec:{uuid.uuid4().hex[:12]}",
        capability_version="exec.shell@1",
        science_key=skey,
        resolved=resolved,
        inputs=tuple(edges),
        params={},
        argv_template=("/bin/sh", "-c", command),
        budget_ref=ctx.budget_ref,
        cwd=str(run_cwd),
        launch_env=build_exec_env(ctx),
    )
    job, queued_rule = ctx.submit_and_launch_fn(call, extra_exec=extra_ex)
    out: dict[str, Any] = {
        "kind": "job",
        "job_id": job["job_id"],
        "exec_id": job["job_id"],
        "detached": True,
        "gpus": gpus,
        "status": "QUEUED" if queued_rule else job["status"],
        **({"queued_reason": queued_rule} if queued_rule else {}),
    }
    if bg:
        return out
    wait_cap = (
        min(float(wall_s) + 15.0, ctx.mcp_wait_slice_fn())
        if timeout_seconds is not None
        else ctx.mcp_wait_slice_fn()
    )
    done = ctx.wait_job_slice_fn(job["job_id"], wait_cap=wait_cap, queued_rule=queued_rule, finalize_work_execs=False)
    out.update(ctx.format_job_summary_fn(job["job_id"], materialize=True))
    if out["status"] not in ("SUCCEEDED", "FAILED", "CANCELLED", "OUTCOME_UNKNOWN"):
        out.update(
            {
                "still_running": True,
                "timed_out": False,
                "hint": f"Command continues in background (MCP wait slice {int(wait_cap)}s); call gx_exec('wait:{job['job_id']}') or gx_exec('cancel:{job['job_id']}').",
            }
        )
        return out
    res_f = finalize_compute_exec(ctx, job["job_id"], hold_lock=True)
    if res_f is None:
        comp_d = ctx.artifacts.read_json(str(done["completion_ref"]), run_id=ctx.run_id) if done.get("completion_ref") else {}
        res_f = {
            **out,
            "returncode": int(
                comp_d.get("exit_code") if comp_d.get("exit_code") is not None else (0 if out["status"] == "SUCCEEDED" else 1)
            ),
            "timed_out": bool(comp_d.get("timed_out")),
            "sealed_outputs": [],
        }
    ctx.sync_exec_jobs.add(job["job_id"])
    return res_f


def run_work_exec(
    ctx: ShellExecContext,
    command: str,
    *,
    cwd: str | None = None,
    timeout_seconds: float | None = None,
    inputs: Mapping[str, Any] | Sequence[str] | None = None,
    gpus: int | None = None,
    bg: bool = False,
    seat_id: str = "lead",
) -> dict[str, Any]:
    raw_cwd = (ctx.work_dir / cwd) if cwd else ctx.work_dir
    run_cwd = raw_cwd.resolve() if cwd else ctx.work_dir
    raw_map: dict[str, list[str]] = {}
    if inputs is not None:
        if isinstance(inputs, Mapping):
            raw_map = {
                str(p): ([str(v)] if isinstance(v, str) else [str(x) for x in (v or ())])
                for p, v in inputs.items()
            }
        elif isinstance(inputs, str):
            raw_map = {"*": [inputs]}
        elif isinstance(inputs, Sequence):
            raw_map = {"*": [str(v) for v in inputs]}
        else:
            raise SchemaInvalid("gx_exec inputs must be a mapping {output_glob: [ref_or_path, ...]} or list")

    out_dir = ctx.work_dir / "out"
    out_dir.mkdir(exist_ok=True)
    _ensure_py_shim_dir(ctx.work_dir, resolve_default_science_python())
    ctx.reconcile_and_pump_fn()
    slice_cap = ctx.mcp_wait_slice_fn()
    use_compute = bool(
        bg
        or (gpus is not None and gpus >= 1)
        or (timeout_seconds is not None and timeout_seconds > slice_cap and ctx.store.get_run(ctx.run_id)["status"] == "ACTIVE")
    )

    def _resolve_rules() -> tuple[list[tuple[str, list[dict[str, Any]], list[str]]], list[str]]:
        rules: list[tuple[str, list[dict[str, Any]], list[str]]] = []
        warns: list[str] = []
        for pat, items in raw_map.items():
            edges: list[dict[str, Any]] = []
            unres: list[str] = []
            for item in items:
                ed, warn = resolve_exec_input_edge(
                    ctx, item, base_dir=run_cwd, auto_seal_local=True, seat_id=seat_id
                )
                if ed is not None:
                    edges.append(ed)
                else:
                    unres.append(str(item))
                    if warn:
                        warns.append(warn)
            rules.append((pat, edges, unres))
        return rules, warns

    if use_compute:
        input_rules, lineage_warnings = _resolve_rules()
        return exec_via_compute(
            ctx,
            command,
            run_cwd=run_cwd,
            timeout_seconds=timeout_seconds,
            gpus=int(gpus or 0),
            bg=bool(bg),
            seat_id=seat_id,
            input_rules=input_rules,
            lineage_warnings=lineage_warnings,
        )

    def _run_inline() -> dict[str, Any]:
        input_rules, lineage_warnings = _resolve_rules()
        before = stat_out_dir(out_dir)
        sh_dir = ctx.work_dir / ".gx_exec_jobs"
        sh_dir.mkdir(exist_ok=True)
        jid = f"gxj_sh_{uuid.uuid4().hex[:12]}"
        out_p = sh_dir / f"{jid}.stdout"
        err_p = sh_dir / f"{jid}.stderr"
        rc_p = sh_dir / f"{jid}.rc"
        env = {
            **os.environ,
            **build_exec_env(ctx, out_dir=out_dir, extra={"GX_EXEC_CMD": command, "GX_EXEC_RC_FILE": str(rc_p)}),
        }
        sh_entry = '/bin/sh -c "$GX_EXEC_CMD"; _gx_rc=$?; printf "%s" "$_gx_rc" > "$GX_EXEC_RC_FILE"; exit "$_gx_rc"'
        inline_key = (str(ctx.work_dir), jid)
        _ACTIVE_INLINE_EXECS.add(inline_key)
        try:
            with out_p.open("wb") as fh_o, err_p.open("wb") as fh_e:
                proc = subprocess.Popen(
                    ["/bin/sh", "-c", sh_entry],
                    cwd=str(run_cwd),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=fh_o,
                    stderr=fh_e,
                    start_new_session=True,
                )
            wait_t = timeout_seconds if timeout_seconds is not None else slice_cap
            timed_out = False
            try:
                rc = int(proc.wait(timeout=wait_t))
            except subprocess.TimeoutExpired:
                if timeout_seconds is None:
                    _LOCAL_EXEC_PROCS[jid] = proc
                    st_doc = {
                        "job_id": jid,
                        "run_id": ctx.run_id,
                        "pid": int(proc.pid),
                        "start_ticks": _gx_procs.process_start_ticks(proc.pid, raise_unreadable=False),
                        "command": command[:500],
                        "cwd": str(run_cwd),
                        "seat_id": seat_id,
                        "pre_out": before,
                        "input_rules": [[p, es, us] for p, es, us in input_rules],
                        "lineage_warnings": lineage_warnings,
                        "stdout_path": str(out_p),
                        "stderr_path": str(err_p),
                        "rc_path": str(rc_p),
                        "started_ts": int(time.time()),
                        "status": "RUNNING",
                        "finalized": False,
                    }
                    st_file = detached_shell_state_path(ctx.work_dir, jid)
                    tmp_sf = st_file.with_suffix(".json.tmp")
                    tmp_sf.write_text(strict_json_dumps(st_doc), encoding="utf-8")
                    os.replace(tmp_sf, st_file)
                    return {
                        "kind": "job",
                        "job_id": jid,
                        "exec_id": jid,
                        "detached": True,
                        "gpus": 0,
                        "status": "RUNNING",
                        "still_running": True,
                        "timed_out": False,
                        "hint": f"Command continues in background (MCP wait slice {int(wait_t)}s); call gx_exec('wait:{jid}') or gx_exec('cancel:{jid}').",
                    }
                timed_out = True
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
                proc.wait()
                rc = -9
            stdout_s = out_p.read_text(encoding="utf-8", errors="replace") if out_p.is_file() else ""
            stderr_s = err_p.read_text(encoding="utf-8", errors="replace") if err_p.is_file() else ""
            for fp in (out_p, err_p, rc_p):
                fp.unlink(missing_ok=True)
            return finalize_exec_result(
                ctx,
                command=command,
                run_cwd=run_cwd,
                seat_id=seat_id,
                rc=rc,
                timed_out=timed_out,
                stdout=stdout_s,
                stderr=stderr_s,
                out_dir=out_dir,
                before=before,
                input_rules=input_rules,
                lineage_warnings=lineage_warnings,
                exec_tag=jid,
            )
        finally:
            _ACTIVE_INLINE_EXECS.discard(inline_key)

    if not raw_map:
        return _run_inline()
    lock_keys: set[str] = set()
    out_root = out_dir.resolve()
    for pat, items in raw_map.items():
        ps = str(pat).strip().removeprefix("./").removeprefix("out/")
        if ps and not any(ch in ps for ch in "*?["):
            lock_keys.add(ps)
        for it in items:
            its = str(it).strip().removeprefix("./")
            if its.startswith("out/"):
                lock_keys.add(its[4:])
            else:
                try:
                    cr = (Path(its) if Path(its).is_absolute() else (run_cwd / its)).resolve()
                    if cr.is_relative_to(out_root):
                        lock_keys.add(cr.relative_to(out_root).as_posix())
                except Exception:
                    pass
    if not lock_keys:
        return _run_inline()
    sh_lock_dir = ctx.work_dir / ".gx_exec_jobs"
    sh_lock_dir.mkdir(exist_ok=True)
    held_locks: list[Any] = []
    try:
        for lk in sorted(lock_keys):
            kh = hashlib.sha256(lk.encode("utf-8")).hexdigest()[:16]
            fh_l = open(sh_lock_dir / f".out_{kh}.lock", "a+")
            fcntl.flock(fh_l.fileno(), fcntl.LOCK_EX)
            held_locks.append(fh_l)
        return _run_inline()
    finally:
        for fh_l in reversed(held_locks):
            try:
                fcntl.flock(fh_l.fileno(), fcntl.LOCK_UN)
            finally:
                fh_l.close()
