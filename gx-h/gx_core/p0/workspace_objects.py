"""Shared Run & cross-Run object workspace projection, sealing, and resolution (Phase 24)."""
from __future__ import annotations

import hashlib
import json
import mimetypes
import os
from pathlib import Path
import re
import sqlite3
from typing import Any, Sequence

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


def is_blind_seat(
    *,
    scope: str | None = None,
    packet: dict[str, Any] | None = None,
    seat: dict[str, Any] | None = None,
    blind: bool | None = None,
) -> bool:
    """True when this seat requires strict physical blind/audit/holdout isolation."""
    if blind is True:
        return True
    if isinstance(seat, dict) and seat.get("seat_category") == "evidence_audit":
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


def _safe_filename(name: str, fallback: str = "data.bin") -> str:
    base = Path(str(name or "")).name
    cleaned = _SAFE_SEG_RE.sub("_", base).strip("._")
    if not cleaned:
        return fallback
    return cleaned[:120]


def _is_scientific_artifact_row(row: sqlite3.Row) -> bool:
    kind = str(row["kind"] or "")
    if not kind or kind in _CONTROL_KINDS:
        return False
    if kind.startswith(("p0_", "v6_", "internal_", "blind_")):
        return False
    return bool(row["published"])


def record_edges(
    conn: sqlite3.Connection,
    *,
    dst_run: str,
    dst_ref: str,
    edges: Sequence[dict[str, Any]],
) -> None:
    """Record provenance/lineage edges in `workspace_edges` (idempotent per ordinal)."""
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
        conn.execute(
            """INSERT OR IGNORE INTO workspace_edges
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

    sci_rows = [r for r in rows if _is_scientific_artifact_row(r)]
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


def _write_readonly_file(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        try:
            if target.stat().st_size == len(data) and hashlib.sha256(target.read_bytes()).hexdigest() == hashlib.sha256(data).hexdigest():
                os.chmod(target, 0o444)
                return
        except OSError:
            pass
        try:
            os.chmod(target, 0o600)
            target.unlink()
        except OSError:
            pass
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.chmod(tmp, 0o444)
    os.replace(tmp, target)


def project_workspace_views(
    conn: sqlite3.Connection,
    run_id: str,
    root_dir: Path,
    *,
    blind: bool = False,
    blind_refs: Sequence[str] = (),
) -> dict[str, Any]:
    """Materialize read-only `objects/`, `runs/` (if non-blind), and `index.jsonl` under `root_dir`."""
    work_dir = root_dir / "work"
    objects_dir = root_dir / "objects"
    runs_dir = root_dir / "runs"
    work_dir.mkdir(parents=True, exist_ok=True)
    for sub in ("src", "raw", "out", "flows"):
        (work_dir / sub).mkdir(parents=True, exist_ok=True)
    objects_dir.mkdir(parents=True, exist_ok=True)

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
        runs_dir.mkdir(parents=True, exist_ok=True)
        for other_rid in project_run_ids(conn, run_id)[1:]:
            other_items = shared_run_objects(conn, other_rid, include_retracted=False)
            if other_items:
                run_batches.append((other_rid, runs_dir / other_rid / "objects", other_items))

    projected_count = 0
    for src_rid, base_dir, items in run_batches:
        for item in items:
            ref = item["artifact_ref"]
            name = item["name"]
            obj_dir = base_dir / ref
            data_path = obj_dir / name
            try:
                raw = svc.read_bytes(ref, expected_sha256=item["sha256"])
            except Exception:
                continue
            _write_readonly_file(data_path, raw)
            meta = {k: v for k, v in item.items() if k != "rel_path"}
            meta["workspace_path"] = str(data_path)
            _write_readonly_file(obj_dir / "meta.json", (json.dumps(meta, indent=2, sort_keys=True) + "\n").encode("utf-8"))
            index_entries.append(meta)
            projected_count += 1

    index_path = root_dir / "index.jsonl"
    index_bytes = "".join(json.dumps(e, sort_keys=True) + "\n" for e in index_entries).encode("utf-8")
    _write_readonly_file(index_path, index_bytes)
    return {
        "root_dir": str(root_dir),
        "work_dir": str(work_dir),
        "objects_dir": str(objects_dir),
        "runs_dir": None if blind else str(runs_dir),
        "index_path": str(index_path),
        "projected_count": projected_count,
        "blind": blind,
    }


def _ensure_within(path: Path, root: Path, *, label: str = "work_root") -> Path:
    resolved_root = root.resolve()
    resolved = path.resolve()
    if resolved != resolved_root and resolved_root not in resolved.parents:
        raise ScopeDenied(
            f"Path escapes authorized {label}",
            details={"reason": "artifact_not_authorized", "path": str(path)},
        )
    if path.is_symlink():
        target = path.resolve()
        if target != resolved_root and resolved_root not in target.parents:
            raise ScopeDenied(
                f"Symlink target escapes authorized {label}",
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
    edges: Sequence[dict[str, Any]] = (),
) -> PublishedArtifact:
    """Atomically snapshot a workspace file into immutable ArtifactService + workspace_edges."""
    resolved = _ensure_within(path, work_root, label="work_dir") if work_root is not None else path.resolve()
    if not resolved.is_file():
        raise SchemaInvalid(f"Workspace path is not a regular file: {path}")
    data = resolved.read_bytes()
    mt = media_type or mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
    prov = dict(provenance or {})
    if object_type is not None:
        capability_contract.validate_object_type(object_type, where="object_type")
        prov["object_type"] = object_type
    prov.setdefault("source_rel_path", str(resolved.relative_to(work_root.resolve())) if work_root is not None else resolved.name)
    safe_rel = rel_name or _safe_filename(resolved.name)
    sha12 = hashlib.sha256(data).hexdigest()[:12]
    ns = f"{run_id}/workspace/{sha12}"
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
    if src_run_id == target_run_id:
        return src_ref
    allowed_runs = set(project_run_ids(conn, target_run_id))
    if src_run_id not in allowed_runs:
        raise ScopeDenied(
            f"Source run {src_run_id!r} is outside the current project scope",
            details={"reason": "artifact_not_authorized"},
        )
    if v62_sources.instance_retracted(conn, src_run_id, src_ref, scope="run"):
        raise ScopeDenied(
            f"Source artifact {src_ref} from run {src_run_id} is retracted",
            details={"reason": "source_retracted", "artifact_ref": src_ref},
        )
    src_row = conn.execute(
        """SELECT artifact_ref, kind, media_type, sha256, rel_path, provenance_json, published
           FROM artifacts WHERE run_id=? AND artifact_ref=? AND published=1""",
        (src_run_id, src_ref),
    ).fetchone()
    if src_row is None or not _is_scientific_artifact_row(src_row):
        raise ScopeDenied(
            f"Artifact {src_ref} is not a published scientific object in run {src_run_id}",
            details={"reason": "artifact_not_authorized"},
        )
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
    edges = [{"relation": "cross_run_import", "src_run": src_run_id, "src_ref": src_ref, "src_sha": src_row["sha256"]}]
    if conn.in_transaction:
        art = svc.publish_bytes(
            namespace=f"{target_run_id}/imported/{src_run_id}",
            rel_path=safe_name,
            kind=src_row["kind"],
            media_type=src_row["media_type"],
            data=raw,
            run_id=target_run_id,
            actor=actor,
            origin="BACKEND",
            provenance=new_prov,
        )
        record_edges(conn, dst_run=target_run_id, dst_ref=art.artifact_ref, edges=edges)
        return art.artifact_ref
    with store.transaction(conn, transaction_owner="Workspace", operation="import_cross_run_ref", run_id=target_run_id):
        art = svc.publish_bytes(
            namespace=f"{target_run_id}/imported/{src_run_id}",
            rel_path=safe_name,
            kind=src_row["kind"],
            media_type=src_row["media_type"],
            data=raw,
            run_id=target_run_id,
            actor=actor,
            origin="BACKEND",
            provenance=new_prov,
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
) -> tuple[str, dict[str, Any]]:
    """Resolve an artifact ref, projected `objects/` or `runs/` path, or `work/` file into a sealed local `artifact_ref`."""
    from . import v62_sources

    if not isinstance(ref_or_path, str) or not ref_or_path.strip():
        raise SchemaInvalid("Input reference or workspace path must be a nonempty string")
    raw = ref_or_path.strip()

    # 1. Explicit cross-run notation "<src_run_id>:<src_ref>"
    if ":" in raw and not raw.startswith("/") and not raw.startswith("gxa_"):
        left, right = raw.split(":", 1)
        if right.startswith("gxa_") and left:
            local_ref = import_cross_run_ref(conn, run_id, left, right, actor=actor, blind=blind)
            return local_ref, {"resolution": "cross_run_ref", "src_run": left, "src_ref": right}

    # 2. Direct local artifact_ref
    if raw.startswith("gxa_") and "/" not in raw:
        if blind and blind_refs and raw not in set(blind_refs):
            raise ScopeDenied(
                f"Artifact {raw} is outside this blind seat's authorized refs",
                details={"reason": "blind_isolation_violation", "artifact_ref": raw},
            )
        row = conn.execute(
            "SELECT artifact_ref, sha256, kind FROM artifacts WHERE run_id=? AND artifact_ref=? AND published=1",
            (run_id, raw),
        ).fetchone()
        if row is None:
            raise ScopeDenied(
                f"Artifact {raw} does not exist in run {run_id}",
                details={"reason": "artifact_not_authorized", "artifact_ref": raw},
            )
        if v62_sources.instance_retracted(conn, run_id, raw, scope="run"):
            raise ScopeDenied(
                f"Artifact {raw} is retracted",
                details={"reason": "source_retracted", "artifact_ref": raw},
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
            conn, run_id, ref, actor=actor, root_dir=root_dir, blind=blind, blind_refs=blind_refs,
        )

    # 4. Projected cross-run object: runs/<src_run_id>/objects/<src_ref>/<name>
    if len(parts) >= 4 and parts[0] == "runs" and parts[2] == "objects" and parts[3].startswith("gxa_"):
        src_rid, src_ref = parts[1], parts[3]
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
