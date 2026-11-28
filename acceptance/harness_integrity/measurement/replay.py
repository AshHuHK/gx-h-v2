"""Exercise registration, sealed CPU scores and public status on the published food-protein inputs."""
import argparse
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from acceptance.v62a.interleavings_fixture import Scenario, draft
from gx_core.artifacts import ArtifactService
from gx_core.p0 import manifest

ARCHIVE = ROOT / "acceptance/harness_final/gpu"
ORIGINALS = ARCHIVE / "released-originals"
SCORER = "mapped-structure-agreement@1"


def load(path):
    return json.loads(path.read_bytes())


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def materials(work):
    model = ARCHIVE / "first-run/model.cif"
    reference = work / "1F6S.cif"
    reference.write_bytes(gzip.decompress((ORIGINALS / "1F6S.cif.gz").read_bytes()))
    mapping = ORIGINALS / "mapping.json"
    short = work / "three.json"
    partial = load(mapping)
    partial["pairs"] = partial["pairs"][:3]
    short.write_text(json.dumps(partial))
    shifted = work / "shifted.json"
    offset = load(mapping)
    original_pairs = offset["pairs"]
    offset["pairs"] = [[a, original_pairs[(i + 1) % len(original_pairs)][1]]
                       for i, (a, _) in enumerate(original_pairs)]
    shifted.write_text(json.dumps(offset))
    other_directory = work / "changed-content"
    other_directory.mkdir()
    alternate = other_directory / reference.name
    alternate.write_bytes(reference.read_bytes() + b"\n# Version used by the input-substitution control.\n")
    prereg = load(ARCHIVE / "preregistration.json")
    expected = load(ARCHIVE / "role-scope/replay.json")["cases"]
    assert digest(model) == load(ARCHIVE / "first-run/inference.json")["model_sha256"]
    assert digest(reference) == prereg["custody"]["vault_digests"]["1F6S.cif"]
    assert digest(mapping) == prereg["custody"]["vault_digests"]["mapping.json"]
    assert digest(short) == expected["prefix_three"]["map_sha256"]
    assert digest(shifted) == expected["cyclic_offset"]["map_sha256"]
    assert len(load(ARCHIVE / "materials/P00711.json")["sequence"]) == 123
    return [{"role": role, "path": str(path), "sha256": digest(path)} for role, path in (
        ("model_prediction", model), ("reference", reference), ("mapping", mapping), ("partial_mapping", short),
        ("shifted_mapping", shifted), ("alternate_coordinates", alternate))]


def register(s, actor, label, model, reference, mapping, legacy):
    roles = (("prediction", model, "model"), ("reference", reference, "observed"), ("mapping", mapping, "auxiliary"))
    method = dict(capability=SCORER, output="agreement.json", input_role="reference",
                  metric_id="calpha_rmsd_A", unit="angstrom", parameters={})
    if not legacy:
        method["input_bindings"] = [dict(role=r, artifact_ref=a, kind=k) for r, a, k in roles]
        method["coverage"] = dict(count_metric_id="matched_positions", denominator=123, minimum=0.9, scope="mature chain")
    return s.call(actor, "gx_stage_claim", {
        "statement": label, "scope": load(ORIGINALS / "acquisition.json")["applicability"],
        "criteria": "Require adequate mature-chain coverage before comparing RMSD to the registered threshold.",
        "limitations": "One frozen prediction and one crystal of a mature chain.",
        "rationale": "Test the archived model on the explicitly pinned positions and native reference.",
        "level": "open", "evidence_refs": [model, reference, mapping],
        "prediction": dict(target="analysis", method=method, observable="/calpha_rmsd_A",
                           operator="le", threshold=2.0, data_refs=[reference]),
    }, "stage-" + label)["claim_ref"]


def cli(s):
    raw = subprocess.check_output([sys.executable, "-B", str(ROOT / "bin/gx-p0"), "status", "--state",
                                  str(s.state), "--run-id", s.run_id], text=True,
                                 env={**os.environ, "GX_CODEX_OFFLINE": "1"})
    return json.loads(raw)["claims"]


