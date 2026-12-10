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

            # 2. Verify the published bytes independently of comments or implementation names.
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
            modified = runtime_check.check_boltz_init_patch(fake_site)
            self.assertEqual(modified["status"], "modified")
            self.assertEqual(modified["targets"][0]["sha256"], runtime_check.digest(init_file))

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

    def test_03_private_generator_isolates_global_torch_rng_and_avoids_duplicate_tensors(self) -> None:
        boltz_py = ROOT.parent / "science-root/conda/envs/boltz2_latest/bin/python"
        if not (STATION_BOLTZ.is_dir() and boltz_py.is_file()):
            self.skipTest("boltz2_latest runtime not provisioned on this checkout")
        probe = """
import math, torch
from boltz.model.layers.initialize import trunc_normal_init_, _TRUNCNORM_STD_2

torch.manual_seed(1729)
expected_next = float(torch.rand(1).item())

torch.manual_seed(1729)
w1 = torch.empty(64, 64, dtype=torch.float32)
w2 = torch.empty(64, 64, dtype=torch.float32)
trunc_normal_init_(w1, scale=1.0, fan="fan_in")
trunc_normal_init_(w2, scale=1.0, fan="fan_in")
actual_next = float(torch.rand(1).item())

assert actual_next == expected_next, f"Global Torch RNG advanced: {actual_next} != {expected_next}"
assert not torch.equal(w1, w2), "Consecutive same-shaped tensors received identical weights!"
std = math.sqrt(1.0 / 64.0) / _TRUNCNORM_STD_2
limit = 2.0 * std + 1e-6
assert float(w1.abs().max().item()) <= limit and float(w2.abs().max().item()) <= limit
print("RNG_ISOLATION_OK")
"""
        proc = subprocess.run([str(boltz_py), "-B", "-c", probe], capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("RNG_ISOLATION_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
