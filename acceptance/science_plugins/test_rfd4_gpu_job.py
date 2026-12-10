"""A real GPU Job for RFD4, driven by the station rather than by hand.

Measured gap this closes. RFD4, BindCraft and AP.Novo were each proven to run on this host's
H800 and to produce real structures, but every one of those runs called the upstream
entrypoint directly. The only Job receipt in this suite was the inverse-folding one, and that
reserves no GPU (``gpu_jobs: 0``). So "the model runs on the GPU" was evidence and "GX can
lease a GPU and drive the model through its own Job system" was not, and the second is what
the plugin layer exists for. Nothing was wrong; the proof was simply about a different claim.

What a Job adds over the direct run is the whole reason to care: Goal admission resolves the
granted capability and its environment, the recorded objective screen applies because
``binder_interface_design`` is a listed design family, the GPU switch is checked against the
scope the manifest declares, the branch and Run budgets have to fund the reservation, and the
completion manifest ties the produced cohort back to the inputs by digest.

Two directions, because "a GPU Job succeeds" on its own does not show the budget is load
bearing:

  funded     a Run granted GPU minutes admits the node, the Job reaches a terminal state,
             and the cohort it wrote carries the structures and the conditioning;
  unfunded   the same node under a Run granted ``gpu_jobs: 0`` is refused, so the GPU
             reservation is something the station actually enforces rather than records.

This case needs a CUDA device and the station's GPU switch granted to the
generative_protein_design scope. Without either it skips with the reason rather than passing
silently, because a GPU test that quietly runs on nothing is worse than no GPU test.
"""
from contextlib import closing
import hashlib
import io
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
PLUGIN = "org.gx.model-rfd4"
VERSION = "1.3.0"
METHOD = "rfd4-binder-design@3"
ENV_ID = "gx-rfd4-proteina"
SCOPE = "generative_protein_design"
MATERIAL = ROOT / "acceptance/science_capabilities/structure_controls/materials/1QYS.cif"
SITE_ROOT = os.environ.get("GX_ASH_PROJ_ROOT")


def cli(deployment, *args, timeout=2400):
    env = {**os.environ, "GX_ASH_PROJ_ROOT": SITE_ROOT or ""}
    result = subprocess.run([sys.executable, "-B", str(deployment / "bin/gx-p0"), *map(str, args)],
                            capture_output=True, text=True, cwd=deployment, timeout=timeout,
                            env=env)
    if result.returncode:
        raise RuntimeError(f"gx-p0 {args[0]} exited {result.returncode}: "
                           f"{result.stderr[-900:]} {result.stdout[-300:]}")
    return json.loads(result.stdout) if result.stdout.strip().startswith(("{", "[")) else result.stdout


def release(work):
    out = work / "release"
    shutil.copytree(ROOT / "gx-h", out / "gx-h",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "var"))
    shutil.copytree(ROOT / "bin", out / "bin")
    helper = Path("acceptance/science_capabilities/recipe_reuse.py")
    (out / helper.parent).mkdir(parents=True)
    shutil.copy2(ROOT / helper, out / helper)
    cli(out, "science-env", "mount")
    return out


def target_spec(path):
    """A public de novo scaffold with two hotspots, screened as permitted."""
    path.write_text(json.dumps({
        "schema": "gx.target_spec/1", "target_id": "top7-1qys-gpu",
        "entities": [{"chain": "A", "role": "target", "molecule": "protein"}],
        "hotspot_residues": [{"chain": "A", "residue_number": 20},
                             {"chain": "A", "residue_number": 24}],
        "design_constraints": {"chemistry": "linear"},
        "screening": {"decision": "permitted", "owner": "acceptance-operator",
                      "basis": "public de novo scaffold Top7; no controlled agent"}}))
    return path


