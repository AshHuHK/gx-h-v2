"""The release owns the executable and the app-server handshake owns its version pin."""
from pathlib import Path
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "gx-h"))

from gx_core.p0 import codex_runtime, profiles


def version_command(path, version, exit_code=0):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\necho 'codex-cli {version}'\nexit {exit_code}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


class CodexRuntimeOwnership(unittest.TestCase):
    def setUp(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.release = work / "release"
        self.installed = self.release / codex_runtime.BUNDLED_BINARY
        self.external = version_command(work / "host/bin/codex", profiles.CODEX_VERSION)
        self.enterContext(patch.object(codex_runtime, "_release_root", return_value=self.release))
        self.enterContext(patch.dict(os.environ, {"GX_P0_CODEX": str(self.external),
                                                 "GX_CODEX_RUNTIME_ROOT": str(self.external.parent),
                                                 "PATH": str(self.external.parent)}))

    def test_a_global_install_on_path_is_not_used(self):
        with patch.object(codex_runtime, "observed_version") as probe:
            with self.assertRaisesRegex(codex_runtime.CodexRuntimeUnavailable, "bundled Codex"):
                codex_runtime.resolve()
            probe.assert_not_called()

    def test_release_package_wins_over_matching_external_install(self):
        version_command(self.installed, profiles.CODEX_VERSION)
        self.assertEqual(codex_runtime.resolve(), self.installed)
        self.assertEqual(profiles.app_server_argv(provider="openai")[0], str(self.installed))
        lock = json.loads((ROOT / "release-assets/lock.json").read_bytes())
        self.assertEqual(codex_runtime.BUNDLED_BINARY, Path("vendor/codex-runtime/package") / lock["linux_x64"]["binary"])

    def test_external_symlink_is_refused_before_probing(self):
        self.installed.parent.mkdir(parents=True)
        self.installed.symlink_to(self.external)
        with patch.object(codex_runtime, "observed_version") as probe:
            with self.assertRaisesRegex(codex_runtime.CodexRuntimeUnavailable, "outside this release"):
                codex_runtime.resolve()
            probe.assert_not_called()

    def test_a_vendored_binary_of_the_wrong_version_is_refused(self):
        version_command(self.installed, "0.172.0")
        with self.assertRaisesRegex(codex_runtime.CodexRuntimeUnavailable, "0.172.0"):
            codex_runtime.resolve()
        version_command(self.installed, profiles.CODEX_VERSION, exit_code=1)
        with self.assertRaisesRegex(codex_runtime.CodexRuntimeUnavailable, "unavailable"):
            codex_runtime.resolve()

    def test_warm_lookup_still_detects_removal_and_replacement(self):
        version_command(self.installed, profiles.CODEX_VERSION)
        with patch.object(codex_runtime, "observed_version", wraps=codex_runtime.observed_version) as probe:
            self.assertEqual(codex_runtime.resolve(), codex_runtime.resolve())
            probe.assert_called_once()
            self.installed.unlink()
            with self.assertRaisesRegex(codex_runtime.CodexRuntimeUnavailable, "install the release runtime"):
                codex_runtime.resolve()
            version_command(self.installed, "9.9.9")
            with self.assertRaisesRegex(codex_runtime.CodexRuntimeUnavailable, "9.9.9"):
                codex_runtime.resolve()

    def test_the_pin_is_read_from_the_station_not_restated(self):
        version_command(self.installed, "9.9.9")
        with patch.object(profiles, "CODEX_VERSION", "9.9.9"):
            self.assertEqual(codex_runtime.resolve(), self.installed)
        with self.assertRaisesRegex(codex_runtime.CodexRuntimeUnavailable, profiles.CODEX_VERSION):
            codex_runtime.resolve()

    def test_a_transient_version_probe_can_be_retried(self):
        version_command(self.installed, profiles.CODEX_VERSION)
        with patch.object(codex_runtime, "observed_version", side_effect=[None, profiles.CODEX_VERSION]):
            with self.assertRaisesRegex(codex_runtime.CodexRuntimeUnavailable, "unavailable"):
                codex_runtime.resolve()
            self.assertEqual(codex_runtime.resolve(), self.installed)


if __name__ == "__main__":
    unittest.main()
