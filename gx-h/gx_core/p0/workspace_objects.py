"""Shared Run & cross-Run object workspace projection, sealing, and resolution (Phase 24)."""
from __future__ import annotations

import hashlib
import json
import mimetypes
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
from typing import Any, Mapping, Sequence
import uuid

from ..artifacts import ArtifactService, PublishedArtifact
from ..capabilities import contract as capability_contract
from ..errors import SchemaInvalid, ScopeDenied
from ..persistence import store

_CONTROL_KINDS = frozenset({
    "decision_packet",
    "native_brief",
    "v6_decision",
    "v6_claim",
    "v6_hypothesis",
    "workspace_step",
    "workspace_activity",
    "job_stdout",
    "job_stderr",
    "input_manifest",
    "admission_manifest",
    "completion_manifest",
    "module_brief",
    "proof_only_receipt",
    "sci_verification_receipt",
    "blind_sealed_envelope",
})
_SAFE_SEG_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone()
        is not None
    )


def workspace_api_version(conn: sqlite3.Connection | None, run_id: str | None) -> int:
    """Return frozen workspace_api version for `run_id` (0 for legacy/historical_replay runs)."""
    if conn is None or not run_id:
        return 0
    row = conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if row is None or not row["inputs_json"]:
        return 0
    try:
        doc = json.loads(row["inputs_json"])
    except Exception:
        return 0
    inputs = doc.get("inputs") if isinstance(doc, dict) else None
    if not isinstance(inputs, dict):
        return 0
    p0_spec = inputs.get("p0_spec") if isinstance(inputs.get("p0_spec"), dict) else {}
    if p0_spec.get("historical_replay") or inputs.get("study_class") == "historical_replay":
        return 0
    raw = inputs.get("workspace_api", 0)
    return int(raw) if type(raw) is int and raw > 0 else 0


def _seat_category(seat: Any) -> str | None:
    if isinstance(seat, Mapping):
        val = seat.get("seat_category")
        return val if isinstance(val, str) else None
    if isinstance(seat, sqlite3.Row):
        return seat["seat_category"] if "seat_category" in seat.keys() else None
    return None


def is_blind_seat(
    *,
    conn: sqlite3.Connection | None = None,
    run_id: str | None = None,
    scope: str | None = None,
    packet: dict[str, Any] | None = None,
    seat: Any = None,
    blind: bool | None = None,
) -> bool:
    """True when this seat requires strict physical blind/audit/holdout isolation."""
    if blind is True:
        return True
    if _seat_category(seat) == "evidence_audit":
        return True
    if conn is not None and run_id and scope:
        from . import seat_routing
        persisted = seat_routing.load_scope_seat(conn, run_id, scope)
        if _seat_category(persisted) == "evidence_audit":
            return True
    if isinstance(packet, dict):
        if packet.get("module_id") == "evidence_audit":
            return True
        mod = packet.get("module")
        if isinstance(mod, dict):
            if mod.get("communication") == "isolated":
                return True
            open_key = mod.get("open_key")
            if isinstance(open_key, str) and open_key.startswith("recipe-"):
                return True
    if isinstance(scope, str) and "blind" in scope.lower():
        return True
    return False


def workspace_tools_for_seat(
    conn: sqlite3.Connection | None,
    run_id: str | None,
    *,
    scope: str | None = None,
    packet: dict[str, Any] | None = None,
    seat: Any = None,
    blind: bool | None = None,
) -> tuple[str, ...]:
    """Return canonical Phase 24 workspace tools for a seat under `workspace_api=1`."""
    if workspace_api_version(conn, run_id) < 1:
        return ()
    if is_blind_seat(conn=conn, run_id=run_id, scope=scope, packet=packet, seat=seat, blind=blind):
        return ("gx_exec", "gx_run_step")
    return ("gx_exec", "gx_run_step", "gx_fetch")


def private_branch_for_scope(conn: sqlite3.Connection, run_id: str, scope: str | None) -> str | None:
    """Return the branch_id whose `pi_private_branch` artifacts belong to `scope`, if any."""
    if not isinstance(scope, str) or not scope:
        return None
    if scope.startswith("branch:"):
        return scope.split(":", 1)[1].strip() or None
    if scope.startswith("module:") and _table_exists(conn, "v62_modules"):
        row = conn.execute(
            "SELECT branch_id FROM v62_modules WHERE run_id=? AND scope=? LIMIT 1",
            (run_id, scope),
        ).fetchone()
        return str(row["branch_id"]) if row and row["branch_id"] else None
    return None