def check_case(work, files, case, legacy):
    grant = {"project": "published-chain-comparison", "research_effort": "deep", "research_modules": [], "input_files": files,
             "plugins": ["org.gx.archival-fold-calibration@1.0.0"], "capabilities": [SCORER]}
    directory = work / case
    directory.mkdir()
    grant["input_files"] = [dict(f) for f in files]
    for index, original in ((1, "acquisition.json"), (2, "map-origin.json")):
        descriptor = load(ORIGINALS / original)
        descriptor["source"], = descriptor["source"]
        path = directory / original
        path.write_text(json.dumps(descriptor))
        grant["input_files"][index]["acquisition"] = str(path)
    grant["run_budget"] = grant["workspace_budget"] = dict(job_submissions=2, worker_tasks=12,
        cpu_seconds=120, api_calls=12, tokens=120000, gpu_jobs=0, gpu_minutes=0, wall_hours=1)
    config = directory / "goal.json"
    config.write_text(json.dumps(grant))
    args = [sys.executable, "-B", str(ROOT / "bin/gx-p0"), "research", "--state", str(directory / "state"),
            "--goal", "Do the archived prediction and crystal agree to within 2 Å across the mature chain?",
            "--goal-config", str(config), "--run-key", "archived-comparison", "--timeout", "1e-12"]
    started = subprocess.run(args, text=True, capture_output=True, env={**os.environ, "GX_CODEX_OFFLINE": "1"})
    if started.returncode not in (0, 75):
        raise ValueError(started.stderr + started.stdout)
    with Scenario(directory, reopen=True) as s:
        s.lead = s.next_actor("run")
        s.call(s.lead, "gx_query_catalog", {"kind": "all", "pi_method_scope": []}, "opening-survey")
        model, reference, full, short, shifted, alternate = s.materials
        mapping = short if case == "partial" else full
        actual_model = alternate if case == "changed_model" else model
        actual_reference = alternate if case == "changed_reference" else reference
        used = shifted if case == "changed_mapping" else mapping
        label = "Whole-chain agreement on the registered " + case + " tuple"
        claim = register(s, s.lead, label, model, reference, mapping, legacy)
        branch = {"op": "open_branch", "branch": "local:measurement", "hypothesis": label,
                  "alternative": "The model and crystal could disagree under this fit.",
                  "method_family": "Mapped coordinate comparison", "discriminating_observation": "Read matched count and global RMSD.",
                  "budget_limits": {"job_submissions": 1, "cpu_seconds": 60}, "stop_condition": "One score is published."}
        node = {"op": "add_node", "branch": "local:measurement", "node": "local:fit", "capability": SCORER,
                "inputs": [actual_model, actual_reference, used], "parameters": {}, "depends_on": [],
                "question": "What are the matched-position count and coordinate RMSD on this map?"}
        decision = draft(branch, node, evidence=[model, reference, mapping, claim],
                         watches=[{"event": "job_settled", "subject_ref": "local:fit"}])
        adopted = s.call(s.lead, "gx_decide_revision", dict(decision=decision), "register-and-measure")
        reg = adopted["claim_revisions"][0]["maturity"]["registration"]
        settled = s.settle(adopted["aliases"]["local:fit"])
        sealed = manifest.read_manifest(s.conn, settled["job_id"])
        output, = sealed["completion"]["outputs"]
        score = ArtifactService(s.conn).read_json(output["artifact_ref"])
        first = s.rows("SELECT event_id FROM events WHERE kind='artifact.published' AND subject_id=?", output["artifact_ref"])[0]["event_id"]
        expected_key = {"partial": "prefix_three", "changed_mapping": "cyclic_offset",
                        "changed_model": "substitute_crystal_for_prediction"}.get(case, "committed")
        expected = load(ARCHIVE / "role-scope/replay.json")["cases"][expected_key]
        assert score["matched_positions"] == expected["matched"]
        assert math.isclose(score["calpha_rmsd_A"], expected["rmsd_A"], abs_tol=1e-8)
        assert first > reg["event_id"]
        actor = s.next_actor("run")
        # Make the Lead's decision from the real Job delivery, including its named scientific output.
        delivered = list(dict.fromkeys([settled["result_ref"], output["artifact_ref"]]))
        if not set(delivered) <= set(s.brief(actor)["evidence_refs"]):
            s.call(actor, "gx_decide_revision", dict(decision=draft(watches=[{"event": "job_settled",
                   "subject_ref": settled["result_ref"]}])), "await-job-delivery")
            actor = s.next_actor("run")
        prior = next(c for c in s.brief(actor)["claims"] if c["statement"] == label)
        cited = [r for r in delivered if r in s.brief(actor)["evidence_refs"]]
        assert cited, "No measured Job result reached the Lead"
        updated = s.call(actor, "gx_stage_claim", {
            "statement": label, "scope": load(ORIGINALS / "acquisition.json")["applicability"],
            "criteria": prior["criteria"], "limitations": prior["limitations"], "rationale": "Apply the original reading and coverage rule.",
            "level": "contested" if case == "full" and not legacy else "open", "evidence_refs": cited,
            "previous_claim_ref": prior["claim_revision_id"],
        }, "read-result")["claim_ref"]
        later = None
        if case == "full" and not legacy:
            later = register(s, actor, "Second registration after score exposure", model, reference, mapping, False)
        grounds = [*cited, updated]
        if later:
            grounds.extend([model, reference, mapping, later])
        applied = s.call(actor, "gx_decide_revision", {"decision": draft(evidence=grounds)}, "apply-score")
        claims = cli(s)
        final = next(c for c in claims if c["statement"] == label)
        maturity = final["maturity"]
        record = {"run_id": s.run_id, "registration": reg["event_id"], "artifact_publication": first,
                  "method_pin": reg["method_pin"], "job_id": settled["job_id"], "output": output,
                  "executed_inputs": sealed["admission"]["inputs"], "rmsd_A": score["calpha_rmsd_A"],
                  "matched": score["matched_positions"], "whole_chain_length": 123,
                  "cold_publication": final["publication"], "gaps": maturity["gaps"], "readings": maturity["results"],
                  "lead_citations": cited}
        events = s.rows("SELECT event_id,kind,subject_id FROM events WHERE run_id=? AND "
                        "(subject_id=? OR subject_id=? OR subject_id=?) ORDER BY event_id",
                        s.run_id, settled["job_id"], settled["node_id"], output["artifact_ref"])
        record["chronology"] = {
            "registration": reg["event_id"],
            "plan_committed": adopted["event_id"],
            "job_admitted": next(e["event_id"] for e in events if e["kind"] == "job.created"),
            "score_published": first,
            "node_settled": next(e["event_id"] for e in events if e["kind"] == "v6.node.settled"),
            "result_decision": applied["event_id"],
        }
        ids = list(record["chronology"].values())
        assert all(a < b for a, b in zip(ids, ids[1:])), record["chronology"]
        record["lead_decision_ref"] = applied["decision_ref"]
        record["cold_claim_revision"] = final["claim_revision_id"]
        record["cold_assessment"] = {"stage": maturity["stage"], "direction": maturity["direction"]}
        if later:
            after = next(c for c in claims if c["statement"] == "Second registration after score exposure")
            record["late_publication"] = after["publication"]
            record["late_registration"] = after["maturity"]["registration"]["event_id"]
            assert record["late_registration"] > first
        record["jobs"] = s.rows("SELECT capability_id,capability_version,status FROM jobs WHERE run_id=?", s.run_id)
        assert len(record["jobs"]) == 1 and record["jobs"][0]["capability_id"] == SCORER.split("@")[0]
        return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--legacy", action="store_true", help="Exercise the historical single-primary-input definition.")
    args = parser.parse_args()
    result = load(ARCHIVE / "first-run/result.json")
    old = [item["classification"] for item in result["predictions"]]
    assert old == ["registered_without_qualifying_result"] * 2
    archive_before = digest(ARCHIVE / "first-run/result.json")
    receipt = {"evidence": "Public CPU replay of previously published coordinates; scripted native Lead transport",
               "source_commit": subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip(),
               "archived_result_sha256": archive_before, "archived_machine_verdicts": old,
               "external_model_calls": 0, "new_gpu_jobs": 0, "cases": {}}
    try:
        with TemporaryDirectory(prefix="gx-mapped-measurement-") as temp:
            work = Path(temp)
            files = materials(work)
            for case in (["full"] if args.legacy else ["full", "partial", "changed_mapping", "changed_model", "changed_reference"]):
                receipt["cases"][case] = check_case(work, files, case, args.legacy)
        assert digest(ARCHIVE / "first-run/result.json") == archive_before
        cases = receipt["cases"]
        assert cases["full"]["cold_publication"]["direction"] == ("undetermined" if args.legacy else "opposed")
        if args.legacy:
            assert "measurement_verdicts" not in cases["full"]["cold_publication"]
        else:
            assert cases["partial"]["cold_publication"]["direction"] == "undetermined"
            assert cases["partial"]["cold_assessment"] == {"stage": "preregistered", "direction": "undetermined"}
            partial_publication = cases["partial"]["cold_publication"]
            assert partial_publication["level"] == "open" and not partial_publication["supporting_refs"]
            assert not partial_publication["opposing_refs"] and not cases["partial"]["readings"]
            for key, count, eligible in (("full", 122, True), ("partial", 3, False)):
                item = cases[key]["readings"][0] if eligible else next(
                    gap for gap in cases[key]["gaps"] if gap["kind"] == "insufficient_coverage")
                measurement = item["measurement"]
                coverage = measurement["coverage"]
                assert (coverage["numerator"], coverage["denominator"], coverage["eligible"]) == (count, 123, eligible)
                assert (coverage["count_metric_id"], coverage["minimum"], coverage["scope"]) == ("matched_positions", 0.9, "mature chain")
                assert coverage["count_metric_ref"]
                (verdict,) = cases[key]["cold_publication"]["measurement_verdicts"]
                assert verdict["verdict"] == ("opposed" if eligible else "insufficient")
                assert verdict["artifact_ref"] == cases[key]["output"]["artifact_ref"]
                assert verdict["metric_ref"] == measurement["metric_ref"]
                assert verdict["coverage"] == coverage
            for key in ("changed_mapping", "changed_reference", "changed_model"):
                rejected = cases[key]
                assert rejected["cold_publication"]["direction"] == "undetermined" and not rejected["readings"]
                assert any(g["kind"] == "different_registered_inputs" for g in rejected["gaps"])
                assert "measurement_verdicts" not in rejected["cold_publication"]
            assert cases["full"]["cold_publication"]["level"] == "contested"
            assert cases["full"]["output"]["sha256"] == digest(ARCHIVE / "first-run/agreement.json")
            assert cases["full"]["late_publication"]["retrospective_data_refs"]
            assert "measurement_verdicts" not in cases["full"]["late_publication"]
        receipt["outcome"] = "passed"
    except Exception as exc:
        receipt.update(outcome="failed", error=str(exc), exception=type(exc).__name__)
        raise
    finally:
        args.receipt.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
