"""Single pure-stdlib canonical content digest for installed Python distributions (`gx.pkg_digest/1`).

Shared by BOTH:
1. ``gx_core.capabilities.environments.probe`` (invoked as a standalone `-I -B` child script inside
   the probed interpreter so stdout stays O(packages) instead of O(files), avoiding 4KB truncation).
2. Out-of-process sandboxed verifiers (loaded directly via `module_path` supplied by host metadata
   so probe, worker runtime, and verifier runtime use ONE identical hashing implementation).

Zero relative imports — strictly Python standard library only.
"""
from __future__ import annotations

import hashlib
import importlib.metadata as _im
import importlib.util as _iu
import json
import os
import sys
import urllib.parse as _up
from typing import Any, Iterable, Mapping

DIGEST_SPEC = "gx.pkg_digest/1"


def skip_rel_path(rel_path: str) -> bool:
    norm = str(rel_path).replace("\\", "/")
    parts = norm.split("/")
    return (
        "__pycache__" in parts
        or norm.endswith((".pyc", ".pyo"))
        or parts[-1] == "RECORD"
    )


def _walk_tree(root: str, prefix: str = "") -> list[tuple[str, str]]:
    acc: list[tuple[str, str]] = []
    for cur_root, dirs, files in os.walk(root):
        dirs[:] = [d for d in sorted(dirs) if d != "__pycache__"]
        for fn in sorted(files):
            if fn.endswith((".pyc", ".pyo")):
                continue
            full = os.path.join(cur_root, fn)
            rel = prefix + os.path.relpath(full, root).replace("\\", "/")
            acc.append((rel, full))
    return acc


def collect_distribution_files(dist_name: str) -> list[tuple[str, str]]:
    """Collect sorted unique `(rel_path, abs_path)` pairs for an installed or PEP 660 editable package."""
    files: list[tuple[str, str]] = []
    src: list[tuple[str, str]] = []
    editable = False
    mods: list[str] = []
    search: list[str] = []
    try:
        dist = _im.distribution(dist_name)
        raw_files = [str(f) for f in (dist.files or ())]
        files = [
            (rf, str(dist.locate_file(rf)))
            for rf in raw_files
            if not skip_rel_path(rf) and os.path.isfile(str(dist.locate_file(rf)))
        ]
        du = dist.read_text("direct_url.json")
        if du:
            dj = json.loads(du)
            editable = bool((dj.get("dir_info") or {}).get("editable"))
            url = str(dj.get("url", ""))
            if editable and url.startswith("file://"):
                search.append(_up.unquote(_up.urlparse(url).path))
        for rf in raw_files:
            if rf.endswith(".pth"):
                editable = True
                pp = str(dist.locate_file(rf))
                if os.path.isfile(pp):
                    with open(pp, encoding="utf-8", errors="ignore") as fh:
                        for line in fh:
                            s = line.strip()
                            if s and not s.startswith(("#", "import ")) and os.path.isdir(s):
                                search.append(s)
        if not any(f.endswith((".py", ".so", ".pyd")) for f, _ in files):
            editable = True
        tl = dist.read_text("top_level.txt") or ""
        mods.extend(x.strip() for x in tl.splitlines() if x.strip())
    except Exception:
        pass
    if editable or not files:
        for mod in dict.fromkeys([*mods, dist_name.replace("-", "_")]):
            found = False
            try:
                sp = _iu.find_spec(mod)
                if sp is not None:
                    for base in sp.submodule_search_locations or ():
                        if os.path.isdir(base):
                            src.extend(_walk_tree(base, mod + "/"))
                            found = True
                    if not found and sp.origin and os.path.isfile(sp.origin):
                        src.append((mod + "/" + os.path.basename(sp.origin), sp.origin))
                        found = True
            except Exception:
                pass
            if not found:
                for base in search:
                    for cand in (os.path.join(base, mod), os.path.join(base, "src", mod)):
                        if os.path.isdir(cand):
                            src.extend(_walk_tree(cand, mod + "/"))
                            found = True
                            break
                        if os.path.isfile(cand + ".py"):
                            src.append((mod + ".py", cand + ".py"))
                            found = True
                            break
                    if found:
                        break
        files = sorted(set(files + src)) if src else []
    return sorted(set(files))


def hash_file_pairs(file_pairs: Iterable[Any]) -> str | None:
    """Compute canonical `gx.pkg_digest/1` SHA-256 over sorted `(rel_path, raw_bytes)` pairs."""
    pairs = sorted(
        {
            (str(item[0]), str(item[1]))
            for item in (file_pairs or ())
            if isinstance(item, (list, tuple)) and len(item) == 2 and not skip_rel_path(str(item[0]))
        }
    )
    if not pairs:
        return None
    digest = hashlib.sha256()
    for rel, abs_path in pairs:
        digest.update(rel.encode("utf-8") + b"\0")
        try:
            with open(abs_path, "rb") as fh:
                while chunk := fh.read(65536):
                    digest.update(chunk)
        except OSError:
            return None
        digest.update(b"\0")
    return digest.hexdigest()


