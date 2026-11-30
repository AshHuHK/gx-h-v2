"""Export the closed Nth1 Goal after same-key reopen, using its normal research result.

From the release root run
    .venv/bin/python acceptance/science_plugins/trehalase_design/export_evidence.py --private /path/to/run
"""

import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import sys

CASE = Path(__file__).resolve().parent
SEARCH, SHORTLIST, RERANK = "horizyn1-author-search", "glycosidase-yeast-shortlist", "enzyme-ezhit"
THERMAL, PARENT = "enzyme-thermal-evidence", "trehalase-parent-prepare"
DESIGN, ASSAY = "trehalase-variant-proposal", "trehalase-assay-materials"
FOLD = ("sa-mpnn-stability", "thermompnn-stability")
KINETICS = ("catapro-activity", "catpred-activity", "dltkcat-activity")
COMPARE, REVIEW = "glycosidase-stability-compare", "glycosidase-activity-review"


def load(path):
    return json.loads(path.read_bytes())


def require(condition, message):
    if not condition:
        raise ValueError(message)


def pin(item):
    return item["artifact_ref"], item["sha256"]


def exportable_outputs(artifacts, jobs):
    """Read small reports and verify the digests of large outputs retained by GX."""
    documents, files = {}, {}
    for job in jobs:
        for item in job["outputs"]:
            ref, digest = pin(item)
            name = item["output_name"]
            if name.endswith((".json", ".jsonl", ".tsv", ".csv", ".txt")) and item["bytes"] <= 256 * 1024:
                data = artifacts.read_bytes(ref, expected_sha256=digest)
                filename = f"{job['method']['id']}-{name}"
                if filename in files:
                    filename = f"{job['job_id']}-{filename}"
                files[filename] = data
                if name.endswith(".json"):
                    documents[ref] = json.loads(data)
            else:
                check = artifacts.verify(ref)
                require(check["ok"] and check["observed_sha256"] == digest, f"Output digest mismatch at {ref}")
    return documents, files


def scientific_chain(result, documents):
    """Trace the cited final review back to exact producer output refs and digests."""
    jobs = [j for j in result["jobs"] if j["status"] == "SUCCEEDED"]
    produced = {pin(o): (j, o["output_name"]) for j in jobs for o in j["outputs"]}
    material = {pin(x): x["role"] for x in result["materials"]}
    cited = result["final_decision"]["evidence_refs"]
    (final,) = [j for j in jobs if j["method"]["id"] == REVIEW and any(o["artifact_ref"] in cited for o in j["outputs"])]
    pending, selected, inputs = [final], {}, {}
    while pending:
        job = pending.pop()
        method = job["method"]["id"]
        if method in selected:
            require(selected[method]["job_id"] == job["job_id"], f"Competing upstream Jobs for {method}")
            continue
        selected[method], inputs[method] = job, set()
        for item in job["inputs"]:
            identity = pin(item)
            if identity in material:
                inputs[method].add(("goal", material[identity]))
            else:
                parent, name = produced[identity]
                inputs[method].add((parent["method"]["id"], name))
                pending.append(parent)
    def reports(methods):
        return {(m, "report.json") for m in methods}

    expected = {
        SEARCH: {("goal", "query")}, SHORTLIST: {(SEARCH, "ranked.tsv"), (SEARCH, "report.json")},
        RERANK: {(SHORTLIST, "query.json")}, THERMAL: {(RERANK, "report.json"), ("goal", "conditions")},
        PARENT: reports((SHORTLIST, RERANK, THERMAL)) | {("goal", "conditions")},
        DESIGN: {(PARENT, "parent.json"), (PARENT, "structure.pdb")},
        ASSAY: {(PARENT, "parent.json"), (DESIGN, "panel.json")},
        **{m: {(DESIGN, "panel.json"), (PARENT, "structure.pdb")} for m in FOLD},
        **{m: {(DESIGN, "panel.json"), (ASSAY, "assay.json")} for m in KINETICS},
        COMPARE: reports(FOLD) | {(ASSAY, "stability-measurements.json")},
        REVIEW: reports((*KINETICS, COMPARE)) | {(ASSAY, "activity-measurements.json")},
    }
    require(inputs == expected, f"Unexpected input graph for the closing review: {inputs}")

    def output(method, name="report.json"):
        (record,) = [o for o in selected[method]["outputs"] if o["output_name"] == name]
        return record

    panel = output(DESIGN, "panel.json")
    structure = output(PARENT, "structure.pdb")
    assay = output(ASSAY, "assay.json")
    review, proposal, shortlist = (documents[output(m)["artifact_ref"]] for m in (REVIEW, DESIGN, SHORTLIST))
    shared = (("panel", panel, FOLD + KINETICS), ("structure", structure, FOLD), ("assay", assay, KINETICS))
    for role, record, models in shared:
        for method in models:
            consumed = [pin(i) for i in selected[method]["inputs"] if i["role"] == role]
            require(consumed == [pin(record)], f"{method} {role} mismatch")
        require(review[role + "_sha256"] == record["sha256"], f"Review {role} mismatch")
    require(review["parent_id"] == proposal["parent_id"] == "P32356", "Expected yeast Nth1")
    (rank,) = [r for r in shortlist["ranking"] if r["accession"] == review["parent_id"]]
    require(rank["sequence_sha256"] == review["sequence_sha256"] == proposal["sequence_sha256"], "Parent sequence mismatch")
    for role, item in (("parent", output(PARENT, "parent.json")), ("panel", panel), ("structure", structure)):
        require(proposal[role + "_sha256"] == item["sha256"], f"Proposal {role} mismatch")
    require((review["temperature_c"], review["ph"], review["duration_minutes"]) == (60, 7, 30), "Process mismatch")
    nominations = {k: v["selected"] for k, v in proposal["strategies"].items()}
    variants = {v["id"] for v in documents[panel["artifact_ref"]]["variants"]}
    require(set(nominations) == {"proteinmpnn", "homolog_consensus"}, "Expected two proposal strategies")
    require(set().union(*nominations.values()) == variants, "Proposal panel mismatch")
    stability = documents[output(COMPARE)["artifact_ref"]]
    require(variants == {v["id"] for v in review["rows"]}, "Integrated review variant mismatch")
    require(stability["n_common_scored"] == len(variants), "Stability comparison denominator mismatch")
    return {"jobs": {m: j["job_id"] for m, j in selected.items()}, "parent": rank,
            "selected_substitutions_by_strategy": nominations, "n_variants": len(variants),
            "shared_inputs": {role: {"artifact_ref": r["artifact_ref"], "sha256": r["sha256"]}
                              for role, r in (("panel", panel), ("structure", structure), ("assay", assay))},
            "review_ref": output(REVIEW)["artifact_ref"], "n_observed_variants": review["n_observed_variants"],
            "temperature_c": review["temperature_c"], "ph": review["ph"], "duration_minutes": review["duration_minutes"]}


