"""Shared stdlib batch-manifest, deterministic payload item-seed (`gx.item_seed/2`), safe tar bundle, and output writer."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import shutil
import tarfile
import tempfile
from typing import Any, Mapping, Sequence
import uuid


def _safe_extract_tar_members(tar_path: Path, dest_dir: Path) -> tuple[Path, set[Path]]:
    """Safely extract any tar archive into an exclusive fresh dir (blocks symlinks, traversal, abs paths & stale files)."""
    parent_res = dest_dir.resolve()
    parent_res.mkdir(parents=True, exist_ok=True)
    dest_res = (parent_res / f"_bundle_{uuid.uuid4().hex[:10]}") if any(parent_res.iterdir()) else parent_res
    dest_res.mkdir(parents=True, exist_ok=True)
    seen_targets: set[Path] = set()
    with tarfile.open(tar_path, "r:*") as tf:
        for member in tf.getmembers():
            if not (member.isfile() or member.isdir()):
                raise ValueError(f"Unsafe tar member type in archive: {member.name!r}")
            orig = member.name
            if "\x00" in orig or "\\" in orig or orig.startswith("/"):
                raise ValueError(f"Unsafe tar member path in archive: {orig!r}")
            if member.isdir() and orig in (".", "./"):
                continue
            raw_nm = orig
            while raw_nm.startswith("./"):
                raw_nm = raw_nm[2:]
            raw_nm = raw_nm.rstrip("/")
            if not raw_nm or raw_nm.startswith("/"):
                raise ValueError(f"Unsafe tar member path in archive: {orig!r}")
            parts = PurePosixPath(raw_nm).parts
            if any(pt in ("", ".", "..") for pt in parts):
                raise ValueError(f"Unsafe tar member path in archive: {orig!r}")
            target = (dest_res / Path(*parts)).resolve()
            if not target.is_relative_to(dest_res) or target == dest_res:
                raise ValueError(f"Tar member escapes extraction directory: {orig!r}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                if target in seen_targets:
                    raise ValueError(f"Duplicate normalized member path in archive: {orig!r}")
                seen_targets.add(target)
                target.parent.mkdir(parents=True, exist_ok=True)
                src_fh = tf.extractfile(member)
                if src_fh is not None:
                    target.write_bytes(src_fh.read())
    return dest_res, seen_targets


def _safe_extract_batch_tar(tar_path: Path, dest_dir: Path) -> tuple[Path, set[Path]]:
    dest_res, seen_targets = _safe_extract_tar_members(tar_path, dest_dir)
    manifest = (dest_res / "batch.json").resolve()
    if manifest not in seen_targets or not manifest.is_file():
        raise ValueError(f"Batch tar archive missing required root batch.json: {tar_path}")
    return manifest, seen_targets


def write_files_tar(tar_path: Path, files: Mapping[str, Path]) -> Path:
    """Write a deterministic uncompressed `.tar` bundle from `{relative_posix_path: source_file}`."""
    tar_path.parent.mkdir(parents=True, exist_ok=True)

    def _zero_meta(info: tarfile.TarInfo) -> tarfile.TarInfo:
        info.mtime = 0
        info.uid = 0
        info.gid = 0
        info.uname = ""
        info.gname = ""
        info.mode = 0o644
        return info

    seen_rel: set[str] = set()
    with tarfile.open(tar_path, "w") as tf:
        for rel_name, src_p in sorted(files.items()):
            raw_r = str(rel_name)
            if "\x00" in raw_r or "\\" in raw_r or raw_r.startswith("/"):
                raise ValueError(f"Invalid relative path in tar: {rel_name!r}")
            while raw_r.startswith("./"):
                raw_r = raw_r[2:]
            if raw_r.startswith("/"):
                raise ValueError(f"Invalid relative path in tar: {rel_name!r}")
            parts = PurePosixPath(raw_r).parts
            norm_rel = "/".join(parts)
            if not norm_rel or any(pt in ("", ".", "..") for pt in parts) or norm_rel in seen_rel:
                raise ValueError(f"Invalid or duplicate relative path in tar: {rel_name!r}")
            seen_rel.add(norm_rel)
            raw_b = Path(src_p).read_bytes()
            fi = _zero_meta(tarfile.TarInfo(norm_rel))
            fi.size = len(raw_b)
            tf.addfile(fi, io.BytesIO(raw_b))
    return tar_path


def extract_files_tar(tar_path: Path, dest_dir: Path) -> Path:
    """Safely extract a multi-file `.tar` bundle (e.g. `msa_bundle.tar`) and return its exclusive root directory."""
    dest_res, _ = _safe_extract_tar_members(tar_path, dest_dir)
    return dest_res


def write_batch_tar(
    tar_path: Path,
    items: Sequence[Mapping[str, Any]],
    *,
    files: Mapping[str, Path] | None = None,
    producer: str = "",
) -> Path:
    """Write a deterministic, uncompressed self-contained `gx.batch/1` `.tar` bundle (`batch.json` + relative files)."""
    tar_path.parent.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "schema": "gx.batch/1",
        **({"producer": producer} if producer else {}),
        "items": [dict(it) for it in items],
    }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")

    def _zero_meta(info: tarfile.TarInfo) -> tarfile.TarInfo:
        info.mtime = 0
        info.uid = 0
        info.gid = 0
        info.uname = ""
        info.gname = ""
        info.mode = 0o644
        return info

    seen_rel: set[str] = {"batch.json"}
    with tarfile.open(tar_path, "w") as tf:
        mi = _zero_meta(tarfile.TarInfo("batch.json"))
        mi.size = len(manifest_bytes)
        tf.addfile(mi, io.BytesIO(manifest_bytes))
        for rel_name, src_p in sorted((files or {}).items()):
            raw_r = str(rel_name)
            if "\x00" in raw_r or "\\" in raw_r or raw_r.startswith("/"):
                raise ValueError(f"Invalid relative path in batch tar: {rel_name!r}")
            while raw_r.startswith("./"):
                raw_r = raw_r[2:]
            if raw_r.startswith("/"):
                raise ValueError(f"Invalid relative path in tar: {rel_name!r}")
            parts = PurePosixPath(raw_r).parts
            norm_rel = "/".join(parts)
            if not norm_rel or any(pt in ("", ".", "..") for pt in parts) or norm_rel in seen_rel:
                raise ValueError(f"Invalid or duplicate relative path in batch tar: {rel_name!r}")
            seen_rel.add(norm_rel)
            raw_b = Path(src_p).read_bytes()
            fi = _zero_meta(tarfile.TarInfo(norm_rel))
            fi.size = len(raw_b)
            tf.addfile(fi, io.BytesIO(raw_b))
    return tar_path


def parse_batch_manifest(path: Path, *, extract_dir: Path | None = None) -> list[dict[str, Any]]:
    """Parse a `gx.batch/1` JSON manifest, JSON list, JSONL file, OR self-contained `.tar` batch bundle."""
    base_dir: Path | None = None
    extracted_files: set[Path] | None = None
    auto_tmp: Path | None = None
    manifest_path = path
    if path.suffix.lower() == ".tar" or tarfile.is_tarfile(str(path)):
        if extract_dir is not None:
            base_dir = extract_dir
        else:
            auto_tmp = Path(tempfile.mkdtemp(prefix="gx_batch_tar_", dir="/tmp"))
            base_dir = auto_tmp
        try:
            manifest_path, extracted_files = _safe_extract_batch_tar(path, base_dir)
            base_dir = manifest_path.parent
        except Exception:
            if auto_tmp is not None:
                shutil.rmtree(auto_tmp, ignore_errors=True)
            raise
    raw = manifest_path.read_text(encoding="utf-8", errors="replace").strip()
    if not raw:
        raise ValueError(f"Empty batch manifest: {path}")
    items_raw: list[Any]
    if raw.startswith(("{", "[")):
        try:
            doc = json.loads(raw)
        except json.JSONDecodeError:
            items_raw = [json.loads(ln) for ln in raw.splitlines() if ln.strip()]
        else:
            if isinstance(doc, list):
                items_raw = doc
            elif isinstance(doc, Mapping):
                schema = doc.get("schema")
                if schema is not None and str(schema) != "gx.batch/1":
                    raise ValueError(f"Unsupported batch schema {schema!r}; expected 'gx.batch/1'")
                if "items" in doc or schema == "gx.batch/1":
                    arr = doc.get("items")
                    if not isinstance(arr, list):
                        raise ValueError("gx.batch/1 manifest requires 'items' list")
                    items_raw = arr
                else:
                    items_raw = [doc]
            else:
                raise ValueError("Batch manifest must be a JSON object, array, or JSONL")
    else:
        items_raw = [json.loads(ln) for ln in raw.splitlines() if ln.strip()]

    if not items_raw:
        raise ValueError("Batch manifest contains 0 items")
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, raw_item in enumerate(items_raw):
        if not isinstance(raw_item, Mapping):
            raise ValueError(f"Batch item at index {idx} must be a JSON object")
        item = dict(raw_item)
        raw_id = str(item.get("item_id") or item.get("id") or "").strip()
        if raw_id:
            iid = raw_id
        else:
            csha = hashlib.sha256(json.dumps(item, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()[:12]
            iid = f"item_{csha}"
        if iid in seen_ids:
            raise ValueError(f"Duplicate batch item_id: {iid!r}")
        seen_ids.add(iid)
        item["item_id"] = iid
        item["_index"] = idx
        if base_dir is not None:
            base_res = base_dir.resolve()
            item["_batch_dir"] = str(base_res)
            for pk in ("structure_path", "file_path", "msa_path"):
                pv = item.get(pk)
                if pv is None or (isinstance(pv, str) and not pv.strip()):
                    continue
                if not isinstance(pv, str):
                    raise ValueError(f"Batch tar item {iid!r} has non-string {pk!r}: {pv!r}")
                pv_s = pv.strip()
                if "\x00" in pv_s or "\\" in pv_s or pv_s.startswith("/") or ".." in PurePosixPath(pv_s).parts:
                    raise ValueError(f"Batch tar item {iid!r} {pk!r} must be a relative in-bundle path, got {pv!r}")
                cand = (base_res / pv_s).resolve()
                in_archive = (
                    (cand in extracted_files) or any(ef.is_relative_to(cand) for ef in extracted_files)
                    if (pk == "msa_path" and extracted_files is not None)
                    else (extracted_files is not None and cand in extracted_files)
                )
                ok_exist = cand.exists() if pk == "msa_path" else cand.is_file()
                if not cand.is_relative_to(base_res) or not ok_exist or not in_archive:
                    raise ValueError(f"Batch tar item {iid!r} {pk!r} missing from current bundle: {pv!r}")
                item[pk] = str(cand)
        out.append(item)
    return out


def derive_item_seed(
    base_seed: int,
    item_id: str,
    canonical_payload: Mapping[str, Any],
    *,
    include_item_id: bool = False,
) -> int:
    """Deterministic `gx.item_seed/2` derived from `(base_seed, canonical_payload)` (label-invariant!).

    Identical scientific inputs always get the identical seed regardless of display `item_id`.
    Pass `include_item_id=True` only when legacy `gx.item_seed/1` per-label seeding is explicitly desired.
    """
    if include_item_id:
        doc: dict[str, Any] = {
            "schema": "gx.item_seed/1",
            "base_seed": int(base_seed),
            "item_id": str(item_id),
            "payload": canonical_payload,
        }
    else:
        doc = {
            "schema": "gx.item_seed/2",
            "base_seed": int(base_seed),
            "payload": canonical_payload,
        }
    blob = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    digest = hashlib.sha256(blob).digest()
    return 1 + (int.from_bytes(digest[:4], "big") % 2_000_000_000)


def item_out_dir(out_dir: Path, idx: int) -> Path:
    d = out_dir / "items" / f"{int(idx):06d}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def write_batch_outputs(
    out_dir: Path,
    *,
    method: str,
    protocol: str,
    warm_state: str,
    records: Sequence[Mapping[str, Any]],
    extra_summary: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Write canonical `results.jsonl` + `summary.json` preserving full denominator & partial-failure status."""
    out_dir.mkdir(parents=True, exist_ok=True)
    rec_list = [dict(r) for r in records]
    (out_dir / "results.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in rec_list),
        encoding="utf-8",
    )
    n_total = len(rec_list)
    n_succeeded = sum(1 for r in rec_list if r.get("status") == "SUCCEEDED")
    n_failed = n_total - n_succeeded
    status = "SUCCEEDED" if (n_failed == 0 and n_succeeded > 0) else ("PARTIAL" if n_succeeded > 0 else "FAILED")
    extra = dict(extra_summary or {})
    extra_gx = dict(extra.pop("gx_metrics", {}) or {})
    summary: dict[str, Any] = {
        "schema": "gx.batch_summary/1",
        "method": method,
        "protocol": protocol,
        "status": status,
        "warm_state": warm_state,
        "n_total": n_total,
        "n_succeeded": n_succeeded,
        "n_failed": n_failed,
        "results_jsonl": "results.jsonl",
        "items_dir": "items",
        **extra,
        "gx_metrics": {
            "n_total": n_total,
            "n_succeeded": n_succeeded,
            "n_failed": n_failed,
            **extra_gx,
        },
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return summary


__all__ = [
    "derive_item_seed",
    "extract_files_tar",
    "item_out_dir",
    "parse_batch_manifest",
    "write_batch_outputs",
    "write_batch_tar",
    "write_files_tar",
]
