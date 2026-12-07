"""A registered CPU producer compares two independently acquired sources, then loses one."""
from contextlib import closing
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.p0 import manifest, research_report, v62_sources, v6_decisions, v6_goal, v6_jobs
from gx_core.persistence import store
from tests import test_v62_outputs as series
from tests.test_enzyme_pipeline_v3 import lead, native_state
from tests.test_v6_decisions import bind_native_fixture, branch, draft
from tests import test_v6_named_ports as named_ports


def comparison_package(directory):
    package = shutil.copytree(series.FIXTURE, directory / "comparison")
    declaration = package / "gx_plugin.json"
    doc = json.loads(declaration.read_bytes())
    doc["extensions"].append({"id": "dependencies", "contract": "goal_method", "version": "1.0"})
    declaration.write_text(json.dumps(doc))
    metrics = ["sample", "reference", "difference", "absolute_difference"]
    compared = metrics[2:]
    claims = {"assay": {"required_roles": ["readings"], "metrics": ["sample", *compared]},
              "reference": {"required_roles": ["reference"], "metrics": ["reference", *compared]}}
    contract = {"version": "comparison/1", "claim_dependencies": {"mean.json": claims}}
    (package / "plugin.py").write_text(
        f"def contract(capability):\n    return {contract!r}\n"
        'def register(ctx):\n    ctx.capabilities.add_manifest("series.json")\n'
        '    ctx.goal_methods.register("instrument-series@1", science_contract=contract)\n')
    path = package / "series.json"
    spec = json.loads(path.read_bytes())
    method = spec["manifest"]
    method["entry"]["argv_template"].insert(-1, "{in.reference}")
    output = method["outputs"][0]
    output["metric_specs"] = {m: {"reader": "json/1", "op": "decimal/1", "pointer": "/" + m,
                                  "unit": "1", "places": 0} for m in metrics}
    output["source_roles"].append("reference")
    method["outputs"] = [output]
    path.write_text(json.dumps(spec))
    (package / "measure.py").write_text(
        "import json, sys\nfrom pathlib import Path\na, b, out = map(Path, sys.argv[1:])\n"
        "sample, reference = (json.loads(p.read_bytes())['value'] for p in (a, b))\n"
        "delta = sample - reference\n"
        "(out / 'mean.json').write_text(json.dumps(dict(sample=sample, reference=reference, "
        "difference=delta, absolute_difference=abs(delta))))\n")
    return package


