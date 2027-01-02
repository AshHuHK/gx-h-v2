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
                rel = p.relative_to(root_res).as_posix()
                if rel != "results/STATUS.tsv":
                    files[rel] = p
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


def _read_cp_meta(dir_p: Path) -> dict[str, Any]:
    meta_p = Path(dir_p).resolve() / ".gx_checkpoint.json"
    if not meta_p.is_file():
        return {}
    try:
        return dict(json.loads(meta_p.read_text(encoding="utf-8")))
    except Exception:
        return {}


def _atomic_cow_replace(src_p: Path, dst_p: Path, prefix: str) -> None:
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    tmp_p = dst_p.parent / f"{prefix}_{uuid.uuid4().hex[:8]}"
    try:
        _cow_copy_file(src_p, tmp_p)
        os.replace(tmp_p, dst_p)
    except Exception:
        tmp_p.unlink(missing_ok=True)
        raise


def diff_workspace_files(snapshot_dir: Path, branch_dir: Path, *, max_file_bytes: int = _MAX_SNAPSHOT_FILE_BYTES) -> list[str]:
    base_hashes: dict[str, str] = dict(_read_cp_meta(snapshot_dir).get("files") or {})
    cur_files = _walk_snapshot_files(branch_dir)
    changed = [
        rel for rel, p in cur_files.items()
        if (rel not in base_hashes if p.stat().st_size > max_file_bytes else base_hashes.get(rel) != hashlib.sha256(p.read_bytes()).hexdigest())
    ]
    return sorted(changed + [rel for rel in base_hashes if rel not in cur_files])


def _stream_sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def apply_workspace(snapshot_dir: Path, branch_dir: Path, target_dir: Path, *, max_file_bytes: int = _MAX_SNAPSHOT_FILE_BYTES) -> dict[str, Any]:
    snap_p, br_p, tgt_p = Path(snapshot_dir).resolve(), Path(branch_dir).resolve(), Path(target_dir).resolve()
    tgt_p.mkdir(parents=True, exist_ok=True)
    with open(tgt_p / ".gx_apply.lock", "a+") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        try:
            meta_doc = _read_cp_meta(snap_p)
            base_hashes: dict[str, str] = dict(meta_doc.get("files") or {})
            base_skipped, br_skipped = set(meta_doc.get("skipped_large") or ()), set(_read_cp_meta(br_p).get("skipped_large") or ())
            br_files, tgt_files = _walk_snapshot_files(br_p), _walk_snapshot_files(tgt_p)

            def _state(p: Path | None) -> tuple[str, str | None]:
                if p is None or not p.exists():
                    return "MISSING", None
                try:
                    return ("FILE", _stream_sha256(p)) if p.is_file() else ("CONFLICT", None)
                except OSError:
                    return "CONFLICT", None

            to_write, to_delete, conflicts = [], [], []
            for rel, bp in sorted(br_files.items()):
                bst, b_sha = _state(bp)
                if bst != "FILE" or rel in base_skipped:
                    conflicts.append(rel)
                    continue
                if b_sha == (base_sha := base_hashes.get(rel)):
                    continue
                tst, t_sha = _state(tgt_files.get(rel))
                if tst == "FILE" and t_sha == b_sha:
                    continue
                if tst == "CONFLICT" or (base_sha is None and tst != "MISSING") or (base_sha is not None and (tst != "FILE" or t_sha != base_sha)):
                    conflicts.append(rel)
                    continue
                to_write.append((rel, bp, base_sha is None))
            for rel, base_sha in sorted(base_hashes.items()):
                if rel in br_files:
                    continue
                tst, t_sha = _state(tgt_files.get(rel))
                if rel in br_skipped or (tst != "MISSING" and (tst != "FILE" or t_sha != base_sha)):
                    conflicts.append(rel)
                elif tst != "MISSING":
                    to_delete.append(rel)
            if conflicts:
                return {"applied": False, "conflicts": sorted(dict.fromkeys(conflicts)), "added": [], "modified": [], "deleted": []}
            bak_dir, backups, applied_ok, rollback_ok = tgt_p / f".gx_apply_bak_{uuid.uuid4().hex[:8]}", [], False, True
            try:
                if to_write or to_delete:
                    bak_dir.mkdir(parents=True, exist_ok=True)
                for rel in [r for r, _, _ in to_write] + to_delete:
                    dst_p = tgt_p / rel
                    if dst_p.is_file():
                        _cow_copy_file(dst_p, bak_dir / rel)
                        backups.append((rel, bak_dir / rel))
                    elif rel not in to_delete:
                        backups.append((rel, None))
                added, modified, deleted = [], [], []
                for rel, src_p, is_new in to_write:
                    _atomic_cow_replace(src_p, tgt_p / rel, ".gx_apply")
                    (added if is_new else modified).append(rel)
                for rel in to_delete:
                    (tgt_p / rel).unlink(missing_ok=True)
                    deleted.append(rel)
                applied_ok = True
                return {"applied": True, "conflicts": [], "added": added, "modified": modified, "deleted": deleted}
            except Exception:
                for rel, bp_bak in reversed(backups):
                    try:
                        if bp_bak is None:
                            (tgt_p / rel).unlink(missing_ok=True)
                        elif bp_bak.is_file():
                            _atomic_cow_replace(bp_bak, tgt_p / rel, ".gx_rb")
                        else:
                            rollback_ok = False
                    except Exception:
                        rollback_ok = False
                raise
            finally:
                if applied_ok or rollback_ok:
                    shutil.rmtree(bak_dir, ignore_errors=True)
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)
