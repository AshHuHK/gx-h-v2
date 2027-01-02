"""Domain-general cross-project item-level cache with fail-closed R15 origin verification (0 core LOC)."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Mapping, Sequence
import uuid

_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_FP_MEM_CACHE: dict[tuple[str, int, int, int, int, int], str] = {}


def _canon_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _strict_loads(raw: bytes) -> dict[str, Any]:
    def _reject_const(tok: str) -> Any:
        raise ValueError(f"non-finite JSON token {tok!r}")

    doc = json.loads(raw.decode("utf-8"), parse_constant=_reject_const)
    if not isinstance(doc, dict):
        raise ValueError("expected JSON object")
    return doc


def _method_slug(method_id: str) -> str:
    return _SLUG_RE.sub("_", str(method_id or "unknown").strip()) or "unknown"


def item_cache_status() -> tuple[bool, str]:
    """Return `(enabled, reason)` respecting heldout override and orthogonal `GX_ITEM_CACHE` control."""
    if os.environ.get("GX_HELDOUT_RUN") == "1":
        return False, "disabled_heldout"
    raw = (os.environ.get("GX_STATION_HOME") or "").strip()
    if not raw:
        return False, "disabled_no_station_home"
    item_v = os.environ.get("GX_ITEM_CACHE")
    if item_v == "0":
        return False, "disabled_item_cache_env"
    if item_v == "1":
        return True, "enabled_item_cache_env"
    auto_v = os.environ.get("GX_AUTO_REUSE")
    if auto_v == "1":
        return True, "enabled_auto_reuse"
    return False, "disabled_default"


def item_cache_root() -> Path | None:
    if os.environ.get("GX_HELDOUT_RUN") == "1" or os.environ.get("GX_ITEM_CACHE") == "0":
        return None
    raw = (os.environ.get("GX_STATION_HOME") or "").strip()
    if not raw:
        return None
    return Path(raw).expanduser().resolve() / "item_cache"


def item_cache_read_enabled() -> bool:
    ok, _ = item_cache_status()
    return ok


def current_job_origin() -> dict[str, str] | None:
    db = (os.environ.get("GX_SOURCE_DB") or "").strip()
    run = (os.environ.get("GX_SOURCE_RUN") or "").strip()
    job = (os.environ.get("GX_SOURCE_JOB") or "").strip()
    if not job and (out_raw := (os.environ.get("GX_OUT_DIR") or "").strip()):
        jdir = Path(out_raw).resolve().parent
        spec_p = jdir / "spec.json"
        if spec_p.is_file():
            try:
                job = str(json.loads(spec_p.read_text(encoding="utf-8")).get("job_id") or "").strip()
            except Exception:
                job = ""
        if not job and jdir.name.startswith("gxj_"):
            job = jdir.name
    if not (db and run and job):
        return None
    return {
        "source_kind": "item_cache",
        "source_db": str(Path(db).resolve()),
        "source_run": run,
        "source_job": job,
    }


def _fp_cache_path() -> Path | None:
    root = item_cache_root()
    return (root / "_fp_cache.json") if root is not None else None


def file_fingerprint(path: Path | str) -> dict[str, Any]:
    """Streaming SHA-256 cached by POSIX stat tuple (dev, ino, size, mtime_ns, ctime_ns)."""
    p = Path(path).resolve()
    st = p.stat()
    size = int(st.st_size)
    sig = (str(p), int(st.st_dev), int(st.st_ino), size, int(st.st_mtime_ns), int(st.st_ctime_ns))
    digest = _FP_MEM_CACHE.get(sig)
    fp_p = _fp_cache_path() if digest is None else None
    cache_key = ":".join(str(x) for x in sig[1:])
    disk_doc: dict[str, str] = {}
    if digest is None and fp_p is not None and fp_p.is_file():
        try:
            raw_doc = _strict_loads(fp_p.read_bytes())
            if all(isinstance(v, str) for v in raw_doc.values()):
                disk_doc = dict(raw_doc)
                digest = disk_doc.get(cache_key)
        except Exception:
            disk_doc = {}
    if digest is None:
        h = hashlib.sha256()
        with p.open("rb") as fh:
            while chunk := fh.read(1 << 20):
                h.update(chunk)
        digest = h.hexdigest()
        _FP_MEM_CACHE[sig] = digest
        if fp_p is not None and size > 10 * 1024 * 1024:
            try:
                disk_doc[cache_key] = digest
                fp_p.parent.mkdir(parents=True, exist_ok=True)
                tmp = fp_p.with_name(f"._fp_cache.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
                tmp.write_bytes(_canon_json(disk_doc).encode("utf-8"))
                os.replace(tmp, fp_p)
            except Exception:
                pass
    else:
        _FP_MEM_CACHE[sig] = digest
    return {"name": p.name, "size": size, "sha256": digest}


def code_fingerprint(paths: Sequence[Path | str]) -> str:
    """Hash all declared implementation files plus this item-cache module itself."""
    digests: dict[str, str] = {}
    self_p = Path(__file__).resolve()
    all_paths = [*paths, self_p]
    for raw_p in all_paths:
        p = Path(raw_p).resolve()
        if p.is_file():
            digests[p.name] = hashlib.sha256(p.read_bytes()).hexdigest()
    return hashlib.sha256(_canon_json(digests).encode("utf-8")).hexdigest()


def compute_item_key(method_id: str, payload: Mapping[str, Any]) -> str:
    body = {"schema": "gx.item_cache_key/1", "method_id": str(method_id), **dict(payload)}
    return hashlib.sha256(_canon_json(body).encode("utf-8")).hexdigest()


def _verify_origin_live(origin: Mapping[str, Any]) -> tuple[str, dict[str, int]]:
    try:
        hroot = (os.environ.get("GX_HARNESS_ROOT") or "").strip() or str(Path(__file__).resolve().parents[2])
        if hroot and hroot not in sys.path:
            sys.path.insert(0, hroot)
        from gx_core.v3.evidence import verify_external_origin_live

        st, _reasons, ext_heads = verify_external_origin_live(origin, require_job=False)
        return str(st), {str(k): int(v) for k, v in (ext_heads or {}).items()}
    except Exception:
        return "UNASSESSED", {}


def lookup_items(
    method_id: str, keys: Sequence[str],
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Return `(valid_hits_by_key, deduplicated_used_origins)` with batched fail-closed R15 checks."""
    if not item_cache_read_enabled() or not keys:
        return {}, []
    root = item_cache_root()
    if root is None:
        return {}, []
    slug_dir = root / _method_slug(method_id)
    if not slug_dir.is_dir():
        return {}, []
    cur_orig = current_job_origin()
    cur_triple = (cur_orig["source_db"], cur_orig["source_run"], cur_orig["source_job"]) if cur_orig else None

    candidates: dict[str, tuple[dict[str, Any], tuple[str, str, str], dict[str, Any]]] = {}
    unique_origins: dict[tuple[str, str, str], dict[str, Any]] = {}
    for k in dict.fromkeys(str(x) for x in keys if x):
        if len(k) < 4:
            continue
        p = slug_dir / k[:2] / f"{k}.json"
        if not p.is_file():
            continue
        try:
            rec = _strict_loads(p.read_bytes())
        except Exception:
            continue
        if rec.get("schema") != "gx.item_cache_record/1" or rec.get("key") != k or rec.get("method_id") != method_id:
            continue
        sig = str(rec.get("record_sha256") or "")
        unsigned = {rk: rv for rk, rv in rec.items() if rk != "record_sha256"}
        try:
            expect_sig = hashlib.sha256(_canon_json(unsigned).encode("utf-8")).hexdigest()
        except Exception:
            continue
        if not sig or sig != expect_sig:
            continue
        orig = rec.get("origin")
        val = rec.get("value")
        if not isinstance(orig, Mapping) or not isinstance(val, Mapping):
            continue
        sdb = str(orig.get("source_db") or "")
        srun = str(orig.get("source_run") or "")
        sjob = str(orig.get("source_job") or "")
        if orig.get("source_kind") != "item_cache" or not (sdb and srun and sjob):
            continue
        triple = (str(Path(sdb).resolve()), srun, sjob)
        if cur_triple is not None and triple == cur_triple:
            continue
        norm_orig = {"source_kind": "item_cache", "source_db": triple[0], "source_run": srun, "source_job": sjob}
        candidates[k] = (dict(val), triple, norm_orig)
        unique_origins.setdefault(triple, norm_orig)

    if not candidates:
        return {}, []

    verified: dict[tuple[str, str, str], tuple[str, dict[str, int]]] = {
        triple: _verify_origin_live(orig) for triple, orig in unique_origins.items()
    }
    hits: dict[str, dict[str, Any]] = {}
    used_origins_map: dict[tuple[str, str, str], dict[str, Any]] = {}
    keys_by_triple: dict[tuple[str, str, str], list[str]] = {}
    for k, (val, triple, norm_orig) in candidates.items():
        st, ext_heads = verified.get(triple, ("UNASSESSED", {}))
        if st != "VALID":
            continue
        hits[k] = val
        keys_by_triple.setdefault(triple, []).append(k)
        if triple not in used_origins_map:
            ek_base = f"ext:{triple[0]}::{triple[1]}"
            src_hd = ext_heads.get(f"{ek_base}::{triple[2]}", ext_heads.get(ek_base))
            used_origins_map[triple] = {
                **norm_orig,
                **({"source_head": int(src_hd)} if src_hd is not None else {}),
                **({"ext_heads": ext_heads} if ext_heads else {}),
            }
    for triple, orig_d in used_origins_map.items():
        ks = sorted(set(keys_by_triple.get(triple) or ()))
        orig_d["item_keys"] = ks
        orig_d["n_items"] = len(ks)
    return hits, list(used_origins_map.values())


