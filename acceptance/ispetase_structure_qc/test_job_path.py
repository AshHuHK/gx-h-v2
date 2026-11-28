"""Install the method in a fresh GX deployment and exercise it through detached CPU Jobs."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[2]
PLUGIN = "org.gx.polymer-record-qc"
VERSION = "1.0.0"
METHOD = "deposited-polymer-record-qc@1"
COUNTS = ("declared_positions", "observed_positions", "alt_positions", "disulfide_records")


def cli(deployment, *args):
    result = subprocess.run([sys.executable, "-B", str(deployment / "bin/gx-p0"), *map(str, args)],
                            capture_output=True, text=True, cwd=deployment, timeout=90)
    if result.returncode:
        raise RuntimeError(f"GX {args[0]} exited {result.returncode}: {result.stderr} {result.stdout}")
    return json.loads(result.stdout)


def install(work):
    """Exercise a cold install even when the source checkout already registers this package."""
    release = work / "release"
    shutil.copytree(ROOT / "gx-h", release / "gx-h",
                    ignore=shutil.ignore_patterns(PLUGIN, "__pycache__", "*.pyc"))
    shutil.copytree(ROOT / "bin", release / "bin")
    helper = Path("acceptance/science_capabilities/recipe_reuse.py")
    (release / helper.parent).mkdir(parents=True)
    shutil.copy2(ROOT / helper, release / helper)
    package = ROOT / "gx-h/plugins/installed" / PLUGIN / VERSION
    catalog = release / "gx-h/config/workflow_packages.json"
    config = json.loads(catalog.read_bytes())
    config["plugins"] = [p for p in config["plugins"] if p["path"] != f"{PLUGIN}/{VERSION}"]
    catalog.write_text(json.dumps(config))
    digest = cli(release, "plugin", "digest", package)["sha256"]
    installed = cli(release, "plugin", "install", package, "--sha256", digest)
    verified = cli(release, "plugin", "verify", f"{PLUGIN}@{VERSION}")
    assert installed["sha256"] == digest
    assert not verified["failures"]
    assert any((p["id"], p["version"], p["sha256"]) == (PLUGIN, VERSION, digest)
               for p in verified["plugins"])
    return release, digest


def run_job(release, work, label, material):
    from acceptance.science_capabilities.recipe_reuse import lead
    from gx_core.artifacts import ArtifactService
    from gx_core.native_release import native_state
    from gx_core.p0 import manifest, v6_goal, v6_jobs
    from gx_core.persistence import store

    case_dir = work / label
    case_dir.mkdir()
    state = case_dir / "state"
    grant = case_dir / "grant.json"
    grant.write_text(json.dumps({"project": "archival-polymer-record-qc", "research_effort": "deep",
                                "plugins": [f"{PLUGIN}@{VERSION}"], "capabilities": [METHOD],
                                "research_modules": [], "input_files": [{"role": "structure", "path": str(material)}]}))
    started = cli(release, "start", "--state", state, "--run-key", label, "--goal-config", grant,
                  "--goal", "How much of the deposited polymer numbering is supported by model-one coordinates?")
    run = started["run_id"]
    with native_state(state), closing(store.open_store(state / "gx.db")) as db:
        raw_files = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0])
        source, = raw_files["files"]
        call = lead(db, run, state)
        branch = {"op": "open_branch", "branch": "local:inventory", "hypothesis": "Declared numbering is fully modeled.",
                  "alternative": "Some positions lack matched coordinates.", "method_family": "Archive record inventory",
                  "discriminating_observation": "Count declared and coordinate-observed polymer positions.",
                  "stop_condition": "The inventory settles.", "budget_limits": {"job_submissions": 1, "cpu_seconds": 180}}
        node = {"op": "add_node", "node": "local:records", "branch": branch["branch"], "capability": METHOD,
                "inputs": [source["artifact_ref"]], "parameters": {}, "depends_on": [],
                "question": "What polymer records and alternate coordinates does this deposition contain?"}
        accepted = call("gx_decide_revision", {"decision": {"ops": [branch, node], "rationale": node["question"]}})
        node_id = accepted["aliases"][node["node"]]
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            v6_jobs.advance(db, run)
            status, job = db.execute("SELECT status, job_id FROM v6_nodes WHERE node_id=?", (node_id,)).fetchone()
            if status in v6_jobs.NODE_TERMINAL:
                break
            time.sleep(0.05)
        assert job and status in v6_jobs.NODE_TERMINAL, (label, status, job)
        proof = manifest.read_manifest(db, job)
        input_sha = hashlib.sha256(material.read_bytes()).hexdigest()
        assert proof["admission"]["inputs"][0]["sha256"] == input_sha
        record = {"label": label, "run_id": run, "state": str(state), "node_id": node_id, "job_id": job,
                  "input_ref": source["artifact_ref"], "input_sha256": input_sha, "status": status,
                  "admission_sha256": proof["admission_hash"], "completion_sha256": proof["manifest_hash"],
                  "method": proof["admission"]["capability"],
                  "portable_method_sha256": json.loads(db.execute(
                      "SELECT capabilities_json FROM v6_goals WHERE run_id=?", (run,)).fetchone()[0])[METHOD]}
        if label == "negative":
            assert status == "FAILED", (label, status)
            assert not proof["completion"]["outputs"]
            log = next(o for o in proof["completion"]["logs"] if o["output_name"] == "stderr")
            stderr = ArtifactService(db).read_bytes(log["artifact_ref"], expected_sha256=log["sha256"])
            assert b"_atom_site.label_seq_id" in stderr, stderr
            return {**record, "failure": proof["completion"]["failure"],
                    "stderr_ref": log["artifact_ref"], "stderr_sha256": log["sha256"]}
        assert status == "SUCCEEDED", (label, proof["completion"])
        output = next(o for o in proof["completion"]["outputs"] if o["output_name"] == "polymer-records.json")
        body = json.loads(ArtifactService(db).read_bytes(output["artifact_ref"], expected_sha256=output["sha256"]))
        assert body["entry"] == label and body["input_sha256"] == input_sha
        counts = {k: body[k] for k in COUNTS}
        assert all(type(v) is int and v >= 0 for v in counts.values())
        assert 0 < counts["observed_positions"] <= counts["declared_positions"]
        assert counts["alt_positions"] <= counts["observed_positions"]
        expected = {"1UBQ": (76, 76, 0, 0), "1CLL": (148, 144, 1, 0), "1CRN": (46, 46, 0, 3),
                    "5XG0": (804, 793, 0, 6), "5XJH": (300, 263, 0, 2), "6EQE": (298, 265, 25, 2)}
        assert tuple(counts[k] for k in COUNTS) == expected[label], (label, counts)

        v6_goal.ensure_task(db, run)
        read = lead(db, run, state)
        metrics = []
        offset = 0
        while offset is not None:
            page = read("gx_read_artifact", {"ref": output["artifact_ref"], "endpoint_offset": offset})
            metrics.extend(page["endpoint_rows"])
            offset = page["next_endpoint_offset"]
        indexed = {m["id"]: m for m in metrics}
        for key, value in counts.items():
            assert int(indexed[key]["value"]) == value, (key, counts, metrics)
        return {**record, "output_ref": output["artifact_ref"], "output_sha256": output["sha256"],
                "counts": counts, "metric_refs": {k: output["artifact_ref"] + "#" + indexed[k]["key"] for k in counts}}


def exercise(work):
    release, digest = install(work)
    sys.path.insert(0, str(release))
    sys.path.insert(0, str(release / "gx-h"))
    baseline = ROOT / "acceptance/science_assets/reuse/materials/1UBQ.cif"
    controls = [run_job(release, work, "1UBQ", baseline),
                run_job(release, work, "1CRN", ROOT / "acceptance/ispetase_structure_qc/materials/1CRN.cif"),
                run_job(release, work, "1CLL", baseline.with_name("1CLL.cif"))]
    corrupt = work / "negative.cif"
    source = baseline.read_bytes()
    field = b"_atom_site.label_seq_id "
    assert source.count(field) == 1
    corrupt.write_bytes(source.replace(field, b"_atom_site.gx_missing_position "))
    controls.append(run_job(release, work, "negative", corrupt))
    samples = []
    if sources := os.environ.get("GX_POLYMER_QC_SOURCES"):
        for accession in ("5XG0", "5XJH", "6EQE"):
            samples.append(run_job(release, work, accession, Path(sources).resolve() / (accession + ".cif")))
    return {"method": METHOD, "package": f"{PLUGIN}@{VERSION}", "package_sha256": digest,
            "transport": "controlled native callbacks, detached local CPU Jobs", "provider_calls": 0,
            "controls": controls, "samples": samples}


class TestPolymerRecordJob(unittest.TestCase):
    def test_install_and_cpu_jobs(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(os.environ.get("GX_POLYMER_QC_WORK", temp)).resolve()
            work.mkdir(parents=True, exist_ok=True)
            self.assertFalse(any(work.iterdir()), "Use a new empty GX_POLYMER_QC_WORK for each run")
            result = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), "--exercise", str(work)],
                                    capture_output=True, text=True, timeout=600,
                                    env={**os.environ, "GX_CODEX_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1"})
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            receipt = json.loads(result.stdout)
            if destination := os.environ.get("GX_POLYMER_QC_RECEIPT"):
                Path(destination).write_text(json.dumps(receipt, indent=2) + "\n")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--exercise":
        print(json.dumps(exercise(Path(sys.argv[2]))))
    else:
        unittest.main()
