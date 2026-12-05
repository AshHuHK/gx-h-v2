"""Sealed, SHA-bound worker inputs for declared target chains and historical replay."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from gx_core.p0.sci_verification import validate_science_io_document
from tests.test_declared_consumer_preflight import EDGE_A, FIXTURES, GX, TWO_CHAINS, module_at


def run_closure(package, source, chain, workspace):
    spec = {"schema": "gx.target_spec/1", "target_id": "chain-control",
            "entities": [{"role": "target", "chain": chain}],
            "design_constraints": {"chemistry": "head_to_tail_amide"},
            "structure": {"format": "mmcif", "artifact_ref": "original.cif",
                          "sha256": hashlib.sha256(source).hexdigest()}}
    assert validate_science_io_document(spec)["valid"]
    (workspace / "original.cif").write_bytes(source)
    (workspace / "target-spec.json").write_text(json.dumps(spec))
    subprocess.run([sys.executable, "-I", "-B", str(package / "job-scripts/closure_check.py"),
                    "--structure", "original.cif", "--target-spec", "target-spec.json",
                    "--controls", str(FIXTURES / "cyclic_closure_controls"), "--out", "out"],
                   cwd=workspace, capture_output=True, text=True, check=True)
    cohort = json.loads((workspace / "out/candidate-cohort.json").read_bytes())
    assert validate_science_io_document(cohort)["valid"]
    candidate, = cohort["candidates"]
    assert candidate["structure"]["sha256"] == spec["structure"]["sha256"]
    assert candidate["closure"]["target_spec_sha256"] == hashlib.sha256((workspace / "target-spec.json").read_bytes()).hexdigest()
    return cohort


def science_digest(cohort):
    # Only the per-execution clock and clock-derived cohort label vary between identical replays.
    body = {key: value for key, value in cohort.items() if key not in ("timing", "cohort_id")}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


class ClosureTargetScope(unittest.TestCase):
    packages = GX / "plugins/installed/org.gx.macrocycle-closure"
    single = FIXTURES / "6ben/6BEN.cif"
    pair = (TWO_CHAINS + EDGE_A + "#\n").encode()

    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_declared_target_z_absent_from_sha_bound_chain_a(self):
        package = self.packages / "1.0.3"
        cohort = run_closure(package, self.single.read_bytes(), "Z", self.work)
        candidate, = cohort["candidates"]
        result = candidate["closure"]
        self.assertEqual((result["status"], result["source_chain"], result["measured"], result["closed"]),
                         ("UNASSESSED", None, None, None))
        self.assertIn("Z", result["why"])
        self.assertEqual(candidate["verdicts"]["geometry_verdict"], "UNASSESSED")
        self.assertEqual((candidate["scores"], candidate["filters"], cohort["denominators"]["evaluated"]), ([], [], 0))
        self.assertEqual(module_at(package / "plugin.py").project(cohort)["status"], "UNASSESSED")

    def test_declared_receptor_a_with_unique_candidate_p(self):
        cohort = run_closure(self.packages / "1.0.3", self.pair, "A", self.work)
        closure = cohort["candidates"][0]["closure"]
        self.assertEqual((closure["source_chain"], closure["measured"], closure["closed"]), ("P", 1.346, True))
        self.assertEqual(cohort["denominators"]["evaluated"], 1)

    def test_explicit_historical_worker_with_current_shared_library(self):
        # Full scientific payload digests from isolated @3 at git commit 04052219.
        for data, target, expected in [(self.single.read_bytes(), "Z", "a7a13109ad3703723f79af0ecfc4b62610dd763cc5eeb36de96ab8d858c4276a"),
                                       (self.pair, "A", "981706eb73611eda8fe3b87a70c47f78898b44e5b90ab4efe4e8804649c2af60")]:
            with self.subTest(target=target):
                cohort = run_closure(self.packages / "1.0.2", data, target, self.work)
                self.assertEqual(cohort["produced_by"]["capability"], "macrocycle-closure-check@3")
                self.assertEqual(science_digest(cohort), expected)
