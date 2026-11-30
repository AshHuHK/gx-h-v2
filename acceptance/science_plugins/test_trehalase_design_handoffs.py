"""Check the two identity-sensitive transfers in the trehalose design workflow."""
import hashlib
import itertools
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[2]
HARNESS = ROOT / "gx-h"
PLUGINS = HARNESS / "plugins/installed"
DESIGN = PLUGINS / "org.gx.food-trehalase-design/1.0.0"
STABILITY = PLUGINS / "org.gx.glycosidase-stability/1.1.0"
ACTIVITY = PLUGINS / "org.gx.glycosidase-activity/1.1.0"
ASSETS = HARNESS / "var/science-assets"
RANKING = ASSETS / "yeast-archive/features/horizyn-1-inf/acceptance/32676/ranked.tsv"
SEARCH = ROOT / "acceptance/science_plugins/enzyme_mining/author-live/horizyn1-author-search-report.json"
FASTA_READER = ASSETS / "enzyme-native-v2/adapters/scientific/enzyme_horizyn_yeast/select_panel.py"


def read(path):
    return json.loads(path.read_bytes())


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def invoke(name, inputs, out):
    entry = read(DESIGN / f"methods/{name}.json")
    manifest = entry["manifest"]
    paths = {"{env.python}": sys.executable, "{entry_script}": DESIGN / entry["entry_script"], "{out.dir}": out}
    paths.update({"{in." + key + "}": path for key, path in inputs.items()})
    paths.update({"{data." + str(i) + "}": path.replace("{harness}", str(HARNESS))
                  for i, path in enumerate(manifest["required_data"])})
    return subprocess.run([paths.get(arg, arg) for arg in manifest["entry"]["argv_template"]],
                          capture_output=True, text=True, timeout=120)


