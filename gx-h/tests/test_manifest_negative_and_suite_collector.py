"""Declared negative numeric manifest parameters and warning-resilient suite outcome collection."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from gx_core.capabilities import manifest
from gx_core.errors import SchemaInvalid


REPO_ROOT = Path(__file__).resolve().parents[2]
RUN_SUITES = REPO_ROOT / "acceptance" / "run_suites.sh"
MACROCYCLE_METHOD = (
    REPO_ROOT
    / "gx-h/plugins/installed/org.gx.eval-cards.macrocycle/1.0.0/methods/eval-macrocycle-interface-developability.json"
)


class ManifestNegativeParametersAndSuiteCollector(unittest.TestCase):
    def test_declared_numeric_negative_parameter_survives_coercion_admission_and_launch_plan(self):
        doc = json.loads(MACROCYCLE_METHOD.read_text(encoding="utf-8"))
        m = doc["manifest"]
        self.assertEqual(m["parameter_defaults"]["max_ddg_reu"], -15.0)
        self.assertTrue(manifest.allows_negative_number(m, "max_ddg_reu"))
        self.assertFalse(manifest.allows_negative_number(m, "binder_chain"))

        # Direct coercion & manifest inspection on the exact installed signed JSON.
        self.assertEqual(manifest.coerce_parameter("max_ddg_reu", -15.0, whole_token=True), "-15.0")
        self.assertEqual(
            manifest.coerce_parameter("max_ddg_reu", "-22.5", whole_token=True, allow_negative_number=True),
            "-22.5",
        )

        # Full admission & launch_plan resolution on a complete manifest bundle.
        env = manifest.EnvView(env_id="gx-rosetta-mcp", python="/usr/bin/python3", binaries={}, prefix=None)
        script_rel = "plugins/installed/org.gx.eval-cards.macrocycle/1.0.0/" + doc["entry_script"]
        full_manifest = {**m, "weights": list(m.get("weights") or ()), "required_data": list(m.get("required_data") or ())}
        bundle = {
            "manifest": full_manifest,
            "entry_script": {
                "path": script_rel,
                "sha256": m["source"]["sha256"],
                "artifact_ref": "gxa_test_script",
            },
        }
        self.assertEqual(manifest.bundle_problems(bundle), [])
        plan_default = manifest.launch_plan(
            bundle,
            env,
            inputs={"structure": "/tmp/s.cif", "target_spec": "/tmp/t.json"},
            out_dir="/tmp/out",
            parameters={},
        )
        idx = plan_default.argv.index("--max-ddg-reu")
        self.assertEqual(plan_default.argv[idx + 1], "-15.0")

        plan_override = manifest.launch_plan(
            bundle,
            env,
            inputs={"structure": "/tmp/s.cif", "target_spec": "/tmp/t.json"},
            out_dir="/tmp/out",
            parameters={"max_ddg_reu": "-18.25"},
        )
        idx2 = plan_override.argv.index("--max-ddg-reu")
        self.assertEqual(plan_override.argv[idx2 + 1], "-18.25")

    def test_option_flag_injection_and_non_numeric_negatives_remain_refused(self):
        doc = json.loads(MACROCYCLE_METHOD.read_text(encoding="utf-8"))
        m = doc["manifest"]
        env = manifest.EnvView(env_id="gx-rosetta-mcp", python="/usr/bin/python3", binaries={}, prefix=None)
        script_rel = "plugins/installed/org.gx.eval-cards.macrocycle/1.0.0/" + doc["entry_script"]
        full_manifest = {**m, "weights": list(m.get("weights") or ()), "required_data": list(m.get("required_data") or ())}
        bundle = {
            "manifest": full_manifest,
            "entry_script": {
                "path": script_rel,
                "sha256": m["source"]["sha256"],
                "artifact_ref": "gxa_test_script",
            },
        }

        for bad in ("--evil", "-x", "-15 --evil", "-inf", "-nan", float("-inf"), float("nan"), "-15.0\n--evil"):
            with self.subTest(bad=bad):
                with self.assertRaises(SchemaInvalid):
                    manifest.coerce_parameter("max_ddg_reu", bad, whole_token=True, allow_negative_number=True)
                with self.assertRaises(SchemaInvalid):
                    manifest.launch_plan(
                        bundle,
                        env,
                        inputs={"structure": "/tmp/s.cif", "target_spec": "/tmp/t.json"},
                        out_dir="/tmp/out",
                        parameters={"max_ddg_reu": bad},
                    )

        # String-typed or undeclared negative values without allow_negative_number stay refused.
        for bad_str in ("--evil", "-x", "-15.0"):
            with self.subTest(bad_str=bad_str):
                with self.assertRaises(SchemaInvalid):
                    manifest.coerce_parameter("some_string_param", bad_str, whole_token=True)
        with self.assertRaises(SchemaInvalid):
            manifest.coerce_parameter("binder_chain", -15.0, whole_token=True, allow_negative_number=False)

    def test_run_suites_sh_collects_warning_split_and_docstring_split_outcomes_under_station_gate(self):
        tid_req2 = (
            "acceptance.science_plugins.test_repair_v21_gate11_and_bundle."
            "RepairV21Gate11AndBundleTests."
            "test_req2_export_bundle_redaction_offline_replay_and_strict_isolation_block"
        )
        tid_doc = "acceptance.science_plugins.test_demo.Demo.test_doc_warning_split"
        tid_sub_fail = "acceptance.science_plugins.test_demo.Demo.test_subtest_fail"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "mini_repo"
            (root / "acceptance" / "science_plugins").mkdir(parents=True)
            copied_sh = root / "acceptance" / "run_suites.sh"
            shutil.copy2(RUN_SUITES, copied_sh)
            copied_sh.chmod(0o755)

            (root / "acceptance" / "science_plugins" / "regressions.py").write_text(
                "import sys\n"
                f"print('test_req2_export_bundle_redaction_offline_replay_and_strict_isolation_block ({tid_req2}) ... "
                "/opt/py/tarfile.py:123: DeprecationWarning: Python 3.14 will default to filter=data')\n"
                "print('  tf.extractall(path)')\n"
                "print('ok')\n"
                f"print('test_doc_warning_split ({tid_doc})')\n"
                "print('Verify docstring line ... /opt/py/warnings.py:10: UserWarning: noisy')\n"
                "print('  do_work()')\n"
                "print('ok')\n"
                "print('Ran 2 tests in 0.010s')\n"
                "print('')\n"
                "print('OK')\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )
            gate = Path(tmp) / "gate.json"
            gate.write_text(
                json.dumps({
                    "schema": "gx.station_release_gate/1",
                    "suites": {"science_plugins": {"required_tests": [tid_req2, tid_doc]}},
                }),
                encoding="utf-8",
            )
            logdir = Path(tmp) / "logs_pass"
            proc = subprocess.run(
                ["bash", str(copied_sh), "--station-release-gate", "--gate-manifest", str(gate), str(logdir)],
                cwd=str(root),
                env={**os.environ, "GX_RUN_SUITES_ORDER": "science_plugins"},
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            summary = json.loads((logdir / "summary.json").read_text(encoding="utf-8"))
            sp = json.loads((logdir / "science_plugins.summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["status"], "PASS")
            self.assertEqual(summary["station_release_gate"]["status"], "PASS")
            self.assertEqual(summary["station_release_gate"]["violations"], [])
            self.assertEqual(sp["test_outcomes"][tid_req2], {"status": "ok"})
            self.assertEqual(sp["test_outcomes"][tid_doc], {"status": "ok"})

            # Negative check: subTest failure is NEVER silently converted to ok.
            (root / "acceptance" / "science_plugins" / "regressions.py").write_text(
                "import sys\n"
                f"print('test_subtest_fail ({tid_sub_fail}) ... ')\n"
                f"print(\"  test_subtest_fail ({tid_sub_fail}) (case='a') ... FAIL\")\n"
                f"print(\"  test_subtest_fail ({tid_sub_fail}) (case='b') ... ok\")\n"
                "print('Ran 1 test in 0.010s')\n"
                "print('')\n"
                "print('FAILED (failures=1)')\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            gate_fail = Path(tmp) / "gate_fail.json"
            gate_fail.write_text(
                json.dumps({
                    "schema": "gx.station_release_gate/1",
                    "suites": {"science_plugins": {"required_tests": [tid_sub_fail]}},
                }),
                encoding="utf-8",
            )
            logdir_fail = Path(tmp) / "logs_fail"
            proc_fail = subprocess.run(
                ["bash", str(copied_sh), "--station-release-gate", "--gate-manifest", str(gate_fail), str(logdir_fail)],
                cwd=str(root),
                env={**os.environ, "GX_RUN_SUITES_ORDER": "science_plugins"},
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc_fail.returncode, 0)
            sp_fail = json.loads((logdir_fail / "science_plugins.summary.json").read_text(encoding="utf-8"))
            self.assertEqual(sp_fail["test_outcomes"][tid_sub_fail]["status"], "failed")


if __name__ == "__main__":
    unittest.main()
