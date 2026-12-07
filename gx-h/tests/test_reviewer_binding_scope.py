"""A second actual CPU worker reads one published conformer and settles its admitted endpoint."""
import hashlib
import json
import shutil
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from hypothesis import given, settings, strategies as st

from gx_core.p0 import design_charter, manifest, research_report, upgrade_flags, v6_decisions, v6_goal, v6_jobs, v6_native
from gx_core.p0.evidence_audit_closeout import build_evidence_table
from gx_core.persistence import store
from tests import test_v62_outputs as series
from tests.test_declared_consumer_preflight import TWO_CHAINS
from tests.test_track25_consensus_families import cohort, criteria
from tests.test_unified_assessment_receipts import claimed_range
from tests.test_v6_decisions import bind_native_fixture, branch, draft
from tests import test_v6_named_ports as named_ports
from tests.test_wave3_integrated_upgrade import _attach_run_flags


GENERATOR = "fixture-macrocycle-closure@1"
REVIEWER = "fixture-independent-review@1"


class ReviewerBindingScope(unittest.TestCase):
    def dispatch(self, tmp, db, method, refs, *, outcome="pass", branch_id=None, parent=None, independent=False):
        v6_goal.ensure_task(db, self.run)
        local = "local:" + outcome
        node = dict(op="add_node", branch=branch_id or "local:b", node=local, capability=method,
                    inputs=refs, parameters={}, depends_on=[parent] if parent else [],
                    question="Review the measurement at the bound port.")
        if independent:
            node["independent_repeat"] = True
        if parent:
            node["input_ports"] = [{"index": i, "output": out} for i, out in enumerate(self.reader_outputs, 2)]
        ops = [] if branch_id else [{**branch("b"), "budget_limits": {"cpu_seconds": 60, "job_submissions": 4}}]
        adopted = v6_decisions.adopt(db, **bind_native_fixture(db, self.run, tmp), decision=draft(*ops, node))
        node_id = adopted["aliases"][local]
        state = named_ports.NamedOutputs.settle(self, [node_id], db)[node_id]
        return state, adopted["aliases"].get("local:b", branch_id)

    def experiment(self, outcome, *, generated="AG", endpoint="AG", retry=False, legacy=False, triad=False, mixed=False,
                   review_geometry=False, cohort_first=None, qualified=True, mixed_generator=False):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        db = self.enterContext(closing(store.open_store(tmp / "gx.db")))
        pkg = shutil.copytree(series.FIXTURE, tmp / "package")
        path = pkg / "gx_plugin.json"
        descriptor = json.loads(path.read_bytes())
        descriptor["extensions"].extend([{"id": "review", "contract": "capability", "version": "1.0"},
                                         {"id": "goals", "contract": "goal_method", "version": "1.0"}])
        path.write_text(json.dumps(descriptor))
        target = dict(schema="gx.target_spec/1", target_id="audit-fixture",
                      entities=[dict(role="target", chain="A"), dict(role="binder", chain="P")],
                      design_constraints=dict(chemistry="head_to_tail_amide"))
        target_sha = hashlib.sha256(json.dumps(target).encode()).hexdigest()
        frozen = criteria(1, False, direct=False)
        frozen["target_spec_sha256"] = target_sha
        frozen["dimensions"]["geometry"].update(required=True, closure_required=True, chemistry="head_to_tail_amide",
                                                bond_range_angstrom=[1.28, 1.38])
        rule = tmp / "criteria.json"
        rule.write_text(json.dumps(frozen))
        criteria_sha = hashlib.sha256(rule.read_bytes()).hexdigest()
        coordinate = TWO_CHAINS.replace("1.346 3 1", "1.33 3 1")
        # Separate the receptor and complete the peptide backbone and sidechains so that
        # the real consumer accepts the coordinates for a general downstream review.
        for old, new in (("1 3.000 5 1", "1 23.000 5 1"), ("4.000 5 1", "24.000 5 1"),
                         ("1.200 5 1", "21.200 5 1"), ("0.000 5 1", "20.000 5 1")):
            coordinate = coordinate.replace(old, new)
        bond_loop = "#\nloop_\n_struct_conn"
        coordinate = coordinate.replace(bond_loop, """ATOM 9 C C ALA P 1 P 1 2.4 4.3 1
ATOM 10 O O ALA P 1 P 1 2.8 5 1
ATOM 11 C CB ALA P 1 P 1 2.2 3 0
ATOM 12 N N GLY P 2 P 2 0.7 5 1
ATOM 13 O O GLY P 2 P 2 -0.5 3.1 2
""" + bond_loop)
        cohort_doc = cohort(generated, 1, criteria_sha, "MET")
        cohort_doc["candidates"].clear()
        sources = {}
        for name, output in ((generated, "selected.cif"), ("AS", "control.cif")):
            body = coordinate if name != "AS" else coordinate.replace("GLY P", "SER P").replace("P 2 GLY", "P 2 SER")
            if name == "AS":
                body = body.replace(bond_loop, "ATOM 14 C CB SER P 2 P 2 1.8 4 2\n"
                                    "ATOM 15 O OG SER P 2 P 2 2.2 4 3\n" + bond_loop)
            entry, = cohort(name, 1, criteria_sha, "MET")["candidates"]
            entry.update(sequence=name, structure=dict(artifact_ref=output, sha256=hashlib.sha256(body.encode()).hexdigest(),
                                                        format="mmcif"))
            entry["evaluation_lineage"].update(target_spec_sha256=target_sha)
            cohort_doc["candidates"].append(entry)
            sources[output] = body
        sources["cohort.json"] = json.dumps(cohort_doc)
        roles = ["target_spec", "evaluation_criteria"]
        bindings = [("structure", "selected.cif")]
        if cohort_first is not None:
            bindings.insert(0 if cohort_first else 1, ("parent_cohort", "cohort.json"))
        self.reader_outputs = [output for _, output in bindings]
        base_manifest = json.loads((pkg / "series.json").read_bytes())
        generator_outputs = [("selected.cif", "cif_structure", "chemical/x-cif"),
                             ("control.cif", "cif_structure", "chemical/x-cif"),
                             ("cohort.json", "gx_candidate_cohort", "application/json")]
        generator_roles = list(roles)
        extra_inputs = [{"role": roles[1], "path": str(rule)}]
        if mixed_generator:
            dataset = tmp / "holdout.json"
            dataset.write_text(json.dumps({"scope":{"candidate":"AG"}, "accepted":False}))
            extra_inputs.append({"role":"dataset", "path":str(dataset)})
            generator_roles.append("dataset")
            generator_outputs.append(("holdout.json", "benchmark_check", "application/json"))
        reviewer_outputs = [("check.json", "reader_check", "application/json")]
        if review_geometry:
            reviewer_outputs.append(("remeasured.cif", "cif_structure", "chemical/x-cif"))
        for method, filename, script, ports, outputs in (
            (GENERATOR, "series.json", "measure.py", generator_roles, generator_outputs),
            (REVIEWER, "review.json", "review.py", [*roles, *(r for r, _ in bindings)], reviewer_outputs)
        ):
            desc = dict(base_manifest, manifest=dict(base_manifest["manifest"]), entry_script=script)
            m = desc["manifest"]
            m.update(capability_id=method.partition("@")[0],
                     source={"path": "{harness}/plugins/installed/org.example.instrument-series/1.0.0/" + script},
                     entry={"argv_template": ["{env.python}", "-I", "-B", "{entry_script}",
                                               *["{in." + r + "}" for r in ports], "{out.dir}"]},
                     outputs=[dict(name=n, kind="file:" + k, media_type=media, required=True, nature="model_prediction",
                                   source_roles=ports) for n, k, media in outputs])
            if mixed_generator and method == GENERATOR:
                for decl in m["outputs"]:
                    decl["source_roles"] = ["dataset"] if decl["name"] == "holdout.json" else roles
            (pkg / filename).write_text(json.dumps(desc))
        (pkg / "measure.py").write_text("from pathlib import Path\nimport sys\nout=Path(sys.argv[-1])\n" +
            "\n".join(f"(out / {k!r}).write_text({v!r})" for k, v in sources.items()))
        if mixed_generator:
            with (pkg / "measure.py").open("a") as script:
                script.write("\n(out / 'holdout.json').write_bytes(Path(sys.argv[-2]).read_bytes())\n")
        switch = tmp / "instrument"
        switch.write_text(outcome)
        actual_scope = dict(candidate=endpoint)
        if qualified:
            actual_scope["phase"] = "review"
        (pkg / "review.py").write_text(
            "from pathlib import Path\nimport json, sys\n"
            f"outcome=Path({str(switch)!r}).read_text()\n"
            "assert all(Path(raw).read_bytes() for raw in sys.argv[1:-1])\n"
            "if outcome=='crash': raise SystemExit('instrument unavailable')\n"
            f"doc={{'scope':{actual_scope!r}, 'check':outcome=='pass', "
            "'benchmark_flag':{'value':False, 'scope':{'candidate':'AG'}}}\n"
            "(Path(sys.argv[-1])/'check.json').write_text(json.dumps(doc))\n")
        rules = {GENERATOR: {"frozen_closure_geometry": claimed_range([0.128, 0.138])},
                 REVIEWER: {"independent_check": dict(metric_id="check", expected=True, output_name="check.json",
                                                     scope={"candidate": generated})}}
        if mixed_generator:
            rules[GENERATOR]["holdout_identity"] = dict(metric_id="accepted", output_name="holdout.json",
                                                        expected=True, scope={"candidate":"AG"})
        if cohort_first is not None:
            rules[REVIEWER]["independent_check"].pop("scope")
        dependencies = {}
        if review_geometry:
            with (pkg / "review.py").open("a") as script:
                script.write("(Path(sys.argv[-1])/'remeasured.cif').write_bytes(Path(sys.argv[-2]).read_bytes())\n")
            rules[REVIEWER]["frozen_closure_geometry"] = claimed_range([0.14, 0.15])
        if mixed:
            rules[REVIEWER]["independent_check"].update(scope_type="conformer", scope={"candidate":generated,"phase":"review"})
            rules[REVIEWER]["reference_split"] = dict(metric_id="benchmark_flag", output_name="check.json",
                                                      expected=True, scope={"candidate":"AG"})
            dependencies = {"check.json": {"reference": {"metrics":["benchmark_flag"], "required_roles":["evaluation_criteria"]}}}
        (pkg / "plugin.py").write_text(f"""def contract(capability):
    return dict(version="fixture.review/1", target_role="target_spec", criteria_role="evaluation_criteria",
                required_claims={rules!r}[capability], claim_dependencies={dependencies!r} if capability=={REVIEWER!r} else {{}})
def register(ctx):
    ctx.capabilities.add_manifest('series.json')
    ctx.capabilities.add_manifest('review.json')
    for method in {tuple(rules)!r}:
        ctx.goal_methods.register(method, science_contract=contract)
""")
        (tmp / "release").mkdir()
        (tmp / "release/contracts").symlink_to(Path(series.__file__).resolve().parents[1] / "contracts")
        start = v6_goal.start
        def start_both(conn, spec, **opts):
            return start(conn, dict(spec, capabilities=[GENERATOR, REVIEWER]), **opts)
        with patch.object(series, "FIXTURE", pkg), patch.object(v6_goal, "start", start_both):
            self.run, src = series.start_series_goal(self, db, tmp, readings=target,
                                                      extra_files=extra_inputs)
        _attach_run_flags(db, self.run, {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True})
        refs = [f["artifact_ref"] for f in json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?",
                                                               (self.run,)).fetchone()[0])["files"]]
        indexed = []
        if mixed_generator:
            from gx_core.artifacts import ArtifactService
            from gx_core.p0 import v62_sources
            assets = ArtifactService(db)
            for ref in (refs[0], refs[-1]):
                raw = assets.read_bytes(ref)
                indexed.append(v62_sources.persist_index(db, self.run, ref, assets.describe(ref)["sha256"],
                    "original.json", "json", len(raw), {}, v62_sources.document_index(raw, "json")))
        generator, b = self.dispatch(tmp, db, GENERATOR, refs, outcome="generate")
        self.assertEqual(generator["status"], "SUCCEEDED", dict(generator))
        reader_args = refs[:len(roles)] + [generator["node_id"]] * len(bindings)
        if legacy:
            from gx_core.p0 import v62_outputs
            assess = v62_outputs.assess_required_claims
            def old_writer(*args, **kwargs):
                rows = assess(*args, **kwargs)
                for row in rows:
                    row.pop("scope_type")
                    row.pop("claim_binding_id")
                return rows
            with patch.object(v62_outputs, "freeze_claim_bindings"), patch.object(v62_outputs, "assess_required_claims", old_writer):
                worker, _ = self.dispatch(tmp, db, REVIEWER, reader_args, outcome=outcome, branch_id=b, parent=reader_args[-1])
        else:
            worker, _ = self.dispatch(tmp, db, REVIEWER, reader_args, outcome=outcome, branch_id=b, parent=reader_args[-1])
        self.assertEqual(worker["status"], "FAILED" if outcome == "crash" else "SUCCEEDED", dict(worker))
        admission = manifest.read_manifest(db, worker["job_id"])["admission"]
        if legacy:
            original = db.execute("""SELECT json_extract(payload_json,
                '$.scientific_settlement.required_claim_assessments[0]') FROM events WHERE subject_id=?
                AND new_state='SUCCEEDED'""", (worker["job_id"],)).fetchone()
            self.assertNotIn("claim_binding_id", json.loads(original[0]))
            self.assertNotIn("claim_bindings", admission["science_contract"])
        checkpoints = []
        def checkpoint(job):
            table = build_evidence_table(db, self.run)
            row, = [r for r in table["rows"] if r.get("job_id") == job and r["dimension"] == "independent_check"]
            checkpoints.append({"job": job, "binding": row.get("claim_binding_id"), "status": row["status"],
                                "formal": {r["candidate"]: r["molecule_verdict"] for r in table["molecule_adjudications"]}})
        if retry:
            if triad:
                checkpoint(worker["job_id"])
            failed = design_charter.settlement_view(db, self.run, db.execute("SELECT MAX(event_id) FROM events").fetchone()[0],
                                                    job_ids=[worker["job_id"]])[0]["required_claim_assessments"][0]
            switch.write_text("pass")
            worker, _ = self.dispatch(tmp, db, REVIEWER, reader_args, outcome="retry", branch_id=b, parent=reader_args[-1])
            self.assertEqual(worker["status"], "SUCCEEDED", dict(worker))
            if triad:
                checkpoint(worker["job_id"])
                switch.write_text("fail")
                worker, _ = self.dispatch(tmp, db, REVIEWER, reader_args, outcome="repeat", branch_id=b,
                                          parent=reader_args[-1], independent=True)
                self.assertEqual(worker["status"], "SUCCEEDED", dict(worker))
                checkpoint(worker["job_id"])
        else:
            failed = None
        v6_goal.ensure_task(db, self.run)
        packet = json.loads(db.execute("SELECT snapshot_json FROM research_contexts WHERE run_id=? "
                                     "ORDER BY event_cursor DESC LIMIT 1", (self.run,)).fetchone()[0])
        check, = [r for s in packet["scientific_settlements"] for r in s["required_claim_assessments"]
                  if r["dimension"] == "independent_check" and r["job_id"] == worker["job_id"]]
        v6_decisions.adopt(db, **bind_native_fixture(db, self.run, tmp), decision=v6_native._close_decision(
            dict(conclusion="Archived the independent review.", evidence_refs=[src], stop_reason="SCIENTIFIC_COMPLETION")))
        v6_jobs.advance(db, self.run)
        paths = research_report.export(db, self.run, tmp, {})
        result = json.loads(Path(paths["result"]).read_bytes())
        self.assertIn("independent_check", Path(paths["report"]).read_text())
        probe = {"outcome": outcome, "retry": retry, "closed": db.execute("SELECT status FROM v6_goals").fetchone()[0],
                 "binding": admission["science_contract"].get("claim_bindings", {}).get("independent_check"),
                 "brief": check, "rows": [r for r in result["evidence_table"]["rows"] if r["dimension"] == "independent_check"],
                 "formal": {r["candidate"]: r["molecule_verdict"] for r in result["molecule_adjudications"]},
                 "promotable": result["promotable_candidates"], "failed": failed, "checkpoints": checkpoints}
        if mixed or mixed_generator:
            name = "holdout_identity" if mixed_generator else "reference_split"
            probe["benchmark"], = [r for r in result["evidence_table"]["rows"] if r["dimension"] == name]
            probe["scopes"] = result["evidence_table"].get("claim_scope_adjudications", [])
        if mixed_generator:
            probe["data_ref"] = refs[-1]
            probe["reviews"] = []
            for sid in indexed:
                with store.transaction(db):
                    store.transition(db, machine="source", subject_id=sid, to_state="RETRACTED", actor="auditor")
                paths = research_report.export(db, self.run, tmp, {})
                current = json.loads(Path(paths["result"]).read_bytes())
                row, = [r for r in current["evidence_table"]["rows"] if r["dimension"] == "holdout_identity"]
                probe["reviews"].append(row)
        if review_geometry:
            probe["geometry_binding"] = admission["science_contract"]["claim_bindings"]["frozen_closure_geometry"]
            probe["coordinate_rows"] = [r for r in result["evidence_table"]["rows"] if r["dimension"] == "frozen_closure_geometry"]
            probe["coordinate_brief"], = [r for r in packet["closure_assessments"] if r["job_id"] == worker["job_id"]]
        return probe

    def assert_outcome(self, result, candidate, expected, promoted):
        row, = result["rows"]
        self.assertEqual(result["closed"], "CLOSED")
        self.assertEqual(result["brief"]["status"], expected)
        self.assertEqual((row["status"], row["affects_promotion"]), (expected, True))
        self.assertEqual(result["formal"], {candidate: "PROMOTABLE" if promoted else expected, "AS": "PROMOTABLE"})
        self.assertEqual(set(result["promotable"]), {candidate, "AS"} if promoted else {"AS"})
        binding = result["binding"]
        self.assertEqual(result["brief"]["claim_binding_id"], binding["binding_id"])
        self.assertEqual(row["claim_binding_id"], binding["binding_id"])
        self.assertEqual(row["bound_evaluations"], binding["subjects"])
        self.assertEqual(binding["subjects"][0]["cohort_pointer"], "/candidates/0")
        self.assertTrue(binding["subjects"][0]["cohort_ref"].startswith("gxa_"))

    def test_pass(self):
        self.assert_outcome(self.experiment("pass"), "AG", "MET", True)

    def test_crash(self):
        self.assert_outcome(self.experiment("crash"), "AG", "UNASSESSED", False)

    def test_fail(self):
        self.assert_outcome(self.experiment("fail"), "AG", "UNMET", False)

    def test_retry_preserves_binding(self):
        trial = self.experiment("crash", retry=True)
        self.assert_outcome(trial, "AG", "MET", True)
        self.assertEqual(trial["failed"]["claim_binding_id"], trial["brief"]["claim_binding_id"])
        self.assertEqual(trial["failed"]["status"], "UNASSESSED")

    def test_structure_narrows_bound_cohort_in_both_orders(self):
        for cohort_first, outcome in ((True,"crash"), (False,"crash"), (False,"pass"), (True,"fail")):
            with self.subTest(cohort_first=cohort_first, outcome=outcome):
                case = ReviewerBindingScope()
                try:
                    trial = case.experiment(outcome, cohort_first=cohort_first)
                    self.assert_outcome(trial, "AG", {"pass":"MET", "crash":"UNASSESSED", "fail":"UNMET"}[outcome],
                                        outcome == "pass")
                finally:
                    case.doCleanups()

    def test_missing_nonidentity_qualifier(self):
        trial = self.experiment("pass", mixed=True, qualified=False)
        self.assert_outcome(trial, "AG", "UNASSESSED", False)

    def test_generated_cohort_and_separately_bound_benchmark_output(self):
        trial = self.experiment("pass", mixed_generator=True)
        self.assertEqual((trial["benchmark"]["status"], trial["benchmark"]["scope_type"],
                          trial["benchmark"]["affects_promotion"]), ("UNMET", "benchmark", False))
        self.assertTrue(any(d["claims"] == {"holdout_identity":"UNMET"} for d in trial["scopes"]))
        self.assertEqual(trial["benchmark"]["dependency_refs"], [trial["data_ref"]])
        self.assertEqual([r["status"] for r in trial["reviews"]], ["UNMET", "UNASSESSED"])
        self.assertIn("SOURCE_RETRACTED", trial["reviews"][1]["missing_reasons"])
        self.assert_outcome(trial, "AG", "MET", True)

    def test_dataset_endpoint_in_a_structure_review_has_its_own_scope(self):
        trial = self.experiment("pass", mixed=True)
        self.assert_outcome(trial, "AG", "MET", True)
        self.assertEqual((trial["benchmark"]["status"], trial["benchmark"]["scope_type"],
                          trial["benchmark"]["affects_promotion"]), ("UNMET", "benchmark", False))
        self.assertTrue(any(d["claims"] == {"reference_split":"UNMET"} for d in trial["scopes"]))

    def test_three_workers_same_bound_requirement_in_one_run(self):
        trial = self.experiment("crash", retry=True, triad=True)
        self.assertEqual(trial["closed"], "CLOSED")
        points = trial["checkpoints"]
        self.assertEqual({p["binding"] for p in points}, {trial["binding"]["binding_id"]})
        self.assertEqual(len({p["job"] for p in points}), 3)
        self.assertEqual([(p["status"], p["formal"]["AG"], p["formal"]["AS"]) for p in points],
                         [("UNASSESSED", "UNASSESSED", "PROMOTABLE"), ("MET", "PROMOTABLE", "PROMOTABLE"),
                          ("UNMET", "UNMET", "PROMOTABLE")])
        self.assertEqual(trial["promotable"], ["AS"])

    def test_historical_sealed_row_recovers_from_actual_input(self):
        trial = self.experiment("fail", legacy=True)
        self.assertIsNone(trial["binding"])
        row, = trial["rows"]
        self.assertEqual((row["status"], row["scope_type"], row["affects_promotion"]), ("UNMET", "conformer", True))
        self.assertEqual(trial["formal"], {"AG":"UNMET", "AS":"PROMOTABLE"})

    def test_new_spelling_on_review_output(self):
        self.assert_outcome(self.experiment("fail", endpoint="GA"), "AG", "UNMET", False)

    @settings(max_examples=8, deadline=None, derandomize=True)
    @given(generated=st.sampled_from(("AG", "GA")), endpoint=st.sampled_from(("GA", "AG")),
           outcome=st.sampled_from(("pass", "crash", "fail")))
    def test_ring_port_rotation_preserves_scope(self, generated, endpoint, outcome):
        case = ReviewerBindingScope()
        try:
            trial = case.experiment(outcome, generated=generated, endpoint=endpoint)
            self.assert_outcome(trial, generated, {"pass":"MET", "crash":"UNASSESSED", "fail":"UNMET"}[outcome],
                                outcome == "pass")
        finally:
            case.doCleanups()


