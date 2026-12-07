"""Real CPU jobs consume two separate endpoints of the same upstream JSON file."""
from contextlib import ExitStack, closing
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from hypothesis import given, settings, strategies as st

from gx_core.artifacts import ArtifactService
from gx_core.p0 import manifest, research_report, upgrade_flags, v6_goal, v6_jobs, v6_decisions, v62_sources
from gx_core.persistence import store
from tests import test_conjunctive_claim_support as compare
from tests import test_v62_outputs as series
from tests.test_enzyme_pipeline_v3 import lead, native_state
from tests.test_v6_decisions import branch, draft, bind_native_fixture
from tests import test_v6_named_ports as named_ports
from tests.test_wave3_integrated_upgrade import _attach_run_flags


def package_at(directory, left_endpoint, require_rows):
    package = compare.comparison_package(directory)
    method = package / "series.json"
    spec = json.loads(method.read_bytes())
    declaration = spec["manifest"]
    declaration["entry"]["argv_template"].insert(-1, "{in.sibling}")
    output, = declaration["outputs"]
    endpoint_roles = {"left": "reference", "right": "sibling"}
    output["source_roles"].append("sibling")
    output["metric_specs"] = {endpoint: dict(reader="json/1", op="decimal/1", pointer="/" + endpoint,
                                            unit="1", places=0) for endpoint in endpoint_roles}
    method.write_text(json.dumps(spec))
    claims = {k: {"required_roles": ["readings", role], "input_endpoints": {"readings": k},
                  "metrics": [k]} for k, role in endpoint_roles.items()}
    claims["left"]["input_endpoints"]["readings"] = left_endpoint
    contract = {"version": "two-subtractions/1", "claim_dependencies": {"mean.json": claims}}
    if require_rows:
        contract["required_claims"] = {k: {"output_name": "mean.json", "metric_id": k, "operator": ">=",
                                          "unit": "1", "threshold": -100} for k in claims}
    (package / "plugin.py").write_text(
        f"def contract(capability):\n    return {contract!r}\n"
        'def validate(ctx, capability, refs, parameters, *, producers):\n'
        '    if len(refs) not in (2,3): raise ValueError("Expected one shared or two separate references")\n'
        'def bind(ctx, capability, refs, parameters):\n'
        '    return dict(readings=refs[0], reference=refs[1], sibling=refs[-1]), parameters\n'
        'def register(ctx):\n    ctx.capabilities.add_manifest("series.json")\n'
        '    ctx.goal_methods.register("instrument-series@1", validate=validate, bind=bind, science_contract=contract)\n')
    (package / "measure.py").write_text(
        "import json, sys\nfrom pathlib import Path\nbase, b, c, out = map(Path, sys.argv[1:])\n"
        "values = json.loads(base.read_bytes())\n"
        "for name, operand in [('left', b), ('right', c)]:\n"
        "    values[name] -= json.loads(operand.read_bytes())['value']\n"
        "(out / 'mean.json').write_text(json.dumps(values))\n")
    return package


def exercise(case, directory, *, depth, withdrawn, left_endpoint="left", cite_all=True, require_rows=False):
    with ExitStack() as resources:
        resources.enter_context(native_state(directory))
        db = resources.enter_context(closing(store.open_store(directory / "gx.db")))
        resources.enter_context(patch.object(series, "FIXTURE", package_at(directory, left_endpoint, require_rows)))
        (directory / "release").mkdir()
        (directory / "release/contracts").symlink_to(Path(series.__file__).resolve().parents[1] / "contracts")
        extra = []
        for name, value in (("ref_b", 7), ("ref_c", 1), ("subtract_d", 2)):
            original = directory / (name + ".json")
            original.write_text(json.dumps({"value": value}))
            extra.append({"role": name, "path": str(original)})
        run, first = series.start_series_goal(SimpleNamespace(enterContext=resources.enter_context), db, directory,
            readings={"left": 4, "right": 4}, extra_files=extra)
        case.run = run
        if require_rows:
            _attach_run_flags(db, run, {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True})
        files = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0])["files"]
        refs = {f["role"]: f["artifact_ref"] for f in files}
        assets = ArtifactService(db)
        origin = refs[withdrawn]
        raw = assets.read_bytes(origin)
        sid = v62_sources.persist_index(db, run, origin, assets.describe(origin)["sha256"], "original.json",
                                        "json", len(raw), {}, v62_sources.document_index(raw, "json"))
        nodes = []
        for i in range(depth):
            previous = nodes[-1]["node"] if nodes else first
            sub = [refs["subtract_d"]] if i else [refs["ref_b"], refs["ref_c"]]
            node = dict(op="add_node", node=f"local:step{i}", branch="local:b", capability=series.METHOD,
                        inputs=[previous, *sub], parameters={}, depends_on=[previous] if i else [],
                        question="Report both calibrated differences.")
            if i:
                node["input_ports"] = [{"index": 0, "output": "mean.json"}]
            nodes.append(node)
        decision = draft({**branch("b"), "budget_limits": {"cpu_seconds": 100, "job_submissions": depth}}, *nodes)
        aliases = v6_decisions.adopt(db, **bind_native_fixture(db, run, directory), decision=decision)["aliases"]
        ids = [aliases[n["node"]] for n in nodes]
        settled = named_ports.NamedOutputs.settle(case, ids, db)
        outputs = []
        for nid in ids:
            case.assertEqual(settled[nid]["status"], "SUCCEEDED", dict(settled[nid]))
            receipt = manifest.read_manifest(db, settled[nid]["job_id"])
            pub, = receipt["completion"]["outputs"]
            outputs.append(pub)
        v6_goal.ensure_task(db, run)
        call = lead(db, run, directory)
        selected = []
        cited = outputs if cite_all else outputs[-1:]
        for pub in cited:
            ref = pub["artifact_ref"]
            for endpoint in call("gx_read_artifact", {"ref": ref, "endpoint_offset": 0})["endpoint_rows"]:
                selected.append(f"{ref}#{endpoint['key']}")
        call("gx_decide_revision", {"decision": {"rationale": "Compared the two calibrations.",
            "evidence_refs": [p["artifact_ref"] for p in cited], "metric_refs": selected,
            "ops": [{"op": "close_run", "reason": "Retain both derived series.", "claim_refs": [], "unresolved": []}]}})
        v6_jobs.advance(db, run)
        def export(cursor=None):
            paths = research_report.export(db, run, directory / "exports", {}, as_of_seq=cursor)
            return json.loads(Path(paths["result"]).read_bytes()), Path(paths["report"]).read_text()
        before, _ = export()
        with store.transaction(db):
            store.transition(db, machine="source", subject_id=sid, to_state="RETRACTED", actor="auditor")
        current, md = export()
        return before, current, md, outputs


