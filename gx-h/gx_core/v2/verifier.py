"""Read-only, out-of-lock plugin verifier execution for GX v2 (zero p0 fallback)."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import importlib
from pathlib import Path
import sys
from typing import Any, Mapping

from ..errors import ContentHashMismatch, EvaluatorInvalid
from ..plugins.catalog import Catalog, Key
from ..plugins.imports import VerifiedImports, compile_package, namespace_for
from .artifacts import ArtifactStore

VALID_VERDICTS = frozenset({"VERIFIED", "CONTRADICTED", "UNASSESSED"})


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
    """Read-only artifact view passed to plugin verifiers (zero raw DB handle or writes)."""

    __slots__ = ("_artifacts", "_run_id", "_writable")

    def __init__(self, artifacts: ArtifactStore, run_id: str) -> None:
        self._artifacts = artifacts
        self._run_id = run_id
        self._writable = False

    def describe(self, ref: str) -> dict[str, Any]:
        return self._artifacts.describe(ref, run_id=self._run_id).to_dict()

    def read_bytes(self, ref: str) -> bytes:
        return self._artifacts.read_bytes(ref, run_id=self._run_id)

    def read_json(self, ref: str) -> Any:
        return self._artifacts.read_json(ref, run_id=self._run_id)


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


def assess(
    admission: Mapping[str, Any],
    staged_files: Mapping[str, tuple[Path, str]],
    ctx: ReadOnlyVerifierContext,
    *,
    registry: VerifierRegistry | None = None,
) -> dict[str, Any]:
    """Run declared independent verifier out-of-lock; missing/mismatched/error -> UNASSESSED."""
    run_id = str(admission.get("run_id") or "")
    job_id = str(admission.get("job_id") or "")
    capability = str(admission.get("capability_version") or admission.get("capability") or "")
    vspec = admission.get("verifier")
    if not vspec:
        return _fallback_receipt(run_id, job_id, capability, staged_files, verdict="NOT_REQUIRED", reason="no_verifier_declared")
    if not isinstance(vspec, Mapping) or not isinstance(vspec.get("id"), str) or not vspec["id"].strip():
        return _fallback_receipt(run_id, job_id, capability, staged_files, reason="invalid_verifier_declaration")
    vid = str(vspec["id"])
    digest = str(vspec["digest"]) if vspec.get("digest") else None
    if registry is None:
        return _fallback_receipt(run_id, job_id, capability, staged_files, verifier_id=vid, reason="verifier_registry_unavailable")
    try:
        loaded = registry.load(vid, expected_digest=digest)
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
    receipt = dict(result)
    receipt.setdefault("verifier_id", vid)
    receipt.setdefault("verifier_package_sha", loaded.package_sha)
    return receipt


__all__ = ["LoadedVerifier", "ReadOnlyVerifierContext", "VALID_VERDICTS", "VerifierRegistry", "assess"]
