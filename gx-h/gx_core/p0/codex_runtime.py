"""Resolve the Codex App Server GX runs on, from GX's own vendored package only.

Why this module exists. The station pins the App Server version and refuses any other at
the handshake (``roots.py`` compares the server's reported userAgent against
``profiles.CODEX_VERSION`` and raises ``ScopeDenied``). Nothing, however, decided *which*
binary to start, and the acceptance helpers each answered that differently: one read
``shutil.which("codex")`` without consulting the operator's selection at all, one passed
the selection through ``which``, and one hardcoded a vendored path. A machine-wide npm
install of a different Codex version therefore silently became the binary under test, and
the failure surfaced as the station's version guard refusing a server nobody chose to run.

That is the whole hazard: the global install is shared and can be upgraded by anything on
the host at any time, so resolving through ``PATH`` makes GX's behaviour depend on state GX
does not own. This module removes that path. There is no ``PATH`` fallback, deliberately.

Resolution order, first match wins:

1. ``GX_P0_CODEX`` — the operator naming an exact executable.
2. The release's own ``vendor/codex-runtime`` package, if this tree carries one.
3. The vendored package the site declares in ``config/codex_runtime.json``, because
   ``vendor/`` is not tracked and a worktree generally does not carry its own copy.

A resolved candidate must also report ``CODEX_VERSION``. A vendored binary of the wrong
version is refused here, by the same constant the handshake uses, rather than starting and
failing later as a scope denial that reads like a code fault.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess

from . import profiles

# Relative to a vendored package root. The architecture component varies by host.
VENDOR_GLOB = "package/vendor/*/bin/codex"
SITE_CONFIG = "codex_runtime.json"


class CodexRuntimeUnavailable(RuntimeError):
    """No pinned Codex App Server could be resolved from GX's own vendored package."""


def _release_root() -> Path:
    # gx_core/p0/codex_runtime.py -> gx_core/p0 -> gx_core -> gx-h -> release
    return Path(__file__).resolve().parents[3]


def _config_path() -> Path:
    return _release_root() / "gx-h/config" / SITE_CONFIG


def _expand(value: str) -> str:
    """Expand the site tokens, so a declaration is portable between checkouts."""
    for name in ("GX_ASH_PROJ_ROOT", "GX_CODEX_RUNTIME_ROOT"):
        token = "${%s}" % name
        if token in value:
            value = value.replace(token, os.environ.get(name, ""))
    return value


def _declared_roots() -> list[Path]:
    path = _config_path()
    if not path.is_file():
        return []
    document = json.loads(path.read_text(encoding="utf-8"))
    roots = []
    for entry in document.get("vendored_packages", []):
        expanded = _expand(entry.get("path", "")).strip()
        if expanded:
            roots.append(Path(expanded))
    return roots


def candidates() -> list[tuple[str, Path]]:
    """Every place a pinned binary may come from, in order, each with where it came from."""
    found: list[tuple[str, Path]] = []
    selected = (os.environ.get("GX_P0_CODEX") or "").strip()
    if selected:
        found.append(("GX_P0_CODEX", Path(selected)))
    for origin, root in [("release vendor/codex-runtime",
                          _release_root() / "vendor/codex-runtime")] + \
                        [(f"site {SITE_CONFIG}", root) for root in _declared_roots()]:
        for match in sorted(root.glob(VENDOR_GLOB)):
            found.append((origin, match))
    return found


def observed_version(binary: Path) -> str | None:
    """What the binary says it is, or None when it cannot be asked."""
    try:
        out = subprocess.run([str(binary), "--version"], capture_output=True, text=True,
                             timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    # The binary may warn on stderr before printing its version; read the last token of the
    # line that carries one rather than assuming the first line is clean.
    for line in reversed((out.stdout or "").splitlines()):
        token = line.strip().rsplit(" ", 1)[-1]
        if token and token[0].isdigit():
            return token
    return None


def resolve(*, require_version: bool = True) -> Path:
    """The pinned executable, or a refusal naming what was tried and why each was rejected.

    Never consults PATH: see the module docstring.
    """
    rejected: list[str] = []
    for origin, binary in candidates():
        if not binary.is_file():
            rejected.append(f"{origin}: {binary} is not a file")
            continue
        if not os.access(binary, os.X_OK):
            rejected.append(f"{origin}: {binary} is not executable")
            continue
        if not require_version:
            return binary
        version = observed_version(binary)
        if version == profiles.CODEX_VERSION:
            return binary
        rejected.append(f"{origin}: {binary} reports "
                        f"{version or 'no readable version'}, not {profiles.CODEX_VERSION}")
    detail = "; ".join(rejected) if rejected else "nothing was declared"
    raise CodexRuntimeUnavailable(
        f"No Codex App Server {profiles.CODEX_VERSION} from GX's own vendored package. "
        f"Tried: {detail}. Set GX_P0_CODEX to the pinned executable, or declare the vendored "
        f"package in {_config_path()}. A machine-wide npm install is deliberately not used: "
        "it is shared state GX does not own and can change under a run.")