def exercise(case, directory):
    case.enterContext(native_state(directory))
    db = case.enterContext(closing(store.open_store(directory / "gx.db")))
    package = comparison_package(directory)
    case.enterContext(patch.object(series, "FIXTURE", package))
    (directory / "release").mkdir()
    (directory / "release/contracts").symlink_to(Path(series.__file__).resolve().parents[1] / "contracts")
    reference = directory / "standard.json"
    reference.write_text('{"value": 7}')
    run, sample_ref = series.start_series_goal(case, db, directory, readings={"value": 4},
        extra_files=[{"role": "reference", "path": str(reference)}])
    files = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0])["files"]
    ref = next(f["artifact_ref"] for f in files if f["role"] == "reference")
    assets = ArtifactService(db)
    raw = assets.read_bytes(ref)
    sid = v62_sources.persist_index(db, run, ref, assets.describe(ref)["sha256"], "standard.json",
                                    "json", len(raw), {}, v62_sources.document_index(raw, "json"))
    node = dict(op="add_node", node="local:compare", branch="local:b", capability=series.METHOD,
                inputs=[sample_ref, ref], parameters={}, depends_on=[], question="Compare the two readings.")
    answer = v6_decisions.adopt(db, **bind_native_fixture(db, run, directory),
        decision=draft({**branch("b"), "budget_limits": {"cpu_seconds": 60, "job_submissions": 1}}, node))
    nid = answer["aliases"]["local:compare"]
    case.run = run
    state = named_ports.NamedOutputs.settle(case, [nid], db)[nid]
    case.assertEqual(state["status"], "SUCCEEDED", dict(state))
    receipt = manifest.read_manifest(db, state["job_id"])
    output, = receipt["completion"]["outputs"]
    result_ref = output["artifact_ref"]
    v6_goal.ensure_task(db, run)
    call = lead(db, run, directory)
    metrics, offset = [], 0
    while offset is not None:
        page = call("gx_read_artifact", {"ref": result_ref, "endpoint_offset": offset})
        metrics.extend(page["endpoint_rows"])
        offset = page["next_endpoint_offset"]
    call("gx_decide_revision", {"decision": {"rationale": "Compared the instruments.", "evidence_refs": [result_ref],
        "metric_refs": [f"{result_ref}#{m['key']}" for m in metrics],
        "ops": [{"op": "close_run", "reason": "Retain the comparative readings.", "claim_refs": [], "unresolved": []}]}})
    v6_jobs.advance(db, run)
    case.assertEqual(db.execute("SELECT status FROM v6_goals WHERE run_id=?", (run,)).fetchone()[0], "CLOSED")
    def export(cursor=None):
        paths = research_report.export(db, run, directory / "exports", {}, as_of_seq=cursor)
        return json.loads(Path(paths["result"]).read_bytes()), Path(paths["report"])
    old, old_md = export()
    with store.transaction(db):
        store.transition(db, machine="source", subject_id=sid, to_state="RETRACTED", actor="instrument")
    cursor = v62_sources.head_seq(db)
    query = v62_sources.EvidenceQuery.current(db, run, "LEAD")
    assessments = {}
    for endpoint in old["final_decision"]["used_endpoints"]:
        outcome = query.assess(result_ref, "REPORT_FORMAL_METRIC", measurement=endpoint)
        assessments[endpoint["reading"]["metric_id"]] = (outcome.status, outcome.reason_code)
    at_cursor, md = export(cursor)
    auto, auto_md = export()
    return old, old_md, assessments, at_cursor, md, auto, auto_md, receipt


class ConjunctiveClaimSupport(unittest.TestCase):
    def test_partial_retraction_comparison_and_sibling_at_close_and_review(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        old, old_md, findings, current, md, auto, auto_md, receipt = exercise(self, directory)
        bound = receipt["completion"]["outputs"][0]["claim_dependencies"]
        self.assertEqual([i["role"] for i in bound["assay"]["inputs"]], ["readings"])
        self.assertEqual([i["role"] for i in bound["reference"]["inputs"]], ["reference"])
        def values(doc):
            return {m["metric_id"]: m["value"] for m in doc["report_view"]["metrics"]}
        self.assertEqual(values(old), {"sample": 4, "reference": 7, "difference": -3, "absolute_difference": 3})
        for key in ("difference", "absolute_difference", "reference"):
            self.assertEqual(findings[key], ("INELIGIBLE", "SOURCE_RETRACTED"))
            self.assertNotIn(f"| {key} |", md.read_text())
            self.assertIn(f"| {key} |", old_md.read_text())
        self.assertEqual(findings["sample"][0], "ELIGIBLE")
        self.assertEqual(values(current), {"sample": 4})
        self.assertEqual(values(auto), values(current))
        excluded = {r["metric_id"]: r for r in auto["final_decision"]["withheld_readings"]}
        self.assertEqual(set(excluded), {"reference", "difference", "absolute_difference"})
        for key, row in excluded.items():
            self.assertEqual((row["status"], row["reason_code"]), ("UNASSESSED", "SOURCE_RETRACTED"))
            self.assertIn(f"{key} · UNASSESSED / SOURCE_RETRACTED", auto_md.read_text())
        for key in ("difference", "absolute_difference"):
            self.assertEqual({i["role"]: i["status"] for i in excluded[key]["inputs"]},
                             {"readings": "ELIGIBLE", "reference": "INELIGIBLE"})
        self.assertNotEqual(auto_md, old_md)
        self.assertEqual(auto_md.read_bytes(), md.read_bytes())


if __name__ == "__main__":
    unittest.main()
