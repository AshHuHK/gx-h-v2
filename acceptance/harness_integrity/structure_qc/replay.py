"""Compare published structure controls through the normal GX research and CPU Job entries."""
import argparse
import hashlib
import json
from math import isclose
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "gx-h")]
from acceptance.v62a.interleavings_fixture import Scenario, draft
from gx_core.artifacts import ArtifactService
from gx_core.domain import ids
from gx_core.p0 import manifest

METHOD = "org.gx.deposited-structure-qc@1.0.0"
EXAMPLES = ROOT / "examples/deposited-structure-controls"
ARCHIVE = ROOT / "acceptance/science_capabilities/structure_controls"


def gx(*args):
    argv = [sys.executable, "-B", str(ROOT / "bin/gx-p0"), *map(str, args)]
    result = subprocess.run(argv, capture_output=True, text=True, env={**os.environ, "GX_CODEX_OFFLINE": "1"})
    return result


def start(directory, entry, method, question):
    limits = dict(job_submissions=1, worker_tasks=12, cpu_seconds=60, api_calls=12,
                  tokens=120000, gpu_jobs=0, gpu_minutes=0, wall_hours=1)
    source = ARCHIVE / "materials" / f"{entry}.cif"
    config = directory / "grant.json"
    config.write_text(json.dumps(dict(project="public-deposition-qc", research_effort="deep", research_modules=[],
        plugins=[METHOD], capabilities=[method], run_budget=limits, workspace_budget=limits,
        input_files=[dict(role="structure", path=str(source), sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
                          acquisition=str(EXAMPLES / f"{entry}.json"))])))
    started = gx("research", "--state", directory / "state", "--goal", question,
                 "--goal-config", config, "--run-key", f"deposition-{entry}", "--timeout", "1e-12")
    if started.returncode not in (0, 75):
        raise ValueError(started.stderr + started.stdout)


def endpoint_rows(scenario, actor, output_ref):
    rows = []
    offset = 0
    while offset is not None:
        key = f"read-output-{offset}"
        args = dict(ref=output_ref, endpoint_offset=offset)
        page = scenario.call(actor, "gx_read_artifact", args, key)
        scenario.roots.delivery._arrived(actor.thread, actor.turn, dict(type="dynamicToolCall",
            tool="gx_read_artifact", id=key, arguments=args, status="completed", success=True,
            contentItems=[dict(type="inputText", text=ids.canonical_json(page))]))
        rows.extend(page["endpoint_rows"])
        offset = page["next_endpoint_offset"]
    return rows


