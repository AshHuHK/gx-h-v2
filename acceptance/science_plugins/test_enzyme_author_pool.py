"""Carry the real published-pool Horizyn hits into EzHit as a named Job output."""
from contextlib import closing
import csv
import json
import os
from pathlib import Path
import tempfile
import unittest

from acceptance.science_plugins.test_mpnn_job_path import ROOT

AUTHOR = "horizyn1-author-search@1"
EZHIT = "enzyme-ezhit@1"
REACTION = 32676
TOP_K = 2


class AuthorPoolTransfer(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("GX_ASH_PROJ_ROOT"), "Set GX_ASH_PROJ_ROOT for the published enzyme pool")
    def test_trehalose_author_hits_rescored_by_identity(self):
        from acceptance.science_plugins.enzyme_mining.jobs import start_run, dispatch, wait_outputs, read_report
        from gx_core.native_release import native_state
        from gx_core.persistence import store

        with tempfile.TemporaryDirectory(dir=os.environ.get("GX_ENZYME_JOB_WORK")) as temporary:
            work = Path(temporary)
            state = work / "state"
            query = work / "query.json"
            query.write_text(json.dumps({"rhea_id": REACTION, "source_pool": "horizyn_author", "top_k": TOP_K}))
            key = "enzyme-author-pool-transfer"
            run = start_run(state, key, "Can EzHit score the same natural proteins retrieved by Horizyn-1 for "
                            "forward trehalose hydrolysis?", [{"role": "query", "path": str(query)}], [AUTHOR, EZHIT])
            with native_state(state), closing(store.open_store(state / "gx.db")) as db:
                raw = db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0]
                original = json.loads(raw)["files"][0]["artifact_ref"]
                ops = [
                    {"op": "open_branch", "branch": "local:retrieve",
                     "hypothesis": "Published-pool hits can be scored by both methods with the same protein identities.",
                     "alternative": "Some retrieved proteins have no matching sequence for the second model.",
                     "method_family": "Natural enzyme reaction retrieval",
                     "discriminating_observation": "Verify scores and sequence digests on the same directed reaction.",
                     "stop_condition": "Both models have published their results.",
                     "budget_limits": {"job_submissions": 2, "cpu_seconds": 12000}},
                    {"op": "add_node", "node": "local:author", "branch": "local:retrieve", "capability": AUTHOR,
                     "inputs": [original], "parameters": {}, "depends_on": [],
                     "question": "Which two natural proteins rank first in this published pool?"},
                    {"op": "add_node", "node": "local:rescore", "branch": "local:retrieve", "capability": EZHIT,
                     "inputs": ["local:author"], "depends_on": ["local:author"], "parameters": {},
                     "input_ports": [{"index": 0, "output": "selected-query.json"}],
                     "question": "What are the EzHit scores of the exact two returned proteins?"},
                ]
                dispatch(db, run, state, ops)
                jobs = wait_outputs(db, run, [AUTHOR, EZHIT])
                first, second = jobs[AUTHOR], jobs[EZHIT]
                selected = first["outputs"]["selected-query.json"]
                used = second["proof"]["admission"]["inputs"][0]
                self.assertEqual((used["artifact_ref"], used["sha256"]), (selected["artifact_ref"], selected["sha256"]))
                first_report = read_report(db, first["outputs"]["report.json"])
                second_report = read_report(db, second["outputs"]["report.json"])
                self.assertEqual(first_report["source_pool"], "horizyn_author")
                self.assertEqual(first_report["n_scored"], 216132)
                self.assertEqual(second_report["n_scored"], TOP_K)
                ranking = first_report["ranking"]
                ids = [row["accession"] for row in ranking]
                self.assertEqual(read_report(db, selected)["accessions"], ids)
                reference = ROOT / "gx-h/var/science-assets/yeast-archive/features/horizyn-1-inf/acceptance/32676/ranked.tsv"
                with reference.open() as stream:
                    rows = csv.DictReader(stream, delimiter="\t")
                    expected = [next(rows) for _ in range(TOP_K)]
                self.assertEqual(ids, [r["accession"] for r in expected])
                for row, prior in zip(ranking, expected):
                    self.assertAlmostEqual(row["score"], float(prior["score"]), delta=1e-5)
                ezhit = {row["accession"]: row for row in second_report["ranking"]}
                self.assertEqual(set(ezhit), set(ids))
                pairs = []
                for row in ranking:
                    accession = row["accession"]
                    other = ezhit[accession]
                    self.assertEqual(row["sequence_sha256"], other["sequence_sha256"])
                    self.assertEqual(row["length"], other["length"])
                    mean = sum(other[f"seed_{seed}"] for seed in range(40, 45)) / 5
                    self.assertAlmostEqual(other["EZHit_probability"], mean, delta=1e-6)
                    self.assertTrue(0 <= mean <= 1)
                    pairs.append({"accession": accession, "sequence_sha256": row["sequence_sha256"],
                                  "length": row["length"], "horizyn_rank": row["rank"], "horizyn_score": row["score"],
                                  "ezhit_rank": other["rank"], "ezhit_probability": other["EZHit_probability"]})
                if target := os.environ.get("GX_ENZYME_AUTHOR_RECEIPT"):
                    stored = {}
                    for method, job in jobs.items():
                        proof = job["proof"]
                        stored[method] = {"job_id": proof["admission"]["job_id"],
                                          "admission_sha256": proof["admission_hash"],
                                          "completion_sha256": proof["manifest_hash"],
                                          "report_sha256": job["outputs"]["report.json"]["sha256"]}
                    Path(target).write_text(json.dumps({
                        "run_id": run, "reaction_rhea_id": REACTION, "source_pool": "horizyn_author",
                        "pool_fasta_sha256": first_report["pool_sha256"], "author_scored": first_report["n_scored"],
                        "ezhit_scored": second_report["n_scored"], "shared_input_artifact": used,
                        "methods": stored, "scores": pairs,
                        "scope": "Controlled GX graph and real CPU inference. Reaction compatibility predictions only.",
                    }, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    unittest.main()