def store_items(method_id: str, items: Mapping[str, Mapping[str, Any]]) -> int:
    """Atomically store verified deterministic item values bound to the current GX job origin."""
    root = item_cache_root()
    orig = current_job_origin()
    if root is None or orig is None or not items:
        return 0
    slug_dir = root / _method_slug(method_id)
    written = 0
    for k, val in items.items():
        ks = str(k)
        if len(ks) < 4 or not isinstance(val, Mapping):
            continue
        try:
            unsigned = {
                "schema": "gx.item_cache_record/1",
                "key": ks,
                "method_id": str(method_id),
                "value": dict(val),
                "origin": orig,
            }
            sig = hashlib.sha256(_canon_json(unsigned).encode("utf-8")).hexdigest()
            raw = _canon_json({**unsigned, "record_sha256": sig}).encode("utf-8")
            dst = slug_dir / ks[:2] / f"{ks}.json"
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(f".{ks}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
            tmp.write_bytes(raw)
            os.replace(tmp, dst)
            written += 1
        except Exception:
            continue
    return written


def merge_origins(origin_lists: Sequence[Sequence[Mapping[str, Any]]]) -> list[dict[str, Any]]:
    merged: dict[tuple[str, str, str], dict[str, Any]] = {}
    for olist in origin_lists:
        for o in olist or ():
            if not isinstance(o, Mapping):
                continue
            sdb = str(o.get("source_db") or "")
            srun = str(o.get("source_run") or "")
            sjob = str(o.get("source_job") or "")
            if not (sdb and srun and sjob):
                continue
            k_t = (sdb, srun, sjob)
            if k_t not in merged:
                merged[k_t] = dict(o)
                if isinstance(o.get("item_keys"), list):
                    ks = sorted(set(str(x) for x in o["item_keys"] if x))
                    merged[k_t]["item_keys"], merged[k_t]["n_items"] = ks, len(ks)
            elif isinstance(o.get("item_keys"), list):
                prev_ks = merged[k_t].get("item_keys") if isinstance(merged[k_t].get("item_keys"), list) else []
                ks = sorted(set(str(x) for x in (*prev_ks, *o["item_keys"]) if x))
                merged[k_t]["item_keys"], merged[k_t]["n_items"] = ks, len(ks)
    return list(merged.values())


__all__ = [
    "code_fingerprint",
    "compute_item_key",
    "current_job_origin",
    "file_fingerprint",
    "item_cache_read_enabled",
    "item_cache_root",
    "item_cache_status",
    "lookup_items",
    "merge_origins",
    "store_items",
]
