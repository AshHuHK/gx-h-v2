"""Provision disposable GX releases with their own installed native package."""
import errno
import os
from pathlib import Path
import shutil


# The public structure import resolves into gx_libs alongside the core package.
CONTROL_PLANE_PACKAGES = ("gx_core", "gx_libs", "gx_struct_math")


def copy_control_plane(source, destination):
    """Stage the Python packages used by the CLI in a disposable gx-h directory."""
    for name in CONTROL_PLANE_PACKAGES:
        shutil.copytree(source / name, destination / name,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))


def binary_for_probe(requested=None):
    """A legacy probe option may identify the installed executable explicitly."""
    from gx_core.p0 import codex_runtime

    binary = codex_runtime.resolve()
    if requested is not None and Path(requested).resolve() != binary:
        raise ValueError(f"This probe uses the release's bundled Codex at {binary}.")
    return binary


def _link_or_copy(source, destination):
    try:
        os.link(source, destination)
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
        shutil.copy2(source, destination)


def provision_runtime(source, release):
    """Install the source release's read-only native package and model catalog in a fresh copy."""
    runtime = Path("vendor/codex-runtime")
    shutil.copytree(source / runtime, release / runtime, copy_function=_link_or_copy)
    catalog = Path("vendor/codex/codex-rs/models-manager/models.json")
    if (source / catalog).is_file():
        (release / catalog.parent).mkdir(parents=True, exist_ok=True)
        _link_or_copy(source / catalog, release / catalog)
