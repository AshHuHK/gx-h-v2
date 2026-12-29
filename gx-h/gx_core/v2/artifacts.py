"""Domain-free content-addressed artifact store and input/output staging for GX v2."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import os
from pathlib import Path
import re
import secrets
import stat
from typing import Any, Mapping, Sequence

from ..domain import ids
from ..errors import ArtifactHashMismatch, ArtifactNotFound, PathTraversalDenied, SchemaInvalid, ScopeDenied
from .store import Store, strict_json_dumps, strict_json_loads

_SAFE_SEGMENT = re.compile(r"[^A-Za-z0-9._-]+")
_CHUNK_BYTES = 1 << 20


@dataclass(frozen=True)
class ArtifactRef:
    ref: str
    run_id: str
    sha256: str
    bytes: int
    media_type: str
    object_type: str | None
    schema_ref: str | None
    origin_ref: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class NamedInputEdge:
    role: str
    ref: str
    output: str | None = None
    seq: int = 0
    origin: str = "explicit"
    source_ref: str | None = None


@dataclass(frozen=True)
class PreparedBlob:
    sha256: str
    bytes: int
    blob_path: Path


def fsync_dir(path: Path) -> None:
    fd = os.open(str(path), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _safe_name(value: str, fallback: str = "item") -> str:
    return _SAFE_SEGMENT.sub("_", value.strip()).strip("._")[:96] or fallback


def _file_sha_and_size(path: Path) -> tuple[str, int]:
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        raise SchemaInvalid(f"non-regular file rejected: {path}")
    h, total = hashlib.sha256(), 0
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_BYTES):
            h.update(chunk)
            total += len(chunk)
    return h.hexdigest(), total


def inventory_dir(root: Path) -> dict[str, dict[str, Any]]:
    """Scan all regular files under root and return `{rel_posix: {bytes, sha256}}`."""
    root = Path(root)
    if not root.is_dir():
        return {}
    out: dict[str, dict[str, Any]] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        base = Path(dirpath)
        for d in dirnames:
            if os.path.islink(base / d):
                raise PathTraversalDenied(f"symlink directory forbidden in outputs: {d}")
        for name in filenames:
            full = base / name
            if os.path.islink(full):
                raise PathTraversalDenied(f"symlink file forbidden in outputs: {name}")
            sha, size = _file_sha_and_size(full)
            out[full.relative_to(root).as_posix()] = {"bytes": size, "sha256": sha}
    return out


class ArtifactStore:
    """Immutable byte storage with per-instance provenance rows in `artifacts`."""

    def __init__(self, store: Store, root_dir: Path | str) -> None:
        self.store = store
        self.root = Path(root_dir)
        self.blobs_dir = self.root / "blobs"
        self.staging_dir = self.root / "staging"
        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        self.staging_dir.mkdir(parents=True, exist_ok=True)

    def _blob_path(self, sha256: str) -> Path:
        return self.blobs_dir / sha256[:2] / sha256

    def _install_temp(self, tmp_path: Path, sha256: str, size: int) -> PreparedBlob:
        target = self._blob_path(sha256)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            actual_sha, actual_size = _file_sha_and_size(target)
            if actual_sha == sha256 and actual_size == size:
                tmp_path.unlink(missing_ok=True)
                return PreparedBlob(sha256=sha256, bytes=size, blob_path=target)
        os.replace(tmp_path, target)
        os.chmod(target, 0o444)
        fsync_dir(target.parent)
        return PreparedBlob(sha256=sha256, bytes=size, blob_path=target)

    def prepare_bytes(self, data: bytes | bytearray) -> PreparedBlob:
        raw = bytes(data)
        sha = hashlib.sha256(raw).hexdigest()
        tmp = self.staging_dir / f"tmp_{secrets.token_hex(12)}"
        try:
            with tmp.open("wb") as fh:
                fh.write(raw)
                fh.flush()
                os.fsync(fh.fileno())
            return self._install_temp(tmp, sha, len(raw))
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def prepare_file(self, src_path: Path | str) -> PreparedBlob:
        src = Path(src_path)
        if not stat.S_ISREG(os.lstat(src).st_mode):
            raise SchemaInvalid(f"artifact source must be a regular file: {src}")
        tmp = self.staging_dir / f"tmp_{secrets.token_hex(12)}"
        h, total = hashlib.sha256(), 0
        try:
            with src.open("rb") as rfh, tmp.open("wb") as wfh:
                while chunk := rfh.read(_CHUNK_BYTES):
                    h.update(chunk)
                    wfh.write(chunk)
                    total += len(chunk)
                wfh.flush()
                os.fsync(wfh.fileno())
            return self._install_temp(tmp, h.hexdigest(), total)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def register_prepared(
        self,
        run_id: str,
        prepared: PreparedBlob,
        *,
        media_type: str = "application/octet-stream",
        object_type: str | None = None,
        schema_ref: str | None = None,
        origin_ref: str = "host",
        ref: str | None = None,
    ) -> ArtifactRef:
        art_ref = ref or ids.new_id("artifact")
        with self.store.tx():
            self.store.conn.execute(
                "INSERT INTO artifacts(ref, run_id, sha256, bytes, media_type, object_type, schema_ref, origin_ref) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (art_ref, run_id, prepared.sha256, prepared.bytes, media_type, object_type, schema_ref, origin_ref),
            )
        return ArtifactRef(art_ref, run_id, prepared.sha256, prepared.bytes, media_type, object_type, schema_ref, origin_ref)

    def seal(
        self,
        run_id: str,
        content: bytes | bytearray | str | Path,
        *,
        media_type: str = "application/octet-stream",
        object_type: str | None = None,
        schema_ref: str | None = None,
        origin_ref: str = "host",
        ref: str | None = None,
    ) -> ArtifactRef:
        if isinstance(content, Path):
            prepared = self.prepare_file(content)
        elif isinstance(content, (bytes, bytearray)):
            prepared = self.prepare_bytes(content)
        elif isinstance(content, str):
            prepared = self.prepare_bytes(content.encode("utf-8"))
        else:
            raise SchemaInvalid(f"unsupported artifact content type {type(content).__name__}")
        return self.register_prepared(
            run_id, prepared, media_type=media_type, object_type=object_type,
            schema_ref=schema_ref, origin_ref=origin_ref, ref=ref,
        )

    def seal_json(
        self, run_id: str, obj: Any, *, media_type: str = "application/json",
        object_type: str | None = None, schema_ref: str | None = None, origin_ref: str = "host", ref: str | None = None,
    ) -> ArtifactRef:
        return self.seal(
            run_id, strict_json_dumps(obj).encode("utf-8"), media_type=media_type,
            object_type=object_type, schema_ref=schema_ref, origin_ref=origin_ref, ref=ref,
        )

    def describe(self, ref: str, *, run_id: str | None = None) -> ArtifactRef:
        row = self.store.conn.execute("SELECT * FROM artifacts WHERE ref=?", (ref,)).fetchone()
        if row is None:
            raise ArtifactNotFound(f"unknown artifact ref: {ref}", details={"ref": ref})
        if run_id is not None and row["run_id"] != run_id:
            raise ScopeDenied(f"artifact {ref} belongs to run {row['run_id']}, not {run_id}", details={"ref": ref})
        return ArtifactRef(
            row["ref"], row["run_id"], row["sha256"], int(row["bytes"]),
            row["media_type"], row["object_type"], row["schema_ref"], row["origin_ref"],
        )

    def verify(self, ref: str, *, run_id: str | None = None) -> ArtifactRef:
        art = self.describe(ref, run_id=run_id)
        path = self._blob_path(art.sha256)
        if not path.exists():
            raise ArtifactNotFound(f"missing blob for artifact {ref}", details={"ref": ref})
        actual_sha, actual_size = _file_sha_and_size(path)
        if actual_sha != art.sha256 or actual_size != art.bytes:
            raise ArtifactHashMismatch(
                f"artifact {ref} failed integrity check",
                details={"ref": ref, "expected_sha256": art.sha256, "actual_sha256": actual_sha},
            )
        return art

    def blob_path(self, ref: str, *, run_id: str | None = None) -> Path:
        return self._blob_path(self.verify(ref, run_id=run_id).sha256)

    def read_bytes(self, ref: str, *, run_id: str | None = None) -> bytes:
        return self.blob_path(ref, run_id=run_id).read_bytes()

    def read_json(self, ref: str, *, run_id: str | None = None) -> Any:
        return strict_json_loads(self.read_bytes(ref, run_id=run_id))

    def stage(self, edges: Sequence[NamedInputEdge], dest_dir: Path | str, *, run_id: str) -> list[dict[str, Any]]:
        """Verify and stage ordered named edges into dest_dir without slot collisions."""
        dest = Path(dest_dir)
        dest.mkdir(parents=True, exist_ok=True)
        seen_slots: set[tuple[str, int]] = set()
        staged: list[dict[str, Any]] = []
        for idx, edge in enumerate(edges):
            if not edge.role or not isinstance(edge.role, str):
                raise SchemaInvalid("edge.role must be a non-empty string")
            slot_key = (edge.role, int(edge.seq))
            if slot_key in seen_slots:
                raise SchemaInvalid(f"duplicate input slot {slot_key}")
            seen_slots.add(slot_key)
            art = self.verify(edge.ref, run_id=run_id)
            src = self._blob_path(art.sha256)
            out_leaf = _safe_name(edge.output, "input") if edge.output else f"{_safe_name(edge.role)}.bin"
            slot_dir = dest / f"{idx:03d}_{_safe_name(edge.role)}"
            slot_dir.mkdir(parents=True, exist_ok=True)
            target = slot_dir / out_leaf
            with src.open("rb") as rfh, target.open("wb") as wfh:
                while chunk := rfh.read(_CHUNK_BYTES):
                    wfh.write(chunk)
                wfh.flush()
                os.fsync(wfh.fileno())
            staged.append({
                "role": edge.role, "seq": int(edge.seq), "artifact_ref": art.ref, "sha256": art.sha256,
                "bytes": art.bytes, "output": edge.output, "origin": edge.origin, "source_ref": edge.source_ref,
                "object_type": art.object_type, "staged_path": str(target),
            })
        return staged

    def verify_staged_outputs(
        self, out_dir: Path | str, recorded_inventory: Mapping[str, Mapping[str, Any]]
    ) -> dict[str, tuple[Path, str]]:
        """Verify staged output directory matches runner's recorded inventory byte-for-byte."""
        out_root = Path(out_dir)
        actual = inventory_dir(out_root)
        expected_names, actual_names = set(recorded_inventory), set(actual)
        if actual_names != expected_names:
            raise ArtifactHashMismatch(
                "staged output inventory disagrees with runner outcome",
                details={"missing": sorted(expected_names - actual_names), "unexpected": sorted(actual_names - expected_names)},
            )
        verified: dict[str, tuple[Path, str]] = {}
        for rel in sorted(expected_names):
            exp, got = recorded_inventory[rel], actual[rel]
            if got["bytes"] != int(exp["bytes"]) or got["sha256"] != str(exp["sha256"]):
                raise ArtifactHashMismatch(f"staged output {rel!r} was modified after tool exit", details={"output": rel})
            verified[rel] = (out_root / rel, got["sha256"])
        return verified


__all__ = ["ArtifactRef", "ArtifactStore", "NamedInputEdge", "PreparedBlob", "fsync_dir", "inventory_dir"]
