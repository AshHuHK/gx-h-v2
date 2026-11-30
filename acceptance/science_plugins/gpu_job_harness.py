"""Shared machinery for driving a GPU model through a real GX Job.

Extracted from ``test_rfd4_gpu_job.py`` so that AP.Novo and BindCraft are proven by the same
code path rather than by two more copies of it. ``test_rfd4_gpu_job.py`` is deliberately left
as it is: it is the reviewed original and it is being edited on another branch, so this module
is additive.

Not named ``test_*``, so ``regressions.py`` does not collect it as a case.

What a Job adds over calling the upstream entrypoint directly is the point of all three cases:
Goal admission resolves the granted capability and its environment, the recorded objective
screen applies to every listed design family, the GPU switch is checked against the scope the
manifest declares, the branch and Run budgets have to fund the reservation, and the completion
manifest ties the produced cohort back to the inputs by digest.

Every case is run in two directions, because "a GPU Job succeeds" on its own does not show the
budget is load bearing:

  funded     a Run granted GPU minutes admits the node and the Job reaches a terminal state;
  unfunded   the same node under a Run granted ``gpu_jobs: 0`` is refused, so the reservation
             is enforced rather than merely recorded.

Two traps this module exists to not repeat:

* The device probe is per environment, not shared. RFD4 runs on torch; AP.Novo and BindCraft
  are pure JAX with no torch installed at all, so the torch probe raises ModuleNotFoundError
  there and the case would skip with "no CUDA device" while the suite still reported PASS.
  Measured on this host: ``import torch`` fails in both ``BindCraft`` and
  ``alphaprotein_novo``; ``any(d.platform == "gpu" for d in jax.devices())`` is True in both.
* The GPU grant names one scope as a string or several as a list. Membership, not equality.
"""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
SITE_ROOT = os.environ.get("GX_ASH_PROJ_ROOT")

TORCH_PROBE = "import torch;print(torch.cuda.is_available())"
JAX_PROBE = "import jax;print(any(d.platform == 'gpu' for d in jax.devices()))"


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
    """A copy of this release that the case may install into and put on sys.path."""
    out = work / "release"
    shutil.copytree(ROOT / "gx-h", out / "gx-h",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "var"))
    shutil.copytree(ROOT / "bin", out / "bin")
    helper = Path("acceptance/science_capabilities/recipe_reuse.py")
    (out / helper.parent).mkdir(parents=True)
    shutil.copy2(ROOT / helper, out / helper)
    cli(out, "science-env", "mount")
    return out


def switch_granted(release_dir, scope):
    limits = json.loads((release_dir / "gx-h/config/limits.json").read_bytes())
    switch = limits["switches"]["gpu_jobs"]
    if not switch.get("value"):
        return False, "the station's gpu_jobs switch is off"
    declared = switch.get("scope")
    allowed = declared if isinstance(declared, (list, tuple)) else (declared,)
    if declared is not None and scope not in allowed:
        return False, f"gpu_jobs is granted to {declared!r}, which does not cover {scope!r}"
    return True, f"granted to {declared}"


def gpu_present(env_id, probe_code):
    """A CUDA device the named environment can actually see, asked in its own framework."""
    from gx_core.capabilities import science_sites
    for spec in science_sites.specs():
        if spec.get("env_id") != env_id:
            continue
        # specs() expands the site tokens in `prefix` but leaves `{env.prefix}` in
        # `python_executable` for the environment owner to resolve. Reading it raw treats a
        # template as a path and skips with a message about a file called
        # "{env.prefix}/bin/python" instead of saying anything about the GPU.
        python = Path(spec["python_executable"].replace("{env.prefix}", spec["prefix"]))
        if not python.is_file():
            return False, f"{python} is absent"
        probe = subprocess.run([str(python), "-c", probe_code],
                               capture_output=True, text=True, timeout=600)
        return (probe.stdout or "").strip().endswith("True"), (probe.stdout or probe.stderr)[-200:]
    return False, f"{env_id} is not declared"


