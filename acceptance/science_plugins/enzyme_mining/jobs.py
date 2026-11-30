"""Drive installed enzyme methods through GX with deterministic Lead callbacks and real Jobs."""
import json
from pathlib import Path
import time

from acceptance.science_capabilities.recipe_reuse import lead
from acceptance.science_plugins.test_mpnn_job_path import ROOT, cli
from gx_core.artifacts import ArtifactService
from gx_core.p0 import manifest, v6_goal, v6_jobs

PACKAGES = ["org.gx.enzyme-ezhit@1.0.0", "org.gx.enzyme-horizyn@1.0.0"]
ENVIRONMENTS = ["enzyme-ezhit-cpu", "enzyme-horizyn-cpu"]


def start_run(state: Path, key: str, question: str, materials: list[dict], capabilities: list[str]) -> str:
    for package in PACKAGES:
        verified = cli(ROOT, "plugin", "verify", package)
        if verified["failures"]:
            raise AssertionError(verified)
    for env_id in ENVIRONMENTS:
        status = cli(ROOT, "science-env", "register", "--state", state, "--env-id", env_id)
        if "HEALTHY" not in str(status):
            raise AssertionError(status)
    grant = state.parent / (key + "-grant.json")
    grant.write_text(json.dumps({
        "project": key, "research_effort": "deep", "capabilities": capabilities, "plugins": PACKAGES,
        "research_modules": [], "input_files": materials,
        "run_budget": {"job_submissions": 8, "cpu_seconds": 36000, "worker_tasks": 8,
                       "tokens": 1000000, "api_calls": 8, "gpu_jobs": 0, "gpu_minutes": 0},
    }))
    result = cli(ROOT, "start", "--state", state, "--run-key", key, "--goal-config", grant, "--goal", question)
    return result["run_id"]


def dispatch(db, run: str, state: Path, ops: list[dict], rationale="Score the declared natural enzyme candidates."):
    v6_goal.ensure_task(db, run)
    decision = lead(db, run, state)("gx_decide_revision", {"decision": {"ops": ops, "rationale": rationale}})
    if "aliases" not in decision:
        raise AssertionError(decision)
    return decision


def wait_outputs(db, run: str, methods: list[str]) -> dict:
    """Collect one actual node per method, including hash-verified manifests and output descriptors."""
    deadline = time.monotonic() + 1800
    expected = set(methods)
    while True:
        v6_jobs.advance(db, run)
        nodes = db.execute("SELECT node_id,status,job_id,json_extract(spec_json,'$.capability') AS method "
                           "FROM v6_nodes WHERE run_id=?", (run,)).fetchall()
        chosen = [node for node in nodes if node["method"] in expected]
        if len(chosen) == len(expected) and all(node["status"] in v6_jobs.NODE_TERMINAL for node in chosen):
            break
        if time.monotonic() >= deadline:
            raise AssertionError(f"Wait for {methods}: {[dict(n) for n in nodes]}")
        time.sleep(0.5)
    results = {}
    for node in chosen:
        if not node["job_id"]:
            failure = db.execute("SELECT reason FROM events WHERE kind='v6.node.settled' AND subject_id=?"
                                 " ORDER BY rowid DESC LIMIT 1", (node["node_id"],)).fetchone()
            raise AssertionError((dict(node), failure[0] if failure else None))
        proof = manifest.read_manifest(db, node["job_id"])
        if node["status"] != "SUCCEEDED":
            logs = [ArtifactService(db).read_bytes(log["artifact_ref"])[-4000:].decode(errors="replace")
                    for log in proof["completion"]["logs"] if log["output_name"] == "stderr"]
            raise AssertionError(f"{node['method']} {node['status']}: {proof['completion']['failure']} {logs}")
        outputs = {row["output_name"]: row for row in proof["completion"]["outputs"]}
        results[node["method"]] = {"proof": proof, "outputs": outputs}
    return results


def read_report(db, output: dict) -> dict:
    return json.loads(ArtifactService(db).read_bytes(output["artifact_ref"], expected_sha256=output["sha256"]))
