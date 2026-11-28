"""Install the inverse-folding method in a fresh deployment and run it as a real GX Job.

Cold-installs org.gx.seq-mpnn into a copy of this release, mounts the upstream repository
through the station's declared logical mount, registers the scientific environment so its
observed status is written by the environment owner, then drives one accepted Lead decision
per case and reads the published CandidateCohort back through the Lead's own read tool.

Evidence class: SCRIPTED_CALLBACK plus a real detached CPU/GPU Job. No model inference is
purchased: the native callbacks are driven by this script, while the Job, its admission and
completion manifests, its artifacts and its budget are GX's own.

The positive case holds two author-numbered residues fixed and checks they are actually
invariant across the returned designs. The negative case supplies a target whose recorded
screening decision is not 'permitted' and requires the Job to fail without publishing a
cohort.
"""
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
PLUGIN = "org.gx.seq-mpnn"
VERSION = "1.0.0"
METHOD = "mpnn-sequence-design@1"
ENV_ID = "ligandmpnn"
MATERIAL = ROOT / "acceptance/science_capabilities/structure_controls/materials/1QYS.cif"
# Author numbering. 1QYS model 1 starts at author 3, so these are parsed positions 8 and 23.
FIXED = (10, 25)
SITE_ROOT = os.environ.get("GX_ASH_PROJ_ROOT")


def cli(deployment, *args, timeout=300):
    env = {**os.environ, "GX_ASH_PROJ_ROOT": SITE_ROOT or ""}
    result = subprocess.run([sys.executable, "-B", str(deployment / "bin/gx-p0"), *map(str, args)],
                            capture_output=True, text=True, cwd=deployment, timeout=timeout, env=env)
    if result.returncode:
        raise RuntimeError(f"GX {args[0]} exited {result.returncode}: {result.stderr} {result.stdout}")
    return json.loads(result.stdout) if result.stdout.strip().startswith(("{", "[")) else result.stdout


def install(work):
    """Cold install, even though this source checkout already registers the package."""
    release = work / "release"
    shutil.copytree(ROOT / "gx-h", release / "gx-h",
                    ignore=shutil.ignore_patterns(PLUGIN, "__pycache__", "*.pyc", "var"))
    shutil.copytree(ROOT / "bin", release / "bin")
    helper = Path("acceptance/science_capabilities/recipe_reuse.py")
    (release / helper.parent).mkdir(parents=True)
    shutil.copy2(ROOT / helper, release / helper)

    catalog = release / "gx-h/config/workflow_packages.json"
    config = json.loads(catalog.read_bytes())
    config["plugins"] = [p for p in config["plugins"] if p["path"] != f"{PLUGIN}/{VERSION}"]
    catalog.write_text(json.dumps(config))

    mounted = cli(release, "science-env", "mount")
    assert "LINKED" in str(mounted), mounted

    package = ROOT / "gx-h/plugins/installed" / PLUGIN / VERSION
    digest = cli(release, "plugin", "digest", package)["sha256"]
    installed = cli(release, "plugin", "install", package, "--sha256", digest)
    verified = cli(release, "plugin", "verify", f"{PLUGIN}@{VERSION}")
    assert installed["sha256"] == digest
    assert not verified["failures"], verified["failures"]
    return release, digest


def _target_spec(path, decision):
    path.write_text(json.dumps({
        "schema": "gx.target_spec/1",
        "target_id": "top7-1qys",
        "entities": [{"chain": "A", "role": "scaffold", "molecule": "protein"}],
        "design_constraints": {
            "chemistry": "linear",
            "fixed_residues": [{"chain": "A", "number": number, "scheme": "author"} for number in FIXED],
        },
        "screening": {"decision": decision, "owner": "acceptance-operator",
                      "basis": "public de novo scaffold Top7; no controlled agent"},
    }))
    return path