def benchmark(key, claim, *, expected=False):
    """A third-party benchmark intentionally uses the same subject name as a peptide."""
    case = unittest.TestCase()
    try:
        tmp = Path(case.enterContext(tempfile.TemporaryDirectory()))
        db = case.enterContext(closing(store.open_store(tmp / "gx.db")))
        package = shutil.copytree(series.FIXTURE, tmp / "package")
        plugin = package / "gx_plugin.json"
        descriptor = json.loads(plugin.read_text())
        descriptor["extensions"].append({"id":"contract", "contract":"goal_method", "version":"1.0"})
        plugin.write_text(json.dumps(descriptor))
        selector = {key: "AG"}
        contract = {"version": "benchmark.holdout/1", "required_claims": {claim: dict(
            metric_id=claim, output_name="mean.json", expected=True, scope=selector)}}
        (package / "plugin.py").write_text(f"""def contract(capability):
    return {contract!r}
def register(ctx):
    ctx.capabilities.add_manifest('series.json')
    ctx.goal_methods.register({series.METHOD!r}, science_contract=contract)
""")
        (package / "measure.py").write_text("from pathlib import Path\nimport sys\n"
            "for name in ('mean.json','next.json'):\n    (Path(sys.argv[-1])/name).write_bytes(Path(sys.argv[1]).read_bytes())\n")
        (tmp / "release").mkdir()
        (tmp / "release/contracts").symlink_to(Path(series.__file__).resolve().parents[1] / "contracts")
        with patch.object(series, "FIXTURE", package):
            case.run, source = series.start_series_goal(case, db, tmp, readings={"scope": selector, claim: expected})
        _attach_run_flags(db, case.run, {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True})
        op = dict(op="add_node", branch="local:b", node="local:benchmark", capability=series.METHOD, inputs=[source],
                  parameters={}, depends_on=[], question="Assess the registered benchmark.")
        adopted = v6_decisions.adopt(db, **bind_native_fixture(db, case.run, tmp), decision=draft(
            {**branch("b"), "budget_limits": {"cpu_seconds":60, "job_submissions":1}}, op))
        node = adopted["aliases"]["local:benchmark"]
        worker = named_ports.NamedOutputs.settle(case, [node], db)[node]
        case.assertEqual(worker["status"], "SUCCEEDED", dict(worker))
        admission = manifest.read_manifest(db, worker["job_id"])["admission"]
        v6_goal.ensure_task(db, case.run)
        v6_decisions.adopt(db, **bind_native_fixture(db, case.run, tmp), decision=v6_native._close_decision(dict(
            conclusion="Recorded the benchmark.", evidence_refs=[source], stop_reason="SCIENTIFIC_COMPLETION")))
        v6_jobs.advance(db, case.run)
        exports = research_report.export(db, case.run, tmp, {})
        body = json.loads(Path(exports["result"]).read_bytes())
        table = body["evidence_table"]
        return {"binding": admission["science_contract"].get("claim_bindings", {}).get(claim),
                "rows": [r for r in table["rows"] if r["dimension"] == claim],
                "scopes": table.get("claim_scope_adjudications", []), "molecules": body["molecule_adjudications"],
                "markdown": Path(exports["report"]).read_text()}
    finally:
        case.doCleanups()


