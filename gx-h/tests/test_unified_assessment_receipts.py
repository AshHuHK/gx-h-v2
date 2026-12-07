"""Prospective claims follow the admitted output to the same candidate, decision and export."""
import hashlib
import json
import shutil
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from gx_core.p0 import manifest, research_report, upgrade_flags, v6_decisions, v6_goal, v6_jobs, v6_native
from gx_core.persistence import store
from tests import test_v62_outputs as series
from tests import test_v6_named_ports as named_ports
from tests.test_declared_consumer_preflight import TWO_CHAINS
from tests.test_track25_consensus_families import cohort, criteria
from tests.test_v6_decisions import bind_native_fixture, branch, draft
from tests.test_wave3_integrated_upgrade import _attach_run_flags


def claimed_range(bounds):
    return {"metric_id": "frozen_closure_bond_angstrom", "operator": "in",
            "threshold": bounds, "quantity_kind": "length", "unit": "nm"}


class UnifiedAssessmentReceipts(unittest.TestCase):
    def study(self, claims, members, endpoints, *, project_window=(1.28, 1.38), cohort_body=None):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        conn = self.enterContext(closing(store.open_store(work / "gx.db")))
        package = shutil.copytree(series.FIXTURE, work / "package")
        method = "fixture-macrocycle-closure@1"
        roles = ["target_spec", "evaluation_criteria"]
        contract = dict(version="fixture.scope/1", criteria_role=roles[1], target_role=roles[0], required_claims=claims)
        plugin = package / "gx_plugin.json"
        spec = json.loads(plugin.read_bytes())
        spec["extensions"].append({"id": "contract", "contract": "goal_method", "version": "1.0"})
        plugin.write_text(json.dumps(spec))
        (package / "plugin.py").write_text(f"""def contract(capability):
    return {contract!r}
def register(ctx):
    ctx.capabilities.add_manifest('series.json')
    ctx.goal_methods.register({method!r}, science_contract=contract)
""")
        target = {"schema": "gx.target_spec/1", "target_id": "audit-fixture",
                  "entities": [{"role": "target", "chain": "A"}, {"role": "binder", "chain": "P"}],
                  "design_constraints": {"chemistry": "head_to_tail_amide"}}
        rule = criteria(1, False, direct=False)
        rule["target_spec_sha256"] = hashlib.sha256(json.dumps(target).encode()).hexdigest()
        rule["dimensions"]["geometry"].update(required=True, closure_required=True, chemistry="head_to_tail_amide",
                                              bond_range_angstrom=list(project_window))
        rulepath = work / "rule.json"
        rulepath.write_text(json.dumps(rule))
        outputs = {}
        docs = cohort("cohort", 1, None, "MET")
        docs["evaluation_criteria_sha256"] = hashlib.sha256(rulepath.read_bytes()).hexdigest()
        docs["candidates"].clear()
        for name, orig, angstrom in members:
            pdb = TWO_CHAINS.replace("1.346 3 1", f"{angstrom} 3 1")
            if orig == "AS":
                pdb = pdb.replace("GLY P", "SER P").replace("P 2 GLY", "P 2 SER")
            filename = name + ".cif"
            outputs[filename] = (pdb, "cif_structure", "chemical/x-cif")
            digest = hashlib.sha256(pdb.encode()).hexdigest()
            candidate, = cohort(name, 1, docs["evaluation_criteria_sha256"], "MET")["candidates"]
            candidate.update(sequence=name, structure={"artifact_ref": filename, "sha256": digest, "format": "mmcif"})
            candidate["evaluation_lineage"].update(target_spec_sha256=rule["target_spec_sha256"])
            docs["candidates"].append(candidate)
        outputs["candidate-cohort.json"] = (cohort_body if cohort_body is not None else json.dumps(docs),
                                             "gx_candidate_cohort", "application/json")
        for name, value in endpoints.items():
            outputs[name] = (json.dumps(value), "reader_check", "application/json")
        specpath = package / "series.json"
        spec = json.loads(specpath.read_bytes())
        body = spec["manifest"]
        body["capability_id"] = method.partition("@")[0]
        body["entry"]["argv_template"][-2:] = ["{in." + role + "}" for role in roles] + ["{out.dir}"]
        body["outputs"] = [{"name": name, "kind": f"file:{kind}", "media_type": media, "required": True,
                            "nature": "model_prediction", "source_roles": roles} for name, (_, kind, media) in outputs.items()]
        specpath.write_text(json.dumps(spec))
        (package / "measure.py").write_text("from pathlib import Path\nimport sys\nout=Path(sys.argv[-1])\n" +
                                            "\n".join(f"(out / {name!r}).write_text({data!r})" for name, (data, _, _) in outputs.items()))
        self.enterContext(patch.object(series, "METHOD", method))
        self.enterContext(patch.object(series, "FIXTURE", package))
        (work / "release").mkdir()
        (work / "release/contracts").symlink_to(Path(series.__file__).resolve().parents[1] / "contracts", target_is_directory=True)
        self.run, source = series.start_series_goal(self, conn, work, readings=target,
                                                   extra_files=[{"role": roles[1], "path": str(rulepath)}])
        files = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (self.run,)).fetchone()[0])["files"]
        node = dict(op="add_node", node="local:read", branch="local:b", capability=method, inputs=[f["artifact_ref"] for f in files],
                    parameters={}, depends_on=[], question="Evaluate the registered endpoint.")
        adopted = v6_decisions.adopt(conn, **bind_native_fixture(conn, self.run, work), decision=draft(
            {**branch("b"), "budget_limits": {"cpu_seconds": 60, "job_submissions": 1}}, node))
        nid = adopted["aliases"]["local:read"]
        state = named_ports.NamedOutputs.settle(self, [nid], conn)[nid]
        self.assertEqual(state["status"], "SUCCEEDED", dict(state))
        job = state["job_id"]
        self.admission = manifest.read_manifest(conn, job)["admission"]
        self.assertEqual(self.admission["science_contract"]["required_claims"], claims)
        _attach_run_flags(conn, self.run, {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True})
        self.assertIsNotNone(v6_goal.ensure_task(conn, self.run))
        brief = json.loads(conn.execute("SELECT snapshot_json FROM research_contexts WHERE run_id=? ORDER BY event_cursor DESC LIMIT 1",
                                       (self.run,)).fetchone()[0])
        close = v6_native._close_decision({"conclusion": "Report scoped measurements.", "evidence_refs": [source],
                                          "stop_reason": "SCIENTIFIC_COMPLETION"})
        v6_decisions.adopt(conn, **bind_native_fixture(conn, self.run, work), decision=close)
        v6_jobs.advance(conn, self.run)
        path = Path(research_report.export(conn, self.run, work, {})["result"])
        self.artifacts = conn, path, job, brief
        return brief, json.loads(path.read_bytes()), path.with_name("REPORT.md").read_text()

    def test_rotated_linear_cohort_uses_same_failed_receipt(self):
        bond = 1.39
        sha = hashlib.sha256(TWO_CHAINS.replace("1.346 3 1", f"{bond} 3 1").encode()).hexdigest()
        scope = {"candidate": "AG", "conformer_structure_sha256": sha}
        endpoint = {"scope": scope, "bond": {"value": bond, "unit": "angstrom", "quantity_kind": "length"}}
        claims = {"frozen_closure_geometry": claimed_range([0.120, 0.140]),
                  "project_constraint": {"metric_id": "bond", "output_name": "readings.json", "scope": scope,
                                         "threshold": [0.128, 0.138], "unit": "nm", "operator": "in"}}
        brief, result, md = self.study(claims, [("GA", "AG", bond)], {"readings.json": endpoint})
        check, = brief["scientific_settlements"][0]["required_claim_assessments"]
        self.assertEqual(check["status"], "UNMET")
        row, = [r for r in result["evidence_table"]["rows"] if r["dimension"] == "project_constraint"]
        self.assertEqual((row["status"], row["affects_promotion"]), ("UNMET", True))
        self.assertEqual(result["molecule_adjudications"][0]["molecule_verdict"], "UNMET")
        self.assertFalse(result["promotable_candidates"])
        self.assertTrue(any("project_constraint" in line and "UNMET" in line for line in md.splitlines()))

    def test_generated_output_scope_and_missing_candidate_are_local(self):
        endpoint = {"scope": {"candidate": "GA"}, "check": False}
        claims = {"frozen_closure_geometry": claimed_range([0.128, 0.138]),
                  "generated_check": {"metric_id": "check", "expected": True, "output_name": "generated.json"},
                  "missing_reading": {"metric_id": "missing", "scope": {"candidate": "GA"}, "expected": True,
                                      "output_name": "generated.json"}}
        brief, result, md = self.study(claims, [("GA", "AG", 1.33), ("AS", "AS", 1.33)], {"generated.json": endpoint})
        self.assertEqual({name: row["status"] for row in brief["scientific_settlements"][0]["required_claim_assessments"]
                          for name in [row["dimension"]]}, {"generated_check":"UNMET", "missing_reading":"UNASSESSED"})
        verdicts = {m["candidate"]: m["molecule_verdict"] for m in result["molecule_adjudications"]}
        self.assertEqual(verdicts, {"GA":"UNMET","AS":"PROMOTABLE"})
        self.assertEqual(result["promotable_candidates"], ["AS"])
        self.assertIn("generated_check", md)

    def test_project_window_and_solver_input_precondition(self):
        scope = {"port": "solver.structure"}
        clause = {"metric_id": "bond", "scope": scope, "output_name": "precondition.json", "operator": "in",
                  "threshold": [1.28, 1.38], "unit": "angstrom", "reason": "solver convergence interval"}
        endpoint = {"scope": scope, "bond": {"value": 1.39, "unit": "angstrom"}}
        claims = {"frozen_closure_geometry": claimed_range([0.12, 0.14]), "solver_fit": clause}
        brief, result, md = self.study(claims, [("GA", "AG", 1.39)], {"precondition.json": endpoint})
        receipt, = brief["scientific_settlements"][0]["required_claim_assessments"]
        self.assertEqual((receipt["scope"], receipt["threshold"], receipt["status"], receipt.get("reason")),
                         (scope, [1.28,1.38], "UNMET", clause["reason"]))
        self.assertEqual(brief["closure_assessments"][0]["status"], "MET")
        conn, _, job, _ = self.artifacts
        from gx_core.artifacts import ArtifactService
        ref, = conn.execute("SELECT receipt_artifact_ref FROM p0_sci_verification_receipts WHERE job_id=?", (job,)).fetchone()
        physical, = ArtifactService(conn).read_json(ref)["layer3_coordinate_recomputation"]["structures"]
        self.assertEqual((physical["closure"]["verdict"], physical["closure"]["accepted_range_angstrom"]),
                         ("PASS", [1.2, 1.4]))
        self.assertEqual(result["promotable_candidates"], ["GA"])
        self.assertIn("solver_fit", md)

    def test_missing_a_does_not_block_b_or_benchmark_adjudication(self):
        benchmark = {"split": "held-out"}
        names = ("split_identity", "leakage_detected")
        claims = {"frozen_closure_geometry": claimed_range([0.128, 0.138]),
                  "candidate_check": {"metric_id": "check", "expected": True, "scope": {"candidate": "GA"},
                                      "output_name": "qc.json"}}
        claims.update({k: {"metric_id": k, "expected": expected, "scope": benchmark, "output_name": "heldout.json"}
                       for k, expected in zip(names, (True, False))})
        docs = {"qc.json": {"scope": {"candidate": "GA"}},
                "heldout.json": {"scope": benchmark, "split_identity": False, "leakage_detected": False}}
        brief, result, md = self.study(claims, [("GA","AG",1.33), ("AS","AS",1.33)], docs)
        rows = {r["dimension"]: r for r in result["evidence_table"]["rows"]}
        self.assertEqual({m["candidate"]: m["molecule_verdict"] for m in result["molecule_adjudications"]},
                         {"GA": "UNASSESSED", "AS": "PROMOTABLE"})
        self.assertEqual(result["promotable_candidates"], ["AS"])
        decisions = result["evidence_table"]["claim_scope_adjudications"]
        scoped, = [r for r in decisions if r["scope"] == benchmark]
        self.assertEqual((scoped["status"], scoped["claims"]),
                         ("UNMET", {"leakage_detected": "MET", "split_identity": "UNMET"}))
        for name in names:
            self.assertFalse(rows[name]["affects_promotion"])
            self.assertTrue(any(name in line and rows[name]["status"] in line for line in md.splitlines()))
        self.assertTrue(any("held-out" in line and "UNMET" in line and "MET" in line for line in md.splitlines()))

    def test_comparison_keeps_sealed_coordinate_precision(self):
        claims = {"frozen_closure_geometry": claimed_range([0.128, 0.138])}
        brief, result, md = self.study(claims, [("GA", "AG", 1.380004)], {})
        assessment, = brief["closure_assessments"]
        self.assertEqual((assessment["value"], assessment["status"]), (1.380004, "UNMET"))
        self.assertFalse(result["promotable_candidates"])
        self.assertEqual(result["molecule_adjudications"][0]["molecule_verdict"], "UNMET")
        self.assertIn("UNMET", md)

    def test_worker_scope_cannot_reclassify_admitted_requirements(self):
        claims = {"frozen_closure_geometry": claimed_range([0.128, 0.138]),
                  "candidate_required": {"output_name": "qc.json", "metric_id": "check",
                                         "scope": {"candidate": "AS"}, "expected": True},
                  "benchmark_required": {"output_name": "benchmark.json", "metric_id": "leak",
                                         "scope": {"split": "test"}, "expected": False}}
        docs = {"qc.json": {"scope": {"candidate": "AS", "port": "comment"}, "check": False},
                "benchmark.json": {"scope": {"split": "test", "candidate": "GA"}, "leak": True}}
        _, result, _ = self.study(claims, [("GA", "AG", 1.33), ("AS", "AS", 1.33)], docs)
        self.assertEqual({m["candidate"]: m["molecule_verdict"] for m in result["molecule_adjudications"]},
                         {"AS": "UNMET", "GA": "PROMOTABLE"})
        rows = {r["dimension"]: r for r in result["evidence_table"]["rows"]}
        self.assertEqual(rows["candidate_required"]["scope"], {"candidate": "AS"})
        self.assertEqual(rows["benchmark_required"]["scope"], {"split": "test"})

    def test_unusable_published_cohort_keeps_missing_subject_in_receipt(self):
        scope = {"candidate": "GA"}
        claims = {"local_check": {"metric_id": "accepted", "output_name": "qc.json", "scope": scope, "expected": True}}
        brief, result, md = self.study(claims, [], {"qc.json": {"scope": scope, "accepted": True}}, cohort_body='[]')
        assessment, = brief["scientific_settlements"][0]["required_claim_assessments"]
        self.assertEqual((assessment["status"], assessment["measured_state"]), ("UNASSESSED", "MET"))
        self.assertIn("candidate_scope_unresolved", assessment["missing_reasons"])
        row, = [row for row in result["evidence_table"]["rows"] if row["dimension"] == "local_check"]
        self.assertEqual(row["status"], "UNASSESSED")
        self.assertIn("UNASSESSED", md)
