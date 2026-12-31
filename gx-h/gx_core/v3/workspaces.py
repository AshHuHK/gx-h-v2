"""Immutable CoW/copy workspace checkpoints and private branch isolation for GX v3 (pure stdlib, zero git mutation)."""
from __future__ import annotations

import fcntl, hashlib, json, os, shutil, uuid
from pathlib import Path
from typing import Any

_FICLONE = 0x40049409
_SKIP_DIRS = frozenset({".gx_exec_runs", "__pycache__", ".git", "work_branches", "workspaces", "data"})
_MAX_SNAPSHOT_FILE_BYTES = 10 * 1024 * 1024


def _cow_copy_file(src: Path, dst: Path) -> None:
    """Copy a file using Linux FICLONE CoW reflink when supported, else regular copy (never writable hardlinks)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        with src.open("rb") as sf, dst.open("wb") as df:
            try:
                fcntl.ioctl(df.fileno(), _FICLONE, sf.fileno())
            except OSError:
                shutil.copyfileobj(sf, df, length=1024 * 1024)
        shutil.copystat(src, dst, follow_symlinks=False)
    except OSError:
        shutil.copy2(src, dst)


def _walk_snapshot_files(root: Path) -> dict[str, Path]:
    files: dict[str, Path] = {}
    root_res = root.resolve()
    if not root_res.is_dir():
        return files
    for dirpath, dirnames, filenames in os.walk(root_res):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".gx_"))
        cur = Path(dirpath)
        for fn in sorted(filenames):
            if fn.startswith(".gx_") or fn.endswith(".pyc"):
                continue
            p = cur / fn
            if not p.is_symlink() and p.is_file():
                files[p.relative_to(root_res).as_posix()] = p
    return files


def snapshot_workspace(
    src_dir: Path, workspaces_root: Path, *, checkpoint_id: str | None = None, max_file_bytes: int = _MAX_SNAPSHOT_FILE_BYTES,
) -> dict[str, Any]:
    """Capture an immutable filesystem checkpoint of dirty+untracked working files without mutating src_dir."""
    cp_id = checkpoint_id or f"cp_{uuid.uuid4().hex[:8]}"
    ws_root = Path(workspaces_root).resolve()
    ws_root.mkdir(parents=True, exist_ok=True)
    final_dir = ws_root / cp_id
    tmp_dir = ws_root / f".tmp_{cp_id}_{uuid.uuid4().hex[:6]}"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    files_manifest, skipped_large, total_bytes = {}, [], 0
    try:
        for rel, src_p in _walk_snapshot_files(src_dir).items():
            st = src_p.stat()
            if st.st_size > max_file_bytes:
                skipped_large.append(rel)
                continue
            _cow_copy_file(src_p, tmp_dir / rel)
            files_manifest[rel] = hashlib.sha256(src_p.read_bytes()).hexdigest()
            total_bytes += int(st.st_size)
        meta = {
            "schema": "gx.v3.checkpoint/1", "checkpoint_id": cp_id, "source_dir": str(Path(src_dir).resolve()),
            "file_count": len(files_manifest), "total_bytes": total_bytes, "files": files_manifest, "skipped_large": skipped_large,
        }
        (tmp_dir / ".gx_checkpoint.json").write_text(json.dumps(meta, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        os.rename(tmp_dir, final_dir)
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    return {**meta, "path": str(final_dir)}


def fork_workspace(snapshot_dir: Path, branch_dir: Path, *, shared_data_dir: Path | None = None) -> Path:
    """Materialize a private writable branch workspace from an immutable snapshot, sharing immutable data/ read-only."""
    snap = Path(snapshot_dir).resolve()
    if not snap.is_dir():
        raise FileNotFoundError(f"checkpoint directory not found: {snap}")
    dst = Path(branch_dir).resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".tmp_br_{uuid.uuid4().hex[:8]}"
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        for rel, src_p in _walk_snapshot_files(snap).items():
            _cow_copy_file(src_p, tmp / rel)
        (tmp / "out").mkdir(exist_ok=True)
        if shared_data_dir is not None and Path(shared_data_dir).resolve().is_dir() and not (tmp / "data").exists():
            (tmp / "data").symlink_to(Path(shared_data_dir).resolve())
        os.rename(tmp, dst)
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return dst


def diff_workspace_files(snapshot_dir: Path, branch_dir: Path, *, max_file_bytes: int = _MAX_SNAPSHOT_FILE_BYTES) -> list[str]:
    """Return sorted relative paths added, modified, or deleted in branch_dir compared to an immutable snapshot."""
    meta_p = Path(snapshot_dir).resolve() / ".gx_checkpoint.json"
    base_hashes: dict[str, str] = {}
    if meta_p.is_file():
        try:
            base_hashes = dict(json.loads(meta_p.read_text(encoding="utf-8")).get("files") or {})
        except Exception:
            base_hashes = {}
    cur_files = _walk_snapshot_files(branch_dir)
    changed: list[str] = []
    for rel, p in cur_files.items():
        if p.stat().st_size > max_file_bytes:
            if rel not in base_hashes:
                changed.append(rel)
            continue
        if base_hashes.get(rel) != hashlib.sha256(p.read_bytes()).hexdigest():
            changed.append(rel)
    return sorted(changed + [rel for rel in base_hashes if rel not in cur_files])
