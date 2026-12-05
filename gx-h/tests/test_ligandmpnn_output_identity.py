"""Consumer controls using a prewritten FASTA return, with no model inference."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from gx_core.p0 import sci_verification
from tests.test_phase1_commit1c import _make_two_chain_cif


class LigandOutputIdentity(unittest.TestCase):
    def test_derived_sequence_and_declared_locks_follow_the_actual_parent(self):
        plugins = Path(__file__).resolve().parents[1] / "plugins/installed"
        script = plugins / "org.gx.seq-ligandmpnn/1.0.1/job-scripts/ligandmpnn_design.py"
        module_spec = importlib.util.spec_from_file_location("ligand_output_identity", script)
        worker = importlib.util.module_from_spec(module_spec)
        module_spec.loader.exec_module(worker)
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            source = _make_two_chain_cif(work / "format-control.cif", "GAST", "ESNQG")
            motif = work / "control.json"
            motif.write_text(json.dumps({
                "schema": "gx.catalytic_motif/1", "motif_id": "format-control",
                "catalytic_residues": [{"chain": "B", "auth_seq_id": 3, "aa": "N"}],
            }))
            controls = [
                ("GAST:ESNQG", "GAST:EANQG", None),
                ("GAST:ESNQG", "GATT:EANQG", "changed protected chain A"),
                ("GAST:ESNQG", "GAST:EAQQG", "mutated locked catalytic residue"),
                ("ESNQG", "EANQG", None),
            ]
            for index, (native, sample, error) in enumerate(controls):
                out = work / str(index)

                def replay(argv, **kwargs):
                    args = dict(zip(argv[3::2], argv[4::2]))
                    self.assertEqual(args["--chains_to_design"], "B")
                    self.assertEqual(args["--fixed_residues"], "B3")
                    self.assertTrue(Path(args["--pdb_path"]).is_file())
                    seqs = Path(args["--out_folder"]) / "seqs"
                    seqs.mkdir()
                    (seqs / "input.fa").write_text(f">native\n{native}\n>sample\n{sample}\n")
                    return subprocess.CompletedProcess(argv, 0, "", "")

                argv = [str(script), "--structure", str(source), "--catalytic-motif", str(motif),
                        "--shared", str(plugins / "org.gx.enzyme-panel/1.0.0/enzyme_panel_lib.py"),
                        "--ligandmpnn-run", str(work / "replay"), "--checkpoint-ligand", "unused",
                        "--checkpoint-protein", "unused", "--design-chain", "B", "--out", str(out)]
                with self.subTest(native=native, sample=sample), patch.object(sys, "argv", argv), \
                     patch.object(sys, "path", list(sys.path)), patch.object(worker.subprocess, "run", replay), \
                     redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                    if error:
                        with self.assertRaisesRegex(RuntimeError, error):
                            worker.main()
                        self.assertFalse((out / "candidate-cohort.json").exists())
                    else:
                        worker.main()
                        cohort = json.loads((out / "candidate-cohort.json").read_bytes())
                        self.assertTrue(sci_verification.validate_science_io_document(cohort)["valid"])
                        record, = cohort["candidates"]
                        self.assertEqual(record["sequence"], "EANQG")
                        self.assertEqual(record["evaluation_lineage"]["input_structure_sha256"],
                                         hashlib.sha256(source.read_bytes()).hexdigest())