class BenchmarkBindingScope(unittest.TestCase):
    def check(self, key, claim):
        trial = benchmark(key, claim)
        row, = trial["rows"]
        self.assertEqual((row["status"], row["affects_promotion"]), ("UNMET", False))
        self.assertEqual((row["scope_type"], row["claim_binding_id"]), ("benchmark", trial["binding"]["binding_id"]))
        decision, = trial["scopes"]
        self.assertEqual((decision["scope"], decision["status"], decision["claims"]), ({key:"AG"}, "UNMET", {claim:"UNMET"}))
        self.assertFalse(trial["molecules"])
        self.assertIn(claim, trial["markdown"])

    def test_same_subject_across_benchmark_names_and_keys(self):
        for key in ("model", "candidate"):
            for claim in ("split_identity", "inter_model_consensus"):
                with self.subTest(key=key, claim=claim):
                    self.check(key, claim)

    @settings(max_examples=6, deadline=None, derandomize=True)
    @given(key=st.sampled_from(("candidate", "model", "estimator", "dataset")),
           claim=st.one_of(st.sampled_from(("inter_model_consensus", "split_identity")),
                           st.text(alphabet="abcdefgh", min_size=3, max_size=9)))
    def test_benchmark_scope_is_invariant_under_renaming(self, key, claim):
        self.check(key, claim)
