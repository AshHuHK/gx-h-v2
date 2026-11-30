"""af3_fold must count chains, not manifest entries, on both sides of its echo check.

Measured gap this closes. On 2026-11-30 a genuine four-chain prediction was reported FAILED
by af3-fold's own echo check (Job gxj_01m8nqtt6bf44kpmyc, 468 tokens, 265.8 s). Handed four
identical protein chains as four entries, upstream AlphaFold 3 echoes its data.json back with
them collapsed into a single entry carrying `"id": ["A","B","C","D"]` -- its canonical form
for identical sequences. The check compared `len(supplied)` with `len(echoed)`, counted
entries rather than chains, and so compared 4 against 1 while the structure it had just
written carried 468 tokens across chains A-D with four chain_ptm values and a cross-chain
iptm of 0.12.

Why no earlier layer caught it: the acceptance only ever folded a monomer, where `id` is a
string and both sides count 1. The guard was wrong only in the regime nobody had run.

This test imports the job script FROM A COPY. Importing it in place would make CPython write
`job-scripts/__pycache__/af3_fold.cpython-311.pyc` into the plugin directory, and the package
digest includes it, so the plugin would then fail admission with `package digest mismatch`
while `plugin verify` in this tree still reported OK.
"""
import importlib.util
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
JOB_SCRIPTS = ROOT / "gx-h/plugins/installed/org.gx.model-af3/1.0.0/job-scripts"
SCRIPT = JOB_SCRIPTS / "af3_fold.py"
SEARCH_SCRIPT = JOB_SCRIPTS / "af3_search.py"


def load_from_copy(script=SCRIPT):
    """Import a job script from a temporary copy, leaving the plugin directory untouched."""
    staging = tempfile.mkdtemp()
    target = Path(staging) / f"{script.stem}_under_test.py"
    shutil.copyfile(script, target)
    spec = importlib.util.spec_from_file_location(target.stem, target)
    module = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode = True
    spec.loader.exec_module(module)
    return module, staging


class Af3ChainCounting(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.module, cls._staging = load_from_copy()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls._staging, ignore_errors=True)

    def setUp(self):
        self.chain_features = self.module.chain_features

    def test_a_list_of_ids_counts_as_that_many_chains(self):
        """Upstream's canonical echo for identical chains must count as four, not one."""
        echoed = {"sequences": [{"protein": {"id": ["A", "B", "C", "D"], "sequence": "M" * 117,
                                             "unpairedMsa": ">q\nM\n", "pairedMsa": "",
                                             "templates": [1, 2, 3, 4]}}]}
        rows = self.chain_features(echoed)
        self.assertEqual(len(rows), 4, rows)
        self.assertEqual([row["id"] for row in rows], ["A", "B", "C", "D"], rows)

    def test_a_single_string_id_still_counts_as_one_chain(self):
        """The monomer path, which is what every passing acceptance run so far exercised."""
        rows = self.chain_features(
            {"sequences": [{"protein": {"id": "A", "sequence": "M" * 117,
                                        "unpairedMsa": ">q\nM\n", "pairedMsa": "",
                                        "templates": []}}]})
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["id"], "A", rows)

    def test_the_two_canonical_forms_of_one_assembly_agree(self):
        """The actual defect: four entries in, one collapsed entry back, same chain count.

        This is the comparison af3_fold's echo check makes. If these two disagree again, a
        correct homo-oligomer prediction is reported as a failure.
        """
        chain = {"sequence": "M" * 117, "unpairedMsa": ">q\nM\n", "pairedMsa": "",
                 "templates": [1, 2, 3, 4]}
        supplied = {"sequences": [{"protein": {**chain, "id": letter}}
                                  for letter in ("A", "B", "C", "D")]}
        echoed = {"sequences": [{"protein": {**chain, "id": ["A", "B", "C", "D"]}}]}
        self.assertEqual(len(self.chain_features(supplied)),
                         len(self.chain_features(echoed)),
                         "the echo check would refuse a correct four-chain prediction")

    def test_a_genuinely_dropped_chain_is_still_a_mismatch(self):
        """The other direction. Counting chains must not make the check unable to fire."""
        chain = {"sequence": "M" * 117, "unpairedMsa": ">q\nM\n", "pairedMsa": "",
                 "templates": []}
        supplied = {"sequences": [{"protein": {**chain, "id": letter}}
                                  for letter in ("A", "B", "C", "D")]}
        lost_one = {"sequences": [{"protein": {**chain, "id": ["A", "B", "C"]}}]}
        self.assertNotEqual(len(self.chain_features(supplied)),
                            len(self.chain_features(lost_one)),
                            "a dropped chain must still be reported")

    def test_importing_the_script_left_no_bytecode_in_the_plugin(self):
        """The rule this file's own machinery exists to respect."""
        cache = SCRIPT.parent / "__pycache__"
        self.assertFalse(
            cache.exists(),
            f"{cache} exists: importing plugin code wrote bytecode into the package, and the "
            f"package digest includes it, so admission will now report a digest mismatch")


class Af3SearchChainCounting(unittest.TestCase):
    """The same question one step earlier in the chain.

    af3_search compares `chains_requested` against `chains_reported` and reports a problem
    when they differ, so both must count chains. It also names each per-chain alignment
    `msa/<id>.a3m`: with a list taken as a single value that filename becomes
    "msa/['A', 'B', 'C', 'D'].a3m", which no consumer could ask for. Nothing downstream reads
    those per-chain files yet, so this would have stayed quiet.
    """
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.module, cls._staging = load_from_copy(SEARCH_SCRIPT)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls._staging, ignore_errors=True)

    def test_the_two_spellings_of_one_assembly_count_the_same(self):
        chain = {"sequence": "M" * 117}
        separate = {"sequences": [{"protein": {**chain, "id": letter}}
                                  for letter in ("A", "B", "C", "D")]}
        collapsed = {"sequences": [{"protein": {**chain, "id": ["A", "B", "C", "D"]}}]}
        self.assertEqual(self.module.chain_count(separate), 4)
        self.assertEqual(self.module.chain_count(collapsed), 4,
                         "a request using upstream's collapsed spelling would be reported as a "
                         "chain-count mismatch against its own search output")

    def test_a_monomer_counts_one(self):
        self.assertEqual(
            self.module.chain_count({"sequences": [{"protein": {"id": "A", "sequence": "M"}}]}), 1)

    def test_a_mixed_document_counts_every_chain(self):
        document = {"sequences": [{"protein": {"id": ["A", "B"], "sequence": "M"}},
                                  {"rna": {"id": "C", "sequence": "AUG"}},
                                  {"protein": {"id": "D", "sequence": "M"}}]}
        self.assertEqual(self.module.chain_count(document), 4)

    def test_importing_the_search_left_no_bytecode_in_the_plugin(self):
        cache = SEARCH_SCRIPT.parent / "__pycache__"
        self.assertFalse(cache.exists(), f"{cache} exists: the package digest now differs")


if __name__ == "__main__":
    unittest.main()
