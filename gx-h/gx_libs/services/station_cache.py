"""Peripheral cross-run & station-wide compute cache orchestration service (one-way import -> evidence.py)."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
from typing import Any, Callable, Mapping, Sequence
import uuid

from gx_core.errors import IdempotencyConflict
from gx_core.v2.artifacts import ArtifactStore
from gx_core.v2.store import Store, canonical_sha256, strict_json_dumps, strict_json_loads
from gx_core.v3.evidence import (
    _verify_local_producer_job,
    has_concurrent_retraction,
    is_partial_output_file,
    is_partial_outputs,
    resolve_validity,
    validate_item_cache_origins,
    verify_external_origin_live,
)
from gx_libs.services.station_discovery import station_memory_dir

VOLATILE_ENV_KEYS: frozenset[str] = frozenset(
    {
        "GX_STATION_HOME",
        "GX_AUTO_REUSE",
        "GX_JOB_CACHE",
        "GX_ITEM_CACHE",
        "GX_SOURCE_DB",
        "GX_SOURCE_RUN",
        "GX_SOURCE_JOB",
        "GX_GPU_LOCK_DB",
        "GX_HOT_WEIGHTS",
        "GX_HOT_WEIGHTS_SOCKET",
        "GX_HOT_WEIGHTS_GPU_UUID",
    }
)


def norm_launch_env(env: Mapping[str, Any] | None) -> dict[str, Any]:
    return {k: v for k, v in (env or {}).items() if k not in VOLATILE_ENV_KEYS}


def global_cache_dir() -> Path | None:
    if os.environ.get("GX_HELDOUT_RUN") == "1":
        return None
    raw = os.environ.get("GX_GLOBAL_CACHE")
    if raw:
        return Path(raw).expanduser().resolve()
    mdir = station_memory_dir()
    if mdir is None or mdir.is_symlink():
        return None
    cdir = mdir / "cache"
    return None if cdir.is_symlink() else cdir


def matches_cached_admission(meta: Mapping[str, Any], call: Any, *, full: bool = False) -> bool:
    ok = (
        meta.get("capability_version") == call.capability_version
        and meta.get("package_sha") == call.resolved.package_sha
        and meta.get("env_python") == call.env_python
        and list(meta.get("argv_template") or ()) == list(call.argv_template)
        and meta.get("effective_seeds") == call.effective_seeds
    )
    if not ok or not full:
        return ok
    return (
        norm_launch_env(meta.get("launch_env")) == norm_launch_env(call.launch_env)
        and meta.get("verifier") == call.verifier
        and meta.get("cwd") == call.cwd
        and list(meta.get("expected_outputs") or ()) == list(call.expected_outputs)
    )


def reuse_request_sha(
    artifacts: ArtifactStore, run_id: str, call: Any, in_list: Sequence[Mapping[str, Any]]
) -> str:
    """Bind request identity to BOTH bound source instances AND content SHA-256."""
    input_sig = [
        {
            "role": e.get("role"),
            "output": e.get("output"),
            "ref": str(e["ref"]),
            "origin_run": str(e.get("origin_run") or run_id),
            "sha256": artifacts.describe(str(e["ref"]), run_id=run_id).sha256,
        }
        for e in in_list
    ]
    return canonical_sha256(
        {
            "reuse": True,
            "capability_version": call.capability_version,
            "science_key": call.science_key,
            "argv_template": list(call.argv_template),
            "env_python": call.env_python,
            "launch_env": norm_launch_env(call.launch_env),
            "effective_seeds": call.effective_seeds,
            "verifier": call.verifier,
            "inputs": input_sig,
        }
    )


def validate_reuse_replay(
    store: Store,
    artifacts: ArtifactStore,
    run_id: str,
    cached: Mapping[str, Any],
    in_list: Sequence[Mapping[str, Any]],
) -> dict[str, Any] | None:
    """Revalidate historical idempotent reuse response against LIVE blobs & local/external R15 state."""
    outs = cached.get("outputs") if isinstance(cached.get("outputs"), Mapping) else {}
    if not outs:
        return None
    for oref in outs.values():
        if not oref:
            return None
        try:
            artifacts.verify(str(oref), run_id=run_id)
        except Exception:
            return None
    edges = [
        {"origin_run": run_id, "ref": str(oref)} for oref in outs.values() if oref
    ] + [
        {"origin_run": str(e.get("origin_run") or run_id), "ref": str(e["ref"])}
        for e in in_list
        if e.get("ref")
    ]
    st, _, _ = resolve_validity(store, artifacts, [run_id], edges)
    return dict(cached) if st == "VALID" else None


def check_reuse_idempotency(
    store: Store,
    artifacts: ArtifactStore,
    run_id: str,
    call: Any,
    in_list: Sequence[Mapping[str, Any]],
    call_op: str,
) -> tuple[str | None, dict[str, Any] | None]:
    """Shared reuse idempotency gate: returns (None, None) if already a real job, else (req_sha, valid_replay_or_None)."""
    if (
        store.conn.execute(
            "SELECT 1 FROM jobs WHERE run_id=? AND op_id=? LIMIT 1",
            (run_id, call_op),
        ).fetchone()
        is not None
    ):
        return None, None
    req_sha = reuse_request_sha(artifacts, run_id, call, in_list)
    row_id = store.conn.execute(
        "SELECT request_sha, response_json FROM idempotency WHERE run_id=? AND op_id=?",
        (run_id, call_op),
    ).fetchone()
    if row_id is not None:
        if row_id["request_sha"] != req_sha:
            raise IdempotencyConflict(f"op_id {call_op!r} reused with different payload")
        if row_id["response_json"]:
            cached_doc = strict_json_loads(row_id["response_json"], require_object=True)
            valid_rep = validate_reuse_replay(store, artifacts, run_id, cached_doc, in_list)
            if valid_rep is not None:
                return req_sha, valid_rep
            if cached_doc.get("reused"):
                outs_c = cached_doc.get("outputs") if isinstance(cached_doc.get("outputs"), Mapping) else {}
                r_rows = store.conn.execute(
                    "SELECT subject_id, payload_json FROM events WHERE run_id=? AND kind='source.retracted'",
                    (run_id,),
                ).fetchall()
                local_r = {str(r["subject_id"]) for r in r_rows if r["subject_id"]}
                for r in r_rows:
                    if r["payload_json"]:
                        p_r = strict_json_loads(r["payload_json"], require_object=True)
                        if p_r.get("ref"):
                            local_r.add(str(p_r["ref"]))
                if any(str(v) in local_r for v in outs_c.values() if v):
                    return req_sha, {**cached_doc, "validity": "RETRACTED"}
                with store.tx():
                    store.conn.execute(
                        "DELETE FROM idempotency WHERE run_id=? AND op_id=? AND request_sha=?",
                        (run_id, call_op, req_sha),
                    )
                return None, None
            return None, None
    return req_sha, None


def attach_item_cache_origins(
    store: Store,
    artifacts: ArtifactStore,
    run_id: str,
    job_id: str,
    *,
    item_origin_jobs: set[tuple[str, str]],
) -> bool:
    """Bind item-level cache origins in summary.json into O(N+M) R15 lineage; returns True only on verified state."""
    k_done = (run_id, job_id)
    if k_done in item_origin_jobs:
        return True
    row = store.conn.execute(
        "SELECT status, completion_ref FROM jobs WHERE job_id=? AND run_id=?",
        (job_id, run_id),
    ).fetchone()
    if not row or row["status"] != "SUCCEEDED" or not row["completion_ref"]:
        return False
    try:
        omap = (artifacts.read_json(str(row["completion_ref"]), run_id=run_id) or {}).get("outputs") or {}
        s_ref = (omap.get("summary.json") or {}).get("artifact_ref") if isinstance(omap, Mapping) else None
        sdoc = artifacts.read_json(str(s_ref), run_id=run_id) if s_ref else None
    except Exception:
        return False
    if not isinstance(sdoc, Mapping):
        item_origin_jobs.add(k_done)
        return True
    ic_st, origins = validate_item_cache_origins(sdoc)
    if ic_st == "corrupt":
        return False
    if ic_st == "clean" or not origins:
        item_origin_jobs.add(k_done)
        return True
    cur_db = str(store.path.resolve())
    hub_ref = f"item_origins:{job_id}"
    for orig in origins:
        if str(Path(str(orig["source_db"])).resolve()) == cur_db:
            if str(orig["source_run"]) == run_id and str(orig["source_job"]) == job_id:
                return False
            if not _verify_local_producer_job(store, artifacts, str(orig["source_run"]), str(orig["source_job"])):
                return False
    try:
        with store.tx():
            already = store.conn.execute(
                "SELECT 1 FROM events WHERE run_id=? AND kind IN ('job.reused','source.derived') "
                "AND actor='engine' AND payload_json LIKE ? LIMIT 1",
                (run_id, f'%"item_cache_job":"{job_id}"%'),
            ).fetchone()
            if not already:
                local_edges: list[dict[str, Any]] = []
                for orig in origins:
                    if str(Path(str(orig["source_db"])).resolve()) == cur_db:
                        local_edges.append(
                            {
                                "origin_run": str(orig["source_run"]),
                                "role": "item_cache",
                                "ref": f"job:{orig['source_job']}",
                            }
                        )
                    else:
                        store.append(
                            run_id,
                            "job.reused",
                            "engine",
                            {
                                "reused_from_global_cache": True,
                                "item_cache_job": job_id,
                                "ref": hub_ref,
                                "origin_meta": {**dict(orig), "source_kind": "item_cache"},
                            },
                            subject_id=hub_ref,
                        )
                if local_edges:
                    store.append(
                        run_id,
                        "source.derived",
                        "engine",
                        {
                            "origin_run": run_id,
                            "item_cache_job": job_id,
                            "ref": hub_ref,
                            "parent_edges": local_edges,
                        },
                        subject_id=hub_ref,
                    )
                for ent in (omap.values() if isinstance(omap, Mapping) else ()):
                    if isinstance(ent, Mapping):
                        oref = str(ent.get("artifact_ref") or "")
                        if oref:
                            store.append(
                                run_id,
                                "source.derived",
                                "engine",
                                {
                                    "origin_run": run_id,
                                    "item_cache_job": job_id,
                                    "ref": oref,
                                    "parent_edges": [
                                        {"origin_run": run_id, "role": "item_cache_group", "ref": hub_ref}
                                    ],
                                },
                                subject_id=oref,
                            )
        item_origin_jobs.add(k_done)
        return True
    except Exception:
        return False


def commit_reused_outputs(
    store: Store,
    artifacts: ArtifactStore,
    run_id: str,
    *,
    spec: Any,
    call: Any,
    in_list: Sequence[Mapping[str, Any]],
    call_op: str,
    req_sha: str,
    items: Sequence[tuple[str, str, str, str, Any, Mapping[str, Any] | None, Mapping[str, Any]]],
    extra_res: Mapping[str, Any],
    materialize_fn: Callable[[str, Mapping[str, Any]], dict[str, str]],
    run_heads: Mapping[str, int] | None = None,
    pre_commit_check: Callable[[], bool] | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """Shared atomic idempotent registration for both cross-run and verified global-cache reuse."""
    cur_parents = [
        {"origin_run": run_id, "role": e.get("role"), "ref": str(e["ref"])}
        for e in in_list
        if e.get("ref")
    ]
    new_outputs: dict[str, str] = {}
    with store.tx():
        if (
            store.conn.execute(
                "SELECT 1 FROM jobs WHERE run_id=? AND op_id=? LIMIT 1",
                (run_id, call_op),
            ).fetchone()
            is not None
        ):
            return None, False
        is_new, existing_res = store.begin_idempotent(run_id, call_op, req_sha)
        if not is_new and existing_res is not None:
            valid_ex = validate_reuse_replay(store, artifacts, run_id, existing_res, in_list)
            return (valid_ex, False) if valid_ex is not None else (None, True)
        if (run_heads is not None and has_concurrent_retraction(store, run_heads)) or (
            pre_commit_check is not None and not pre_commit_check()
        ):
            store.conn.execute(
                "DELETE FROM idempotency WHERE run_id=? AND op_id=? AND response_json IS NULL",
                (run_id, call_op),
            )
            return None, True
        for oname, mtype, otype, oref_tag, prep, extra_parent, reuse_meta in items:
            new_art = artifacts.register_prepared(
                run_id, prep, media_type=mtype, object_type=otype, origin_ref=oref_tag
            )
            new_outputs[oname] = new_art.ref
            pedges = [*cur_parents, *([dict(extra_parent)] if extra_parent else ())]
            if pedges:
                store.append(
                    run_id,
                    "source.derived",
                    "engine",
                    {"origin_run": run_id, "ref": new_art.ref, "parent_edges": pedges},
                    subject_id=new_art.ref,
                )
            store.append(
                run_id,
                "job.reused",
                "engine",
                {
                    "capability_version": call.capability_version,
                    "science_key": call.science_key,
                    "output_name": oname,
                    "ref": new_art.ref,
                    **reuse_meta,
                },
                subject_id=new_art.ref,
            )
        out_res: dict[str, Any] = {
            "kind": "job",
            "method": spec.method_id,
            "job_id": None,
            "op_id": call_op,
            "status": "SUCCEEDED",
            "reused": True,
            "validity": "VALID",
            "science_key": call.science_key,
            "env_python": call.env_python,
            "outputs": new_outputs,
            **extra_res,
        }
        mat_paths = materialize_fn(f"reused_{call.science_key[:12]}", new_outputs)
        if mat_paths:
            out_res["output_paths"] = mat_paths
        store.complete_idempotent(run_id, call_op, out_res)
        return out_res, False


def try_cross_run_reuse(
    store: Store,
    artifacts: ArtifactStore,
    run_id: str,
    *,
    spec: Any,
    call: Any,
    in_list: Sequence[Mapping[str, Any]],
    call_op: str,
    req_sha: str,
    item_origin_jobs: set[tuple[str, str]],
    materialize_fn: Callable[[str, Mapping[str, Any]], dict[str, str]],
) -> dict[str, Any] | None:
    cands = store.conn.execute(
        "SELECT job_id, run_id, admission_ref, completion_ref, exec_json FROM jobs "
        "WHERE science_key=? AND status='SUCCEEDED' AND completion_ref IS NOT NULL ORDER BY rowid DESC",
        (call.science_key,),
    ).fetchall()
    for row in cands:
        if row["exec_json"]:
            try:
                if strict_json_loads(row["exec_json"], require_object=True).get("reusable") is False:
                    continue
            except Exception:
                continue
        cand_job_id, cand_run_id = str(row["job_id"]), str(row["run_id"])
        try:
            cand_adm = artifacts.read_json(str(row["admission_ref"]), run_id=cand_run_id)
            cand_comp = artifacts.read_json(str(row["completion_ref"]), run_id=cand_run_id)
        except Exception:
            continue
        if cand_comp.get("status") != "SUCCEEDED" or not matches_cached_admission(cand_adm, call, full=True):
            continue
        if not attach_item_cache_origins(
            store, artifacts, cand_run_id, cand_job_id, item_origin_jobs=item_origin_jobs
        ):
            continue
        outputs_map = cand_comp.get("outputs") if isinstance(cand_comp.get("outputs"), Mapping) else {}
        if not outputs_map or is_partial_outputs(artifacts, outputs_map, run_id=cand_run_id):
            continue
        if call.verifier:
            rec_ref = cand_comp.get("verification_receipt_ref")
            if cand_comp.get("scientific_verdict") not in ("VERIFIED", "NOT_REQUIRED") or not rec_ref:
                continue
            try:
                rec_doc = artifacts.read_json(str(rec_ref), run_id=cand_run_id)
            except Exception:
                continue
            if rec_doc.get("overall_scientific_verdict") not in ("VERIFIED", "NOT_REQUIRED"):
                continue
            elig = rec_doc.get("consumption_eligibility")
            if isinstance(elig, list) and elig:
                elig_by: dict[str, list[str]] = {}
                for r in elig:
                    if isinstance(r, Mapping) and r.get("output_name"):
                        elig_by.setdefault(str(r["output_name"]), []).append(
                            str(r.get("eligibility_status") or r.get("status") or "").upper()
                        )
                if any(
                    (not elig_by.get(str(on))) or any(st not in ("ELIGIBLE", "PASS") for st in elig_by[str(on)])
                    for on in outputs_map
                ):
                    continue
        try:
            verified_outs = [
                (str(oname), artifacts.verify(str(ent["artifact_ref"]), run_id=cand_run_id))
                for oname, ent in sorted(outputs_map.items())
                if isinstance(ent, Mapping) and ent.get("artifact_ref")
            ]
            if len(verified_outs) != len(outputs_map):
                continue
        except Exception:
            continue
        check_edges = (
            [
                {"origin_run": cand_run_id, "ref": str(inp["artifact_ref"])}
                for inp in (cand_adm.get("inputs") or ())
                if isinstance(inp, Mapping) and inp.get("artifact_ref")
            ]
            + [{"origin_run": cand_run_id, "ref": art.ref} for _n, art in verified_outs]
            + [{"origin_run": run_id, "ref": str(e["ref"])} for e in in_list if e.get("ref")]
        )
        rstat, _, graph = resolve_validity(store, artifacts, [cand_run_id, run_id], check_edges)
        if rstat != "VALID":
            continue
        items_to_commit = [
            (
                oname,
                old_art.media_type,
                old_art.object_type,
                f"reused:{cand_run_id}:{cand_job_id}:{old_art.ref}",
                artifacts.prepare_file(artifacts.blob_path(old_art.ref, run_id=cand_run_id)),
                {"origin_run": cand_run_id, "role": "reused_from", "ref": old_art.ref},
                {
                    "reused_from_run": cand_run_id,
                    "reused_from_job": cand_job_id,
                    "reused_from_ref": old_art.ref,
                    "scientific_verdict": cand_comp.get("scientific_verdict"),
                },
            )
            for oname, old_art in verified_outs
        ]
        res_c, conc_retract = commit_reused_outputs(
            store,
            artifacts,
            run_id,
            spec=spec,
            call=call,
            in_list=in_list,
            call_op=call_op,
            req_sha=req_sha,
            items=items_to_commit,
            materialize_fn=materialize_fn,
            run_heads=graph["run_heads"],
            extra_res={
                "reused_from_run": cand_run_id,
                "reused_from_job": cand_job_id,
                "scientific_verdict": cand_comp.get("scientific_verdict"),
            },
        )
        if res_c is not None:
            return res_c
        if conc_retract:
            continue
    return None


def try_global_cache_reuse(
    store: Store,
    artifacts: ArtifactStore,
    run_id: str,
    *,
    spec: Any,
    call: Any,
    in_list: Sequence[Mapping[str, Any]],
    call_op: str,
    req_sha: str,
    materialize_fn: Callable[[str, Mapping[str, Any]], dict[str, str]],
) -> dict[str, Any] | None:
    """Read-through station-wide cross-project cache reuse using unified fail-closed verify_external_origin_live."""
    cdir = global_cache_dir()
    if cdir is None or call.verifier:
        return None
    idx_p = cdir / "index" / f"{call.science_key}.json"
    if not idx_p.is_file():
        return None
    try:
        meta = strict_json_loads(idx_p.read_bytes(), require_object=True)
    except Exception:
        return None
    if meta.get("science_key") != call.science_key or not matches_cached_admission(meta, call, full=False):
        return None
    src_run, src_job = meta.get("source_run"), meta.get("source_job")
    if not (meta.get("source_db") and src_run and src_job):
        return None
    if (
        store.conn.execute(
            "SELECT 1 FROM jobs WHERE run_id=? AND job_id=? LIMIT 1",
            (str(src_run), str(src_job)),
        ).fetchone()
        is not None
    ):
        return None
    est, _, ext_heads = verify_external_origin_live(meta, require_job=True)
    if est != "VALID":
        return None
    outs_meta = meta.get("outputs")
    if not isinstance(outs_meta, Mapping) or not outs_meta:
        return None
    ek_src = f"ext:{Path(str(meta['source_db'])).resolve()}::{src_run}"
    src_hd = ext_heads.get(f"{ek_src}::{src_job}", ext_heads.get(ek_src))
    origin_meta = {
        "source_db": meta.get("source_db"),
        "source_run": src_run,
        "source_job": src_job,
        "science_key": meta.get("science_key"),
        "outputs": dict(outs_meta),
        **({"source_head": int(src_hd)} if src_hd is not None else {}),
        **({"ext_heads": {k: int(v) for k, v in ext_heads.items()}} if ext_heads else {}),
    }
    if "results.jsonl" in outs_meta and "summary.json" not in outs_meta:
        return None
    items_to_commit = []
    for oname, om in sorted(outs_meta.items()):
        if not isinstance(om, Mapping) or not om.get("sha256"):
            return None
        bp = cdir / "blobs" / str(om["sha256"])[:2] / str(om["sha256"])
        if not bp.is_file() or is_partial_output_file(str(oname), bp):
            return None
        h_blob = hashlib.sha256()
        with bp.open("rb") as bfh:
            while bch := bfh.read(1 << 20):
                h_blob.update(bch)
        if h_blob.hexdigest() != str(om["sha256"]):
            return None
        items_to_commit.append(
            (
                str(oname),
                str(om.get("media_type") or "application/octet-stream"),
                str(om.get("object_type") or "gx.cached_output/1"),
                f"reused:global_cache:{call.science_key[:16]}:{oname}",
                artifacts.prepare_file(bp),
                None,
                {"reused_from_global_cache": True, "source_run": src_run, "origin_meta": origin_meta},
            )
        )
    cur_parents = [
        {"origin_run": run_id, "role": e.get("role"), "ref": str(e["ref"])}
        for e in in_list
        if e.get("ref")
    ]
    comb_heads: dict[str, int] = dict(ext_heads)
    if cur_parents:
        rstat, _, graph = resolve_validity(store, artifacts, [run_id], cur_parents)
        if rstat != "VALID":
            return None
        comb_heads.update(graph["run_heads"])
    return commit_reused_outputs(
        store,
        artifacts,
        run_id,
        spec=spec,
        call=call,
        in_list=in_list,
        call_op=call_op,
        req_sha=req_sha,
        items=items_to_commit,
        materialize_fn=materialize_fn,
        extra_res={"reused_from_global_cache": True},
        run_heads=comb_heads,
        pre_commit_check=lambda: verify_external_origin_live(meta, require_job=True)[0] == "VALID",
    )[0]


def try_reuse(
    store: Store,
    artifacts: ArtifactStore,
    run_id: str,
    *,
    spec: Any,
    call: Any,
    in_list: Sequence[Mapping[str, Any]],
    call_op: str,
    item_origin_jobs: set[tuple[str, str]],
    materialize_fn: Callable[[str, Mapping[str, Any]], dict[str, str]],
) -> dict[str, Any] | None:
    req_sha, replay = check_reuse_idempotency(store, artifacts, run_id, call, in_list, call_op)
    if replay is not None:
        return replay
    if req_sha is None:
        return None
    hit = try_cross_run_reuse(
        store,
        artifacts,
        run_id,
        spec=spec,
        call=call,
        in_list=in_list,
        call_op=call_op,
        req_sha=req_sha,
        item_origin_jobs=item_origin_jobs,
        materialize_fn=materialize_fn,
    )
    if hit is not None:
        return hit
    return try_global_cache_reuse(
        store,
        artifacts,
        run_id,
        spec=spec,
        call=call,
        in_list=in_list,
        call_op=call_op,
        req_sha=req_sha,
        materialize_fn=materialize_fn,
    )


def has_untrusted_reuse_inputs(
    artifacts: ArtifactStore, run_id: str, in_list: Sequence[Mapping[str, Any]], validate_manifest_fn: Callable[[bytes], Mapping[str, Any]]
) -> bool:
    """Return True if any input is an exploratory dataset manifest or non-tar batch with unsealed external paths."""
    for e in in_list:
        if not e.get("ref"):
            continue
        desc_e = artifacts.describe(str(e["ref"]), run_id=run_id)
        if desc_e.object_type == "gx.dataset_manifest/1":
            if not validate_manifest_fn(artifacts.read_bytes(str(e["ref"]), run_id=run_id))["trusted_reusable"]:
                return True
        elif str(e.get("role") or "") == "batch" and desc_e.media_type != "application/x-tar":
            try:
                raw_b = artifacts.read_bytes(str(e["ref"]), run_id=run_id)
                if not raw_b[:265].endswith(b"ustar"):
                    txt_b = raw_b.decode("utf-8", errors="ignore").strip()
                    if txt_b.startswith(("{", "[")):
                        lines_b = txt_b.splitlines()
                        is_jl = len(lines_b) > 1 and lines_b[0].strip().endswith("}") and not txt_b.endswith("]")
                        b_obj = [strict_json_loads(ln) for ln in lines_b if ln.strip()] if is_jl else strict_json_loads(txt_b)
                        b_items = b_obj.get("items") if isinstance(b_obj, Mapping) else (b_obj if isinstance(b_obj, list) else [b_obj])
                        if isinstance(b_items, list) and any(
                            isinstance(it, Mapping) and any(it.get(pk) for pk in ("structure_path", "file_path", "msa_path"))
                            for it in b_items
                        ):
                            return True
            except Exception:
                pass
    return False


def publish_job_cache_from_db(
    store: Store,
    artifacts: ArtifactStore,
    run_id: str,
    job_id: str,
    *,
    published_cache_jobs: set[str],
    reusable_job_ids: set[str],
    item_origin_jobs: set[tuple[str, str]],
    resolve_method_fn: Callable[[str], Any],
) -> None:
    """Unified sync+async write-through to GX_GLOBAL_CACHE for any newly SUCCEEDED deterministic reusable job."""
    if os.environ.get("GX_HELDOUT_RUN") == "1" or os.environ.get("GX_JOB_CACHE") == "0":
        return
    cdir = global_cache_dir()
    if job_id in published_cache_jobs or cdir is None:
        return
    row = store.conn.execute(
        "SELECT status, science_key, admission_ref, completion_ref, exec_json FROM jobs WHERE job_id=? AND run_id=?",
        (job_id, run_id),
    ).fetchone()
    if not row or row["status"] != "SUCCEEDED" or not row["completion_ref"] or not row["admission_ref"]:
        return
    if not attach_item_cache_origins(store, artifacts, run_id, job_id, item_origin_jobs=item_origin_jobs):
        return
    try:
        adm = artifacts.read_json(str(row["admission_ref"]), run_id=run_id)
        comp = artifacts.read_json(str(row["completion_ref"]), run_id=run_id)
        exec_doc = strict_json_loads(row["exec_json"], require_object=True) if row["exec_json"] else {}
    except Exception:
        return
    if not isinstance(adm, Mapping) or not isinstance(comp, Mapping):
        return
    cap = str(adm.get("capability_version") or "")
    if adm.get("verifier") or exec_doc.get("reusable") is False:
        published_cache_jobs.add(job_id)
        return
    if job_id not in reusable_job_ids and exec_doc.get("reusable") is not True:
        spec = resolve_method_fn(cap)
        if spec is None or spec.reusable is not True:
            published_cache_jobs.add(job_id)
            return
    omap = comp.get("outputs") if isinstance(comp.get("outputs"), Mapping) else {}
    if not omap or is_partial_outputs(artifacts, omap, run_id=run_id):
        published_cache_jobs.add(job_id)
        return
    chk_edges = [
        {"origin_run": run_id, "ref": str(inp["artifact_ref"])}
        for inp in (adm.get("inputs") or ())
        if isinstance(inp, Mapping) and inp.get("artifact_ref")
    ] + [
        {"origin_run": run_id, "ref": str(ent["artifact_ref"])}
        for ent in omap.values()
        if isinstance(ent, Mapping) and ent.get("artifact_ref")
    ]
    if chk_edges and resolve_validity(store, artifacts, [run_id], chk_edges)[0] != "VALID":
        published_cache_jobs.add(job_id)
        return
    try:
        blobs_d, idx_d = cdir / "blobs", cdir / "index"
        blobs_d.mkdir(parents=True, exist_ok=True)
        idx_d.mkdir(parents=True, exist_ok=True)
        entries: dict[str, dict[str, Any]] = {}
        src_out_refs: dict[str, str] = {}
        for oname, ent in sorted(omap.items()):
            oref = ent.get("artifact_ref") if isinstance(ent, Mapping) else None
            if not oref:
                return
            art = artifacts.verify(str(oref), run_id=run_id)
            dst_p = blobs_d / art.sha256[:2] / art.sha256
            dst_p.parent.mkdir(parents=True, exist_ok=True)
            if not dst_p.is_file():
                tmp_p = dst_p.with_suffix(f".tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
                shutil.copy2(artifacts.blob_path(art.ref, run_id=run_id), tmp_p)
                os.replace(tmp_p, dst_p)
            entries[str(oname)] = {
                "sha256": art.sha256,
                "bytes": art.bytes,
                "media_type": art.media_type,
                "object_type": art.object_type,
            }
            src_out_refs[str(oname)] = str(oref)
        meta = {
            "schema": "gx.global_cache_entry/1",
            "science_key": str(row["science_key"]),
            "capability_version": cap,
            "package_sha": adm.get("package_sha"),
            "env_python": adm.get("env_python"),
            "argv_template": list(adm.get("argv_template") or ()),
            "effective_seeds": adm.get("effective_seeds"),
            "source_db": str(store.path.resolve()),
            "source_run": run_id,
            "source_job": job_id,
            "source_output_refs": src_out_refs,
            "outputs": entries,
        }
        idx_p = idx_d / f"{row['science_key']}.json"
        tmp_i = idx_p.with_suffix(f".tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
        tmp_i.write_text(strict_json_dumps(meta), encoding="utf-8")
        os.replace(tmp_i, idx_p)
        published_cache_jobs.add(job_id)
    except Exception:
        pass