def gpu_present(release_dir):
    """A CUDA device the RFD4 environment can actually see."""
    from gx_core.capabilities import science_sites
    for spec in science_sites.specs():
        if spec.get("env_id") != ENV_ID:
            continue
        # specs() expands the site tokens in `prefix` but leaves `{env.prefix}` in
        # `python_executable` for the environment owner to resolve. Reading it raw treats a
        # template as a path, which skipped this case with a message about a file called
        # "{env.prefix}/bin/python" rather than telling anyone the GPU was fine.
        python = Path(spec["python_executable"].replace("{env.prefix}", spec["prefix"]))
        if not python.is_file():
            return False, f"{python} is absent"
        probe = subprocess.run([str(python), "-c",
                                "import torch;print(torch.cuda.is_available())"],
                               capture_output=True, text=True, timeout=600)
        return (probe.stdout or "").strip().endswith("True"), (probe.stdout or probe.stderr)[-200:]
    return False, f"{ENV_ID} is not declared"


def switch_granted(release_dir):
    limits = json.loads((release_dir / "gx-h/config/limits.json").read_bytes())
    switch = limits["switches"]["gpu_jobs"]
    if not switch.get("value"):
        return False, "the station's gpu_jobs switch is off"
    declared = switch.get("scope")
    allowed = declared if isinstance(declared, (list, tuple)) else (declared,)
    if declared is not None and SCOPE not in allowed:
        return False, f"gpu_jobs is granted to {declared!r}, which does not cover {SCOPE!r}"
    return True, f"granted to {switch.get('scope')}"