def collect(root, private, dest, goal):
    sys.path.insert(0, str(root / "gx-h"))
    from gx_core.artifacts import ArtifactService
    from gx_core.native_release import native_state

    start, reopen = (load(private / (n + ".json")) for n in ("start", "reopen"))
    run, state = reopen["run_id"], private / "state"
    folder = state / "research" / run
    result = load(folder / "result.json")
    added = reopen["invocation"]["added"]
    require(result["run_id"] == start["run_id"] == run, "Run ID mismatch")
    require(result["goal_status"] == reopen["goal_status"] == "CLOSED" and result["closure"]["closed_event"],
            "Expected committed close")
    require(added == {"jobs": 0, "host_turns": 0}, "Expected same-key reopen without added work")
    with native_state(state), closing(sqlite3.connect((state / "gx.db").as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        service = ArtifactService(db)
        materials = {x["role"]: x for x in result["materials"]}
        require(set(materials) == {"query", "conditions"}, "Expected reaction and process conditions only")
        initial = {"query": {"rhea_id": 32676, "top_k": 3},
                   "conditions": {"target_temperature_c": 60, "ph": 7, "hold_minutes": 30}}
        uploads = load(goal)["input_files"]
        require({u["role"] for u in uploads} == set(initial), "Goal configuration materials mismatch")
        for upload in uploads:
            ref, digest = pin(materials[upload["role"]])
            data = (goal.parent / upload["path"]).read_bytes()
            require(hashlib.sha256(data).hexdigest() == digest == upload["sha256"] and
                    service.read_bytes(ref, expected_sha256=digest) == data, "Goal material mismatch")
            require(json.loads(data) == initial[upload["role"]], "Reaction query or process conditions mismatch")
        docs, files = exportable_outputs(service, [j for j in result["jobs"] if j["status"] == "SUCCEEDED"])
        chain = scientific_chain(result, docs)
        failed_jobs = """SELECT job_id, capability_id, status, exit_code, outcome_json FROM jobs
                         WHERE run_id=? AND status!='SUCCEEDED' ORDER BY created_at"""
        failures = [dict(r) for r in db.execute(failed_jobs, (run,))]
    receipt = {"run_id": run, "goal_status": result["goal_status"], "close_event": result["closure"]["closed_event"],
               "decision_ref": result["final_decision"]["decision_ref"], "decision_evidence_refs": result["final_decision"]["evidence_refs"],
               "materials": result["materials"], "scientific_chain": chain, "failed_attempts": failures,
               "start_added": start["invocation"]["added"], "same_key_reopen_added": added}
    dest.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (dest / name).write_bytes(data)
    for name in ("result.json", "DECISION.md"):
        shutil.copyfile(folder / name, dest / name)
    (dest / "receipt.json").write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n")
    print(f"{run}: {len(chain['jobs'])} verified Jobs, evidence exported to {dest}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--private", type=Path, required=True)
    parser.add_argument("--release", type=Path, default=CASE.parents[2])
    parser.add_argument("--dest", type=Path, default=CASE / "live")
    parser.add_argument("--goal", type=Path, default=CASE / "live" / "goal.json")
    args = parser.parse_args()
    collect(args.release.resolve(), args.private.resolve(), args.dest.resolve(), args.goal.resolve())