def compute_distribution_digest(dist_name: str) -> str | None:
    return hash_file_pairs(collect_distribution_files(dist_name))


def _extract_admitted_pkg_digests(
    admission: Mapping[str, Any] | None,
) -> tuple[str | None, dict[str, str]]:
    if not isinstance(admission, Mapping):
        return None, {}
    deps = admission.get("method_dependencies")
    if not isinstance(deps, Mapping):
        return None, {}
    prefix = "package_content_sha256:"
    pkgs = {
        k[len(prefix):]: v
        for k, v in deps.items()
        if isinstance(k, str) and k.startswith(prefix) and isinstance(v, str) and v
    }
    if not pkgs:
        return None, {}
    spec = deps.get("package_content_digest_spec")
    return (str(spec) if isinstance(spec, str) and spec else DIGEST_SPEC), pkgs


def _extract_runtime_snapshots(
    runtime_deps: Mapping[str, Any],
) -> list[tuple[str, str, dict[str, str]]]:
    """Return list of `(phase, digest_spec, {pkg: sha})` observations recorded by a worker/runner."""
    snapshots: list[tuple[str, str, dict[str, str]]] = []

    def _collect_one(phase: str, block: Any, default_spec: str | None) -> None:
        if not isinstance(block, Mapping):
            return
        spec = block.get("digest_spec") or block.get("package_content_digest_spec") or default_spec
        if not isinstance(spec, str) or not spec:
            return
        pkgs: dict[str, str] = {}
        nested = block.get("package_content_sha256")
        if isinstance(nested, Mapping):
            for k, v in nested.items():
                if isinstance(k, str) and k and isinstance(v, str) and v:
                    pkgs[k] = v
        prefix = "package_content_sha256:"
        for k, v in block.items():
            if isinstance(k, str) and k.startswith(prefix) and isinstance(v, str) and v:
                pkgs[k[len(prefix):]] = v
        if pkgs:
            snapshots.append((phase, spec, pkgs))

    top_spec = runtime_deps.get("digest_spec") or runtime_deps.get("package_content_digest_spec")
    top_spec_str = str(top_spec) if isinstance(top_spec, str) and top_spec else None
    _collect_one("runtime", runtime_deps, top_spec_str)
    for phase in ("at_launch", "at_finish"):
        if phase in runtime_deps:
            _collect_one(phase, runtime_deps.get(phase), top_spec_str)
    return snapshots


def runtime_dependency_conflict(
    admission: Mapping[str, Any] | None,
    completion: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Return explicit conflict record iff worker runtime digests contradict admission under same spec.

    Missing or incomparable observations (absent `method_dependencies`, absent `runtime_dependencies`,
    or mismatched `digest_spec`) stay unknown and return `None` — never blocking ordinary tasks.
    """
    if not isinstance(completion, Mapping):
        return None
    existing = completion.get("runtime_dependency_conflict")
    if isinstance(existing, Mapping) and existing.get("mismatches"):
        return dict(existing)
    rt = completion.get("runtime_dependencies")
    if not isinstance(rt, Mapping):
        return None
    adm_spec, adm_pkgs = _extract_admitted_pkg_digests(admission)
    if not adm_spec or not adm_pkgs:
        return None
    mismatches: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str]] = set()
    for phase, rt_spec, rt_pkgs in _extract_runtime_snapshots(rt):
        if rt_spec != adm_spec:
            continue
        for pkg, expected_sha in sorted(adm_pkgs.items()):
            observed_sha = rt_pkgs.get(pkg)
            if observed_sha and observed_sha != expected_sha:
                dedup = (phase, pkg, observed_sha)
                if dedup not in seen_keys:
                    seen_keys.add(dedup)
                    mismatches.append({
                        "phase": phase,
                        "package": pkg,
                        "digest_spec": adm_spec,
                        "admitted_sha256": expected_sha,
                        "observed_sha256": observed_sha,
                    })
    if not mismatches:
        return None
    return {
        "digest_spec": adm_spec,
        "mismatches": mismatches,
    }


def _cli_main(argv: list[str]) -> int:
    names = json.loads(argv[1]) if len(argv) > 1 else []
    digest_pkgs = json.loads(argv[2]) if len(argv) > 2 else []
    dists: dict[str, str | None] = {}
    for name in names:
        try:
            dists[name] = _im.version(name)
        except Exception:
            dists[name] = None
    dist_sha256: dict[str, str | None] = {}
    for pkg in digest_pkgs:
        dist_sha256[pkg] = compute_distribution_digest(pkg)
    out = {
        "ok": True,
        "python": sys.version.split()[0],
        "executable": sys.executable,
        "prefix": sys.prefix,
        "dists": dists,
        "digest_spec": DIGEST_SPEC,
        "dist_sha256": dist_sha256,
    }
    sys.stdout.write(json.dumps(out, separators=(",", ":")) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main(sys.argv))
