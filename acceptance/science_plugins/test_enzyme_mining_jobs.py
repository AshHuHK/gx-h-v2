"""Recompute archived natural-enzyme controls with the installed GX CPU methods.

The callback selects methods and reads their outputs. GX actually schedules the Jobs,
and the models score the submitted reaction. Historical numbers are read by the
assertions after completion. No inference provider is contacted by these callbacks.
"""
from contextlib import closing, nullcontext
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest

from acceptance.science_capabilities.recipe_reuse import lead
from acceptance.science_plugins.enzyme_mining.jobs import ROOT, dispatch, read_report, start_run, wait_outputs
from gx_core.native_release import native_state
from gx_core.p0 import v6_goal
from gx_core.persistence import store

EZHIT = "enzyme-ezhit@1"
HORIZYN = "horizyn1-screen@1"
SCORES = {EZHIT: "EZHit_probability", HORIZYN: "score"}
PANEL = ["Q2V2P4", "P32356"]
# Both proteins occur in the two previously qualified trehalose runs.
SEQUENCES = {
    "P32356": "2a7c15974d2c490d8e7f2b6c8f03c389a6ab330535f65de5fd1c85336b4a3c9b",
    "Q2V2P4": "573db0c8fd26c26ebeeee403f5f2eabf02ba324116366b7b67020d13bada17b4",
}
REFERENCES = {
    EZHIT: "evaluation/ezhit/yeast-trehalose/ranked.tsv",
    HORIZYN: "features/horizyn-1-inf-yeast/acceptance/32676/ranked.tsv",
}


class EnzymeMiningJobs(unittest.TestCase):
    def test_ordinary_question_exposes_methods_without_activating_them(self):
        from acceptance.harness_refactor.catalog.test_open_discovery import OpenDiscovery
        from gx_core.p0 import capability_views

        fixture = OpenDiscovery()
        self.addCleanup(fixture.doCleanups)
        study, _ = fixture.admit("Which natural enzymes might hydrolyze trehalose?")
        available = capability_views.goal_options(fixture.inputs)
        self.assertTrue({EZHIT, HORIZYN, "horizyn1-author-search@1"}.issubset(available))
        self.assertEqual(capability_views.current(study.conn, study.run_id)["active"], {})
        self.assertEqual(study.conn.execute("SELECT COUNT(*) FROM v6_nodes WHERE run_id=?",
                                             (study.run_id,)).fetchone()[0], 0)

    @unittest.skipUnless(os.environ.get("GX_ASH_PROJ_ROOT"), "Set GX_ASH_PROJ_ROOT for enzyme model assets")
    def test_trehalose_common_panel(self):
        work_root = os.environ.get("GX_ENZYME_JOB_WORK")
        scratch = (nullcontext(tempfile.mkdtemp(dir=work_root)) if work_root else tempfile.TemporaryDirectory())
        with scratch as tmp:
            work = Path(tmp)
            state = work / "state"
            query_path = work / "query.json"
            query_path.write_text(json.dumps({"rhea_id": 32676, "accessions": PANEL, "top_k": 2}))
            materials = [{"role": "query", "path": str(query_path)}]
            run = start_run(state, "enzyme-screen-parity", "Compare rankings for forward trehalose hydrolysis.",
                            materials, list(SCORES))
            with native_state(state), closing(store.open_store(state / "gx.db")) as db:
                raw = db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0]
                query_ref = json.loads(raw)["files"][0]["artifact_ref"]
                branch = {"op": "open_branch", "branch": "local:mining",
                          "hypothesis": "Natural candidates can be ranked on a common directed reaction.",
                          "alternative": "Missing representations prevent scoring every candidate.",
                          "method_family": "Natural enzyme retrieval",
                          "discriminating_observation": "Candidate identities, score coverage and order per model",
                          "stop_condition": "Read the two selected-panel results.",
                          "budget_limits": {"job_submissions": 2, "cpu_seconds": 18000}}
                ops = [branch]
                for method in SCORES:
                    ops.append({"op": "add_node", "node": "local:" + method.split("@")[0], "branch": branch["branch"],
                                "capability": method, "inputs": [query_ref],
                                "parameters": {}, "depends_on": [],
                                "question": "How many proteins receive scores and which proteins rank highest?"})
                dispatch(db, run, state, ops, "Compare model-specific scores for identical natural sequences.")
                results = wait_outputs(db, run, list(SCORES))
                v6_goal.ensure_task(db, run)
                read = lead(db, run, state)
                receipts = {}
                for method, result in results.items():
                    proof = result["proof"]
                    output = result["outputs"]["report.json"]
                    report = read_report(db, output)
                    receipt = self.check_ranking(method, report)
                    reading = read("gx_read_artifact", {"ref": output["artifact_ref"], "endpoint_offset": 0})
                    endpoints = {row["id"]: row for row in reading["endpoint_rows"]}
                    self.assertEqual(int(endpoints["n_scored"]["value"].split()[0]), report["n_scored"])
                    receipts[method] = {**receipt, "job_id": proof["job_id"], "status": "SUCCEEDED",
                        "input": proof["admission"]["inputs"][0]["sha256"],
                        "output_ref": output["artifact_ref"], "output_sha256": output["sha256"],
                        "admission_sha256": proof["admission_hash"], "completion_sha256": proof["manifest_hash"],
                        "readable_metric": output["artifact_ref"] + "#" + endpoints["n_scored"]["key"]}
                self.assertEqual(receipts[EZHIT]["input"], receipts[HORIZYN]["input"])
                if target := os.environ.get("GX_ENZYME_JOB_RECEIPT"):
                    Path(target).write_text(json.dumps({"mode": "controlled callbacks, real detached CPU Jobs",
                        "run_id": run, "reaction": 32676, "methods": receipts}, indent=2, sort_keys=True) + "\n")

    def check_ranking(self, method, report):
        reference = ROOT / "gx-h/var/science-assets/yeast-archive" / REFERENCES[method]
        reference_bytes = reference.read_bytes()
        reference_rows = csv.DictReader(io.StringIO(reference_bytes.decode()), delimiter="\t")
        expected = [r for r in reference_rows if r["accession"] in PANEL]
        self.assertEqual(report["n_scored"], len(PANEL))
        self.assertEqual(report["pool_sha256"], "33058b0c6b581a6dbaab61eebbafa97ff3ca8f9a5ac6ced628c44932525fa793")
        direction = report["reaction"]["rhea_id" if method == EZHIT else "lr"]
        self.assertEqual(direction, 32676)
        rows = report["ranking"]
        self.assertEqual([row["accession"] for row in rows], [r["accession"] for r in expected])
        scores = {}
        for rank, (row, prior) in enumerate(zip(rows, expected), 1):
            accession = row["accession"]
            self.assertEqual(row["rank"], rank)
            digest = row["sequence_sha256"]
            self.assertEqual(digest, SEQUENCES[accession])
            actual_score = float(row[SCORES[method]])
            self.assertAlmostEqual(actual_score, float(prior[SCORES[method]]), delta=1e-5)
            scores[accession] = {"score": actual_score, "sequence_sha256": digest}
        return {"n_scored": report["n_scored"], "expected_score_source": REFERENCES[method],
                "source_sha256": hashlib.sha256(reference_bytes).hexdigest(), "ranking": scores}


if __name__ == "__main__":
    unittest.main()