def project_run_ids(conn: sqlite3.Connection, run_id: str) -> list[str]:
    """Return `[run_id]` plus same-project authorized runs (ordered newest first)."""
    row = conn.execute("SELECT project_ref FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if row is None or not row["project_ref"]:
        return [run_id]
    proj = row["project_ref"]
    others = [
        r["run_id"]
        for r in conn.execute(
            "SELECT run_id FROM runs WHERE project_ref=? AND run_id<>? ORDER BY rowid DESC",
            (proj, run_id),
        ).fetchall()
    ]
    return [run_id, *others]


_PROJECTION_LAYOUT_VERSION = 3


def projected_payload_filename(name: str) -> str:
    """Return a non-colliding payload filename inside `objects/<ref>/` (reserving `meta.json` for GX metadata)."""
    safe = _safe_filename(name)
    return f"payload_{safe}" if safe.lower() == "meta.json" else safe


def _safe_filename(name: str, fallback: str = "data.bin") -> str:
    base = Path(str(name or "")).name
    cleaned = _SAFE_SEG_RE.sub("_", base).strip("._")
    if not cleaned:
        return fallback
    return cleaned[:120]


def _private_branch_of(row: sqlite3.Row) -> str | None:
    raw = row["provenance_json"] if "provenance_json" in row.keys() else None
    if not raw:
        return None
    try:
        prov = json.loads(raw)
    except Exception:
        return None
    if isinstance(prov, dict):
        pb = prov.get("pi_private_branch")
        if isinstance(pb, str) and pb.strip():
            return pb.strip()
    return None


def _is_scientific_artifact_row(row: sqlite3.Row, *, allowed_private_branch: str | None = None) -> bool:
    kind = str(row["kind"] or "")
    if not kind or kind in _CONTROL_KINDS:
        return False
    if kind.startswith(("p0_", "v6_", "internal_", "blind_")):
        return False
    if not bool(row["published"]):
        return False
    pb = _private_branch_of(row)
    if pb and pb != allowed_private_branch:
        return False
    return True


def _is_proof_only_receipt_ref(conn: sqlite3.Connection, run_id: str, ref: str) -> bool:
    if not _table_exists(conn, "p0_sci_verification_receipts"):
        return False
    return (
        conn.execute(
            "SELECT 1 FROM p0_sci_verification_receipts WHERE run_id=? AND receipt_artifact_ref=? LIMIT 1",
            (run_id, ref),
        ).fetchone()
        is not None
    )


def is_shareable_scientific_artifact(
    conn: sqlite3.Connection,
    target_run_id: str,
    ref: str,
    *,
    src_run_id: str | None = None,
    allowed_private_branch: str | None = None,
    include_retracted: bool = False,
) -> sqlite3.Row | None:
    """Single centralized visibility predicate for shared project scientific objects (disk + gx_read_artifact + cross-run)."""
    if not isinstance(ref, str) or not ref:
        return None
    allowed_runs = project_run_ids(conn, target_run_id)
    if src_run_id is not None:
        if src_run_id not in allowed_runs:
            return None
        row = conn.execute(
            """SELECT artifact_ref, run_id, kind, media_type, bytes, sha256, origin, job_id,
                      rel_path, provenance_json, published, created_at,
                      json_extract(provenance_json,'$.pi_private_branch') AS private_branch
               FROM artifacts
               WHERE run_id=? AND artifact_ref=? AND published=1
               LIMIT 1""",
            (src_run_id, ref),
        ).fetchone()
    else:
        marks = ",".join("?" for _ in allowed_runs)
        row = conn.execute(
            f"""SELECT artifact_ref, run_id, kind, media_type, bytes, sha256, origin, job_id,
                       rel_path, provenance_json, published, created_at,
                       json_extract(provenance_json,'$.pi_private_branch') AS private_branch
                FROM artifacts
                WHERE artifact_ref=? AND run_id IN ({marks}) AND published=1
                ORDER BY CASE WHEN run_id=? THEN 0 ELSE 1 END, rowid DESC
                LIMIT 1""",
            (ref, *allowed_runs, target_run_id),
        ).fetchone()
    if row is None:
        return None
    owner_run = str(row["run_id"])
    branch_ok = allowed_private_branch if owner_run == target_run_id else None
    if not _is_scientific_artifact_row(row, allowed_private_branch=branch_ok):
        return None
    if _is_proof_only_receipt_ref(conn, owner_run, ref):
        return None
    from ..artifacts import service as art_svc
    type_records = art_svc.authorized_object_type_records(
        conn, owner_run, [ref], include_derived=True, include_untyped=True,
    )
    if ref not in type_records:
        return None
    if not include_retracted and _table_exists(conn, "sources"):
        from . import v62_sources
        if v62_sources.instance_retracted(conn, owner_run, ref, scope="run"):
            return None
    return row


def record_edges(
    conn: sqlite3.Connection,
    *,
    dst_run: str,
    dst_ref: str,
    edges: Sequence[dict[str, Any]],
) -> None:
    """Record provenance/lineage edges in `workspace_edges` (idempotent on exact match, fail-closed on conflict)."""
    if not edges or not _table_exists(conn, "workspace_edges"):
        return
    for idx, edge in enumerate(edges):
        rel = str(edge.get("relation") or "derived_from")
        src_run = str(edge.get("src_run") or dst_run)
        src_ref = str(edge.get("src_ref") or "")
        if not src_ref:
            continue
        src_sha = edge.get("src_sha")
        locator = edge.get("locator")
        ordinal = int(edge.get("ordinal", idx))
        existing = conn.execute(
            """SELECT src_run, src_ref FROM workspace_edges
               WHERE dst_run=? AND dst_ref=? AND relation=? AND ordinal=?""",
            (dst_run, dst_ref, rel, ordinal),
        ).fetchone()
        if existing is not None:
            if existing["src_run"] == src_run and existing["src_ref"] == src_ref:
                continue
            raise SchemaInvalid(
                f"Conflicting workspace_edges lineage for ({dst_ref}, {rel}, ordinal={ordinal})",
                details={"reason": "workspace_lineage_conflict", "dst_ref": dst_ref, "relation": rel, "ordinal": ordinal},
            )
        conn.execute(
            """INSERT INTO workspace_edges
               (dst_run, dst_ref, relation, ordinal, src_run, src_ref, src_sha, locator)
               VALUES(?,?,?,?,?,?,?,?)""",
            (
                dst_run,
                dst_ref,
                rel,
                ordinal,
                src_run,
                src_ref,
                str(src_sha) if isinstance(src_sha, str) else None,
                str(locator) if isinstance(locator, str) else None,
            ),
        )


def shared_run_objects(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    include_retracted: bool = False,
    allowed_refs: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Return ALL published scientific objects in `run_id` (typed AND untyped)."""
    from . import v62_sources

    if allowed_refs is not None:
        uniq = list(dict.fromkeys(r for r in allowed_refs if isinstance(r, str) and r))
        if not uniq:
            return []
        marks = ",".join("?" for _ in uniq)
        rows = conn.execute(
            f"""SELECT artifact_ref, kind, media_type, bytes, sha256, origin, job_id,
                       rel_path, provenance_json, published, created_at
                FROM artifacts
                WHERE run_id=? AND published=1 AND artifact_ref IN ({marks})
                ORDER BY rowid DESC""",
            (run_id, *uniq),
        ).fetchall()
    else:
        rows = conn.execute(
            """SELECT artifact_ref, kind, media_type, bytes, sha256, origin, job_id,
                      rel_path, provenance_json, published, created_at
               FROM artifacts
               WHERE run_id=? AND published=1
               ORDER BY rowid DESC""",
            (run_id,),
        ).fetchall()

    receipt_refs: set[str] = set()
    if _table_exists(conn, "p0_sci_verification_receipts"):
        receipt_refs = {
            str(r[0])
            for r in conn.execute(
                "SELECT receipt_artifact_ref FROM p0_sci_verification_receipts WHERE run_id=?",
                (run_id,),
            ).fetchall()
            if r[0]
        }
    sci_rows = [
        r for r in rows
        if _is_scientific_artifact_row(r) and str(r["artifact_ref"]) not in receipt_refs
    ]
    if not sci_rows:
        return []
    refs = [r["artifact_ref"] for r in sci_rows]
    attested = ArtifactService.authorized_object_type_records if hasattr(ArtifactService, "authorized_object_type_records") else None
    from ..artifacts import service as art_svc

    type_records = art_svc.authorized_object_type_records(
        conn, run_id, refs, include_derived=True, include_untyped=True,
    )
    has_sources = _table_exists(conn, "sources")
    eq = v62_sources.EvidenceQuery.current(conn, run_id, "run") if has_sources else None
    mcache: dict[str, Any] = {}
    lcache: dict[str, set[str]] = {}
    tcache: dict[str, bool] = {"sources": has_sources, "artifacts": True}

    items: list[dict[str, Any]] = []
    for r in sci_rows:
        ref = r["artifact_ref"]
        rec = type_records.get(ref)
        if rec is None:
            # Excluded fail-closed (malformed object_type or conflicted derived_transform).
            continue
        retracted = False
        if has_sources:
            retracted = v62_sources.instance_retracted(
                conn,
                run_id,
                ref,
                scope="run",
                eq=eq,
                _manifest_cache=mcache,
                _local_retracted_cache=lcache,
                _table_cache=tcache,
            )
        if retracted and not include_retracted:
            continue
        try:
            prov = json.loads(r["provenance_json"] or "{}")
        except Exception:
            prov = {}
        rel_path = str(r["rel_path"] or "")
        display_name = _safe_filename(rel_path or f"{ref}.bin")
        entry: dict[str, Any] = {
            "run_id": run_id,
            "artifact_ref": ref,
            "name": display_name,
            "rel_path": rel_path,
            "kind": r["kind"],
            "media_type": r["media_type"],
            "bytes": int(r["bytes"]),
            "sha256": r["sha256"],
            "origin": r["origin"],
            "job_id": r["job_id"],
            "derived": bool(rec["derived"]),
            "type_source": rec["type_source"],
            "retracted": bool(retracted),
            "created_at": r["created_at"],
        }
        if rec["object_type"] is not None:
            entry["object_type"] = rec["object_type"]
        if isinstance(prov, dict):
            if isinstance(prov.get("role"), str) and prov["role"].strip():
                entry["role"] = prov["role"].strip()
            if isinstance(prov.get("semantic_key"), str) and prov["semantic_key"].strip():
                entry["semantic_key"] = prov["semantic_key"].strip()
            if isinstance(prov.get("fetch"), dict):
                entry["fetch"] = prov["fetch"]
        items.append(entry)
    return items


def _open_confined_nofollow(root: Path, target: Path, flags: int, mode: int = 0o600) -> int:
    """Open `target` relative to `root` by walking every directory segment with O_DIRECTORY|O_NOFOLLOW (TOCTOU-safe)."""
    resolved_root = root.resolve()
    try:
        rel = target.relative_to(root)
    except ValueError:
        rel = target.resolve().relative_to(resolved_root)
    parts = rel.parts
    if not parts or any(p in ("", ".", "..") for p in parts):
        raise ScopeDenied("Invalid confined workspace path", details={"reason": "artifact_not_authorized"})
    dir_fd = os.open(str(resolved_root), os.O_RDONLY | os.O_DIRECTORY)
    try:
        for seg in parts[:-1]:
            nxt = os.open(seg, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = nxt
        return os.open(parts[-1], flags | os.O_NOFOLLOW, mode, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)


def _assert_no_symlink_components(path: Path, root: Path) -> None:
    """Reject any symlink segment between `root` (exclusive) and `path` (inclusive)."""
    cur = root.resolve()
    try:
        rel = path.relative_to(root)
    except ValueError:
        rel = path.resolve().relative_to(cur)
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ScopeDenied(
                f"Symlink component rejected inside workspace boundary: {part}",
                details={"reason": "artifact_not_authorized"},
            )


def _write_readonly_file(target: Path, data: bytes, *, boundary: Path | None = None) -> None:
    """Write an immutable projected file with `0440` mode via `dir_fd` + `O_NOFOLLOW` (zero `0444`/symlink race)."""
    base_dir = boundary.resolve() if boundary is not None else target.parent.resolve()
    if boundary is not None:
        _assert_no_symlink_components(target, boundary)
        rel_parent = target.parent.resolve().relative_to(base_dir)
    else:
        target.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
        rel_parent = Path(".")

    pfd = os.open(str(base_dir), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in rel_parent.parts:
            if part in ("", "."):
                continue
            try:
                os.mkdir(part, 0o750, dir_fd=pfd)
            except FileExistsError:
                pass
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=pfd)
            os.close(pfd)
            pfd = nxt

        fname = target.name
        try:
            st = os.lstat(fname, dir_fd=pfd)
            if stat.S_ISLNK(st.st_mode):
                raise ScopeDenied("Refusing to write through symlink", details={"reason": "artifact_not_authorized"})
            rfd = os.open(fname, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=pfd)
            try:
                with os.fdopen(rfd, "rb") as _rfh:
                    cur_bytes = _rfh.read()
                if len(cur_bytes) == len(data) and hashlib.sha256(cur_bytes).hexdigest() == hashlib.sha256(data).hexdigest():
                    cfd = os.open(fname, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=pfd)
                    try:
                        os.fchmod(cfd, 0o440)
                    finally:
                        os.close(cfd)
                    return
            except OSError:
                pass
            try:
                os.unlink(fname, dir_fd=pfd)
            except OSError:
                pass
        except FileNotFoundError:
            pass

        tmp_name = f".{fname}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o440, dir_fd=pfd)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            cfd = os.open(tmp_name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=pfd)
            try:
                os.fchmod(cfd, 0o440)
            finally:
                os.close(cfd)
            os.replace(tmp_name, fname, src_dir_fd=pfd, dst_dir_fd=pfd)
        except Exception:
            try:
                os.unlink(tmp_name, dir_fd=pfd)
            except OSError:
                pass
            raise
    finally:
        os.close(pfd)


def _chmod_tree_writable(path: Path) -> None:
    if not path.exists():
        return
    for root_s, dirs, files in os.walk(path, topdown=True, followlinks=False):
        rp = Path(root_s)
        try:
            os.chmod(rp, 0o700)
        except OSError:
            pass
        for fn in files:
            fp = rp / fn
            if not fp.is_symlink():
                try:
                    os.chmod(fp, 0o600)
                except OSError:
                    pass


def _prune_stale_projected_dirs(base_dir: Path, keep_refs: set[str]) -> None:
    if not base_dir.is_dir():
        return
    for child in list(base_dir.iterdir()):
        if child.name.startswith("gxa_") and child.name not in keep_refs:
            try:
                if child.is_symlink() or child.is_file():
                    child.unlink(missing_ok=True)
                elif child.is_dir():
                    _chmod_tree_writable(child)
                    shutil.rmtree(child, ignore_errors=True)
            except OSError:
                pass


def _projection_watermark(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    blind: bool,
    blind_refs: Sequence[str],
) -> dict[str, Any]:
    """SQLite watermark invalidating on ANY new event (publications, transforms, retractions),
    source withdrawal change, artifact change, or workspace_edges change."""
    runs = [run_id] if blind else project_run_ids(conn, run_id)
    ph = ",".join("?" for _ in runs)
    art_row = conn.execute(
        f"SELECT COALESCE(MAX(rowid), 0), COUNT(*) FROM artifacts WHERE run_id IN ({ph}) AND published=1",
        tuple(runs),
    ).fetchone()
    max_event_id = 0
    if _table_exists(conn, "events"):
        ev_row = conn.execute("SELECT COALESCE(MAX(event_id), 0) FROM events").fetchone()
        max_event_id = int(ev_row[0]) if ev_row else 0
    from . import v62_sources
    retracted_src_sha = v62_sources.withdrawn_sources_digest(conn)
    max_edge = 0
    cnt_edge = 0
    if _table_exists(conn, "workspace_edges"):
        ed_row = conn.execute("SELECT COALESCE(MAX(rowid), 0), COUNT(*) FROM workspace_edges").fetchone()
        max_edge = int(ed_row[0]) if ed_row else 0
        cnt_edge = int(ed_row[1]) if ed_row else 0
    return {
        "run_id": run_id,
        "blind": bool(blind),
        "blind_refs": sorted(set(blind_refs)) if blind else [],
        "runs": runs,
        "max_art_rowid": int(art_row[0]) if art_row else 0,
        "cnt_art": int(art_row[1]) if art_row else 0,
        "max_event_id": max_event_id,
        "retracted_src_sha": retracted_src_sha,
        "max_edge_rowid": max_edge,
        "cnt_edge": cnt_edge,
    }


def project_workspace_views(
    conn: sqlite3.Connection,
    run_id: str,
    root_dir: Path,
    *,
    blind: bool = False,
    blind_refs: Sequence[str] = (),
    force: bool = False,
) -> dict[str, Any]:
    """Materialize read-only `objects/`, `runs/` (if non-blind), and `index.jsonl` under `root_dir`."""
    work_dir = root_dir / "work"
    objects_dir = root_dir / "objects"
    runs_dir = root_dir / "runs"
    index_path = root_dir / "index.jsonl"
    state_path = root_dir / ".projection_state.json"
    work_dir.mkdir(parents=True, exist_ok=True)
    for sub in ("src", "raw", "out", "flows"):
        (work_dir / sub).mkdir(parents=True, exist_ok=True)
    objects_dir.mkdir(parents=True, exist_ok=True)
    if not blind:
        runs_dir.mkdir(parents=True, exist_ok=True)

    wm = _projection_watermark(conn, run_id, blind=blind, blind_refs=blind_refs)
    if (
        not force
        and state_path.is_file()
        and not state_path.is_symlink()
        and index_path.is_file()
        and not index_path.is_symlink()
    ):
        try:
            saved = json.loads(state_path.read_bytes().decode("utf-8"))
            if (
                isinstance(saved, dict)
                and saved.get("complete") is True
                and saved.get("layout_version") == _PROJECTION_LAYOUT_VERSION
                and saved.get("watermark") == wm
                and len(list(objects_dir.iterdir())) == int(saved.get("own_dir_count", -1))
            ):
                idx_bytes = index_path.read_bytes()
                exp_files = saved.get("expected_files")
                other_counts = saved.get("other_dir_counts")
                other_ok = True
                if not blind and isinstance(other_counts, dict):
                    for other_rid, exp_cnt in other_counts.items():
                        odir = runs_dir / other_rid / "objects"
                        if not odir.is_dir() or len(list(odir.iterdir())) != int(exp_cnt):
                            other_ok = False
                            break
                elif not blind:
                    other_ok = False
                files_ok = (
                    isinstance(exp_files, dict)
                    and hashlib.sha256(idx_bytes).hexdigest() == saved.get("index_sha256")
                    and all(
                        (root_dir / rel_p).is_file()
                        and not (root_dir / rel_p).is_symlink()
                        and hashlib.sha256((root_dir / rel_p).read_bytes()).hexdigest() == exp_sha
                        for rel_p, exp_sha in exp_files.items()
                    )
                )
                if other_ok and files_ok:
                    return {
                        "root_dir": str(root_dir),
                        "work_dir": str(work_dir),
                        "objects_dir": str(objects_dir),
                        "runs_dir": None if blind else str(runs_dir),
                        "index_path": str(index_path),
                        "projected_count": int(saved.get("projected_count", 0)),
                        "prior_run_counts": {} if blind else dict(other_counts or {}),
                        "blind": blind,
                        "skipped_unchanged": True,
                    }
        except Exception:
            pass

    svc = ArtifactService(conn)
    index_entries: list[dict[str, Any]] = []

    if blind:
        # Strict blind isolation: ONLY explicitly granted `blind_refs` in current run, ZERO cross-run!
        cur_items = shared_run_objects(
            conn, run_id, include_retracted=False, allowed_refs=list(blind_refs),
        )
        run_batches = [(run_id, objects_dir, cur_items)]
    else:
        cur_items = shared_run_objects(conn, run_id, include_retracted=False)
        run_batches = [(run_id, objects_dir, cur_items)]
        for other_rid in project_run_ids(conn, run_id)[1:]:
            other_items = shared_run_objects(conn, other_rid, include_retracted=False)
            if other_items:
                run_batches.append((other_rid, runs_dir / other_rid / "objects", other_items))

    projected_count = 0
    had_read_error = False
    expected_files: dict[str, str] = {}
    keep_by_base: dict[Path, set[str]] = {objects_dir: set()}
    for src_rid, base_dir, items in run_batches:
        keep_refs = keep_by_base.setdefault(base_dir, set())
        for item in items:
            ref = item["artifact_ref"]
            name = projected_payload_filename(item["name"])
            obj_dir = base_dir / ref
            data_path = obj_dir / name
            try:
                raw = svc.read_bytes(ref, expected_sha256=item["sha256"])
            except Exception:
                had_read_error = True
                continue
            _write_readonly_file(data_path, raw, boundary=root_dir)
            meta = {k: v for k, v in item.items() if k != "rel_path"}
            meta["workspace_path"] = str(data_path)
            meta_bytes = (json.dumps(meta, indent=2, sort_keys=True) + "\n").encode("utf-8")
            meta_path = obj_dir / "meta.json"
            _write_readonly_file(meta_path, meta_bytes, boundary=root_dir)
            keep_refs.add(ref)
            expected_files[str(data_path.relative_to(root_dir))] = item["sha256"]
            expected_files[str(meta_path.relative_to(root_dir))] = hashlib.sha256(meta_bytes).hexdigest()
            index_entries.append(meta)
            projected_count += 1

    # Prune stale/retracted projected artifact dirs on refresh (ensures retracted/revoked refs vanish immediately).
    for base_dir, keep_refs in keep_by_base.items():
        _prune_stale_projected_dirs(base_dir, keep_refs)
    if not blind and runs_dir.is_dir():
        live_other_runs = set(project_run_ids(conn, run_id)[1:])
        for rdir in list(runs_dir.iterdir()):
            if rdir.name not in live_other_runs:
                _chmod_tree_writable(rdir)
                shutil.rmtree(rdir, ignore_errors=True)
            else:
                ob = rdir / "objects"
                if ob not in keep_by_base and ob.is_dir():
                    _prune_stale_projected_dirs(ob, set())

    index_bytes = "".join(json.dumps(e, sort_keys=True) + "\n" for e in index_entries).encode("utf-8")
    _write_readonly_file(index_path, index_bytes, boundary=root_dir)
    other_dir_counts = (
        {
            other_rid: len(keep_by_base.get(runs_dir / other_rid / "objects", set()))
            for other_rid in (wm["runs"][1:] if not blind else ())
            if (runs_dir / other_rid / "objects") in keep_by_base
        }
        if not blind
        else {}
    )
    if had_read_error:
        # Never commit a cache watermark for an incomplete projection so subsequent refresh recovers missing items!
        try:
            state_path.unlink(missing_ok=True)
        except OSError:
            pass
    else:
        state_doc = {
            "complete": True,
            "layout_version": _PROJECTION_LAYOUT_VERSION,
            "watermark": wm,
            "projected_count": projected_count,
            "own_dir_count": len(keep_by_base.get(objects_dir, set())),
            "other_dir_counts": other_dir_counts,
            "expected_files": expected_files,
            "index_sha256": hashlib.sha256(index_bytes).hexdigest(),
        }
        _write_readonly_file(state_path, (json.dumps(state_doc, sort_keys=True) + "\n").encode("utf-8"), boundary=root_dir)
    return {
        "root_dir": str(root_dir),
        "work_dir": str(work_dir),
        "objects_dir": str(objects_dir),
        "runs_dir": None if blind else str(runs_dir),
        "index_path": str(index_path),
        "projected_count": projected_count,
        "prior_run_counts": other_dir_counts,
        "blind": blind,
        "skipped_unchanged": False,
        "complete": not had_read_error,
    }


_INTERNAL_SAMPLE_KINDS = frozenset({
    "research_decision",
    "research_brief",
    "module_report_bundle",
    "counterevidence_flag",
    "input_manifest",
    "v62_public_method_spec",
    "workspace_step",
    "run_input",
})


def _select_representative_sample(objects: Sequence[Mapping[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Select a diverse, content-deduplicated sample favoring primary scientific data/outputs over internal JSONs.

    Preserves distinct contents that share a filename (deduplicates only exact `(name, sha256)` pairs),
    diversifies round-robin across `(origin, kind)` buckets, and uses zero domain-specific heuristics.
    """
    if limit <= 0 or not objects:
        return []
    deduped: list[Mapping[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for obj in objects:
        pair = (str(obj.get("name") or ""), str(obj.get("sha256") or obj.get("artifact_ref") or ""))
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)
        deduped.append(obj)

    def _tier(obj: Mapping[str, Any]) -> int:
        kind = str(obj.get("kind") or "")
        origin = str(obj.get("origin") or "").upper()
        if kind in _INTERNAL_SAMPLE_KINDS:
            return 1 if kind in ("research_decision", "module_report_bundle", "counterevidence_flag") else 2
        if origin in ("INGEST", "ACQUISITION", "JOB_OUTPUT", "HOST_PUT") or kind in ("fetched_material", "workspace_output", "derived_transform"):
            return 0
        return 1

    chosen: list[Mapping[str, Any]] = []
    for tier in (0, 1, 2):
        if len(chosen) >= limit:
            break
        buckets: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
        for obj in deduped:
            if _tier(obj) != tier:
                continue
            bkey = (str(obj.get("origin") or "").upper(), str(obj.get("kind") or ""))
            buckets.setdefault(bkey, []).append(obj)
        keys = list(buckets.keys())
        idx = 0
        while keys and len(chosen) < limit:
            next_keys: list[tuple[str, str]] = []
            for k in keys:
                if len(chosen) >= limit:
                    break
                if idx < len(buckets[k]):
                    chosen.append(buckets[k][idx])
                    if idx + 1 < len(buckets[k]):
                        next_keys.append(k)
            keys = next_keys
            idx += 1

    return [
        {
            "artifact_ref": o["artifact_ref"],
            "name": o["name"],
            "kind": o["kind"],
            **({"origin": o["origin"]} if o.get("origin") else {}),
            **({"object_type": o["object_type"]} if o.get("object_type") else {}),
        }
        for o in chosen[:limit]
    ]


def workstation_brief_summary(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    ws_dir: Path,
    blind: bool = False,
    own_objects: Sequence[Mapping[str, Any]] | None = None,
    sample_limit: int = 8,
) -> dict[str, Any] | None:
    """Single shared workstation summary for Lead & non-blind module briefs (exposes cross-run `prior_runs` via unified `index.jsonl`)."""
    if blind:
        return None
    own_list = list(own_objects) if own_objects is not None else shared_run_objects(conn, run_id, include_retracted=False)
    index_str = str(ws_dir / "index.jsonl")
    runs_dir = ws_dir / "runs"
    prior_runs: list[dict[str, Any]] = []
    for other_rid in project_run_ids(conn, run_id)[1:]:
        other_objs = shared_run_objects(conn, other_rid, include_retracted=False)
        if not other_objs:
            continue
        prior_runs.append({
            "run_id": other_rid,
            "object_count": len(other_objs),
            "objects_dir": str(runs_dir / other_rid / "objects"),
            "index_path": index_str,
            "sample_objects": _select_representative_sample(other_objs, sample_limit),
        })
    return {
        "root_dir": str(ws_dir),
        "work_dir": str(ws_dir / "work"),
        "objects_dir": str(ws_dir / "objects"),
        "runs_dir": str(runs_dir),
        "index_path": index_str,
        "shared_object_count": len(own_list),
        **({"prior_runs": prior_runs} if prior_runs else {}),
    }


def _ensure_within(path: Path, root: Path, *, label: str = "work_root") -> Path:
    resolved_root = root.resolve()
    # Reject any symlink segment inside root before resolving!
    try:
        rel_raw = path.relative_to(root)
    except ValueError:
        try:
            rel_raw = path.relative_to(resolved_root)
        except ValueError:
            rel_raw = None
    if rel_raw is not None:
        cur = resolved_root
        for part in rel_raw.parts:
            cur = cur / part
            if cur.is_symlink():
                raise ScopeDenied(
                    f"Symlink component escapes or violates authorized {label}",
                    details={"reason": "artifact_not_authorized"},
                )
    resolved = path.resolve()
    if resolved != resolved_root and resolved_root not in resolved.parents:
        raise ScopeDenied(
            f"Path escapes authorized {label}",
            details={"reason": "artifact_not_authorized", "path": str(path)},
        )
    if path.is_symlink():
        raise ScopeDenied(
            f"Symlink target rejected inside authorized {label}",
            details={"reason": "artifact_not_authorized"},
        )
    return resolved


def seal_file(
    conn: sqlite3.Connection,
    run_id: str,
    path: Path,
    *,
    actor: str,
    work_root: Path | None = None,
    rel_name: str | None = None,
    kind: str = "workspace_output",
    media_type: str | None = None,
    object_type: str | None = None,
    origin: str = "HOST_PUT",
    provenance: dict[str, Any] | None = None,
    evidence_origin: Mapping[str, Any] | None = None,
    edges: Sequence[dict[str, Any]] = (),
    instance_key: str | None = None,
) -> PublishedArtifact:
    """Atomically snapshot a workspace file into immutable ArtifactService + workspace_edges.

    Uses a unique per-instance namespace (`{run_id}/workspace/{instance_id}`) by default so two
    independent acquisitions of identical bytes keep distinct `artifact_ref` instances and
    independent retraction semantics.
    """
    if work_root is not None:
        resolved = _ensure_within(path, work_root, label="work_dir")
        if resolved.is_symlink() or not resolved.is_file():
            raise SchemaInvalid(f"Workspace path is not a regular file: {path}")
        try:
            fd = _open_confined_nofollow(work_root, resolved, os.O_RDONLY)
        except OSError as exc:
            raise ScopeDenied(
                f"Confined symlink-safe open rejected for {path}: {exc}",
                details={"reason": "artifact_not_authorized"},
            ) from exc
    else:
        resolved = path.resolve()
        if resolved.is_symlink() or not resolved.is_file():
            raise SchemaInvalid(f"Workspace path is not a regular file: {path}")
        fd = os.open(str(resolved), os.O_RDONLY | os.O_NOFOLLOW)
    try:
        with os.fdopen(fd, "rb") as fh:
            data = fh.read()
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    mt = media_type or mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
    prov = dict(provenance or {})
    if object_type is not None:
        capability_contract.validate_object_type(object_type, where="object_type")
        prov["object_type"] = object_type
    prov.setdefault("source_rel_path", str(resolved.relative_to(work_root.resolve())) if work_root is not None else resolved.name)
    safe_rel = rel_name or _safe_filename(resolved.name)
    inst_seg = instance_key or uuid.uuid4().hex[:12]
    ns = f"{run_id}/workspace/{inst_seg}"
    if evidence_origin is not None:
        eff_ev_origin: dict[str, Any] = dict(evidence_origin)
    elif isinstance(prov.get("fetch"), Mapping) and prov["fetch"].get("provenance_level") == "recorded_fetch":
        fmeta = prov["fetch"]
        eff_ev_origin = {
            "kind": "PRIMARY_ACQUIRED",
            "history_complete": True,
            "acquisition_kind": "recorded_fetch",
            "original_url": fmeta.get("original_url"),
            "final_url": fmeta.get("final_url"),
            "proxy_used": bool(fmeta.get("proxy_used")),
        }
    else:
        parent_refs = sorted({
            str(e["src_ref"]) for e in (edges or ())
            if isinstance(e, Mapping) and isinstance(e.get("src_ref"), str) and e["src_ref"]
        })
        eff_ev_origin = {
            "kind": "RECORDED_WORKSTATION_EXEC",
            "parents": parent_refs,
            "provenance_level": str(prov.get("provenance_level") or "recorded_exec"),
            **({"command_sha256": prov["command_sha256"]} if prov.get("command_sha256") else {}),
            **({"exit_code": prov["exit_code"]} if "exit_code" in prov else {}),
            **({"isolation_mode": prov["isolation_mode"]} if prov.get("isolation_mode") else {}),
            "history_complete": False,
        }
    svc = ArtifactService(conn)
    if conn.in_transaction:
        art = svc.publish_bytes(
            namespace=ns,
            rel_path=safe_rel,
            kind=kind,
            media_type=mt,
            data=data,
            run_id=run_id,
            actor=actor,
            origin=origin,
            provenance=prov,
            evidence_origin=eff_ev_origin,
        )
        record_edges(conn, dst_run=run_id, dst_ref=art.artifact_ref, edges=edges)
        return art
    with store.transaction(conn, transaction_owner="Workspace", operation="seal_file", run_id=run_id):
        art = svc.publish_bytes(
            namespace=ns,
            rel_path=safe_rel,
            kind=kind,
            media_type=mt,
            data=data,
            run_id=run_id,
            actor=actor,
            origin=origin,
            provenance=prov,
            evidence_origin=eff_ev_origin,
        )
        record_edges(conn, dst_run=run_id, dst_ref=art.artifact_ref, edges=edges)
    return art


def import_cross_run_ref(
    conn: sqlite3.Connection,
    target_run_id: str,
    src_run_id: str,
    src_ref: str,
    *,
    actor: str,
    blind: bool = False,
) -> str:
    """Import an authorized same-project artifact from `src_run_id` into `target_run_id` idempotently."""
    from . import v62_sources

    if blind:
        raise ScopeDenied(
            "Blind seat cannot import artifacts from another Run",
            details={"reason": "blind_isolation_violation"},
        )
    allowed_runs = set(project_run_ids(conn, target_run_id))
    if src_run_id not in allowed_runs:
        raise ScopeDenied(
            f"Source run {src_run_id!r} is outside the current project scope",
            details={"reason": "artifact_not_authorized"},
        )
    src_row = is_shareable_scientific_artifact(
        conn,
        target_run_id,
        src_ref,
        src_run_id=src_run_id,
        include_retracted=False,
    )
    if src_row is None:
        if v62_sources.instance_retracted(conn, src_run_id, src_ref, scope="run"):
            raise ScopeDenied(
                f"Source artifact {src_ref} from run {src_run_id} is retracted",
                details={"reason": "source_retracted", "artifact_ref": src_ref},
            )
        raise ScopeDenied(
            f"Artifact {src_ref} is not a published scientific object in run {src_run_id}",
            details={"reason": "artifact_not_authorized"},
        )
    if src_run_id == target_run_id:
        return src_ref
    if _table_exists(conn, "workspace_edges"):
        existing = conn.execute(
            """SELECT dst_ref FROM workspace_edges
               WHERE dst_run=? AND relation='cross_run_import' AND src_run=? AND src_ref=?
               LIMIT 1""",
            (target_run_id, src_run_id, src_ref),
        ).fetchone()
        if existing is not None:
            return str(existing["dst_ref"])

    svc = ArtifactService(conn)
    raw = svc.read_bytes(src_ref, expected_sha256=src_row["sha256"])
    try:
        src_prov = json.loads(src_row["provenance_json"] or "{}")
    except Exception:
        src_prov = {}
    new_prov: dict[str, Any] = {
        "imported_from_run": src_run_id,
        "imported_from_ref": src_ref,
        "imported_from_sha256": src_row["sha256"],
    }
    if isinstance(src_prov, dict):
        if isinstance(src_prov.get("object_type"), str) and capability_contract.OBJECT_TYPE_RE.fullmatch(src_prov["object_type"]):
            new_prov["object_type"] = src_prov["object_type"]
        if isinstance(src_prov.get("semantic_key"), str):
            new_prov["semantic_key"] = src_prov["semantic_key"]
        if isinstance(src_prov.get("fetch"), dict):
            new_prov["fetch"] = src_prov["fetch"]
    safe_name = _safe_filename(src_row["rel_path"] or f"{src_ref}.bin")
    import_ns = f"{target_run_id}/imported/{src_run_id}/{src_ref}"
    edges = [{"relation": "cross_run_import", "src_run": src_run_id, "src_ref": src_ref, "src_sha": src_row["sha256"]}]
    import_origin = {
        "kind": "DERIVED_SAME_SOURCE",
        "parents": [src_ref],
        "activity_id": f"cross_run_import:{src_run_id}:{src_ref}",
    }
    if conn.in_transaction:
        art = svc.publish_bytes(
            namespace=import_ns,
            rel_path=safe_name,
            kind=src_row["kind"],
            media_type=src_row["media_type"],
            data=raw,
            run_id=target_run_id,
            actor=actor,
            origin="BACKEND",
            provenance=new_prov,
            evidence_origin=import_origin,
        )
        record_edges(conn, dst_run=target_run_id, dst_ref=art.artifact_ref, edges=edges)
        return art.artifact_ref
    with store.transaction(conn, transaction_owner="Workspace", operation="import_cross_run_ref", run_id=target_run_id):
        art = svc.publish_bytes(
            namespace=import_ns,
            rel_path=safe_name,
            kind=src_row["kind"],
            media_type=src_row["media_type"],
            data=raw,
            run_id=target_run_id,
            actor=actor,
            origin="BACKEND",
            provenance=new_prov,
            evidence_origin=import_origin,
        )
        record_edges(conn, dst_run=target_run_id, dst_ref=art.artifact_ref, edges=edges)
    return art.artifact_ref


def resolve_ref_or_path(
    conn: sqlite3.Connection,
    run_id: str,
    ref_or_path: str,
    *,
    actor: str,
    root_dir: Path | None = None,
    blind: bool = False,
    blind_refs: Sequence[str] = (),
    allowed_private_branch: str | None = None,
    authorized_refs: Sequence[str] = (),
) -> tuple[str, dict[str, Any]]:
    """Resolve an artifact ref, projected `objects/` or `runs/` path, or `work/` file into a sealed local `artifact_ref`."""
    from . import v62_sources

    if not isinstance(ref_or_path, str) or not ref_or_path.strip():
        raise SchemaInvalid("Input reference or workspace path must be a nonempty string")
    raw = ref_or_path.strip()

    # 1. Explicit cross-run notation "<src_run_id>:<src_ref>" (same-run routes through unified local auth)
    if ":" in raw and not raw.startswith("/") and not raw.startswith("gxa_"):
        left, right = raw.split(":", 1)
        if right.startswith("gxa_") and left:
            if left == run_id:
                return resolve_ref_or_path(
                    conn,
                    run_id,
                    right,
                    actor=actor,
                    root_dir=root_dir,
                    blind=blind,
                    blind_refs=blind_refs,
                    allowed_private_branch=allowed_private_branch,
                    authorized_refs=authorized_refs,
                )
            local_ref = import_cross_run_ref(conn, run_id, left, right, actor=actor, blind=blind)
            return local_ref, {"resolution": "cross_run_ref", "src_run": left, "src_ref": right}

    # 2. Direct local artifact_ref — uses the same unified visibility predicate as shared views & gx_read_artifact.
    if raw.startswith("gxa_") and "/" not in raw:
        if blind and raw not in set(blind_refs):
            raise ScopeDenied(
                f"Artifact {raw} is outside this blind seat's authorized refs",
                details={"reason": "blind_isolation_violation", "artifact_ref": raw},
            )
        if v62_sources.instance_retracted(conn, run_id, raw, scope="run"):
            raise ScopeDenied(
                f"Artifact {raw} is retracted",
                details={"reason": "source_retracted", "artifact_ref": raw},
            )
        if _is_proof_only_receipt_ref(conn, run_id, raw):
            raise ScopeDenied(
                f"Artifact {raw} is a proof-only verification receipt",
                details={"reason": "proof_only_receipt", "artifact_ref": raw},
            )
        if blind:
            cand_row = conn.execute(
                "SELECT artifact_ref, sha256, kind, provenance_json FROM artifacts WHERE run_id=? AND artifact_ref=? AND published=1",
                (run_id, raw),
            ).fetchone()
            if cand_row is not None and str(cand_row["kind"] or "") == "sci_verification_receipt":
                raise ScopeDenied(
                    f"Artifact {raw} is a proof-only verification receipt",
                    details={"reason": "proof_only_receipt", "artifact_ref": raw},
                )
            pb = _private_branch_of(cand_row) if cand_row is not None else None
            row = cand_row if (cand_row is not None and (not pb or pb == allowed_private_branch)) else None
        else:
            row = is_shareable_scientific_artifact(
                conn,
                run_id,
                raw,
                src_run_id=run_id,
                allowed_private_branch=allowed_private_branch,
                include_retracted=False,
            )
            if row is None and authorized_refs and raw in set(authorized_refs):
                cand_row = conn.execute(
                    "SELECT artifact_ref, sha256, kind, provenance_json FROM artifacts WHERE run_id=? AND artifact_ref=? AND published=1",
                    (run_id, raw),
                ).fetchone()
                if cand_row is not None and str(cand_row["kind"] or "") == "sci_verification_receipt":
                    raise ScopeDenied(
                        f"Artifact {raw} is a proof-only verification receipt",
                        details={"reason": "proof_only_receipt", "artifact_ref": raw},
                    )
                pb = _private_branch_of(cand_row) if cand_row is not None else None
                if cand_row is not None and (not pb or pb == allowed_private_branch):
                    row = cand_row
        if row is None:
            raise ScopeDenied(
                f"Artifact {raw} is not authorized in run {run_id}",
                details={"reason": "artifact_not_authorized", "artifact_ref": raw},
            )
        return raw, {"resolution": "local_ref", "sha256": row["sha256"]}

    if root_dir is None:
        raise SchemaInvalid(f"Cannot resolve relative/file path {raw!r} without an active workspace root")

    cand = Path(raw)
    if not cand.is_absolute():
        # Allow paths relative to either root_dir (e.g. "work/out/x.json", "objects/gxa_.../x")
        # or root_dir/work (e.g. "out/x.json", "raw/x.pdb").
        if (root_dir / cand).exists():
            cand = root_dir / cand
        else:
            cand = root_dir / "work" / cand

    resolved_root = root_dir.resolve()
    resolved = _ensure_within(cand, resolved_root, label="workspace")
    rel = resolved.relative_to(resolved_root)
    parts = rel.parts

    # 3. Projected local object: objects/<ref>/<name>
    if len(parts) >= 2 and parts[0] == "objects" and parts[1].startswith("gxa_"):
        ref = parts[1]
        return resolve_ref_or_path(
            conn,
            run_id,
            ref,
            actor=actor,
            root_dir=root_dir,
            blind=blind,
            blind_refs=blind_refs,
            allowed_private_branch=allowed_private_branch,
            authorized_refs=authorized_refs,
        )

    # 4. Projected cross-run object: runs/<src_run_id>/objects/<src_ref>/<name> (same-run routes through unified local auth)
    if len(parts) >= 4 and parts[0] == "runs" and parts[2] == "objects" and parts[3].startswith("gxa_"):
        src_rid, src_ref = parts[1], parts[3]
        if src_rid == run_id:
            return resolve_ref_or_path(
                conn,
                run_id,
                src_ref,
                actor=actor,
                root_dir=root_dir,
                blind=blind,
                blind_refs=blind_refs,
                allowed_private_branch=allowed_private_branch,
                authorized_refs=authorized_refs,
            )
        local_ref = import_cross_run_ref(conn, run_id, src_rid, src_ref, actor=actor, blind=blind)
        return local_ref, {"resolution": "cross_run_path", "src_run": src_rid, "src_ref": src_ref}

    # 5. Writable workspace file inside work/ -> snapshot immediately into immutable ArtifactService!
    if parts and parts[0] == "work":
        art = seal_file(
            conn,
            run_id,
            resolved,
            actor=actor,
            work_root=root_dir / "work",
            kind="workspace_output",
            origin="HOST_PUT",
        )
        return art.artifact_ref, {"resolution": "sealed_work_file", "sha256": art.sha256, "path": str(resolved)}

    raise ScopeDenied(
        f"Path {raw!r} is outside recognized workspace directories (work/, objects/, runs/)",
        details={"reason": "artifact_not_authorized"},
    )
