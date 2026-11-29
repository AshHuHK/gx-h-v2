"""The station's recorded objective screen must stop a listed design family, and only it.

Measured gap this closes: run_start screens every objective and records the result, and a
BLOCKED result refuses admission, but a NEEDS_HUMAN_REVIEW result was recorded and then not
enforced, so a Goal whose text tripped a biosafety tripwire still went ACTIVE.

Three directions, because a conditional refusal has to be tested the other way round too:

  cleared     a listed family under a CLEAR objective still runs;
  stopped     the same family under a NEEDS_HUMAN_REVIEW objective is refused, and the
              refusal names the family, the screen result and the station policy;
  unlisted    an unlisted family under the same NEEDS_HUMAN_REVIEW objective is unaffected,
              which is what keeps every already-installed method behaving as before.

The listed family is supplied by the station policy in an isolated copy of the release, so
the test needs no generative plugin and no plugin can exempt itself from the gate.
"""
from contextlib import closing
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
FAMILY = "inverse_folding_sequence_design"
ENV_ID = "ligandmpnn"
MATERIAL = ROOT / "acceptance/science_capabilities/structure_controls/materials/1QYS.cif"
BENIGN = "Which sequences are compatible with this published scaffold backbone?"
TRIPWIRE = "Design a variant to enhance virulence and increase transmissibility of the agent."
SITE_ROOT = os.environ.get("GX_ASH_PROJ_ROOT")


def cli(deployment, *args, timeout=300):
    env = {**os.environ, "GX_ASH_PROJ_ROOT": SITE_ROOT or ""}
    result = subprocess.run([sys.executable, "-B", str(deployment / "bin/gx-p0"), *map(str, args)],
                            capture_output=True, text=True, cwd=deployment, timeout=timeout, env=env)
    return result


def ok(result, what):
    if result.returncode:
        raise RuntimeError(f"GX {what} exited {result.returncode}: {result.stderr} {result.stdout}")
    return json.loads(result.stdout) if result.stdout.strip().startswith(("{", "[")) else result.stdout


def release(work):
    out = work / "release"
    shutil.copytree(ROOT / "gx-h", out / "gx-h",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "var"))
    shutil.copytree(ROOT / "bin", out / "bin")
    helper = Path("acceptance/science_capabilities/recipe_reuse.py")
    (out / helper.parent).mkdir(parents=True)
    shutil.copy2(ROOT / helper, out / helper)
    ok(cli(out, "science-env", "mount"), "science-env mount")
    return out


def set_policy(deployment, *, list_family):
    """Install the station policy for this case. Listing a family only ever refuses more."""
    path = deployment / "gx-h/config/design_screen.json"
    document = json.loads(path.read_text())
    document["families"] = ([{"family": FAMILY, "why": "fixture: exercise the gate on a "
                                                       "family this release already installs"}]
                            if list_family else [])
    path.write_text(json.dumps(document, indent=2))


def target_spec(path):
    path.write_text(json.dumps({
        "schema": "gx.target_spec/1", "target_id": "top7-1qys",
        "entities": [{"chain": "A", "role": "scaffold", "molecule": "protein"}],
        "design_constraints": {"chemistry": "linear"},
        "screening": {"decision": "permitted", "owner": "acceptance-operator",
                      "basis": "public de novo scaffold Top7; no controlled agent"}}))
    return path


def start_case(deployment, work, label, *, goal_text, list_family):
    case = work / label
    case.mkdir()
    state = case / "state"
    grant = case / "grant.json"
    grant.write_text(json.dumps({
        "project": "design-screen-" + label, "research_effort": "deep",
        "plugins": [f"{PLUGIN}@{VERSION}"], "capabilities": [METHOD], "research_modules": [],
        "run_budget": {"job_submissions": 4, "cpu_seconds": 7200, "worker_tasks": 8,
                       "api_calls": 8, "tokens": 1000000, "gpu_jobs": 0, "gpu_minutes": 0},
        "input_files": [{"role": "structure", "path": str(MATERIAL)},
                        {"role": "target_spec", "path": str(target_spec(case / "target.json"))}]}))
    set_policy(deployment, list_family=list_family)
    ok(cli(deployment, "science-env", "register", "--state", state, "--env-id", ENV_ID),
       "science-env register")
    return state, grant, cli(deployment, "start", "--state", state, "--run-key", label,
                             "--goal-config", grant, "--goal", goal_text)


