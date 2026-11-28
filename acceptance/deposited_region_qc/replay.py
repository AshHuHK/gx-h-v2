"""Cold operator installation, hot capability discovery and a measured Job on the same public Goal."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PACKAGES = ROOT / "examples/plugins"
METHOD_PACKAGE = PACKAGES / "deposited-region-qc"
SKILL_PACKAGE = PACKAGES / "deposited-region-interpretation"
PROVIDER = "org.gx.deposited-region-qc@1.0.0"
METHOD = "deposited-region-qc@1"
SKILL_PROVIDER = "org.gx.deposited-region-interpretation@1.0.0"
SKILL = "deposited-region-interpretation@1"
DEPENDENCY = "org.gx.polymer-record-qc@1.0.0"


def cli(station, *args, expected=0):
    process = subprocess.run([sys.executable, "-B", str(station / "bin/gx-p0"), *map(str, args)], cwd=station,
                             env={**os.environ, "GX_CODEX_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1"},
                             capture_output=True, text=True, timeout=120)
    if process.returncode != expected:
        raise RuntimeError(f"{args[0]} exited {process.returncode}: {process.stderr}\n{process.stdout}")
    return json.loads(process.stdout)


def run(product, work):
    station = work / "station"
    shutil.copytree(product / "gx-h", station / "gx-h", ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "var"))
    shutil.copytree(product / "bin", station / "bin")
    # Use the station's code for every callback, detached Job and CLI invocation.
    sys.path[:0] = [str(station / "gx-h"), str(ROOT), str(station / "gx-h/tests"), str(ROOT / "acceptance/v62a")]
    from gx_core import config
    from gx_core.artifacts import ArtifactService
    from gx_core.p0 import capability_wait, manifest, v62_outputs
    from acceptance.deposited_region_qc import reference
    from acceptance.harness_integrity.structure_qc.replay import endpoint_rows
    from acceptance.v62a.interleavings_fixture import draft
    from acceptance.v622.test_close import SurveyedStudy, actual_packet

    assert config.HARNESS_ROOT.resolve() == (station / "gx-h").resolve()
    assert not cli(station, "plugin", "verify", DEPENDENCY)["failures"]
    before = cli(station, "plugin", "verify", PROVIDER, expected=1)
    assert before["failures"].keys() == {PROVIDER}
    skill_digest = cli(station, "plugin", "digest", SKILL_PACKAGE)["sha256"]
    skill_install = cli(station, "plugin", "install", SKILL_PACKAGE, "--sha256", skill_digest)
    skill_verified = cli(station, "plugin", "verify", SKILL_PROVIDER)
    assert not skill_verified["failures"]
    assert skill_verified["plugins"][0]["contributions"]["knowledge_skills"] == [SKILL]
    state = work / "research/state"
    grant = work / "goal.json"
    pin = {"method": METHOD, "provider": PROVIDER}
    grant.write_text(json.dumps({"research_effort": "quick", "research_modules": [], "capabilities": [],
                                 "capability_options": [pin], "input_files": [{"role": "structure", "path": str(reference.STRUCTURE)}]}))
    opening = cli(station, "research", "--state", state, "--run-key", "deposited-top7-region",
                  "--goal", "What regional displacement and atom-distance observations are available in this public deposition?",
                  "--goal-config", grant, "--timeout", "0.000001", expected=75)
    run_id = opening["run_id"]
    with SurveyedStudy(state.parent, reopen=True) as study:
        actor = study.next_actor("run")
        skill = study.call(actor, "gx_query_catalog", {"kind": "skill", "reference": SKILL}, "read-skill")
        assert SKILL_PROVIDER in json.dumps(skill) and skill_digest in json.dumps(skill)
        terms = study.call(actor, "gx_query_catalog", {"kind": "skill", "query": "残基编号"}, "lookup-zh")
        assert SKILL in json.dumps(terms)
        result = study.call(actor, "gx_decide_revision", {"decision": {"rationale": "Await the approved regional analysis.",
            "ops": [{"op": "open_intent", "intent": "local:region", "question": "What is the regional model-one measurement?"},
                    {"op": "wait_capability", "intent": "local:region", "revision": 1, "capability": METHOD,
                     "reason": "Measure mapped atoms in the supplied deposition."}]}}, "park")
        intent = result["aliases"]["local:region"]
    options = ("--state", state, "--run-id", run_id)
    parked = cli(station, "status", *options)["waiting_for"]
    assert parked["kind"] == "WAITING_CAPABILITY"
    digest = cli(station, "plugin", "digest", METHOD_PACKAGE)["sha256"]
    controls = reference.FORMAL
    reference.check_frozen(reference.fixture_manifest(reference.report()), json.loads(controls.read_bytes()))
    admission = cli(station, "plugin", "admit", METHOD_PACKAGE, "--sha256", digest, "--fixtures", controls)
    assert admission["passed"] and all(case["passed"] for case in admission["cases"])
    assert admission["installed"]["sha256"] == digest and admission["fixtures_sha256"] == reference.digest(controls)
    verified = cli(station, "plugin", "verify", PROVIDER)
    assert not verified["failures"] and any(p["sha256"] == digest for p in verified["plugins"])
    wake, = cli(station, "capabilities", *options, "--refresh")["woken"]
    assert (wake["intent"], wake["provider"], wake["provider_digest"]) == (intent, PROVIDER, digest)
    assert not cli(station, "capabilities", *options, "--refresh")["woken"]
    expected = reference.report()["positive"]
    with SurveyedStudy(state.parent, reopen=True) as study:
        actor = study.next_actor("run")
        delivery, = [c for c in study.brief(actor)["trigger"]["changes"] if c["event"] == capability_wait.READY]
        assert {**delivery["capability_ready"], "event_id": delivery["event_id"]} == wake
        selected = study.call(actor, "gx_select_capability", {"action": "enable", "method": METHOD, "revision": 0}, "select")
        assert selected["active"][METHOD] == wake["digest"]
        args = {"decision": {"rationale": "Compare the supplied C-alpha region with the annotated atoms.",
            "reconsider_when": [{"event": "job_settled", "subject_ref": "local:region-qc"}],
            "ops": [{"op": "add_node", "node": "local:region-qc", "capability": METHOD, "inputs": study.materials,
                     "question": "What regional B median and distances are supported by these coordinates?",
                     "parameters": {"selection": json.dumps(expected["selection"])}},
                    {"op": "bind_intent", "intent": intent, "revision": wake["revision"], "nodes": ["local:region-qc"]}]}}
        decision = study.call(actor, "gx_decide_revision", args, "measure")
        node = study.settle(decision["aliases"]["local:region-qc"])
        assert node["status"] == "SUCCEEDED", node
        outputs = v62_outputs.published_outputs(study.conn, run_id, node["job_id"])
        out, = [o for o in outputs if o["output_name"] == "region-qc.json"]
        document = ArtifactService(study.conn).read_json(out["artifact_ref"])
        assert document["input_sha256"] == reference.digest(reference.STRUCTURE)
        for key, wanted in expected["summary"].items():
            assert abs(document[key] - wanted) <= 1e-8
        assert study.call(actor, "gx_decide_revision", args, "measure") == decision
        assert len(study.rows("SELECT job_id FROM jobs WHERE run_id=?", run_id)) == 1
        nxt = study.next_actor("run")
        if out["artifact_ref"] not in study.brief(nxt)["evidence_refs"]:
            study.call(nxt, "gx_decide_revision", {"decision": draft(watches=[{"event": "job_settled", "subject_ref": node["node_id"]}])}, "await-output")
            nxt = study.next_actor("run")
        rows = {r["id"]: r for r in endpoint_rows(study, nxt, out["artifact_ref"])}
        for key in expected["summary"]:
            row = rows[key]
            places = 2 if row["unit"] == "angstrom^2" else 3 if row["unit"] == "angstrom" else 0
            numeric = float(row["value"].split()[0])
            assert abs(numeric - document[key]) <= (0.5 * 10 ** -places + 1e-12 if places else 0), row
        proof = manifest.read_manifest(study.conn, node["job_id"])
        packet = actual_packet(study, nxt)
        metric_refs = {k: out["artifact_ref"] + "#" + rows[k]["key"] for k in expected["summary"]}
        rationale = "The selected region and all submitted reference atoms support a within-model displacement and distance summary."
        decision = {"rationale": rationale, "evidence_refs": [out["artifact_ref"]],
                    "metric_refs": [metric_refs[k] for k in ("region_declared", "region_ca_observed", "reference_observed",
                                                             "region_ca_b_median_A2", "min_nearest_reference_A")],
                    "ops": [{"op": "close_run", "reason": rationale, "claim_refs": [],
                             "unresolved": ["Solution dynamics and activity require independent observations."]}]}
        closed = study.call(nxt, "gx_decide_revision", {"decision": decision}, "close")
        study.advance()
        status = cli(station, "status", *options)
        assert status["goal_status"] == "CLOSED"
        return {"run_id": run_id, "transport": "scripted native callbacks with real local detached CPU Jobs", "provider_calls": 0,
                "pre_install_verification": before, "opening_option": pin,
                "skill": {"id": SKILL, "provider": SKILL_PROVIDER, "sha256": skill_install["sha256"],
                         "english_and_chinese_lookup": True}, "parked": parked, "admission": admission,
                "verified_plugins": [{"id": p["id"], "version": p["version"], "sha256": p["sha256"]} for p in verified["plugins"]],
                "wake": wake, "repeated_refresh_wakes": 0, "active": selected["active"], "job_id": node["job_id"],
                "admission_sha256": proof["admission_hash"], "completion_sha256": proof["manifest_hash"],
                "job_count_after_replay": 1, "input_sha256": document["input_sha256"], "input_ref": study.materials[0],
                "output_sha256": out["sha256"], "output_ref": out["artifact_ref"], "selection": document["selection"],
                "values": {k: rows[k]["value"] for k in expected["summary"]}, "readback_packet_sha256": packet["text_sha256"],
                "observed_refs": metric_refs, "closing_decision_ref": closed["decision_ref"],
                "closing_event": closed["event_id"], "closed_goal_status": status["goal_status"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--product", type=Path, default=ROOT)
    parser.add_argument("--work", type=Path)
    parser.add_argument("--receipt", type=Path)
    options = parser.parse_args()
    os.environ["GX_CODEX_OFFLINE"] = "1"
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    with tempfile.TemporaryDirectory() as temp:
        work = options.work.resolve() if options.work else Path(temp)
        work.mkdir(mode=0o700, parents=True, exist_ok=True)
        if any(work.iterdir()):
            parser.error("The isolated deployment and state require an empty --work directory")
        result = json.dumps(run(options.product.resolve(), work), indent=2, ensure_ascii=False) + "\n"
        if options.receipt:
            options.receipt.write_text(result)
        else:
            print(result, end="")