def drive(release_dir, work, label, *, gpu_minutes, gpu_jobs):
    """Admit a Run with the given GPU grant and take the node to a terminal state."""
    from acceptance.science_capabilities.recipe_reuse import lead
    from gx_core.artifacts import ArtifactService
    from gx_core.native_release import native_state
    from gx_core.p0 import manifest, v6_jobs
    from gx_core.persistence import store

    case = work / label
    case.mkdir()
    state = case / "state"
    grant = case / "grant.json"
    grant.write_text(json.dumps({
        "project": "rfd4-gpu-" + label, "research_effort": "deep",
        "plugins": [f"{PLUGIN}@{VERSION}"], "capabilities": [METHOD], "research_modules": [],
        "run_budget": {"job_submissions": 4, "cpu_seconds": 14400, "worker_tasks": 8,
                       "api_calls": 8, "tokens": 1000000,
                       "gpu_jobs": gpu_jobs, "gpu_minutes": gpu_minutes},
        "input_files": [{"role": "structure", "path": str(MATERIAL)},
                        {"role": "target_spec", "path": str(target_spec(case / "target.json"))}],
    }))
    cli(release_dir, "science-env", "register", "--state", state, "--env-id", ENV_ID)
    started = cli(release_dir, "start", "--state", state, "--run-key", label,
                  "--goal-config", grant,
                  "--goal", "What binder backbones engage the named interface residues of this "
                            "published scaffold?")
    run = started["run_id"]

    with native_state(state), closing(store.open_store(state / "gx.db")) as db:
        files = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?",
                                      (run,)).fetchone()[0])
        structure_ref, spec_ref = (entry["artifact_ref"] for entry in files["files"])
        call = lead(db, run, state)
        branch = {"op": "open_branch", "branch": "local:generate",
                  "hypothesis": "A binder backbone can be generated against this interface.",
                  "alternative": "The interface admits no compact binder.",
                  "method_family": "Diffusion backbone generation",
                  "discriminating_observation": "Whether a two-chain complex is produced with "
                                                "the requested hotspots conditioned.",
                  "stop_condition": "A cohort is published.",
                  "budget_limits": {"job_submissions": 1, "cpu_seconds": 7200,
                                    "gpu_jobs": gpu_jobs, "gpu_minutes": gpu_minutes}}
        node = {"op": "add_node", "node": "local:backbones", "branch": branch["branch"],
                "capability": METHOD, "inputs": [structure_ref, spec_ref],
                "parameters": {"binder_length_min": 20, "binder_length_max": 30,
                               "num_designs": 1, "nsteps": 60, "seed": 37},
                "depends_on": [],
                "question": "Which binder backbones engage the named residues?"}
        try:
            accepted = call("gx_decide_revision",
                            {"decision": {"ops": [branch, node], "rationale": node["question"]}})
        except Exception as refusal:
            return {"run_id": run, "refused_at": "decision", "error": type(refusal).__name__,
                    "message": str(refusal)[:600],
                    "details": dict(getattr(refusal, "details", {}) or {})}
        node_id = accepted["aliases"][node["node"]]

        deadline = time.monotonic() + 2100
        status = job = None
        while time.monotonic() < deadline:
            v6_jobs.advance(db, run)
            status, job = db.execute("SELECT status, job_id FROM v6_nodes WHERE node_id=?",
                                     (node_id,)).fetchone()
            if status in v6_jobs.NODE_TERMINAL:
                break
            time.sleep(0.5)
        record = {"run_id": run, "node_id": node_id, "job_id": job, "status": status,
                  "refused_at": None}
        if job:
            proof = manifest.read_manifest(db, job)
            admitted = proof["admission"]
            # admission["capability"] is an object carrying id, version and digest, not a
            # string, and the environment and resources are not necessarily siblings of it.
            # The whole admission record is kept so a field that moves is visible rather
            # than silently read as None.
            capability = admitted.get("capability")
            record.update({
                "admission_sha256": proof["admission_hash"],
                "completion_sha256": proof["manifest_hash"],
                "capability": capability,
                "capability_id": (capability or {}).get("id") if isinstance(capability, dict)
                                 else capability,
                "admission_keys": sorted(admitted),
                # Read from where the admission record actually puts them, confirmed against a
                # stored manifest rather than guessed: the environment is under `runtime` and
                # the reservation under `limits`. Guessing gave a confident None twice, which
                # reads as "the station reserved no GPU" when it had.
                "env_id": (admitted.get("runtime") or {}).get("env_id"),
                "gpu_reserved": (admitted.get("limits") or {}).get("gpu"),
                "gpu_preflight": ((admitted.get("runtime") or {}).get("gpu") or {}).get("preflight"),
                "execution_host": (admitted.get("runtime") or {}).get("execution_host"),
                "wall_seconds_reserved": (admitted.get("limits") or {}).get("wall_seconds"),
                "input_digests_match": hashlib.sha256(MATERIAL.read_bytes()).hexdigest()
                                       in [item["sha256"] for item in admitted["inputs"]],
            })
            completion = proof.get("completion") or {}
            # Kept raw. Projecting these onto assumed key names is what produced two
            # confident Nones already; the receipt carries whatever the station wrote.
            record["outputs"] = completion.get("outputs") or []
            record["measured"] = completion.get("measured")
            record["completion_exit_code"] = completion.get("exit_code")

            # The cohort is located by its declared filename under the run's artifacts rather
            # than by an output record's field, so a renamed field cannot read as "no cohort".
            found = sorted(state.rglob("candidate-cohort.json"))
            record["cohort_files"] = [str(p.relative_to(state)) for p in found]
            if found:
                cohort = json.loads(found[-1].read_text(encoding="utf-8"))
                artifacts = ArtifactService(db)
                published = {row["output_name"]: row for row in record["outputs"]}
                record["verified_structure_reads"] = []
                for candidate in cohort.get("candidates", ()):
                    structure = candidate["structure"]
                    row = published[structure["path"]]
                    output = io.BytesIO()
                    artifacts.copy_verified(row["artifact_ref"], output, expected_sha256=structure["sha256"])
                    record["verified_structure_reads"].append({
                        "path": structure["path"], "artifact_ref": row["artifact_ref"],
                        "bytes": output.tell(), "sha256": hashlib.sha256(output.getbuffer()).hexdigest(),
                    })
                record["cohort"] = {
                    "denominators": cohort.get("denominators"),
                    "conditioning_applied": cohort.get("conditioning_applied"),
                    "candidates": len(cohort.get("candidates", [])),
                    "timing": cohort.get("timing"),
                }
        wait = db.execute("SELECT wait_json FROM v6_node_waits WHERE node_id=?",
                          (node_id,)).fetchone()
        if wait and wait[0]:
            record["wait"] = json.loads(wait[0])

        # A Job that ran and failed has a reason, and it is in the Job row rather than the
        # manifest. Without it the receipt says only FAILED, which is the difference between
        # a diagnosis and a shrug.
        if job:
            row = db.execute("SELECT * FROM jobs WHERE job_id=?", (job,)).fetchone()
            if row is not None:
                keys = row.keys()
                record["job_row"] = {name: row[name] for name in
                                     ("status", "exit_code", "failure_class", "failure_reason")
                                     if name in keys}
                for name in ("stderr_path", "stdout_path"):
                    if name in keys and row[name]:
                        tail = Path(row[name])
                        if tail.is_file():
                            record[name.replace("_path", "_tail")] = \
                                tail.read_text(errors="replace")[-2500:]
        return record