def run_case(release, work, label, decision):
    from acceptance.science_capabilities.recipe_reuse import lead
    from gx_core.artifacts import ArtifactService
    from gx_core.native_release import native_state
    from gx_core.p0 import manifest, v6_goal, v6_jobs
    from gx_core.persistence import store

    case = work / label
    case.mkdir()
    state = case / "state"
    spec = _target_spec(case / "target.json", decision)
    grant = case / "grant.json"
    grant.write_text(json.dumps({
        "project": "inverse-folding-" + label, "research_effort": "deep",
        "plugins": [f"{PLUGIN}@{VERSION}"], "capabilities": [METHOD], "research_modules": [],
        "run_budget": {"job_submissions": 4, "cpu_seconds": 7200, "worker_tasks": 8,
                       "api_calls": 8, "tokens": 1000000, "gpu_jobs": 0, "gpu_minutes": 0},
        "input_files": [{"role": "structure", "path": str(MATERIAL)},
                        {"role": "target_spec", "path": str(spec)}],
    }))
    # Goal admission resolves the granted method, which resolves its environment, so the
    # station's environment must be registered before the Run is admitted.
    registered = cli(release, "science-env", "register", "--state", state, "--env-id", ENV_ID)
    assert "HEALTHY" in str(registered), registered

    started = cli(release, "start", "--state", state, "--run-key", label, "--goal-config", grant,
                  "--goal", "Which sequences are compatible with this backbone while holding the "
                            "named residues fixed?")
    run = started["run_id"]

    with native_state(state), closing(store.open_store(state / "gx.db")) as db:
        files = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0])
        structure_ref, spec_ref = (entry["artifact_ref"] for entry in files["files"])
        call = lead(db, run, state)
        branch = {"op": "open_branch", "branch": "local:design",
                  "hypothesis": "The backbone admits sequences other than the native one.",
                  "alternative": "Only near-native sequences score well.",
                  "method_family": "Inverse folding",
                  "discriminating_observation": "Score and identity recovery of sampled designs.",
                  "stop_condition": "A cohort is published.",
                  "budget_limits": {"job_submissions": 1, "cpu_seconds": 2400}}
        node = {"op": "add_node", "node": "local:designs", "branch": branch["branch"],
                "capability": METHOD, "inputs": [structure_ref, spec_ref],
                "parameters": {"num_sequences": 4, "sampling_temp": 0.1, "seed": 37,
                               "weights": "vanilla"},
                "depends_on": [],
                "question": "Which sequences fit this backbone with the named residues held?"}
        accepted = call("gx_decide_revision", {"decision": {"ops": [branch, node],
                                                            "rationale": node["question"]}})
        node_id = accepted["aliases"][node["node"]]

        deadline = time.monotonic() + 900
        status = job = None
        while time.monotonic() < deadline:
            v6_jobs.advance(db, run)
            status, job = db.execute("SELECT status, job_id FROM v6_nodes WHERE node_id=?",
                                     (node_id,)).fetchone()
            if status in v6_jobs.NODE_TERMINAL:
                break
            time.sleep(0.2)
        assert job and status in v6_jobs.NODE_TERMINAL, (label, status, job)
        proof = manifest.read_manifest(db, job)
        structure_sha = hashlib.sha256(MATERIAL.read_bytes()).hexdigest()
        assert structure_sha in [item["sha256"] for item in proof["admission"]["inputs"]]

        record = {"label": label, "run_id": run, "node_id": node_id, "job_id": job, "status": status,
                  "admission_sha256": proof["admission_hash"],
                  "completion_sha256": proof["manifest_hash"],
                  "method": proof["admission"]["capability"],
                  "env_id": proof["admission"].get("env_id"),
                  "structure_sha256": structure_sha,
                  # The portable method digest is the identity GX reuses and cites; it must
                  # not vary between Runs of the same installed package.
                  "portable_method_sha256": json.loads(db.execute(
                      "SELECT capabilities_json FROM v6_goals WHERE run_id=?",
                      (run,)).fetchone()[0])[METHOD]}

        if decision != "permitted":
            assert status == "FAILED", (label, status, proof["completion"])
            assert not proof["completion"]["outputs"], proof["completion"]["outputs"]
            log = next(o for o in proof["completion"]["logs"] if o["output_name"] == "stderr")
            stderr = ArtifactService(db).read_bytes(log["artifact_ref"], expected_sha256=log["sha256"])
            assert b"REFUSED" in stderr and b"screening decision" in stderr, stderr
            return {**record, "failure": proof["completion"]["failure"],
                    "stderr_sha256": log["sha256"]}

        assert status == "SUCCEEDED", (label, proof["completion"])
        output = next(o for o in proof["completion"]["outputs"]
                      if o["output_name"] == "candidate-cohort.json")
        cohort = json.loads(ArtifactService(db).read_bytes(output["artifact_ref"],
                                                           expected_sha256=output["sha256"]))
        assert cohort["schema"] == "gx.candidate_cohort/1"
        assert cohort["produced_by"]["env_id"] == ENV_ID, cohort["produced_by"]
        assert cohort["produced_by"]["randomness"] == {"mode": "seeded", "seed": 37}
        sequences = [item["sequence"] for item in cohort["candidates"]]
        assert len(sequences) == 4 and len({len(s) for s in sequences}) == 1
        assert cohort["denominators"]["generated"] == 4

        # The declared fixed author positions must be invariant across every design.
        parsed = json.loads(cohort["produced_by"]["model_identity"]["fixed_positions"])
        assert sorted(parsed["A"]) == [8, 23], parsed
        for index in parsed["A"]:
            held = {sequence[index - 1] for sequence in sequences}
            assert len(held) == 1, (label, index, held)

        v6_goal.ensure_task(db, run)
        read = lead(db, run, state)
        rows = []
        offset = 0
        while offset is not None:
            page = read("gx_read_artifact", {"ref": output["artifact_ref"], "endpoint_offset": offset})
            rows.extend(page["endpoint_rows"])
            offset = page["next_endpoint_offset"]
        indexed = {row["id"]: row for row in rows}
        assert int(indexed["designs_generated"]["value"]) == 4, rows
        assert int(indexed["distinct_entities"]["value"]) == len({
            item["canonical_entity_key"] for item in cohort["candidates"]}), rows
        return {**record, "output_sha256": output["sha256"],
                "designs": len(sequences), "length": len(sequences[0]),
                "fixed_parsed_positions": sorted(parsed["A"]),
                "best_mpnn_score": min(score["value"] for item in cohort["candidates"]
                                       for score in item["scores"]
                                       if score["metric"] == "mpnn_score"),
                "metric_refs": {key: output["artifact_ref"] + "#" + indexed[key]["key"]
                                for key in ("designs_generated", "distinct_entities")}}


def exercise(work):
    release, digest = install(work)
    sys.path.insert(0, str(release))
    sys.path.insert(0, str(release / "gx-h"))
    return {"package_sha256": digest,
            "cases": [run_case(release, work, "permitted", "permitted"),
                      run_case(release, work, "referred", "referred")]}


class MpnnJobPath(unittest.TestCase):
    def test_cold_install_and_real_job(self):
        if not SITE_ROOT:
            self.skipTest("set GX_ASH_PROJ_ROOT so the station's scientific mounts resolve")
        if not MATERIAL.is_file():
            self.skipTest(f"control material is absent: {MATERIAL}")
        target = os.environ.get("GX_MPNN_JOB_RECEIPT")
        with tempfile.TemporaryDirectory(dir=os.environ.get("GX_MPNN_JOB_WORK")) as scratch:
            receipt = exercise(Path(scratch))
        self.assertEqual(len(receipt["cases"]), 2)
        self.assertEqual(receipt["cases"][0]["status"], "SUCCEEDED")
        self.assertEqual(receipt["cases"][1]["status"], "FAILED")
        if target:
            Path(target).write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    unittest.main()
