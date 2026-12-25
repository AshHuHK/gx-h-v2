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
    for phase in ("at_launch", "at_finish", "worker_observation"):
        if phase in runtime_deps:
            _collect_one(phase, runtime_deps.get(phase), top_spec_str)
    return snapshots


def _extract_admitted_deps(admission: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if not isinstance(admission, Mapping):
        return {}
    deps = admission.get("method_dependencies")
    return deps if isinstance(deps, Mapping) else {}


def runtime_dependency_conflict(
    admission: Mapping[str, Any] | None,
    completion: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Return explicit conflict record iff worker runtime observations contradict admission or mutated mid-run.

    Compares host launch/finish probes and optional worker self-observations (`worker_observation`)
    against admitted `method_dependencies` across package content digests (under matching `digest_spec`),
    declared Python package versions (`python_pkg:*`), Python interpreter version (`python`), and
    overlapping worker-reported dependency keys, as well as `mutated_during_execution`.

    Missing or incomparable observations (absent `method_dependencies`, absent `runtime_dependencies`,
    or mismatched `digest_spec`) stay unknown and return `None` — never blocking ordinary tasks.
    """
    if not isinstance(completion, Mapping):
        return None
    existing = completion.get("runtime_dependency_conflict")
    if isinstance(existing, Mapping) and (existing.get("mismatches") or existing.get("mutated_during_execution")):
        return dict(existing)
    rt = completion.get("runtime_dependencies")
    if not isinstance(rt, Mapping):
        return None

    mismatches: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str]] = set()
    adm_spec, adm_pkgs = _extract_admitted_pkg_digests(admission)
    adm_deps = _extract_admitted_deps(admission)

    # 1. Content-digest comparison (requires matching digest_spec)
    if adm_spec and adm_pkgs:
        for phase, rt_spec, rt_pkgs in _extract_runtime_snapshots(rt):
            if rt_spec != adm_spec:
                continue
            for pkg, expected_sha in sorted(adm_pkgs.items()):
                observed_sha = rt_pkgs.get(pkg)
                if observed_sha and observed_sha != expected_sha:
                    dedup = (phase, f"digest:{pkg}", observed_sha)
                    if dedup not in seen_keys:
                        seen_keys.add(dedup)
                        mismatches.append({
                            "phase": phase,
                            "package": pkg,
                            "digest_spec": adm_spec,
                            "admitted_sha256": expected_sha,
                            "observed_sha256": observed_sha,
                        })

    # 2. Declared Python version, requirement versions (`python_pkg:*`), and worker-reported declared keys
    if adm_deps:
        adm_python = adm_deps.get("python") if isinstance(adm_deps.get("python"), str) and adm_deps.get("python") else None
        adm_req_versions = {
            k[len("python_pkg:"):]: v
            for k, v in adm_deps.items()
            if isinstance(k, str) and k.startswith("python_pkg:") and isinstance(v, str) and v
        }
        phase_blocks: list[tuple[str, Mapping[str, Any]]] = [("runtime", rt)]
        for phase in ("at_launch", "at_finish", "worker_observation"):
            blk = rt.get(phase)
            if isinstance(blk, Mapping):
                phase_blocks.append((phase, blk))
        for phase, blk in phase_blocks:
            obs_py = blk.get("python")
            if adm_python and isinstance(obs_py, str) and obs_py and obs_py != adm_python:
                dedup = (phase, "python", obs_py)
                if dedup not in seen_keys:
                    seen_keys.add(dedup)
                    mismatches.append({
                        "phase": phase,
                        "key": "python",
                        "admitted_value": adm_python,
                        "observed_value": obs_py,
                    })
            obs_dists = blk.get("dists")
            if adm_req_versions and isinstance(obs_dists, Mapping):
                for pkg, expected_ver in sorted(adm_req_versions.items()):
                    if pkg not in obs_dists:
                        continue
                    obs_ver = obs_dists.get(pkg)
                    if obs_ver != expected_ver:
                        obs_repr = str(obs_ver) if obs_ver is not None else "<missing>"
                        dedup = (phase, f"python_pkg:{pkg}", obs_repr)
                        if dedup not in seen_keys:
                            seen_keys.add(dedup)
                            mismatches.append({
                                "phase": phase,
                                "package": pkg,
                                "key": f"python_pkg:{pkg}",
                                "admitted_version": expected_ver,
                                "observed_version": obs_ver,
                            })
            if phase == "worker_observation":
                extra_map = blk.get("method_dependencies") or blk.get("declared_keys")
                if isinstance(extra_map, Mapping):
                    for k, obs_val in sorted(extra_map.items()):
                        if (
                            not isinstance(k, str)
                            or k == "package_content_digest_spec"
                            or k not in adm_deps
                        ):
                            continue
                        exp_val = adm_deps.get(k)
                        if isinstance(exp_val, str) and isinstance(obs_val, str) and obs_val != exp_val:
                            dedup = (phase, f"declared:{k}", obs_val)
                            if dedup not in seen_keys:
                                seen_keys.add(dedup)
                                mismatches.append({
                                    "phase": phase,
                                    "key": k,
                                    "admitted_value": exp_val,
                                    "observed_value": obs_val,
                                })

    mutated = bool(rt.get("mutated_during_execution"))
    if mutated:
        mismatches.append({
            "phase": "execution",
            "key": "mutated_during_execution",
            "admitted_value": False,
            "observed_value": True,
        })

    if not mismatches:
        return None
    out: dict[str, Any] = {
        "mismatches": mismatches,
    }
    if adm_spec:
        out["digest_spec"] = adm_spec
    if mutated:
        out["mutated_during_execution"] = True
    return out


def runtime_dependencies_verified_for_reuse(
    admission: Mapping[str, Any] | None,
    completion: Mapping[str, Any] | None,
) -> bool:
    """Strict comparable-observation reuse gate for dependency-declaring jobs.

    Unlike :func:`runtime_dependency_conflict` (which returns ``None`` when
    observations are absent or incomparable so ordinary non-reuse execution is
    never blocked), adopting a completed Job result as ``REUSED`` or recipe
    calibration requires positive, non-``None``, comparable observations at
    BOTH launch (``at_launch``) and finish (``at_finish``) matching every
    declared runtime dependency in ``admission["method_dependencies"]``:
    - ``package_content_sha256:<pkg>`` under the exact matching ``digest_spec``
    - ``python_pkg:<pkg>`` version in ``dists``
    - ``python`` interpreter version

    Returns ``True`` when admission declared no Python/package runtime
    dependencies (and no conflict exists), and ``False`` whenever declared
    dependencies lack comparable verified launch + finish observations.
    """
    if runtime_dependency_conflict(admission, completion) is not None:
        return False
    adm_deps = _extract_admitted_deps(admission)
    adm_spec, adm_pkgs = _extract_admitted_pkg_digests(admission)
    adm_req_versions = {
        k[len("python_pkg:"):]: v
        for k, v in adm_deps.items()
        if isinstance(k, str) and k.startswith("python_pkg:") and isinstance(v, str) and v
    }
    adm_python = (
        adm_deps.get("python")
        if isinstance(adm_deps.get("python"), str) and adm_deps.get("python")
        else None
    )
    if not adm_pkgs and not adm_req_versions and not adm_python:
        return True
    if not isinstance(completion, Mapping):
        return False
    rt = completion.get("runtime_dependencies")
    if not isinstance(rt, Mapping):
        return False
    if rt.get("mutated_during_execution") or rt.get("unobserved_reason"):
        return False
    at_launch = rt.get("at_launch")
    at_finish = rt.get("at_finish")
    if not isinstance(at_launch, Mapping) or not isinstance(at_finish, Mapping):
        return False
    for snap in (at_launch, at_finish):
        if snap.get("unobserved_reason"):
            return False
        if adm_pkgs:
            snap_spec = snap.get("digest_spec") or snap.get("package_content_digest_spec") or rt.get("digest_spec") or rt.get("package_content_digest_spec")
            if not adm_spec or snap_spec != adm_spec:
                return False
            snap_pkgs: dict[str, str] = {}
            nested = snap.get("package_content_sha256")
            if isinstance(nested, Mapping):
                for k, v in nested.items():
                    if isinstance(k, str) and k and isinstance(v, str) and v:
                        snap_pkgs[k] = v
            prefix = "package_content_sha256:"
            for k, v in snap.items():
                if isinstance(k, str) and k.startswith(prefix) and isinstance(v, str) and v:
                    snap_pkgs[k[len(prefix):]] = v
            for pkg, expected_sha in adm_pkgs.items():
                if snap_pkgs.get(pkg) != expected_sha:
                    return False
        if adm_req_versions:
            obs_dists = snap.get("dists")
            if not isinstance(obs_dists, Mapping):
                return False
            for pkg, expected_ver in adm_req_versions.items():
                if obs_dists.get(pkg) != expected_ver:
                    return False
        if adm_python:
            if snap.get("python") != adm_python:
                return False
    return True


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
