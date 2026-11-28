"""GX starts its own vendored Codex App Server and never a machine-wide npm install.

Measured gap this closes. Three acceptance helpers each resolved the executable
differently and one read ``shutil.which("codex")`` without consulting the operator's
selection at all. When the host's global npm Codex was upgraded from the pinned 0.169.0 to
0.172.0 mid-session, that global binary silently became the server under test, and the
failure appeared as the station's version guard refusing a server nobody had chosen:

    ScopeDenied: SCOPE_DENIED: GX requires official Codex App Server 0.169.0

Nothing about GX's code had changed. What changed was what PATH resolved to, which is state
GX does not own.

Both directions are exercised, because "prefers the vendored package" is not the property
that matters. The property is that a global install is NOT usable even when it is the only
thing on PATH and nothing else is declared:

  declared      the vendored package resolves, and the binary reports the pinned version;
  refused       with a decoy `codex` first on PATH and no declaration, resolution fails
                rather than returning the decoy;
  wrong_version a vendored-looking binary of the wrong version is refused by the same
                constant the handshake uses, not started and left to fail later.
"""
from pathlib import Path
import json
import os
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "gx-h"))

from gx_core.p0 import codex_runtime, profiles  # noqa: E402


def fake_codex(directory: Path, version: str, *, name: str = "codex") -> Path:
    """An executable that reports a version, standing in for a real App Server."""
    directory.mkdir(parents=True, exist_ok=True)
    binary = directory / name
    binary.write_text("#!/bin/sh\necho \"codex-cli %s\"\n" % version, encoding="utf-8")
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return binary


def vendored(root: Path, version: str) -> Path:
    """A package laid out the way GX's own vendored runtime is."""
    return fake_codex(root / "package/vendor/x86_64-unknown-linux-musl/bin", version)


def site_config(path: Path, roots: list[Path]) -> None:
    path.write_text(json.dumps({
        "schema": "gx.codex_runtime/1",
        "vendored_packages": [{"path": str(root), "basis": "fixture"} for root in roots],
    }), encoding="utf-8")


class CodexRuntimeOwnership(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = self.work / "codex_runtime.json"
        # The release's own vendor/ directory must not answer for these cases, so point the
        # owner's config at the fixture and keep the real tree out of it.
        self.enterContext(patch.object(codex_runtime, "_config_path", lambda: self.config))
        self.enterContext(patch.object(codex_runtime, "_release_root",
                                       lambda: self.work / "no-release"))

    def test_declared_vendored_package_resolves(self):
        want = vendored(self.work / "runtime", profiles.CODEX_VERSION)
        site_config(self.config, [self.work / "runtime"])
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GX_P0_CODEX", None)
            self.assertEqual(codex_runtime.resolve(), want)

    def test_a_global_install_on_path_is_not_used(self):
        """The decoy is the only `codex` anywhere, and it is still refused."""
        decoy = fake_codex(self.work / "npm-global/bin", "0.172.0")
        site_config(self.config, [])
        with patch.dict(os.environ, {"PATH": f"{decoy.parent}{os.pathsep}"
                                             f"{os.environ.get('PATH', '')}"}):
            os.environ.pop("GX_P0_CODEX", None)
            with self.assertRaises(codex_runtime.CodexRuntimeUnavailable) as refusal:
                codex_runtime.resolve()
        # It refused, and it did not refuse by accidentally finding and rejecting the decoy:
        # the decoy must not appear among the things it tried at all.
        self.assertNotIn(str(decoy), str(refusal.exception))
        self.assertIn(profiles.CODEX_VERSION, str(refusal.exception))

    def test_a_vendored_binary_of_the_wrong_version_is_refused(self):
        wrong = vendored(self.work / "stale", "0.172.0")
        site_config(self.config, [self.work / "stale"])
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GX_P0_CODEX", None)
            with self.assertRaises(codex_runtime.CodexRuntimeUnavailable) as refusal:
                codex_runtime.resolve()
        message = str(refusal.exception)
        self.assertIn(str(wrong), message)
        self.assertIn("0.172.0", message)
        self.assertIn(profiles.CODEX_VERSION, message)

    def test_the_operator_selection_wins(self):
        chosen = fake_codex(self.work / "chosen", profiles.CODEX_VERSION, name="codex")
        vendored(self.work / "runtime", profiles.CODEX_VERSION)
        site_config(self.config, [self.work / "runtime"])
        with patch.dict(os.environ, {"GX_P0_CODEX": str(chosen)}):
            self.assertEqual(codex_runtime.resolve(), chosen)

    def test_the_pin_is_read_from_the_station_not_restated(self):
        """The resolver and the handshake must refuse on the same constant.

        A resolver carrying its own copy of the version would keep passing after the
        station's pin moved, which is the failure this whole change is about.
        """
        with patch.object(profiles, "CODEX_VERSION", "9.9.9"):
            vendored(self.work / "runtime", profiles.CODEX_VERSION)
            site_config(self.config, [self.work / "runtime"])
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("GX_P0_CODEX", None)
                self.assertTrue(codex_runtime.resolve().is_file())
            # ...and the same tree is refused once the station's pin moves again.
            with patch.object(profiles, "CODEX_VERSION", "8.8.8"):
                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("GX_P0_CODEX", None)
                    with self.assertRaises(codex_runtime.CodexRuntimeUnavailable):
                        codex_runtime.resolve()


if __name__ == "__main__":
    unittest.main()