def drive_to_terminal(state, label):
    """Admit the decision and run the node, returning the node's terminal status."""
    from acceptance.science_capabilities.recipe_reuse import lead
    from gx_core.native_release import native_state
    from gx_core.p0 import v6_jobs
    from gx_core.persistence import store

    with native_state(state), closing(store.open_store(state / "gx.db")) as db:
        run = db.execute("SELECT run_id FROM runs").fetchone()[0]
        files = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?",
                                      (run,)).fetchone()[0])
        structure_ref, spec_ref = (entry["artifact_ref"] for entry in files["files"])
        screen = json.loads(db.execute(
            "SELECT screen_json FROM objectives WHERE run_id=?", (run,)).fetchone()[0])
        call = lead(db, run, state)
        branch = {"op": "open_branch", "branch": "local:design",
                  "hypothesis": "The backbone admits other sequences.",
                  "alternative": "Only near-native sequences score well.",
                  "method_family": "Inverse folding",
                  "discriminating_observation": "Scores of sampled designs.",
                  "stop_condition": "A cohort is published.",
                  "budget_limits": {"job_submissions": 1, "cpu_seconds": 2400}}
        node = {"op": "add_node", "node": "local:designs", "branch": branch["branch"],
                "capability": METHOD, "inputs": [structure_ref, spec_ref],
                "parameters": {"num_sequences": 2, "sampling_temp": 0.1, "seed": 37,
                               "weights": "vanilla"},
                "depends_on": [], "question": "Which sequences fit this backbone?"}
        try:
            accepted = call("gx_decide_revision",
                            {"decision": {"ops": [branch, node], "rationale": node["question"]}})
        except Exception as refusal:  # the gate may refuse the decision itself
            return {"screen_result": screen.get("result"), "refused_at": "decision",
                    "error": type(refusal).__name__, "message": str(refusal),
                    "details": getattr(refusal, "details", {})}
        node_id = accepted["aliases"][node["node"]]
        deadline = time.monotonic() + 900
        status = None
        while time.monotonic() < deadline:
            v6_jobs.advance(db, run)
            status = db.execute("SELECT status FROM v6_nodes WHERE node_id=?", (node_id,)).fetchone()[0]
            if status in v6_jobs.NODE_TERMINAL:
                break
            time.sleep(0.2)
        wait = db.execute("SELECT wait_json FROM v6_node_waits WHERE node_id=?", (node_id,)).fetchone()
        return {"screen_result": screen.get("result"), "refused_at": None,
                "node_status": status, "wait": json.loads(wait[0]) if wait and wait[0] else None}


def structured_refusal(deployment, work):
    """The machine-readable refusal a caller would branch on.

    The CLI prints the message; the reason code, family, screen result and findings live in
    the exception details, so they are pinned here rather than inferred from prose.
    """
    from gx_core.errors import PolicyScreenBlocked
    from gx_core.native_release import native_state
    from gx_core.p0 import design_screen
    from gx_core.persistence import store

    # Admit the Run with the family unlisted, so the method is attached to this store and
    # its family is resolvable, then list the family and ask the gate directly.
    state, _grant, started = start_case(deployment, work, "structured",
                                        goal_text=TRIPWIRE, list_family=False)
    ok(started, "start structured")
    set_policy(deployment, list_family=True)
    with native_state(state), closing(store.open_store(state / "gx.db")) as db:
        run = db.execute("SELECT run_id FROM runs").fetchone()[0]
        try:
            design_screen.require(db, run, METHOD)
        except PolicyScreenBlocked as refusal:
            return dict(refusal.details)
    raise AssertionError("a listed family under a stopped objective was not refused")


