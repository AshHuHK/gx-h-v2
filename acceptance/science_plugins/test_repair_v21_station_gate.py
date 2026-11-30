"""Verification suite for Repair 4: Station Release Gate & Synthetic Portable Replay Bundle fixture."""
from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
RUN_SUITES = ROOT / "acceptance" / "run_suites.sh"
GATE_MANIFEST = ROOT / "acceptance" / "station_release_gate.json"
SYNTHETIC_BUNDLE = ROOT / "acceptance" / "science_plugins" / "fixtures" / "portable_replay_bundle_v21"
AUDITOR = ROOT / "acceptance" / "science_plugins" / "audit_macrocycle_capstone.py"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "gx-h") not in sys.path:
    sys.path.insert(0, str(ROOT / "gx-h"))
if str(ROOT / "gx-h" / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "gx-h" / "tests"))


class StationReleaseGateAndBundleFixtureTests(unittest.TestCase):
    def test_committed_synthetic_portable_replay_bundle_passes_strict_bundle(self) -> None:
        self.assertTrue((SYNTHETIC_BUNDLE / "bundle_manifest.json").is_file())
        self.assertTrue((SYNTHETIC_BUNDLE / "gx.db").is_file())
        manifest = json.loads((SYNTHETIC_BUNDLE / "bundle_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["schema"], "gx.portable_replay_bundle/1")
        self.assertTrue(manifest["redaction_applied"])

        with tempfile.TemporaryDirectory(prefix="gx-v21-iso-fixture-") as tmp:
            iso = Path(tmp) / "isolated_bundle"
            shutil.copytree(SYNTHETIC_BUNDLE, iso)
            out_json = Path(tmp) / "audit.json"
            proc = subprocess.run(
                [
                    sys.executable, "-B", str(AUDITOR),
                    "--state", str(iso),
                    "--require-complete",
                    "--require-v2",
                    "--strict-bundle",
                    "--out", str(out_json),
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            rep = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertTrue(rep["passed"], rep.get("errors"))
            self.assertEqual(rep["strict_v2_verdict"], "PASS")
            self.assertTrue(rep["checks"]["strict_bundle_isolation"]["enforced"])
            self.assertFalse(rep["checks"]["strict_bundle_isolation"]["host_global_paths_searched"])
            self.assertEqual(rep["checks"]["artifact_classification"]["counts"]["unregistered_or_unexpected"], 0)
            self.assertGreaterEqual(len(rep["checks"]["candidate_breakdown"]["evaluation_records"]), 2)

    def test_station_release_gate_manifest_ids_resolve(self) -> None:
        self.assertTrue(GATE_MANIFEST.is_file())
        doc = json.loads(GATE_MANIFEST.read_text(encoding="utf-8"))
        self.assertEqual(doc["schema"], "gx.station_release_gate/1")
        is_full = (ROOT / "gx-h" / "examples" / "p01_inventory.py").is_file()
        checked = 0
        for suite_name, sdef in (doc.get("suites") or {}).items():
            req = list(sdef.get("required_tests") or [])
            if is_full:
                req.extend(sdef.get("full_only_required_tests") or [])
            for tid in req:
                parts = tid.split(".")
                self.assertGreaterEqual(len(parts), 3, f"Malformed test id {tid!r}")
                mod_name = ".".join(parts[:-2])
                cls_name, meth_name = parts[-2], parts[-1]
                mod = importlib.import_module(mod_name)
                cls = getattr(mod, cls_name)
                self.assertTrue(callable(getattr(cls, meth_name, None)), f"Missing method {tid}")
                checked += 1
        self.assertGreaterEqual(checked, 35)

    def test_run_suites_station_release_gate_fails_on_unexecuted_or_skipped_required_test(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx-v21-gate-neg-") as tmp:
            logdir = Path(tmp) / "logs"
            bad_gate = Path(tmp) / "bad_gate.json"
            bad_gate.write_text(json.dumps({
                "schema": "gx.station_release_gate/1",
                "suites": {
                    "dual_pool": {
                        "required_tests": [
                            "test_dual_pool_mode_a.DualPoolAndModeATests.test_mode_a_seat_classification_and_persistence",
                            "test_dual_pool_mode_a.DualPoolAndModeATests.test_nonexistent_required_station_case",
                        ]
                    }
                },
            }), encoding="utf-8")
            env = {**os.environ, "GX_RUN_SUITES_ORDER": "dual_pool"}
            proc = subprocess.run(
                ["bash", str(RUN_SUITES), "--station-release-gate", "--gate-manifest", str(bad_gate), str(logdir)],
                cwd=str(ROOT), env=env, capture_output=True, text=True,
            )
            self.assertNotEqual(proc.returncode, 0, f"Expected non-zero exit on unexecuted required test:\n{proc.stdout}\n{proc.stderr}")
            summary = json.loads((logdir / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["status"], "FAIL")
            self.assertEqual(summary["station_release_gate"]["status"], "FAIL")
            viol_ids = [v["test_id"] for v in summary["station_release_gate"]["violations"]]
            self.assertIn("test_dual_pool_mode_a.DualPoolAndModeATests.test_nonexistent_required_station_case", viol_ids)

    def test_run_suites_station_release_gate_fails_on_skipped_required_test_via_env_skip(self) -> None:
        """When GX_ASH_PROJ_ROOT is unset, enzyme tests skip as env_unexecuted -> gate MUST fail non-zero."""
        with tempfile.TemporaryDirectory(prefix="gx-v21-gate-skip-") as tmp:
            logdir = Path(tmp) / "logs"
            # Run a tiny isolated temp release with only test_enzyme_author_pool.py & GX_ASH_PROJ_ROOT unset!
            skip_gate = Path(tmp) / "skip_gate.json"
            skip_gate.write_text(json.dumps({
                "schema": "gx.station_release_gate/1",
                "suites": {
                    "historical": {
                        "required_tests": [
                            "acceptance.harness_final.close.test_module_facts.ModuleFacts.test_previous_release_run_keeps_its_original_callback_and_grade"
                        ]
                    }
                },
            }), encoding="utf-8")
            # Even faster: test parser & gate directly via a controlled mini-runner script copy
            mini_root = Path(tmp) / "mini_repo"
            (mini_root / "acceptance").mkdir(parents=True)
            (mini_root / "gx-h" / "tests").mkdir(parents=True)
            shutil.copy2(RUN_SUITES, mini_root / "acceptance" / "run_suites.sh")
            (mini_root / "gx-h" / "tests" / "test_dual_pool_mode_a.py").write_text(
                "import unittest\n"
                "class T(unittest.TestCase):\n"
                "    @unittest.skip('Set GX_ASH_PROJ_ROOT for enzyme model assets')\n"
                "    def test_env_skipped(self):\n"
                "        pass\n"
                "    def test_ok(self):\n"
                "        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            mini_gate = Path(tmp) / "mini_gate.json"
            mini_gate.write_text(json.dumps({
                "schema": "gx.station_release_gate/1",
                "suites": {
                    "dual_pool": {
                        "required_tests": [
                            "test_dual_pool_mode_a.T.test_ok",
                            "test_dual_pool_mode_a.T.test_env_skipped",
                        ]
                    }
                },
            }), encoding="utf-8")
            env = {**os.environ, "GX_RUN_SUITES_ORDER": "dual_pool"}
            proc = subprocess.run(
                ["bash", str(mini_root / "acceptance" / "run_suites.sh"),
                 "--station-release-gate", "--gate-manifest", str(mini_gate), str(logdir)],
                cwd=str(mini_root), env=env, capture_output=True, text=True,
            )
            self.assertNotEqual(proc.returncode, 0, f"Expected non-zero exit when required test skips:\n{proc.stdout}\n{proc.stderr}")
            summary = json.loads((logdir / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["station_release_gate"]["status"], "FAIL")
            viols = summary["station_release_gate"]["violations"]
            self.assertEqual(len(viols), 1)
            self.assertEqual(viols[0]["test_id"], "test_dual_pool_mode_a.T.test_env_skipped")
            self.assertEqual(viols[0]["status"], "env_unexecuted")

    def test_run_suites_station_release_gate_passes_when_required_tests_execute_and_pass(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gx-v21-gate-pos-") as tmp:
            logdir = Path(tmp) / "logs"
            env = {**os.environ, "GX_RUN_SUITES_ORDER": "dual_pool"}
            proc = subprocess.run(
                ["bash", str(RUN_SUITES), "--station-release-gate", str(logdir)],
                cwd=str(ROOT), env=env, capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            summary = json.loads((logdir / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["status"], "PASS")
            self.assertEqual(summary["station_release_gate"]["status"], "PASS")
            self.assertEqual(summary["station_release_gate"]["violations"], [])


if __name__ == "__main__":
    unittest.main()
