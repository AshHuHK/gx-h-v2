"""Deployment check tests for the portable Boltz-2 fast trunc_normal_init_ patch."""
from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "acceptance/harness_final/deploy"))
import runtime_check  # noqa: E402

PATCH = ROOT / runtime_check.BOLTZ_INIT_PATCH
STATION_BOLTZ = ROOT.parent / "repos/boltz"


class BoltzInitPatchTests(unittest.TestCase):
    def test_01_patch_file_is_present_and_matches_live_station_boltz(self) -> None:
        self.assertTrue(PATCH.is_file(), f"Missing patch file: {PATCH}")
        result = runtime_check.check_boltz_init_patch(ROOT)
        if STATION_BOLTZ.is_dir():
            self.assertEqual(result["status"], "applied")
            self.assertTrue(result["targets"])
            # Reverse-check proves the saved patch matches the live local Boltz repo byte-for-byte.
            proc = subprocess.run(
                ["git", "-C", str(STATION_BOLTZ), "apply", "--check", "--reverse", str(PATCH)],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(proc.returncode, 0, f"Saved patch drifted from live Boltz repo: {proc.stderr}")
        else:
            self.assertEqual(result["status"], "missing")

    def test_02_patch_applies_cleanly_to_upstream_and_deploy_check_catches_unpatched_regression(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            fake_site = base / "repo"
            (fake_site / "patches").mkdir(parents=True)
            shutil.copy2(PATCH, fake_site / runtime_check.BOLTZ_INIT_PATCH)

            # 1. Absent Boltz repo on a clean/CPU-only checkout reports 'missing' without crashing.
            missing = runtime_check.check_boltz_init_patch(fake_site)
            self.assertEqual(missing["status"], "missing")
            self.assertEqual(missing["targets"], [])

            # 2. Unpatched upstream Boltz initialize.py is caught immediately with remediation guidance.
            init_file = base / "repos/boltz/src/boltz/model/layers/initialize.py"
            init_file.parent.mkdir(parents=True)
            if STATION_BOLTZ.is_dir():
                upstream = subprocess.check_output(
                    ["git", "-C", str(STATION_BOLTZ), "show", "HEAD:src/boltz/model/layers/initialize.py"],
                    text=True,
                )
                init_file.write_text(upstream, encoding="utf-8")
            else:
                init_file.write_text(
                    "def trunc_normal_init_(weights, scale=1.0, fan='fan_in'):\n"
                    "    samples = truncnorm.rvs(a=-2, b=2, loc=0, scale=1, size=1)\n",
                    encoding="utf-8",
                )
            with self.assertRaisesRegex(ValueError, "truncnorm.rvs"):
                runtime_check.check_boltz_init_patch(fake_site)

            # 3. Applying the saved patch to the clean upstream file makes the deploy check pass!
            if STATION_BOLTZ.is_dir():
                proc = subprocess.run(
                    ["git", "-C", str(base / "repos/boltz"), "apply", str(fake_site / runtime_check.BOLTZ_INIT_PATCH)],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                applied = runtime_check.check_boltz_init_patch(fake_site)
                self.assertEqual(applied["status"], "applied")
                self.assertEqual(len(applied["targets"]), 1)


if __name__ == "__main__":
    unittest.main()