class EndpointLineageBranches(unittest.TestCase):
    def check(self, depth, withdrawn):
        with tempfile.TemporaryDirectory() as tmp:
            before, current, md, outputs = exercise(self, Path(tmp), depth=depth, withdrawn=withdrawn)
        readings = lambda doc: {(r["source_ref"], r["metric_id"]): r["value"] for r in doc["formal_readings"]}
        original, active = readings(before), readings(current)
        withheld = {(r["source_ref"], r["metric_id"]): (r["status"], r["reason_code"])
                    for r in current["final_decision"].get("withheld_readings", ())}
        failed = "left" if withdrawn == "ref_b" else "right"
        expected = {}
        for i, out in enumerate(outputs):
            ref = out["artifact_ref"]
            for key, start in (("left", -3), ("right", 3)):
                expected[(ref, key)] = start - i * 2
                if i:
                    parent, = [p for p in out["claim_dependencies"][key]["inputs"] if p["role"] == "readings"]
                    self.assertEqual((parent["artifact_ref"], parent["endpoint"]), (outputs[i-1]["artifact_ref"], key))
        self.assertEqual(original, expected)
        self.assertEqual(active, {k:v for k,v in expected.items() if k[1] != failed})
        self.assertEqual(withheld, {k:("UNASSESSED", "SOURCE_RETRACTED") for k in expected if k[1] == failed})
        self.assertIn(f"{failed} · UNASSESSED / SOURCE_RETRACTED", md)

    def test_same_file_two_hops(self):
        self.check(2, "ref_b")

    def test_only_final_output_cited_triggers_automatic_review_of_uncited_ancestor(self):
        with tempfile.TemporaryDirectory() as tmp:
            before, current, _, _ = exercise(self, Path(tmp), depth=2, withdrawn="ref_b", cite_all=False)
        self.assertEqual({r["metric_id"]: r["value"] for r in before["formal_readings"]}, {"left": -5, "right": 1})
        self.assertEqual([r["value"] for r in current["formal_readings"]], [1])
        self.assertEqual(current["final_decision"]["withheld_readings"][0]["reason_code"], "SOURCE_RETRACTED")

    def test_scientific_required_rows_follow_their_own_consumed_endpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            before, current, _, pubs = exercise(self, Path(tmp), depth=2, withdrawn="ref_b", require_rows=True)
        def rows(doc):
            return {(r["source_artifact_ref"], r["dimension"]): r for r in doc["evidence_table"]["rows"]
                    if r.get("required_claim") and r["dimension"] in ("left", "right")}
        prior, after = rows(before), rows(current)
        for pub in pubs:
            ref = pub["artifact_ref"]
            self.assertEqual(prior[(ref, "left")]["status"], "MET", prior[(ref, "left")])
            self.assertEqual(after[(ref, "left")]["status"], "UNASSESSED")
            self.assertIn("SOURCE_RETRACTED", after[(ref, "left")]["missing_reasons"])
            self.assertEqual(after[(ref, "right")]["status"], "MET")

    def test_unknown_consumed_endpoint_can_never_use_another_endpoint_of_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            before, _, _, _ = exercise(self, Path(tmp), depth=2, withdrawn="ref_b", left_endpoint="unpublished",
                                       cite_all=False)
        self.assertEqual([r["value"] for r in before["formal_readings"]], [1])
        excluded, = before["final_decision"]["withheld_readings"]
        self.assertEqual((excluded["metric_id"], excluded["reason_code"]), ("left", "ENDPOINT_UNBOUND"))

    @given(depth=st.integers(1, 3), withdrawn=st.sampled_from(("ref_b", "ref_c")))
    @settings(max_examples=6, deadline=None, database=None)
    def test_depth_and_independent_sibling(self, depth, withdrawn):
        self.check(depth, withdrawn)


if __name__ == "__main__":
    unittest.main()