class TrehalaseDesignHandoffs(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)

    @unittest.skipUnless(RANKING.is_file(), "Mount the frozen Horizyn and Swiss-Prot assets.")
    def test_complete_ranking_to_same_s288c_sequences(self):
        out = self.work / "selected"
        result = invoke("shortlist", {"ranking": RANKING, "search": SEARCH}, out)
        self.assertEqual(result.returncode, 0, result.stderr)
        report, query = read(out / "report.json"), read(out / "query.json")
        self.assertEqual((report["query_rhea_id"], report["taxid"]), (32676, 559292))
        self.assertEqual((report["n_author_scored"], report["n_s288c_reference"],
                          report["n_s288c_exact_sequence_matches"], report["n_s288c_sequence_mismatch"],
                          report["n_s288c_absent_from_author"]), (216132, 6733, 1266, 0, 5467))
        self.assertEqual(report["ranking_tsv_sha256"], digest(RANKING))
        self.assertEqual(report["search_report_sha256"], digest(SEARCH))
        identities = [(r["rank"], r["global_rank"], r["accession"], r["length"], r["sequence_sha256"])
                      for r in report["ranking"]]
        self.assertEqual(identities, [
            (1, 16, "P48016", 1211, "aa75d1f45e4bed990b303bf30562dafefbfc0536c58b36fca319905ee9d0c411"),
            (2, 35, "P32356", 751, "2a7c15974d2c490d8e7f2b6c8f03c389a6ab330535f65de5fd1c85336b4a3c9b"),
        ])
        self.assertEqual(query, {"rhea_id": 32676, "source_pool": "s288c", "accessions": ["P48016", "P32356"],
                                 "top_k": read(SEARCH)["top_k"]})

    @unittest.skipUnless(RANKING.is_file(), "Mount the frozen Horizyn and Swiss-Prot assets.")
    def test_shortlist_rejects_prefix_even_when_all_its_top_hits_are_present(self):
        truncated, out = self.work / "truncated.tsv", self.work / "selected"
        with RANKING.open() as stream:
            truncated.write_text("".join(itertools.islice(stream, 101)))
        result = invoke("shortlist", {"ranking": truncated, "search": SEARCH}, out)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ranked file omits", result.stderr)
        self.assertFalse((out / "query.json").exists())

    @unittest.skipUnless(FASTA_READER.is_file(), "Mount the local FASTA reader.")
    def test_matching_accession_with_different_sequence_is_excluded(self):
        yeast, author, source = [self.work / name for name in ("yeast.fa", "author.fa", "source.json")]
        yeast.write_text(">A1 SV=2\nACDE\n>B2 SV=1\nFGHI\n")
        author.write_text(">A1\nACDF\n>B2\nFGHI\n")
        expected = {"taxid": 559292, "pool_id": "test-s288c", "pool_sha256": digest(yeast), "pool_count": 2}
        source.write_text(json.dumps(expected))
        args = SimpleNamespace(fasta_reader=FASTA_READER, yeast_fasta=yeast, author_fasta=author, yeast_source=source)
        pools = {"s288c": ("test-s288c", digest(yeast)), "horizyn_author": ("test-author", digest(author))}
        check = runpy.run_path(str(DESIGN / "job-scripts/shortlist.py"))["yeast_sequences"]
        _, _, ranked_ids, exact, mismatched = check(args, {"pool_sha256": digest(author)}, {"POOLS": pools})
        self.assertEqual((ranked_ids, exact, mismatched), ({"A1", "B2"}, {"B2"}, ["A1"]))

    def assay_inputs(self):
        ref = read(STABILITY / "parents.json")["parents"]["P32356"]
        sequence = ref["sequence"]
        structure = ref["structures"][0]
        parent = {"schema": "gx.food_trehalase_parent/1", "accession": "P32356", "rhea_id": 32676,
                  "sequence_sha256": hashlib.sha256(sequence.encode("ascii")).hexdigest(), "chain": structure["chain"],
                  "structure_sha256": structure["sha256"],
                  "conditions": {"target_temperature_c": 60, "ph": 7, "hold_minutes": 30}}
        position = structure["reference_start"]
        wt = sequence[position - 1]
        mutant = "G" if wt == "A" else "A"
        panel = {"schema": "gx.glycosidase_stability_panel/1", "parent_id": "P32356", "chain": parent["chain"],
                 "sequence_sha256": parent["sequence_sha256"], "variants": [
                     {"id": f"{wt}{position}{mutant}", "position": position, "wild_type": wt, "mutant": mutant}]}
        return parent, panel

    def write_assay_inputs(self, parent, panel):
        paths = {"parent": self.work / "parent.json", "panel": self.work / "panel.json"}
        for role, doc in (("parent", parent), ("panel", panel)):
            paths[role].write_text(json.dumps(doc) + "\n")
        return paths

    def test_assay_materials_keep_panel_conditions_and_unmeasured_status(self):
        parent, panel = self.assay_inputs()
        paths = self.write_assay_inputs(parent, panel)
        out = self.work / "materials"
        result = invoke("assay", paths, out)
        self.assertEqual(result.returncode, 0, result.stderr)
        assay = out / "assay.json"
        self.assertEqual(read(assay), {"schema": "gx.glycosidase_activity_assay/1", "parent_id": "P32356",
                                       "substrate_id": "CHEBI:16551", "temperature_c": 60, "ph": 7, "duration_minutes": 30})
        report = read(out / "report.json")
        self.assertEqual((report["conditions"], report["n_variants"], report["n_observed_pairs"]),
                         (parent["conditions"], 1, 0))
        stability, activity = [read(out / f"{kind}-measurements.json") for kind in ("stability", "activity")]
        self.assertEqual(stability["sequence_sha256"], parent["sequence_sha256"])
        self.assertEqual(activity["assay_sha256"], digest(assay))
        self.assertEqual(report["assay_sha256"], activity["assay_sha256"])
        for doc in (stability, activity):
            self.assertEqual((doc["parent_id"], doc["panel_sha256"], doc["cohorts"]), ("P32356", digest(paths["panel"]), []))
        prepare = runpy.run_path(str(ACTIVITY / "activity.py"))["prepare"]
        context, sequences = prepare(paths["panel"], assay, STABILITY / "parents.json")
        self.assertEqual(context["assay_sha256"], report["assay_sha256"])
        self.assertEqual(context["panel_sha256"], digest(paths["panel"]))
        variant, = panel["variants"]
        self.assertEqual(set(sequences), {"WT", variant["id"]})
        self.assertEqual([i + 1 for i, (w, m) in enumerate(zip(sequences["WT"], sequences[variant["id"]], strict=True))
                          if w != m], [variant["position"]])

    def test_assay_rejects_crossed_parent_sequence_or_structure(self):
        for label, parent_changes, panel_changes, error in (
            ("mixed parent", {"accession": "Q72LF2"}, {}, "same reaction, parent, sequence and chain"),
            ("wrong sequence", {"sequence_sha256": "0" * 64}, {"sequence_sha256": "0" * 64}, "registered parent"),
            ("wrong structure", {"structure_sha256": "0" * 64}, {}, "selected structure"),
        ):
            with self.subTest(label=label):
                parent, panel = self.assay_inputs()
                paths = self.write_assay_inputs(parent | parent_changes, panel | panel_changes)
                out = self.work / label
                result = invoke("assay", paths, out)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(error, result.stderr)
                self.assertFalse((out / "assay.json").exists())
