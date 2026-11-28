"""Publish only the voltage instrument that passes the public package admission command."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from acceptance.release_runtime import provision_runtime
from acceptance.harness_final.macro.test_portable_stages import deployment
from acceptance.v622.test_close import SurveyedStudy

ROOT = Path(__file__).resolve().parents[3]
PACKAGE = ROOT / "examples/plugins/sensor_calibration"
EXAMPLE = ROOT / "examples/v61-sensor-calibration"
FIXTURES = EXAMPLE / "public-controls.json"
PIN = json.loads((EXAMPLE / "package-pin.json").read_bytes())
PROVIDER = PIN["id"] + "@" + PIN["version"]


class SensorAdmission(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.live = self.work / "release"
        provision_runtime(ROOT, self.live)
        for name in ("bin", "gx-h"):
            shutil.copytree(ROOT / name, self.live / name, symlinks=True,
                            ignore=shutil.ignore_patterns("var", "__pycache__", "node_modules", "tests"))

    def cli(self, *args, expected=0):
        result = subprocess.run([sys.executable, "-B", str(self.live / "bin/gx-p0"), *map(str, args)],
                                env={**os.environ, "GX_CODEX_OFFLINE": "1"}, text=True, capture_output=True, timeout=90)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return json.loads(result.stdout) if result.stdout.strip() else {"diagnostic": result.stderr.strip()}

    def admit(self, package=PACKAGE, digest=PIN["sha256"], fixtures=FIXTURES, *, expected=0):
        return self.cli("plugin", "admit", package, "--sha256", digest, "--fixtures", fixtures, expected=expected)

    def test_incomplete_reference_is_refused_before_install(self):
        before = self.cli("plugin", "list")
        spec = json.loads(FIXTURES.read_bytes())
        missing = self.work / "missing-negative.json"
        missing.write_text(json.dumps({**spec, "cases": spec["cases"][:1]}))
        result = self.admit(fixtures=missing, expected=1)
        self.assertIn("both positive and negative", result["diagnostic"])
        spec["cases"][0]["checks"][0]["expected"] = True
        invalid = self.work / "nonnumeric.json"
        invalid.write_text(json.dumps(spec))
        result = self.admit(fixtures=invalid, expected=1)
        self.assertIn("finite expected value", result["diagnostic"])
        self.assertEqual(self.cli("plugin", "list"), before)

    def test_install_discover_reject_wrong_cause_and_measured_successor(self):
        before = self.cli("plugin", "list")
        bad_reference = json.loads(FIXTURES.read_bytes())
        # The same malformed input really fails, but the asserted cause is incorrect.
        bad_reference["cases"][-1]["expected_error"]["stderr_contains"] = "electrode disconnected"
        for case in bad_reference["cases"]:
            case["inputs"]["samples"] = str(EXAMPLE / case["inputs"]["samples"])
        invalid = self.work / "wrong-diagnostic.json"
        invalid.write_text(json.dumps(bad_reference))
        wrong_cause = self.admit(fixtures=invalid, expected=1)
        self.assertEqual([case["passed"] for case in wrong_cause["cases"]], [True, True, False])
        self.assertEqual(wrong_cause["cases"][-1]["failure"]["observed"], "nonzero_exit")
        self.assertNotIn("installed", wrong_cause)
        self.assertEqual(self.cli("plugin", "list"), before)

        accepted = self.admit()
        verified = self.cli("plugin", "verify", PROVIDER)
        self.assertTrue(accepted["passed"])
        self.assertEqual({k: accepted["installed"][k] for k in PIN}, PIN)
        self.assertEqual(verified["plugins"][0]["sha256"], PIN["sha256"])
        self.assertFalse(verified["failures"])
        active = self.cli("plugin", "list")
        repeated = self.admit()
        self.assertNotEqual(repeated["run_id"], accepted["run_id"])
        self.assertEqual([row["output_sha256"] for row in accepted["cases"][:2]],
                         [row["output_sha256"] for row in repeated["cases"][:2]])
        self.assertEqual(self.cli("plugin", "list"), active)

        # Use the same executable bytes. This successor binds its bundled positive-bias example
        # after the supplied input, so the registered negative reading is wrong.
        wrong = self.work / "successor"
        shutil.copytree(PACKAGE, wrong)
        manifest = wrong / "gx_plugin.json"
        package = json.loads(manifest.read_bytes())
        package["version"] = "1.0.1"
        manifest.write_text(json.dumps(package))
        origin = "{harness}/plugins/installed/" + package["id"] + "/" + package["version"] + "/"
        descriptor = wrong / "methods/calibration.json"
        method = json.loads(descriptor.read_bytes())
        method["manifest"]["source"]["path"] = origin + "methods/measure.py"
        method["manifest"]["entry"]["argv_template"].extend(["--samples", origin + "example.csv"])
        descriptor.write_text(json.dumps(method))
        source = (EXAMPLE / "negative.csv").read_text()
        (wrong / "example.csv").write_text(source.replace("negative,8,10", "negative,12,10")
                                                 .replace("negative,16,20", "negative,24,20"))
        digest = self.cli("plugin", "digest", wrong)["sha256"]
        rejected = self.admit(wrong, digest, expected=1)
        negative = rejected["cases"][1]
        bias = next(row for row in negative["checks"] if row["pointer"] == "/periods/0/mean_error")
        self.assertEqual((bias["expected"], bias["observed"], bias["passed"]), (-3, 3, False))
        self.assertNotIn("installed", rejected)
        self.assertEqual(self.cli("plugin", "list"), active)
        successor = package["id"] + "@" + package["version"]
        self.assertIn(successor, self.cli("plugin", "verify", successor, expected=1)["failures"])
        self.assertFalse((self.live / "gx-h/plugins/installed" / package["id"] / package["version"]).exists())
        self.assertEqual(self.cli("plugin", "verify", PROVIDER), verified)

        folder = self.work / "discovery"
        folder.mkdir()
        options = folder / "goal.json"
        options.write_text(json.dumps({"research_modules": [], "capabilities": [], "capability_collections": []}))
        self.cli("research", "--state", folder / "state", "--goal", "Compare paired voltages from a sensor.",
                 "--run-key", "catalog", "--goal-config", options, "--timeout", ".001", expected=75)
        with deployment(self.live), SurveyedStudy(folder, reopen=True) as study:
            lead = study.next_actor("run")
            results = study.call(lead, "gx_query_catalog", {"kind": "method", "query": "paired voltage"}, "lookup")
            self.assertTrue(any(row["provider"] == PROVIDER for row in results["items"]))
            card = study.call(lead, "gx_query_catalog",
                              {"kind": "method", "reference": "sensor-calibration@1", "provider": PROVIDER}, "read")
            self.assertEqual((card["installation_status"], card["execution_granted"]), ("installed", False))
            discovery = {key: card[key] for key in ("provider", "reference", "status", "installation_status", "execution_granted")}
            discovery.update(run_id=study.run_id, query="paired voltage")
        if target := os.environ.get("GX_SENSOR_ADMISSION_RECEIPT"):
            Path(target).write_text(json.dumps({"accepted": accepted, "repeated_run_id": repeated["run_id"],
                "repeated_output_sha256": [row["output_sha256"] for row in repeated["cases"][:2]],
                "discovery": discovery, "wrong_diagnostic": wrong_cause["cases"][-1], "rejected": rejected}, indent=2) + "\n")
