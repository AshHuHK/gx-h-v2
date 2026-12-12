"""Locate the official Codex executable installed with this GX release."""
from functools import lru_cache
import hashlib
import os
from pathlib import Path
from stat import S_ISREG
import subprocess

from . import profiles
from ..hostobs import codex_pin


# The Linux x64 package layout is checked against release-assets/lock.json in acceptance.
BUNDLED_BINARY = Path("vendor/codex-runtime/package") / codex_pin.BINARY_MEMBER


class CodexRuntimeUnavailable(ValueError):
    """The release cannot start its bundled Codex App Server."""


def _release_root() -> Path:
    # A deployment may link the Python sources. Its own installation still owns the host.
    return Path(__file__).absolute().parents[3].resolve()


def observed_version(binary: Path) -> str | None:
    try:
        result = subprocess.run([str(binary), "--version"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    program, _, version = result.stdout.strip().partition(" ")
    if result.returncode == 0 and program == "codex-cli" and version and not any(c.isspace() for c in version):
        return version
    return None


@lru_cache(maxsize=8)
def _check_version(binary: Path, identity: tuple[int, ...], expected: str) -> str:
    # Cache successful checks for these bytes. A temporary failure can be retried.
    with binary.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != codex_pin.BINARY_SHA256:
            raise CodexRuntimeUnavailable("Bundled Codex binary differs from the verified release.")
    version = observed_version(binary)
    if version != expected:
        raise CodexRuntimeUnavailable(
            f"GX requires its bundled Codex App Server {expected} at {binary}; installed version: {version or 'unavailable'}.")
    return version


def _verified_runtime() -> tuple[Path, str]:
    root = _release_root()
    location = root / BUNDLED_BINARY
    message = f"GX requires its bundled Codex App Server {profiles.CODEX_VERSION} at {location}"
    try:
        binary = location.resolve(strict=True)
        if not binary.is_relative_to(root):
            raise CodexRuntimeUnavailable(f"{message}; the installed path points outside this release.")
        stat = binary.stat()
    except (OSError, RuntimeError) as error:
        raise CodexRuntimeUnavailable(
            f"{message}; install the release runtime with 'python3 scripts/release_assets.py runtime'.") from error
    if not S_ISREG(stat.st_mode) or not os.access(binary, os.X_OK):
        raise CodexRuntimeUnavailable(f"{message}; the installed file is not executable.")
    identity = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    return binary, _check_version(binary, identity, profiles.CODEX_VERSION)


def resolve() -> Path:
    """Return an absolute, version-checked path inside the selected release."""
    return _verified_runtime()[0]


def verified_version() -> str:
    """Reuse the same observed version as resolve() while the file is unchanged."""
    return _verified_runtime()[1]


def resolve_text() -> str:
    """String form for environment variables and subprocess arguments."""
    return os.fspath(resolve())