def run_case(base, entry, method, question, oracle):
    directory = base / entry
    directory.mkdir()
    start(directory, entry, method, question)
    with Scenario(directory, reopen=True) as s:
        actor = s.next_actor("run")
        s.call(actor, "gx_query_catalog", {"kind": "all", "pi_method_scope": []}, "survey")
        source, = s.materials
        branch = dict(op="open_branch", branch="local:archive", hypothesis="The declaration and coordinates describe the selected chain.",
            alternative="The chain or its relevant positions may be absent.", method_family="deposited structure quality control",
            discriminating_observation=question, budget_limits=dict(job_submissions=1, cpu_seconds=60),
            stop_condition="Read the deposited chain and assess the coverage of the selected observation.")
        node = dict(op="add_node", node="local:read", branch="local:archive", capability=method, inputs=[source],
                    parameters={}, depends_on=[], question=question)
        plan = s.call(actor, "gx_decide_revision", {"decision": draft(branch, node, evidence=[source],
                                    watches=[dict(event="job_settled", subject_ref="local:read")])}, "measure")
        job = s.settle(plan["aliases"]["local:read"])
        proof = manifest.read_manifest(s.conn, job["job_id"])
        output, = proof["completion"]["outputs"]
        ref = output["artifact_ref"]
        measured = ArtifactService(s.conn).read_json(ref)
        assert measured["input_sha256"] == oracle["sha256"]["cif"] == proof["admission"]["inputs"][0]["sha256"]
        assert measured["chain"] == oracle["chain"]
        assert measured["declared_residues"] == oracle["deposited_positions"]
        assert measured["model_count"] == oracle["models"]
        if entry == "6BEN":
            assert oracle["declared_terminal_link"] and measured["closure_link_ids"] == oracle["deposited_connection_ids"]
            assert measured["mapped_models"] == oracle["terminal_models_measurable"] == len(measured["models"])
            for original, actual in zip(oracle["terminal_distances_A"], measured["models"], strict=True):
                assert isclose(original, actual["distance_A"], abs_tol=1e-10)
                assert actual["mapped_endpoint_atoms"] == actual["endpoint_atom_denominator"] == 4
            reason = "The deposited terminal covalent declaration and mapped terminal atoms support head-to-tail topology in this ensemble."
            selected = {"declared_closure", "mapped_models", "model_count", "model_1_distance_A"}
        else:
            assert not oracle["declared_terminal_link"] and oracle["terminal_models_measurable"] == 0
            assert measured["complete_backbones"] == measured["ca_count"] == oracle["observed_calpha_per_model"][0]
            assert measured["missing_label_positions"] == oracle["missing_calpha_positions"][0]
            reason = "The observed backbone covers the resolved internal segment. The terminal separation is unavailable."
            selected = {"declared_residues", "complete_backbones", "ca_count"}
        reader = s.next_actor("run")
        if ref not in s.brief(reader)["evidence_refs"]:
            s.call(reader, "gx_decide_revision", {"decision": draft(watches=[dict(event="job_settled",subject_ref=ref)])},
                   "await-output")
            reader = s.next_actor("run")
        rows = endpoint_rows(s, reader, ref)
        metric_refs = [ref + "#" + r["key"] for r in rows if r["id"] in selected]
        assert len(metric_refs) == len(selected)
        decision = {"rationale": reason, "evidence_refs": [ref], "metric_refs": metric_refs,
                    "ops": [dict(op="close_run",reason=reason, claim_refs=[],
                                 unresolved=["One deposit cannot establish the distribution across independent samples."])]}
        closure = s.call(reader, "gx_decide_revision", {"decision": decision}, "close")
        s.advance()
        cold = gx("status", "--state", s.state, "--run-id", s.run_id)
        assert cold.returncode == 0, cold.stderr + cold.stdout
        status = json.loads(cold.stdout)
        assert status["run_id"] == s.run_id and status["goal_status"] == "CLOSED", status
        assert len(s.rows("SELECT job_id FROM jobs WHERE run_id=?", s.run_id)) == 1
        return dict(run=s.run_id, job=job["job_id"], status=job["status"], method=proof["admission"]["capability"],
                    input=proof["admission"]["inputs"], output=output, digest=proof["manifest_hash"],
                    operator_status_run=status["run_id"], goal_status=status["goal_status"], observed=measured, endpoint_rows=rows,
                    lead_decision=closure["decision_ref"], decision_event=closure["event_id"],
                    decision_text=reason, cited_metrics=metric_refs)


def main():
    from acceptance.harness_integrity.structure_qc.oracle import observations

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    checked = observations()
    receipt = dict(source_commit=subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"],text=True).strip(),
                   entry="gx-p0 research → native scripted decision → detached CPU Job → Lead reads named output → gx-p0 status",
                   source_inventory="acceptance/science_capabilities/structure_controls/sources.json",
                   new_model_calls=0,new_gpu_jobs=0, jobs={}, independent=checked)
    with tempfile.TemporaryDirectory(prefix="gx-deposited-qc-") as work:
        for entry, method, question in [
                ("6BEN", "deposited-macrocycle-qc@1","Does the deposition declare a head-to-tail bond, and in how many conformers are the terminals visible?"),
                ("1QYS", "deposited-backbone-qc@1","How much of the deposited polymer has a complete experimental backbone?")]:
            receipt["jobs"][entry] = run_case(Path(work), entry, method, question, checked[entry])
    args.receipt.write_text(json.dumps(receipt, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
