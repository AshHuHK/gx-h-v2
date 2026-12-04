"""ColabFold process status, relaxation outcome and retained attachments must agree."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = (Path(__file__).resolve().parents[1] / "plugins/installed/org.gx.model-colabfold/1.2.0"
          / "job-scripts/colabfold_af2_fold.py")
EXHAUSTED = "ValueError: Minimization failed after 100 attempts."
NORMAL = "INFO /models/amber_minimize.py: Applying Amber relaxation."


def coordinate_text(chains):
    residues = {"A": "ALA", "G": "GLY"}
    rows = []
    for chain_id, sequence in zip("AB", chains):
        for index, aa in enumerate(sequence, 1):
            rows.append(f"ATOM  {len(rows)+1:5d}  CA  {residues[aa]} {chain_id}{index:4d}    "
                        f"{index:8.3f}{1.:8.3f}{2.:8.3f}{1.:6.2f}{90.:6.2f}           C\n")
    return "".join(rows)


class AmberStatus(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        params = self.work / "params"
        params.mkdir()
        for name in ("download_finished.txt", "download_complexes_multimer_v3_finished.txt"):
            (params / name).touch()
        (self.work / "colabfold_batch").touch()
        spec = importlib.util.spec_from_file_location("amber_status_fixture", SCRIPT)
        self.wrapper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.wrapper)
        self.enterContext(patch.object(self.wrapper, "verify_all_af2_weights", return_value=[]))
        self.enterContext(patch.object(sys, "executable", str(self.work / "python")))
        self.enterContext(patch.object(subprocess, "check_output", return_value="{}"))
        self.out = self.work / "out"

    def run_wrapper(self, *, log, relaxed=True, unrelaxed=True, request_relax=True, complex_a3m=False,
                    observed_chains=None):
        expected = ("AGA", "GG") if complex_a3m else ("AGAGA",)
        source = self.work / ("input.a3m" if complex_a3m else "input.fasta")
        source.write_text(("#3,2\t1,1\n" if complex_a3m else "") + ">query\n" + "".join(expected) + "\n")
        model = "alphafold2_multimer_v3" if complex_a3m else "alphafold2_ptm"
        slot = "rank_001_" + model + "_model_1_seed_000"
        observed = expected if observed_chains is None else observed_chains

        def upstream(argv, stdout, **kwargs):
            directory = Path(argv[-1])
            for state, present in (("relaxed", relaxed), ("unrelaxed", unrelaxed)):
                if present:
                    (directory / f"query_{state}_{slot}.pdb").write_text(coordinate_text(observed))
            (directory / f"query_scores_{slot}.json").write_text(json.dumps({"plddt": [90] * sum(map(len, observed))}))
            stdout.write(log + "\n")
            return subprocess.CompletedProcess(argv, 0)

        args = [str(SCRIPT), "--input", str(source), "--msa-a3m", str(source), "--data-dir", str(self.work),
                "--model-type", "auto", "--num-models", "1", "--num-recycles", "1", "--num-seeds", "1",
                "--random-seed", "0", "--amber-relax", str(request_relax), "--use-gpu-relax", "false",
                "--out", str(self.out)]
        with patch.object(sys, "argv", args), patch.object(subprocess, "run", side_effect=upstream):
            return self.wrapper.main()

    def test_terminal_minimization_error_overrides_exit_zero_and_existing_relaxed_rank(self):
        with self.assertRaises(self.wrapper.Refused):
            self.run_wrapper(log=EXHAUSTED, complex_a3m=True)
        self.assertFalse((self.out / "inference.json").exists())
        self.assertFalse((self.out / "ranked_0.pdb").exists())
        receipt = json.loads((self.out / "unrelaxed-references.json").read_text())
        self.assertEqual(receipt["relaxation"], "FAILED")
        ref, = receipt["structures"]
        self.assertEqual((self.out / ref["path"]).read_text(), coordinate_text(("AGA", "GG")))

    def test_module_name_in_ordinary_log_keeps_valid_relaxed_rank(self):
        self.assertEqual(self.run_wrapper(log=NORMAL, complex_a3m=True), 0)
        record = json.loads((self.out / "inference.json").read_text())
        self.assertTrue(record["is_complex"])
        self.assertEqual(record["best"]["state"], "relaxed")
        self.assertFalse((self.out / "unrelaxed-references.json").exists())

    def test_no_coordinates_yields_neither_inference_nor_reference(self):
        with self.assertRaises(self.wrapper.Refused):
            self.run_wrapper(log=EXHAUSTED, relaxed=False, unrelaxed=False)
        self.assertFalse((self.out / "inference.json").exists())
        self.assertFalse((self.out / "unrelaxed-references.json").exists())

    def test_missing_relaxed_rank_and_incorrect_chain_boundaries(self):
        with self.assertRaises(self.wrapper.Refused):
            self.run_wrapper(log=NORMAL, complex_a3m=True, relaxed=False, observed_chains=("AG", "AGG"))
        self.assertFalse((self.out / "inference.json").exists())
        self.assertFalse((self.out / "unrelaxed-references.json").exists())

    def test_without_requested_relaxation_a_normal_unrelaxed_rank_succeeds(self):
        self.assertEqual(self.run_wrapper(log=NORMAL, request_relax=False, relaxed=False), 0)
        record = json.loads((self.out / "inference.json").read_text())
        self.assertEqual(record["best"]["state"], "unrelaxed")
        self.assertFalse((self.out / "unrelaxed-references.json").exists())