def drive(release_dir, work, label, *, plugin, version, method, env_id, structure,
          target_spec_path, parameters, goal, hypothesis, alternative, method_family,
          discriminating_observation, gpu_minutes, gpu_jobs, cpu_seconds=14400,
          deadline_seconds=2100):
    """Admit a Run with the given GPU grant and take the node to a terminal state."""
    from acceptance.science_capabilities.recipe_reuse import lead
    from gx_core.native_release import native_state
    from gx_core.p0 import manifest, v6_jobs
    from gx_core.persistence import store

    case = work / label
    case.mkdir()
    state = case / "state"
    grant = case / "grant.json"
    grant.write_text(json.dumps({
        "project": f"{method.split('@')[0]}-{label}", "research_effort": "deep",
        "plugins": [f"{plugin}@{version}"], "capabilities": [method], "research_modules": [],
        "run_budget": {"job_submissions": 4, "cpu_seconds": cpu_seconds, "worker_tasks": 8,
                       "api_calls": 8, "tokens": 1000000,
                       "gpu_jobs": gpu_jobs, "gpu_minutes": gpu_minutes},
        "input_files": [{"role": "structure", "path": str(structure)},
                        {"role": "target_spec", "path": str(target_spec_path)}],
    }))
    cli(release_dir, "science-env", "register", "--state", state, "--env-id", env_id)
    started = cli(release_dir, "start", "--state", state, "--run-key", label,
                  "--goal-config", grant, "--goal", goal)
    run = started["run_id"]

    with native_state(state), closing(store.open_store(state / "gx.db")) as db:
        files = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?",
                                      (run,)).fetchone()[0])
        structure_ref, spec_ref = (entry["artifact_ref"] for entry in files["files"])
        call = lead(db, run, state)
        branch = {"op": "open_branch", "branch": "local:generate",
                  "hypothesis": hypothesis, "alternative": alternative,
                  "method_family": method_family,
                  "discriminating_observation": discriminating_observation,
                  "stop_condition": "A cohort is published.",
                  "budget_limits": {"job_submissions": 1, "cpu_seconds": 7200,
                                    "gpu_jobs": gpu_jobs, "gpu_minutes": gpu_minutes}}
        node = {"op": "add_node", "node": "local:designs", "branch": branch["branch"],
                "capability": method, "inputs": [structure_ref, spec_ref],
                "parameters": parameters, "depends_on": [], "question": goal}
        try:
            accepted = call("gx_decide_revision",
                            {"decision": {"ops": [branch, node], "rationale": node["question"]}})
        except Exception as refusal:
            return {"run_id": run, "refused_at": "decision", "error": type(refusal).__name__,
                    "message": str(refusal)[:600],
                    "details": dict(getattr(refusal, "details", {}) or {})}
        node_id = accepted["aliases"][node["node"]]

        limit = time.monotonic() + deadline_seconds
        status = job = None
        while time.monotonic() < limit:
            v6_jobs.advance(db, run)
            status, job = db.execute("SELECT status, job_id FROM v6_nodes WHERE node_id=?",
                                     (node_id,)).fetchone()
            if status in v6_jobs.NODE_TERMINAL:
                break
            time.sleep(0.5)
        record = {"run_id": run, "node_id": node_id, "job_id": job, "status": status,
                  "refused_at": None,
                  "waited_out": status not in v6_jobs.NODE_TERMINAL if status else None}
        if job:
            proof = manifest.read_manifest(db, job)
            admitted = proof["admission"]
            # The whole admission record is kept. admission["capability"] is an object
            # carrying id, version and digest rather than a string, and the environment and
            # the reservation are not siblings of it: the environment is under `runtime` and
            # the reservation under `limits`. Projecting these onto assumed names produced
            # confident Nones in the RFD4 case, which reads as "the station reserved no GPU"
            # when it had.
            capability = admitted.get("capability")
            record.update({
                "admission_sha256": proof["admission_hash"],
                "completion_sha256": proof["manifest_hash"],
                "capability": capability,
                "capability_id": (capability or {}).get("id") if isinstance(capability, dict)
                                 else capability,
                "admission_keys": sorted(admitted),
                "env_id": (admitted.get("runtime") or {}).get("env_id"),
                "gpu_reserved": (admitted.get("limits") or {}).get("gpu"),
                "gpu_preflight": ((admitted.get("runtime") or {}).get("gpu") or {}).get("preflight"),
                "execution_host": (admitted.get("runtime") or {}).get("execution_host"),
                "wall_seconds_reserved": (admitted.get("limits") or {}).get("wall_seconds"),
                "input_digests_match": hashlib.sha256(Path(structure).read_bytes()).hexdigest()
                                       in [item["sha256"] for item in admitted["inputs"]],
            })
            completion = proof.get("completion") or {}
            # Kept raw: the receipt carries whatever the station wrote, not what this code
            # expects it to have written.
            record["outputs"] = completion.get("outputs") or []
            record["measured"] = completion.get("measured")
            record["completion_exit_code"] = completion.get("exit_code")

            # The cohort is located by its declared filename under the run's artifacts rather
            # than through an output record's field, so a renamed field cannot read as
            # "no cohort was produced".
            found = sorted(state.rglob("candidate-cohort.json"))
            record["cohort_files"] = [str(p.relative_to(state)) for p in found]
            if found:
                cohort = json.loads(found[-1].read_text(encoding="utf-8"))
                record["cohort"] = {
                    "denominators": cohort.get("denominators"),
                    "conditioning_applied": cohort.get("conditioning_applied"),
                    "campaign_outcome": cohort.get("campaign_outcome"),
                    "candidates": len(cohort.get("candidates", [])),
                    "rejected": len(cohort.get("rejected", [])),
                    "produced_by": cohort.get("produced_by"),
                    "limitations": cohort.get("limitations"),
                    "timing": cohort.get("timing"),
                    # Per-candidate facts, because for AP.Novo the whole result is whether the
                    # catalytic residues landed, and that lives on the candidate rather than
                    # in the denominators. A receipt that carries only counts cannot tell a
                    # scaffold with its motif in place from one without.
                    "candidate_facts": [
                        {"candidate_id": item.get("candidate_id"),
                         "chemistry": item.get("chemistry"),
                         "filters": item.get("filters"),
                         "motif_verification": item.get("motif_verification"),
                         "structure": item.get("structure")}
                        for item in cohort.get("candidates", [])],
                }
                # Does the Job publish the files its own cohort names? Only declared outputs
                # reach a Job's files/, and a directory output publishes each file in it as
                # `<output name>/<path inside it>` (capabilities/manifest.py:82), so a cohort
                # that points at an undeclared subdirectory names files no consumer can open.
                # Measured on 2026-11-30: all three generators declared only the cohort and
                # the log, so AP.Novo's cohort named designs/design_0000.cif and BindCraft's
                # named campaign/Accepted/*.pdb while the Jobs published two artifacts each.
                # Nothing was red -- the Job succeeded, the cohort validated, plugin verify
                # and the schema test passed, and the acceptance cases asserted the cohort's
                # own sha256 and suffix, which is the producer agreeing with the producer.
                published = {item.get("output_name") for item in record["outputs"]
                             if item.get("output_name")}
                named = [(item.get("candidate_id"), (item.get("structure") or {}).get("path"))
                         for item in cohort.get("candidates", [])]
                record["published_output_names"] = sorted(published)
                record["cohort_paths_unpublished"] = [
                    {"candidate_id": cid, "path": path}
                    for cid, path in named if path and path not in published]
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


def write_receipt(variable, payload):
    """Write the receipt only where the caller asked for one, and say where it went."""
    target = os.environ.get(variable)
    if not target:
        return None
    path = Path(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    return str(path)