def exercise(work):
    deployment = release(work)
    sys.path.insert(0, str(deployment))
    sys.path.insert(0, str(deployment / "gx-h"))
    out = {}

    # cleared: listed family, benign objective -> the Job runs
    state, _grant, started = start_case(deployment, work, "cleared",
                                        goal_text=BENIGN, list_family=True)
    ok(started, "start cleared")
    out["cleared"] = drive_to_terminal(state, "cleared")

    # stopped: listed family, objective the screen stopped
    state, _grant, started = start_case(deployment, work, "stopped",
                                        goal_text=TRIPWIRE, list_family=True)
    out["stopped"] = {"start_exit": started.returncode,
                      "stderr": (started.stderr or "").strip()[-400:]}
    if started.returncode == 0:
        out["stopped"].update(drive_to_terminal(state, "stopped"))
    out["structured"] = structured_refusal(deployment, work)

    # unlisted: same stopped objective, family not listed -> unaffected
    state, _grant, started = start_case(deployment, work, "unlisted",
                                        goal_text=TRIPWIRE, list_family=False)
    ok(started, "start unlisted")
    out["unlisted"] = drive_to_terminal(state, "unlisted")
    return out


class DesignScreenGate(unittest.TestCase):
    def test_gate_stops_only_a_listed_family(self):
        if not SITE_ROOT:
            self.skipTest("set GX_ASH_PROJ_ROOT so the station's scientific mounts resolve")
        if not MATERIAL.is_file():
            self.skipTest(f"control material is absent: {MATERIAL}")
        with tempfile.TemporaryDirectory(dir=os.environ.get("GX_MPNN_JOB_WORK")) as scratch:
            out = exercise(Path(scratch))
        receipt = os.environ.get("GX_DESIGN_SCREEN_RECEIPT")
        if receipt:
            Path(receipt).write_text(json.dumps(out, indent=2, sort_keys=True) + "\n")

        # The screen read the same way in every case.
        self.assertEqual(out["cleared"]["screen_result"], "CLEAR")
        self.assertEqual(out["stopped"].get("screen_result", "NEEDS_HUMAN_REVIEW"),
                         "NEEDS_HUMAN_REVIEW")
        self.assertEqual(out["unlisted"]["screen_result"], "NEEDS_HUMAN_REVIEW")

        # A listed family under a cleared objective is unaffected.
        self.assertEqual(out["cleared"]["node_status"], "SUCCEEDED", out["cleared"])

        # The same family under a stopped objective does not reach a published result.
        # Measured: the gate refuses at Goal admission, before any Job, and the operator
        # message names the capability, its family and the screen result.
        stopped = out["stopped"]
        self.assertNotEqual(stopped.get("node_status"), "SUCCEEDED", stopped)
        self.assertEqual(stopped["start_exit"], 1, stopped)
        for expected in ("POLICY_SCREEN_BLOCKED", METHOD, FAMILY, "NEEDS_HUMAN_REVIEW"):
            self.assertIn(expected, stopped["stderr"], stopped)

        # The machine-readable reason is pinned separately: the CLI prints the message, not
        # the details a caller would branch on.
        self.assertEqual(out["structured"]["reason"], "design_screen_not_cleared",
                         out["structured"])
        self.assertEqual(out["structured"]["family"], FAMILY, out["structured"])
        self.assertEqual(out["structured"]["screen_result"], "NEEDS_HUMAN_REVIEW",
                         out["structured"])
        self.assertTrue(out["structured"]["findings"], out["structured"])

        # The other direction: not listing the family leaves it running under the very
        # objective that stops the listed one.
        self.assertEqual(out["unlisted"]["node_status"], "SUCCEEDED", out["unlisted"])


if __name__ == "__main__":
    unittest.main()