class Rfd4GpuJob(unittest.TestCase):
    def test_the_station_leases_a_gpu_and_drives_rfd4(self):
        if not SITE_ROOT:
            self.skipTest("set GX_ASH_PROJ_ROOT so the station's scientific mounts resolve")
        if not MATERIAL.is_file():
            self.skipTest(f"control material is absent: {MATERIAL}")
        with tempfile.TemporaryDirectory(dir=os.environ.get("GX_MPNN_JOB_WORK")) as scratch:
            work = Path(scratch)
            deployment = release(work)
            sys.path.insert(0, str(deployment))
            sys.path.insert(0, str(deployment / "gx-h"))

            granted, why_switch = switch_granted(deployment)
            if not granted:
                self.skipTest(f"no GPU grant to exercise: {why_switch}")
            present, why_gpu = gpu_present(deployment)
            if not present:
                self.skipTest(f"no CUDA device the {ENV_ID} environment can see: {why_gpu}")

            funded = drive(deployment, work, "funded", gpu_minutes=30, gpu_jobs=2)
            unfunded = drive(deployment, work, "unfunded", gpu_minutes=0, gpu_jobs=0)

        receipt = os.environ.get("GX_RFD4_GPU_RECEIPT")
        if receipt:
            Path(receipt).write_text(json.dumps(
                {"switch": why_switch, "device": why_gpu.strip(),
                 "funded": funded, "unfunded": unfunded}, indent=2, sort_keys=True) + "\n")

        # Funded: the station admitted it, leased the GPU, and the Job reached a terminal state.
        self.assertIsNone(funded.get("refused_at"), funded)
        self.assertEqual(funded.get("status"), "SUCCEEDED", funded)
        self.assertTrue(funded.get("job_id"), funded)
        self.assertEqual(funded.get("capability_id"), METHOD.split("@")[0], funded)
        self.assertEqual(funded.get("env_id"), ENV_ID, funded)

        # The reservation names the scope the manifest declares, so the switch was consulted
        # against something rather than merely being on.
        self.assertEqual((funded.get("gpu_reserved") or {}).get("scope"), SCOPE, funded)

        # The completion manifest ties the cohort back to the supplied structure by digest,
        # and the cohort itself is on disk where the method declared it.
        self.assertTrue(funded.get("input_digests_match"), funded)
        self.assertEqual(funded.get("completion_exit_code"), 0, funded)
        self.assertTrue(funded.get("cohort_files"), funded)

        # The station measured the GPU it leased, rather than only promising it.
        measured = funded.get("measured") or {}
        self.assertIn("gpu", measured, funded)
        self.assertGreater(measured.get("cpu_seconds") or 0, 0, funded)

        # And the cohort is a real one: a structure was generated and the hotspots the spec
        # asked for were the hotspots conditioned.
        cohort = funded.get("cohort") or {}
        members = funded["verified_structure_reads"]
        self.assertGreater(len(members), 0)
        self.assertEqual(len(members), cohort["candidates"])
        published = {row["output_name"]: row for row in funded["outputs"]}
        for member in members:
            row = published[member["path"]]
            self.assertEqual((member["bytes"], member["sha256"]), (row["bytes"], row["sha256"]))
        self.assertGreaterEqual((cohort.get("denominators") or {}).get("generated", 0), 1, cohort)
        self.assertEqual((cohort.get("denominators") or {}).get("hotspots_conditioned"), 2, cohort)
        self.assertEqual((cohort.get("conditioning_applied") or {}).get("hotspots_not_found"), [],
                         cohort)

        # Unfunded: the other direction. A Run with no GPU grant does not get a GPU Job, so
        # the reservation is enforced and not merely recorded.
        self.assertNotEqual(unfunded.get("status"), "SUCCEEDED", unfunded)


if __name__ == "__main__":
    unittest.main()
