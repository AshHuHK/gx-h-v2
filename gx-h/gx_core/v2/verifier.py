"""Read-only, out-of-lock plugin verifier execution for GX v2 (zero p0 fallback)."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import importlib
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any, Mapping
from urllib.parse import quote

from ..errors import ArtifactHashMismatch, ArtifactNotFound, ContentHashMismatch, EvaluatorInvalid, ScopeDenied
from ..plugins.catalog import Catalog, Key
from ..plugins.imports import VerifiedImports, compile_package, namespace_for
from .artifacts import ArtifactStore
from .store import strict_json_loads

VALID_VERDICTS = frozenset({"VERIFIED", "CONTRADICTED", "UNASSESSED"})
_HEX64 = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class VerifierContribution:
    verifier_id: str
    operator_version: str
    evaluate: Callable[..., Any]


class _VerifierRegistrar:
    def __init__(self) -> None:
        self.items: dict[str, VerifierContribution] = {}

    def register(self, verifier_id: str, *, operator_version: str, evaluate: Callable[..., Any]) -> None:
        if not isinstance(verifier_id, str) or not verifier_id.strip() or not callable(evaluate):
            raise EvaluatorInvalid(f"invalid verifier registration for {verifier_id!r}")
        if verifier_id in self.items:
            raise EvaluatorInvalid(f"duplicate verifier registration {verifier_id!r}")
        self.items[verifier_id] = VerifierContribution(verifier_id, str(operator_version), evaluate)


class _EvaluatorRegContext:
    """Minimal registration context for evaluator plugins (avoids author_api -> p0 closure)."""

    def __init__(self, files: Mapping[str, bytes]) -> None:
        self._files = files
        self.verifiers = _VerifierRegistrar()

    def read_file(self, path: str) -> bytes:
        return self._files[path]


class ReadOnlyVerifierContext:
    """Engine-enforced read-only artifact view (SQLite mode=ro URI; holds ZERO writable store)."""

    __slots__ = ("_db_uri", "_blobs_dir", "_run_id", "_writable")

    def __init__(self, artifacts: ArtifactStore, run_id: str) -> None:
        self._db_uri = f"file:{quote(str(artifacts.store.path.resolve()), safe='/')}?mode=ro"
        self._blobs_dir = artifacts.blobs_dir.resolve()
        self._run_id = str(run_id)
        self._writable = False

    def _query_row(self, ref: str) -> dict[str, Any]:
        conn = sqlite3.connect(self._db_uri, uri=True, timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT * FROM artifacts WHERE ref=?", (ref,)).fetchone()
        finally:
            conn.close()
        if row is None:
            raise ArtifactNotFound(f"unknown artifact ref: {ref}", details={"ref": ref})
        if row["run_id"] != self._run_id:
            raise ScopeDenied(f"artifact {ref} belongs to run {row['run_id']}, not {self._run_id}")
        return {
            "ref": row["ref"], "run_id": row["run_id"], "sha256": row["sha256"],
            "bytes": int(row["bytes"]), "media_type": row["media_type"],
            "object_type": row["object_type"], "schema_ref": row["schema_ref"], "origin_ref": row["origin_ref"],
        }

    def describe(self, ref: str) -> dict[str, Any]:
        return self._query_row(ref)

    def read_bytes(self, ref: str) -> bytes:
        meta = self._query_row(ref)
        path = self._blobs_dir / meta["sha256"][:2] / meta["sha256"]
        if not path.is_file():
            raise ArtifactNotFound(f"missing blob for artifact {ref}")
        data = path.read_bytes()
        if len(data) != meta["bytes"] or hashlib.sha256(data).hexdigest() != meta["sha256"]:
            raise ArtifactHashMismatch(f"artifact {ref} failed integrity check")
        return data

    def read_json(self, ref: str) -> Any:
        return strict_json_loads(self.read_bytes(ref))


@dataclass(frozen=True)
class LoadedVerifier:
    verifier_id: str
    package_id: str
    package_version: str
    package_sha: str
    contribution: VerifierContribution


class VerifierRegistry:
    """Digest-verified evaluator loader using `plugins/catalog.py` + `plugins/imports.py`."""

    def __init__(self, catalog: Catalog | None = None) -> None:
        self.catalog = catalog or Catalog.current()
        self._finder = VerifiedImports()
        self._cache: dict[tuple[str, str | None], LoadedVerifier] = {}

    def _find_package_key(self, verifier_id: str, expected_digest: str | None) -> Key:
        matches: list[Key] = []
        for key in self.catalog.keys():
            try:
                pkg = self.catalog.verified(key)
            except Exception:
                continue
            if pkg.manifest.kind != "evaluator":
                continue
            if any(ext.contract == "verifier" and ext.id == verifier_id for ext in pkg.manifest.extensions):
                if expected_digest is None or pkg.pin.digest == expected_digest:
                    matches.append(key)
        if len(matches) != 1:
            raise EvaluatorInvalid(f"expected unique verified evaluator for {verifier_id!r}, found {len(matches)}")
        return matches[0]

    def load(self, verifier_id: str, *, expected_digest: str | None = None) -> LoadedVerifier:
        cache_key = (verifier_id, expected_digest)
        if cache_key in self._cache:
            return self._cache[cache_key]
        pkg = self.catalog.verified(self._find_package_key(verifier_id, expected_digest))
        if expected_digest is not None and pkg.pin.digest != expected_digest:
            raise ContentHashMismatch(f"verifier digest mismatch for {pkg.pin.id}@{pkg.pin.version}")
        if not pkg.manifest.entrypoint or ":" not in pkg.manifest.entrypoint:
            raise EvaluatorInvalid(f"invalid verifier entrypoint in {pkg.pin.id}@{pkg.pin.version}")
        ns = namespace_for(pkg.pin.id, pkg.pin.version, pkg.pin.digest)
        self._finder.namespaces[ns] = compile_package(pkg)
        if self._finder not in sys.meta_path:
            sys.meta_path.insert(0, self._finder)
        mod_name, attr_name = pkg.manifest.entrypoint.split(":", 1)
        reg_ctx = _EvaluatorRegContext(files=pkg.files)
        getattr(importlib.import_module(f"{ns}.{mod_name}"), attr_name)(reg_ctx)
        contrib = reg_ctx.verifiers.items.get(verifier_id)
        if contrib is None:
            raise EvaluatorInvalid(f"evaluator {pkg.pin.id}@{pkg.pin.version} did not register {verifier_id!r}")
        loaded = LoadedVerifier(verifier_id, pkg.pin.id, pkg.pin.version, pkg.pin.digest, contrib)
        self._cache[cache_key] = loaded
        return loaded


def _fallback_receipt(
    run_id: str, job_id: str, capability: str, staged_files: Mapping[str, tuple[Path, str]],
    *, reason: str, verdict: str = "UNASSESSED", error: str | None = None,
    verifier_id: str | None = None, package_sha: str | None = None,
) -> dict[str, Any]:
    receipt: dict[str, Any] = {
        "schema": "gx.sci_verification_receipt/1", "job_id": job_id, "run_id": run_id,
        "capability": capability, "verifier_id": verifier_id, "verifier_package_sha": package_sha,
        "overall_scientific_verdict": verdict, "reason": reason,
        "published_outputs": [{"output_name": k, "sha256": sha} for k, (_, sha) in sorted(staged_files.items())],
    }
    if error is not None:
        receipt["error"] = error
    return receipt


def _receipt_matches_binding(
    result: Mapping[str, Any], *, run_id: str, job_id: str, capability: str,
    staged_files: Mapping[str, tuple[Path, str]],
) -> bool:
    if result.get("job_id") != job_id or result.get("run_id") != run_id or result.get("capability") != capability:
        return False
    expected = {name: sha for name, (_, sha) in staged_files.items()}
    pub = result.get("published_outputs")
    if pub is None:
        return not expected
    if not isinstance(pub, list):
        return False
    reported: dict[str, str] = {}
    for row in pub:
        if not isinstance(row, Mapping) or not isinstance(row.get("output_name"), str) or not isinstance(row.get("sha256"), str):
            return False
        name = row["output_name"]
        if name in reported:
            return False  # Reject duplicate/conflicting output rows.
        reported[name] = row["sha256"]
    if reported != expected:
        return False
    elig = result.get("consumption_eligibility")
    if isinstance(elig, list):
        for row in elig:
            if isinstance(row, Mapping):
                oname, osha = row.get("output_name"), row.get("structure_sha256")
                if isinstance(oname, str) and oname in expected and isinstance(osha, str) and osha != expected[oname]:
                    return False
    return True


def assess(
    admission: Mapping[str, Any],
    staged_files: Mapping[str, tuple[Path, str]],
    ctx: ReadOnlyVerifierContext,
    *,
    registry: VerifierRegistry | None = None,
) -> dict[str, Any]:
    """Run declared independent verifier out-of-lock; missing pin/mismatch/error -> UNASSESSED."""
    run_id = str(admission.get("run_id") or "")
    job_id = str(admission.get("job_id") or "")
    capability = str(admission.get("capability_version") or admission.get("capability") or "")
    vspec = admission.get("verifier")
    if not vspec:
        return _fallback_receipt(run_id, job_id, capability, staged_files, verdict="NOT_REQUIRED", reason="no_verifier_declared")
    if not isinstance(vspec, Mapping) or not isinstance(vspec.get("id"), str) or not vspec["id"].strip():
        return _fallback_receipt(run_id, job_id, capability, staged_files, reason="invalid_verifier_declaration")
    vid = str(vspec["id"])
    raw_digest = vspec.get("digest")
    if not isinstance(raw_digest, str) or not _HEX64.fullmatch(raw_digest):
        return _fallback_receipt(run_id, job_id, capability, staged_files, verifier_id=vid, reason="missing_verifier_digest_pin")
    if registry is None:
        return _fallback_receipt(run_id, job_id, capability, staged_files, verifier_id=vid, reason="verifier_registry_unavailable")
    try:
        loaded = registry.load(vid, expected_digest=raw_digest)
    except Exception as exc:
        return _fallback_receipt(run_id, job_id, capability, staged_files, verifier_id=vid, reason="verifier_load_or_pin_failed", error=str(exc))
    try:
        result = loaded.contribution.evaluate(
            run_id=run_id, job_id=job_id, capability=capability,
            staged_files=dict(staged_files), admission=admission, ctx=ctx,
        )
    except Exception as exc:
        return _fallback_receipt(
            run_id, job_id, capability, staged_files, verifier_id=vid, package_sha=loaded.package_sha,
            reason="verifier_execution_error", error=f"{type(exc).__name__}: {exc}",
        )
    if not isinstance(result, Mapping) or result.get("overall_scientific_verdict") not in VALID_VERDICTS:
        return _fallback_receipt(
            run_id, job_id, capability, staged_files, verifier_id=vid, package_sha=loaded.package_sha,
            reason="invalid_verifier_receipt",
        )
    if not _receipt_matches_binding(result, run_id=run_id, job_id=job_id, capability=capability, staged_files=staged_files):
        return _fallback_receipt(
            run_id, job_id, capability, staged_files, verifier_id=vid, package_sha=loaded.package_sha,
            reason="verifier_receipt_binding_mismatch",
        )
    receipt = dict(result)
    receipt.setdefault("verifier_id", vid)
    receipt.setdefault("verifier_package_sha", loaded.package_sha)
    return receipt


__all__ = ["LoadedVerifier", "ReadOnlyVerifierContext", "VALID_VERDICTS", "VerifierContribution", "VerifierRegistry", "assess"]
