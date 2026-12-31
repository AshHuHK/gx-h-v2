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


def _stream_sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def apply_workspace(
    snapshot_dir: Path, branch_dir: Path, target_dir: Path, *, max_file_bytes: int = _MAX_SNAPSHOT_FILE_BYTES,
) -> dict[str, Any]:
    """3-way conflict-checked, lock-guarded, rollback-safe apply of branch edits back into target_dir."""
    snap_p, br_p, tgt_p = Path(snapshot_dir).resolve(), Path(branch_dir).resolve(), Path(target_dir).resolve()
    tgt_p.mkdir(parents=True, exist_ok=True)
    with open(tgt_p / ".gx_apply.lock", "a+") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        try:
            meta_p = snap_p / ".gx_checkpoint.json"
            meta_doc = json.loads(meta_p.read_text(encoding="utf-8")) if meta_p.is_file() else {}
            base_hashes: dict[str, str] = dict(meta_doc.get("files") or {})
            base_skipped: set[str] = set(meta_doc.get("skipped_large") or ())
            br_meta_p = br_p / ".gx_checkpoint.json"
            br_skipped: set[str] = set((json.loads(br_meta_p.read_text(encoding="utf-8")) if br_meta_p.is_file() else {}).get("skipped_large") or ())
            br_files = _walk_snapshot_files(br_p)
            tgt_files = _walk_snapshot_files(tgt_p)

            def _state(p: Path | None) -> tuple[str, str | None]:
                if p is None or not p.exists():
                    return "MISSING", None
                if not p.is_file():
                    return "CONFLICT", None
                try:
                    return "FILE", _stream_sha256(p)
                except OSError:
                    return "CONFLICT", None

            to_write: list[tuple[str, Path, bool]] = []
            to_delete: list[str] = []
            conflicts: list[str] = []
            for rel, bp in sorted(br_files.items()):
                bst, b_sha = _state(bp)
                if bst != "FILE":
                    conflicts.append(rel)
                    continue
                if rel in base_skipped:
                    conflicts.append(rel)
                    continue
                base_sha = base_hashes.get(rel)
                if b_sha == base_sha:
                    continue
                tst, t_sha = _state(tgt_files.get(rel))
                if tst == "CONFLICT":
                    conflicts.append(rel)
                    continue
                if tst == "FILE" and t_sha == b_sha:
                    continue
                if (base_sha is None and tst != "MISSING") or (base_sha is not None and (tst != "FILE" or t_sha != base_sha)):
                    conflicts.append(rel)
                    continue
                to_write.append((rel, bp, base_sha is None))
            for rel, base_sha in sorted(base_hashes.items()):
                if rel in br_files:
                    continue
                if rel in br_skipped:
                    conflicts.append(rel)
                    continue
                tst, t_sha = _state(tgt_files.get(rel))
                if tst == "MISSING":
                    continue
                if tst != "FILE" or t_sha != base_sha:
                    conflicts.append(rel)
                    continue
                to_delete.append(rel)

            if conflicts:
                return {"applied": False, "conflicts": sorted(dict.fromkeys(conflicts)), "added": [], "modified": [], "deleted": []}

            # Back up every target file touched so any mid-apply I/O failure rolls back cleanly (keep backup if rollback fails!)
            bak_dir = tgt_p / f".gx_apply_bak_{uuid.uuid4().hex[:8]}"
            backups: list[tuple[str, Path | None]] = []
            applied_ok = False
            rollback_ok = True
            try:
                if to_write or to_delete:
                    bak_dir.mkdir(parents=True, exist_ok=True)
                for rel, _src, _is_new in to_write:
                    dst_p = tgt_p / rel
                    if dst_p.is_file():
                        bp_bak = bak_dir / rel
                        _cow_copy_file(dst_p, bp_bak)
                        backups.append((rel, bp_bak))
                    else:
                        backups.append((rel, None))
                for rel in to_delete:
                    dst_p = tgt_p / rel
                    if dst_p.is_file():
                        bp_bak = bak_dir / rel
                        _cow_copy_file(dst_p, bp_bak)
                        backups.append((rel, bp_bak))
                added, modified, deleted = [], [], []
                for rel, src_p, is_new in to_write:
                    dst_p = tgt_p / rel
                    dst_p.parent.mkdir(parents=True, exist_ok=True)
                    tmp_p = dst_p.parent / f".gx_apply_{uuid.uuid4().hex[:8]}"
                    try:
                        _cow_copy_file(src_p, tmp_p)
                        os.replace(tmp_p, dst_p)
                    except Exception:
                        tmp_p.unlink(missing_ok=True)
                        raise
                    (added if is_new else modified).append(rel)
                for rel in to_delete:
                    (tgt_p / rel).unlink(missing_ok=True)
                    deleted.append(rel)
                applied_ok = True
                return {"applied": True, "conflicts": [], "added": added, "modified": modified, "deleted": deleted}
            except Exception:
                for rel, bp_bak in reversed(backups):
                    dst_p = tgt_p / rel
                    try:
                        if bp_bak is None:
                            dst_p.unlink(missing_ok=True)
                        elif bp_bak.is_file():
                            dst_p.parent.mkdir(parents=True, exist_ok=True)
                            tmp_r = dst_p.parent / f".gx_rb_{uuid.uuid4().hex[:8]}"
                            _cow_copy_file(bp_bak, tmp_r)
                            os.replace(tmp_r, dst_p)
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
